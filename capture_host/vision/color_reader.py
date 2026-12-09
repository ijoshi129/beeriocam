"""Reads Mario Kart World results panels by bar colour, no vision model.

In local multiplayer, every human player's row on the results panel is a
wide, fully saturated bar in that player's fixed colour:

    P1 yellow, P2 blue, P3 red, P4 green.

CPU rows (when CPUs race too) are dark and never match. Because the
single-race result panel is sorted by finishing position, the vertical
order of the coloured bars is the finishing order, no text needs to be
read at all.

Three similar panels appear around a race and only the first may be
captured:

    1. Single-race result, each row has a "+N" points column beside the
       running total, i.e. TWO white text groups on the bar's right half.
    2. Grand Prix total standings, movement arrows on the left, but
       crucially only ONE white text group (the total) on the right.
    3. Congratulations (end of prix), same single-total rows.

Counting white text groups on the right half of each bar separates
"read this" from "skip this" without OCR. Menu buttons ("Next Race")
are excluded the same way, plus by their taller shape.

Scenery in a player's colour can produce extra bar-shaped blobs, a
sunset sky reads as yellow and red for whole seconds at a time. The
real rows are found by choosing one blob per colour such that the
chosen set aligns and stacks like a panel; when the session's player
numbers are known, colours no player uses are not searched at all.

Hue ranges are calibrated from capture fixtures in screenshots/ (Switch 2
through a Genki ShadowCast); override them in config.json under
model.color.hues if a different capture chain shifts them.
"""

import itertools

import cv2
import numpy as np

from .base import PlayerResult, RaceReadResult, ResultsReader

# OpenCV hue is 0-179. Measured medians: yellow 23, blue 107, red 6,
# green 80, comfortably apart, so the windows below are generous.
DEFAULT_HUES = {
    1: (15, 32),    # yellow
    2: (95, 122),   # blue
    3: (0, 13),     # red (also matched near the 180 wrap)
    4: (60, 92),    # green
}
COLOR_NAMES = {1: "yellow", 2: "blue", 3: "red", 4: "green"}

# The prix bars are solid colour; green measured S~232 V~188, the rest
# S=V=255. Sky and track colours sit far below this.
SAT_MIN = 140
VAL_MIN = 140

# Bar geometry as fractions of the frame. Result bars measure about
# 0.40 x 0.051 of the frame, centred; menu buttons are ~0.088 tall.
BAR_MIN_W = 0.24
BAR_MIN_H = 0.028
BAR_MAX_H = 0.075
BAR_MAX_W = 0.72        # wider than any real bar; full-width = scenery
BAR_CENTER_X = (0.30, 0.80)
BAR_MIN_FILL = 0.45     # mask pixels / bbox area (text punches holes)
ALIGN_TOL = 0.05        # bars' left edges must agree within this
# All rows of one panel stack tightly: consecutive bars sit at most
# this fraction of the frame height apart (measured gaps: 2-5px).
# Scenery bands that ape bar shapes, sky at the top of a 2-player
# split, water at the bottom, sit half a screen apart and never stack.
BAR_STACK_GAP = 0.05

# Some screens draw the score bars over a globally dimmed frame,
# Rainbow Road's whole score phase measures a 99th-percentile V of ~73
# (bars included) against >=251 on every other measured screen. Hue
# and saturation survive the dim untouched, so a dim frame is
# re-brightened before thresholding. Frames darker than the floor are
# fade-to-black transitions; amplifying those only amplifies noise.
DIM_P99 = 200
DIM_FLOOR = 48

# White text detection inside a bar (low saturation, high value).
WHITE_S_MAX = 80
WHITE_V_MIN = 190
RIGHT_HALF = 0.52       # analyse the bar right of this fraction
MIN_GROUP_GAP = 0.055   # column gap (fraction of bar width) splitting groups
MIN_COL_HITS = 0.10     # column is "text" if this fraction of rows is white


def _bands(flags, max_gap):
    """Group a 1-D boolean array into (start, end) runs of True values,
    bridging gaps of up to `max_gap` False entries."""
    bands = []
    start = None
    gap = 0
    for i, flag in enumerate(flags):
        if flag:
            if start is None:
                start = i
            end = i
            gap = 0
        elif start is not None:
            gap += 1
            if gap > max_gap:
                bands.append((start, end + 1))
                start = None
    if start is not None:
        bands.append((start, end + 1))
    return bands


