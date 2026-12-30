"""Build a Garmin-compatible FIT activity file from a Strava activity + streams.

Strava's API does not expose the original upload file, but it does expose
every recorded channel as a stream (time, GPS, distance, altitude, speed,
heart rate, cadence, power, temperature). This module rebuilds a complete
FIT activity from those streams: records, timer events, laps (from Strava
laps), one session with full summary metrics, and the activity message.
"""

from __future__ import annotations

import statistics
import zlib
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Sequence

from fit_tool.fit_file_builder import FitFileBuilder
from fit_tool.profile.messages.activity_message import ActivityMessage
from fit_tool.profile.messages.device_info_message import DeviceInfoMessage
from fit_tool.profile.messages.event_message import EventMessage
from fit_tool.profile.messages.file_id_message import FileIdMessage
from fit_tool.profile.messages.lap_message import LapMessage
from fit_tool.profile.messages.record_message import RecordMessage
from fit_tool.profile.messages.session_message import SessionMessage
from fit_tool.profile.profile_type import (
    Activity,
    Event,
    EventType,
    FileType,
    GarminProduct,
    LapTrigger,
    Manufacturer,
    SessionTrigger,
    Sport,
    SubSport,
)

FIT_EPOCH_S = 631065600  # 1989-12-31T00:00:00Z
# A pause longer than this (seconds) between two samples becomes a timer
# stop/start pair, so Garmin's timer time matches the recording.
MIN_PAUSE_S = 10

# Strava sport_type -> (FIT sport, FIT sub_sport)
SPORT_MAP: dict[str, tuple[Sport, SubSport]] = {
    "Ride": (Sport.CYCLING, SubSport.ROAD),
    "VirtualRide": (Sport.CYCLING, SubSport.VIRTUAL_ACTIVITY),
    "MountainBikeRide": (Sport.CYCLING, SubSport.MOUNTAIN),
    "GravelRide": (Sport.CYCLING, SubSport.GRAVEL_CYCLING),
    "EBikeRide": (Sport.E_BIKING, SubSport.GENERIC),
    "EMountainBikeRide": (Sport.CYCLING, SubSport.E_BIKE_MOUNTAIN),
    "Velomobile": (Sport.CYCLING, SubSport.RECUMBENT),
    "Handcycle": (Sport.CYCLING, SubSport.HAND_CYCLING),
    "Run": (Sport.RUNNING, SubSport.GENERIC),
    "TrailRun": (Sport.RUNNING, SubSport.TRAIL),
    "VirtualRun": (Sport.RUNNING, SubSport.VIRTUAL_ACTIVITY),
    "Walk": (Sport.WALKING, SubSport.GENERIC),
    "Hike": (Sport.HIKING, SubSport.GENERIC),
    "Swim": (Sport.SWIMMING, SubSport.GENERIC),
    "Rowing": (Sport.ROWING, SubSport.GENERIC),
    "VirtualRow": (Sport.ROWING, SubSport.INDOOR_ROWING),
    "Canoeing": (Sport.PADDLING, SubSport.GENERIC),
    "Kayaking": (Sport.KAYAKING, SubSport.GENERIC),
    "StandUpPaddling": (Sport.STAND_UP_PADDLEBOARDING, SubSport.GENERIC),
    "NordicSki": (Sport.CROSS_COUNTRY_SKIING, SubSport.GENERIC),
    "AlpineSki": (Sport.ALPINE_SKIING, SubSport.GENERIC),
    "BackcountrySki": (Sport.ALPINE_SKIING, SubSport.BACKCOUNTRY),
    "Snowboard": (Sport.SNOWBOARDING, SubSport.GENERIC),
    "Snowshoe": (Sport.SNOWSHOEING, SubSport.GENERIC),
    "InlineSkate": (Sport.INLINE_SKATING, SubSport.GENERIC),
    "IceSkate": (Sport.ICE_SKATING, SubSport.GENERIC),
    "RockClimbing": (Sport.ROCK_CLIMBING, SubSport.GENERIC),
    "WeightTraining": (Sport.TRAINING, SubSport.STRENGTH_TRAINING),
    "Workout": (Sport.TRAINING, SubSport.GENERIC),
    "HighIntensityIntervalTraining": (Sport.HIIT, SubSport.GENERIC),
    "Crossfit": (Sport.TRAINING, SubSport.CARDIO_TRAINING),
    "Yoga": (Sport.TRAINING, SubSport.YOGA),
    "Pilates": (Sport.TRAINING, SubSport.PILATES),
    "Elliptical": (Sport.FITNESS_EQUIPMENT, SubSport.ELLIPTICAL),
    "StairStepper": (Sport.FITNESS_EQUIPMENT, SubSport.STAIR_CLIMBING),
    "Golf": (Sport.GOLF, SubSport.GENERIC),
    "Surfing": (Sport.SURFING, SubSport.GENERIC),
    "Windsurf": (Sport.WINDSURFING, SubSport.GENERIC),
    "Kitesurf": (Sport.KITESURFING, SubSport.GENERIC),
    "Sail": (Sport.SAILING, SubSport.GENERIC),
    "Soccer": (Sport.SOCCER, SubSport.GENERIC),
    "Tennis": (Sport.TENNIS, SubSport.GENERIC),
}

