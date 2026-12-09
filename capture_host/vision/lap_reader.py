"""Per-player lap tracking from the split-screen HUD, no OCR, no model.

Every racing quadrant shows a lap chip ("⚑ 1/3") in its outer bottom
corner. This module finds those chips by template-matching the
checkered flag icon, then classifies the lap digit next to each flag
against known digit masks, frame by frame. What falls out:

- race start: lap chips appear (the t=0 anchor)
- lap N done: a chip's digit ticks over; the wall-clock delta is
                 that player's lap time
- finish: the FINISH! banner flashes in a player's quadrant as
                 they cross the line, closing their final lap exactly
- race end: the chips vanish together as the race wraps up

Chip positions are discovered, not hard-coded. Two layouts are known:

- 3/4 players: quadrant grid, chips at 1x scale. Players map by
  quadrant order: top-left P1, top-right P2, bottom-left P3,
  bottom-right P4. A quadrant with no chip (the spectator view in
  3-player mode) simply never matches.
- 2 players: left/right halves, the same chip art at 1.5x scale in the
  bottom-left of each half. Left half is P1, right half is P2. The
  chip's "/N" total is read once at race start to learn the race's lap
  count (2P prix races have been seen at 5 laps).

Discovery tries the 4-player scale first, then the 2-player scale; the
race is tracked in whichever mode matched.

Templates in templates/ were cut from real capture footage
(Switch 2 -> Genki ShadowCast, 1920x1080); the *_2p variants from a
2-player prix clip. Other resolutions would need rescaling, not
supported yet.
"""

from pathlib import Path

import cv2
import numpy as np

TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"

# The flag match threshold: measured ~0.8 on live footage, so 0.55
# tolerates glare and karts passing behind the translucent chip.
FLAG_PRESENT = 0.55
# Full-frame flag sweep threshold used during discovery.
FLAG_DISCOVER = 0.72
# How often to sweep for chips while idle (in update calls).
DISCOVER_EVERY = 30
# A digit or presence change must hold this many consecutive reads.
STABLE_READS = 8
# Fraction of pixels that must agree with a digit template.
DIGIT_MATCH = 0.85

# Digit ROI relative to the flag's top-left corner.
_DIGIT_OFFSET = (24, -4)   # x, y
_DIGIT_SIZE = (32, 36)     # w, h
_FLAG_SIZE = 24

# 2-player geometry: the same chip at 1.5x scale.
_DIGIT_OFFSET_2P = (36, -6)
_DIGIT_SIZE_2P = (48, 54)
_FLAG_SIZE_2P = 36
# The "/N" lap total right of the current digit, read once at race
# start. Only totals seen in real footage have templates; anything
# unreadable falls back to 3 laps.
_TOTAL_OFFSET_2P = (101, 10)
_TOTAL_SIZE_2P = (30, 35)

# FINISH! banner matching (half-resolution). Measured on live footage:
# a settled banner scores 0.80-0.92, busy orange scenery never passes
# 0.48, so 0.7 splits them decisively. Only players on their final
# lap are scanned.
FINISH_MATCH = 0.7
FINISH_READS = 3


def _quadrant_player(x, y, width, height):
    """Chip position -> player number (P1 TL, P2 TR, P3 BL, P4 BR)."""
    col = 0 if x < width / 2 else 1
    row = 0 if y < height / 2 else 1
    return 1 + col + 2 * row