class ColorReader(ResultsReader):
    """Turns a results frame into finishing data using bar colours."""

    cheap = True   # local pixel work; consensus reading is affordable

    def __init__(self, hues=None, players=None):
        self.hues = {int(k): tuple(v) for k, v in (hues or DEFAULT_HUES).items()}
        if players:
            # Only look for colours someone in the session actually has:
            # in a 2-player race, a red scenery blob must not be able to
            # veto the yellow and blue rows in front of it.
            wanted = {int(p) for p in players} & set(self.hues)
            if len(wanted) >= 2:
                self.hues = {n: self.hues[n] for n in sorted(wanted)}

    def read_results(self, frame):
        hsv = self._hsv(frame)
        bars = self._panel_bars(hsv)
        if bars is None:
            return RaceReadResult(is_results_screen=False)

        # Single-race result rows carry a "+N" column and the total,
        # two white text groups right of centre. Standings, the
        # congratulations list, and menu buttons have at most one.
        if any(self._white_groups(hsv, box) < 2 for _, box in bars):
            return RaceReadResult(is_results_screen=False)

        bars.sort(key=lambda item: item[1][1])  # top-to-bottom
        players = [
            PlayerResult(character=COLOR_NAMES[number].upper(),
                         position=index, player_number=number)
            for index, (number, _) in enumerate(bars, start=1)
        ]
        return RaceReadResult(is_results_screen=True, players=players)

    def sees_panel(self, frame):
        """Cheap gate for the watcher's glimpse trigger: bar-shaped rows
        of at least two player colours, aligned and size-matched. No
        white-text check, so it goes true a beat before the readable
        "+N" phase, early enough to start a consensus burst that
        catches it."""
        return self._panel_bars(self._hsv(frame)) is not None

    @staticmethod
    def _hsv(frame):
        """BGR -> HSV, with a globally dimmed frame re-brightened so the
        fixed thresholds keep meaning what they were calibrated to."""
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        bright = float(np.percentile(hsv[::4, ::4, 2], 99))
        if DIM_FLOOR <= bright < DIM_P99:
            hsv[:, :, 2] = cv2.convertScaleAbs(hsv[:, :, 2],
                                               alpha=255.0 / bright)
        return hsv

    def _panel_bars(self, hsv):
        """One bar per colour, chosen so the set forms a single panel.

        A colour can yield several bar-shaped blobs (its row plus
        scenery); the panel is the choice of one blob per colour that
        aligns and stacks. Exactly one such choice must exist, none
        means no panel, several means the frame is ambiguous and the
        consensus burst simply skips it.
        """
        height, width = hsv.shape[:2]
        candidates = []
        for number, hue_range in self.hues.items():
            boxes = self._find_bars(hsv, hue_range, number)
            if boxes:
                candidates.append([(number, box) for box in boxes])
        if len(candidates) < 2:
            return None
        panel = None
        for combo in itertools.product(*candidates):
            if not self._aligned(combo, width):
                continue
            if not self._congruent(combo, width, height):
                continue
            if panel is not None:
                return None
            panel = list(combo)
        return panel

    @staticmethod
    def _aligned(bars, width):
        """All bars line up on at least one side. The left edge alone is
        not reliable: the yellow place-number glyph sits close enough to
        its bar to merge into it, smearing the measured left edge by up
        to a tenth of the frame while the right edge stays put."""
        for edges in ([box[0] for _, box in bars],
                      [box[0] + box[2] for _, box in bars]):
            if max(edges) - min(edges) <= ALIGN_TOL * width:
                return True
        return False

    @staticmethod
    def _congruent(bars, width, height):
        """The bars form one panel: none scenery-wide, and every pair
        of vertical neighbours nearly touches."""
        rows = sorted((box for _, box in bars), key=lambda b: b[1])
        if max(box[2] for box in rows) > BAR_MAX_W * width:
            return False
        for above, below in zip(rows, rows[1:]):
            if below[1] - (above[1] + above[3]) > BAR_STACK_GAP * height:
                return False
        return True

    def _find_bars(self, hsv, hue_range, number):
        """Return bounding boxes of result-bar-shaped blobs of one colour.

        Works on row/column coverage profiles rather than contours:
        scenery in the bar's colour (red rocks, yellow sand) never spans
        a quarter of the screen at near-solid coverage, while the bar
        does, even with the holes its own text punches in it.
        """
        height, width = hsv.shape[:2]
        low, high = hue_range
        mask = cv2.inRange(hsv, (low, SAT_MIN, VAL_MIN), (high, 255, 255))
        if number == 3:  # red straddles the hue wrap
            mask |= cv2.inRange(hsv, (174, SAT_MIN, VAL_MIN), (179, 255, 255))

        # Rows where this colour spans at least a bar's width inside the
        # zone the panel occupies, grouped into horizontal bands.
        zone = mask[:, int(BAR_CENTER_X[0] * width):
                       int(BAR_CENTER_X[1] * width)]
        covered = (zone.sum(axis=1) / 255) >= BAR_MIN_W * width

        boxes = []
        for y0, y1 in _bands(covered, max_gap=max(2, height // 270)):
            h = y1 - y0
            if not BAR_MIN_H * height <= h <= BAR_MAX_H * height:
                continue
            box = self._band_extent(mask, y0, y1, width)
            if box is None:
                continue
            x, w = box
            center = (x + w / 2) / width
            if not BAR_CENTER_X[0] <= center <= BAR_CENTER_X[1]:
                continue
            if cv2.countNonZero(mask[y0:y1, x:x + w]) < BAR_MIN_FILL * w * h:
                continue
            boxes.append((x, y0, w, h))
        return boxes

    @staticmethod
    def _band_extent(mask, y0, y1, width):
        """The bar's horizontal extent within a band: the longest run of
        columns that are mostly this colour, jumping the small holes the
        text glyphs leave."""
        cols = (mask[y0:y1].sum(axis=0) / 255) >= 0.5 * (y1 - y0)
        runs = _bands(cols, max_gap=max(6, int(width * 0.035)))
        if not runs:
            return None
        x0, x1 = max(runs, key=lambda r: r[1] - r[0])
        if x1 - x0 < BAR_MIN_W * width:
            return None
        return x0, x1 - x0

    @staticmethod
    def _white_groups(hsv, box):
        """Count white text groups on the right half of a bar."""
        x, y, w, h = box
        x0 = x + int(w * RIGHT_HALF)
        roi = hsv[y:y + h, x0:x + w]
        white = ((roi[:, :, 1] <= WHITE_S_MAX)
                 & (roi[:, :, 2] >= WHITE_V_MIN))
        text_cols = white.sum(axis=0) >= max(2, int(h * MIN_COL_HITS))

        groups = 0
        gap = max(6, int(w * MIN_GROUP_GAP))
        run_gap = gap  # start "outside" so a leading group counts
        for is_text in text_cols:
            if is_text:
                if run_gap >= gap:
                    groups += 1
                run_gap = 0
            else:
                run_gap += 1
        return groups
