"""Ties the stability detector, the results reader, and the Flask client
into one 'look at this frame' operation for the watcher.

With a cheap local reader, a capture is not a single frame: when the
detector fires, every frame for the next fraction of a second is read
and the majority result wins. A half-drawn panel caught mid-animation
loses the vote to the settled frames that follow it.
"""

import base64
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

import cv2

from flask_client import CaptureClientError
from mapping import map_results
from vision import VisionError
from vision.base import prepare_jpeg

SCREENSHOT_DIR = Path(__file__).resolve().parent / "screenshots"

# How long to keep reading frames after the detector fires, and how many
# identical reads the winning result needs. The window is generous
# because the screen often settles while the result bars are still
# sliding in; a hit ends the window early, so the length only costs
# time on screens with no panel at all. The agreement minimum is a hard
# floor: a burst that catches only one or two matching frames is a
# gameplay fluke, never a panel (a real panel's readable phase spans at
# least five frames on measured footage).
BURST_SECONDS = 2.5
MIN_AGREEING_READS = 3

# Between races, a cheap panel check every couple of frames starts a
# burst the moment score bars appear, the stability detector alone
# misses panels drawn over a moving victory drive. Off during a race.
GLIMPSE_EVERY = 2
# After a burst that found nothing readable, hold the glimpse trigger
# off briefly so a lingering look-alike (standings screens, scenery)
# does not chain bursts back to back.
GLIMPSE_COOLDOWN = 2.0

# If a race ended with complete lap data and nothing was posted (a prix
# finale shows only cumulative standings, which order by total points,
# not by this race's finish), post the finish order the lap reader
# timed instead. Always flagged for review.
LAPS_FALLBACK_SECONDS = 12.0

# After a post, no new burst may start until the panel has been off
# screen for this many consecutive checks, an intermission that stays
# readable would otherwise post the same race once per burst. And an
# identical finishing order never posts twice inside the window below;
# real races are minutes apart.
PANEL_CLEAR_CHECKS = 8
DUPLICATE_WINDOW_SECONDS = 30.0


def _ordinal(n):
    """Place label for a results dict key; capped at 4 human players."""
    return str(n) + {1: "st", 2: "nd", 3: "rd"}.get(n, "th")


