"""Live preview and auto-capture for the Genki ShadowCast.

Opens the capture stick as a standard webcam and shows the incoming HDMI
feed in a window. When a Flask session and a config.json are available,
it also watches for Mario Kart World results screens, reads each player's
finish from their bar colour, and posts the race to the Beerio Kart Pro
app, where an admin reviews and confirms it.

Run `python watch.py --list` to see capture devices, then `python watch.py`
to open the preview. The first run creates a `.venv` next to this file and
installs the dependencies into it by itself, no manual setup needed.
"""

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

_HERE = Path(__file__).resolve().parent


def _bootstrap():
    """Make `python watch.py` work from a bare checkout.

    If the third-party packages already import (an activated venv, or a
    system-wide install), run as-is. Otherwise create `.venv` next to
    this file, install requirements.txt into it, and re-run this script
    with the venv's interpreter. Stdlib-only on purpose - it must run
    before anything is installed.
    """
    import importlib.util
    mods = ["cv2", "requests", "textual"]
    if os.name == "nt":
        mods.append("pygrabber")
    elif sys.platform == "darwin":
        mods.append("AVFoundation")
    missing = [m for m in mods if importlib.util.find_spec(m) is None]
    if not missing:
        return
    if os.environ.get("BEERIOCAM_BOOTSTRAPPED"):
        sys.exit("Still missing after install: " + ", ".join(missing)
                 + "\nDelete the .venv folder and run again.")

    venv_dir = _HERE / ".venv"
    venv_python = (venv_dir / "Scripts" / "python.exe" if os.name == "nt"
                   else venv_dir / "bin" / "python")
    if not venv_python.exists():
        print("First run - creating a Python environment in .venv ...")
        import venv
        try:
            venv.EnvBuilder(with_pip=True).create(venv_dir)
        except Exception as exc:
            hint = ""
            if sys.platform.startswith("linux"):
                # Debian/Ubuntu ship venv and pip as separate packages.
                hint = ("\nOn Debian or Ubuntu install them first:\n"
                        "    sudo apt install python3-venv python3-pip")
            sys.exit(f"Could not create .venv: {exc}{hint}")
        if not venv_python.exists():
            sys.exit("Could not create .venv - no interpreter at "
                     f"{venv_python}.")

    probe = ("import importlib.util as u, sys; "
             f"sys.exit(any(u.find_spec(m) is None for m in {mods!r}))")
    if subprocess.run([str(venv_python), "-c", probe]).returncode != 0:
        print("Installing dependencies (one-time, takes a few minutes) ...")
        subprocess.run([str(venv_python), "-m", "pip", "install",
                        "--upgrade", "pip", "--quiet"])
        install = subprocess.run(
            [str(venv_python), "-m", "pip", "install", "-r",
             str(_HERE / "requirements.txt")])
        if install.returncode != 0:
            sys.exit("pip install failed - see the output above.")

    env = dict(os.environ, BEERIOCAM_BOOTSTRAPPED="1")
    raise SystemExit(subprocess.call(
        [str(venv_python), str(_HERE / "watch.py"), *sys.argv[1:]], env=env))


_bootstrap()

try:
    import cv2
except ImportError as exc:
    # On a fresh Linux box OpenCV installs fine but cannot load
    # without a couple of system libraries.
    if sys.platform.startswith("linux"):
        sys.exit(f"Could not load OpenCV: {exc}\n"
                 "Install the libraries it needs:\n"
                 "    sudo apt install libgl1 libglib2.0-0")
    raise

WINDOW_NAME = "Beeriocam Capture - Phase 1"
SCREENSHOT_DIR = Path(__file__).resolve().parent / "screenshots"

DEFAULT_NAME = "ShadowCast"
DEFAULT_WIDTH = 1920
DEFAULT_HEIGHT = 1080
DEFAULT_FPS = 30

# Consecutive failed frame reads tolerated before treating the device as lost.
READ_RETRY_LIMIT = 30

# Capture backends differ per OS: DirectShow on Windows, AVFoundation
# on macOS, Video4Linux on Linux. "any" lets OpenCV pick, as a last resort.
BACKENDS = {"any": cv2.CAP_ANY}
if sys.platform == "win32":
    BACKENDS["dshow"] = cv2.CAP_DSHOW
    BACKENDS["msmf"] = cv2.CAP_MSMF
    DEFAULT_BACKEND = "dshow"
elif sys.platform == "darwin":
    BACKENDS["avfoundation"] = cv2.CAP_AVFOUNDATION
    DEFAULT_BACKEND = "avfoundation"
elif sys.platform.startswith("linux"):
    BACKENDS["v4l2"] = cv2.CAP_V4L2
    DEFAULT_BACKEND = "v4l2"
else:
    DEFAULT_BACKEND = "any"

# Internal marker: device opened but delivered no usable frames.
_OPEN_FAILED = "__OPEN_FAILED__"


class WatcherError(Exception):
    """A problem the user can act on, reported without a traceback."""


