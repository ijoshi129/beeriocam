"""API tests for Beerio Kart Pro.

Run with: python -m pytest test_app.py -q

Each test gets a fresh database in a temp directory; the capture token
is pinned via the env-override path so the capture API is testable
without reading the settings table.
"""

import json

import pytest

import app as beerio


# ── Fixtures ──────────────────────────────────────────────────
@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(beerio, 'DB_PATH', str(tmp_path / 'beerio.db'))
    monkeypatch.setattr(beerio, 'CAPTURES_DIR', str(tmp_path / 'captures'))
    monkeypatch.setattr(beerio, 'TRACK_TEMPLATES_DIR',
                        str(tmp_path / 'track_templates'))
    monkeypatch.setattr(beerio, 'CAPTURE_TOKEN_ENV', 'testtoken')
    monkeypatch.setattr(beerio, '_watcher_seen', {})
    beerio.init_db()
    beerio.app.config['TESTING'] = True
    with beerio.app.test_client() as c:
        yield c


def login(c, password='kart'):
    # The login page redirects when a role is already set, so switching
    # roles mid-test needs an explicit logout first.
    c.get('/logout')
    return c.post('/login', data={'password': password})


def make_session(c, name='Night', players=('P One', 'P Two')):
    r = c.post('/sessions', json={
        'name': name, 'players': [{'name': p} for p in players]})
    assert r.status_code == 200
    return r.get_json()['id']


def add_race(c, sid, places, track='Test Track'):
    r = c.post(f'/sessions/{sid}/races', json={
        'track_name': track,
        'results': {'places': {f'{i + 1}st' if i == 0 else f'{i + 1}th': p
                               for i, p in enumerate(places)}},
    })
    assert r.status_code == 200
    return r


def make_tournament(c, name='Cup', races=2, groups=None, **extra):
    groups = groups or [
        [{'name': 'Maya'}, {'name': 'Ishaan'}, {'name': 'Chris'},
         {'name': 'Sam'}],
        [{'name': 'Dylan'}, {'name': 'Alex'}, {'name': 'Jordan'}],
    ]
    r = c.post('/tournaments', json={
        'name': name, 'races_per_heat': races, 'groups': groups, **extra})
    return r


def named_groups(*sizes):
    """Groups of the given sizes with generated names: A1, A2, B1..."""
    return [[{'name': f'{chr(65 + g)}{i + 1}'} for i in range(size)]
            for g, size in enumerate(sizes)]


def tdata(c, tid):
    return c.get(f'/tournaments/{tid}/data').get_json()


# ── Auth ──────────────────────────────────────────────────────
def test_login_roles(client):
    assert client.get('/').status_code == 302            # not logged in
    assert login(client, 'wrong').status_code == 200      # stays on login
    assert login(client, 'stats').status_code == 302      # viewer
    assert client.get('/').status_code == 302             # viewer: no index
    assert client.get('/stats').status_code == 200
    assert login(client).status_code == 302               # admin
    assert client.get('/').status_code == 200


# ── Sessions and races ────────────────────────────────────────
def test_session_and_race_flow(client):
    login(client)
    sid = make_session(client)
    add_race(client, sid, ['P One', 'P Two'])
    add_race(client, sid, ['P Two', 'P One'])

    data = client.get(f'/sessions/{sid}/data').get_json()
    assert len(data['races']) == 2
    standings = {s['player']: s for s in data['standings']}
    assert standings['P One']['points'] == standings['P Two']['points'] == 27

    rid = data['races'][0]['id']
    r = client.delete(f'/sessions/{sid}/races/{rid}')
    assert r.status_code == 200
    data = client.get(f'/sessions/{sid}/data').get_json()
    assert len(data['races']) == 1
    assert data['races'][0]['race_num'] == 1               # renumbered

    assert client.delete(f'/sessions/{sid}').get_json()['success']
    assert client.get(f'/sessions/{sid}/data').status_code == 404


