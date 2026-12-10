"""Tests for the night planner (pure functions, no app needed).

Run with: python -m pytest test_planner.py -q
"""

import pytest

import planner


def block(label, switch, order, done=False, races=0, pending=0, **extra):
    """A minimal overview session block for run-sheet tests."""
    return {'session_id': ord(label or 'F'), 'label': label, 'switch': switch,
            'order': order, 'done': done, 'race_count': races,
            'races_target': 3, 'pending_count': pending,
            'players': ['a', 'b'], 'player_colors': {}, **extra}


# ── Format ────────────────────────────────────────────────────
def test_group_sizes_cover_every_head_count():
    for n in range(planner.MIN_PLAYERS, planner.MAX_PLAYERS + 1):
        sizes = planner.group_sizes(n)
        assert sum(sizes) == n
        assert max(sizes) <= planner.MAX_PER_SWITCH
        assert max(sizes) - min(sizes) <= 1          # balanced
        assert len(sizes) <= planner.MAX_GROUPS
        if n > 4:
            assert min(sizes) >= 2                   # a group is a race
    assert planner.group_sizes(4) == [4]
    assert planner.group_sizes(5) == [3, 2]
    assert planner.group_sizes(8) == [4, 4]
    assert planner.group_sizes(9) == [3, 3, 3]
    assert planner.group_sizes(13) == [4, 3, 3, 3]
    assert planner.group_sizes(16) == [4, 4, 4, 4]


def test_advancement_fills_the_final():
    assert planner.advance_rule(2) == (2, False)
    assert planner.advance_rule(3) == (1, True)
    assert planner.advance_rule(4) == (1, False)
    assert planner.final_seats([3]) == 3             # final only
    assert planner.final_seats([3, 2]) == 3          # a duel sends one
    assert planner.final_seats([4, 4]) == 4
    assert planner.final_seats([3, 3, 3]) == 4       # winners + wildcard
    assert planner.final_seats([4, 4, 4, 4]) == 4    # winners only
    # Nobody plans a final of one, or of more than a Switch seats.
    for n in range(planner.MIN_PLAYERS, planner.MAX_PLAYERS + 1):
        assert 2 <= planner.final_seats(planner.group_sizes(n)) <= 4


# ── Schedule ──────────────────────────────────────────────────
def test_assign_switches_runs_in_waves():
    assert planner.assign_switches(3, 2) == [(1, 1), (2, 1), (1, 2)]
    assert planner.assign_switches(4, 1) == [(1, 1), (1, 2), (1, 3), (1, 4)]
    assert planner.assign_switches(4, 4) == [(1, 1), (2, 1), (3, 1), (4, 1)]
    # Spare Switches stay unused rather than leaving gaps.
    assert planner.assign_switches(2, 4) == [(1, 1), (2, 1)]


def test_plan_thirteen_players_two_switches_one_capture():
    plan = planner.plan_tournament(13, switches=2, capture=1,
                                   races_per_heat=3)
    assert [g['size'] for g in plan['groups']] == [4, 3, 3, 3]
    assert [(g['label'], g['switch'], g['order']) for g in plan['groups']] \
        == [('A', 1, 1), ('B', 2, 1), ('C', 1, 2), ('D', 2, 2)]
    assert [g['capture'] for g in plan['groups']] == [True, False, True, False]
    assert plan['waves'] == 2
    assert plan['advance'] == {'per_group': 1, 'wildcard': False,
                               'final_seats': 4}
    assert plan['final'] == {'switch': 1, 'capture': True, 'seats': 4}
    assert plan['total_races'] == 15                 # 4 groups + the final
    text = ' '.join(plan['steps'])
    assert 'Group C on Switch 1' in text
    assert 'Switch 1 auto-captures' in text
    assert 'Switch 2 by hand' in text


def test_plan_final_only_and_spare_switches():
    plan = planner.plan_tournament(4, switches=3, capture=0)
    assert plan['final_only'] and plan['groups'] == []
    assert plan['final']['seats'] == 4 and plan['total_races'] == 3
    assert 'by hand' in ' '.join(plan['steps'])

    plan = planner.plan_tournament(8, switches=4, capture=4)
    assert plan['switches_used'] == 2 and plan['waves'] == 1
    assert 'Only 2 of your 4 Switches' in ' '.join(plan['steps'])
    assert 'Every Switch in play auto-captures' in ' '.join(plan['steps'])


