"""Night planner: "how many players, how many Switches" in, a format and
a schedule out.

Pure functions, no Flask and no database, so the rules live in one
place: the new-tournament modal previews a plan through /api/plan, the
app uses the same functions to seat groups on Switches, pick who
advances, and build the live run sheet on the tournament page.

The rules:

- A Switch seats at most four (split-screen, and the capture colours
  stop at P4), so players split into the fewest balanced groups of 4
  or fewer. Up to four players skip the group stage entirely.
- Who reaches the Grand Final depends on the group count: two groups
  send their top two, three send their winners plus the best
  runner-up, four send their winners.
- Switch count never changes the format, only the schedule: groups
  play one per Switch, in waves. Switches with capture are numbered
  first, so later waves and the final land on them.
"""

from math import ceil

MAX_PER_SWITCH = 4
MIN_PLAYERS = 3
MAX_PLAYERS = 16
MAX_GROUPS = 4
MAX_SWITCHES = 4


class PlanError(ValueError):
    """The inputs cannot make a tournament."""


def _plural(n, word):
    return f'{n} {word}' if n == 1 else f'{n} {word}s'


def _join(parts):
    """['a', 'b', 'c'] -> 'a, b and c'."""
    parts = list(parts)
    if len(parts) <= 1:
        return ''.join(parts)
    return ', '.join(parts[:-1]) + ' and ' + parts[-1]


# ── Format ────────────────────────────────────────────────────
def group_sizes(players):
    """Balanced group sizes, larger groups first: 13 -> [4, 3, 3, 3].
    Four players or fewer are a single group, which is the final."""
    if players <= MAX_PER_SWITCH:
        return [players]
    count = ceil(players / MAX_PER_SWITCH)
    base, extra = divmod(players, count)
    return [base + (1 if i < extra else 0) for i in range(count)]


def advance_rule(n_groups):
    """(seats per group, wildcard) for a group stage of this size. The
    wildcard is one extra seat for the best runner-up."""
    if n_groups <= 2:
        return 2, False
    if n_groups == 3:
        return 1, True
    return 1, False


def advance_slots(n_groups, group_size):
    """Seats one group sends to the final. A group never advances
    whole, so a 2-player head-to-head sends only its winner."""
    per_group, _ = advance_rule(n_groups)
    return min(per_group, max(1, group_size - 1))


def final_seats(sizes):
    """How many players the Grand Final seats for these group sizes."""
    if not sizes:
        return 0
    if len(sizes) == 1:
        return sizes[0]
    _, wildcard = advance_rule(len(sizes))
    seats = sum(advance_slots(len(sizes), size) for size in sizes)
    return min(MAX_PER_SWITCH, seats + (1 if wildcard else 0))


