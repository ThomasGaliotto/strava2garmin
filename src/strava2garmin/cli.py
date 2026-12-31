"""Command line interface."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

from . import __version__
from .config import CONFIG_FILE, Config, set_config_values
from .fitbuild import BuildOptions, build_fit
from .garmin import GarminError, login_interactive
from .state import State
from .strava import StravaAuthError, StravaClient
from .sync import run


def _since(value: str) -> datetime:
    d = date.fromisoformat(value)
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)


def _prompt_strava_credentials(cfg: Config) -> None:
    """Ask for the Strava API app credentials and store them in the config file."""
    import getpass

    print(
        "Strava API credentials are not configured yet.\n"
        "Create an app at https://www.strava.com/settings/api\n"
        "  (Website: http://localhost, Authorization Callback Domain: localhost)\n"
        "then copy its Client ID and Client Secret (click 'Show').\n"
    )
    client_id = input("Client ID: ").strip()
    secret = getpass.getpass("Client Secret (hidden): ").strip()
    if not client_id.isdigit() or not secret:
        raise StravaAuthError("Client ID must be a number and Client Secret must not be empty.")
    set_config_values(CONFIG_FILE, {"STRAVA_CLIENT_ID": client_id, "STRAVA_CLIENT_SECRET": secret})
    cfg.strava_client_id, cfg.strava_client_secret = client_id, secret
    print(f"Saved to {CONFIG_FILE}\n")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="strava2garmin", description=__doc__)
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("auth-strava", help="connect your Strava account (OAuth)")
    sub.add_parser("auth-garmin", help="log in to Garmin Connect (supports MFA)")

    s = sub.add_parser("sync", help="sync new Strava activities to Garmin")
    s.add_argument("--since", type=_since, help="backfill from this date (YYYY-MM-DD)")
    s.add_argument("--id", type=int, help="sync a single Strava activity id")
    s.add_argument("--force", action="store_true", help="re-process activities already handled")
    s.add_argument("--dry-run", action="store_true", help="build FIT files, do not upload")

    w = sub.add_parser("watch", help="run sync forever, every N minutes")
    w.add_argument("--interval", type=int, default=15, help="minutes between runs (default 15)")

    e = sub.add_parser("export", help="write one Strava activity as a FIT file")
    e.add_argument("id", type=int)
    e.add_argument("-o", "--output", type=Path)

    sub.add_parser("status", help="show sync state")

    sub.add_parser("serve", help="run the Strava webhook receiver (instant sync)")
    wh = sub.add_parser("webhook", help="manage the Strava webhook subscription")
    wh_sub = wh.add_subparsers(dest="wh_cmd", required=True)
    whs = wh_sub.add_parser("subscribe", help="subscribe (the serve process must be reachable)")
    whs.add_argument("--url", required=True, help="public base URL, e.g. https://host.ts.net:10000")
    wh_sub.add_parser("unsubscribe", help="delete the subscription")
    wh_sub.add_parser("status", help="show the current subscription")

    args = p.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
        force=True,  # a dependency installs a WARNING-level root handler on import
    )
    for noisy in ("urllib3", "garminconnect", "curl_cffi"):
        logging.getLogger(noisy).setLevel(logging.WARNING if not args.verbose else logging.DEBUG)

    cfg = Config.load()
    cfg.ensure_dirs()
    try:
        if args.cmd == "auth-strava":
            if not cfg.strava_client_id or not cfg.strava_client_secret:
                _prompt_strava_credentials(cfg)
            StravaClient(cfg.strava_client_id, cfg.strava_client_secret, cfg.strava_token_file) \
                .authorize_interactive(cfg.strava_redirect_port)
            print("Strava connected.")
        elif args.cmd == "auth-garmin":
            login_interactive(cfg.garmin_email, cfg.garmin_token_dir)
        elif args.cmd == "sync":
            report = run(cfg, since=args.since, only_id=args.id, dry_run=args.dry_run, force=args.force)
            logging.info("Done: %s", report.summary())
            return 1 if report.errors and not report.uploaded else 0
        elif args.cmd == "watch":
            while True:
                try:
                    report = run(cfg)
                    logging.info("Done: %s", report.summary())
                except (StravaAuthError, GarminError):
                    raise
                except Exception:
                    logging.exception("Sync run failed")
                time.sleep(args.interval * 60)
        elif args.cmd == "export":
            strava = StravaClient(cfg.strava_client_id, cfg.strava_client_secret, cfg.strava_token_file)
            act = strava.get_activity(args.id)
            data = build_fit(act, strava.get_streams(args.id),
                             BuildOptions(spoof_garmin_device=cfg.spoof_garmin_device))
            out = args.output or Path(f"strava_{args.id}.fit")
            out.write_bytes(data)
            print(f"Wrote {out} ({len(data)} bytes)")
        elif args.cmd == "serve":
            from .webhook import serve
            serve(cfg)
        elif args.cmd == "webhook":
            from . import webhook
            if args.wh_cmd == "subscribe":
                sub = webhook.subscribe(cfg, args.url)
                print(f"Subscribed (id {sub.get('id')}): {sub['callback_url']}")
            elif args.wh_cmd == "unsubscribe":
                print(f"Removed subscriptions: {webhook.unsubscribe(cfg) or 'none'}")
            else:
                print(json.dumps(webhook.status(cfg), indent=2))
        elif args.cmd == "status":
            st = State(cfg.state_file)
            counts: dict[str, int] = {}
            for v in st.activities.values():
                counts[v["status"]] = counts.get(v["status"], 0) + 1
            print(json.dumps({
                "data_dir": str(cfg.data_dir),
                "strava_connected": cfg.strava_token_file.is_file(),
                "garmin_connected": any(cfg.garmin_token_dir.glob("*.json")),
                "cursor": datetime.fromtimestamp(st.cursor, timezone.utc).isoformat() if st.cursor else None,
                "counts": counts,
                "errors": {k: v.get("error") for k, v in st.activities.items() if v["status"] == "error"},
            }, indent=2))
    except (StravaAuthError, GarminError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    return 0
