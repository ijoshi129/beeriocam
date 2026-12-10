# Capture host

Tooling that watches the Nintendo Switch HDMI feed and sends Mario Kart
World race results to the Beerio Kart Pro app.

`watch.py` opens the Genki ShadowCast as a webcam and shows the live feed
in a preview window. When it is pointed at a Beerio Kart Pro session, it
watches for end-of-race results panels and reads each player's finish
from the colour of their row, in local multiplayer, Mario Kart World
marks every human player's row with that player's fixed colour:

| Player | Colour |
|--------|--------|
| P1 | Yellow |
| P2 | Blue |
| P3 | Red |
| P4 | Green |

The rows are sorted by finishing position, so the colours top-to-bottom
are the race result. Detection is plain OpenCV colour matching, no vision
model, no API key, no network call. Each race posts to the app as
**proposed**; an admin reviews and confirms it on the session page.

Player numbers come from the order players were entered when the session
was created: the first player is P1, and so on. Enter players in
controller order and the mapping takes care of itself.

## Requirements

- Windows 11, macOS, or Linux.
- Python 3.11+ (Windows dev laptop has 3.14; on a Mac, `brew install
  python` or the python.org installer; on Linux, the distro's `python3`).
- On Linux, three system packages the bootstrap cannot install itself:
  `sudo apt install python3-venv python3-pip libgl1 libglib2.0-0`
  (the last two are what OpenCV loads at import time). The script says
  so if either is missing.
- A Genki ShadowCast plugged into a USB port, a USB 3 port (usually
  blue) is best, since 1080p needs the bandwidth.
- The Genki Arcade app **closed**. It locks the capture device.
- On macOS: the first run pops the camera-permission dialog for your
  terminal app, allow it. (Denied it by accident? System Settings →
  Privacy & Security → Camera.)
- On Linux: your user must be able to read `/dev/video*`. Most distros
  put desktop users in the `video` group already; if opening the device
  fails, `sudo usermod -aG video $USER` and log out and back in.
- For auto-capture: the Beerio Kart Pro app reachable on the LAN. Its
  capture token is shown behind the **📸 CAPTURE** button in the app.
  (A Groq or Gemini API key is only needed for the optional cloud fallback
  backends.)

### Switch 2 output settings

The ShadowCast tops out at 1080p with no HDR. On a Switch 2 set:

- System Settings → Display → **TV Resolution → 1080p**
- System Settings → Display → **HDR Output → Off**

At 4K or with HDR on, the preview window shows black.

## First-time setup

There is none. From this folder:

```
python watch.py        # macOS / Linux: python3 watch.py
```

The first run creates a `.venv` next to the script, installs the
dependencies into it (a few minutes, once), and relaunches itself
inside it. Every run after that starts immediately. If the environment
ever breaks, delete the `.venv` folder and run again.

No config file to edit either: the first run asks for the app's
address and the capture token (shown behind the app's **📸 CAPTURE**
button, admin login required) and writes them to `config.json` itself.
`config.json` holds secrets and is not committed.

The cloud fallback backends are the one thing still configured by hand:
set `model.backend` to `groq` or `gemini` in `config.json` and fill in
the matching `api_key`. The default `color` backend needs no keys.

## Running the watcher

```
python watch.py --list      # see the capture devices and their indices
python watch.py             # start the watcher
```

`watch.py` with no arguments auto-selects a device whose name contains
"ShadowCast". If it picks the wrong camera, find the right index with
`--list` and pass `--device N` (or `--name shadowcast`).

The terminal walks through three screens:

1. **Connect**: the app address and capture token. Filled in once,
   saved to `config.json`, and skipped automatically from then on (it
   only stops here again if the app cannot be reached).
2. **Sessions**: pick which session captured races attach to (or pass
   `--session ID` to skip it). While a tournament is running, its
   Switches are listed first: pick one and the watcher follows it all
   night (see below). The last entry runs a plain preview with capture
   off.
3. **Dashboard**: the live control panel, described below.

`--no-tui` swaps all of this for the old plain-terminal prompts, which
need a hand-filled `config.json` (copy `config.json.example`).

### macOS notes

- Capture uses AVFoundation automatically (`--backend avfoundation`);
  device auto-selection by name works the same.
- Inside the dashboard the preview window stays off, macOS only allows
  video windows on the app's main thread, which the dashboard occupies.
  Capture is unaffected; the dashboard shows everything, and
  `python3 watch.py --no-tui` shows the video feed when you need to
  point the camera or check the picture.
- `--formats` is Windows-only (it reads the DirectShow device graph).
  Use `--check` instead: it reports the negotiated mode and measures
  the real frame rate.

### Linux notes

- Capture uses Video4Linux automatically (`--backend v4l2`), and device
  numbering is straightforward: device N is `/dev/videoN`. `--list`
  skips the metadata nodes a capture stick also registers, so the
  numbers it prints are not always contiguous, that is normal.
- `--formats` is Windows-only. Use `v4l2-ctl --list-formats-ext -d
  /dev/videoN` (package `v4l-utils`) to see the modes the stick offers,
  and `--check` to see which one was negotiated.
- Over SSH, or on a machine with no desktop session, the preview window
  is skipped automatically and capture runs headless, the dashboard
  still shows everything.
- The capture beep uses `canberra-gtk-play`, `paplay`, or `aplay`,
  whichever exists; without them it falls back to the terminal bell.

## Tournaments: following a Switch

In a tournament every group and the Grand Final is its own session
with its own P1 to P4 roster, and the heat on a Switch changes through
the night. Instead of restarting the watcher for each one, pick
**follow Switch N** on the sessions screen (or pass `--tournament ID
--switch N`). The watcher then asks the app, with every heartbeat,
which heat is at the front of that Switch's queue, and re-points itself
when the answer changes: new roster, new place to post, and the
"capture live" badge moves with it. It carries on into the Grand Final
once the admin advances, and waits quietly whenever its Switch has
nothing to play.

- Switch numbers are the ones on the tournament page's run sheet. The
  watcher cannot tell which console it is plugged into, so pick the
  Switch its capture stick is actually on.
- It only changes heat between races, never while a race is being
  timed or a results panel is being read.
- A heat counts as finished once all its races have been captured,
  confirmed or not, so the next group can start racing before the
  admin has reviewed the last one.
- Renaming a player in the app reaches a following watcher by itself.
  A watcher attached to a single session still needs a restart.
- Players sit in the controller order the run sheet shows for their
  heat; the dashboard and the preview show the new roster the moment
  the watcher moves on.

## Capturing races

Once a session is selected, the watcher runs a cheap motion check on
every frame. When the screen goes mostly still, as it does when a
results panel appears, it reads every frame for the next moment and
takes the majority result, so a panel caught mid-animation cannot
produce a bad read. The frame it read is sent along with the race and
shown on the review card in the app.

If the panel showed fewer players than the session has, the race posts
flagged for review with the missing names called out, it never
auto-confirms. With auto-confirm enabled in the app (the CAPTURE
button), complete reads commit straight into the standings; the ✏️
button on a race reopens it if something was wrong.

During each race the watcher also times every lap: the split-screen
lap counters are tracked per quadrant, and the FINISH! banner closes
each player's final lap the moment they cross the line. The lap and
total times ride along with the race post and appear on the race card,
with the race's fastest lap highlighted. Set `lap_times` to `false` in
config.json to turn it off.

Tracks name themselves after being confirmed once: the watcher reads
the name tooltip on the course-select map (as a text image, no OCR,
no model) and sends it with the race. The first time a track is picked on
the confirm screen, the app files that tooltip as the track's
signature; from then on races on that track arrive with the track
already set. With auto-confirm on, a recognised track means the race
needs no touch at all.

Mario Kart World shows several similar panels after a race; only the
single-race result is captured. The Grand Prix total-standings panel,
the end-of-prix congratulations screen, and menus are recognised and
skipped (their rows lack the "+N" points column the race result has).

Races with CPUs enabled: the coloured rows still identify the human
players and their relative order, but the true positions (7th, 15th, …)
are not read, adjust them on the confirm screen if they matter.

### Controls

- `q` or `ESC`, quit.
- `s`, save a timestamped PNG into `screenshots/`.
- `r`, capture the current frame now (a manual override of auto-detect).
- Drag the window edges to resize it.

While capturing, the terminal becomes a live dashboard (pass `--no-tui`
for plain output):

- **watcher**: device, frame rate, detector state, last capture result.
- **players**: the session's roster as coloured P1–P4 chips.
- **settings**: pick with ↑/↓, adjust with ←/→; changes apply to the
  running watcher immediately. Press `w` to write them to config.json.
  `Show the preview window` turns the video window off entirely,
  capture keeps running, for game nights where an HDMI splitter already
  feeds the TV and nobody needs a second screen.
- **events**: what the watcher has been doing, newest at the bottom.

The preview window shows the same essentials over the video:

- Top-left: device, frame rate, detector state (`MOTION` / `STABLE`,
  colour-coded) and the last capture result.
- Bottom-left: the session's players as coloured P1–P4 chips, check it
  against the couch before racing.
- After a race posts, a banner with the finishing order appears for a
  few seconds and the laptop plays a short sound, so a successful
  capture is obvious without leaving the couch (the `Beep when a race
  posts` setting turns it off).

The `q` (quit), `s` (screenshot), and `r` (capture now) keys work in
both the dashboard and the preview window.

### Options

| Option | Purpose |
|--------|---------|
| `--list` | List capture devices by name and exit. |
| `--formats` | List the capture formats the selected device supports and exit (Windows only; use `--check`, or `v4l2-ctl` on Linux, elsewhere). |
| `--check` | Open the device, report the capture mode and measured frame rate, then exit (no window). |
| `--device N` | Open capture device by index. |
| `--name TEXT` | Open the first device whose name contains TEXT. |
| `--backend NAME` | OpenCV capture backend. Default: `dshow` on Windows, `avfoundation` on macOS, `v4l2` on Linux. |
| `--width` / `--height` / `--fps` | Requested capture mode. Default 1920x1080@30. |
| `--mirror` | Flip the preview horizontally. |
| `--session ID` | Attach captured races to this session (skips the prompt). |
| `--tournament ID` | Follow a Switch through this tournament, moving from heat to heat (skips the prompt). |
| `--switch N` | Which Switch to follow with `--tournament`. Default 1. |
| `--config PATH` | Use a config file other than `config.json`. |
| `--no-autodetect` | Don't auto-detect results screens; capture only on `r`. |

The script requests 1080p30 over MJPG. MJPG matters: it is the
compressed format that lets the stick deliver full resolution over USB.
A raw format such as YUY2 is bandwidth-limited and crawls at a few
frames per second. On startup the script prints the requested and the
actual capture mode; on Windows, if that line does not say MJPG, the
feed will be slow. (macOS negotiates the format itself and does not
always report a codec, there, trust the measured rate from `--check`
rather than the codec string.)

## Development tools

Both run offline against saved frames, no Switch needed:

```
python read_frame.py screenshots\some_capture.png   # what does the reader see?
python read_frame.py screenshots                    # ...in every saved frame
python test_color_reader.py                         # regression test over the archive
```

`test_color_reader.py` treats every PNG in `screenshots/` as a fixture:
known race-result frames must read exactly right, everything else must
be rejected. Run it after touching `vision/color_reader.py`.

If a different capture chain shifts the colours, remeasure them from a
saved results screen and override `model.color.hues` in `config.json`
(OpenCV hue ranges, 0–179, keyed by player number).

## Tuning the detector

If captures fire too often or never fire, adjust the settings in the
dashboard while watching the detector state react, then press `w` to
keep them. The same values live under `detector` in `config.json`:

- `stable_fraction`, how much of the screen must hold still to count as
  a static screen, from 0 to 1. A results screen keeps a large panel
  still even while karts animate in the background, so this is a
  fraction, not an all-or-nothing check. Lower it if results screens
  read as motion; raise it if gameplay triggers captures. The overlay
  shows the live "% still".
- `stable_seconds`, how long the screen must hold still before a
  capture.
- `rearm_seconds`, after a capture, how many seconds of continuous
  motion (a real new race) must pass before another capture can fire.
  This stops one results screen from being captured over and over.

## Troubleshooting

- **"Could not open it ... in use by another program"**: close the
  Genki Arcade app and any other preview window holding the device, then
  run again.
- **Black window**: on a Switch 2, set TV Resolution to 1080p and HDR
  Output to Off (see above). Otherwise check the console is powered on
  and the HDMI cable is seated in the ShadowCast. On a Mac, a black or
  dead feed is also what a denied camera permission looks like: System
  Settings → Privacy & Security → Camera, allow your terminal app, then
  restart the watcher.
- **Slow / choppy feed (a few frames per second)**: capture negotiated
  a raw format instead of MJPG. Run `python watch.py --check`: if the
  `Got:` line is not MJPG, run `python watch.py --formats` (Windows) or
  `v4l2-ctl --list-formats-ext -d /dev/videoN` (Linux) and pass a
  `--width`/`--height`/`--fps` that matches an MJPG line; on a Mac try a
  lower `--width`/`--height` or another USB port. A USB 3 port helps
  everywhere.
- **Wrong camera shown**: run `--list`, then pass `--device N`.
- **Linux: "Could not open device N" with the stick plugged in**: either
  another program holds it, or your user cannot read `/dev/videoN`. Check
  with `ls -l /dev/video*`; if the group is `video` and you are not in it,
  `sudo usermod -aG video $USER`, then log out and back in.
- **"Capture off, ..." on startup**: the watcher could not load the
  config or reach the app, so it is running as a plain preview. The
  message says which; fix `config.json` or the app, then restart.
- **Captures never post**: make sure the session has players entered in
  controller order, use the `r` key as a manual test on a results
  screen, and read the overlay's `capture:` line for the reason (for
  example "not a results screen").
- **A row reads as the wrong person**: the players were entered out of
  controller order when the session was created. Recreate the session
  with the right order (P1 first).

## Notes

`.venv/`, `screenshots/`, and `config.json` are local-only and not
committed.