# ── Capture API ───────────────────────────────────────────────
def test_capture_race_and_heartbeat(client):
    login(client)
    sid = make_session(client)

    bad = client.post('/api/capture/race', json={'session_id': sid},
                      headers={'X-Capture-Token': 'nope'})
    assert bad.status_code == 403

    hdrs = {'X-Capture-Token': 'testtoken'}
    r = client.post('/api/capture/race', headers=hdrs, json={
        'session_id': sid,
        'results': {'places': {'1st': 'P One'}},
    })
    body = r.get_json()
    assert body['status'] == 'proposed'
    assert body['missing_players'] == ['P Two']

    state = client.get(f'/sessions/{sid}/state').get_json()
    assert state['pending'] == [body['race_id']]
    assert state['watcher'] is False

    client.post('/api/capture/heartbeat', headers=hdrs,
                json={'session_id': sid})
    assert client.get(f'/sessions/{sid}/state').get_json()['watcher'] is True

    r = client.post(f"/sessions/{sid}/races/{body['race_id']}/confirm",
                    json={'track_name': 'Test Track'})
    assert r.status_code == 200
    assert client.get(f'/sessions/{sid}/state').get_json()['confirmed'] == \
        [body['race_id']]


# ── Tournament creation ───────────────────────────────────────
def test_tournament_validation(client):
    login(client)
    assert make_tournament(client, groups=[[{'name': 'A'}, {'name': 'B'}]]
                           ).status_code == 400            # 2 players total
    assert make_tournament(client, groups=[
        [{'name': f'P{i}'} for i in range(5)],
        [{'name': 'X'}, {'name': 'Y'}]]).status_code == 400  # 5 in a group
    assert make_tournament(client, groups=[
        [{'name': 'A'}, {'name': 'B'}, {'name': 'C'}],
        [{'name': 'a'}, {'name': 'D'}, {'name': 'E'}]]
        ).status_code == 400                                # dup name
    assert make_tournament(client, races=9).status_code == 400

    r = make_tournament(client)
    assert r.status_code == 200
    tid = r.get_json()['id']
    o = tdata(client, tid)
    assert [g['label'] for g in o['groups']] == ['A', 'B']
    assert o['status'] == 'group'
    assert o['final'] is None
    assert o['final_seats'] == 4

    # Children hidden from the index, sessions named after the groups
    page = client.get('/').get_data(as_text=True)
    assert 'Cup - Group A' not in page
    assert 'data-tournament-id' in page


def test_final_only_tournament(client):
    login(client)
    r = make_tournament(client, groups=[
        [{'name': 'Ann'}, {'name': 'Ben'}, {'name': 'Cal'}]])
    assert r.status_code == 200
    tid = r.get_json()['id']
    o = tdata(client, tid)
    assert o['status'] == 'final'
    assert o['groups'] == []
    assert o['final']['players'] == ['Ann', 'Ben', 'Cal']
    assert o['all_players'] == ['Ann', 'Ben', 'Cal']
    # No group stage to reopen
    assert client.delete(f'/tournaments/{tid}/final').status_code == 400


def test_duel_groups_advance_one(client):
    login(client)
    r = make_tournament(client, groups=[
        [{'name': 'W1'}, {'name': 'W2'}],
        [{'name': 'W3'}, {'name': 'W4'}]])
    assert r.status_code == 200
    o = tdata(client, r.get_json()['id'])
    assert [g['advance_slots'] for g in o['groups']] == [1, 1]
    assert o['final_seats'] == 2