VIRTUAL_SPORT_TYPES = {"VirtualRide", "VirtualRun", "VirtualRow"}


@dataclass
class BuildOptions:
    spoof_garmin_device: bool = False
    # Indoor platforms often write a constant, made-up temperature.
    drop_temperature_for_virtual: bool = True


class NoDataError(ValueError):
    """The activity has no time stream (e.g. a manual entry)."""


def sport_for(sport_type: str) -> tuple[Sport, SubSport]:
    return SPORT_MAP.get(sport_type, (Sport.GENERIC, SubSport.GENERIC))


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _valid(values: Sequence[Any] | None, i0: int, i1: int) -> list[float]:
    if not values:
        return []
    return [v for v in values[i0:i1 + 1] if v is not None]


def _avg(xs: list[float]) -> float | None:
    return sum(xs) / len(xs) if xs else None


def _normalized_power(watts: list[float], times: list[float]) -> float | None:
    """Coggan NP: 4th-root of the mean of 4th powers of a 30 s rolling average.

    Samples are resampled to 1 Hz (holding the previous value) so the result is
    correct for non-1 Hz recordings too.
    """
    if len(watts) < 30:
        return None
    t0 = int(times[0])
    series: list[float] = []
    j = 0
    for t in range(t0, int(times[-1]) + 1):
        while j + 1 < len(times) and times[j + 1] <= t:
            j += 1
        series.append(watts[j] or 0.0)
    if len(series) < 30:
        return None
    window = 30
    s = sum(series[:window])
    rolling = [s / window]
    for k in range(window, len(series)):
        s += series[k] - series[k - window]
        rolling.append(s / window)
    return (sum(r ** 4 for r in rolling) / len(rolling)) ** 0.25


@dataclass
class _Stats:
    start_s: float
    end_s: float
    timer_s: float
    distance: float | None
    avg_speed: float | None
    max_speed: float | None
    avg_hr: float | None
    max_hr: float | None
    min_hr: float | None
    avg_cad: float | None
    max_cad: float | None
    avg_power: float | None
    max_power: float | None
    np: float | None
    work_j: float | None
    ascent: float | None
    descent: float | None
    avg_temp: float | None
    max_temp: float | None
    min_temp: float | None
    min_alt: float | None
    max_alt: float | None


def _timer_seconds(times: list[float], i0: int, i1: int, pause: float) -> float:
    total = 0.0
    for k in range(i0 + 1, i1 + 1):
        dt = times[k] - times[k - 1]
        if dt <= pause:
            total += dt
    return total


