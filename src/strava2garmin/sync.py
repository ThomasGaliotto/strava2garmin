"""One sync pass: list new Strava activities, rebuild FIT, import to Garmin."""

from __future__ import annotations

import fcntl
import logging
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

from .config import Config
from .fitbuild import BuildOptions, NoDataError, build_fit
from .garmin import GarminClient, GarminTransientError
from .state import State
from .strava import StravaClient, StravaError, StravaRateLimited

log = logging.getLogger(__name__)


@dataclass
class Report:
    uploaded: list[str] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    stopped_early: str = ""

    def summary(self) -> str:
        parts = [
            f"{len(self.uploaded)} uploaded",
            f"{len(self.duplicates)} already on Garmin",
            f"{len(self.skipped)} skipped",
            f"{len(self.errors)} errors",
        ]
        s = ", ".join(parts)
        if self.stopped_early:
            s += f" (stopped early: {self.stopped_early})"
        return s


def _label(a: dict[str, Any]) -> str:
    return f"{a.get('start_date_local', '')[:16]} {a.get('sport_type', '')} \"{a.get('name', '')}\" ({a['id']})"


def skip_reason(cfg: Config, summary: dict[str, Any], detail: dict[str, Any] | None = None) -> str | None:
    """Return why an activity should not be synced, or None to sync it."""
    if summary.get("manual"):
        return "manual entry (no recorded data)"
    if cfg.sport_types and summary.get("sport_type") not in cfg.sport_types:
        return f"sport type {summary.get('sport_type')} not in SPORT_TYPES"
    external_id = (summary.get("external_id") or "").lower()
    if external_id.startswith("garmin") and any("garmin" in d.lower() for d in cfg.skip_devices):
        return "recorded by a Garmin device (already in Garmin Connect)"
    if detail is not None:
        device = (detail.get("device_name") or "").lower()
        for d in cfg.skip_devices:
            if d.lower() in device:
                return f"device '{detail.get('device_name')}' is in SKIP_DEVICES"
        if cfg.only_devices and not any(d.lower() in device for d in cfg.only_devices):
            return f"device '{detail.get('device_name') or 'unknown'}' not in ONLY_DEVICES"
    return None


