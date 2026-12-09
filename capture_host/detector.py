"""Local screen-stability detector.

Live gameplay moves everywhere; a results panel holds a large static
area even with karts animating behind it. This fires once when the
screen settles, then stays SPENT until the scene visibly changes from
the frame that fired, so one results screen produces one capture, not
a stream of duplicates, and a quiet stretch of gameplay can never wedge
the detector the way motion bookkeeping could.

The capture flow can also re-arm it early (`rearm()`) when a fired
screen turned out not to be a race result. Cheap: a downscale and a
frame subtraction; never calls a model.
"""

import time

import cv2

# A tiny grayscale frame is plenty to measure motion.
_DOWNSCALE = (160, 90)
# A per-pixel change at or below this (0-255) counts as "unchanged".
_PIXEL_DELTA = 8
# After a capture posts, the screen must differ from the fired frame by
# at least this fraction of pixels, held this long, before the detector
# re-arms. A results panel lingering on screen never gets near it;
# leaving the panel (menus, the next race) crosses it within a second.
_CHANGE_FRACTION = 0.35
_CHANGE_HOLD = 0.5
# After a fired screen is judged and rejected, just wait this long
# before judging again. Rejects are quiet and cheap, and a panel that
# was still animating in when first judged gets read again settled,
# a scene-change requirement would miss it, since bars sliding into
# place barely change the frame.
_REJECT_COOLDOWN = 1.5


class ScreenStabilityDetector:
    def __init__(self, stable_fraction=0.55, stable_seconds=1.0,
                 rearm_seconds=None):
        # rearm_seconds is accepted for config compatibility but unused:
        # re-arming is driven by the scene changing, not by a timer.
        self.stable_fraction = stable_fraction
        self.stable_seconds = stable_seconds
        self._prev = None
        self._static = 0.0
        self._still_since = None    # when the screen went still
        self._spent = None          # downscaled frame that fired
        self._change_since = None   # when the scene started differing
        self._cooldown_until = 0.0  # earliest next fire after a reject

    @property
    def static_fraction(self):
        """Fraction of the frame unchanged since the last frame (0..1)."""
        return self._static

    def state(self):
        """Short label for the preview overlay."""
        if self._spent is not None:
            return "WAITING for screen change"
        if self._still_since is None:
            return "MOTION"
        return "STABLE"

    def rearm(self, wait_for_motion=False):
        """Allow the detector to fire again. The capture flow calls this
        when a fired screen turned out not to be a race result.

        With `wait_for_motion`, the next fire is held back briefly so a
        rejected screen is not re-judged every frame; it is not blocked
        outright, because the same screen may simply have been caught
        before its panel finished animating in."""
        self._spent = None
        self._change_since = None
        self._still_since = None
        if wait_for_motion:
            self._cooldown_until = time.monotonic() + _REJECT_COOLDOWN

    def update(self, frame):
        """Feed one frame. Returns True once when the screen settles, then
        not again until the scene changes and it settles anew."""
        small = cv2.cvtColor(cv2.resize(frame, _DOWNSCALE),
                             cv2.COLOR_BGR2GRAY)
        if self._prev is None:
            self._prev = small
            return False

        diff = cv2.absdiff(small, self._prev)
        self._prev = small
        self._static = float((diff <= _PIXEL_DELTA).mean())
        now = time.monotonic()

        if self._spent is not None:
            # Spent, wait for the scene to move on from the frame that
            # fired. Compared against that snapshot, not frame-to-frame,
            # so slow drift and brief still patches cannot wedge it.
            changed = float((cv2.absdiff(small, self._spent)
                             > _PIXEL_DELTA).mean())
            if changed >= _CHANGE_FRACTION:
                if self._change_since is None:
                    self._change_since = now
                elif now - self._change_since >= _CHANGE_HOLD:
                    self._spent = None
                    self._change_since = None
                    self._still_since = None
            else:
                self._change_since = None
            return False

        # Armed, wait for the screen to settle.
        if self._static < self.stable_fraction:
            self._still_since = None
            return False
        if self._still_since is None:
            self._still_since = now
        if (now - self._still_since >= self.stable_seconds
                and now >= self._cooldown_until):
            self._spent = small.copy()
            self._still_since = None
            return True
        return False