class UILink:
    """Shared state between the capture loop and the terminal dashboard.

    The capture loop runs in its own thread when the TUI is active; this
    object carries its stats out and the dashboard's commands in.
    """

    def __init__(self):
        self.stop = threading.Event()
        self.request_capture = False
        self.request_screenshot = False
        self.request_record_toggle = False
        self.recording = False     # set by the capture loop
        self.show_preview = True   # capture keeps running either way
        self.mode_line = ""
        self.fps = 0.0
        self.events = deque(maxlen=200)
        self.error = None
        self._logfile = open(Path(__file__).parent / "watcher.log",
                             "a", encoding="utf-8", buffering=1)

    def log(self, message):
        for line in str(message).splitlines():
            stamp = time.strftime("%H:%M:%S")
            self.events.append((stamp, line.strip()))
            self._logfile.write(f"{stamp} {line.strip()}\n")


def list_devices():
    """Return capture device names, positioned so that the index in this
    list is the index the platform's OpenCV backend expects."""
    if sys.platform == "win32":
        return _list_devices_windows()
    if sys.platform == "darwin":
        return _list_devices_macos()
    if sys.platform.startswith("linux"):
        return _list_devices_linux()
    raise WatcherError(
        "Listing devices by name is not supported on this platform. "
        "Pass --device N directly.")


def _list_devices_windows():
    """Device names in DirectShow order, via pygrabber."""
    try:
        from pygrabber.dshow_graph import FilterGraph
    except ImportError as exc:
        raise WatcherError(
            "pygrabber is not installed. Activate the venv and run:\n"
            "    pip install -r requirements.txt"
        ) from exc
    return list(FilterGraph().get_input_devices())


def _list_devices_macos():
    """Camera names in AVFoundation's own device order, which is the
    order OpenCV's AVFoundation backend indexes. system_profiler is
    only a fallback: its order is NOT guaranteed to match (seen
    reversed in practice), so it comes with a warning."""
    try:
        import AVFoundation as avf
        devices = list(avf.AVCaptureDevice.devicesWithMediaType_(
            avf.AVMediaTypeVideo))
        # OpenCV appends muxed devices after the video ones.
        devices += list(avf.AVCaptureDevice.devicesWithMediaType_(
            avf.AVMediaTypeMuxed))
        if devices:
            return [str(d.localizedName()) for d in devices]
    except Exception:
        pass
    print("Warning: could not read the camera list from AVFoundation; "
          "falling back to system_profiler, whose numbering may not "
          "match. If the wrong camera opens, pass --device N.")
    try:
        out = subprocess.run(
            ["system_profiler", "SPCameraDataType", "-json"],
            capture_output=True, text=True, timeout=15)
        cameras = json.loads(out.stdout).get("SPCameraDataType", [])
        return [c.get("_name", f"camera {i}")
                for i, c in enumerate(cameras)]
    except Exception:
        return []


def _list_devices_linux():
    """Camera names in /dev/videoN order, which is the order OpenCV's V4L2
    backend indexes: device N is /dev/videoN.

    A capture stick registers several nodes (video plus a metadata node),
    so each one is asked what it is with the V4L2 QUERYCAP ioctl and only
    real video-capture nodes are named. Gaps in the numbering are kept as
    blanks so the list index stays equal to the device index."""
    import fcntl
    import glob
    import struct

    # VIDIOC_QUERYCAP: _IOR('V', 0, struct v4l2_capability), 104 bytes.
    VIDIOC_QUERYCAP = 0x80685600
    CAP_VIDEO_CAPTURE = 0x00000001
    CAP_DEVICE_CAPS = 0x80000000

    nodes = {}
    for path in glob.glob("/dev/video*"):
        try:
            index = int(path[len("/dev/video"):])
        except ValueError:
            continue
        name = None
        try:
            fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
            try:
                buf = fcntl.ioctl(fd, VIDIOC_QUERYCAP, bytes(104))
            finally:
                os.close(fd)
            card, caps, device_caps = struct.unpack_from("16x32s36xII", buf)
            usable = device_caps if caps & CAP_DEVICE_CAPS else caps
            if not usable & CAP_VIDEO_CAPTURE:
                continue
            name = card.split(b"\x00")[0].decode("utf-8", "replace").strip()
        except (OSError, struct.error):
            # Busy or permission-denied node: fall back to its sysfs name
            # rather than hiding a device that may still be the right one.
            try:
                with open(f"/sys/class/video4linux/video{index}/name") as fh:
                    name = fh.read().strip()
            except OSError:
                continue
        nodes[index] = name or f"video{index}"

    if not nodes:
        return []
    return [nodes.get(i, "") for i in range(max(nodes) + 1)]


def print_device_list(devices):
    if not any(devices):
        print("No capture devices found.")
        print("Check the ShadowCast is plugged in (a USB 3 port is best).")
        return
    print("Available capture devices:")
    for index, name in enumerate(devices):
        if name:   # blanks are gaps in the numbering, not devices
            print(f"  [{index}] {name}")


