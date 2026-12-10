"""Tests for following a Switch: the follower and the flow's retargeting.

No capture device, no app and no footage needed; the app, the reader
and the detector are stand-ins.

    python test_follow.py        (or: python -m pytest test_follow.py)
"""

import sys

import numpy as np

from capture_flow import CaptureFlow, PANEL_CLEAR_CHECKS, GLIMPSE_EVERY
from follow import SwitchFollower
from mapping import session_maps
from vision.base import PlayerResult, RaceReadResult

FRAME = np.zeros((90, 160, 3), dtype=np.uint8)


def heat(sid, title, players):
    return {"id": sid, "name": f"Cup - {title.title()}", "title": title,
            "players": players,
            "player_numbers": {p: i for i, p in enumerate(players, 1)},
            "characters": {}}


GROUP_A = heat(1, "GROUP A", ["Ann", "Ben", "Cal"])
GROUP_C = heat(3, "GROUP C", ["Kim", "Lou"])
TOURNAMENT = {"id": 7, "name": "Cup", "status": "group"}


class FakeClient:
    """Stands in for the app: scripted heartbeat replies, recorded posts."""

    def __init__(self):
        self.reply = None           # what the next heartbeat returns
        self.beats = []             # (tournament_id, switch, session_id)
        self.posts = []             # (session_id, places)

    def follow_heartbeat(self, tournament_id, switch, session_id=None):
        self.beats.append((tournament_id, switch, session_id))
        return self.reply

    def post_capture(self, session_id, results, **_):
        self.posts.append((session_id, results["places"]))
        return {"race_id": len(self.posts), "status": "proposed"}


class FakeReader:
    """A results panel is on screen whenever `panel` is set: rows are
    the player numbers in finishing order."""
    cheap = True

    def __init__(self, order=(1, 2)):
        self.panel = False
        self.order = order
        self.reads = 0

    def sees_panel(self, frame):
        return self.panel

    def read_results(self, frame):
        self.reads += 1
        if not self.panel:
            return RaceReadResult(is_results_screen=False)
        return RaceReadResult(is_results_screen=True, players=[
            PlayerResult(character="", position=i, player_number=n)
            for i, n in enumerate(self.order, 1)])


class FakeDetector:
    static_fraction = 0.0

    def __init__(self):
        self.fire = False

    def update(self, frame):
        fired, self.fire = self.fire, False
        return fired

    def rearm(self, wait_for_motion=False):
        pass

    def state(self):
        return "MOTION"


class FakeLapReader:
    """Race state on demand; `events` are handed out on the next frame."""
    chips_fading = False

    def __init__(self):
        self.in_race = False
        self.events = []

    def update(self, frame, t):
        events, self.events = self.events, []
        return events


def make_flow(session, client, lap_reader=None):
    number_map, character_map = session_maps(session or {})
    reader = FakeReader()
    flow = CaptureFlow(reader, client, session, FakeDetector(), character_map,
                       number_map=number_map, save_captures=False,
                       notify_sound=False, log=lambda *_: None,
                       lap_reader=lap_reader)
    return flow, reader


def follow(flow, client, target, made=None):
    def factory(number_map):
        reader = FakeReader()
        reader.panel = flow.reader.panel
        if made is not None:
            made.append(sorted(number_map))
        return reader
    flow.follower = SwitchFollower(client, dict(TOURNAMENT), 1, target=target,
                                   reader_factory=factory,
                                   log=lambda *_: None)
    return flow.follower


def show_panel(flow, frames=6):
    """A results panel appears and the detector fires on it."""
    flow.reader.panel = True
    flow.detector.fire = True
    for _ in range(frames):
        flow.on_frame(FRAME)


def clear_panel(flow):
    """The panel leaves the screen long enough to release the hold."""
    flow.reader.panel = False
    for _ in range(PANEL_CLEAR_CHECKS * GLIMPSE_EVERY + 2):
        flow.on_frame(FRAME)


# ── The follower ──────────────────────────────────────────────
def test_follower_switches_heat_between_races():
    client = FakeClient()
    flow, _ = make_flow(GROUP_A, client)
    made = []
    follower = follow(flow, client, GROUP_A, made)

    client.reply = {"status": "group", "target": GROUP_A}
    follower.beat()
    assert client.beats[-1] == (7, 1, 1)          # reports the heat it is on
    assert follower.sync(flow) is False           # same heat: nothing to do

    client.reply = {"status": "group", "target": GROUP_C}
    follower.beat()
    flow._burst = {"reads": []}                   # mid-read: must wait
    assert follower.sync(flow) is False
    assert flow.session is GROUP_A
    flow._burst = None
    assert follower.sync(flow) is True
    assert flow.session is GROUP_C
    assert flow.number_map == {1: "Kim", 2: "Lou"}
    assert made == [[1, 2]]                       # reader rebuilt for 2 players
    assert follower.sync(flow) is False           # applied once
    follower.beat()
    assert client.beats[-1] == (7, 1, 3)


def test_follower_keeps_the_heat_when_the_app_is_unreachable():
    client = FakeClient()
    flow, _ = make_flow(GROUP_A, client)
    follower = follow(flow, client, GROUP_A)
    client.reply = None                           # timeout, connection refused
    follower.beat()
    assert follower.sync(flow) is False
    assert flow.session is GROUP_A