@pytest.mark.parametrize('kwargs', [
    {'players': 2}, {'players': 17},
    {'players': 8, 'switches': 0}, {'players': 8, 'switches': 5},
    {'players': 8, 'switches': 2, 'capture': 3},
    {'players': 8, 'races_per_heat': 9},
])
def test_plan_rejects_bad_inputs(kwargs):
    with pytest.raises(planner.PlanError):
        planner.plan_tournament(**kwargs)


# ── Run sheet ─────────────────────────────────────────────────
def test_run_sheet_group_stage_queues():
    groups = [block('A', 1, 1, races=1), block('B', 2, 1), block('C', 1, 2)]
    rs = planner.build_run_sheet('group', groups, None, 2, 1)
    assert rs['action'] == 'play'
    one, two = rs['switches']
    assert one['capture'] and not two['capture']
    assert one['now']['label'] == 'A'
    assert [h['label'] for h in one['next']] == ['C']
    assert two['now']['label'] == 'B' and two['next'] == []
    assert 'Group A on Switch 1' in rs['headline']
    assert 'Up next: Group C on Switch 1' in rs['headline']


def test_run_sheet_advances_and_offers_a_free_switch():
    # B finished first: Switch 2 is free while C still waits behind A.
    groups = [block('A', 1, 1, races=1), block('B', 2, 1, done=True, races=3),
              block('C', 1, 2)]
    rs = planner.build_run_sheet('group', groups, None, 2, 1)
    two = rs['switches'][1]
    assert two['free'] and two['suggest']['label'] == 'C'

    # A finished: C moves to the front of Switch 1 by itself.
    groups[0] = block('A', 1, 1, done=True, races=3)
    rs = planner.build_run_sheet('group', groups, None, 2, 1)
    assert rs['switches'][0]['now']['label'] == 'C'

    # Everything done: time to advance, ties called out.
    groups[2] = block('C', 1, 2, done=True, races=3, tie=True)
    rs = planner.build_run_sheet('group', groups, None, 2, 1)
    assert rs['action'] == 'advance'
    assert 'tie' in rs['headline']


def test_run_sheet_flags_races_waiting_for_review():
    groups = [block('A', 1, 1, races=2, pending=1), block('B', 2, 1)]
    rs = planner.build_run_sheet('group', groups, None, 2, 2)
    assert rs['action'] == 'review'
    assert rs['headline'].startswith('Review')


def test_run_sheet_final_and_complete():
    final = block('', 1, 1, races=1)
    rs = planner.build_run_sheet('final', [], final, 2, 1)
    assert rs['action'] == 'play'
    assert rs['headline'] == 'Grand Final on Switch 1: race 2 of 3.'
    assert rs['switches'][0]['now']['title'] == 'GRAND FINAL'

    final = block('', 1, 1, races=3, done=True)
    assert planner.build_run_sheet('final', [], final, 2, 1)['action'] == 'crown'

    rs = planner.build_run_sheet('complete', [], final, 2, 1, champion='Maya')
    assert rs == {'action': 'done', 'switches': [],
                  'headline': 'Maya is the champion.'}


# ── Capture target ────────────────────────────────────────────
def test_capture_target_walks_the_queue():
    a, b, c = block('A', 1, 1), block('B', 2, 1), block('C', 1, 2)
    target = lambda **kw: planner.capture_target('group', [a, b, c], None, **kw)
    assert target(switch=1) is a
    assert target(switch=2) is b
    assert target(switch=3) is None

    # A race waiting for review counts: the players have moved on.
    a.update(race_count=2, pending_count=1)
    assert target(switch=1) is c
    b.update(race_count=3, done=True)
    assert target(switch=2) is None


def test_capture_target_does_not_drag_a_watcher_back():
    a = block('A', 1, 1, races=2)             # a bad read was discarded
    c = block('C', 1, 2, races=1)             # the next group is mid-heat
    target = lambda cur: planner.capture_target('group', [a, c], None, 1,
                                                current=cur)
    assert target(c['session_id']) is c       # stay with the heat in play
    assert target(None) is a                  # a fresh watcher starts at A
    c.update(race_count=0)
    assert target(c['session_id']) is a       # C not started: go replay A
    c.update(race_count=3)
    assert target(c['session_id']) is a       # C filled: back for the replay


def test_capture_target_final_and_complete():
    final = block('', 1, 1, races=1)
    assert planner.capture_target('final', [], final, 1) is final
    assert planner.capture_target('final', [], final, 2) is None
    final.update(race_count=3)
    assert planner.capture_target('final', [], final, 1) is None
    assert planner.capture_target('complete', [], final, 1) is None
