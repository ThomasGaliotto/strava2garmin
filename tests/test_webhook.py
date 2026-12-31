import json
import socket
import threading
import time
import urllib.error
import urllib.request

import pytest

from strava2garmin import webhook
from strava2garmin.config import Config


@pytest.fixture
def server(tmp_path, monkeypatch):
    cfg = Config()
    cfg.data_dir = tmp_path
    cfg.webhook_tunnel = "none"  # never start a real tunnel in tests
    with socket.socket() as s:  # pick a free port for each test's server
        s.bind(("127.0.0.1", 0))
        cfg.webhook_port = s.getsockname()[1]
    received = []
    monkeypatch.setattr(webhook, "handle_event", lambda c, e: received.append(e))
    threading.Thread(target=webhook.serve, args=(cfg,), daemon=True).start()
    base = f"http://127.0.0.1:{cfg.webhook_port}{webhook.WEBHOOK_PATH}"
    for _ in range(50):
        try:
            urllib.request.urlopen(base.replace(webhook.WEBHOOK_PATH, "/x"), timeout=1)
        except urllib.error.HTTPError:
            break
        except OSError:
            time.sleep(0.05)
    return cfg, base, received


def get(url):
    try:
        with urllib.request.urlopen(url, timeout=3) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, None


def post(url, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=3) as r:
        return r.status


def wait_for(pred):
    for _ in range(50):
        if pred():
            return True
        time.sleep(0.05)
    return False


def test_validation_challenge(server):
    cfg, base, _ = server
    token = webhook.verify_token(cfg)
    code, body = get(f"{base}?hub.mode=subscribe&hub.verify_token={token}&hub.challenge=abc")
    assert code == 200 and body == {"hub.challenge": "abc"}
    code, _ = get(f"{base}?hub.mode=subscribe&hub.verify_token=wrong&hub.challenge=abc")
    assert code == 403


def test_events_queued_and_foreign_subscription_ignored(server):
    cfg, base, received = server
    webhook.save_subscription(cfg, {"id": 42})
    assert post(base, {"object_type": "activity", "aspect_type": "create",
                       "object_id": 1, "subscription_id": 99}) == 200
    assert post(base, {"object_type": "activity", "aspect_type": "create",
                       "object_id": 2, "subscription_id": 42}) == 200
    assert wait_for(lambda: len(received) >= 1)
    time.sleep(0.2)
    assert [e["object_id"] for e in received] == [2]


def test_sync_lock_is_exclusive(tmp_path):
    from strava2garmin.sync import sync_lock

    cfg = Config()
    cfg.data_dir = tmp_path
    order = []

    def hold():
        with sync_lock(cfg):
            order.append("a-in")
            time.sleep(0.3)
            order.append("a-out")

    t = threading.Thread(target=hold)
    t.start()
    time.sleep(0.1)
    with sync_lock(cfg):
        order.append("b-in")
    t.join()
    assert order == ["a-in", "a-out", "b-in"]