def _stats(s: dict[str, list[Any]], i0: int, i1: int, pause: float) -> _Stats:
    times = s["time"]
    dist = s.get("distance")
    distance = None
    if dist and dist[i1] is not None and dist[i0] is not None:
        distance = max(0.0, dist[i1] - dist[i0])
    timer = _timer_seconds(times, i0, i1, pause)

    speeds = _valid(s.get("velocity_smooth"), i0, i1)
    hr = _valid(s.get("heartrate"), i0, i1)
    cad = [c for c in _valid(s.get("cadence"), i0, i1) if c > 0]  # Garmin default: zeros excluded
    watts_raw = s.get("watts") or []
    watts = _valid(watts_raw, i0, i1)
    temps = _valid(s.get("temp"), i0, i1)
    alts = _valid(s.get("altitude"), i0, i1)

    work = None
    if watts_raw:
        work = 0.0
        for k in range(i0 + 1, i1 + 1):
            dt = times[k] - times[k - 1]
            if dt <= pause and watts_raw[k] is not None:
                work += watts_raw[k] * dt

    ascent = descent = None
    if len(alts) > 1:
        ascent = descent = 0.0
        for a, b in zip(alts, alts[1:]):
            d = b - a
            if d > 0:
                ascent += d
            else:
                descent -= d

    avg_speed = (distance / timer) if (distance is not None and timer > 0) else _avg(speeds)
    np = None
    if watts:
        np = _normalized_power(
            [w if w is not None else 0.0 for w in watts_raw[i0:i1 + 1]], times[i0:i1 + 1]
        )
    return _Stats(
        start_s=times[i0], end_s=times[i1], timer_s=timer, distance=distance,
        avg_speed=avg_speed, max_speed=max(speeds) if speeds else None,
        avg_hr=_avg(hr), max_hr=max(hr) if hr else None, min_hr=min(hr) if hr else None,
        avg_cad=_avg(cad), max_cad=max(cad) if cad else None,
        avg_power=_avg(watts), max_power=max(watts) if watts else None, np=np,
        work_j=work, ascent=ascent, descent=descent,
        avg_temp=_avg(temps), max_temp=max(temps) if temps else None,
        min_temp=min(temps) if temps else None,
        min_alt=min(alts) if alts else None, max_alt=max(alts) if alts else None,
    )


def _apply_summary(msg: LapMessage | SessionMessage, st: _Stats, start_ms: int) -> None:
    msg.start_time = start_ms + int(st.start_s * 1000)
    msg.timestamp = start_ms + int(st.end_s * 1000)
    msg.total_elapsed_time = st.end_s - st.start_s
    msg.total_timer_time = st.timer_s
    if st.distance is not None:
        msg.total_distance = st.distance
    if st.avg_speed is not None:
        msg.avg_speed = st.avg_speed
        msg.enhanced_avg_speed = st.avg_speed
    if st.max_speed is not None:
        msg.max_speed = st.max_speed
        msg.enhanced_max_speed = st.max_speed
    if st.avg_hr is not None:
        msg.avg_heart_rate = round(st.avg_hr)
        msg.max_heart_rate = round(st.max_hr)
        if isinstance(msg, SessionMessage):
            msg.min_heart_rate = round(st.min_hr)
    if st.avg_cad is not None:
        msg.avg_cadence = round(st.avg_cad)
        msg.max_cadence = round(st.max_cad)
    if st.avg_power is not None:
        msg.avg_power = round(st.avg_power)
        msg.max_power = round(st.max_power)
    if st.np is not None:
        msg.normalized_power = round(st.np)
    if st.work_j is not None:
        msg.total_work = round(st.work_j)
    if st.ascent is not None:
        msg.total_ascent = round(st.ascent)
        msg.total_descent = round(st.descent)
    if st.avg_temp is not None:
        msg.avg_temperature = round(st.avg_temp)
        msg.max_temperature = round(st.max_temp)
    if st.max_alt is not None:
        msg.enhanced_max_altitude = st.max_alt
        msg.enhanced_min_altitude = st.min_alt


