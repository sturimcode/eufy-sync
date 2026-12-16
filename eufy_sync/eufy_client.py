from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import httpx

from eufy_sync.config import EufyConfig

logger = logging.getLogger(__name__)

BASE_URL = "https://api.eufylife.com/v1"
LOGIN_URL = f"{BASE_URL}/user/v2/email/login"
# EufyLife 3.3.12 for Android logs in here instead. Scale data still comes
# from BASE_URL. Request shape follows m4ary/eufylife-api-hacs (MIT).
FALLBACK_LOGIN_URL = "https://home-api.eufylife.com/v1/user/v2/email/login/"
FALLBACK_APP_VERSION = "3.3.12"
DEFAULT_COUNTRY = "US"

CLIENT_ID = "eufy-app"
CLIENT_SECRET = "8FHf22gaTKu7MZXqz5zytw"  # Public app identifier from EufyLife APK, not a per-user secret
DEFAULT_TOKEN_TTL = 2592000  # 30 days

# Error messages that mean the login endpoint itself is retired, as opposed to
# the credentials being wrong.
_ENDPOINT_RETIRED = re.compile(r"deprecat|upgrade|no longer supported|obsolete", re.I)

COMMON_HEADERS = {
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "User-Agent": "EufyLife-iOS-3.3.7",
    "Category": "Health",
    "Language": "en",
    "Timezone": "UTC",
    "Country": "US",
    "Content-Type": "application/json",
}


@dataclass
class EufyMeasurement:
    measurement_id: str  # customer_id + weigh-in unix time as unique key
    customer_id: str
    device_id: str
    timestamp: datetime
    weight_kg: float
    body_fat_pct: float | None = None
    muscle_mass_kg: float | None = None  # Total muscle mass
    water_pct: float | None = None
    bone_mass_kg: float | None = None
    bmr_kcal: int | None = None
    visceral_fat_level: float | None = None
    metabolic_age: int | None = None
    bmi: float | None = None
    # True for records recovered from the raw Wi-Fi endpoint, which carry
    # weight but no body composition. sync upgrades these in Garmin when the
    # processed record for the same weigh-in shows up later (issue #48).
    weight_only: bool = False
    # Appended for positional callers. Older pending upgrades lack this key.
    skeletal_muscle_mass_kg: float | None = None


@dataclass
class EufyProfile:
    customer_id: str
    last_measured: datetime
    last_weight_kg: float
    name: str | None = None


class AmbiguousProfileError(Exception):
    """Several Eufy profiles exist on the account and none has been selected.

    Carries the detected profiles so the CLI can show a picker. Not retryable.
    """

    def __init__(self, profiles: list["EufyProfile"]):
        self.profiles = profiles
        super().__init__(
            f"{len(profiles)} Eufy profiles found but none selected. "
            "Run: eufy-sync --select-profile"
        )