class LapReader:
    """Feed frames with timestamps; emits lap/race events.

    Events are (kind, player, t) tuples:
        ("race_start", 0, t)    chips appeared; t is the anchor
        ("lap", player, t)      that player's lap counter ticked over
        ("finish", player, t)   that player crossed the line
        ("race_end", 0, t)      chips vanished
    """

    def __init__(self):
        self.flag = cv2.imread(str(TEMPLATE_DIR / "lap_flag.png"),
                               cv2.IMREAD_GRAYSCALE)
        self.finish = cv2.imread(str(TEMPLATE_DIR / "finish_banner.png"),
                                 cv2.IMREAD_GRAYSCALE)
        self.flag_2p = cv2.imread(str(TEMPLATE_DIR / "lap_flag_2p.png"),
                                  cv2.IMREAD_GRAYSCALE)
        self.finish_2p = cv2.imread(
            str(TEMPLATE_DIR / "finish_banner_2p.png"), cv2.IMREAD_GRAYSCALE)
        self.digits = {}
        self.digits_2p = {}
        for path in TEMPLATE_DIR.glob("lap_digit_*.png"):
            number = int(path.stem.rsplit("_", 1)[1])
            mask = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE) > 127
            if "_2p_" in path.stem:
                self.digits_2p[number] = mask
            else:
                self.digits[number] = mask
        self.totals_2p = {}
        for path in TEMPLATE_DIR.glob("lap_total_2p_*.png"):
            number = int(path.stem.rsplit("_", 1)[1])
            self.totals_2p[number] = cv2.imread(str(path),
                                                cv2.IMREAD_GRAYSCALE) > 127
        self.mode = "4p"       # set at discovery; "4p" or "2p"
        self.final_lap = max(self.digits)
        self.chips = {}        # player -> (x, y) of the flag
        self.in_race = False
        self._laps = {}        # player -> current lap digit
        self._pending = {}     # player -> (candidate digit, count)
        self._finished = set()
        self._finish_hits = {}
        self._presence = 0     # consecutive reads agreeing on presence
        self._presence_mode = None
        self._tick = 0

    # ── public ────────────────────────────────────────────────
    def update(self, frame, t):
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        if not self.in_race:
            return self._idle(gray, t)
        return self._race(gray, t)

    # ── discovery (idle) ──────────────────────────────────────
    def _idle(self, gray, t):
        self._tick += 1
        if self._tick % DISCOVER_EVERY:
            return []
        mode, found = self._discover(gray)
        if len(found) < 2:      # one hit could be anything; two is a race
            self._presence = 0
            return []
        if mode != self._presence_mode:
            self._presence = 0
            self._presence_mode = mode
        self._presence += 1
        if self._presence < 2:  # two sweeps in a row -> real
            return []

        height, width = gray.shape
        self.mode = mode
        if mode == "2p":
            self.chips = {(1 if x < width / 2 else 2): (x, y)
                          for x, y in found}
            self.final_lap = self._read_total(gray)
        else:
            self.chips = {_quadrant_player(x, y, width, height): (x, y)
                          for x, y in found}
            self.final_lap = max(self.digits)
        self.in_race = True
        self._laps = {p: 1 for p in self.chips}
        self._pending = {}
        self._finished = set()
        self._finish_hits = {}
        self._presence = 0
        self._presence_mode = None
        return [("race_start", 0, t)]

    def _discover(self, gray):
        """Sweep for lap chips at both known scales; 4-player first."""
        for mode, tmpl in (("4p", self.flag), ("2p", self.flag_2p)):
            if tmpl is None:
                continue
            res = cv2.matchTemplate(gray, tmpl, cv2.TM_CCOEFF_NORMED)
            ys, xs = np.where(res > FLAG_DISCOVER)
            found = []
            for x, y in zip(xs, ys):
                if all(abs(x - fx) > 40 or abs(y - fy) > 40
                       for fx, fy in found):
                    found.append((int(x), int(y)))
            if len(found) >= 2:
                return mode, found
        return "4p", []

    def _read_total(self, gray):
        """The '/N' total on a 2P chip -> this race's lap count. Best
        match wins: small glyphs share enough strokes that a lone
        threshold cannot separate a 3 from a 5."""
        best, best_score = None, 0.0
        for x, y in self.chips.values():
            roi = gray[y + _TOTAL_OFFSET_2P[1]:
                       y + _TOTAL_OFFSET_2P[1] + _TOTAL_SIZE_2P[1],
                       x + _TOTAL_OFFSET_2P[0]:
                       x + _TOTAL_OFFSET_2P[0] + _TOTAL_SIZE_2P[0]]
            if roi.shape != (_TOTAL_SIZE_2P[1], _TOTAL_SIZE_2P[0]):
                continue
            mask = roi > 175
            for number, template in self.totals_2p.items():
                score = float((mask == template).mean())
                if score > best_score:
                    best, best_score = number, score
        return best if best_score >= DIGIT_MATCH else 3

    # ── tracking (in race) ────────────────────────────────────
    def _race(self, gray, t):
        events = []

        # Are the chips still there?
        fs = _FLAG_SIZE_2P if self.mode == "2p" else _FLAG_SIZE
        tmpl = self.flag_2p if self.mode == "2p" else self.flag
        scores = []
        for x, y in self.chips.values():
            patch = gray[y:y + fs, x:x + fs]
            if patch.shape != (fs, fs):
                continue
            scores.append(float(cv2.matchTemplate(
                patch, tmpl, cv2.TM_CCOEFF_NORMED)[0][0]))
        if not scores or max(scores) < FLAG_PRESENT:
            self._presence += 1
            if self._presence >= STABLE_READS:
                self.in_race = False
                self.chips = {}
                self._presence = 0
                events.append(("race_end", 0, t))
            return events
        self._presence = 0

        for player, (x, y) in self.chips.items():
            digit = self._read_digit(gray, x, y)
            if digit is None or digit == self._laps.get(player):
                self._pending.pop(player, None)
            else:
                cand, count = self._pending.get(player, (None, 0))
                count = count + 1 if cand == digit else 1
                if count >= STABLE_READS and digit == self._laps[player] + 1:
                    self._laps[player] = digit
                    self._pending.pop(player, None)
                    events.append(("lap", player, t))
                    if digit > self.final_lap:
                        # A lap number past the believed total proves
                        # the "/N" read at race start was wrong (an
                        # unknown total falls back to 3): raise it so
                        # the finish watch stays armed on the real
                        # final lap instead of disarming a lap early.
                        self.final_lap = digit
                else:
                    self._pending[player] = (digit, count)

            # On the final lap, watch that player's quadrant for the
            # FINISH! banner, the exact moment they cross the line.
            if (self._laps.get(player) == self.final_lap
                    and player not in self._finished
                    and self._see_finish(gray, player)):
                hits = self._finish_hits.get(player, 0) + 1
                self._finish_hits[player] = hits
                if hits >= FINISH_READS:
                    self._finished.add(player)
                    events.append(("finish", player, t))
            else:
                self._finish_hits[player] = 0
        return events

    def _see_finish(self, gray, player):
        height, width = gray.shape
        if self.mode == "2p":
            col = 0 if player == 1 else 1
            half = gray[:, col * width // 2:(col + 1) * width // 2]
            view = cv2.resize(half, (width // 6, height // 3))
            tmpl = self.finish_2p
        else:
            col = (player - 1) % 2
            row = (player - 1) // 2
            quad = gray[row * height // 2:(row + 1) * height // 2,
                        col * width // 2:(col + 1) * width // 2]
            view = cv2.resize(quad,
                              (quad.shape[1] // 2, quad.shape[0] // 2))
            tmpl = self.finish
        res = cv2.matchTemplate(view, tmpl, cv2.TM_CCOEFF_NORMED)
        return float(res.max()) >= FINISH_MATCH

    def _read_digit(self, gray, flag_x, flag_y):
        if self.mode == "2p":
            (dx, dy), (w, h) = _DIGIT_OFFSET_2P, _DIGIT_SIZE_2P
            digits = self.digits_2p
        else:
            (dx, dy), (w, h) = _DIGIT_OFFSET, _DIGIT_SIZE
            digits = self.digits
        roi = gray[flag_y + dy:flag_y + dy + h,
                   flag_x + dx:flag_x + dx + w]
        if roi.shape != (h, w):
            return None
        mask = roi > 175
        best, best_score = None, 0.0
        for number, template in digits.items():
            score = float((mask == template).mean())
            if score > best_score:
                best, best_score = number, score
        return best if best_score >= DIGIT_MATCH else None

    @property
    def laps(self):
        """Current lap per player, e.g. {1: 2, 2: 3, 3: 2}."""
        return dict(self._laps)

    @property
    def chips_fading(self):
        """True while the chips are mid-disappearance, the moment the
        post-race score bars start sliding in over the victory drive,
        a beat before race_end fires."""
        return self.in_race and self._presence > 0


class LapSession:
    """Accumulates LapReader events into one race's lap data.

    Feed every event; when a race ends, its numbers are held so they can
    be attached to the results post (which appears on screen after the
    race wraps up). The hold survives a spurious race_start/race_end
    pair, the reader sometimes hallucinates one between races, and it
    must not wipe a finished race's laps before they are posted. The
    hold is dropped once a real new race shows lap activity, so stale
    laps are never attached to the wrong race.
    """

    def __init__(self):
        self.start = None
        self.marks = {}     # player -> [lap-completion timestamps]
        self.finish = {}    # player -> finish timestamp
        self.ended_at = None
        self._held = None   # finished race awaiting post: (start, marks, finish)

    def feed(self, kind, player, t):
        """Consume one event; returns a human line for the log, or None."""
        if kind == "race_start":
            # Reset live tracking only; a finished race stays held until
            # it posts or a real new race proves it stale.
            self.start = t
            self.marks = {}
            self.finish = {}
            self.ended_at = None
            return "race started - lap timing on"
        if self.start is None:
            return None
        if kind == "lap":
            self._held = None
            laps = self.marks.setdefault(player, [])
            prev = laps[-1] if laps else self.start
            laps.append(t)
            return f"P{player} lap {len(laps)} done ({t - prev:.1f}s)"
        if kind == "finish":
            self.finish[player] = t
            laps = self.marks.get(player, [])
            prev = laps[-1] if laps else self.start
            return (f"P{player} finished - last lap {t - prev:.1f}s, "
                    f"total {t - self.start:.1f}s")
        if kind == "race_end":
            self.ended_at = t
            # A race that produced no timing at all (a spurious pair, or
            # a read failure) must not replace a real race's hold.
            if self.marks or self.finish:
                self._held = (self.start, dict(self.marks),
                              dict(self.finish))
            return "race over - waiting for the results screen"
        return None

    def _current(self):
        """The race a results post should carry: the live one while it
        has timing, else the held finished race."""
        if self.marks or self.finish:
            return self.start, self.marks, self.finish
        if self._held is not None:
            return self._held
        return self.start, self.marks, self.finish

    def lap_times(self):
        """{player: [lap seconds...]}, the finish closes the last lap."""
        start, marks, finish = self._current()
        out = {}
        for player, laps in marks.items():
            stamps = [start] + laps
            if player in finish:
                stamps.append(finish[player])
            out[player] = [round(b - a, 2)
                           for a, b in zip(stamps, stamps[1:])]
        return out

    def total_times(self):
        """{player: seconds} for players whose finish was seen."""
        start, _, finish = self._current()
        return {player: round(t - start, 2)
                for player, t in finish.items()}

    def clear(self):
        self.start = None
        self.marks = {}
        self.finish = {}
        self.ended_at = None
        self._held = None
