"""Configuration loaded from environment variables and an optional env file.

Lookup order (first wins): real environment, then ``$STRAVA2GARMIN_CONFIG``
or ``~/.config/strava2garmin/config.env``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

DEFAULT_CONFIG_FILE = Path("~/.config/strava2garmin/config.env").expanduser()
DEFAULT_DATA_DIR = Path("~/.local/share/strava2garmin").expanduser()
CONFIG_FILE = Path(os.environ.get("STRAVA2GARMIN_CONFIG", DEFAULT_CONFIG_FILE)).expanduser()


def set_config_values(path: Path, values: dict[str, str]) -> None:
    """Set KEY=value lines in the env file, replacing existing keys, keeping the rest."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    remaining = dict(values)
    out = []
    for line in lines:
        key = line.split("=", 1)[0].strip().lstrip("#").strip()
        if key in remaining and "=" in line:
            out.append(f"{key}={remaining.pop(key)}")
        else:
            out.append(line)
    out.extend(f"{k}={v}" for k, v in remaining.items())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    path.chmod(0o600)


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _split(value: str) -> list[str]:
    return [v.strip() for v in value.split(",") if v.strip()]


def _bool(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Config:
    strava_client_id: str = ""
    strava_client_secret: str = ""
    strava_redirect_port: int = 8721
    garmin_email: str = ""
    data_dir: Path = DEFAULT_DATA_DIR
    # Only sync activities that started on or after this date.
    sync_since: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc) - timedelta(days=7)
    )
    # Re-scan this many days before the last synced activity, so activities
    # uploaded late to Strava (start time older than the cursor) are not missed.
    lookback_days: int = 3
    # Strava sport_type values to sync (empty = all).
    sport_types: list[str] = field(default_factory=list)
    # Skip activities whose Strava device name contains one of these
    # (case-insensitive). Garmin recordings are already in Garmin Connect.
    skip_devices: list[str] = field(default_factory=lambda: ["Garmin"])
    # If set, only sync activities whose device name contains one of these.
    only_devices: list[str] = field(default_factory=list)
    # Write the FIT file as if recorded by a Garmin Edge, so Garmin Connect
    # computes Training Effect / Training Load. On by default.
    spoof_garmin_device: bool = True
    # Copy Strava name and description to the Garmin activity.
    copy_name: bool = True
    # Skip the upload when Garmin already has the same workout (e.g. also
    # recorded on the watch): start within this many minutes, similar duration
    # and average HR. 0 disables the check.
    dedup_window_min: int = 75
    # Local port of the webhook receiver (`strava2garmin serve`).
    webhook_port: int = 8480
    # How Strava reaches the receiver. "cloudflared": start a Cloudflare quick
    # tunnel and (re)subscribe at every start. "none": use WEBHOOK_PUBLIC_URL
    # (must be https without a port: Strava rejects URLs with a port).
    webhook_tunnel: str = "cloudflared"
    webhook_public_url: str = ""

    @property
    def strava_token_file(self) -> Path:
        return self.data_dir / "strava_token.json"

    @property
    def garmin_token_dir(self) -> Path:
        return self.data_dir / "garmin"

    @property
    def state_file(self) -> Path:
        return self.data_dir / "state.json"

    @property
    def fit_dir(self) -> Path:
        return self.data_dir / "fit"

    @classmethod
    def load(cls) -> "Config":
        env = {**_read_env_file(CONFIG_FILE), **os.environ}
        cfg = cls()
        get = env.get
        cfg.strava_client_id = get("STRAVA_CLIENT_ID", "")
        cfg.strava_client_secret = get("STRAVA_CLIENT_SECRET", "")
        if get("STRAVA_REDIRECT_PORT"):
            cfg.strava_redirect_port = int(get("STRAVA_REDIRECT_PORT"))
        cfg.garmin_email = get("GARMIN_EMAIL", "")
        if get("STRAVA2GARMIN_HOME"):
            cfg.data_dir = Path(get("STRAVA2GARMIN_HOME")).expanduser()
        if get("SYNC_SINCE"):
            d = date.fromisoformat(get("SYNC_SINCE"))
            cfg.sync_since = datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
        if get("LOOKBACK_DAYS"):
            cfg.lookback_days = int(get("LOOKBACK_DAYS"))
        if "SPORT_TYPES" in env:
            cfg.sport_types = _split(env["SPORT_TYPES"])
        if "SKIP_DEVICES" in env:
            cfg.skip_devices = _split(env["SKIP_DEVICES"])
        if "ONLY_DEVICES" in env:
            cfg.only_devices = _split(env["ONLY_DEVICES"])
        if "SPOOF_GARMIN_DEVICE" in env:
            cfg.spoof_garmin_device = _bool(env["SPOOF_GARMIN_DEVICE"])
        if get("WEBHOOK_PORT"):
            cfg.webhook_port = int(get("WEBHOOK_PORT"))
        if get("WEBHOOK_TUNNEL"):
            cfg.webhook_tunnel = get("WEBHOOK_TUNNEL").strip().lower()
        if get("WEBHOOK_PUBLIC_URL"):
            cfg.webhook_public_url = get("WEBHOOK_PUBLIC_URL")
        if get("DEDUP_WINDOW_MIN"):
            cfg.dedup_window_min = int(get("DEDUP_WINDOW_MIN"))
        if "COPY_NAME" in env:
            cfg.copy_name = _bool(env["COPY_NAME"])
        return cfg

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.garmin_token_dir, self.fit_dir):
            d.mkdir(parents=True, exist_ok=True)
            d.chmod(0o700)