def _clean_streams(streams: dict[str, list[Any]], drop_temp: bool) -> dict[str, list[Any]]:
    s = {k: list(v) for k, v in streams.items() if v}
    n = len(s.get("time", []))
    # Strava streams should all have the time stream's length; drop any that don't.
    s = {k: v for k, v in s.items() if len(v) == n}
    if drop_temp:
        s.pop("temp", None)
    # A channel that is all zeros (e.g. no HR strap) is "not recorded".
    for key in ("heartrate", "cadence", "watts"):
        if key in s and not any(s[key]):
            del s[key]
    return s


def _laps_indices(activity: dict[str, Any], n: int) -> list[tuple[int, int, str]]:
    laps = []
    for lap in activity.get("laps") or []:
        i0, i1 = lap.get("start_index"), lap.get("end_index")
        if i0 is None or i1 is None:
            continue
        i0, i1 = max(0, int(i0)), min(n - 1, int(i1))
        if i1 > i0:
            laps.append((i0, i1, lap.get("name") or ""))
    laps.sort()
    # Must be contiguous and non-overlapping to be valid FIT laps.
    ok = bool(laps) and laps[0][0] <= 1 and laps[-1][1] >= n - 2
    for (_, a1, _), (b0, _, _) in zip(laps, laps[1:]):
        if b0 < a1 or b0 - a1 > 1:
            ok = False
    if not ok:
        return [(0, n - 1, "")]
    # Snap first/last to the full range.
    laps[0] = (0, laps[0][1], laps[0][2])
    laps[-1] = (laps[-1][0], n - 1, laps[-1][2])
    return laps


