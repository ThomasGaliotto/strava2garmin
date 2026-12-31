"""Strava webhook receiver: sync an activity as soon as Strava announces it.

Strava POSTs a tiny event (ids only) for every activity create/update/delete.
The server answers immediately and a worker thread does the actual sync, so
Strava's 2-second response deadline is always met. The periodic timer keeps
running as a safety net for any event that gets lost.
"""

from __future__ import annotations

import json
import logging
import queue
import re
import secrets
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .config import Config
from .garmin import GarminClient
from .state import State
from .strava import StravaClient
from .sync import run, sync_lock

log = logging.getLogger(__name__)

WEBHOOK_PATH = "/strava/webhook"
# Strava fires the event once the upload is processed; give it a moment anyway.
CREATE_DELAY_S = 15
MAX_QUEUE = 100


def verify_token(cfg: Config) -> str:
    path = cfg.data_dir / "webhook_verify_token"
    if not path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(secrets.token_urlsafe(24))
        path.chmod(0o600)
    return path.read_text().strip()


def _subscription_file(cfg: Config):
    return cfg.data_dir / "webhook_subscription.json"


def saved_subscription_id(cfg: Config) -> int | None:
    f = _subscription_file(cfg)
    if f.is_file():
        return json.loads(f.read_text()).get("id")
    return None


def save_subscription(cfg: Config, sub: dict[str, Any] | None) -> None:
    f = _subscription_file(cfg)
    if sub is None:
        f.unlink(missing_ok=True)
    else:
        f.write_text(json.dumps(sub, indent=2))


def handle_event(cfg: Config, event: dict[str, Any]) -> None:
    """Process one Strava event (runs in the worker thread)."""
    kind, aspect = event.get("object_type"), event.get("aspect_type")
    object_id = event.get("object_id")
    if kind == "athlete":
        if (event.get("updates") or {}).get("authorized") == "false":
            log.warning("Strava access was revoked by the athlete; run auth-strava again.")
        return
    if kind != "activity" or not object_id:
        return

    if aspect == "create":
        time.sleep(CREATE_DELAY_S)
        log.info("Webhook: new Strava activity %s", object_id)
        report = run(cfg, only_id=int(object_id))
        log.info("Webhook sync done: %s", report.summary())
    elif aspect == "update":
        updates = event.get("updates") or {}
        if "title" not in updates and "description" not in updates:
            return
        with sync_lock(cfg):
            entry = State(cfg.state_file).activities.get(str(object_id)) or {}
            garmin_id = entry.get("garmin_id")
            if entry.get("status") != "uploaded" or not garmin_id or not cfg.copy_name:
                return
            log.info("Webhook: Strava activity %s renamed, updating Garmin %s", object_id, garmin_id)
            GarminClient(cfg.garmin_token_dir).set_metadata(
                int(garmin_id), updates.get("title", ""), updates.get("description", "")
            )
    elif aspect == "delete":
        # Deleting on Garmin is irreversible; leave that to the user.
        log.info("Webhook: Strava activity %s deleted (Garmin copy kept)", object_id)


def serve(cfg: Config, host: str = "127.0.0.1") -> None:
    cfg.ensure_dirs()
    token = verify_token(cfg)
    events: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=MAX_QUEUE)

    def worker() -> None:
        while True:
            event = events.get()
            try:
                handle_event(cfg, event)
            except Exception:
                log.exception("Webhook event failed: %s", event)
            finally:
                events.task_done()

    threading.Thread(target=worker, daemon=True, name="webhook-worker").start()

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, code: int, body: dict[str, Any] | None = None) -> None:
            data = json.dumps(body or {}).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802 - subscription validation
            url = urlparse(self.path)
            if url.path != WEBHOOK_PATH:
                return self._reply(404)
            qs = {k: v[0] for k, v in parse_qs(url.query).items()}
            if qs.get("hub.mode") == "subscribe" and secrets.compare_digest(
                qs.get("hub.verify_token", ""), token
            ):
                log.info("Webhook subscription validated by Strava")
                return self._reply(200, {"hub.challenge": qs.get("hub.challenge", "")})
            return self._reply(403)

        def do_POST(self) -> None:  # noqa: N802 - event delivery
            if urlparse(self.path).path != WEBHOOK_PATH:
                return self._reply(404)
            try:
                length = min(int(self.headers.get("Content-Length") or 0), 64 * 1024)
                event = json.loads(self.rfile.read(length) or b"{}")
            except (ValueError, json.JSONDecodeError):
                return self._reply(400)
            # Strava does not sign events: only accept our own subscription.
            expected = saved_subscription_id(cfg)
            if expected is not None and event.get("subscription_id") != expected:
                log.warning("Ignoring event for unknown subscription %s", event.get("subscription_id"))
                return self._reply(200)
            try:
                events.put_nowait(event)
            except queue.Full:
                log.warning("Event queue full, dropping %s (the timer will catch up)", event)
            self._reply(200)

        def log_message(self, fmt: str, *args: Any) -> None:
            log.debug("http: " + fmt, *args)

    server = ThreadingHTTPServer((host, cfg.webhook_port), Handler)
    log.info("Webhook server listening on http://%s:%s%s", host, cfg.webhook_port, WEBHOOK_PATH)
    tunnel: subprocess.Popen[str] | None = None
    if cfg.webhook_tunnel == "cloudflared":
        tunnel, public_url = start_quick_tunnel(cfg.webhook_port)
        threading.Thread(target=_subscribe_when_ready, args=(cfg, public_url), daemon=True).start()
        threading.Thread(target=_watch_tunnel, args=(tunnel, server), daemon=True).start()
    elif cfg.webhook_public_url:
        threading.Thread(target=_subscribe_when_ready, args=(cfg, cfg.webhook_public_url), daemon=True).start()
    try:
        server.serve_forever()
    finally:
        server.server_close()
        if tunnel and tunnel.poll() is None:
            tunnel.terminate()
    if tunnel and tunnel.returncode not in (None, 0, -15):
        raise RuntimeError("cloudflared tunnel exited; restarting")


