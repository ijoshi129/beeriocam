"""Track identification from the course-select map tooltip, no OCR.

When a track is picked on Mario Kart World's map, its name appears as
white text on a black tooltip. The game renders a given name identically
every time, so the binarised text image itself is the fingerprint: once
a tooltip crop has been associated with a track (the first time an admin
confirms a race on that track), every later appearance matches it
pixel-for-pixel and the race posts with its track already set.

The finder looks for a wide line of white text sitting on a dark box,
a combination nothing else on screen has, and normalises the crop to a
fixed height for matching.
"""

from pathlib import Path

import cv2
import numpy as np

TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"

# Normalised text height all crops are scaled to.
TEXT_HEIGHT = 24
# Agreement required to call two crops the same track name, and the
# margin the best match must have over the runner-up. Measured on live
# footage: the same name in different renderings (map card vs loading
# tooltip, different zooms) scores 0.83-0.96; the closest DIFFERENT
# names score 0.70. 0.82 splits them, and the margin rule breaks ties.
MATCH_SCORE = 0.82
MATCH_MARGIN = 0.03
# Two crops are considered literally the same sighting at this score.
SAME_CROP = 0.90
# The MARIOKART WORLD logo sits top-right on the map screen and nowhere
# else, which keeps menu labels (also white text on dark banners) out.
LOGO_MATCH = 0.6

_logo = cv2.imread(str(TEMPLATE_DIR / "map_logo.png"), cv2.IMREAD_GRAYSCALE)


def is_map_screen(frame):
    """True when the course-select map is on screen (logo top-right)."""
    gray = cv2.cvtColor(frame[0:200, -450:], cv2.COLOR_BGR2GRAY)
    score = cv2.matchTemplate(gray, _logo, cv2.TM_CCOEFF_NORMED).max()
    return float(score) >= LOGO_MATCH


def find_track_tooltip(frame):
    """Return the normalised text mask of the map tooltip, or None.

    A hit is a wide white text line whose surroundings are the dark
    tooltip box, on the map screen only. At most one is expected;
    multiple hits return None rather than guessing.
    """
    if not is_map_screen(frame):
        return None
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    white = (gray > 190).astype(np.uint8) * 255
    line = cv2.morphologyEx(white, cv2.MORPH_CLOSE,
                            cv2.getStructuringElement(cv2.MORPH_RECT, (21, 3)))
    contours, _ = cv2.findContours(line, cv2.RETR_EXTERNAL,
                                   cv2.CHAIN_APPROX_SIMPLE)
    hits = []
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        if not (80 < w < 560 and 14 < h < 48 and w / h > 2.2):
            continue
        if y < 210 and x + w > gray.shape[1] - 460:
            # The MARIOKART WORLD logo lives in this corner, white
            # text on the dark map, shaped just like a tooltip. It is
            # what gates this screen, never the answer.
            continue
        # A tight ring stays inside the tooltip's black pill; a wider
        # one bleeds onto the map, which is bright blue ocean on some
        # loading screens.
        pad = 6
        y0, y1 = max(0, y - pad), min(gray.shape[0], y + h + pad)
        x0, x1 = max(0, x - pad), min(gray.shape[1], x + w + pad)
        ring = gray[y0:y1, x0:x1].astype(float).copy()
        ring[y - y0:y - y0 + h, x - x0:x - x0 + w] = np.nan
        vals = ring[~np.isnan(ring)]
        if not len(vals) or (vals < 70).mean() < 0.75:
            continue
        hits.append((x, y, w, h))
    if len(hits) != 1:
        return None
    x, y, w, h = hits[0]
    crop = gray[y:y + h, x:x + w] > 190
    return _normalise(crop)