def print_device_formats(index, device_name):
    """List the capture formats a device advertises to DirectShow.

    A slow preview almost always means capture negotiated a raw format
    instead of MJPG; this shows which MJPG modes are actually on offer.
    Windows-only: it reads the DirectShow device graph.
    """
    if sys.platform != "win32":
        hint = ("Run 'python watch.py --check' instead - it reports "
                "the negotiated mode and the measured frame rate.")
        if sys.platform.startswith("linux"):
            hint = (f"Run 'v4l2-ctl --list-formats-ext -d "
                    f"/dev/video{index}' instead (from the v4l-utils "
                    "package), or 'python watch.py --check' for the "
                    "negotiated mode and the measured frame rate.")
        raise WatcherError(
            "--formats reads the DirectShow device graph and is "
            "Windows-only.\n" + hint)
    try:
        from pygrabber.dshow_graph import FilterGraph
    except ImportError as exc:
        raise WatcherError(
            "pygrabber is not installed. Activate the venv and run:\n"
            "    pip install -r requirements.txt"
        ) from exc

    graph = FilterGraph()
    try:
        graph.add_video_input_device(index)
    except Exception as exc:  # pygrabber surfaces COM errors as plain Exception
        raise WatcherError(
            f"Could not open '{device_name}' to read its formats: {exc}\n"
            "Close the preview window and the Genki Arcade app, then retry."
        ) from exc

    formats = graph.get_input_device().get_formats()
    print(f"Device [{index}] {device_name} - {len(formats)} format(s):")
    for fmt in formats:
        subtype = str(fmt.get("media_type_str", "?"))
        width = fmt.get("width", "?")
        height = fmt.get("height", "?")
        rates = [r for r in (fmt.get("min_framerate"),
                              fmt.get("max_framerate"))
                 if isinstance(r, (int, float))]
        if not rates:
            rate = "? fps"
        else:
            low, high = round(min(rates)), round(max(rates))
            rate = f"{low} fps" if low == high else f"{low}-{high} fps"
        print(f"  {subtype:8} {width}x{height}   {rate}")
    print("\nFor a smooth feed, run with a width/height/fps that matches an "
          "MJPG line above.")


def resolve_device(args, devices):
    """Decide which device index to open and return (index, friendly_name)."""
    def name_for(index):
        if 0 <= index < len(devices) and devices[index]:
            return devices[index]
        return f"device {index}"

    # 1. An explicit index always wins.
    if args.device is not None:
        if any(devices) and not (0 <= args.device < len(devices)):
            print(f"Warning: device {args.device} is outside the detected "
                  f"range 0-{len(devices) - 1}. Trying it anyway.")
        return args.device, name_for(args.device)

    # 2. A name match requested on the command line.
    if args.name:
        matches = [i for i, n in enumerate(devices)
                   if n and args.name.lower() in n.lower()]
        if len(matches) == 1:
            return matches[0], devices[matches[0]]
        if len(matches) > 1:
            print(f"More than one device matches '{args.name}':")
            for i in matches:
                print(f"  [{i}] {devices[i]}")
            raise WatcherError("Narrow it down with --device N.")
        print(f"No capture device name contains '{args.name}'.")
        print_device_list(devices)
        raise WatcherError("Pick one with --device N.")

    # 3. Auto: find the ShadowCast by name so the built-in webcam is
    #    never grabbed by accident.
    matches = [i for i, n in enumerate(devices)
               if n and DEFAULT_NAME.lower() in n.lower()]
    if matches:
        index = matches[0]
        print(f"Auto-selected [{index}] {devices[index]}")
        return index, devices[index]

    # 4. Fall back to the first device, but say so loudly.
    present = [i for i, n in enumerate(devices) if n]
    if present:
        first = present[0]
        print(f"No '{DEFAULT_NAME}' device found. Falling back to "
              f"[{first}] {devices[first]}.")
        print("If that is the wrong camera, run --list then pass --device N.")
        return first, devices[first]

    raise WatcherError(
        "No capture devices found. Plug in the ShadowCast and try again."
    )


def decode_fourcc(value):
    code = int(value)
    return "".join(chr((code >> (8 * i)) & 0xFF) for i in range(4)).strip()


def open_capture(index, backend, width, height, fps):
    """Open and configure the capture device.

    MJPG is what lets the stick push 1080p over USB; a raw format like
    YUY2 is bandwidth-limited and crawls at a few frames per second. The
    FOURCC is set, then asserted again after the resolution change -
    some DirectShow drivers silently drop the pixel format when the
    frame size is set, which lands you back on raw YUY2.
    """
    fourcc = cv2.VideoWriter_fourcc(*"MJPG")
    cap = cv2.VideoCapture(index, backend)
    cap.set(cv2.CAP_PROP_FOURCC, fourcc)
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
    cap.set(cv2.CAP_PROP_FPS, fps)
    cap.set(cv2.CAP_PROP_FOURCC, fourcc)

    if not cap.isOpened():
        cap.release()
        raise WatcherError(_OPEN_FAILED)

    # Some UVC devices hand back an empty first frame; absorb a few reads
    # before deciding the device is actually delivering video.
    for _ in range(10):
        ok, frame = cap.read()
        if ok and frame is not None:
            return cap
        time.sleep(0.1)

    cap.release()
    raise WatcherError(_OPEN_FAILED)