def start_quick_tunnel(port: int, timeout_s: int = 60) -> tuple[subprocess.Popen[str], str]:
    """Start a Cloudflare quick tunnel to the local port; return (process, public URL).

    Strava rejects callback URLs that carry a port, so Tailscale Funnel's
    8443/10000 cannot be used; a quick tunnel gives a plain https:// URL.
    """
    binary = shutil.which("cloudflared") or str(Path("~/.local/bin/cloudflared").expanduser())
    proc = subprocess.Popen(
        [binary, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
    )
    assert proc.stderr is not None
    deadline = time.time() + timeout_s
    for line in proc.stderr:
        m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
        if m:
            log.info("Cloudflare tunnel up: %s", m.group(0))
            # Keep draining stderr so cloudflared never blocks on a full pipe.
            threading.Thread(target=lambda: [None for _ in proc.stderr], daemon=True).start()
            return proc, m.group(0)
        if time.time() > deadline:
            break
    proc.terminate()
    raise RuntimeError("cloudflared did not report a public URL")


def _subscribe_when_ready(cfg: Config, public_url: str) -> None:
    # The quick tunnel's DNS can take a few seconds; Strava validates synchronously.
    for attempt in range(1, 11):
        time.sleep(5 if attempt == 1 else 10)
        try:
            sub = subscribe(cfg, public_url)
            log.info("Strava webhook subscribed (id %s): %s", sub.get("id"), sub["callback_url"])
            return
        except Exception as e:
            log.warning("Strava subscription attempt %d failed: %s", attempt, e)
    log.error("Could not subscribe the Strava webhook; the periodic timer still syncs.")


def _watch_tunnel(proc: subprocess.Popen[str], server: ThreadingHTTPServer) -> None:
    proc.wait()
    log.error("cloudflared exited with code %s; stopping so systemd restarts us", proc.returncode)
    server.shutdown()


def subscribe(cfg: Config, public_base_url: str) -> dict[str, Any]:
    strava = StravaClient(cfg.strava_client_id, cfg.strava_client_secret, cfg.strava_token_file)
    callback = public_base_url.rstrip("/") + WEBHOOK_PATH
    # Strava allows a single subscription per app: replace any existing one.
    for sub in strava.list_subscriptions():
        log.info("Removing existing subscription %s (%s)", sub.get("id"), sub.get("callback_url"))
        strava.delete_subscription(sub["id"])
    sub = strava.create_subscription(callback, verify_token(cfg))
    sub["callback_url"] = callback
    save_subscription(cfg, sub)
    return sub


def unsubscribe(cfg: Config) -> list[int]:
    strava = StravaClient(cfg.strava_client_id, cfg.strava_client_secret, cfg.strava_token_file)
    removed = []
    for sub in strava.list_subscriptions():
        strava.delete_subscription(sub["id"])
        removed.append(sub["id"])
    save_subscription(cfg, None)
    return removed


def status(cfg: Config) -> list[dict[str, Any]]:
    strava = StravaClient(cfg.strava_client_id, cfg.strava_client_secret, cfg.strava_token_file)
    return strava.list_subscriptions()