# ── Group stage → final → champion ────────────────────────────
def test_full_tournament_flow(client):
    login(client)
    tid = make_tournament(client).get_json()['id']
    o = tdata(client, tid)
    ga = o['groups'][0]['session_id']
    gb = o['groups'][1]['session_id']

    add_race(client, ga, ['Maya', 'Ishaan', 'Chris', 'Sam'])
    add_race(client, ga, ['Ishaan', 'Maya', 'Sam', 'Chris'])
    add_race(client, gb, ['Dylan', 'Alex', 'Jordan'])
    add_race(client, gb, ['Dylan', 'Jordan', 'Alex'])

    o = tdata(client, tid)
    assert all(g['done'] for g in o['groups'])
    assert o['groups'][1]['tie'] is True                  # Alex/Jordan even
    assert [q['player'] for q in o['qualifiers']] == \
        ['Maya', 'Dylan', 'Ishaan', 'Alex']

    # Advance guards
    assert client.post(f'/tournaments/{tid}/advance',
                       json={'players': ['Maya', 'Nobody']}).status_code == 400
    assert client.post(f'/tournaments/{tid}/advance',
                       json={'players': ['Maya', 'maya']}).status_code == 400

    r = client.post(f'/tournaments/{tid}/advance',
                    json={'players': ['Maya', 'Dylan', 'Ishaan', 'Jordan']})
    assert r.get_json()['success']
    o = tdata(client, tid)
    assert o['status'] == 'final'
    assert o['final']['players'] == ['Maya', 'Dylan', 'Ishaan', 'Jordan']
    assert client.post(f'/tournaments/{tid}/advance',
                       json={'players': ['Maya', 'Dylan']}).status_code == 400

    # Crown guards, then crown
    assert client.post(f'/tournaments/{tid}/complete',
                       json={}).status_code == 400        # no final races
    fid = o['final']['session_id']
    add_race(client, fid, ['Dylan', 'Maya', 'Ishaan', 'Jordan'])
    assert client.post(f'/tournaments/{tid}/complete',
                       json={'champion': 'Chris'}).status_code == 400
    r = client.post(f'/tournaments/{tid}/complete', json={})
    assert r.get_json()['champion'] == 'Dylan'
    assert tdata(client, tid)['status'] == 'complete'

    # Uncrown keeps the final and its races
    assert client.post(f'/tournaments/{tid}/uncrown',
                       json={}).get_json()['success']
    o = tdata(client, tid)
    assert o['status'] == 'final' and o['champion'] == ''
    assert o['final']['race_count'] == 1

    # Back to groups deletes the final
    assert client.delete(f'/tournaments/{tid}/final').get_json()['success']
    o = tdata(client, tid)
    assert o['status'] == 'group' and o['final'] is None

    # Delete removes children and races
    assert client.delete(f'/tournaments/{tid}').get_json()['success']
    assert client.get(f'/tournaments/{tid}/data').status_code == 404
    assert client.get(f'/sessions/{ga}/data').status_code == 404


# ── Editing ───────────────────────────────────────────────────
def test_edit_tournament_renames_propagate(client):
    login(client)
    tid = make_tournament(client).get_json()['id']
    o = tdata(client, tid)
    ga = o['groups'][0]['session_id']
    add_race(client, ga, ['Maya', 'Ishaan', 'Chris', 'Sam'])

    # Roster guard on child sessions
    r = client.patch(f'/sessions/{ga}', json={'add_player': 'Extra'})
    assert r.status_code == 400

    # Duplicate and unknown renames rejected
    assert client.patch(f'/tournaments/{tid}', json={
        'renames': [{'from': 'Maya', 'to': 'sam'}]}).status_code == 400
    assert client.patch(f'/tournaments/{tid}', json={
        'renames': [{'from': 'Nobody', 'to': 'X'}]}).status_code == 400

    r = client.patch(f'/tournaments/{tid}', json={
        'name': 'Renamed Cup', 'races_per_heat': 4,
        'renames': [{'from': 'Maya', 'to': 'Maja'}]})
    assert r.get_json()['success']
    o = tdata(client, tid)
    assert o['name'] == 'Renamed Cup'
    assert o['races_per_heat'] == 4
    assert o['groups'][0]['name'] == 'Renamed Cup - Group A'
    assert o['groups'][0]['players'][0] == 'Maja'
    assert o['groups'][0]['standings'][0]['player'] == 'Maja'

    # Swapping two names in one save works
    r = client.patch(f'/tournaments/{tid}', json={
        'renames': [{'from': 'Chris', 'to': 'Sam'},
                    {'from': 'Sam', 'to': 'Chris'}]})
    assert r.get_json()['success']
    assert tdata(client, tid)['groups'][0]['players'][2:] == ['Sam', 'Chris']


