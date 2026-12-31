# strava2garmin

Automatically syncs my **Strava** activities (MyWhoosh, Zwift, Rouvy, etc.) to
**Garmin Connect**, with all the data: GPS, altitude, speed, heart rate, cadence, power,
temperature, laps, and summaries (NP, work, calories, elevation gain).

## Why I built this

I ride indoors on **MyWhoosh**, which uploads my workouts to Strava but **not to Garmin
Connect**. So in Garmin my trainer sessions simply don't exist. My training load, training
status, recovery and history end up wrong, even though a large part of my volume happens
on MyWhoosh.

The existing options didn't work for me:

- **Manual export** (GPX from Strava, then import into Garmin): tedious, and Strava's GPX
  export drops power and cadence.
- [mywoosh2garmin](https://github.com/jdelrue/mywoosh2garmin): relies on MyWhoosh's
  private API and doesn't support Garmin MFA.
- [strava-activities-bulk-exporter-for-garmin-connect](https://github.com/ZeanQin/strava-activities-bulk-exporter-for-garmin-connect):
  scrapes Strava with a browser cookie, only produces GPX, and doesn't upload anything to
  Garmin.
- Scripts built on `garth` no longer work: the library is
  [deprecated](https://github.com/matin/garth) since Garmin changed its authentication.

So I wrote a small, clean tool. Strava is the hub (everything already lands there), and
the tool runs on its own every 15 minutes.

## How it works

```
Strava API (official OAuth)          Garmin Connect
  ├─ list new activities                 ▲
  ├─ details (name, laps, calories…)     │ .fit import (python-garminconnect)
  └─ streams (1 Hz: GPS, HR, W, rpm…)    │
            └──► rebuild a real FIT file ──────┘
```

1. The Strava API doesn't hand out the original file, but it does expose **every recorded
   channel** as *streams*. The tool rebuilds a complete FIT activity file from them:
   - per-second records;
   - timer events (pauses);
   - Strava laps;
   - a session with averages and maxima (HR, power, cadence, speed), normalized power,
     work (kJ), calories and elevation gain;
   - the right sport and sub-sport (a `VirtualRide` becomes *cycling / virtual_activity*).

   Averages are recomputed from the data (MyWhoosh FIT files often leave them empty), and
   the fake temperature written by indoor platforms is dropped.
2. Before uploading, the tool checks whether Garmin **already has the same workout**, for
   example because it was also recorded on the watch. It matches on a start time within
   ±75 min, a similar duration and the same average heart rate, because MyWhoosh start
   times can be off by an hour.
3. The FIT is sent through Garmin's **import** endpoint. Garmin treats it as an import and
   **does not push it back to Strava**, which avoids loops and duplicates.
4. Once Garmin has processed the import, the Strava name and description are copied to
   the Garmin activity.
5. A state file remembers what has already been handled.

**What is not synced:**

- activities recorded by a Garmin watch or bike computer, which are already in Garmin
  Connect (`SKIP_DEVICES` filter);
- manual Strava entries, which have no recorded data.

### How often?

Two complementary triggers:

- **Webhook (instant, optional):** Strava notifies the tool as soon as an activity is
  created, and it is synced within about 20 seconds. Renaming an activity on Strava also
  renames it on Garmin.
- **Timer (safety net):** a systemd timer runs a sync **every 15 minutes from 8:00 to
  22:00** and catches anything a webhook missed. A run with no new activity costs a single
  Strava API call, far below the limits (200 requests / 15 min, 2,000 / day).

A lock file makes sure the two never sync at the same time.

## Installation

Requires Python ≥ 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/ThomasGaliotto/strava2garmin.git
cd strava2garmin
uv tool install .
```

### 1. Create a Strava API application (free, 2 min)

At <https://www.strava.com/settings/api>:
- *Application Name*: anything (e.g. `strava2garmin personal`)
- *Website*: `http://localhost`
- *Authorization Callback Domain*: `localhost`

Then note the **Client ID** and **Client Secret** (click "Show").

### 2. Connect your accounts (once)

```bash
strava2garmin auth-strava   # asks for Client ID/Secret if missing, then opens the browser
strava2garmin auth-garmin   # email + password + MFA code if enabled
```

`auth-strava` stores the Client ID and Secret in `~/.config/strava2garmin/config.env`. You
can also fill that file yourself from [`config.env.example`](config.env.example).

The Garmin password is never stored: only session tokens are, in
`~/.local/share/strava2garmin/` (mode 600). On a machine without a browser, paste the
`http://localhost:8721/callback?code=…` URL that Strava redirects you to into the terminal.

### 3. Try it

```bash
strava2garmin sync --dry-run              # build FIT files without uploading
strava2garmin export 1234567890 -o a.fit  # export one activity as FIT
strava2garmin sync                        # upload for real
strava2garmin status
```

To backfill history: `strava2garmin sync --since 2026-01-01`.

### 4. Automate (every 15 min, 8:00–22:00)

```bash
mkdir -p ~/.config/systemd/user
cp systemd/strava2garmin.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now strava2garmin.timer
loginctl enable-linger "$USER"          # keep running without an open session
journalctl --user -u strava2garmin -f   # logs
```

Edit `OnCalendar=` in `strava2garmin.timer` to change the schedule. Without systemd
(Docker, Windows, macOS), `strava2garmin watch --interval 15` does the same in a loop.

### 5. Instant sync with the Strava webhook (optional)

Strava must be able to reach the receiver over **plain `https://` with no port**: it
rejects callback URLs like `https://host:8443/…`. Tailscale Funnel's 8443/10000 ports
therefore don't work for this.

By default `strava2garmin serve` starts a
[Cloudflare quick tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/do-more-with-tunnels/trycloudflare/)
(needs `cloudflared` on the `PATH` or in `~/.local/bin`). The tunnel URL changes on every
restart, so the tool re-subscribes the Strava webhook each time it starts. Events missed
during a restart are caught by the timer.

```bash
cp systemd/strava2garmin-webhook.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now strava2garmin-webhook.service
journalctl --user -u strava2garmin-webhook -f
strava2garmin webhook status    # current Strava subscription
```

If you have a stable public URL (a named Cloudflare tunnel, a reverse proxy), set
`WEBHOOK_TUNNEL=none` and `WEBHOOK_PUBLIC_URL=https://your.domain` instead.

The receiver only listens on `127.0.0.1:8480`. Strava events are not signed, so it only
accepts events carrying its own subscription id, and an event only triggers a sync of
your own activity through your own Strava token.

## Configuration

Everything lives in `~/.config/strava2garmin/config.env` (see
[`config.env.example`](config.env.example)):

| Variable | Default | Purpose |
|---|---|---|
| `SYNC_SINCE` | 7 days ago | Never go back before this date |
| `SPORT_TYPES` | all | e.g. `VirtualRide,Ride` |
| `SKIP_DEVICES` | `Garmin` | Skip activities recorded by these devices |
| `ONLY_DEVICES` | — | e.g. `MyWhoosh` to sync only MyWhoosh |
| `DEDUP_WINDOW_MIN` | `75` | Start-time window for duplicate detection (0 = off) |
| `WEBHOOK_TUNNEL` | `cloudflared` | `cloudflared` quick tunnel, or `none` |
| `WEBHOOK_PUBLIC_URL` | — | Stable https URL (no port) when `WEBHOOK_TUNNEL=none` |
| `WEBHOOK_PORT` | `8480` | Local port of the webhook receiver |
| `SPOOF_GARMIN_DEVICE` | `true` | See below |
| `COPY_NAME` | `true` | Copy the Strava title and description |

### `SPOOF_GARMIN_DEVICE`

With `true` (default), the FIT file claims to be recorded by a Garmin Edge 840, the same
trick other sync tools use in the hope that Garmin Connect computes **Training Effect**,
**training load** and **training status**. With `false`, the data is imported as is, with
a "development" manufacturer.

**In practice, Garmin Connect did not compute Training Effect or load for these imports
in my tests**, even with this option on. The raw data (power, HR, etc.) is all there, but
these sessions don't feed Garmin's training status yet.

## Development

```bash
uv venv && uv pip install -e '.[dev]'
.venv/bin/pytest
```

The tests check every generated FIT file with Garmin's official decoder
(`garmin-fit-sdk`): integrity, CRC, and the content of records, laps, session and events.

## Limitations

- The Strava API provides streams, not the original file, so exotic channels (L/R
  balance, cycling dynamics) don't come through.
- Garmin auth uses [python-garminconnect](https://github.com/cyberjunky/python-garminconnect),
  an unofficial library: if Garmin changes its login again, it will need an update
  (`uv tool upgrade strava2garmin`).
- Training Effect / load are not computed by Garmin for imported files (see above).
- This is personal use of my own data. Respect the
  [Strava API terms](https://www.strava.com/legal/api).

## License

MIT