def open_failure_message(index, device_name, devices):
    """Explain an open failure as either a busy device or a missing one."""
    if 0 <= index < len(devices):
        message = (
            f"Found '{device_name}' but could not open it.\n"
            "It is most likely in use by another program. Close the Genki "
            "Arcade app (it locks the device), then run this again."
        )
    else:
        message = (
            f"Could not open device {index}.\n"
            "Check the ShadowCast is plugged in, then run --list to see "
            "what is available."
        )
    if sys.platform == "darwin":
        message += (
            "\nAlso check camera permission: System Settings > Privacy & "
            "Security > Camera must allow your terminal app. A denied "
            "permission looks exactly like a dead device."
        )
    elif sys.platform.startswith("linux"):
        message += (
            f"\nAlso check you may read /dev/video{index}: your user "
            "has to be in the 'video' group (sudo usermod -aG video "
            "$USER, then log out and back in)."
        )
    return message


def report_actual_mode(cap, width, height, fps):
    """Print requested vs. delivered capture mode. Never fails on mismatch."""
    actual_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    actual_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    actual_fps = cap.get(cv2.CAP_PROP_FPS)
    actual_codec = decode_fourcc(cap.get(cv2.CAP_PROP_FOURCC))

    print(f"Requested: {width}x{height} @ {fps} fps, MJPG")
    print(f"Got:       {actual_w}x{actual_h} @ {actual_fps:g} fps, "
          f"{actual_codec or 'unknown'}")

    if actual_codec.upper() != "MJPG":
        if sys.platform == "win32" or sys.platform.startswith("linux"):
            print("Warning: capture is NOT using MJPG. A raw format at this "
                  "resolution is bandwidth-limited and will run at only a "
                  "few frames per second.")
            if sys.platform == "win32":
                print("Run 'python watch.py --formats' to see the MJPG modes "
                      "this device supports, then pass a matching "
                      "--width/--height/--fps.")
            else:
                print("Run 'v4l2-ctl --list-formats-ext -d /dev/videoN' to "
                      "see the MJPG modes this device supports, then pass a "
                      "matching --width/--height/--fps.")
        else:
            # AVFoundation negotiates the format itself and does not
            # always report a FOURCC, so an odd codec string here is not
            # by itself a problem - a low measured rate is.
            print("Note: capture did not report MJPG. If the feed is slow, "
                  "run 'python watch.py --check' to measure the real rate.")


def measure_capture(cap, seconds=2.0):
    """Read frames for a short window and report the real frame rate.

    A headless check - no preview window - so the capture rate can be
    verified over a terminal or before plugging into a display.
    """
    start = time.perf_counter()
    frames = 0
    fails = 0
    while time.perf_counter() - start < seconds:
        ok, frame = cap.read()
        if ok and frame is not None:
            frames += 1
        else:
            fails += 1
    elapsed = time.perf_counter() - start
    fps = frames / elapsed if elapsed > 0 else 0.0
    print(f"Measured:  {fps:.1f} fps  ({frames} frames in {elapsed:.1f}s, "
          f"{fails} read failures)")
    if fps < 15:
        print("That is too slow for a usable feed - capture is likely on a "
              "raw format. Check the 'Got:' line above and run --formats.")


# The players' on-screen colours, as OpenCV BGR. Same palette the app
# and Mario Kart World use for P1-P4.
PLAYER_BGR = {1: (29, 184, 245), 2: (243, 107, 43),
              3: (42, 68, 232), 4: (109, 183, 39)}

# Detector-state colours for the overlay: settled green, moving orange,
# spent grey.
STATE_COLORS = {"STABLE": (90, 220, 90), "MOTION": (60, 165, 255)}

# How long the capture banner stays up after a race posts.
BANNER_SECONDS = 8.0


def draw_overlay(frame, lines):
    """Draw a small dark info strip in the top-left corner.

    Each line is either a string (white) or a (text, bgr_color) tuple.
    """
    height, width = frame.shape[:2]
    strip_w = min(460, width)
    strip_h = min(22 * len(lines) + 14, height)

    region = frame[0:strip_h, 0:strip_w]
    shade = region.copy()
    shade[:] = (0, 0, 0)
    cv2.addWeighted(shade, 0.55, region, 0.45, 0, region)

    y = 24
    for line in lines:
        text, color = line if isinstance(line, tuple) else (line, (255, 255, 255))
        cv2.putText(frame, text, (12, y), cv2.FONT_HERSHEY_SIMPLEX,
                    0.55, color, 1, cv2.LINE_AA)
        y += 22
    return frame