def test_plain_session_add_player_still_works(client):
    login(client)
    sid = make_session(client)
    r = client.patch(f'/sessions/{sid}', json={'add_player': 'P Three'})
    assert r.get_json()['success']


# ── Viewer access ─────────────────────────────────────────────
def test_viewer_tournament_access(client):
    login(client)
    tid = make_tournament(client).get_json()['id']
    o = tdata(client, tid)
    sid = o['groups'][0]['session_id']

    login(client, 'stats')                                 # switch to viewer
    assert client.get(f'/tournaments/{tid}').status_code == 200
    assert client.get(f'/tournaments/{tid}/data').status_code == 200
    assert client.get(f'/tournaments/{tid}/state').status_code == 200
    # Mutations stay admin-only
    assert client.post(f'/tournaments/{tid}/advance',
                       json={'players': ['Maya', 'Dylan']}).status_code == 403
    assert client.delete(f'/tournaments/{tid}').status_code == 403
    # Session pages stay admin-only (redirect to stats)
    assert client.get(f'/sessions/{sid}').status_code == 302
    # Stats page lists the tournament with a bracket link
    page = client.get('/stats').get_data(as_text=True)
    assert 'TOURNAMENTS' in page and f'/tournaments/{tid}' in page


# ── Stats ─────────────────────────────────────────────────────
def test_titles_in_stats(client):
    login(client)
    tid = make_tournament(client, groups=[
        [{'name': 'Ann'}, {'name': 'Ben'}, {'name': 'Cal'}]]).get_json()['id']
    fid = tdata(client, tid)['final']['session_id']
    add_race(client, fid, ['Cal', 'Ann', 'Ben'])
    client.post(f'/tournaments/{tid}/complete', json={})

    page = client.get('/stats').get_data(as_text=True)
    assert 'TITLES' in page and '1 👑' in page
    player_page = client.get('/players/Cal').get_data(as_text=True)
    assert 'TOURNAMENT TITLES' in player_page


# ── Night planner ─────────────────────────────────────────────
def test_plan_endpoint(client):
    assert client.get('/api/plan?players=9').status_code in (302, 403)
    login(client)
    plan = client.get(
        '/api/plan?players=9&switches=2&capture=1&races=3').get_json()
    assert [g['size'] for g in plan['groups']] == [3, 3, 3]
    assert plan['advance']['wildcard'] is True
    assert plan['steps']
    assert client.get('/api/plan?players=17&switches=2').status_code == 400
    assert client.get('/api/plan?players=x').status_code == 400
    login(client, 'stats')
    assert client.get('/api/plan?players=9').status_code in (302, 403)


