"""Minimal Strava API v3 client: OAuth, activity listing, details and streams."""

from __future__ import annotations

import json
import logging
import select
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qs, urlencode, urlparse

import requests

log = logging.getLogger(__name__)

API = "https://www.strava.com/api/v3"
AUTHORIZE_URL = "https://www.strava.com/oauth/authorize"
TOKEN_URL = "https://www.strava.com/oauth/token"
SCOPE = "read,activity:read_all"

STREAM_KEYS = [
    "time", "latlng", "distance", "altitude", "velocity_smooth",
    "heartrate", "cadence", "watts", "temp", "moving", "grade_smooth",
]


class StravaError(Exception):
    pass


class StravaRateLimited(StravaError):
    """Raised on HTTP 429. The run should stop and retry on the next schedule."""


class StravaAuthError(StravaError):
    pass


class StravaClient:
    def __init__(self, client_id: str, client_secret: str, token_file: Path):
        if not client_id or not client_secret:
            raise StravaAuthError(
                "STRAVA_CLIENT_ID / STRAVA_CLIENT_SECRET are not set in "
                "~/.config/strava2garmin/config.env (or $STRAVA2GARMIN_CONFIG). "
                "Run `strava2garmin auth-strava` to enter them."
            )
        self.client_id = client_id
        self.client_secret = client_secret
        self.token_file = token_file
        self.session = requests.Session()
        self._token: dict[str, Any] | None = None

    # ---- OAuth ---------------------------------------------------------

    def authorize_interactive(self, port: int) -> dict[str, Any]:
        """Run the OAuth code flow with a one-shot local callback server."""
        redirect_uri = f"http://localhost:{port}/callback"
        url = AUTHORIZE_URL + "?" + urlencode({
            "client_id": self.client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "approval_prompt": "auto",
            "scope": SCOPE,
        })
        result: dict[str, str] = {}
        done = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                qs = parse_qs(urlparse(self.path).query)
                if "code" in qs:
                    result["code"] = qs["code"][0]
                    result["scope"] = qs.get("scope", [""])[0]
                    body = "Strava connected. You can close this tab."
                else:
                    result["error"] = qs.get("error", ["unknown"])[0]
                    body = f"Authorization failed: {result['error']}"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(body.encode())
                done.set()

            def log_message(self, *args: Any) -> None:
                pass

        server = HTTPServer(("127.0.0.1", port), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        print("Open this URL to authorize Strava access:\n\n  " + url + "\n")
        try:
            webbrowser.open(url)
        except Exception:
            pass
        print("Waiting for the redirect (or paste the full redirected URL here)...")
        # Allow headless use: the user can paste the redirect URL instead.
        # Poll stdin with select() rather than a blocking input() thread, which
        # would keep the process from exiting once the browser redirect arrives.
        try:
            while not done.wait(0.3):
                if sys.stdin.isatty() and select.select([sys.stdin], [], [], 0)[0]:
                    self._parse_pasted_url(sys.stdin.readline(), result, done)
        finally:
            server.shutdown()
            server.server_close()

        if "code" not in result:
            raise StravaAuthError(f"Authorization failed: {result.get('error')}")
        if "activity:read_all" not in result.get("scope", "activity:read_all"):
            raise StravaAuthError("The 'activity:read_all' permission was not granted.")
        return self.exchange_code(result["code"])

    @staticmethod
    def _parse_pasted_url(line: str, result: dict[str, str], done: threading.Event) -> None:
        qs = parse_qs(urlparse(line.strip()).query)
        if "code" in qs and not done.is_set():
            result["code"] = qs["code"][0]
            result["scope"] = qs.get("scope", [""])[0]
            done.set()

    def exchange_code(self, code: str) -> dict[str, Any]:
        token = self._token_request({"grant_type": "authorization_code", "code": code})
        athlete = token.get("athlete") or {}
        log.info("Connected to Strava as %s %s", athlete.get("firstname", ""), athlete.get("lastname", ""))
        return token

    def _token_request(self, data: dict[str, str]) -> dict[str, Any]:
        resp = self.session.post(TOKEN_URL, data={
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            **data,
        }, timeout=30)
        if resp.status_code != 200:
            raise StravaAuthError(f"Token request failed ({resp.status_code}): {resp.text[:200]}")
        token = resp.json()
        self._save_token(token)
        return token

    def _save_token(self, token: dict[str, Any]) -> None:
        keep = {k: token[k] for k in ("access_token", "refresh_token", "expires_at") if k in token}
        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.token_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(keep, indent=2))
        tmp.chmod(0o600)
        tmp.replace(self.token_file)
        self._token = keep

    def _access_token(self) -> str:
        if self._token is None:
            if not self.token_file.is_file():
                raise StravaAuthError("Not connected to Strava. Run: strava2garmin auth-strava")
            self._token = json.loads(self.token_file.read_text())
        if self._token["expires_at"] - 300 < time.time():
            log.debug("Refreshing Strava access token")
            self._token_request({
                "grant_type": "refresh_token",
                "refresh_token": self._token["refresh_token"],
            })
        return self._token["access_token"]

    # ---- API -----------------------------------------------------------

    def _get(self, path: str, **params: Any) -> Any:
        resp = self.session.get(
            API + path,
            params=params,
            headers={"Authorization": f"Bearer {self._access_token()}"},
            timeout=60,
        )
        usage = resp.headers.get("X-RateLimit-Usage")
        if usage:
            log.debug("Strava rate limit usage %s / %s", usage, resp.headers.get("X-RateLimit-Limit"))
        if resp.status_code == 429:
            raise StravaRateLimited("Strava rate limit reached; will retry on next run.")
        if resp.status_code == 401:
            raise StravaAuthError("Strava rejected the token. Run: strava2garmin auth-strava")
        if resp.status_code == 404:
            raise StravaError(f"Not found: {path}")
        if resp.status_code >= 400:
            raise StravaError(f"GET {path} failed ({resp.status_code}): {resp.text[:200]}")
        return resp.json()

    def iter_activities(self, after_epoch: int) -> Iterator[dict[str, Any]]:
        """Yield summary activities started after ``after_epoch``, oldest first."""
        page = 1
        while True:
            batch = self._get("/athlete/activities", after=after_epoch, page=page, per_page=100)
            if not batch:
                return
            # With ``after``, Strava returns activities in ascending start order.
            yield from batch
            if len(batch) < 100:
                return
            page += 1

    # ---- Webhook subscriptions (authenticated with the app credentials) ----

    def _app_request(self, method: str, path: str, **data: Any) -> Any:
        creds = {"client_id": self.client_id, "client_secret": self.client_secret, **data}
        # Strava expects a form body for POST and query parameters for GET/DELETE.
        if method == "POST":
            resp = self.session.post(API + path, data=creds, timeout=30)
        else:
            resp = self.session.request(method, API + path, params=creds, timeout=30)
        if resp.status_code >= 400:
            raise StravaError(f"{method} {path} failed ({resp.status_code}): {resp.text[:300]}")
        return resp.json() if resp.content else None

    def list_subscriptions(self) -> list[dict[str, Any]]:
        return self._app_request("GET", "/push_subscriptions") or []

    def create_subscription(self, callback_url: str, verify_token: str) -> dict[str, Any]:
        """Strava validates ``callback_url`` with a GET before answering."""
        return self._app_request("POST", "/push_subscriptions",
                                 callback_url=callback_url, verify_token=verify_token)

    def delete_subscription(self, subscription_id: int) -> None:
        self._app_request("DELETE", f"/push_subscriptions/{subscription_id}")

    def get_activity(self, activity_id: int) -> dict[str, Any]:
        return self._get(f"/activities/{activity_id}", include_all_efforts="false")

    def get_streams(self, activity_id: int) -> dict[str, list[Any]]:
        """Return streams keyed by type, e.g. {"time": [...], "watts": [...]}."""
        try:
            raw = self._get(
                f"/activities/{activity_id}/streams",
                keys=",".join(STREAM_KEYS),
                key_by_type="true",
            )
        except StravaError as e:
            if str(e).startswith("Not found"):
                return {}
            raise
        return {k: v.get("data", []) for k, v in raw.items()}