def find_card_text(frame):
    """The dark name text on the white map card (the browse-zoom view).

    Same font as the loading tooltip, opposite polarity, normalised
    crops from here match tooltip templates across renderings. Used to
    harvest template seeds from map-tour footage.
    """
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    white = (gray > 245).astype(np.uint8) * 255
    white = cv2.morphologyEx(white, cv2.MORPH_CLOSE,
                             cv2.getStructuringElement(cv2.MORPH_RECT,
                                                       (15, 15)))
    contours, _ = cv2.findContours(white, cv2.RETR_EXTERNAL,
                                   cv2.CHAIN_APPROX_SIMPLE)
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        if not (180 < w < 460 and 140 < h < 360 and 0.7 < w / h < 2.3):
            continue
        card = gray[y:y + h, x:x + w]
        strip = card[int(h * 0.70):, :]
        if (strip > 225).mean() < 0.45:
            continue
        glyphs = (strip < 130).astype(np.uint8) * 255
        line = cv2.morphologyEx(glyphs, cv2.MORPH_CLOSE,
                                cv2.getStructuringElement(cv2.MORPH_RECT,
                                                          (15, 3)))
        cts, _ = cv2.findContours(line, cv2.RETR_EXTERNAL,
                                  cv2.CHAIN_APPROX_SIMPLE)
        best = None
        for tc in cts:
            tx, ty, tw, th = cv2.boundingRect(tc)
            if 60 < tw < w - 8 and 10 < th < 40 and tw / th > 2.0:
                if best is None or tw > best[2]:
                    best = (tx, ty, tw, th)
        if best is None:
            continue
        tx, ty, tw, th = best
        return _normalise(strip[ty:ty + th, tx:tx + tw] < 130)
    return None


def _normalise(mask):
    ys, xs = np.where(mask)
    if not len(ys):
        return None
    tight = mask[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    scale = TEXT_HEIGHT / tight.shape[0]
    width = max(8, int(round(tight.shape[1] * scale)))
    return cv2.resize(tight.astype(np.uint8) * 255, (width, TEXT_HEIGHT),
                      interpolation=cv2.INTER_AREA)


def crops_match(a, b):
    """Agreement score between two normalised text masks (0..1).

    The two widths are stretched to match before comparing: the same
    name is rendered with slightly different letter tracking on the map
    card and the loading tooltip, and even a few percent of drift walks
    the letters out of pixel alignment by mid-word."""
    if a is None or b is None:
        return 0.0
    wa, wb = a.shape[1], b.shape[1]
    if min(wa, wb) / max(wa, wb) < 0.9:
        return 0.0
    width = min(wa, wb)
    pa = cv2.resize(a, (width, TEXT_HEIGHT),
                    interpolation=cv2.INTER_AREA) > 127
    pb = cv2.resize(b, (width, TEXT_HEIGHT),
                    interpolation=cv2.INTER_AREA) > 127
    return float((pa == pb).mean())


class TrackMatcher:
    """Matches tooltip crops against the learned template library.

    A track may have several template variants (the map renders names
    at different zoom levels); a crop matches a track through its best
    variant.
    """

    def __init__(self, templates=None):
        # {slug: {"name": str, "masks": [normalised uint8 image, ...]}}
        self.templates = templates or {}

    def identify(self, crop):
        """Return (slug, name) for a confident match, else None."""
        scored = sorted(
            ((max((crops_match(crop, m) for m in t["masks"]), default=0.0),
              slug)
             for slug, t in self.templates.items()),
            reverse=True)
        if not scored or scored[0][0] < MATCH_SCORE:
            return None
        if len(scored) > 1 and scored[0][0] - scored[1][0] < MATCH_MARGIN:
            return None
        slug = scored[0][1]
        return slug, self.templates[slug]["name"]

    @staticmethod
    def decode(png_bytes):
        arr = np.frombuffer(png_bytes, dtype=np.uint8)
        return cv2.imdecode(arr, cv2.IMREAD_GRAYSCALE)

    @staticmethod
    def encode(mask):
        ok, buf = cv2.imencode(".png", mask)
        return buf.tobytes() if ok else b""


class TrackScanner:
    """Watches idle (non-race) frames for the map tooltip and keeps the
    most frequently seen crop, the name the players actually settled
    on, as opposed to tracks briefly hovered over."""

    def __init__(self, every=5):
        self.every = every
        self._tick = 0
        self.candidates = []   # [count, mask]

    def update(self, frame):
        self._tick += 1
        if self._tick % self.every:
            return
        crop = find_track_tooltip(frame)
        if crop is None:
            return
        for entry in self.candidates:
            if crops_match(crop, entry[1]) >= SAME_CROP:
                entry[0] += 1
                return
        self.candidates.append([1, crop])

    def best(self, min_count=2):
        """The steadiest crop seen since the last reset, or None."""
        if not self.candidates:
            return None
        count, mask = max(self.candidates, key=lambda e: e[0])
        return mask if count >= min_count else None

    def reset(self):
        self.candidates = []
        self._tick = 0