def test_sixteen_players_four_groups(client):
    login(client)
    assert make_tournament(client, groups=named_groups(4, 4, 4, 4, 2)
                           ).status_code == 400            # 5 groups
    assert make_tournament(client, groups=named_groups(4, 4, 4, 4),
                           switches=5).status_code == 400
    assert make_tournament(client, groups=named_groups(4, 4, 4, 4),
                           switches=2, capture_switches=3).status_code == 400

    r = make_tournament(client, groups=named_groups(4, 4, 4, 4),
                        switches=2, capture_switches=1)
    assert r.status_code == 200
    tid = r.get_json()['id']
    o = tdata(client, tid)
    assert [g['label'] for g in o['groups']] == ['A', 'B', 'C', 'D']
    assert [(g['switch'], g['order']) for g in o['groups']] == \
        [(1, 1), (2, 1), (1, 2), (2, 2)]
    assert [g['advance_slots'] for g in o['groups']] == [1, 1, 1, 1]
    assert o['final_seats'] == 4
    assert (o['switches'], o['capture_switches']) == (2, 1)

    # Winners only, no wildcard seat.
    for g in o['groups']:
        add_race(client, g['session_id'], g['players'])
        add_race(client, g['session_id'], g['players'])
    o = tdata(client, tid)
    assert [q['player'] for q in o['qualifiers']] == ['A1', 'B1', 'C1', 'D1']
    assert o['run_sheet']['action'] == 'advance'

    r = client.post(f'/tournaments/{tid}/advance',
                    json={'players': ['A1', 'B1', 'C1', 'D1']})
    assert r.get_json()['success']
    o = tdata(client, tid)
    assert o['final']['switch'] == 1
    assert o['run_sheet']['switches'][0]['now']['title'] == 'GRAND FINAL'


def test_run_sheet_follows_the_night(client):
    login(client)
    tid = make_tournament(client, groups=named_groups(3, 3, 3),
                          switches=2, capture_switches=1).get_json()['id']
    o = tdata(client, tid)
    a, b, c = (g['session_id'] for g in o['groups'])
    one, two = o['run_sheet']['switches']
    assert (one['now']['session_id'], two['now']['session_id']) == (a, b)
    assert [h['session_id'] for h in one['next']] == [c]
    assert one['capture'] is True and two['capture'] is False

    # Group B finishes first: Switch 2 frees up and is offered Group C.
    add_race(client, b, ['B1', 'B2', 'B3'])
    add_race(client, b, ['B1', 'B2', 'B3'])
    two = tdata(client, tid)['run_sheet']['switches'][1]
    assert two['free'] and two['suggest']['session_id'] == c

    # Move guards, then take the offer.
    url = f'/tournaments/{tid}/heats/{c}/switch'
    assert client.post(url, json={'switch': 3}).status_code == 400
    assert client.post(f'/tournaments/{tid}/heats/99999/switch',
                       json={'switch': 2}).status_code == 404
    assert client.post(url, json={'switch': 2}).get_json()['success']
    o = tdata(client, tid)
    one, two = o['run_sheet']['switches']
    assert two['now']['session_id'] == c and one['next'] == []
    state = client.get(f'/tournaments/{tid}/state').get_json()
    assert state['sessions'][str(c)]['switch'] == 2
    assert state['setup'] == [2, 1, 2]

    # A Switch goes home: its unfinished heat joins the one that is left.
    r = client.patch(f'/tournaments/{tid}', json={'switches': 1,
                                                  'capture_switches': 1})
    assert r.get_json()['success']
    o = tdata(client, tid)
    assert [g['switch'] for g in o['groups']] == [1, 1, 1]
    queue = o['run_sheet']['switches'][0]
    assert queue['now']['session_id'] == a
    assert [h['session_id'] for h in queue['next']] == [c]
    assert client.patch(f'/tournaments/{tid}',
                        json={'switches': 1, 'capture_switches': 2}
                        ).status_code == 400

    # Viewers see the sheet but cannot move heats.
    login(client, 'stats')
    assert tdata(client, tid)['run_sheet']['headline']
    assert client.post(url, json={'switch': 1}).status_code in (302, 403)


def test_old_tournaments_get_seated_on_upgrade(client):
    login(client)
    tid = make_tournament(client, groups=named_groups(3, 3, 3)
                          ).get_json()['id']
    conn = beerio.get_db()
    conn.execute('UPDATE sessions SET switch_num = 0, play_order = 0')
    conn.commit()
    conn.close()
    beerio.init_db()                      # the migration backfills seats
    o = tdata(client, tid)
    assert [(g['switch'], g['order']) for g in o['groups']] == \
        [(1, 1), (2, 1), (1, 2)]