def build_fit(activity: dict[str, Any], streams: dict[str, list[Any]],
              options: BuildOptions | None = None) -> bytes:
    """Return FIT file bytes for a Strava DetailedActivity + its streams."""
    options = options or BuildOptions()
    sport_type = activity.get("sport_type") or activity.get("type") or ""
    is_virtual = sport_type in VIRTUAL_SPORT_TYPES or bool(activity.get("trainer"))
    s = _clean_streams(
        streams, drop_temp=is_virtual and options.drop_temperature_for_virtual
    )
    times: list[float] = s.get("time") or []
    if len(times) < 2:
        raise NoDataError("activity has no recorded time stream")

    start = _parse_time(activity["start_date"])
    start_ms = int(start.timestamp() * 1000)
    tz_offset = 0
    if activity.get("start_date_local"):
        local = _parse_time(activity["start_date_local"]).replace(tzinfo=None)
        tz_offset = int((local - start.replace(tzinfo=None)).total_seconds())

    diffs = [b - a for a, b in zip(times, times[1:]) if b > a]
    typical = statistics.median(diffs) if diffs else 1
    pause = max(MIN_PAUSE_S, 3 * typical)

    sport, sub_sport = sport_for(sport_type)
    if options.spoof_garmin_device:
        manufacturer = Manufacturer.GARMIN.value
        product = GarminProduct.EDGE_840.value
    else:
        manufacturer = Manufacturer.DEVELOPMENT.value
        product = 0
    # Stable per-activity serial so re-uploads look identical (Garmin dedupes).
    serial = zlib.crc32(str(activity.get("id", "")).encode()) or 1

    b = FitFileBuilder(auto_define=True, min_string_size=50)

    fid = FileIdMessage()
    fid.type = FileType.ACTIVITY
    fid.manufacturer = manufacturer
    fid.product = product
    fid.serial_number = serial
    fid.time_created = start_ms
    b.add(fid)

    dev = DeviceInfoMessage()
    dev.timestamp = start_ms
    dev.device_index = 0  # creator
    dev.manufacturer = manufacturer
    dev.product = product
    dev.serial_number = serial
    dev.software_version = 1.0
    b.add(dev)

    ev = EventMessage()
    ev.timestamp = start_ms
    ev.event = Event.TIMER
    ev.event_type = EventType.START
    b.add(ev)

    lat_lng = s.get("latlng")
    dist = s.get("distance")
    alt = s.get("altitude")
    spd = s.get("velocity_smooth")
    hr = s.get("heartrate")
    cad = s.get("cadence")
    pwr = s.get("watts")
    tmp = s.get("temp")
    grade = s.get("grade_smooth")

    for i, t in enumerate(times):
        ts = start_ms + int(t * 1000)
        if i > 0 and t - times[i - 1] > pause:
            stop = EventMessage()
            stop.timestamp = start_ms + int(times[i - 1] * 1000)
            stop.event = Event.TIMER
            stop.event_type = EventType.STOP_ALL
            b.add(stop)
            resume = EventMessage()
            resume.timestamp = ts
            resume.event = Event.TIMER
            resume.event_type = EventType.START
            b.add(resume)

        r = RecordMessage()
        r.timestamp = ts
        if lat_lng and lat_lng[i]:
            r.position_lat = lat_lng[i][0]
            r.position_long = lat_lng[i][1]
        if dist and dist[i] is not None:
            r.distance = dist[i]
        if alt and alt[i] is not None:
            r.enhanced_altitude = alt[i]
            r.altitude = alt[i]
        if spd and spd[i] is not None:
            r.enhanced_speed = spd[i]
            r.speed = spd[i]
        if hr and hr[i] is not None:
            r.heart_rate = int(hr[i])
        if cad and cad[i] is not None:
            r.cadence = int(cad[i])
        if pwr and pwr[i] is not None:
            r.power = int(pwr[i])
        if tmp and tmp[i] is not None:
            r.temperature = int(tmp[i])
        if grade and grade[i] is not None:
            r.grade = grade[i]
        b.add(r)

    end_ms = start_ms + int(times[-1] * 1000)
    ev = EventMessage()
    ev.timestamp = end_ms
    ev.event = Event.TIMER
    ev.event_type = EventType.STOP_ALL
    b.add(ev)

    laps = _laps_indices(activity, len(times))
    for idx, (i0, i1, _name) in enumerate(laps):
        lap = LapMessage()
        lap.message_index = idx
        lap.event = Event.LAP
        lap.event_type = EventType.STOP
        lap.lap_trigger = LapTrigger.SESSION_END if idx == len(laps) - 1 else LapTrigger.MANUAL
        lap.sport = sport
        lap.sub_sport = sub_sport
        _apply_summary(lap, _stats(s, i0, i1, pause), start_ms)
        if lat_lng and lat_lng[i0]:
            lap.start_position_lat, lap.start_position_long = lat_lng[i0]
        if lat_lng and lat_lng[i1]:
            lap.end_position_lat, lap.end_position_long = lat_lng[i1]
        b.add(lap)

    st = _stats(s, 0, len(times) - 1, pause)
    sess = SessionMessage()
    sess.message_index = 0
    sess.event = Event.SESSION
    sess.event_type = EventType.STOP
    sess.trigger = SessionTrigger.ACTIVITY_END
    sess.sport = sport
    sess.sub_sport = sub_sport
    sess.first_lap_index = 0
    sess.num_laps = len(laps)
    _apply_summary(sess, st, start_ms)
    # Prefer Strava's own summary values where it has them.
    if activity.get("distance") and st.distance is None:
        sess.total_distance = activity["distance"]
    if activity.get("total_elevation_gain") is not None and "altitude" in s:
        sess.total_ascent = round(activity["total_elevation_gain"])
    if activity.get("weighted_average_watts") and activity.get("device_watts", True):
        sess.normalized_power = round(activity["weighted_average_watts"])
    if activity.get("calories"):
        sess.total_calories = round(activity["calories"])
    elif activity.get("kilojoules"):
        # Cycling: kcal ~= kJ of mechanical work (~24% efficiency).
        sess.total_calories = round(activity["kilojoules"])
    if lat_lng and lat_lng[0]:
        sess.start_position_lat, sess.start_position_long = lat_lng[0]
    b.add(sess)

    act = ActivityMessage()
    act.timestamp = end_ms
    act.total_timer_time = st.timer_s
    act.num_sessions = 1
    act.type = Activity.MANUAL
    act.event = Event.ACTIVITY
    act.event_type = EventType.STOP
    act.local_timestamp = (end_ms // 1000) - FIT_EPOCH_S + tz_offset
    b.add(act)

    return b.build().to_bytes()