class EufyClient:
    def __init__(self, config: EufyConfig, token_path: Path | None = None):
        self.config = config
        self.access_token: str | None = None
        self.user_id: str | None = None
        self.token_path = token_path or Path.home() / ".garmin-sync" / "eufy_token.json"
        self._client = httpx.Client(headers=COMMON_HEADERS, timeout=30.0)

    def authenticate(self) -> None:
        # Try cached token first
        if self._load_cached_token():
            return

        self._fresh_login()

    def _fresh_login(self) -> None:
        data, moved_reason = self._primary_login()
        host = "api.eufylife.com"
        if moved_reason is not None:
            logger.info("Eufy login endpoint unavailable (%s); trying home-api.eufylife.com", moved_reason)
            data = self._fallback_login()
            host = "home-api.eufylife.com"

        self._apply_login(data)
        logger.info("Authenticated to Eufy as user %s via %s", self.user_id, host)

    def _primary_login(self) -> tuple[dict | None, str | None]:
        """Log in at the original host.

        Returns (data, None) on success, or (None, reason) when the endpoint
        looks moved or gone and the newer host is worth one try. Rejected
        credentials and rate limits raise instead, so a bad password is never
        sent twice.
        """
        try:
            resp = self._client.post(LOGIN_URL, json={
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "email": self.config.email,
                "password": self.config.password,
            })
        except httpx.ConnectError as e:  # DNS failure or connection refused
            return None, type(e).__name__

        if resp.status_code in (404, 410):
            return None, f"HTTP {resp.status_code}"
        resp.raise_for_status()

        try:
            data = resp.json()
        except ValueError:
            return None, "non-JSON response"
        if not isinstance(data, dict):
            return None, "non-JSON response"

        if data.get("res_code") != 1:
            msg = str(data.get("message") or "")
            if _ENDPOINT_RETIRED.search(msg):
                return None, f"res_code {data.get('res_code')}"
            self._raise_login_rejected(data)
        return data, None

    def _fallback_login(self) -> dict:
        """Log in at home-api.eufylife.com the way EufyLife 3.3.12 for Android does."""
        country = DEFAULT_COUNTRY
        resp = self._client.post(
            FALLBACK_LOGIN_URL,
            headers={
                "User-Agent": f"EufyLife-Android-{FALLBACK_APP_VERSION}",
                "Category": "Health",
                "Country": country.upper(),
            },
            json={
                "client_id": CLIENT_ID,
                "client_Secret": CLIENT_SECRET,  # the app capitalizes this key on this host
                "email": self.config.email,
                "password": self.config.password,
                "ab": country.lower(),
                "un_subscribe_flag": True,
            },
        )
        resp.raise_for_status()
        try:
            data = resp.json()
        except ValueError:
            raise RuntimeError("Eufy login failed: home-api.eufylife.com returned a non-JSON response") from None
        if not isinstance(data, dict):
            raise RuntimeError("Eufy login failed: home-api.eufylife.com returned an unexpected response")
        if data.get("res_code") != 1:
            self._raise_login_rejected(data)
        return data

    @staticmethod
    def _raise_login_rejected(data: dict) -> None:
        from eufy_sync.sync import PermanentSyncError
        msg = data.get("message", "unknown error")
        raise PermanentSyncError(
            f"Eufy login failed: {msg}. "
            "If you changed your Eufy password, run: eufy-sync --update-password"
        )

    def _apply_login(self, data: dict) -> None:
        """Store the token and user id from either host's login response.

        Both hosts put access_token and user_id at the top level; a nested
        `data` object is accepted too in case Eufy wraps it later.
        """
        nested = data.get("data") if isinstance(data.get("data"), dict) else {}
        token = data.get("access_token") or nested.get("access_token")
        user_id = data.get("user_id") or nested.get("user_id")
        if not token or not user_id:
            raise RuntimeError("Eufy login response is missing the access token or user id")

        expires_in = data.get("expires_in", nested.get("expires_in"))
        if not isinstance(expires_in, int) or expires_in <= 0:
            expires_in = DEFAULT_TOKEN_TTL

        self.access_token = str(token)
        self.user_id = str(user_id)
        self._save_token(expires_in)

    def token_status(self) -> dict:
        """Return token health without authenticating."""
        from eufy_sync.credentials import get_token
        data = get_token("eufy")
        if data is None and self.token_path.exists():
            try:
                data = json.loads(self.token_path.read_text())
            except Exception:
                pass
        if data is None:
            return {"state": "no_token", "days_remaining": None}
        remaining = data.get("expires_at", 0) - time.time()
        if remaining < 3600:
            return {"state": "expired", "days_remaining": 0}
        days = int(remaining / 86400)
        return {"state": "valid", "days_remaining": days}

    def _load_cached_token(self) -> bool:
        # Try the credential store first
        from eufy_sync.credentials import get_token
        data = get_token("eufy")
        if data and time.time() < data.get("expires_at", 0) - 3600:
            self.access_token = data["access_token"]
            self.user_id = data["user_id"]
            logger.info("Using cached Eufy token from credential store (expires in %d days)",
                        int((data["expires_at"] - time.time()) / 86400))
            return True

        # Fallback to file
        if not self.token_path.exists():
            return False
        try:
            data = json.loads(self.token_path.read_text())
            if time.time() < data["expires_at"] - 3600:
                self.access_token = data["access_token"]
                self.user_id = data["user_id"]
                logger.info("Using cached Eufy token (expires in %d days)",
                            int((data["expires_at"] - time.time()) / 86400))
                return True
        except Exception:
            pass
        return False

    def _save_token(self, expires_in: int) -> None:
        token_data = {
            "access_token": self.access_token,
            "user_id": self.user_id,
            "expires_at": time.time() + expires_in,
        }

        from eufy_sync.credentials import store_token
        store_token("eufy", token_data)
        # Remove legacy file if it exists
        if self.token_path.exists():
            self.token_path.unlink()

    def _clear_cached_token(self) -> None:
        from eufy_sync.credentials import delete_token
        delete_token("eufy")
        if self.token_path.exists():
            self.token_path.unlink()
            logger.info("Cleared cached Eufy token")

    def _get_records(self, after_timestamp: int | None) -> list[dict]:
        if not self.access_token or not self.user_id:
            raise RuntimeError("Must authenticate before fetching measurements")

        params = {}
        if after_timestamp is not None:
            params["after"] = str(after_timestamp)

        resp = self._client.get(
            f"{BASE_URL}/device/data",
            params=params,
            headers={"Token": self.access_token, "Uid": self.user_id},
        )

        needs_reauth = resp.status_code in (401, 403)
        if not needs_reauth and resp.status_code == 200:
            try:
                needs_reauth = resp.json().get("res_code") not in (1, None)
            except Exception:
                pass
        if needs_reauth:
            logger.warning("Eufy token rejected, re-authenticating...")
            self._clear_cached_token()
            self._fresh_login()
            resp = self._client.get(
                f"{BASE_URL}/device/data",
                params=params,
                headers={"Token": self.access_token, "Uid": self.user_id},
            )

        resp.raise_for_status()
        body = resp.json()
        if body.get("res_code") != 1:
            raise RuntimeError(f"Eufy fetch failed: {body.get('message', 'unknown error')}")

        raw_records = body.get("data", [])
        logger.info("Fetched %d raw measurements from Eufy", len(raw_records))
        return raw_records

    def _list_device_ids(self) -> list[str]:
        """Return the account's device ids from /device/v2. Empty on any error."""
        resp = self._client.get(
            f"{BASE_URL}/device/v2",
            headers={"Token": self.access_token, "Uid": self.user_id},
        )
        if resp.status_code != 200:
            return []
        body = resp.json()
        if body.get("res_code") != 1:
            return []
        return [d["id"] for d in body.get("devices", []) if d.get("id")]

    def _get_raw_records(self, device_id: str, after_timestamp: int | None) -> list[dict]:
        """Fetch a device's raw Wi-Fi weight records. These appear before the
        phone app processes a weigh-in. Records live under a nullable `list`
        field. Empty on any error."""
        params = {}
        if after_timestamp is not None:
            params["after"] = str(after_timestamp)
        resp = self._client.get(
            f"{BASE_URL}/device/wifi_scale/raw_data/{device_id}",
            params=params,
            headers={"Token": self.access_token, "Uid": self.user_id},
        )
        if resp.status_code != 200:
            return []
        body = resp.json()
        if body.get("res_code") != 1:
            return []
        return body.get("list") or []

    def _parse_all(self, records: list[dict]) -> list[EufyMeasurement]:
        out = []
        for record in records:
            m = self._parse_record(record)
            if m is not None:
                out.append(m)
        return out

    def _profiles_from(self, measurements: list[EufyMeasurement]) -> list[EufyProfile]:
        latest: dict[str, EufyMeasurement] = {}
        for m in measurements:
            cur = latest.get(m.customer_id)
            if cur is None or m.timestamp > cur.timestamp:
                latest[m.customer_id] = m
        profiles = [
            EufyProfile(
                customer_id=m.customer_id,
                last_measured=m.timestamp,
                last_weight_kg=m.weight_kg,
            )
            for m in latest.values()
        ]
        profiles.sort(key=lambda p: p.last_measured, reverse=True)
        return profiles

    def list_profiles(self) -> list[EufyProfile]:
        """Return one profile per customer_id seen in the full history, newest first."""
        records = self._get_records(None)
        raw = self._fetch_raw_measurements(None, filter_profile=False)
        return self._profiles_from(self._parse_all(records) + raw)

    def fetch_measurements(self, after_timestamp: int | None = None) -> list[EufyMeasurement]:
        if self.config.customer_id:
            parsed = self._parse_all(self._get_records(after_timestamp))
            measurements = [m for m in parsed if m.customer_id == self.config.customer_id]
        else:
            # No profile selected: read full history so the profile count is
            # reliable even when only one person has weighed in recently.
            parsed = self._parse_all(self._get_records(None))
            distinct = {m.customer_id for m in parsed}
            if len(distinct) > 1:
                raise AmbiguousProfileError(self._profiles_from(parsed))
            if after_timestamp is not None:
                cutoff = datetime.fromtimestamp(after_timestamp, tz=timezone.utc)
                measurements = [m for m in parsed if m.timestamp >= cutoff]
            else:
                measurements = parsed

        processed = measurements
        # Reading farther back for pending upgrades must not hide newer raw
        # weigh-ins behind an older processed record. Merge both endpoints,
        # always keeping full body composition when their ids match.
        # With no selection, inspect raw history before applying the window.
        # An older profile or one seen only in processed history still makes
        # this a shared account. Keep this check outside the fallback's
        # best-effort exception handling so ambiguity stops the sync.
        raw_after = after_timestamp if self.config.customer_id else None
        measurements = self._fetch_raw_measurements(raw_after)
        if not self.config.customer_id:
            profiles = self._profiles_from(parsed + measurements)
            if len(profiles) > 1:
                raise AmbiguousProfileError(profiles)
        if after_timestamp is not None:
            cutoff = datetime.fromtimestamp(after_timestamp, tz=timezone.utc)
            measurements = [m for m in measurements if m.timestamp >= cutoff]
            processed = [m for m in processed if m.timestamp >= cutoff]
        combined = {m.measurement_id: m for m in measurements}
        combined.update({m.measurement_id: m for m in processed})
        return list(combined.values())

    def _fetch_raw_measurements(
        self, after_timestamp: int | None, *, filter_profile: bool = True,
    ) -> list[EufyMeasurement]:
        """Recover weight-only measurements from the raw Wi-Fi endpoint, applying
        the same profile and window filters as the normal path. Degrades to an
        empty list on any error so the run is never worse than today."""
        try:
            device_ids = self._list_device_ids()
        except Exception as e:
            logger.warning("Raw Wi-Fi fallback: could not list devices: %s", e)
            return []

        records: list[dict] = []
        for device_id in device_ids:
            try:
                records.extend(self._get_raw_records(device_id, after_timestamp))
            except Exception as e:
                logger.warning("Raw Wi-Fi fallback: fetch failed for %s: %s", device_id, e)

        try:
            measurements = []
            for record in records:
                m = self._parse_raw_wifi_record(record)
                if m is not None:
                    measurements.append(m)
            raw_count = len(measurements)
            if filter_profile and self.config.customer_id:
                measurements = [m for m in measurements if m.customer_id == self.config.customer_id]
            if after_timestamp is not None:
                cutoff = datetime.fromtimestamp(after_timestamp, tz=timezone.utc)
                measurements = [m for m in measurements if m.timestamp >= cutoff]
        except Exception as e:
            logger.warning("Raw Wi-Fi fallback: could not parse raw records: %s", e)
            return []

        if measurements:
            logger.info("Recovered %d weight-only measurement(s) from the raw Wi-Fi endpoint", len(measurements))
        elif raw_count:
            logger.info(
                "Raw Wi-Fi endpoint returned %d record(s) but none passed the profile or window filter "
                "(raw records may not carry a profile id)", raw_count,
            )
        return measurements

    def _parse_raw_wifi_record(self, record: dict) -> EufyMeasurement | None:
        raw_weight = record.get("weight")
        raw_timestamp = record.get("timestamp")
        if raw_weight is None or raw_timestamp is None:
            logger.warning("Raw Wi-Fi record missing weight or timestamp: %s", record)
            return None

        try:
            weight_kg = float(raw_weight)
            update_time = int(raw_timestamp)
        except (TypeError, ValueError):
            logger.warning("Raw Wi-Fi record has invalid weight or timestamp: %s", record)
            return None

        if weight_kg <= 0:
            logger.warning("Raw Wi-Fi record has invalid weight: %s", raw_weight)
            return None

        customer_id = record.get("customer_id")
        if not customer_id or customer_id == "unknown":
            logger.warning("Raw Wi-Fi record has no profile id; skipping unassigned weight")
            return None
        measurement_id = f"{customer_id}_{update_time}"

        return EufyMeasurement(
            measurement_id=measurement_id,
            customer_id=customer_id,
            device_id=record.get("device_id", "unknown"),
            timestamp=datetime.fromtimestamp(update_time, tz=timezone.utc),
            weight_kg=weight_kg,
            weight_only=True,
        )

    def _parse_record(self, record: dict) -> EufyMeasurement | None:
        scale_data = record.get("scale_data")
        if not scale_data:
            logger.warning("Record missing scale_data: %s", record)
            return None

        raw_weight = scale_data.get("weight")
        if raw_weight is None or raw_weight <= 0:
            logger.warning("Record has invalid weight: %s", raw_weight)
            return None

        weight_kg = raw_weight / 10.0  # Eufy returns weight in 0.1 kg units
        # create_time is the weigh-in; update_time is when the record was last
        # touched server-side. Eufy rewrites update_time in bulk on some
        # accounts (issue #56), which filed a whole backfill under one date.
        # create_time survives those rewrites, so ids stay stable too.
        weighed_at = record.get("create_time") or record.get("update_time", 0)
        customer_id = record.get("customer_id", "unknown")
        measurement_id = f"{customer_id}_{weighed_at}"

        return EufyMeasurement(
            measurement_id=measurement_id,
            customer_id=customer_id,
            device_id=record.get("device_id", "unknown"),
            timestamp=datetime.fromtimestamp(weighed_at, tz=timezone.utc),
            weight_kg=weight_kg,
            body_fat_pct=scale_data.get("body_fat"),
            muscle_mass_kg=scale_data.get("muscle_mass"),
            skeletal_muscle_mass_kg=scale_data.get("skeletal_muscle_mass"),
            water_pct=scale_data.get("water"),
            bone_mass_kg=scale_data.get("bone_mass"),
            bmr_kcal=scale_data.get("bmr"),
            visceral_fat_level=scale_data.get("visceral_fat"),
            metabolic_age=scale_data.get("body_age"),
            bmi=scale_data.get("bmi"),
        )

    def close(self) -> None:
        self._client.close()