# ── Watcher follows a Switch ──────────────────────────────────
def capture_post(c, sid, places):
    r = c.post('/api/capture/race', headers={'X-Capture-Token': 'testtoken'},
               json={'session_id': sid, 'results': {'places': {
                   f'{i + 1}th': p for i, p in enumerate(places)}}})
    assert r.status_code == 200
    return r.get_json()


def test_capture_targets_and_follow_heartbeat(client):
    hdrs = {'X-Capture-Token': 'testtoken'}
    assert client.get('/api/capture/targets').status_code == 403
    assert client.get('/api/capture/targets',
                      headers=hdrs).get_json() == {'tournaments': []}

    login(client)
    tid = make_tournament(client, races=3, groups=named_groups(3, 3, 3),
                          switches=2, capture_switches=1).get_json()['id']
    a, b, c = (g['session_id'] for g in tdata(client, tid)['groups'])

    t = client.get('/api/capture/targets',
                   headers=hdrs).get_json()['tournaments'][0]
    assert (t['id'], t['status']) == (tid, 'group')
    one, two = t['switches']
    assert (one['switch'], one['capture'], two['capture']) == (1, True, False)
    assert one['target']['id'] == a and two['target']['id'] == b
    assert one['target']['title'] == 'GROUP A'
    assert one['target']['player_numbers'] == {'A1': 1, 'A2': 2, 'A3': 3}

    def beat(switch, session_id=None, tournament=tid):
        return client.post('/api/capture/heartbeat', headers=hdrs, json={
            'tournament_id': tournament, 'switch': switch,
            'session_id': session_id})

    assert beat(1, tournament=999).status_code == 404
    assert beat(3).status_code == 400
    assert beat(1).get_json()['target']['id'] == a
    assert client.get(f'/sessions/{a}/state').get_json()['watcher'] is True

    # Two races captured, both waiting for review: still Group A.
    capture_post(client, a, ['A1', 'A2', 'A3'])
    capture_post(client, a, ['A2', 'A1', 'A3'])
    assert beat(1, a).get_json()['target']['id'] == a
    # The third fills the heat, confirmed or not: on to Group C.
    last = capture_post(client, a, ['A1', 'A3', 'A2'])
    reply = beat(1, a).get_json()
    assert reply['target']['id'] == c and reply['target']['title'] == 'GROUP C'

    # Group C gets going, then a bad read from Group A is discarded.
    # The watcher stays with the heat in play.
    capture_post(client, c, ['C1', 'C2', 'C3'])
    assert client.delete(
        f"/sessions/{a}/races/{last['race_id']}").get_json()['success']
    assert beat(1, c).get_json()['target']['id'] == c
    assert beat(1).get_json()['target']['id'] == a       # a fresh watcher

    # Fill everything, advance: the final lands on Switch 1 by itself.
    capture_post(client, a, ['A1', 'A3', 'A2'])
    for _ in range(2):
        capture_post(client, c, ['C1', 'C2', 'C3'])
    for _ in range(3):
        add_race(client, b, ['B1', 'B2', 'B3'])
    reply = beat(1, c).get_json()
    assert reply['target'] is None and reply['status'] == 'group'
    assert client.post(f'/tournaments/{tid}/advance', json={
        'players': ['A1', 'B1', 'C1']}).get_json()['success']
    reply = beat(1).get_json()
    assert reply['status'] == 'final'
    assert reply['target']['title'] == 'GRAND FINAL'
    assert reply['target']['players'] == ['A1', 'B1', 'C1']
    assert beat(2).get_json()['target'] is None

    # A finished tournament drops out of the list.
    fid = reply['target']['id']
    add_race(client, fid, ['A1', 'B1', 'C1'])
    assert client.post(f'/tournaments/{tid}/complete',
                       json={}).get_json()['success']
    assert beat(1, fid).get_json() == {'success': True, 'status': 'complete',
                                       'target': None}
    assert client.get('/api/capture/targets',
                      headers=hdrs).get_json() == {'tournaments': []}
