"""Regression test: replay capture footage through the lap reader.

Uses the reference clip recorded from a live session (two full 3-player
races on the Switch 2 -> ShadowCast chain). The clip lives in
screenshots/, which is local-only, when it is missing the test skips
rather than fails.

    python test_lap_reader.py
"""

import sys
from pathlib import Path

import cv2

from vision.lap_reader import LapReader

SCREENSHOT_DIR = Path(__file__).resolve().parent / "screenshots"

# Per clip: (kind, player, seconds) in the clip's own timebase, +/- a
# tolerance. Cross-checked against reality: the finish order of the
# first race (P2, P3, P1) matches the captured results panel from that
# session (Dolphin, Mario, Toadette), and the finish order of the last
# race matches a player-taken screenshot of the crossings.
EXPECTED = {
    "clip_20260707_151408.mp4": [
        ("race_start", 0,  64.3),
        ("lap", 3, 119.0), ("lap", 2, 119.1), ("lap", 1, 119.1),
        ("lap", 2, 167.8), ("lap", 1, 169.2), ("lap", 3, 170.3),
        ("finish", 2, 219.5), ("finish", 3, 219.8), ("finish", 1, 219.9),
        ("race_end", 0, 227.2),
        ("race_start", 0, 279.7),
        ("lap", 3, 311.0), ("lap", 1, 311.5), ("lap", 2, 312.9),
        ("lap", 3, 357.0), ("lap", 2, 357.4), ("lap", 1, 357.6),
        ("finish", 2, 411.0), ("finish", 1, 414.2), ("finish", 3, 414.5),
        ("race_end", 0, 422.0),
    ],
    "clip_20260707_153737.mp4": [
        ("race_start", 0,  34.6),
        ("lap", 3,  98.4), ("lap", 2,  99.1), ("lap", 1, 103.6),
        ("lap", 2, 155.2), ("lap", 1, 161.7), ("lap", 3, 170.4),
        ("finish", 2, 209.5), ("finish", 1, 216.5), ("finish", 3, 225.2),
        ("race_end", 0, 232.6),
        ("race_start", 0, 262.3),
        ("lap", 1, 317.9), ("lap", 3, 318.8), ("lap", 2, 320.5),
        ("lap", 3, 373.8), ("lap", 2, 375.6), ("lap", 1, 375.9),
        ("finish", 3, 424.2), ("finish", 2, 426.1), ("finish", 1, 427.5),
        ("race_end", 0, 435.0),
        ("race_start", 0, 463.7),
        ("lap", 1, 534.1), ("lap", 2, 537.8), ("lap", 3, 538.0),
        ("lap", 1, 584.1), ("lap", 3, 589.1), ("lap", 2, 591.6),
        ("finish", 1, 615.1), ("finish", 3, 620.8), ("finish", 2, 623.9),
        ("race_end", 0, 631.4),
    ],
    # 2-player prix, three races (5-lap beach, then two 3-lap tracks).
    # Finish order cross-checked against the on-screen intermissions:
    # Mario (P1) won races 1-2, Luigi (P2) won race 3, the final
    # totals (5-4) only work that way.
    "clip_20260709_220946.mp4": [
        ("race_start", 0,  23.4),
        ("lap", 2,  59.5), ("lap", 1,  60.1),
        ("lap", 1,  91.7), ("lap", 2,  92.0),
        ("lap", 1, 123.5), ("lap", 2, 124.4),
        ("lap", 1, 155.5), ("lap", 2, 156.9),
        ("finish", 1, 187.6), ("finish", 2, 189.2),
        ("race_end", 0, 197.0),
        ("race_start", 0, 224.5),
        ("lap", 1, 295.7), ("lap", 2, 297.0),
        ("lap", 1, 351.5), ("lap", 2, 354.4),
        ("finish", 1, 397.0), ("finish", 2, 400.6),
        ("race_end", 0, 408.4),
        ("race_start", 0, 447.1),
        ("lap", 2, 502.7), ("lap", 1, 503.3),
        ("lap", 2, 552.8), ("lap", 1, 553.4),
        ("finish", 2, 601.5), ("finish", 1, 605.3),
        ("race_end", 0, 612.8),
    ],
    # 2P VS on Rainbow Road: a 4-lap race (the total that exposed the
    # missing "/4" template) with a ~95s final section, and the score
    # phase plays over a globally dimmed frame. Finish order matches
    # the on-screen bars (Mario +2, Luigi +1).
    "clip_20260711_151600.mp4": [
        ("race_start", 0,  15.8),
        ("lap", 1,  94.8), ("lap", 2,  96.2),
        ("lap", 2, 159.4), ("lap", 1, 161.7),
        ("lap", 2, 224.6), ("lap", 1, 226.3),
        ("finish", 1, 321.3), ("finish", 2, 323.4),
        ("race_end", 0, 330.9),
    ],
}
TOLERANCE = 1.0


def replay(path):
    vc = cv2.VideoCapture(str(path))
    fps = vc.get(cv2.CAP_PROP_FPS)
    reader = LapReader()
    events = []
    i = 0
    while True:
        ok, frame = vc.read()
        if not ok:
            break
        events.extend(reader.update(frame, i / fps))
        i += 1
    vc.release()
    return i, events


def main():
    failures = []
    ran = 0
    for name, expected in EXPECTED.items():
        path = SCREENSHOT_DIR / name
        if not path.exists():
            print(f"skipped: {name} not present")
            continue
        ran += 1
        frames, events = replay(path)
        if len(events) != len(expected):
            failures.append(f"{name}: expected {len(expected)} events, "
                            f"got {len(events)}: {events}")
            continue
        for got, want in zip(events, expected):
            kind, player, t = got
            wkind, wplayer, wt = want
            if (kind, player) != (wkind, wplayer) or abs(t - wt) > TOLERANCE:
                failures.append(f"{name}: got {got}, expected {want}")
        print(f"{name}: {frames} frames, {len(events)} events")

    for line in failures:
        print(f"FAIL  {line}")
    print(f"{ran} clip(s) replayed, {len(failures)} failure(s).")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
