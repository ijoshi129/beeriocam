"""Follow one Switch through a tournament.

A watcher normally attaches to a single session for its whole run. In a
tournament the heat on a Switch changes all night (Group A, then Group
C, then the Grand Final), and each one is its own session with its own
P1-P4 roster. Following a Switch means asking the app, with every
heartbeat, which heat is at the front of that Switch's queue, and
re-pointing the capture pipeline when the answer changes.

Two threads meet here. The heartbeat thread only records what the app
last said; the capture loop applies it from its own thread, between
races, so a roster never changes under a race that is being timed or a
results panel that is being read.
"""

import threading
import time

from mapping import session_maps


def _same_heat(a, b):
    """Same session with the same roster (a rename changes the roster)."""
    if a is None or b is None:
        return a is None and b is None
    return (a.get("id") == b.get("id")
            and a.get("players") == b.get("players"))


class SwitchFollower:
    """Keeps a CaptureFlow pointed at the current heat of one Switch.

    `tournament` is an entry from the app's capture targets list
    ({id, name, status}); `target` is the heat the flow starts on (a
    session-shaped dict, or None when the Switch has nothing to play
    yet). `reader_factory(number_map)` builds a results reader for a
    roster; left out, the flow keeps the reader it has.
    """

    def __init__(self, client, tournament, switch, target=None,
                 reader_factory=None, interval=5, log=print):
        self.client = client
        self.tournament = tournament
        self.switch = int(switch)
        self.reader_factory = reader_factory
        self.interval = interval
        self.log = log
        self.status = tournament.get("status", "")
        self._lock = threading.Lock()
        self._latest = target      # what the app last said to capture
        self._version = 0          # bumped whenever _latest changes
        self._applied = 0          # version the flow is running on
        self._current_id = target.get("id") if target else None
        self._gone = False
        self._thread = None

    @property
    def label(self):
        return f"{self.tournament.get('name', 'Tournament')} - " \
               f"Switch {self.switch}"

    def idle_status(self):
        """Why there is nothing to capture, for the overlay."""
        if self._gone:
            return "tournament no longer exists"
        if self.status == "complete":
            return "tournament is over"
        return f"waiting for the next heat on Switch {self.switch}"

    # ── heartbeat thread ──────────────────────────────────────
    def beat(self):
        """One heartbeat: tell the app this watcher is alive and record
        which heat it says this Switch should be capturing. An
        unreachable app changes nothing, the current heat is kept."""
        reply = self.client.follow_heartbeat(
            self.tournament["id"], self.switch, session_id=self._current_id)
        if reply is None:
            return
        if reply.get("gone"):
            self._gone = True
            self._offer(None)
            return
        self._gone = False
        self.status = reply.get("status", self.status)
        self._offer(reply.get("target"))

    def _offer(self, target):
        with self._lock:
            if not _same_heat(target, self._latest):
                self._latest = target
                self._version += 1

    def start(self):
        """Beat every `interval` seconds from a daemon thread. It dies
        with the process; there is nothing to stop."""
        def loop():
            while True:
                try:
                    self.beat()
                except Exception as exc:   # never let the beacon die
                    self.log(f"follow: heartbeat failed: {exc}")
                time.sleep(self.interval)
        self._thread = threading.Thread(target=loop, daemon=True,
                                        name="capture-follow")
        self._thread.start()
        return self._thread

    # ── capture thread ────────────────────────────────────────
    def sync(self, flow):
        """Called by the capture loop on every frame. Re-points the flow
        when the app has named a different heat and the flow is between
        races. Returns True when it switched."""
        with self._lock:
            if self._version == self._applied:
                return False
            version, target = self._version, self._latest
        if _same_heat(target, flow.session):
            self._applied = version
            return False
        if not flow.can_retarget():
            return False        # mid-race or mid-read: try next frame

        if target is None:
            flow.retarget(None, {}, {})
            self.log(f"nothing to capture: {self.idle_status()}.")
        else:
            number_map, character_map = session_maps(target)
            reader = None
            if self.reader_factory is not None:
                try:
                    reader = self.reader_factory(number_map)
                except Exception as exc:
                    self.log(f"follow: could not rebuild the reader "
                             f"({exc}); keeping the current one.")
            flow.retarget(target, number_map, character_map, reader=reader)
            roster = ", ".join(f"P{n} {name}"
                               for n, name in sorted(number_map.items()))
            self.log(f"now capturing {target.get('title') or target['name']}"
                     f": {roster or 'no players'}.")
        self._applied = version
        self._current_id = target.get("id") if target else None
        return True