def process_one(cfg: Config, strava: StravaClient, garmin: GarminClient | None,
                state: State, summary: dict[str, Any], report: Report,
                dry_run: bool = False) -> None:
    sid = summary["id"]
    label = _label(summary)
    start_epoch = int(datetime.fromisoformat(summary["start_date"].replace("Z", "+00:00")).timestamp())

    reason = skip_reason(cfg, summary)
    detail = None
    if reason is None:
        detail = strava.get_activity(sid)
        reason = skip_reason(cfg, summary, detail)
    if reason:
        log.info("Skip %s: %s", label, reason)
        report.skipped.append(label)
        if not dry_run:
            state.record(sid, "skipped", start_epoch, reason=reason)
        return

    streams = strava.get_streams(sid)
    try:
        data = build_fit(detail, streams, BuildOptions(spoof_garmin_device=cfg.spoof_garmin_device))
    except NoDataError as e:
        log.info("Skip %s: %s", label, e)
        report.skipped.append(label)
        if not dry_run:
            state.record(sid, "skipped", start_epoch, reason=str(e))
        return
    except Exception as e:
        log.exception("Could not build FIT for %s", label)
        report.errors.append(f"{label}: {e}")
        if not dry_run:
            state.record(sid, "error", start_epoch, error=f"FIT build: {e}")
        return

    path = cfg.fit_dir / f"strava_{sid}.fit"
    path.write_bytes(data)
    if dry_run:
        log.info("[dry-run] Would upload %s -> %s (%d KB)", label, path, len(data) // 1024)
        report.uploaded.append(label)
        return

    assert garmin is not None
    start = datetime.fromtimestamp(start_epoch, timezone.utc)
    if cfg.dedup_window_min > 0:
        same = garmin.find_same_session(
            start, float(detail.get("elapsed_time") or 0),
            detail.get("average_heartrate"), cfg.dedup_window_min,
        )
        if same:
            log.info("Already on Garmin: %s matches \"%s\" (%s)", label,
                     same.get("activityName"), same.get("activityId"))
            report.duplicates.append(label)
            state.record(sid, "duplicate", start_epoch, garmin_id=same.get("activityId"),
                         reason=f"same session as Garmin activity {same.get('activityId')}")
            path.unlink(missing_ok=True)
            return

    result = garmin.import_fit(path)
    if result.status == "uploaded":
        if not result.garmin_id:
            # Garmin processes imports asynchronously; wait for the id.
            result.garmin_id = garmin.find_by_start(start)
        log.info("Uploaded %s -> Garmin %s", label, result.garmin_id or "(still processing)")
        report.uploaded.append(label)
        if cfg.copy_name and result.garmin_id:
            garmin.set_metadata(result.garmin_id, detail.get("name") or "", detail.get("description") or "")
        state.record(sid, "uploaded", start_epoch, garmin_id=result.garmin_id)
        path.unlink(missing_ok=True)
    elif result.status == "duplicate":
        log.info("Already on Garmin: %s", label)
        report.duplicates.append(label)
        state.record(sid, "duplicate", start_epoch, garmin_id=result.garmin_id)
        path.unlink(missing_ok=True)
    else:
        log.error("Garmin rejected %s: %s (file kept at %s)", label, result.message, path)
        report.errors.append(f"{label}: {result.message}")
        state.record(sid, "error", start_epoch, error=result.message)


@contextmanager
def sync_lock(cfg: Config) -> Iterator[None]:
    """Serialize syncs between the timer and the webhook server."""
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    with open(cfg.data_dir / "sync.lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def run(cfg: Config, since: datetime | None = None, only_id: int | None = None,
        dry_run: bool = False, force: bool = False) -> Report:
    with sync_lock(cfg):
        return _run(cfg, since, only_id, dry_run, force)


def _run(cfg: Config, since: datetime | None, only_id: int | None,
         dry_run: bool, force: bool) -> Report:
    cfg.ensure_dirs()
    state = State(cfg.state_file)
    if only_id is not None and not force and state.is_done(only_id):
        log.info("Strava activity %s already handled (%s)", only_id,
                 state.activities[str(only_id)]["status"])
        return Report()
    strava = StravaClient(cfg.strava_client_id, cfg.strava_client_secret, cfg.strava_token_file)
    garmin = None if dry_run else GarminClient(cfg.garmin_token_dir)
    report = Report()

    try:
        if only_id is not None:
            if force:
                state.forget(only_id)
            summary = strava.get_activity(only_id)
            process_one(cfg, strava, garmin, state, summary, report, dry_run)
            return report

        if since is None:
            floor = int(cfg.sync_since.timestamp())
            after = max(floor, state.cursor - int(timedelta(days=cfg.lookback_days).total_seconds()))
        else:
            after = int(since.timestamp())
        log.info("Listing Strava activities after %s", datetime.fromtimestamp(after).isoformat(timespec="minutes"))

        for summary in strava.iter_activities(after):
            if not force and state.is_done(summary["id"]):
                continue
            try:
                process_one(cfg, strava, garmin, state, summary, report, dry_run)
            except StravaRateLimited:
                raise
            except GarminTransientError:
                raise
            except StravaError as e:
                log.error("Strava error on %s: %s", _label(summary), e)
                report.errors.append(f"{_label(summary)}: {e}")
    except StravaRateLimited as e:
        report.stopped_early = str(e)
        log.warning("%s", e)
    except GarminTransientError as e:
        report.stopped_early = f"Garmin: {e}"
        log.warning("Garmin unavailable, will retry next run: %s", e)
    return report
