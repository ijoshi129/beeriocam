"""Regression test: run the colour reader across the screenshot archive.

Every PNG in screenshots/ acts as a fixture. The two frames listed in
EXPECTED are real Mario Kart World race-result panels and must read
exactly as recorded; every other frame (menus, Grand Prix standings,
the congratulations screen, live gameplay) must be rejected.

    python test_color_reader.py
"""

import sys
from pathlib import Path

import cv2

from vision.color_reader import ColorReader

SCREENSHOT_DIR = Path(__file__).resolve().parent / "screenshots"

# file -> list of (position, player_number)
EXPECTED = {
    "capture_20260706_225210_248.png": [(1, 1), (2, 2), (3, 3)],
    "capture_20260706_225610_675.png": [(1, 1), (2, 2), (3, 3)],
    # First live-session capture: 1st Dolphin (P2), 2nd Mario (P3),
    # 3rd Toadette (P1).
    "capture_20260707_151801_093.png": [(1, 2), (2, 3), (3, 1)],
    # Later the same night, P3 switched characters to Bowser, colours
    # keep identifying players regardless.
    "capture_20260707_154142_314.png": [(1, 2), (2, 1), (3, 3)],
    # First 2-player session: the result bars over the post-race drive
    # on Great ? Block Ruins. 1st Mario (P1), 2nd Luigi (P2).
    "capture_20260707_230530_288.png": [(1, 1), (2, 2)],
    # 3-player VS session: races 1 and 2 as posted (and verified) live.
    "capture_20260707_235035_304.png": [(1, 1), (2, 3), (3, 2)],
    "capture_20260707_235451_394.png": [(1, 2), (2, 1), (3, 3)],
    # 2-player prix, race 1 intermission: the "+N" score bars over the
    # victory drive. 1st Mario (P1), 2nd Luigi (P2). The other frames
    # from that night (gameplay the old reader misread as panels) stay
    # unlisted, they must reject.
    "capture_20260709_221259_972.png": [(1, 1), (2, 2)],
    # Desert Hills, 2P VS: an intermission that stayed readable for
    # over a second, the reader saw it correctly every time (Luigi
    # 1st), and the flow posted it seven times before the post-panel
    # hold existed. All seven frames are genuine positives; not
    # re-posting them is the capture flow's job, not the reader's.
    "capture_20260709_234702_639.png": [(1, 2), (2, 1)],
    "capture_20260709_234702_766.png": [(1, 2), (2, 1)],
    "capture_20260709_234702_942.png": [(1, 2), (2, 1)],
    "capture_20260709_234703_103.png": [(1, 2), (2, 1)],
    "capture_20260709_234703_230.png": [(1, 2), (2, 1)],
    "capture_20260709_234703_407.png": [(1, 2), (2, 1)],
    "capture_20260709_234703_566.png": [(1, 2), (2, 1)],
    # 2P VS on Faraway Oasis, first session after the reader learned to
    # pick the panel bars out of same-coloured scenery blobs. Orders
    # cross-checked against the lap reader's finish stamps.
    "capture_20260711_151005_365.png": [(1, 2), (2, 1)],
    "capture_20260711_151516_663.png": [(1, 1), (2, 2)],
}


def main():
    reader = ColorReader()
    failures = []
    checked = 0

    for path in sorted(SCREENSHOT_DIR.glob("*.png")):
        frame = cv2.imread(str(path))
        if frame is None:
            continue
        checked += 1
        result = reader.read_results(frame)
        want = EXPECTED.get(path.name)

        if want is None:
            if result.is_results_screen:
                rows = [(p.position, p.player_number) for p in result.players]
                failures.append(f"{path.name}: false positive {rows}")
        else:
            got = [(p.position, p.player_number) for p in result.players]
            if not result.is_results_screen:
                failures.append(f"{path.name}: missed a race result")
            elif got != want:
                failures.append(f"{path.name}: read {got}, expected {want}")

    for line in failures:
        print(f"FAIL  {line}")
    print(f"{checked} frames checked, {len(EXPECTED)} expected positives, "
          f"{len(failures)} failure(s).")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
