"""Garmin Connect login and FIT import, on top of python-garminconnect."""

from __future__ import annotations

import getpass
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)
from garminconnect.exceptions import GarminConnectConsentRequiredError

log = logging.getLogger(__name__)

# Garmin's "Duplicate Activity." failure code in import results.
DUPLICATE_CODE = 202


class GarminError(Exception):
    pass


class GarminTransientError(GarminError):
    """Network / rate-limit trouble: stop this run, retry later."""


@dataclass
class ImportResult:
    status: str  # "uploaded" | "duplicate" | "failed"
    garmin_id: int | None = None
    message: str = ""


def login_interactive(email: str, token_dir: Path) -> None:
    email = email or input("Garmin email: ").strip()
    password = getpass.getpass("Garmin password: ")
    api = Garmin(email, password, prompt_mfa=lambda: input("Garmin MFA code: ").strip())
    try:
        api.login(str(token_dir))
    except GarminConnectAuthenticationError as e:
        raise GarminError(f"Garmin login failed: {e}") from e
    _dump(api, token_dir)
    print(f"Logged in to Garmin Connect as {api.get_full_name() or email}.")
    try:
        if not api.has_upload_consent():
            print(
                "\nWarning: this Garmin account has not granted upload consent, so imports "
                "will be refused.\nAccept it in Garmin Connect (Settings > Data > Upload), "
                "or answer 'y' to grant it now."
            )
            if input("Grant upload consent now? [y/N] ").strip().lower() == "y":
                api.grant_upload_consent()
                print("Upload consent granted.")
    except Exception as e:  # consent check is best-effort
        log.debug("Could not check upload consent: %s", e)


def _garmin_start(activity: dict[str, Any]) -> datetime | None:
    raw = activity.get("startTimeGMT")
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace(" ", "T")).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _dump(api: Garmin, token_dir: Path) -> None:
    try:
        api.client.dump(str(token_dir))
    except Exception as e:
        log.debug("Token dump skipped: %s", e)
    for f in token_dir.glob("*"):
        f.chmod(0o600)


class GarminClient:
    def __init__(self, token_dir: Path):
        self.token_dir = token_dir
        self.api = Garmin()
        try:
            self.api.login(str(token_dir))
        except GarminConnectAuthenticationError as e:
            raise GarminError(
                f"Garmin session invalid or expired ({e}). Run: strava2garmin auth-garmin"
            ) from e
        except (GarminConnectConnectionError, GarminConnectTooManyRequestsError) as e:
            raise GarminTransientError(f"Garmin login failed: {e}") from e
        _dump(self.api, token_dir)

    def import_fit(self, path: Path) -> ImportResult:
        try:
            res: dict[str, Any] = self.api.import_activity(str(path))
        except GarminConnectConsentRequiredError as e:
            raise GarminError(
                "Garmin refused the upload: upload consent missing. "
                "Run: strava2garmin auth-garmin"
            ) from e
        except GarminConnectTooManyRequestsError as e:
            raise GarminTransientError(str(e)) from e
        except GarminConnectConnectionError as e:
            if "duplicate" in str(e).lower():
                return ImportResult("duplicate", message=str(e))
            raise GarminTransientError(str(e)) from e

        detail = res.get("detailedImportResult") or {}
        for ok in detail.get("successes") or []:
            gid = ok.get("internalId")
            return ImportResult("uploaded", garmin_id=int(gid) if gid else None)
        messages = [
            m for f in detail.get("failures") or [] for m in (f.get("messages") or [])
        ]
        if any(m.get("code") == DUPLICATE_CODE for m in messages):
            gid = next((f.get("internalId") for f in detail.get("failures") or [] if f.get("internalId")), None)
            return ImportResult("duplicate", garmin_id=gid, message="Duplicate Activity")
        if res.get("status") == "failed":
            text = "; ".join(str(m.get("content")) for m in messages) or "unknown error"
            return ImportResult("failed", message=text)
        # Accepted but processed asynchronously: no id yet.
        return ImportResult("uploaded")

    def activities_around(self, start: datetime, days: int = 1) -> list[dict[str, Any]]:
        """Garmin activities from ``days`` before to ``days`` after ``start``."""
        lo = (start - timedelta(days=days)).date().isoformat()
        hi = (start + timedelta(days=days)).date().isoformat()
        try:
            return self.api.get_activities_by_date(lo, hi) or []
        except GarminConnectTooManyRequestsError as e:
            raise GarminTransientError(str(e)) from e
        except GarminConnectConnectionError as e:
            raise GarminTransientError(f"Could not list Garmin activities: {e}") from e

    def find_same_session(self, start: datetime, duration_s: float, avg_hr: float | None,
                          window_min: int) -> dict[str, Any] | None:
        """Find an existing Garmin activity that is very likely the same workout.

        Indoor apps and watches often disagree on the start time (MyWhoosh can be
        off by an hour), so this matches on a start window plus similar
        duration and average heart rate rather than on the exact start.
        """
        for a in self.activities_around(start):
            a_start = _garmin_start(a)
            if a_start is None:
                continue
            if abs((a_start - start).total_seconds()) > window_min * 60:
                continue
            a_dur = a.get("duration") or a.get("elapsedDuration") or 0
            if not a_dur or abs(a_dur - duration_s) > 0.1 * max(a_dur, duration_s):
                continue
            a_hr = a.get("averageHR")
            if avg_hr and a_hr and abs(a_hr - avg_hr) > 5:
                continue
            return a
        return None

    def find_by_start(self, start: datetime, attempts: int = 10, delay_s: float = 3.0) -> int | None:
        """Wait for an asynchronously imported activity to appear; return its id."""
        for i in range(attempts):
            for a in self.activities_around(start, days=0):
                a_start = _garmin_start(a)
                if a_start is not None and abs((a_start - start).total_seconds()) <= 2:
                    return int(a["activityId"])
            if i < attempts - 1:
                time.sleep(delay_s)
        return None

    def set_metadata(self, garmin_id: int, name: str, description: str) -> None:
        try:
            if name:
                self.api.set_activity_name(str(garmin_id), name)
            if description:
                self.api.set_activity_description(str(garmin_id), description)
        except Exception as e:  # metadata is nice-to-have
            log.warning("Could not set name/description on Garmin activity %s: %s", garmin_id, e)
