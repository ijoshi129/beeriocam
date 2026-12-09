"""Run the colour results-reader on saved frames.

A development tool: point it at one or more screenshots (or a whole
directory) and it prints what the reader sees in each, so detection can
be checked and tuned without the Switch plugged in.

    python read_frame.py screenshots/capture_20260706_225610_675.png
    python read_frame.py screenshots
"""

import argparse
import sys
from pathlib import Path

import cv2

from vision.color_reader import ColorReader


def iter_images(paths):
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            yield from sorted(path.glob("*.png"))
            yield from sorted(path.glob("*.jpg"))
        else:
            yield path


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Run the colour results-reader on saved frames.")
    parser.add_argument("paths", nargs="+",
                        help="image files or directories of images")
    args = parser.parse_args(argv)

    reader = ColorReader()
    for path in iter_images(args.paths):
        frame = cv2.imread(str(path))
        if frame is None:
            print(f"{path.name}: could not read image")
            continue
        result = reader.read_results(frame)
        if not result.is_results_screen:
            print(f"{path.name}: not a race result")
            continue
        rows = ", ".join(
            f"{p.position}. P{p.player_number} ({p.character.lower()})"
            for p in result.players)
        print(f"{path.name}: RACE RESULT, {rows}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