def draw_player_legend(frame, number_map):
    """A row of coloured player chips along the bottom-left, so the
    P-number -> person mapping can be checked against the couch at a
    glance before racing."""
    if not number_map:
        return frame
    height, width = frame.shape[:2]
    font, scale, thick = cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1
    pad, sq = 10, 14
    y0 = height - 34

    entries = [(n, number_map[n]) for n in sorted(number_map)]
    total_w = pad
    sizes = []
    for n, name in entries:
        (tw, _), _ = cv2.getTextSize(f"P{n} {name}", font, scale, thick)
        sizes.append(tw)
        total_w += sq + 6 + tw + 16

    region = frame[y0:height, 0:min(total_w, width)]
    shade = region.copy()
    shade[:] = (0, 0, 0)
    cv2.addWeighted(shade, 0.55, region, 0.45, 0, region)

    x = pad
    for (n, name), tw in zip(entries, sizes):
        color = PLAYER_BGR.get(n, (200, 200, 200))
        cv2.rectangle(frame, (x, y0 + 10), (x + sq, y0 + 10 + sq), color, -1)
        cv2.rectangle(frame, (x, y0 + 10), (x + sq, y0 + 10 + sq),
                      (0, 0, 0), 1)
        cv2.putText(frame, f"P{n} {name}", (x + sq + 6, y0 + 22), font,
                    scale, (255, 255, 255), thick, cv2.LINE_AA)
        x += sq + 6 + tw + 16
    return frame