def _beep():
    """A short notification sound so a successful capture is audible
    from the couch. Best-effort; silence is never an error."""
    try:
        if sys.platform == "win32":
            import winsound
            winsound.MessageBeep(winsound.MB_ICONASTERISK)
        elif sys.platform == "darwin":
            import subprocess
            subprocess.Popen(
                ["afplay", "/System/Library/Sounds/Glass.aiff"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            _beep_linux()
    except Exception:
        pass


def _beep_linux():
    """Play a desktop sound if the box has one; fall back to the
    terminal bell. Under the dashboard the bell is swallowed by the
    TUI, so a real player is worth trying first."""
    import shutil
    import subprocess
    candidates = [
        ["canberra-gtk-play", "-i", "complete"],
        ["paplay", "/usr/share/sounds/freedesktop/stereo/complete.oga"],
        ["aplay", "-q", "/usr/share/sounds/alsa/Front_Center.wav"],
    ]
    for cmd in candidates:
        if not shutil.which(cmd[0]):
            continue
        target = cmd[-1]
        if target.startswith("/") and not Path(target).exists():
            continue
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
        return
    print("\a", end="", flush=True)


class CaptureFlow:
    """Decides when to read the screen and posts the result to Flask."""

    def __init__(self, reader, client, session, detector, character_map,
                 number_map=None, save_captures=True, autodetect=True,
                 notify_sound=True, log=print, lap_reader=None,
                 track_scanner=None, track_matcher=None):
        self.reader = reader
        self.client = client
        self.session = session            # dict: id, name, players;
                                          # None = following, no heat
        self.follower = None              # optional SwitchFollower
        self.detector = detector
        self.character_map = character_map  # {character_lower: person}
        self.number_map = number_map or {}  # {player_number: person}
        self.save_captures = save_captures
        self.autodetect = autodetect
        self.notify_sound = notify_sound
        self.log = log                    # message sink (terminal or TUI)
        self.status = "watching"          # shown on the preview overlay
        self.last_posted = None           # {"places", "race_id", "at"}
        self._burst = None                # in-progress multi-frame read
        self.lap_reader = lap_reader      # optional LapReader
        self.lap_session = None
        if lap_reader is not None:
            from vision.lap_reader import LapSession
            self.lap_session = LapSession()
        self.track_scanner = track_scanner   # optional TrackScanner
        self.track_matcher = track_matcher   # optional TrackMatcher
        self._race_track_crop = None      # tooltip frozen at race start
        self._quiet_rejects = 0           # settled screens with no panel
        self._glimpse_tick = 0
        self._glimpse_block_until = 0.0
        self._fallback_deadline = None    # post-from-laps timer
        self._panel_hold = False          # posted; panel still on screen
        self._panel_clear_streak = 0

    # ── following a Switch ────────────────────────────────────
    @property
    def session_name(self):
        """What this flow is capturing, for window titles and panels."""
        if self.session is not None:
            return self.session["name"]
        return self._idle_status()

    def _idle_status(self):
        if self.follower is not None:
            return self.follower.idle_status()
        return "no session"

    def can_retarget(self):
        """True between races: nothing is being timed, read, or waiting
        to post, so the roster can change without a race landing in the
        wrong heat. An idle flow has nothing to protect."""
        if self.session is None:
            return True
        if self._burst is not None:
            return False
        if self.lap_reader is not None and self.lap_reader.in_race:
            return False
        return self._fallback_deadline is None

    def retarget(self, session, number_map, character_map, reader=None):
        """Point the flow at another session and roster, or at nothing
        (session None). Detector state and the post-panel hold carry
        over on purpose: a results panel still on screen from the heat
        that just ended must not post again under the new names."""
        self.session = session
        self.number_map = number_map or {}
        self.character_map = character_map or {}
        if reader is not None:
            self.reader = reader
        self.status = "watching" if session is not None else self._idle_status()

    def on_frame(self, frame, t=None):
        """Call every frame. Fires a capture when the screen stabilises
        or when score bars appear; tracks lap times in the background.
        `t` defaults to wall clock (injectable for replay tests)."""
        now = time.monotonic() if t is None else t
        if self.lap_reader is not None:
            for kind, player, ts in self.lap_reader.update(frame, now):
                if kind == "race_start" and self.track_scanner is not None:
                    # The tooltip the players settled on belongs to the
                    # race that is starting right now. A start with no
                    # new tooltip seen (a spurious start between races)
                    # keeps the pending race's crop instead of wiping it.
                    crop = self.track_scanner.best()
                    if crop is not None:
                        self._race_track_crop = crop
                    self.track_scanner.reset()
                if kind == "race_end":
                    # If nothing posts this race, its lap data will.
                    self._fallback_deadline = now + LAPS_FALLBACK_SECONDS
                line = self.lap_session.feed(kind, player, ts)
                if line:
                    self.log(f"  laps: {line}")
        if self.follower is not None:
            # After the lap reader has had this frame, so a race that
            # ended on it already holds the flow on its own heat.
            self.follower.sync(self)
        if (self.track_scanner is not None
                and not (self.lap_reader is not None
                         and self.lap_reader.in_race)):
            self.track_scanner.update(frame)
        if self.session is None:
            # Following a Switch that has no heat right now. Lap and
            # track tracking above keep running, so a race already
            # under way when a heat arrives is timed from its start,
            # but nothing is read and nothing posts.
            self._fallback_deadline = None
            self.status = self._idle_status()
            return
        if self._burst is not None:
            self._burst_collect(frame)
            return
        if (self._fallback_deadline is not None
                and now >= self._fallback_deadline):
            self._fallback_deadline = None
            self._post_from_laps(frame)
            return
        if self.autodetect:
            fired = self.detector.update(frame)
            if self._panel_hold:
                # The panel that just posted is (or may still be) on
                # screen; nothing fires until it has visibly left.
                self._maybe_release_hold(frame)
                return
            if not fired:
                fired = self._glimpse(frame, now)
            if fired:
                if getattr(self.reader, "cheap", False):
                    self._burst_start(frame)
                else:
                    self.capture(frame)

    def _maybe_release_hold(self, frame):
        """Release the post-panel hold once the panel has stayed off
        screen for a stretch of consecutive checks."""
        self._glimpse_tick += 1
        if self._glimpse_tick % GLIMPSE_EVERY:
            return
        sees = getattr(self.reader, "sees_panel", None)
        if sees is not None and sees(frame):
            self._panel_clear_streak = 0
            return
        self._panel_clear_streak += 1
        if self._panel_clear_streak >= PANEL_CLEAR_CHECKS:
            self._panel_hold = False
            self._panel_clear_streak = 0

    def _glimpse(self, frame, now):
        """Between races, ask the reader directly whether score bars
        are on screen, panels drawn over a moving victory drive never
        settle enough for the stability detector. Cheap, throttled,
        off during a race and while a look-alike is cooling down."""
        if not getattr(self.reader, "cheap", False):
            return False
        sees = getattr(self.reader, "sees_panel", None)
        if sees is None:
            return False
        if (self.lap_reader is not None and self.lap_reader.in_race
                and not self.lap_reader.chips_fading):
            # Mid-race, no need to look for panels, except while the
            # chips fade out, which is exactly when score bars appear.
            return False
        if now < self._glimpse_block_until:
            return False
        self._glimpse_tick += 1
        if self._glimpse_tick % GLIMPSE_EVERY:
            return False
        return bool(sees(frame))

    def _glimpse_hold(self, frame):
        """After a burst that read nothing, pause the glimpse trigger,
        unless bars are visibly on screen right now. An empty burst can
        end a beat before the panel's readable phase; cooling down at
        that moment would sit out the only readable window."""
        sees = getattr(self.reader, "sees_panel", None)
        if sees is not None and sees(frame):
            return
        self._glimpse_block_until = time.monotonic() + GLIMPSE_COOLDOWN

    # ── consensus reading ─────────────────────────────────────
    def _burst_start(self, frame):
        self.status = "reading..."
        self._burst = {"until": time.monotonic() + BURST_SECONDS,
                       "reads": [], "frame": frame}
        self._burst_collect(frame)

    def _burst_collect(self, frame):
        burst = self._burst
        burst["frame"] = frame
        try:
            read = self.reader.read_results(frame)
        except VisionError:
            read = None
        if read is not None and read.is_results_screen:
            key = tuple(sorted(
                (p.player_number, p.position, p.character)
                for p in read.players))
            burst["reads"].append((key, read, frame))
            # Enough agreeing frames settle it, no need to wait out
            # the window.
            votes = Counter(k for k, _, _ in burst["reads"]).most_common(1)
            if votes[0][1] >= MIN_AGREEING_READS:
                self._burst = None
                self._burst_finish(burst)
                return
        if time.monotonic() >= burst["until"]:
            self._burst = None
            self._burst_finish(burst)

    def _burst_finish(self, burst):
        reads = burst["reads"]
        if not reads:
            # Screens settle all the time during a race (calm sky,
            # gliding); a settle with no panel in the whole window is
            # routine. Quiet keeps the event log and disk usable.
            self._quiet_rejects += 1
            if self._quiet_rejects % 25 == 0:
                self.log(f"(screen settled {self._quiet_rejects}x with no "
                         "results panel - still watching)")
            self.status = "watching"
            self.detector.rearm(wait_for_motion=True)
            self._glimpse_hold(burst["frame"])
            return

        winner, votes = Counter(key for key, _, _ in reads).most_common(1)[0]
        if votes < MIN_AGREEING_READS:
            # A hard floor: one or two matching frames in a whole burst
            # is a gameplay fluke, not a panel, a real panel's readable
            # phase spans several consecutive frames.
            self.status = "unstable read"
            self.log(f"  results panel read {votes}/{len(reads)} ways - "
                     "not enough agreement, still watching.")
            self.detector.rearm(wait_for_motion=True)
            self._glimpse_hold(burst["frame"])
            return

        read, frame = next((r, f) for key, r, f in reads if key == winner)
        self.log(f"results panel: {votes}/{len(reads)} frames agree.")
        if self.save_captures:
            self._save(frame)
        self._post(read, frame)

    # ── single-frame path (manual key, cloud backends) ───────────
    def capture(self, frame, manual=False):
        """Read one frame; if it is a results screen, post it."""
        if self.session is None:
            self.log(f"nothing to post to: {self._idle_status()}.")
            return
        self.status = "reading..."
        why = "manual capture" if manual else "stable screen detected"
        self.log(f"{why} - reading the results panel...")
        try:
            read = self.reader.read_results(frame)
        except VisionError as exc:
            self.status = "read failed"
            self.log(f"  vision error: {exc}")
            return

        if self.save_captures:
            self._save(frame)

        if not read.is_results_screen:
            self.status = "not a results screen"
            self.log("  not a results screen - ignoring.")
            self.detector.rearm(wait_for_motion=True)
            return
        self._post(read, frame)

    # ── shared posting ────────────────────────────────────────
    def _post(self, read, frame):
        if not read.players:
            self.status = "nothing read"
            self.log("  results screen, but no players were read.")
            return

        results, total_times = map_results(read, self.character_map,
                                           self.number_map, log=self.log)
        if not results["places"]:
            self.status = "no players matched"
            self.log("  no rows on screen matched the session's players.")
            return

        # Attach the lap data gathered during the race, keyed by name.
        lap_times = {}
        if self.lap_session is not None and self.lap_session.start is not None:
            for number, laps in self.lap_session.lap_times().items():
                person = self.number_map.get(number)
                if person and laps:
                    lap_times[person] = laps
            for number, total in self.lap_session.total_times().items():
                person = self.number_map.get(number)
                if person:
                    total_times[person] = total
            self.lap_session.clear()

        # Flag anyone in the session the panel did not show, their row
        # may have been missed, or they sat the race out.
        read_names = {n.strip().lower() for n in results["places"].values()}
        missing = [name for name in self.number_map.values()
                   if name.strip().lower() not in read_names]
        if missing:
            self.log(f"  warning: no row found for {', '.join(missing)} - "
                     "the race posts for review either way.")

        self._send(results, total_times, lap_times, frame)

    def _post_from_laps(self, frame):
        """No readable results panel appeared in time after the race
        ended (a prix finale shows only cumulative standings, which
        order by total points, not by this race's finish). The lap
        reader saw every finish, so its order is the result, posted
        for review, never auto-confirmed."""
        if self.lap_session is None:
            return
        totals = {}
        for number, secs in self.lap_session.total_times().items():
            person = self.number_map.get(number)
            if person:
                totals[person] = secs
        if not totals or len(totals) < len(self.number_map):
            return   # a finish was missed, nothing trustworthy to post
        order = sorted(totals, key=totals.get)
        results = {"places": {_ordinal(i): name
                              for i, name in enumerate(order, 1)},
                   "dqs": [], "penalties": {}}
        lap_times = {}
        for number, laps in self.lap_session.lap_times().items():
            person = self.number_map.get(number)
            if person and laps:
                lap_times[person] = laps
        self.log("no readable results panel after the race - posting "
                 "the finish order from lap timing (for review).")
        self._send(results, totals, lap_times, frame, needs_review=True)

    def _send(self, results, total_times, lap_times, frame,
              needs_review=False):
        """Encode the frame and track crop and post one race."""
        if (self.last_posted
                and results["places"] == self.last_posted["places"]
                and (time.monotonic() - self.last_posted["at"]
                     < DUPLICATE_WINDOW_SECONDS)):
            self.status = "duplicate suppressed"
            self.log("  same finishing order again within seconds - "
                     "not posting a duplicate.")
            return
        try:
            frame_b64 = base64.b64encode(prepare_jpeg(frame)).decode("ascii")
        except VisionError:
            frame_b64 = ""

        # The map tooltip seen before the race: identify the track from
        # the learned library if possible, and always send the crop so
        # the app can learn it when the admin confirms.
        track_name = track_slug = None
        track_hint = ""
        crop = self._race_track_crop
        if crop is None and self.track_scanner is not None:
            crop = self.track_scanner.best()
        if crop is not None:
            from vision.track_reader import TrackMatcher
            track_hint = base64.b64encode(
                TrackMatcher.encode(crop)).decode("ascii")
            if self.track_matcher is not None:
                identified = self.track_matcher.identify(crop)
                if identified:
                    track_slug, track_name = identified
                    self.log(f"  track identified: {track_name}")
                else:
                    self.log("  track name captured - set it once on "
                             "review and it will be recognised from "
                             "then on.")

        try:
            resp = self.client.post_capture(
                self.session["id"], results, total_times=total_times,
                lap_times=lap_times, frame_jpeg=frame_b64,
                track_name=track_name, track_slug=track_slug,
                track_hint=track_hint, needs_review=needs_review)
        except CaptureClientError as exc:
            self.status = "post failed"
            self.log(f"  could not post the race: {exc}")
            # Re-arm right away: if the panel is still up, the next
            # settle retries the post instead of losing the race.
            self.detector.rearm()
            return

        race_id = resp.get("race_id")
        self._race_track_crop = None
        if self.track_scanner is not None:
            self.track_scanner.reset()
        self._fallback_deadline = None
        self._panel_hold = True
        self._panel_clear_streak = 0
        if self.lap_session is not None and needs_review:
            self.lap_session.clear()
        self.last_posted = {"places": results["places"], "race_id": race_id,
                            "at": time.monotonic()}
        if self.notify_sound:
            _beep()
        if resp.get("status") == "confirmed":
            self.status = f"auto-confirmed race {race_id}"
            self.log(f"  auto-confirmed -> race id {race_id} "
                     f"({len(results['places'])} player(s)) is in the "
                     "standings.")
        else:
            self.status = f"posted race {race_id}"
            self.log(f"  posted -> proposed race id {race_id} "
                     f"({len(results['places'])} player(s)). "
                     "Review it in the app.")

    def _save(self, frame):
        SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        path = SCREENSHOT_DIR / f"capture_{stamp}.png"
        cv2.imwrite(str(path), frame)
        self.log(f"  saved frame: {path}")