# ── Schedule ──────────────────────────────────────────────────
def assign_switches(n_heats, switches):
    """Seat heats on Switches in play order, one per Switch per wave:
    [(switch, order)], both 1-based, `order` being the heat's place in
    that Switch's queue. Extra Switches beyond the heat count go
    unused; later waves fill from Switch 1, where capture lives."""
    used = max(1, min(switches, n_heats))
    return [(i % used + 1, i // used + 1) for i in range(n_heats)]


def _check(players, switches, capture, races_per_heat):
    if not MIN_PLAYERS <= players <= MAX_PLAYERS:
        raise PlanError(
            f'A tournament needs {MIN_PLAYERS}-{MAX_PLAYERS} players')
    if not 1 <= switches <= MAX_SWITCHES:
        raise PlanError(f'Switches must be 1-{MAX_SWITCHES}')
    if not 0 <= capture <= switches:
        raise PlanError('Capture cannot exceed the number of Switches')
    if not 2 <= races_per_heat <= 6:
        raise PlanError('Races per heat must be 2-6')


def plan_tournament(players, switches=1, capture=0, races_per_heat=3):
    """The full plan for a night, as a JSON-ready dict. `steps` is the
    plain-language version, in the order things happen."""
    _check(players, switches, capture, races_per_heat)
    sizes = group_sizes(players)
    final_only = len(sizes) == 1
    final = {'switch': 1, 'capture': capture >= 1,
             'seats': final_seats(sizes)}

    if final_only:
        steps = [
            f'{players} players fit on one Switch: straight to a Grand '
            f'Final of {_plural(races_per_heat, "race")}, no group stage.',
            'Play it on Switch 1.',
            _capture_step(1, capture),
        ]
        return {
            'players': players, 'switches': switches, 'switches_used': 1,
            'capture': capture, 'races_per_heat': races_per_heat,
            'final_only': True, 'groups': [], 'waves': 0,
            'advance': {'per_group': 0, 'wildcard': False,
                        'final_seats': final['seats']},
            'final': final, 'total_races': races_per_heat, 'steps': steps,
        }

    per_group, wildcard = advance_rule(len(sizes))
    seating = assign_switches(len(sizes), switches)
    used = min(switches, len(sizes))
    groups = [{
        'label': chr(ord('A') + i), 'size': size,
        'switch': switch, 'order': order, 'capture': switch <= capture,
        'advance': advance_slots(len(sizes), size),
    } for i, (size, (switch, order)) in enumerate(zip(sizes, seating))]
    waves = max(g['order'] for g in groups)

    shape = (f'of {sizes[0]}' if len(set(sizes)) == 1
             else f'({", ".join(str(s) for s in sizes)})')
    steps = [f'{players} players: {len(sizes)} groups {shape}, '
             f'{_plural(races_per_heat, "race")} each.']
    for wave in range(1, waves + 1):
        seated = [f'Group {g["label"]} on Switch {g["switch"]}'
                  for g in groups if g['order'] == wave]
        lead = 'Start with' if wave == 1 else 'Then'
        if waves == 1:
            lead = 'All at once:' if len(seated) > 1 else 'Play'
        steps.append(f'{lead} {_join(seated)}.')
    if switches > used:
        steps.append(f'Only {used} of your {switches} Switches are needed.')

    seats = final['seats']
    if wildcard:
        who = 'Group winners plus the best runner-up'
    elif per_group >= 2:
        short = [g['label'] for g in groups if g['advance'] < per_group]
        who = 'The top 2 of each group'
        if short:
            who += (f' (only the winner of Group {_join(short)})')
    else:
        who = 'Group winners'
    steps.append(f'{who} reach a {seats}-player Grand Final on Switch 1.')
    steps.append(_capture_step(used, capture))

    return {
        'players': players, 'switches': switches, 'switches_used': used,
        'capture': capture, 'races_per_heat': races_per_heat,
        'final_only': False, 'groups': groups, 'waves': waves,
        'advance': {'per_group': per_group, 'wildcard': wildcard,
                    'final_seats': seats},
        'final': final,
        'total_races': (len(sizes) + 1) * races_per_heat,
        'steps': steps,
    }


def _capture_step(used, capture):
    """Which of the Switches in play record themselves."""
    covered = min(capture, used)
    if covered <= 0:
        return 'No capture tonight: enter every race by hand.'
    if covered >= used:
        return ('Every Switch in play auto-captures.' if used > 1
                else 'Switch 1 auto-captures.')
    auto = _join(f'Switch {n}' for n in range(1, covered + 1))
    manual = _join(f'Switch {n}' for n in range(covered + 1, used + 1))
    return (f'{auto} auto-capture{"s" if covered == 1 else ""}. '
            f'Enter races on {manual} by hand.')


# ── Live run sheet ────────────────────────────────────────────
def _heat(block, title):
    """One heat as the run sheet shows it."""
    pending = block.get('pending_count', 0)
    return {
        'session_id':    block['session_id'],
        'title':         title,
        'label':         block.get('label', ''),
        'players':       block.get('players', []),
        'player_colors': block.get('player_colors', {}),
        'race_count':    block.get('race_count', 0),
        'races_target':  block.get('races_target', 0),
        'done':          bool(block.get('done')),
        'pending_count': pending,
        'watcher':       bool(block.get('watcher')),
        'started':       bool(block.get('race_count', 0) or pending),
    }


def build_run_sheet(status, groups, final, switches, capture, champion=''):
    """What is on each Switch right now and what comes next, plus one
    headline saying what to do. Recomputed from the live standings on
    every render, so it advances by itself as heats finish.

    `groups` and `final` are the tournament overview's session blocks
    (each with switch, order, done, race_count, ...). Returns
    {action, headline, switches: [{num, capture, now, next, free,
    suggest}]}; action is play / review / advance / crown / done.
    """
    if status == 'complete':
        return {'action': 'done', 'switches': [],
                'headline': (f'{champion} is the champion.' if champion
                             else 'The tournament is over.')}

    if status == 'final' and final:
        num = final.get('switch') or 1
        heat = _heat(final, 'GRAND FINAL')
        card = {'num': num, 'capture': num <= capture, 'now': heat,
                'next': [], 'free': False, 'suggest': None}
        if heat['done']:
            action, headline = 'crown', ('The Grand Final is done. '
                                         'Crown the champion.')
        elif (heat['pending_count']
              and heat['race_count'] + heat['pending_count']
              >= heat['races_target']):
            action = 'review'
            headline = (f'Review {_plural(heat["pending_count"], "race")} '
                        'to finish the Grand Final.')
        else:
            action = 'play'
            race = min(heat['race_count'] + 1, heat['races_target'])
            headline = (f'Grand Final on Switch {num}: race {race} of '
                        f'{heat["races_target"]}.')
        return {'action': action, 'headline': headline, 'switches': [card]}

    # Group stage: each Switch works through its own queue.
    count = max([switches] + [g.get('switch') or 1 for g in groups])
    cards = []
    for num in range(1, count + 1):
        queue = sorted((g for g in groups if (g.get('switch') or 1) == num),
                       key=lambda g: (g.get('order') or 0, g.get('label', '')))
        left = [_heat(g, f'GROUP {g.get("label", "")}')
                for g in queue if not g.get('done')]
        cards.append({'num': num, 'capture': num <= capture,
                      'now': left[0] if left else None, 'next': left[1:],
                      'free': not left, 'suggest': None,
                      'assigned': bool(queue)})

    # A free Switch next to a queue is wasted time: offer it the first
    # heat still waiting its turn elsewhere.
    waiting = [h for c in cards for h in c['next'] if not h['started']]
    for card in cards:
        if card['free'] and waiting:
            card['suggest'] = waiting.pop(0)
    # Switches that never had a heat and have nothing to offer are noise.
    cards = [c for c in cards if c.pop('assigned') or c['suggest']]

    if groups and all(g.get('done') for g in groups):
        headline = 'Every group is done. Advance to the Grand Final.'
        if any(g.get('tie') for g in groups):
            headline += ' A tie at the cut line needs your call.'
        return {'action': 'advance', 'headline': headline, 'switches': cards}

    playing = [f'{c["now"]["title"].title()} on Switch {c["num"]}'
               for c in cards if c['now']]
    headline = f'Now playing: {_join(playing)}.'
    upcoming = [f'{h["title"].title()} on Switch {c["num"]}'
                for c in cards for h in c['next'][:1]]
    if upcoming:
        headline += f' Up next: {_join(upcoming)}.'
    stuck = [c['now'] for c in cards if c['now']
             and c['now']['pending_count']
             and (c['now']['race_count'] + c['now']['pending_count']
                  >= c['now']['races_target'])]
    action = 'play'
    if stuck:
        action = 'review'
        headline = (f'Review the captured races in '
                    f'{_join(h["title"].title() for h in stuck)} to move '
                    'on. ' + headline)
    return {'action': action, 'headline': headline, 'switches': cards}


# ── Capture target ────────────────────────────────────────────
def _raced(block):
    """Races run in a heat so far, counting ones waiting for review."""
    return block.get('race_count', 0) + block.get('pending_count', 0)


def _full(block):
    """Every race of the heat has been run. Captured races still
    waiting for review count: the players have moved on even if the
    admin has not confirmed yet."""
    return _raced(block) >= block.get('races_target', 0)


def capture_target(status, groups, final, switch, current=None):
    """The heat a watcher on `switch` should be posting to right now,
    or None when there is nothing for it to capture.

    It is the first heat in that Switch's queue with races left to
    run. `current` is the session id the watcher is on: a heat it has
    already started is kept until it fills, so discarding a bad read
    from an earlier heat (which reopens it) cannot drag the watcher
    back while the next group is mid-heat.
    """
    if status == 'complete':
        return None
    if status == 'final':
        if (final and (final.get('switch') or 1) == switch
                and not _full(final)):
            return final
        return None
    queue = sorted((g for g in groups if (g.get('switch') or 1) == switch),
                   key=lambda g: (g.get('order') or 0, g.get('label', '')))
    left = [g for g in queue if not _full(g)]
    for heat in left:
        if heat.get('session_id') == current and _raced(heat):
            return heat
    return left[0] if left else None