def draw_capture_banner(frame, flow):
    """A large banner with the finishing order for a few seconds after a
    race posts, readable from across the room."""
    posted = flow.last_posted
    if not posted or time.monotonic() - posted["at"] > BANNER_SECONDS:
        return frame

    height, width = frame.shape[:2]
    band_h = 76
    # Sits below the game's own results panel so both stay readable.
    y0 = min(int(height * 0.30), height - band_h)
    region = frame[y0:y0 + band_h, 0:width]
    shade = region.copy()
    shade[:] = (0, 60, 0)
    cv2.addWeighted(shade, 0.65, region, 0.35, 0, region)

    font = cv2.FONT_HERSHEY_SIMPLEX
    title = f"RACE CAPTURED  ->  proposed race {posted['race_id']}"
    (tw, _), _ = cv2.getTextSize(title, font, 0.8, 2)
    cv2.putText(frame, title, ((width - tw) // 2, y0 + 30), font, 0.8,
                (255, 255, 255), 2, cv2.LINE_AA)

    # Finishing order, each name in its player's colour.
    number_by_name = {name.lower(): n for n, name in flow.number_map.items()}
    parts = [(f"{pos} {name}", PLAYER_BGR.get(
                  number_by_name.get(name.lower()), (255, 255, 255)))
             for pos, name in sorted(
                 posted["places"].items(),
                 key=lambda kv: int("".join(c for c in kv[0] if c.isdigit())))]
    sep = "   "
    widths = [cv2.getTextSize(text + sep, font, 0.7, 2)[0][0]
              for text, _ in parts]
    x = max(10, (width - sum(widths)) // 2)
    for (text, color), w in zip(parts, widths):
        cv2.putText(frame, text, (x, y0 + 62), font, 0.7, color, 2,
                    cv2.LINE_AA)
        x += w
    return frame


def save_screenshot(frame, log=print):
    """Save the raw frame (no overlay) so it is usable as a reference image."""
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
    path = SCREENSHOT_DIR / f"capture_{stamp}.png"
    cv2.imwrite(str(path), frame)
    log(f"Saved screenshot: {path}")


class ClipRecorder:
    """Records raw frames to an MP4 in screenshots/ while toggled on.

    For gathering reference footage (lap-counter transitions, finish
    banners) without any external recorder in the chain.
    """

    def __init__(self, log=print):
        self.log = log
        self._writer = None
        self._path = None

    @property
    def recording(self):
        return self._writer is not None

    def toggle(self, frame, fps):
        if self._writer is None:
            SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            self._path = SCREENSHOT_DIR / f"clip_{stamp}.mp4"
            height, width = frame.shape[:2]
            self._writer = cv2.VideoWriter(
                str(self._path), cv2.VideoWriter_fourcc(*"mp4v"),
                max(10.0, min(60.0, fps or 30.0)), (width, height))
            self.log(f"Recording clip: {self._path.name} (press v to stop)")
        else:
            self.stop()

    def write(self, frame):
        if self._writer is not None:
            self._writer.write(frame)

    def stop(self):
        if self._writer is not None:
            self._writer.release()
            self._writer = None
            self.log(f"Clip saved: {self._path}")


def no_display():
    """True when there is no desktop to open a preview window on.

    Only Linux is checked: an X11/Wayland-less session (SSH, a console
    login) makes cv2.namedWindow abort the process, so the preview is
    skipped entirely there. Windows and macOS always have a window
    server."""
    if not sys.platform.startswith("linux"):
        return False
    return not (os.environ.get("DISPLAY")
                or os.environ.get("WAYLAND_DISPLAY"))


def run_preview(cap, device_name, mirror, flow=None, ui=None):
    """Show the live feed until the user quits.

    If `flow` is given, every frame is also fed to the capture pipeline,
    and `r` forces a capture of the current frame. With `ui`, stats and
    commands are exchanged with the terminal dashboard instead of the
    plain terminal.
    """
    say = ui.log if ui else print
    window_open = False

    # macOS allows video windows only on the main thread, and under the
    # TUI this loop runs on a worker thread - capture works, the preview
    # window cannot. --no-tui runs on the main thread and shows it fine.
    headless = ui is not None and sys.platform == "darwin"
    reason = ("inside the dashboard on macOS - capture still runs. "
              "Use --no-tui to watch the feed.")
    # No desktop (an SSH session, or a laptop running the watcher headless):
    # opening a window would abort, so never try.
    if no_display():
        headless = True
        reason = ("without a desktop session - capture still runs. Set "
                  "DISPLAY (or run the watcher from the laptop's own "
                  "screen) to see the feed.")
    if headless and (ui is None or ui.show_preview):
        say("Preview window unavailable " + reason)

    titled = None   # the session name the window title last showed

    def open_window():
        nonlocal window_open, titled
        cv2.namedWindow(WINDOW_NAME, cv2.WINDOW_NORMAL)
        cv2.resizeWindow(WINDOW_NAME, 1280, 720)
        titled = None
        window_open = True

    def close_window():
        nonlocal window_open
        cv2.destroyWindow(WINDOW_NAME)
        cv2.waitKey(1)
        window_open = False

    fail_streak = 0
    frames = 0
    measured_fps = 0.0
    last_tick = time.perf_counter()
    recorder = ClipRecorder(log=say)

    if flow:
        keys = "q/ESC quit   s shot   r capture now   v record"
        say("Preview running. Auto-capture is "
            + ("ON" if flow.autodetect else "OFF, press r to capture")
            + ".")
    else:
        keys = "q/ESC quit    s screenshot"
        say("Preview running. Keys: q or ESC to quit, s to save a screenshot.")

    while not (ui and ui.stop.is_set()):
        ok, frame = cap.read()
        if not ok or frame is None:
            fail_streak += 1
            if fail_streak > READ_RETRY_LIMIT:
                raise WatcherError(
                    "Lost the capture device - was it unplugged?"
                )
            continue
        fail_streak = 0

        # Measured frame rate, refreshed about twice a second.
        frames += 1
        now = time.perf_counter()
        if now - last_tick >= 0.5:
            measured_fps = frames / (now - last_tick)
            frames = 0
            last_tick = now

        if flow:
            flow.on_frame(frame)

        recorder.write(frame)

        if ui:
            ui.fps = measured_fps
            ui.mode_line = f"{frame.shape[1]}x{frame.shape[0]}"
            ui.recording = recorder.recording
            if ui.request_screenshot:
                ui.request_screenshot = False
                save_screenshot(frame, log=say)
            if ui.request_record_toggle:
                ui.request_record_toggle = False
                recorder.toggle(frame, measured_fps)
            if ui.request_capture and flow:
                ui.request_capture = False
                flow.capture(frame, manual=True)

        # The preview window is optional; capture runs regardless. With
        # an HDMI splitter feeding the TV, nobody needs a second screen.
        if headless or (ui and not ui.show_preview):
            if window_open:
                close_window()
            continue
        if not window_open:
            open_window()
        # A watcher following a Switch changes heat as the night moves
        # on; the title keeps saying which one it is on.
        if flow and flow.session_name != titled:
            titled = flow.session_name
            cv2.setWindowTitle(WINDOW_NAME, f"Beeriocam - {titled}")

        display = frame.copy()
        if mirror:
            display = cv2.flip(display, 1)

        height, width = display.shape[:2]
        name_line = device_name + ("   REC ●" if recorder.recording else "")
        lines = [(name_line, (60, 60, 255)) if recorder.recording
                 else name_line,
                 f"{width}x{height}   {measured_fps:4.1f} fps"]
        if flow:
            state = flow.detector.state()
            color = STATE_COLORS.get(state.split()[0], (200, 200, 200))
            lines.append((f"detector: {state}  "
                          f"({flow.detector.static_fraction * 100:.0f}% still)",
                          color))
            lines.append(f"capture: {flow.status}")
        lines.append(keys)
        draw_overlay(display, lines)
        if flow:
            draw_player_legend(display, flow.number_map)
            draw_capture_banner(display, flow)
        cv2.imshow(WINDOW_NAME, display)

        key = cv2.waitKey(1) & 0xFF
        if key in (ord("q"), 27):
            break
        if key == ord("s"):
            save_screenshot(frame, log=say)
        if key == ord("v"):
            recorder.toggle(frame, measured_fps)
        if key == ord("r") and flow:
            flow.capture(frame, manual=True)

        # Also exit cleanly if the window's X button was clicked.
        if cv2.getWindowProperty(WINDOW_NAME, cv2.WND_PROP_VISIBLE) < 1:
            break

    recorder.stop()
    if ui:
        ui.stop.set()


def follow_choices(tournaments):
    """The Switches a watcher can follow, flattened for a picker:
    [(label, follow)], follow being {tournament, switch, target} as
    build_flow takes it. Switches with capture come first."""
    choices = []
    for t in tournaments or []:
        for sw in sorted(t.get("switches") or [],
                         key=lambda s: (not s.get("capture"), s["switch"])):
            target = sw.get("target")
            now = (f"now: {target.get('title') or target['name']}"
                   if target else "nothing to play yet")
            manual = "" if sw.get("capture") else ", marked manual"
            label = (f"{t['name']} - follow Switch {sw['switch']}  "
                     f"({now}{manual})")
            choices.append((label, {"tournament": t,
                                    "switch": sw["switch"],
                                    "target": target}))
    return choices


def pick_follow(tournaments, tournament_arg, switch_arg):
    """Resolve --tournament / --switch to a follow dict, or None."""
    for _, follow in follow_choices(tournaments):
        if (follow["tournament"]["id"] == tournament_arg
                and follow["switch"] == (switch_arg or 1)):
            return follow
    return None


def choose_target(sessions, tournaments, args):
    """Pick what captured races attach to: a Switch to follow through
    a tournament, or a single session. Returns (session, follow), both
    None when capture should stay off."""
    if args.tournament is not None:
        follow = pick_follow(tournaments, args.tournament, args.switch)
        if follow is None:
            print(f"Tournament {args.tournament} has no Switch "
                  f"{args.switch or 1} to follow (or it is over).")
            return None, None
        return follow["target"], follow
    if args.session is not None:
        for s in sessions:
            if s["id"] == args.session:
                return s, None
        print(f"Session {args.session} was not found.")
        return None, None

    follows = follow_choices(tournaments)
    if not sessions and not follows:
        print("No sessions exist in the app yet, create one first.")
        return None, None
    if len(sessions) == 1 and not follows:
        return sessions[0], None
    entries = [(label, None, follow) for label, follow in follows]
    for s in sessions:
        players = s.get("players") or []
        roster = ", ".join(f"P{n} {name}"
                           for n, name in enumerate(players, 1))
        entries.append((f"{s['name']}  ({roster or 'no players'})", s, None))
    if follows:
        print("Follow a Switch through a tournament, or pick one session:")
    else:
        print("Sessions (newest first):")
    for i, (label, _, _) in enumerate(entries, 1):
        print(f"  {i}. {label}")
    while True:
        choice = input("Pick a number (blank = skip capture): ").strip()
        if not choice:
            return None, None
        if choice.isdigit() and 1 <= int(choice) <= len(entries):
            _, session, follow = entries[int(choice) - 1]
            return (follow["target"] if follow else session), follow
        print("  not a valid choice.")


def build_flow(config, client, session, args, log=print, follow=None):
    """Assemble the capture pipeline for a chosen session. May raise
    VisionError if the configured reader backend cannot be built.

    With `follow` ({tournament, switch, target}, from follow_choices)
    the pipeline follows that Switch through the tournament instead:
    `session` is the heat it starts on, or None when the Switch has
    nothing to play yet, and it re-points itself from then on."""
    from vision import make_reader
    from detector import ScreenStabilityDetector
    from capture_flow import CaptureFlow
    from mapping import session_maps

    number_map, character_map = session_maps(session or {})
    if session is not None and not number_map:
        log(f"Warning: session '{session['name']}' has no players, "
            "captured races cannot be matched to people.")

    def reader_for(numbers):
        return make_reader(config, players=set(numbers))

    reader = reader_for(number_map)

    det = config["detector"]
    detector = ScreenStabilityDetector(
        stable_fraction=det["stable_fraction"],
        stable_seconds=det["stable_seconds"])

    from vision.lap_reader import LapReader
    lap_reader = LapReader() if config.get("lap_times", True) else None

    # Track identification: match map tooltips against the templates the
    # app has learned from confirmed races so far.
    import base64
    from vision.track_reader import TrackMatcher, TrackScanner
    templates = {}
    for slug, t in (client.get_track_templates() or {}).items():
        masks = []
        for b64 in t.get("masks_b64", []):
            try:
                mask = TrackMatcher.decode(base64.b64decode(b64))
            except ValueError:
                continue
            if mask is not None:
                masks.append(mask)
        if masks:
            templates[slug] = {"name": t.get("name", slug), "masks": masks}
    if templates:
        log(f"{len(templates)} track name(s) known so far.")

    flow = CaptureFlow(reader, client, session, detector, character_map,
                       number_map=number_map,
                       save_captures=config.get("save_captures", True),
                       autodetect=not args.no_autodetect,
                       notify_sound=config.get("notify_sound", True),
                       lap_reader=lap_reader,
                       track_scanner=TrackScanner(),
                       track_matcher=TrackMatcher(templates))

    mapped = ", ".join(f"P{n}={name}" for n, name in sorted(number_map.items()))
    if follow is not None:
        # The follower's heartbeat is the presence beacon too, and it
        # brings back which heat this Switch should be capturing.
        from follow import SwitchFollower
        flow.follower = SwitchFollower(
            client, follow["tournament"], follow["switch"], target=session,
            reader_factory=reader_for,
            # Read flow.log at call time: the dashboard swaps it in
            # after the flow is built.
            log=lambda message: flow.log(message))
        if session is None:
            flow.status = flow.follower.idle_status()
        log(f"Capture on, following {flow.follower.label}; "
            + (f"starting on '{session['name']}': {mapped or 'no players'}."
               if session is not None else "no heat on it yet."))
        flow.follower.start()
    else:
        log(f"Capture on, session '{session['name']}'; "
            f"{mapped or 'no players'}.")
        # Presence beacon: lights the session page's "capture live" badge.
        client.start_heartbeat(session["id"])
    return flow


def setup_capture(args):
    """Build the capture pipeline with plain terminal prompts. Returns
    the CaptureFlow, or None when the watcher should run as a plain
    preview. Used by --no-tui mode."""
    from config import load_config, ConfigError
    from flask_client import FlaskClient, CaptureClientError
    from vision import VisionError

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"Capture off, {exc}\nRunning as a plain preview.")
        return None

    client = FlaskClient(config["flask"]["base_url"],
                         config["flask"]["capture_token"])
    try:
        sessions = client.list_sessions()
    except CaptureClientError as exc:
        print(f"Capture off, could not reach the Flask app: {exc}\n"
              "Running as a plain preview.")
        return None

    session, follow = choose_target(sessions, client.list_targets(), args)
    if session is None and follow is None:
        print("Capture off, no session selected. Running as a plain preview.")
        return None

    try:
        return build_flow(config, client, session, args, follow=follow)
    except VisionError as exc:
        print(f"Capture off, {exc}\nRunning as a plain preview.")
        return None


def build_parser():
    parser = argparse.ArgumentParser(
        description="Live preview for the Genki ShadowCast capture device.")
    parser.add_argument("--list", action="store_true",
                        help="list capture devices by name and exit")
    parser.add_argument("--formats", action="store_true",
                        help="list the capture formats the selected device "
                             "supports and exit")
    parser.add_argument("--check", action="store_true",
                        help="open the device, report the capture mode and "
                             "measured frame rate, then exit (no window)")
    parser.add_argument("--device", type=int, metavar="N",
                        help="open capture device by index")
    parser.add_argument("--name", metavar="TEXT",
                        help="open the first device whose name contains TEXT")
    parser.add_argument("--backend", choices=sorted(BACKENDS),
                        default=DEFAULT_BACKEND,
                        help="OpenCV capture backend (default: %(default)s)")
    parser.add_argument("--width", type=int, default=DEFAULT_WIDTH,
                        help=f"requested frame width (default: {DEFAULT_WIDTH})")
    parser.add_argument("--height", type=int, default=DEFAULT_HEIGHT,
                        help="requested frame height "
                             f"(default: {DEFAULT_HEIGHT})")
    parser.add_argument("--fps", type=int, default=DEFAULT_FPS,
                        help=f"requested frame rate (default: {DEFAULT_FPS})")
    parser.add_argument("--mirror", action="store_true",
                        help="flip the preview horizontally")
    parser.add_argument("--session", type=int, metavar="ID",
                        help="Flask session id to attach captured races to")
    parser.add_argument("--tournament", type=int, metavar="ID",
                        help="follow a Switch through this tournament, "
                             "re-pointing at each new heat by itself")
    parser.add_argument("--switch", type=int, metavar="N",
                        help="which Switch to follow with --tournament "
                             "(default: 1)")
    parser.add_argument("--config", metavar="PATH",
                        help="path to config.json (default: next to watch.py)")
    parser.add_argument("--no-autodetect", action="store_true",
                        help="don't auto-detect results screens; capture only "
                             "when you press r")
    parser.add_argument("--no-tui", action="store_true",
                        help="plain terminal output instead of the dashboard")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)

    try:
        devices = []
        try:
            devices = list_devices()
        except WatcherError:
            # Without enumeration we can still proceed if given an index.
            if args.list or args.device is None:
                raise
            print(f"Warning: could not enumerate devices; using "
                  f"--device {args.device} directly.")

        if args.list:
            print_device_list(devices)
            return 0

        index, device_name = resolve_device(args, devices)

        if args.formats:
            print_device_formats(index, device_name)
            return 0

        try:
            cap = open_capture(index, BACKENDS[args.backend],
                               args.width, args.height, args.fps)
        except WatcherError as exc:
            if str(exc) == _OPEN_FAILED:
                raise WatcherError(
                    open_failure_message(index, device_name, devices)
                ) from None
            raise

        try:
            report_actual_mode(cap, args.width, args.height, args.fps)
            if args.check:
                measure_capture(cap)
            else:
                run_watcher = None
                if not args.no_tui:
                    try:
                        from tui import run_watcher
                    except ImportError:
                        print("The 'textual' package is not installed, "
                              "running with plain output. To get the "
                              "dashboard: pip install -r requirements.txt")
                if run_watcher:
                    from config import DEFAULT_CONFIG_PATH
                    config_path = (Path(args.config) if args.config
                                   else DEFAULT_CONFIG_PATH)
                    result = run_watcher(cap, device_name, args, config_path)
                    if result == "preview":
                        run_preview(cap, device_name, args.mirror)
                else:
                    flow = setup_capture(args)
                    run_preview(cap, device_name, args.mirror, flow=flow)
        finally:
            cap.release()
            cv2.destroyAllWindows()
            cv2.waitKey(1)  # nudge Windows to actually dismiss the window
        return 0

    except WatcherError as exc:
        print(f"\n{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopped.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
