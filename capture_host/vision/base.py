"""The results-reader interface and shared parsing.

A ResultsReader turns a Mario Kart results-screen frame into structured
finishing data. There is one implementation today (Groq); this interface
keeps another model a drop-in option later.
"""

import json
from dataclasses import dataclass, field

import cv2


class VisionError(Exception):
    """The vision model failed or returned something unusable."""


@dataclass
class PlayerResult:
    character: str      # character name shown on the row, e.g. "Mario"
    position: int       # finishing position, 1-24
    player_number: int = 0  # 1-4 when identified by bar colour, else 0


@dataclass
class RaceReadResult:
    is_results_screen: bool
    players: list = field(default_factory=list)  # list[PlayerResult]
    raw_response: str = ""


class ResultsReader:
    """Turns a results-screen frame into structured finishing data."""

    # Cheap readers (local, milliseconds per frame) get consensus
    # reading: many frames per capture, majority vote. Expensive ones
    # (API-backed) read a single frame.
    cheap = False

    def read_results(self, frame):
        raise NotImplementedError


PROMPT = (
    "This image is from Mario Kart World; a coloured results panel may be "
    "shown over the game.\n\n"
    "After a race, Mario Kart World shows two similar panels in quick "
    "succession:\n"
    "  1. The SINGLE-RACE RESULT, each player's finishing place in the "
    "race that just ended. Each row shows only a position number, a "
    "character, and points.\n"
    "  2. The TOTAL STANDINGS, the running Grand Prix totals. It looks "
    "almost the same, but each row also has a small MOVEMENT SYMBOL at the "
    "far left, before the position number: an up arrow, a down arrow, or a "
    "flat dash.\n\n"
    "Only the SINGLE-RACE RESULT should be captured. Decide which this is:\n"
    "  - No results panel at all (live racing, a menu, a loading screen), "
    "set \"is_results_screen\" to false.\n"
    "  - A results panel whose rows have movement symbols (arrows or "
    "dashes) at the far left, or where two rows share the same position "
    "number, that is the TOTAL STANDINGS: set \"is_results_screen\" to "
    "false.\n"
    "  - A results panel with NO movement symbols and all distinct "
    "positions, that is the single-race result: set \"is_results_screen\" "
    "to true and read EVERY row.\n\n"
    "For each row of a single-race result report:\n"
    "  - \"character\": the character name shown on that row.\n"
    "  - \"position\": the number at the far left of the row (1 to 24).\n\n"
    "Return ONLY this JSON object, nothing else:\n"
    '{"is_results_screen": true, "players": '
    '[{"character": "Mario", "position": 1}]}'
)


def build_prompt():
    """The instruction sent to the vision model with the frame."""
    return PROMPT


def prepare_jpeg(frame, max_width=1280):
    """Downscale a wide frame and JPEG-encode it. A smaller image costs
    far fewer tokens at the vision API while keeping the panel readable."""
    height, width = frame.shape[:2]
    if width > max_width:
        scale = max_width / width
        frame = cv2.resize(frame, (max_width, round(height * scale)))
    ok, buf = cv2.imencode(".jpg", frame)
    if not ok:
        raise VisionError("could not encode the frame as JPEG")
    return buf.tobytes()


def parse_model_json(text):
    """Parse a model response into a RaceReadResult.

    Raises VisionError on output that cannot be used.
    """
    raw = text or ""
    cleaned = raw.strip()

    # Strip a ```json ... ``` code fence if the model added one.
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()

    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise VisionError(
            f"model did not return valid JSON: {exc}\n"
            f"raw response: {raw[:300]}"
        ) from exc
    if not isinstance(data, dict):
        raise VisionError("model response was not a JSON object")

    players = []
    for entry in data.get("players") or []:
        try:
            character = str(entry["character"]).strip()
            position = int(entry["position"])
        except (KeyError, TypeError, ValueError) as exc:
            raise VisionError(f"bad player entry {entry!r}: {exc}") from exc
        if not character:
            raise VisionError(f"empty character name in entry {entry!r}")
        if not 1 <= position <= 24:
            raise VisionError(f"finishing position {position} is out of range")
        players.append(PlayerResult(character=character, position=position))

    return RaceReadResult(
        is_results_screen=bool(data.get("is_results_screen")),
        players=players,
        raw_response=raw,
    )
