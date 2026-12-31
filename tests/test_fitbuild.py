import math

import pytest
from garmin_fit_sdk import Decoder, Stream

from strava2garmin.config import Config
from strava2garmin.fitbuild import BuildOptions, NoDataError, build_fit
from strava2garmin.sync import skip_reason


def make_activity(n=1200, pause_at=600, pause_len=120, virtual=True):
    times, latlng, dist, alt, spd, hr, cad, watts, temp = [], [], [], [], [], [], [], [], []
    t = 0
    d = 0.0
    for i in range(n):
        if i == pause_at:
            t += pause_len
        times.append(t)
        v = 9 + math.sin(i / 50)
        d += v
        dist.append(round(d, 1))
        spd.append(round(v, 2))
        latlng.append([45.0 + i * 1e-5, 6.0 + i * 1e-5])
        alt.append(300 + 20 * math.sin(i / 200))
        hr.append(130 + i % 20)
        cad.append(0 if i % 100 == 0 else 88)
        watts.append(200 + (i % 30))
        temp.append(21)
        t += 1
    activity = {
        "id": 123456789,
        "name": "MyWhoosh - Test",
        "sport_type": "VirtualRide" if virtual else "Ride",
        "start_date": "2026-12-29T17:00:00Z",
        "start_date_local": "2026-12-29T18:00:00Z",
        "distance": d,
        "total_elevation_gain": 42.0,
        "calories": 650,
        "weighted_average_watts": 215,
        "device_watts": True,
        "device_name": "MyWhoosh",
        "laps": [
            {"start_index": 0, "end_index": 599, "name": "Lap 1"},
            {"start_index": 600, "end_index": n - 1, "name": "Lap 2"},
        ],
    }
    streams = {
        "time": times, "latlng": latlng, "distance": dist, "altitude": alt,
        "velocity_smooth": spd, "heartrate": hr, "cadence": cad, "watts": watts, "temp": temp,
    }
    return activity, streams


def decode(data: bytes):
    def dec():
        return Decoder(Stream.from_byte_array(bytearray(data)))

    assert dec().is_fit()
    assert dec().check_integrity()  # header + file CRC valid
    messages, errors = dec().read()
    assert not errors, errors
    return messages


def test_full_activity_roundtrip():
    activity, streams = make_activity()
    msgs = decode(build_fit(activity, streams))

    assert msgs["file_id_mesgs"][0]["type"] == "activity"
    recs = msgs["record_mesgs"]
    assert len(recs) == 1200
    r = recs[10]
    assert r["heart_rate"] == 140
    assert r["power"] == 210
    assert r["cadence"] == 88
    assert abs(r["position_lat"] / 11930464.71 - 45.0001) < 1e-4  # semicircles
    assert "temperature" not in r  # dropped for virtual rides

    sess = msgs["session_mesgs"][0]
    assert sess["sport"] == "cycling"
    assert sess["sub_sport"] == "virtual_activity"
    assert sess["num_laps"] == 2
    assert sess["normalized_power"] == 215
    assert sess["total_calories"] == 650
    assert sess["total_ascent"] == 42
    assert 205 <= sess["avg_power"] <= 220
    assert sess["avg_cadence"] == 88  # zeros excluded
    # 1200 samples at 1 s minus 1, plus a 120 s pause that is not timer time
    assert sess["total_elapsed_time"] == pytest.approx(1199 + 120)
    assert sess["total_timer_time"] == pytest.approx(1198)

    laps = msgs["lap_mesgs"]
    assert len(laps) == 2
    assert laps[0]["total_timer_time"] == pytest.approx(599)

    events = msgs["event_mesgs"]
    kinds = [(e["event"], e["event_type"]) for e in events if e["event"] == "timer"]
    assert kinds == [("timer", "start"), ("timer", "stop_all"), ("timer", "start"), ("timer", "stop_all")]

    act = msgs["activity_mesgs"][0]
    assert act["num_sessions"] == 1