def test_follower_idles_then_picks_up_the_next_heat():
    client = FakeClient()
    flow, reader = make_flow(None, client)
    follower = follow(flow, client, None)
    assert "waiting" in flow.session_name

    # Nothing on this Switch: frames are not read and nothing posts.
    flow.reader.panel = True
    flow.detector.fire = True
    for _ in range(10):
        flow.on_frame(FRAME)
    assert reader.reads == 0 and client.posts == []
    assert "Switch 1" in flow.status
    flow.reader.panel = False
    flow.detector.fire = False

    client.reply = {"status": "final", "target": GROUP_C}
    follower.beat()
    flow.on_frame(FRAME)                          # sync runs inside on_frame
    assert flow.session is GROUP_C and flow.status != follower.idle_status()

    client.reply = {"status": "complete", "target": None}
    follower.beat()
    flow.on_frame(FRAME)
    assert flow.session is None
    assert flow.status == "tournament is over"

    client.reply = {"gone": True}                 # tournament deleted
    follower.beat()
    assert follower.idle_status() == "tournament no longer exists"


def test_follower_picks_up_a_renamed_roster():
    client = FakeClient()
    flow, _ = make_flow(GROUP_A, client)
    follower = follow(flow, client, GROUP_A)
    renamed = heat(1, "GROUP A", ["Anna", "Ben", "Cal"])
    client.reply = {"status": "group", "target": renamed}
    follower.beat()
    assert follower.sync(flow) is True
    assert flow.number_map[1] == "Anna"


# ── The flow, end to end ──────────────────────────────────────
def test_lingering_panel_does_not_post_to_the_next_heat():
    client = FakeClient()
    flow, _ = make_flow(GROUP_A, client)
    follower = follow(flow, client, GROUP_A)

    show_panel(flow)
    assert client.posts == [(1, {"1st": "Ann", "2nd": "Ben"})]

    # That race filled Group A: the app names Group C while Group A's
    # results panel is still on screen.
    client.reply = {"status": "group", "target": GROUP_C}
    follower.beat()
    flow.detector.fire = True
    for _ in range(12):
        flow.on_frame(FRAME)
    assert flow.session is GROUP_C
    assert len(client.posts) == 1                 # the old panel stays quiet

    clear_panel(flow)
    show_panel(flow)
    assert client.posts[-1] == (3, {"1st": "Kim", "2nd": "Lou"})
    assert len(client.posts) == 2


def test_no_switch_in_the_middle_of_a_race():
    client = FakeClient()
    laps = FakeLapReader()
    flow, _ = make_flow(GROUP_A, client, lap_reader=laps)
    follower = follow(flow, client, GROUP_A)

    laps.in_race = True
    laps.events = [("race_start", 0, 0.0)]
    flow.on_frame(FRAME, t=0.0)

    # An admin moves another heat to the front mid-race.
    client.reply = {"status": "group", "target": GROUP_C}
    follower.beat()
    flow.on_frame(FRAME, t=1.0)
    assert flow.session is GROUP_A and not flow.can_retarget()

    # The race ends; its result has not been read yet, so still Group A.
    laps.in_race = False
    laps.events = [("race_end", 0, 60.0)]
    flow.on_frame(FRAME, t=60.0)
    assert flow.session is GROUP_A and not flow.can_retarget()

    # The panel is read and posts to the heat the race belonged to...
    flow.reader.panel = True
    flow.detector.fire = True
    for i in range(6):
        flow.on_frame(FRAME, t=61.0 + i / 30)
    assert client.posts == [(1, {"1st": "Ann", "2nd": "Ben"})]
    # ...and only then does the watcher move on.
    flow.on_frame(FRAME, t=62.0)
    assert flow.session is GROUP_C


# ── Picking what to follow ────────────────────────────────────
def test_follow_choices_and_command_line_pick():
    from types import SimpleNamespace
    from watch import choose_target, follow_choices, pick_follow

    tournaments = [{"id": 7, "name": "Cup", "status": "group", "switches": [
        {"switch": 1, "capture": False, "target": GROUP_A},
        {"switch": 2, "capture": True, "target": None}]}]
    labels = [label for label, _ in follow_choices(tournaments)]
    # The Switch with capture leads, whatever its number.
    assert labels[0].startswith("Cup - follow Switch 2")
    assert "nothing to play yet" in labels[0]
    assert "now: GROUP A" in labels[1] and "marked manual" in labels[1]
    assert follow_choices([]) == [] and follow_choices(None) == []

    assert pick_follow(tournaments, 7, None)["switch"] == 1   # default
    assert pick_follow(tournaments, 7, 2)["target"] is None
    assert pick_follow(tournaments, 7, 3) is None
    assert pick_follow(tournaments, 8, 1) is None

    args = SimpleNamespace(tournament=7, switch=1, session=None)
    session, follow = choose_target([], tournaments, args)
    assert session is GROUP_A and follow["switch"] == 1
    args = SimpleNamespace(tournament=7, switch=2, session=None)
    session, follow = choose_target([], tournaments, args)
    assert session is None and follow["switch"] == 2          # idle start
    args = SimpleNamespace(tournament=None, switch=None, session=5)
    plain = {"id": 5, "name": "Night", "players": ["Ann"]}
    assert choose_target([plain], tournaments, args) == (plain, None)


def main():
    tests = [(name, fn) for name, fn in sorted(globals().items())
             if name.startswith("test_") and callable(fn)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"ok    {name}")
        except AssertionError as exc:
            failed += 1
            print(f"FAIL  {name}: {exc!r}")
    print(f"{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
