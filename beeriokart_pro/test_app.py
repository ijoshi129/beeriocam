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


def make_tournament(c, name='Cup', races=2, groups=None):
    groups = groups or [
        [{'name': 'Maya'}, {'name': 'Ishaan'}, {'name': 'Chris'},
         {'name': 'Sam'}],
        [{'name': 'Dylan'}, {'name': 'Alex'}, {'name': 'Jordan'}],
    ]
    r = c.post('/tournaments', json={
        'name': name, 'races_per_heat': races, 'groups': groups})
    return r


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