def test_outdoor_keeps_temperature_and_spoof():
    activity, streams = make_activity(virtual=False)
    msgs = decode(build_fit(activity, streams, BuildOptions(spoof_garmin_device=True)))
    assert msgs["record_mesgs"][0]["temperature"] == 21
    assert msgs["file_id_mesgs"][0]["manufacturer"] == "garmin"
    assert msgs["session_mesgs"][0]["sub_sport"] == "road"


def test_missing_channels_and_bad_laps():
    activity, streams = make_activity(n=300, pause_at=-1)
    for k in ("latlng", "watts", "cadence", "temp"):
        streams.pop(k)
    streams["heartrate"] = [0] * 300  # strap not worn
    activity["laps"] = [{"start_index": 50, "end_index": 100}]  # not covering everything
    msgs = decode(build_fit(activity, streams))
    assert "power" not in msgs["record_mesgs"][0]
    assert "heart_rate" not in msgs["record_mesgs"][0]
    assert len(msgs["lap_mesgs"]) == 1


def test_no_streams():
    activity, _ = make_activity()
    with pytest.raises(NoDataError):
        build_fit(activity, {})


def test_skip_rules():
    cfg = Config()
    assert skip_reason(cfg, {"manual": True})
    assert skip_reason(cfg, {"external_id": "garmin_ping_123.fit"})
    assert skip_reason(cfg, {}, {"device_name": "Garmin Edge 840"})
    assert skip_reason(cfg, {}, {"device_name": "MyWhoosh"}) is None
    cfg.sport_types = ["VirtualRide"]
    assert skip_reason(cfg, {"sport_type": "Run"})
    cfg.sport_types = []
    cfg.only_devices = ["mywhoosh"]
    assert skip_reason(cfg, {}, {"device_name": "Zwift"})
    assert skip_reason(cfg, {}, {"device_name": "MyWhoosh"}) is None


def test_set_config_values(tmp_path):
    from strava2garmin.config import set_config_values

    f = tmp_path / "config.env"
    f.write_text("# comment\nSTRAVA_CLIENT_ID=\nSTRAVA_CLIENT_SECRET=\n#SYNC_SINCE=2026-01-01\n")
    set_config_values(f, {"STRAVA_CLIENT_ID": "42", "STRAVA_CLIENT_SECRET": "s3cr3t", "GARMIN_EMAIL": "a@b.c"})
    text = f.read_text()
    assert "STRAVA_CLIENT_ID=42\n" in text
    assert "STRAVA_CLIENT_SECRET=s3cr3t\n" in text
    assert "#SYNC_SINCE=2026-01-01" in text and "# comment" in text
    assert text.endswith("GARMIN_EMAIL=a@b.c\n")
    assert oct(f.stat().st_mode & 0o777) == "0o600"


def test_find_same_session():
    from datetime import datetime, timezone
    from strava2garmin.garmin import GarminClient

    class FakeApi:
        def get_activities_by_date(self, lo, hi):
            return [
                {"activityId": 1, "startTimeGMT": "2026-12-25 19:23:32", "duration": 3906, "averageHR": 136},
                {"activityId": 2, "startTimeGMT": "2026-12-26 11:01:48", "duration": 4091, "averageHR": 148},
            ]

    g = GarminClient.__new__(GarminClient)
    g.api = FakeApi()
    start = datetime(2026, 12, 25, 18, 24, 39, tzinfo=timezone.utc)
    assert g.find_same_session(start, 3854, 137, 75)["activityId"] == 1
    assert g.find_same_session(start, 3854, 120, 75) is None      # different HR
    assert g.find_same_session(start, 1800, 137, 75) is None      # different duration
    assert g.find_same_session(start, 3854, 137, 30) is None      # outside window
    assert g.find_by_start(datetime(2026, 12, 26, 11, 1, 48, tzinfo=timezone.utc), attempts=1) == 2
