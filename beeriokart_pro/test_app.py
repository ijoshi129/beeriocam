"""API tests for Beerio Kart Pro.

Run with: python -m pytest test_app.py -q

Each test gets a fresh database in a temp directory; the capture token
is pinned via the env-override path so the capture API is testable
without reading the settings table.
"""

import json
import re
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

import app as beerio

TEAM = 'beerio.cloudflareaccess.com'
AUD = 'test-aud-tag'
ADMIN_EMAIL = 'boss@gmail.com'
VIEWER_EMAIL = 'viewer@gmail.com'
KART_EMAIL = 'driver@gmail.com'

# One signing key for the whole run, published as the fake team's JWKS.
_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_JWK = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(_KEY.public_key()))
_JWK['kid'] = 'test-kid'


def access_token(email, aud=AUD, iss=f'https://{TEAM}', exp_in=600,
                 key=_KEY, kid='test-kid'):
    """A JWT shaped like the one Cloudflare Access puts on requests."""
    now = int(time.time())
    return jwt.encode({'email': email, 'aud': [aud], 'iss': iss,
                       'iat': now, 'exp': now + exp_in, 'sub': email},
                      key, algorithm='RS256', headers={'kid': kid})


# ── Fixtures ──────────────────────────────────────────────────
@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(beerio, 'DB_PATH', str(tmp_path / 'beerio.db'))
    monkeypatch.setattr(beerio, 'CAPTURES_DIR', str(tmp_path / 'captures'))
    monkeypatch.setattr(beerio, 'TRACK_TEMPLATES_DIR',
                        str(tmp_path / 'track_templates'))
    monkeypatch.setattr(beerio, 'CAPTURE_TOKEN_ENV', 'testtoken')
    monkeypatch.setattr(beerio, '_watcher_seen', {})
    monkeypatch.setattr(beerio, 'CF_ACCESS_TEAM_DOMAIN', TEAM)
    monkeypatch.setattr(beerio, 'CF_ACCESS_AUD', [AUD])
    monkeypatch.setattr(beerio, 'ADMIN_EMAILS', {ADMIN_EMAIL})
    monkeypatch.setattr(beerio, 'NEW_USER_ACCESS', 'none')
    monkeypatch.setattr(beerio, 'AUTH_DEV_EMAIL', '')
    monkeypatch.setattr(beerio, '_access_keys', {'keys': {}, 'fetched': 0.0})
    monkeypatch.setattr(beerio, '_fetch_access_certs',
                        lambda: {'keys': [_JWK]})
    beerio.init_db()
    conn = beerio.get_db()
    conn.executemany('INSERT INTO users (email, name, access) VALUES (?, ?, ?)',
                     [(VIEWER_EMAIL, 'viewer', 'stats'),
                      (KART_EMAIL, 'driver', 'kart')])
    conn.commit()
    conn.close()
    beerio.app.config['TESTING'] = True
    with beerio.app.test_client() as c:
        yield c


def login(c, who='admin'):
    """Act as a user signed in through Cloudflare Access: every request
    from here on carries their Access JWT. 'admin' / 'stats' / 'kart'
    pick a seeded user; anything else is taken as an email."""
    email = {'admin': ADMIN_EMAIL, 'kart': ADMIN_EMAIL,
             'stats': VIEWER_EMAIL, 'driver': KART_EMAIL}.get(who, who)
    c.environ_base['HTTP_CF_ACCESS_JWT_ASSERTION'] = access_token(email)
    return c.get('/login')


def logout(c):
    c.environ_base.pop('HTTP_CF_ACCESS_JWT_ASSERTION', None)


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
    assert client.get('/').status_code == 302            # not signed in
    assert client.get('/login').status_code == 401
    assert login(client, 'stats').status_code == 302      # viewer
    assert client.get('/').status_code == 302             # viewer: no index
    assert client.get('/stats').status_code == 200
    assert login(client).status_code == 302               # admin
    assert client.get('/').status_code == 200


def test_access_keys_back_off_when_cloudflare_is_unreachable(
        client, monkeypatch):
    calls = []

    def unreachable():
        calls.append(1)
        raise beerio.requests.ConnectionError('down')

    # Nothing cached yet: one attempt, then quiet for a minute, however
    # many requests arrive. Nobody is signed in, and nothing stalls.
    monkeypatch.setattr(beerio, '_fetch_access_certs', unreachable)
    hdrs = {'Cf-Access-Jwt-Assertion': access_token(ADMIN_EMAIL)}
    for _ in range(5):
        assert client.get('/stats', headers=hdrs).status_code == 302
    assert len(calls) == 1

    # Keys already held keep working after the hourly refresh fails.
    monkeypatch.setattr(beerio, '_fetch_access_certs',
                        lambda: {'keys': [_JWK]})
    beerio._access_keys['tried'] = 0.0
    assert client.get('/stats', headers=hdrs).status_code == 200
    monkeypatch.setattr(beerio, '_fetch_access_certs', unreachable)
    beerio._access_keys['fetched'] = time.time() - 2 * beerio.ACCESS_KEYS_TTL
    beerio._access_keys['tried'] = 0.0
    calls.clear()
    for _ in range(5):
        assert client.get('/stats', headers=hdrs).status_code == 200
    assert len(calls) == 1

    # Once the minute is up it asks again.
    beerio._access_keys['tried'] = time.time() - 61
    client.get('/stats', headers=hdrs)
    assert len(calls) == 2


def test_access_jwt_without_expiry_is_refused(client):
    now = int(time.time())
    forever = jwt.encode({'email': ADMIN_EMAIL, 'aud': [AUD],
                          'iss': f'https://{TEAM}', 'iat': now,
                          'sub': ADMIN_EMAIL},
                         _KEY, algorithm='RS256', headers={'kid': 'test-kid'})
    assert client.get('/stats', headers={
        'Cf-Access-Jwt-Assertion': forever}).status_code == 302
    assert client.get('/stats', headers={
        'Cf-Access-Jwt-Assertion': access_token(ADMIN_EMAIL)}
        ).status_code == 200


def test_access_jwt_must_verify(client):
    """Only a genuine Access JWT for this application signs anyone in;
    the email header on its own counts for nothing."""
    other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    bad = [
        access_token(ADMIN_EMAIL, key=other_key),          # forged
        access_token(ADMIN_EMAIL, aud='another-app'),       # other app
        access_token(ADMIN_EMAIL, iss='https://evil.cloudflareaccess.com'),
        access_token(ADMIN_EMAIL, exp_in=-120),             # expired
        access_token(ADMIN_EMAIL, kid='unknown-kid'),
        'not-a-jwt',
    ]
    for token in bad:
        client.environ_base['HTTP_CF_ACCESS_JWT_ASSERTION'] = token
        assert client.get('/').status_code == 302
        assert client.get('/api/settings/capture-token').status_code == 401
    logout(client)
    r = client.get('/', headers={'Cf-Access-Authenticated-User-Email':
                                 ADMIN_EMAIL})
    assert r.status_code == 302
    # The CF_Authorization cookie works as well as the header.
    client.set_cookie('CF_Authorization', access_token(ADMIN_EMAIL))
    assert client.get('/').status_code == 200


def test_unconfigured_access_fails_closed(client, monkeypatch):
    monkeypatch.setattr(beerio, 'CF_ACCESS_AUD', [])
    login(client)
    assert client.get('/').status_code == 302
    assert client.get('/login').status_code == 401
    # ...unless a developer opts into a fixed local identity.
    monkeypatch.setattr(beerio, 'AUTH_DEV_EMAIL', ADMIN_EMAIL)
    assert client.get('/').status_code == 200


def test_new_user_waits_for_admin(client):
    login(client, 'newbie@gmail.com')
    r = client.get('/login')
    assert r.status_code == 302 and r.location.endswith('/account')
    assert client.get('/account').status_code == 200
    assert client.get('/stats').status_code == 302
    assert client.get('/sessions/1/data').status_code == 403
    assert client.post('/sessions', json={'name': 'x'}).status_code == 403

    login(client)
    users = {u['email']: u for u in
             [dict(r) for r in beerio.get_db().execute('SELECT * FROM users')]}
    newbie = users['newbie@gmail.com']
    assert newbie['access'] == 'none' and newbie['name'] == 'newbie'
    assert client.get('/admin/users').status_code == 200
    r = client.patch(f'/admin/users/{newbie["id"]}', json={'access': 'stats'})
    assert r.status_code == 200 and r.get_json()['user']['access'] == 'stats'

    login(client, 'newbie@gmail.com')
    assert client.get('/stats').status_code == 200
    assert client.get('/').status_code == 302
    assert client.get('/admin/users').status_code == 302


def test_access_levels(client):
    login(client)
    sid = make_session(client)
    # Kart + stats: runs the games, but no users page or settings.
    login(client, 'driver')
    assert client.get('/').status_code == 200
    assert client.get(f'/sessions/{sid}').status_code == 200
    add_race(client, sid, ['P One', 'P Two'])
    assert client.get('/admin/users').status_code == 302
    assert client.get('/api/settings/capture-token').status_code == 403
    assert client.patch('/admin/users/1', json={}).status_code == 403
    # Stats only: read-only pages, no kart routes.
    login(client, 'stats')
    assert client.get('/stats').status_code == 200
    assert client.get('/players/P One').status_code == 200
    assert client.get(f'/sessions/{sid}').status_code == 302
    assert client.get(f'/sessions/{sid}/data').status_code == 403
    assert client.delete(f'/sessions/{sid}').status_code == 403
    # Admin: everything.
    login(client)
    assert client.get('/api/settings/capture-token').status_code == 200


def test_admin_user_management(client):
    login(client)
    conn = beerio.get_db()
    ids = {r['email']: r['id'] for r in
           conn.execute('SELECT id, email FROM users')}
    conn.close()
    viewer, me = ids[VIEWER_EMAIL], ids[ADMIN_EMAIL]
    assert client.patch(f'/admin/users/{viewer}',
                        json={'access': 'root'}).status_code == 400
    assert client.patch('/admin/users/999', json={}).status_code == 404
    r = client.patch(f'/admin/users/{viewer}',
                     json={'is_admin': True, 'player_name': 'P One'})
    assert r.get_json()['user']['is_admin'] is True
    # The new admin can manage users too.
    login(client, 'stats')
    assert client.get('/admin/users').status_code == 200
    assert client.get('/').status_code == 200
    assert client.patch(f'/admin/users/{viewer}',
                        json={'is_admin': False}).status_code == 400
    # ADMIN_EMAILS admins stay admins whatever the flag says.
    client.patch(f'/admin/users/{me}', json={'is_admin': False})
    login(client)
    assert client.get('/admin/users').status_code == 200
    assert client.delete(f'/admin/users/{me}').status_code == 400
    assert client.delete(f'/admin/users/{viewer}').status_code == 200
    login(client, 'stats')                     # comes back as a new user
    assert client.get('/stats').status_code == 302


def test_account_link_lands_on_player_page(client):
    login(client)
    make_session(client, players=('Maya', 'Sam'))
    login(client, 'stats')
    r = client.patch('/account', json={'name': 'Viewer V',
                                       'player_name': 'Maya',
                                       'access': 'kart'})
    assert r.status_code == 200
    r = login(client, 'stats')
    assert r.location.endswith('/players/Maya')
    assert client.get('/').status_code == 302          # access unchanged
    page = client.get('/account').get_data(as_text=True)
    assert 'Viewer V' in page and 'Maya' in page


def test_capture_api_needs_no_sso(client):
    logout(client)
    r = client.get('/api/capture/sessions',
                   headers={'X-Capture-Token': 'testtoken'})
    assert r.status_code == 200


def test_export_api_is_read_only_and_needs_its_own_token(client):
    login(client)
    tid = make_tournament(client).get_json()['id']
    sid = tdata(client, tid)['groups'][0]['session_id']
    add_race(client, sid, ['Maya', 'Ishaan', 'Chris', 'Sam'])
    solo = make_session(client)
    night = client.post('/nights', json={
        'name': 'Casual', 'players': [{'name': n} for n in 'ABCDE']}).get_json()
    token = client.get('/api/settings/capture-token').get_json()['export_token']
    captured = client.post(
        '/api/capture/race', headers={'X-Capture-Token': 'testtoken'},
        json={'session_id': solo, 'results': {'places': {'1st': 'P One'}},
              'lap_times': {'P One': [40.5, 41.25]}}).get_json()
    logout(client)

    for bad in ({}, {'X-Export-Token': 'testtoken'}, {'X-Export-Token': 'é'}):
        for path in ('', f'/tournaments/{tid}', f'/sessions/{solo}',
                     '/captures/1.jpg'):
            assert client.get('/api/export' + path, headers=bad).status_code == 403

    hdrs = {'X-Export-Token': token}
    index = client.get('/api/export', headers=hdrs).get_json()
    assert tid in [t['id'] for t in index['tournaments']]
    assert [s['id'] for s in index['sessions']] == [solo]

    full = client.get(f'/api/export/tournaments/{tid}', headers=hdrs)
    assert ADMIN_EMAIL not in full.get_data(as_text=True)
    first = next(s for s in full.get_json()['sessions'] if s['id'] == sid)
    assert first['races'][0]['results']['places']['1st'] == 'Maya'
    assert first['standings'][0]['player'] == 'Maya'

    assert client.get(f"/api/export/tournaments/{night['id']}",
                      headers=hdrs).status_code == 200
    one = client.get(f'/api/export/sessions/{solo}', headers=hdrs).get_json()
    assert one['pending'][0]['id'] == captured['race_id']
    assert one['pending'][0]['lap_times'] == {'P One': [40.5, 41.25]}
    assert client.get('/api/export/sessions/999', headers=hdrs).status_code == 404

    # The token opens nothing else, and is not the capture token.
    assert client.get(f'/tournaments/{tid}/data', headers=hdrs).status_code == 401
    assert client.get('/api/capture/sessions',
                      headers={'X-Capture-Token': token}).status_code == 403

    login(client, 'driver')
    assert client.post('/api/settings/export-token/regenerate').status_code == 403
    login(client)
    assert client.post('/api/settings/export-token/regenerate').status_code == 200
    assert client.get('/api/export', headers=hdrs).status_code == 403


def test_logout_ends_access_session(client):
    login(client)
    r = client.get('/logout')
    assert r.status_code == 302
    assert r.location.endswith('/cdn-cgi/access/logout')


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


def test_capture_retry_with_same_id_does_not_duplicate(client):
    login(client)
    sid = make_session(client)
    hdrs = {'X-Capture-Token': 'testtoken'}
    post = {'session_id': sid, 'capture_id': 'abc123',
            'results': {'places': {'1st': 'P One', '2nd': 'P Two'}}}
    first = client.post('/api/capture/race', headers=hdrs, json=post)
    again = client.post('/api/capture/race', headers=hdrs, json=post)
    assert first.get_json()['race_id'] == again.get_json()['race_id']
    assert again.get_json()['duplicate'] is True
    assert client.get(f'/sessions/{sid}/state').get_json()['pending'] == \
        [first.get_json()['race_id']]


def test_reopened_capture_keeps_its_number_while_more_races_arrive(client):
    login(client)
    sid = make_session(client)
    beerio.set_setting('auto_confirm', '1')
    rid = capture_post(client, sid, ['P One', 'P Two'])['race_id']
    assert client.post(f'/sessions/{sid}/races/{rid}/reopen').status_code == 200
    assert client.get(f'/sessions/{sid}/data').get_json()['next_race_num'] == 2
    capture_post(client, sid, ['P Two', 'P One'])
    confirm(client, sid, rid)
    races = client.get(f'/sessions/{sid}/data').get_json()['races']
    assert [r['race_num'] for r in races] == [1, 2]


def test_capture_review_note_shows_on_the_pending_race(client):
    login(client)
    sid = make_session(client)
    hdrs = {'X-Capture-Token': 'testtoken'}
    client.post('/api/capture/race', headers=hdrs, json={
        'session_id': sid, 'needs_review': True,
        'review_note': 'No finish seen for P Two: suggested DQ.',
        'results': {'places': {'1st': 'P One', '2nd': 'P Two'},
                    'dqs': ['P Two'], 'penalties': {}},
    })
    pending = client.get(f'/sessions/{sid}/data').get_json()['pending'][0]
    assert pending['review_note'].startswith('No finish seen')
    assert pending['results']['dqs'] == ['P Two']
    assert 'suggested DQ' in client.get(f'/sessions/{sid}').get_data(
        as_text=True)


def test_capture_undo(client, monkeypatch):
    login(client)
    sid = make_session(client)
    hdrs = {'X-Capture-Token': 'testtoken'}
    rid = client.post('/api/capture/race', headers=hdrs, json={
        'session_id': sid,
        'results': {'places': {'1st': 'P One', '2nd': 'P Two'}},
    }).get_json()['race_id']

    assert client.post(f'/api/capture/race/{rid}/undo',
                       headers={'X-Capture-Token': 'nope'}).status_code == 403
    assert client.post('/api/capture/race/9999/undo',
                       headers=hdrs).status_code == 404
    r = client.post(f'/api/capture/race/{rid}/undo', headers=hdrs)
    assert r.status_code == 200
    assert client.get(f'/sessions/{sid}/state').get_json()['pending'] == []

    # Past the window: the watcher can no longer take it back.
    rid = client.post('/api/capture/race', headers=hdrs, json={
        'session_id': sid,
        'results': {'places': {'1st': 'P One', '2nd': 'P Two'}},
    }).get_json()['race_id']
    conn = beerio.get_db()
    conn.execute("UPDATE races SET captured_at = '2020-01-01 00:00:00' "
                 "WHERE id = ?", (rid,))
    conn.commit()
    conn.close()
    assert client.post(f'/api/capture/race/{rid}/undo',
                       headers=hdrs).status_code == 409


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
    for invalid in (1, 7, 2.5, None, 'bad'):
        assert make_tournament(client, final_races=invalid).status_code == 400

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
    r = make_tournament(client, final_races=5, groups=[
        [{'name': 'Ann'}, {'name': 'Ben'}, {'name': 'Cal'}]])
    assert r.status_code == 200
    tid = r.get_json()['id']
    o = tdata(client, tid)
    assert o['status'] == 'final'
    assert o['groups'] == []
    assert o['final']['players'] == ['Ann', 'Ben', 'Cal']
    assert o['all_players'] == ['Ann', 'Ben', 'Cal']
    assert o['final']['races_target'] == 5
    assert dash(client, tid)['tournament']['races_total'] == 5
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
    assert client.get('/api/plan?players=9').status_code in (401, 403)
    login(client)
    plan = client.get(
        '/api/plan?players=9&switches=2&capture=1&races=3').get_json()
    assert [g['size'] for g in plan['groups']] == [3, 3, 3]
    assert plan['advance']['wildcard'] is True
    assert plan['steps']
    for players, total in [(8, 10), (3, 6)]:
        plan = client.get(f'/api/plan?players={players}&races=2&final_races=6').get_json()
        assert plan['total_races'] == total and plan['final_races'] == 6
    assert client.get('/api/plan?players=9&final_races=8').status_code == 400
    assert client.get('/api/plan?players=17&switches=2').status_code == 400
    assert client.get('/api/plan?players=x').status_code == 400
    login(client, 'stats')
    assert client.get('/api/plan?players=9').status_code in (401, 403)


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
    assert state['setup'] == [2, 1, 2, 2]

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
    conn.execute('UPDATE tournaments SET final_races = NULL')
    conn.commit()
    conn.close()
    beerio.init_db()                      # backfill seats and preserve race counts
    assert tdata(client, tid)['final_races'] == 2
    client.patch(f'/tournaments/{tid}', json={'races_per_heat': 4})
    beerio.init_db()
    assert tdata(client, tid)['final_races'] == 2
    o = tdata(client, tid)
    assert [(g['switch'], g['order']) for g in o['groups']] == \
        [(1, 1), (2, 1), (1, 2)]


# ── Watcher follows a Switch ──────────────────────────────────
def capture_post(c, sid, places):
    r = c.post('/api/capture/race', headers={'X-Capture-Token': 'testtoken'},
               json={'session_id': sid, 'track_name': 'Mario Circuit',
                     'track_slug': 'mario-circuit', 'results': {'places': {
                   f'{i + 1}th': p for i, p in enumerate(places)}}})
    assert r.status_code == 200
    return r.get_json()


def test_simultaneous_finishes_and_retries_are_session_scoped(client):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    login(client)
    tid = make_tournament(client, groups=named_groups(4, 4, 4, 4),
                          switches=2, capture_switches=2).get_json()['id']
    a, b, c, d = tdata(client, tid)['groups']
    beerio.set_setting('auto_confirm', '1')
    headers = {'X-Capture-Token': 'testtoken'}

    def payload(group, key):
        players = group['players']
        return {'tournament_id': tid, 'switch': group['switch'],
                'session_id': group['session_id'], 'capture_id': key,
                'track_name': 'Track ' + group['label'],
                'lap_times': {p: [30 + group['switch']] for p in players},
                'total_times': {p: 30 + group['switch'] for p in players},
                'results': {'places': dict(zip(('1st', '2nd', '3rd', '4th'),
                                               players))}}

    # Both devices use the same local keys. Race the original requests,
    # their retries, and the second finish against each other.
    posts = [payload(g, key) for g in (a, b) for key in ('one', 'two')] * 2
    gate = Barrier(len(posts))

    def send(body):
        with beerio.app.test_client() as worker:
            gate.wait(timeout=5)
            response = worker.post('/api/capture/race', headers=headers, json=body)
            assert response.status_code == 200
            return response.get_json()

    with ThreadPoolExecutor(max_workers=len(posts)) as pool:
        replies = list(pool.map(send, posts))
    ids = [r['race_id'] for r in replies]
    assert ids[:4] == ids[4:] and len(set(ids)) == 4
    assert sum(bool(r.get('duplicate')) for r in replies) == 4
    assert all(r['status'] == 'confirmed' for r in replies)

    overview = dash(client, tid)['tournament']
    assert overview['races_done'] == 4
    assert [card['now']['session_id'] for card in overview['run_sheet']['switches']] == [
        c['session_id'], d['session_id']]
    for g in overview['groups'][:2]:
        assert [r['race_num'] for r in g['races']] == [1, 2]
        assert {r['track'] for r in g['races']} == {'Track ' + g['label']}
        assert g['standings'][0]['player'] == g['players'][0]
        assert g['standings'][0]['points'] == 30
        races = client.get(f"/sessions/{g['session_id']}/data").get_json()['races']
        assert all(r['lap_times'] == {p: [30 + g['switch']] for p in g['players']}
                   for r in races)

    # An additional result from a filled heat, or a stale watcher still
    # pointed at the other console, must never land in the new wave.
    for body in (payload(a, 'extra'), dict(payload(d, 'extra'), switch=1),
                 dict(payload(c, 'extra'), tournament_id=tid + 1),
                 dict(payload(c, 'extra'), results={'places': {'1st': 'D1'}}),
                 dict(payload(c, 'extra'), lap_times={'D1': [45]})):
        assert client.post('/api/capture/race', headers=headers,
                           json=body).status_code == 409
    assert dash(client, tid)['tournament']['races_done'] == 4


def test_switches_advance_independently_while_review_is_pending(client):
    login(client)
    tid = make_tournament(client, groups=named_groups(3, 3, 3, 3),
                          switches=2, capture_switches=2).get_json()['id']
    a, b, c, d = (g['session_id'] for g in tdata(client, tid)['groups'])
    headers = {'X-Capture-Token': 'testtoken'}

    def beat(switch, sid):
        return client.post('/api/capture/heartbeat', headers=headers, json={
            'tournament_id': tid, 'switch': switch, 'session_id': sid
        }).get_json()['target']

    # A wrong id must never make the other Switch look live.
    assert beat(1, b)['id'] == a
    assert not beerio.watcher_online(b)
    assert beat(1, a)['id'] == a and beat(2, b)['id'] == b
    capture_post(client, a, ['A1', 'A2', 'A3'])
    capture_post(client, b, ['B1', 'B2', 'B3'])
    last = capture_post(client, a, ['A2', 'A1', 'A3'])
    assert beat(1, a)['id'] == c
    assert beat(1, c)['id'] == c
    assert not beerio.watcher_online(a)
    one, two = tdata(client, tid)['run_sheet']['switches']
    assert one['now']['session_id'] == c and one['now']['watcher']
    assert one['review'][0]['session_id'] == a and not one['next']
    assert two['now']['session_id'] == b and two['now']['watcher']
    assert two['next'][0]['session_id'] == d

    capture_post(client, c, ['C1', 'C2', 'C3'])
    client.delete(f"/sessions/{a}/races/{last['race_id']}")
    assert beat(1, c)['id'] == c
    one, two = tdata(client, tid)['run_sheet']['switches']
    assert one['now']['session_id'] == c and one['next'][0]['session_id'] == a
    assert two['now']['session_id'] == b

    client.post(f'/tournaments/{tid}/heats/{c}/switch', json={'switch': 2})
    assert not beerio.watcher_online(c)
    assert beat(1, c)['id'] == a
    assert beat(2, b)['id'] == b
    stale = client.post('/api/capture/race', headers=headers, json={
        'tournament_id': tid, 'switch': 1, 'session_id': c,
        'results': {'places': {'1st': 'C1'}}})
    assert stale.status_code == 409
    assert not beerio.watcher_online(c)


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


# ── Casual rotation nights ────────────────────────────────────
def make_night(c, players=10, **extra):
    body = {'name': 'Game Night', 'switches': 2, 'capture_switches': 1,
            'races_per_round': 2,
            'players': (players if isinstance(players, list) else
                        [{'name': f'P{i + 1}'} for i in range(players)])}
    body.update(extra)
    return c.post('/nights', json=body)


def ndata(c, nid):
    return c.get(f'/nights/{nid}/data').get_json()


def finish_round(c, night):
    """Run every race of the current round, tables in seat order."""
    for table in night['tables']:
        for _ in range(night['races_per_round'] - table['race_count']):
            add_race(c, table['session_id'], table['players'])


def test_night_validation(client):
    login(client)
    assert make_night(client, name='').status_code == 400
    assert make_night(client, players=1).status_code == 400
    assert make_night(client, players=25).status_code == 400
    assert make_night(client, races_per_round=0).status_code == 400
    assert make_night(client, ranking='vibes').status_code == 400
    assert make_night(client, switches=2, capture_switches=3).status_code == 400
    assert make_night(client, players=[{'name': 'Ann'}, {'name': 'ann'}]
                      ).status_code == 400
    login(client, 'stats')
    assert make_night(client).status_code in (302, 403)


def test_night_rounds_rotate_fairly(client):
    login(client)
    nid = make_night(client).get_json()['id']
    o = ndata(client, nid)
    assert (o['round'], o['status'], o['action']) == (1, 'playing', 'play')
    assert [len(t['players']) for t in o['tables']] == [4, 4]
    assert [t['switch'] for t in o['tables']] == [1, 2]
    assert [t['capture'] for t in o['tables']] == [True, False]
    assert len(o['bench']) == 2 and o['headline'].startswith('Round 1 is on')
    # The preview is the round that will actually start.
    assert set(o['bench']) <= {p for t in o['upcoming']['tables']
                               for p in t['players']}

    benched = {p['name']: 0 for p in o['roster']}
    for _ in range(5):
        o = ndata(client, nid)
        for name in o['bench']:
            benched[name] += 1
        finish_round(client, o)
        o = ndata(client, nid)
        assert o['action'] == 'next'
        preview = o['upcoming']
        r = client.post(f'/nights/{nid}/rounds').get_json()
        assert r['round'] == preview['round']
        assert r['tables'] == preview['tables'] and r['bench'] == preview['bench']
    assert set(benched.values()) == {1}               # 10 players, 5 rounds
    o = ndata(client, nid)
    assert o['round'] == 6 and o['total_races'] == 20
    assert len(o['history']) == 6

    # The index shows the night, not its 12 table sessions.
    page = client.get('/').get_data(as_text=True)
    assert 'Game Night' in page and 'Round 3 - Switch 1' not in page
    # ...and a round table's page points back at the night.
    sid = o['tables'][0]['session_id']
    page = client.get(f'/sessions/{sid}').get_data(as_text=True)
    assert f'/nights/{nid}' in page and 'ROUND 6' in page
    assert client.patch(f'/sessions/{sid}',
                        json={'add_player': 'Zed'}).status_code == 400


def test_night_ranking_switches_between_average_and_total(client):
    login(client)
    nid = make_night(client, players=5, switches=1).get_json()['id']
    o = ndata(client, nid)
    table = o['tables'][0]
    sitter = o['bench'][0]
    add_race(client, table['session_id'], table['players'])
    add_race(client, table['session_id'], table['players'])
    assert client.post(f'/nights/{nid}/rounds').get_json()['success']
    o = ndata(client, nid)
    table = o['tables'][0]
    assert sitter in table['players']                 # waited longest
    # The player who sat out round 1 wins both races of round 2.
    order = [sitter] + [p for p in table['players'] if p != sitter]
    add_race(client, table['session_id'], order)
    add_race(client, table['session_id'], order)

    o = ndata(client, nid)
    assert o['ranking'] == 'average'
    board = {r['player']: r for r in o['leaderboard']}
    assert board[sitter]['avg_points'] == 15.0 and board[sitter]['races'] == 2
    assert o['leaderboard'][0]['player'] == sitter    # 15.0 per race

    assert client.patch(f'/nights/{nid}', json={'ranking': 'nope'}
                        ).status_code == 400
    assert client.patch(f'/nights/{nid}', json={'ranking': 'total'}
                        ).get_json()['success']
    o = ndata(client, nid)
    leader = o['leaderboard'][0]
    assert o['ranking'] == 'total' and leader['player'] != sitter
    assert leader['points'] > board[sitter]['points'] and leader['races'] == 4

    # Ending records the leader under the ranking in force.
    r = client.post(f'/nights/{nid}/end').get_json()
    assert r['winner'] == leader['player']
    o = ndata(client, nid)
    assert (o['status'], o['action']) == ('complete', 'done')
    assert client.post(f'/nights/{nid}/rounds').status_code == 400
    assert client.post(f'/nights/{nid}/end').status_code == 400
    # A night's winner is not a tournament title.
    page = client.get('/stats').get_data(as_text=True)
    assert 'Game Night' in page
    assert client.get(f"/players/{leader['player']}").get_data(
        as_text=True).count('TOURNAMENT TITLES') == 0
    assert client.post(f'/nights/{nid}/resume').get_json()['success']
    assert ndata(client, nid)['status'] == 'playing'


def test_night_roster_changes_apply_next_round(client):
    login(client)
    nid = make_night(client, players=4, switches=1).get_json()['id']
    url = f'/nights/{nid}/roster'
    assert client.post(url, json={'add': 'p1'}).status_code == 400   # dup
    assert client.post(url, json={'add': ''}).status_code == 400
    assert client.post(url, json={'name': 'Nobody', 'active': False}
                       ).status_code == 400
    assert client.post(url, json={'add': 'Late'}).get_json()['success']
    o = ndata(client, nid)
    assert o['bench'] == ['Late']                     # this round is seated
    assert 'Late' in o['upcoming']['tables'][0]['players']

    # P2 takes a break: out of the next round, still on the leaderboard.
    assert client.post(url, json={'name': 'P2', 'active': False}
                       ).get_json()['success']
    finish_round(client, o)
    r = client.post(f'/nights/{nid}/rounds').get_json()
    assert sorted(r['tables'][0]['players']) == ['Late', 'P1', 'P3', 'P4']
    o = ndata(client, nid)
    row = next(p for p in o['roster'] if p['name'] == 'P2')
    assert (row['active'], row['playing'], row['rounds']) == (False, False, 1)
    assert any(r['player'] == 'P2' and r['races'] == 2
               for r in o['leaderboard'])

    # A typo fix carries through seats and recorded races.
    assert client.post(url, json={'rename': {'from': 'P1', 'to': 'P3'}}
                       ).status_code == 400
    assert client.post(url, json={'rename': {'from': 'P1', 'to': 'Uno'}}
                       ).get_json()['success']
    o = ndata(client, nid)
    assert 'Uno' in o['tables'][0]['players'] and 'P1' not in o['all_players']
    assert any(r['player'] == 'Uno' and r['races'] == 2
               for r in o['leaderboard'])

    # Undo: only the latest round, only while it is empty.
    assert o['can_undo'] is True
    assert client.delete(f'/nights/{nid}/rounds/latest').get_json()['round'] == 1
    assert client.delete(f'/nights/{nid}/rounds/latest').status_code == 400
    assert ndata(client, nid)['round'] == 1

    # Not enough players left to race.
    for name in ('Uno', 'P3', 'P4', 'Late'):
        client.post(url, json={'name': name, 'active': False})
    assert client.post(f'/nights/{nid}/rounds').status_code == 400
    assert 'error' in ndata(client, nid)['upcoming']


def test_night_edit_and_tournament_routes_stay_apart(client):
    login(client)
    nid = make_night(client, players=6).get_json()['id']
    assert client.patch(f'/nights/{nid}', json={
        'name': 'Friday', 'races_per_round': 3, 'switches': 3,
        'capture_switches': 2}).get_json()['success']
    o = ndata(client, nid)
    assert (o['name'], o['races_per_round'], o['switches']) == ('Friday', 3, 3)
    sid = o['tables'][0]['session_id']
    assert 'Friday - Round 1 - Switch 1' in client.get(
        f'/sessions/{sid}').get_data(as_text=True)

    # Tournament pages and actions do not apply to a night.
    assert client.get(f'/tournaments/{nid}').status_code == 302
    assert client.get(f'/tournaments/{nid}/data').status_code == 404
    assert client.get(f'/tournaments/{nid}/state').status_code == 404
    assert client.patch(f'/tournaments/{nid}', json={'name': 'X'}
                        ).status_code == 404
    assert client.post(f'/tournaments/{nid}/advance',
                       json={'players': ['P1', 'P2']}).status_code == 400
    assert client.post(f'/tournaments/{nid}/heats/{sid}/switch',
                       json={'switch': 2}).status_code == 404
    client.post(f'/nights/{nid}/end')
    assert client.post(f'/tournaments/{nid}/uncrown', json={}
                       ).status_code == 404
    # ...and night routes do not apply to a tournament.
    tid = make_tournament(client).get_json()['id']
    assert client.get(f'/nights/{tid}/data').status_code == 404
    assert client.post(f'/nights/{tid}/rounds').status_code == 404

    # Viewers can watch a night but not run it.
    login(client, 'stats')
    assert client.get(f'/nights/{nid}').status_code == 200
    assert ndata(client, nid)['leaderboard']
    assert client.get(f'/nights/{nid}/state').get_json()['status'] == 'complete'
    assert client.post(f'/nights/{nid}/resume').status_code in (302, 403)

    # Deleting a night takes its tables with it.
    login(client)
    assert client.delete(f'/tournaments/{nid}').get_json()['success']
    assert client.get(f'/sessions/{sid}/data').status_code == 404


def test_watcher_follows_a_night(client):
    hdrs = {'X-Capture-Token': 'testtoken'}
    login(client)
    nid = make_night(client, players=10).get_json()['id']
    o = ndata(client, nid)
    one = o['tables'][0]

    t = client.get('/api/capture/targets', headers=hdrs).get_json()['tournaments'][0]
    assert (t['id'], t['status']) == (nid, 'playing')
    target = t['switches'][0]['target']
    assert target['id'] == one['session_id'] and target['title'] == 'ROUND 1'
    assert target['players'] == one['players']
    # Round tables stay out of the plain session picker.
    assert client.get('/api/capture/sessions',
                      headers=hdrs).get_json()['sessions'] == []

    def beat(switch=1, session_id=None):
        return client.post('/api/capture/heartbeat', headers=hdrs, json={
            'tournament_id': nid, 'switch': switch,
            'session_id': session_id}).get_json()

    assert beat()['target']['id'] == one['session_id']
    capture_post(client, one['session_id'], one['players'])
    capture_post(client, one['session_id'], one['players'])
    # Both races are in (unreviewed): wait for the next round.
    assert beat(session_id=one['session_id'])['target'] is None
    assert ndata(client, nid)['action'] == 'review'

    nxt = client.post(f'/nights/{nid}/rounds').get_json()
    reply = beat(session_id=one['session_id'])
    assert reply['target']['title'] == 'ROUND 2'
    assert reply['target']['players'] == nxt['tables'][0]['players']

    client.post(f'/nights/{nid}/end')
    assert beat()['target'] is None
    assert client.get('/api/capture/targets',
                      headers=hdrs).get_json() == {'tournaments': []}


# ── Fixing a confirmed race ───────────────────────────────────
def test_edit_confirmed_race_in_place(client):
    login(client)
    sid = make_session(client, players=('Ann', 'Ben', 'Cal'))
    add_race(client, sid, ['Ann', 'Ben', 'Cal'])
    add_race(client, sid, ['Ben', 'Ann', 'Cal'])
    races = client.get(f'/sessions/{sid}/data').get_json()['races']
    rid = races[0]['id']
    url = f'/sessions/{sid}/races/{rid}'

    assert client.patch(url, json={'track_name': '', 'results': {
        'places': {'1st': 'Cal'}}}).status_code == 400
    assert client.patch(url, json={'track_name': 'X', 'results': {}}
                        ).status_code == 400
    assert client.patch(f'/sessions/{sid}/races/99999', json={
        'track_name': 'X', 'results': {'places': {'1st': 'Cal'}}}
        ).status_code == 404

    r = client.patch(url, json={
        'track_name': 'Fixed Track', 'track_slug': 'fixed',
        'results': {'places': {'1st': 'Cal', '2nd': 'Ann', '3rd': 'Dee'},
                    'dqs': ['Ann'], 'penalties': {}}})
    body = r.get_json()
    assert body['success'] and body['race_num'] == 1      # keeps its number
    assert body['players'] == ['Ann', 'Ben', 'Cal', 'Dee']
    data = client.get(f'/sessions/{sid}/data').get_json()
    assert [x['race_num'] for x in data['races']] == [1, 2]
    assert data['races'][0]['track_name'] == 'Fixed Track'
    points = {row['player']: row['points'] for row in data['standings']}
    assert points == {'Cal': 15 + 10, 'Ben': 15, 'Ann': 12, 'Dee': 10}

    # A race waiting for review is confirmed, not edited.
    cap = client.post('/api/capture/race',
                      headers={'X-Capture-Token': 'testtoken'},
                      json={'session_id': sid,
                            'results': {'places': {'1st': 'Ann'}}}).get_json()
    assert client.patch(f"/sessions/{sid}/races/{cap['race_id']}", json={
        'track_name': 'X', 'results': {'places': {'1st': 'Ann'}}}
        ).status_code == 400
    # The session page offers the pencil on a hand-entered race.
    assert f'editRace({rid})' in client.get(
        f'/sessions/{sid}').get_data(as_text=True)
    login(client, 'stats')
    assert client.patch(url, json={'track_name': 'X', 'results': {
        'places': {'1st': 'Cal'}}}).status_code == 403


# ── Stats and player pages ────────────────────────────────────
def test_stats_count_a_tournament_once(client):
    login(client)
    sid = make_session(client, name='Plain Night', players=('Maya', 'Sam'))
    add_race(client, sid, ['Maya', 'Sam'])
    tid = make_tournament(client).get_json()['id']
    for g in tdata(client, tid)['groups']:
        add_race(client, g['session_id'], g['players'])
    nid = make_night(client, players=[{'name': 'Maya'}, {'name': 'Sam'}],
                     switches=1).get_json()['id']
    finish_round(client, ndata(client, nid))

    page = client.get('/stats').get_data(as_text=True)
    assert '3 game nights' in page                # session + cup + night
    assert 'Cup - Group A' not in page            # folded into the cup
    assert 'Plain Night' in page and 'Game Night' in page

    # The player page folds the same way and links each event once.
    page = client.get('/players/Maya').get_data(as_text=True)
    assert 'Cup - Group A' not in page
    assert page.count(f'href="/tournaments/{tid}"') == 1
    assert page.count(f'href="/nights/{nid}"') == 1
    # Viewers get the event links but not plain session links.
    login(client, 'stats')
    page = client.get('/players/Maya').get_data(as_text=True)
    assert f'href="/tournaments/{tid}"' in page
    assert f'href="/sessions/{sid}"' not in page


def test_player_track_averages_keep_a_decimal(client):
    login(client)
    sid = make_session(client, players=('Maya', 'Sam', 'Tom'))
    # Alpha: 1st, 2nd (avg 1.5). Beta: 2nd, 2nd. Gamma: 3rd, 2nd (2.5).
    # Delta: 3rd, 3rd. Epsilon: 1st, 1st.
    runs = {'Alpha': [1, 2], 'Beta': [2, 2], 'Gamma': [3, 2],
            'Delta': [3, 3], 'Epsilon': [1, 1]}
    for track, finishes in runs.items():
        for pos in finishes:
            order = ['Sam', 'Tom']
            order.insert(pos - 1, 'Maya')
            add_race(client, sid, order, track=track)
    page = client.get('/players/Maya').get_data(as_text=True)
    assert 'avg 1.5' in page and 'avg 2.5' in page   # no whole-number rounding
    best, worst = page.split('WORST TRACKS')
    best = best.split('BEST TRACKS')[1]
    worst = worst.split('HEAD-TO-HEAD')[0]
    assert all(t in best for t in ('Epsilon', 'Alpha', 'Beta'))
    assert 'Delta' in worst and 'Gamma' in worst
    # A track is never on both lists.
    assert not any(t in worst for t in ('Epsilon', 'Alpha', 'Beta'))
    # Thumbnails use the route that cannot 404.
    assert '/static/img/tracks/' not in page
    assert '/static/img/tracks/' not in client.get('/stats').get_data(
        as_text=True)

    # With three tracks or fewer there is no "worst" to show.
    sid2 = make_session(client, name='Two', players=('Zed', 'Sam'))
    add_race(client, sid2, ['Zed', 'Sam'], track='Alpha')
    add_race(client, sid2, ['Sam', 'Zed'], track='Beta')
    assert 'WORST TRACKS' not in client.get('/players/Zed').get_data(
        as_text=True)


# ── Page structure the scripts rely on ────────────────────────
def test_race_form_and_home_page_markup(client):
    login(client)
    sid = make_session(client)
    page = client.get(f'/sessions/{sid}').get_data(as_text=True)
    # The race form is the tap-to-order picker, not eight dropdowns.
    for hook in ('id="orderList"', 'id="orderPool"', 'id="orderAddRow"',
                 'id="newPlayerInput"', 'id="penaltiesInput"'):
        assert hook in page
    assert 'id="place1"' not in page and 'dqCheckboxes' not in page

    home = client.get('/').get_data(as_text=True)
    assert home.count('openNewGameModal()') == 1        # one way in
    for kind in ('session', 'rotation', 'tournament'):
        assert f"startNewGame('{kind}')" in home
    # Plain sessions are not tournaments: no trophy on their cards.
    assert '🎮 Night' in home and '🏆 Night' not in home


# ── Small polish ──────────────────────────────────────────────
def test_dates_read_like_dates():
    from datetime import datetime
    year = datetime.now().year
    assert beerio.nice_date(f'{year}-12-13 19:04:11') == 'Dec 13'
    assert beerio.nice_date(f'{year}-01-05') == 'Jan 5'
    assert beerio.nice_date('2019-07-04 10:00:00') == 'Jul 4, 2019'
    assert beerio.nice_date('') == '' and beerio.nice_date(None) == ''
    assert beerio.nice_date('soon') == 'soon'


def test_points_legend_stops_where_the_session_does(client):
    assert [p for p, _ in beerio.points_legend(4)] == \
        ['1st', '2nd', '3rd', '4th']
    assert beerio.points_legend(6)[-1] == ('6th', 6)
    assert beerio.points_legend()[-1] == ('20th–24th', 1)

    login(client)
    sid = make_session(client, players=('Ann', 'Ben', 'Cal'))
    page = client.get(f'/sessions/{sid}').get_data(as_text=True)
    assert '<details class="legend-box">' in page
    assert '4th · 8' in page and '5th · 7' not in page
    # A race against CPUs that recorded 7th widens it.
    client.post(f'/sessions/{sid}/races', json={
        'track_name': 'T', 'results': {'places': {'1st': 'Ann',
                                                  '7th': 'Ben'}}})
    page = client.get(f'/sessions/{sid}').get_data(as_text=True)
    assert '6th–7th · 6' in page and '8th' not in page


def test_tables_stay_quiet_about_nothing(client):
    login(client)
    sid = make_session(client, players=('Ann', 'Ben', 'Cal'))
    add_race(client, sid, ['Ann', 'Ben', 'Cal'])
    add_race(client, sid, ['Ann', 'Cal', 'Ben'])
    page = client.get(f'/sessions/{sid}').get_data(as_text=True)
    assert page.count('🏆</td>') == 1              # only the winner
    assert '0 🏆' not in page
    assert '0 🏆' not in client.get('/stats').get_data(as_text=True)

    page = client.get('/players/Ann').get_data(as_text=True)
    assert '>TIES<' not in page                    # nobody has tied
    assert '4th' in page and '5th' not in page     # no rows of zeroes


# ── Dashboard ─────────────────────────────────────────────────
def dash(c, t=None):
    return c.get('/dashboard/data' + (f'?t={t}' if t else '')).get_json()


def capture(c, sid, places, laps=None, track='Test Track'):
    """A captured race, confirmed with the given track. Returns its id."""
    body = c.post('/api/capture/race', headers={'X-Capture-Token': 'testtoken'},
                  json={'session_id': sid, 'lap_times': laps or {},
                        'results': {'places': places}}).get_json()
    return body['race_id']


def confirm(c, sid, race_id, track='Test Track'):
    r = c.post(f'/sessions/{sid}/races/{race_id}/confirm',
               json={'track_name': track})
    assert r.status_code == 200


def test_final_switch_and_capture_length(client):
    login(client)
    tid = make_tournament(client, races=2, final_races=5, capture_switches=2).get_json()['id']
    url = f'/tournaments/{tid}'
    assert dash(client, tid)['tournament']['races_total'] == 9
    assert client.patch(url, json={'final_races': 0}).status_code == 400
    assert client.patch(url, json={'final_races': 4}).status_code == 200
    assert client.get(url + '/state').get_json()['setup'] == [2, 2, 2, 4]
    picks = ['Maya', 'Dylan']
    assert client.post(url + '/advance', json={
        'players': picks, 'final_races': 0}).status_code == 400
    for invalid in (0, 3, None, 1.5, 'bad'):
        assert client.post(url + '/advance', json={
            'players': picks, 'switch': invalid}).status_code == 400
    assert client.post(url + '/advance', json={'players': picks, 'switch': 2}).status_code == 200
    o = dash(client, tid)['tournament']
    assert o['races_total'] == 8
    assert o['final']['switch'] == 2 and o['final']['races_target'] == 4
    assert o['run_sheet']['switches'][0]['num'] == 2

    def beat(num):
        return client.post('/api/capture/heartbeat', headers={'X-Capture-Token': 'testtoken'},
                           json={'tournament_id': tid, 'switch': num}).get_json()['target']

    assert beat(1) is None
    sid = o['final']['session_id']
    for _ in range(4):
        target = beat(2)
        assert target['id'] == sid and target['races_target'] == 4
        add_race(client, sid, picks)
    assert beat(2) is None
    assert tdata(client, tid)['run_sheet']['action'] == 'crown'


def test_dashboard_watcher_health(client):
    login(client)
    tid = make_tournament(client, switches=3, capture_switches=2).get_json()['id']
    a, b = [g['session_id'] for g in tdata(client, tid)['groups']]

    def health():
        return [w['state'] for w in dash(client, tid)['tournament']['watchers']]

    assert health() == ['offline', 'offline', 'manual']
    beerio._watcher_beat((tid, 1), a)
    beerio._watcher_beat(b, b)  # direct session watcher
    assert health() == ['active', 'active', 'manual']
    for _ in range(2):
        add_race(client, a, ['Maya', 'Sam'])
    client.post('/api/capture/heartbeat', headers={'X-Capture-Token': 'testtoken'},
                json={'tournament_id': tid, 'switch': 1, 'session_id': a})
    assert health() == ['standby', 'active', 'manual']
    assert not beerio.watcher_online(a)
    stale = time.monotonic() - beerio.WATCHER_STALE_SECONDS
    beerio._watcher_seen.update({(tid, 1): (None, stale), b: (b, stale)})
    assert health() == ['offline', 'offline', 'manual']


def test_dashboard_follows_newest_tournament(client):
    login(client)
    assert dash(client) == {'tournament': None, 'missing': False}
    old = make_tournament(client, name='Old').get_json()['id']   # abandoned
    new = make_tournament(client, name='New', groups=[
        [{'name': 'Ann'}, {'name': 'Ben'}, {'name': 'Cal'}]]).get_json()['id']
    fid = tdata(client, new)['final']['session_id']
    add_race(client, fid, ['Ann', 'Ben', 'Cal'])
    assert client.post(f'/tournaments/{new}/complete', json={}).status_code == 200
    # The crowned newer tournament keeps the screen over the abandoned one.
    o = dash(client)['tournament']
    assert o['id'] == new and o['status'] == 'complete'
    assert dash(client, old)['tournament']['id'] == old
    # A pinned, deleted tournament is reported as missing.
    assert client.delete(f'/tournaments/{old}').get_json()['success']
    assert dash(client, old) == {'tournament': None, 'missing': True}


def test_dashboard_last_race_matches_standings(client):
    login(client)
    tid = make_tournament(client).get_json()['id']
    ga = tdata(client, tid)['groups'][0]['session_id']
    r = client.post(f'/sessions/{ga}/races', json={
        'track_name': 'Test Track',
        'results': {'places': {'1st': 'maya ', '2nd': 'Ishaan', '3rd': '',
                               '4th': 'Chris'},
                    'dqs': ['Ishaan']}})
    assert r.status_code == 200
    lr = dash(client, tid)['tournament']['last_race']
    assert [(p['player'], p['points'], p['dq']) for p in lr['places']] == \
        [('Maya', 15, False), ('Ishaan', 0, True), ('Chris', 8, False)]
    assert lr['places'][0]['color']                 # canonical name → colour


def test_dashboard_last_race_is_last_confirmed(client):
    login(client)
    tid = make_tournament(client).get_json()['id']
    o = tdata(client, tid)
    ga, gb = o['groups'][0]['session_id'], o['groups'][1]['session_id']
    held = capture(client, ga, {'1st': 'Maya', '2nd': 'Ishaan'})
    add_race(client, gb, ['Dylan', 'Alex', 'Jordan'])
    assert dash(client, tid)['tournament']['last_race']['heat'] == 'GROUP B'
    confirm(client, ga, held)                         # confirmed later
    lr = dash(client, tid)['tournament']['last_race']
    assert lr['id'] == held and lr['heat'] == 'GROUP A'


def test_dashboard_races_by_heat(client):
    login(client)
    tid = make_tournament(client).get_json()['id']
    a, b = [g['session_id'] for g in tdata(client, tid)['groups']]
    first = capture(client, a, {'1st': 'Maya'}, {'maya ': [30.5, 32, 33.5]})
    confirm(client, a, first, 'First')
    add_race(client, a, ['Ishaan', 'Maya'], 'Untimed')
    third = capture(client, a, {'1st': 'Maya'}, {'Maya': [34, 35.5]})
    confirm(client, a, third, 'Third')
    capture(client, a, {'1st': 'Maya'}, {'Maya': [99]})  # pending
    other = capture(client, b, {'1st': 'Alex'}, {'Alex': [40]})
    confirm(client, b, other)

    o = dash(client, tid)['tournament']
    ga, gb = o['groups']
    assert o['last_race'] == gb['races'][0]
    assert [(r['race_num'], r['track']) for r in ga['races']] == [
        (1, 'First'), (2, 'Untimed'), (3, 'Third')]
    assert ga['races'][1]['places'][0]['player'] == 'Ishaan'
    assert 'drunk_curve' not in ga and 'drunk_curve' not in gb
    # Session detail still owns the lap chart.
    assert client.get(f'/sessions/{a}/data').get_json()['drunk_curve'] == [
        {'player': 'Maya', 'points': [
            {'race': 1, 'track': 'First', 'avg': 32},
            {'race': 3, 'track': 'Third', 'avg': 34.75}]}]

    assert client.delete(f'/sessions/{a}/races/{first}').status_code == 200
    ga = dash(client, tid)['tournament']['groups'][0]
    assert [r['race_num'] for r in ga['races']] == [1, 2]
    assert ga['races'][1]['id'] == third


def test_dashboard_races_carry_lap_times(client):
    login(client)
    tid = make_tournament(client).get_json()['id']
    a = tdata(client, tid)['groups'][0]['session_id']
    rid = client.post('/api/capture/race', headers={'X-Capture-Token': 'testtoken'}, json={
        'session_id': a,
        'lap_times': {'maya ': [40.2, 38.9, 41.0], 'Ishaan': [42.5, 39.5, 40.1]},
        'total_times': {'maya ': 120.1, 'Ishaan': 122.1},
        'results': {'places': {'1st': 'Maya', '2nd': 'Ishaan', '3rd': 'Chris'}},
    }).get_json()['race_id']
    confirm(client, a, rid)
    add_race(client, a, ['Chris', 'Maya'])              # typed in, so untimed

    timed, typed = dash(client, tid)['tournament']['groups'][0]['races']
    maya, ishaan, chris = timed['places']
    assert maya['laps'] == [{'time': '40.2s', 'best': False},
                            {'time': '38.9s', 'best': True},
                            {'time': '41.0s', 'best': False}]
    assert (maya['fastest'], maya['total']) == (1, '2:00.1')
    # Only the race's best lap is flagged, but each driver's own best is known.
    assert [lap['best'] for lap in ishaan['laps']] == [False, False, False]
    assert (ishaan['fastest'], ishaan['total']) == (1, '2:02.1')
    assert (chris['laps'], chris['fastest'], chris['total']) == ([], None, None)
    assert all(p['laps'] == [] and p['total'] is None for p in typed['places'])


def test_dashboard_rank_changes_use_latest_confirmation_in_each_heat(client):
    login(client)
    tid = make_tournament(client, switches=2).get_json()['id']
    a, b = [g['session_id'] for g in tdata(client, tid)['groups']]
    first = capture(client, a, {'1st': 'Maya', '2nd': 'Sam'})
    confirm(client, a, first)
    add_race(client, b, ['Alex', 'Dylan'])
    add_race(client, a, ['Sam', 'Maya'])
    ga, gb = dash(client, tid)['tournament']['groups']
    assert ga['previous_order'] == ['Maya', 'Sam']
    assert not gb['previous_order']
    assert not ga['races'][0]['has_art']
    assert client.post(f'/sessions/{a}/races/{first}/reopen').status_code == 200
    confirm(client, a, first)
    ga, gb = dash(client, tid)['tournament']['groups']
    assert ga['previous_order'] == ['Sam', 'Maya']
    assert not gb['previous_order']


def test_dashboard_all_time_record_must_beat_old_laps(client):
    login(client)
    sid = make_session(client, players=('P One', 'P Two'))
    confirm(client, sid, capture(client, sid, {'1st': 'P One'},
                                 laps={'P One': [31.0, 32.0]}))
    tid = make_tournament(client).get_json()['id']
    ga = tdata(client, tid)['groups'][0]['session_id']
    rid = capture(client, ga, {'1st': 'Maya'}, laps={'Maya': [31.0]})
    confirm(client, ga, rid)
    fl = dash(client, tid)['tournament']['fastest_lap']
    assert fl['player'] == 'Maya' and fl['all_time'] is False   # only ties
    confirm(client, ga, capture(client, ga, {'1st': 'Sam'},
                                laps={'Sam': [30.5]}))
    fl = dash(client, tid)['tournament']['fastest_lap']
    assert fl['player'] == 'Sam' and fl['all_time'] is True


# ── Recap and track pages ─────────────────────────────────────
def _captured(c, sid, places, track, laps):
    """Post a captured race with lap times and confirm it."""
    hdrs = {'X-Capture-Token': 'testtoken'}
    rid = c.post('/api/capture/race', headers=hdrs, json={
        'session_id': sid, 'lap_times': laps,
        'results': {'places': places, 'dqs': [], 'penalties': {}},
    }).get_json()['race_id']
    r = c.post(f'/sessions/{sid}/races/{rid}/confirm',
               json={'track_name': track})
    assert r.status_code == 200
    return rid


def test_session_recap(client):
    login(client)
    sid = make_session(client, players=('Ann', 'Ben'))
    _captured(client, sid, {'1st': 'Ann', '2nd': 'Ben'}, 'Crown City',
              {'Ann': [40.0, 39.5], 'Ben': [41.0, 40.2]})
    _captured(client, sid, {'1st': 'Ann', '2nd': 'Ben'}, 'Crown City',
              {'Ann': [39.0, 38.1], 'Ben': [40.0, 40.0]})
    _captured(client, sid, {'1st': 'Ben', '2nd': 'Ann'}, 'Desert Hills',
              {'Ann': [50.0], 'Ben': [49.0]})
    page = client.get(f'/sessions/{sid}/recap').get_data(as_text=True)
    assert 'GAME NIGHT RECAP' in page
    assert 'MOST WINS' in page and 'HOT STREAK' in page
    assert 'FASTEST LAP' in page and '38.1' in page
    assert 'set the course record on' in page       # 38.1 beat 39.5
    assert 'Desert Hills' in page
    assert 'recapData' in page

    # Viewers can read recaps too.
    login(client, 'stats')
    assert client.get(f'/sessions/{sid}/recap').status_code == 200


def test_empty_recap_and_unknown_event(client):
    login(client)
    sid = make_session(client)
    assert 'NO RACES YET' in client.get(
        f'/sessions/{sid}/recap').get_data(as_text=True)
    assert client.get('/sessions/999/recap').status_code == 302
    assert client.get('/nights/999/recap').status_code == 302


def test_night_recap_covers_every_table(client):
    login(client)
    night = make_night(client, players=4).get_json()
    nid = night.get('id') or int(night['redirect'].rstrip('/').split('/')[-1])
    conn = beerio.get_db()
    sids = [r['id'] for r in conn.execute(
        'SELECT id FROM sessions WHERE tournament_id = ?', (nid,))]
    players = [json.loads(r['players']) for r in conn.execute(
        'SELECT players FROM sessions WHERE tournament_id = ?', (nid,))]
    conn.close()
    assert sids
    first = players[0]
    add_race(client, sids[0], first)
    page = client.get(f'/nights/{nid}/recap').get_data(as_text=True)
    assert 'CASUAL NIGHT RECAP' in page and first[0] in page
    # A night id is not a tournament.
    assert client.get(f'/tournaments/{nid}/recap').status_code == 302


def test_track_pages(client):
    login(client)
    sid = make_session(client, players=('Ann', 'Ben'))
    _captured(client, sid, {'1st': 'Ann', '2nd': 'Ben'}, 'Crown City',
              {'Ann': [40.0], 'Ben': [41.0]})
    _captured(client, sid, {'1st': 'Ben', '2nd': 'Ann'}, 'Crown City',
              {'Ann': [39.0], 'Ben': [38.5]})

    index = client.get('/tracks').get_data(as_text=True)
    assert 'Crown City' in index and '38.5' in index

    page = client.get('/tracks/Crown City').get_data(as_text=True)
    assert 'raced 2 times' in page
    assert 'RECORD HISTORY' in page
    # Newest record first: Ben 38.5, then Ann 40.0 before it.
    assert page.index('38.5') < page.index('40.0')
    # Track names match case-insensitively.
    assert client.get('/tracks/crown city').status_code == 200
    assert 'No confirmed races' in client.get(
        '/tracks/Nowhere').get_data(as_text=True)

    # Linked from the stats page.
    assert '/tracks/Crown%20City' in client.get('/stats').get_data(
        as_text=True)


# ── Live updates ──────────────────────────────────────────────
def test_writes_push_a_change_event(client, monkeypatch):
    monkeypatch.setattr(beerio, 'EVENTS_PING_SECONDS', 0.05)
    login(client)
    resp = client.get('/events', buffered=False)
    assert resp.mimetype == 'text/event-stream'
    chunks = iter(resp.response)
    first = next(chunks).decode()
    assert first.startswith('retry: 3000\ndata: ')
    version = int(first.split('data: ')[1])

    assert next(chunks).decode() == ': ping\n\n'      # nothing changed
    make_session(client)                              # a write
    assert next(chunks).decode() == f'data: {version + 1}\n\n'
    resp.close()

    # Heartbeats and failed writes don't count as changes.
    before = beerio._change['version']
    client.post('/api/capture/heartbeat',
                headers={'X-Capture-Token': 'testtoken'}, json={})
    client.post('/sessions', json={})
    assert beerio._change['version'] == before


def test_events_needs_sign_in(client):
    assert client.get('/events').status_code in (302, 401, 403)


def test_database_uses_wal(client):
    conn = beerio.get_db()
    try:
        mode = conn.execute('PRAGMA journal_mode').fetchone()[0]
    finally:
        conn.close()
    assert mode == 'wal'


def test_auto_confirm_says_why_it_held_a_race(client):
    login(client)
    sid = make_session(client)
    beerio.set_setting('auto_confirm', '1')
    hdrs = {'X-Capture-Token': 'testtoken'}
    players = ['P One', 'P Two']
    # One player missing off the panel.
    r = client.post('/api/capture/race', headers=hdrs, json={
        'session_id': sid, 'results': {'places': {'1st': players[0]}}})
    held = r.get_json()['held_because']
    assert r.get_json()['status'] == 'proposed'
    assert held.startswith('Auto-confirm held this race:')
    assert players[1] in held and 'not read' in held
    # The watcher's own reason is passed on.
    r = client.post('/api/capture/race', headers=hdrs, json={
        'session_id': sid, 'needs_review': True,
        'review_note': 'No results screen was read. The order comes '
                       'from lap timing.',
        'results': {'places': dict(zip(('1st', '2nd', '3rd', '4th'),
                                       players))}})
    assert 'lap timing' in r.get_json()['held_because']
    pending = client.get(f'/sessions/{sid}/data').get_json()['pending']
    assert all(p['review_note'].startswith('Auto-confirm held')
               for p in pending)
    # No track seen at all: held, never auto-confirmed as Unknown Track.
    r = client.post('/api/capture/race', headers=hdrs, json={
        'session_id': sid, 'results': {'places': dict(
            zip(('1st', '2nd', '3rd', '4th'), players))}})
    assert r.get_json()['status'] == 'proposed'
    assert 'no track name' in r.get_json()['held_because']
    # A clean capture still confirms with no reason.
    r = client.post('/api/capture/race', headers=hdrs, json={
        'session_id': sid, 'track_name': 'Mario Circuit',
        'track_slug': 'mario-circuit', 'results': {'places': dict(
            zip(('1st', '2nd', '3rd', '4th'), players))}})
    assert r.get_json()['status'] == 'confirmed'
    assert r.get_json()['held_because'] == ''


def _recap_data(page):
    return json.loads(re.search(
        r'<script id="recapData"[^>]*>(.*?)</script>', page, re.S).group(1))


def test_tournament_recap_podium_follows_the_final(client):
    """X has the bigger tournament total, but Y won the final: the
    podium is the final's, with the champion on top."""
    login(client)
    tid = make_tournament(
        client, races=3, final_races=4,
        groups=[[{'name': n} for n in 'XYPQ'],
                [{'name': n} for n in 'RSTU']]).get_json()['id']
    a, b = [g['session_id'] for g in tdata(client, tid)['groups']]
    for _ in range(3):
        add_race(client, a, ['X', 'P', 'Y', 'Q'])
        add_race(client, b, ['R', 'S', 'T', 'U'])
    # Group stage only: nothing to crown yet, so the podium is on totals.
    early = _recap_data(client.get(
        f'/tournaments/{tid}/recap').get_data(as_text=True))
    assert early['podium'][0]['score'] == '45 pts'
    assert client.post(f'/tournaments/{tid}/advance', json={
        'players': ['X', 'Y', 'R', 'S'], 'switch': 1}).status_code == 200
    final = tdata(client, tid)['final']['session_id']
    for _ in range(4):
        add_race(client, final, ['Y', 'X', 'S', 'R'])
    assert client.post(f'/tournaments/{tid}/complete',
                       json={}).get_json()['champion'] == 'Y'
    page = client.get(f'/tournaments/{tid}/recap').get_data(as_text=True)
    data = _recap_data(page)
    assert [p['player'] for p in data['podium']] == ['Y', 'X', 'S']
    assert data['podium'][0]['score'] == '60 pts in the final'
    assert 'TOURNAMENT TOTALS' in page and 'FINAL STANDINGS' not in page
    # The table beside it still counts every race: X leads it on 93.
    assert page.index('>X</a>') < page.index('>Y</a>')


def test_night_recap_ranks_like_the_night_page(client):
    """Someone with one lucky race does not top an average-ranked
    recap: same order, and the same flag, as the night's leaderboard."""
    login(client)
    nid = make_night(client, players=10, ranking='average').get_json()['id']
    finish_round(client, ndata(client, nid))
    assert client.post(f'/nights/{nid}/rounds').status_code == 200
    # One race into round 2: whoever sat out round 1 has a single race
    # against three for the people beside them.
    for table in ndata(client, nid)['tables']:
        add_race(client, table['session_id'], table['players'][::-1])
    board = [r for r in ndata(client, nid)['leaderboard'] if r['races']]
    assert any(r['provisional'] for r in board)
    page = client.get(f'/nights/{nid}/recap').get_data(as_text=True)
    assert 'FEW RACES' in page
    order = re.findall(r'<td class="player-name">\s*<a [^>]*>([^<]+)</a>', page)
    assert order == [r['player'] for r in board]
    podium = [p['player'] for p in _recap_data(page)['podium']]
    assert podium == [r['player'] for r in board[:3]]


def test_unknown_page_looks_like_the_app(client):
    login(client)
    r = client.get('/no/such/page')
    assert r.status_code == 404
    page = r.get_data(as_text=True)
    assert 'GAME OVER' in page and 'BACK TO THE START' in page
    assert client.get('/api/nope').get_json() == {'error': 'Not found'}
    assert client.post('/no/such/page').get_json() == {'error': 'Not found'}
    # Signed out it still answers 404 or sends to the sign-in, never a 500.
    logout(client)
    assert client.get('/no/such/page').status_code in (401, 404)


def test_users_page_does_not_call_an_admin_pending(client):
    login(client)
    page = client.get('/admin/users').get_data(as_text=True)
    assert 'Everything (admin)' in page
    # One locked dropdown for the admin, the three levels for the rest.
    assert page.count('Everything (admin)') == 1
    assert page.count('Pending (no access)') == 2


def test_auto_confirm_requires_a_real_track_and_clear_finish(client):
    login(client)
    sid = make_session(client)
    beerio.set_setting('auto_confirm', '1')
    order = {'1st': 'P One', '3rd': 'P Two'}  # CPU in second

    def post(track, places):
        return client.post('/api/capture/race', headers={'X-Capture-Token': 'testtoken'},
                           json={'session_id': sid, 'track_name': track,
                                 'track_slug': 'mkworld_crown_city',
                                 'results': {'places': places}}).get_json()

    for track in ('', ' UnKnown Track ', 'unknown_map', 'N/A', '???'):
        held = post(track, order)
        assert held['status'] == 'proposed' and 'track' in held['held_because']
        assert client.post(f"/sessions/{sid}/races/{held['race_id']}/confirm",
                           json={}).status_code == 400
    for places in ({}, {'1st': 'P One', '?': 'P Two'},
                   {**order, '3th': 'P One'}, {**order, '4th': None}):
        assert post('Crown City', places)['status'] == 'proposed'
    assert post('Crown City', order)['status'] == 'confirmed'


def test_timing_review_keeps_real_splits_and_marks_gaps(client):
    login(client)
    tid = make_tournament(client, groups=named_groups(3)).get_json()['id']
    sid = tdata(client, tid)['final']['session_id']
    beerio.set_setting('auto_confirm', '1')
    players = ['A1', 'A2', 'A3']
    results = {'places': dict(zip(('1st', '2nd', '3rd'), players)), 'expected_laps': 3}

    def post(**data):
        return client.post('/api/capture/race', headers={'X-Capture-Token': 'testtoken'},
                           json={'session_id': sid, 'track_name': 'Crown City',
                                 'results': results, **data}).get_json()

    assert post()['status'] == 'proposed'  # timing on, missed the entire race
    laps = {p: [40, 39, 41] for p in players}
    totals = dict.fromkeys(players, 120)
    assert post(lap_times=laps, total_times=totals)['status'] == 'confirmed'
    assert post(lap_times=laps)['status'] == 'proposed'
    assert post(lap_times={p: [40, 39] for p in players},
                total_times=totals)['status'] == 'proposed'
    held = post(lap_times={'A1': [41, None, 37], 'A2': [40, 39, 41]},
                total_times={'A2': 120})
    assert held['status'] == 'proposed'
    assert 'A1, A3' in held['held_because']
    url = f"/sessions/{sid}/races/{held['race_id']}"
    body = client.post(url + '/confirm', json={'times_na': True}).get_json()['race']
    assert body['lap_times'] == {'A1': [41, 37], 'A2': [40, 39, 41]}
    a, b, c = body['lap_display']
    assert a['laps'] == [['41.0s', False], ['N/A', False], ['37.0s', True]]
    assert b['total'] == '2:00.0' and a['total'] == c['total'] == 'N/A'
    assert c['laps'] == [['N/A', False]] * 3
    o = dash(client, tid)['tournament']
    assert o['fastest_lap']['seconds'] == 37
    assert [p['fastest'] for p in o['last_race']['places']] == [2, 1, None]
    assert client.post(url + '/reopen').status_code == 200
    assert client.post(url + '/confirm', json={}).get_json()['race']['lap_display'] == [a, b, c]


def test_drink_deductions_are_per_race_and_replaceable(client):
    login(client)
    sid = make_session(client)
    results = {'places': {'1st': 'P One', '2nd': 'P Two'},
               'penalties': {'P One': '10'}, 'drink_deductions': {'p TWO': 20}}
    url = f'/sessions/{sid}'
    body = client.post(url + '/races', json={
        'track_name': 'Summit', 'results': results}).get_json()
    assert [p['points'] for p in body['standings']] == [15, -8]
    add_race(client, sid, ['P One', 'P Two'], 'Beach')
    first, second = client.get(url + '/data').get_json()['races']
    assert 'drink_deductions' not in second['results']
    assert 'P Two −20 pts' in client.get(url).get_data(as_text=True)
    assert 'P Two −20 pts' in client.get(url + '/export.csv').get_data(as_text=True)
    assert '−20 pts' in client.get('/players/P%20Two').get_data(as_text=True)
    assert '>-8.0<' in client.get('/tracks/Summit').get_data(as_text=True)
    race = url + '/races/' + str(first['id'])
    for invalid in ({'P One': -1}, {'P One': True}, {'P Two': 1.5}, {'Other': 1},
                    {'P One': '4'}, {'p one': 1, 'P One': 1}, []):
        assert client.patch(race, json={'drink_deductions': invalid}).status_code == 400
    for amount in (3, 3, 0):
        r = client.patch(race, json={'drink_deductions': {'P Two': amount}})
        assert r.get_json()['standings'][1]['points'] == 24 - amount
    updated = client.get(url + '/data').get_json()['races'][0]
    assert updated['results']['drink_deductions'] == {}
    assert updated['results']['penalties'] == {'P One': '10'}


def test_crowned_recap_includes_all_heats_and_excludes_proposals(client):
    login(client)
    tid = make_tournament(client).get_json()['id']
    a, b = [g['session_id'] for g in tdata(client, tid)['groups']]
    rid = _captured(client, a, {'1st': 'Maya', '2nd': 'Ishaan'}, 'Summit',
                    {'Maya': [47, 55], 'Ishaan': [45, 63]})
    assert client.patch(f'/sessions/{a}/races/{rid}', json={
        'drink_deductions': {'Maya': 8}}).status_code == 200
    assert client.patch(f'/tournaments/{tid}', json={
        'renames': [{'from': 'Maya', 'to': 'Maja'}]}).status_code == 200
    add_race(client, a, ['Maja', 'Ishaan', 'Sam'])
    _captured(client, b, {'1st': 'Dylan'}, 'Summit', {'Dylan': [38, 50]})
    add_race(client, b, ['Dylan', 'Alex', 'Jordan'])
    assert tdata(client, tid)['groups'][0]['standings'][0]['player'] == 'Ishaan'
    assert client.post(f'/tournaments/{tid}/advance', json={
        'players': ['Maja', 'Ishaan', 'Dylan', 'Alex']}).status_code == 200
    sid = tdata(client, tid)['final']['session_id']
    rid = _captured(client, sid, {'1st': 'Maja', '2nd': 'Alex'}, 'Summit',
                    {'Maja': [38, 41], 'Alex': [49, 51]})
    client.patch(f'/sessions/{sid}/races/{rid}', json={'drink_deductions': {'Maja': 9}})
    capture(client, sid, {'1st': 'Maja'}, {'Maja': [1]})
    o = dash(client, tid)['tournament']
    assert 'recap' not in o and o['last_race']['places'][0]['points'] == 6
    assert client.post(f'/tournaments/{tid}/complete', json={}).get_json()['champion'] == 'Alex'
    assert dash(client, tid)['tournament']['recap'] == {
        'tracks': [{'track': 'Summit',
                    'fastest': {'players': ['Dylan', 'Maja'], 'time': '38.0s'},
                    'slowest': {'players': ['Ishaan'], 'time': '1:03.0'}}],
        'drinks': [{'player': 'Maja', 'points': 17, 'count': 2}]}
    client.post(f'/tournaments/{tid}/uncrown')
    assert 'recap' not in dash(client, tid)['tournament']


def test_items_scoped_to_capture_and_confirmed_heat(client):
    login(client)
    tid = make_tournament(client).get_json()['id']
    sid = tdata(client, tid)['groups'][0]['session_id']
    headers = {'X-Capture-Token': 'testtoken'}
    payload = {'session_id': sid, 'capture_id': 'clip-1', 'track_name': 'Summit',
               'results': {'places': {'1st': 'Ishaan', '2nd': 'Maya'},
                           'item_review': 'queued'}}
    race = client.post('/api/capture/race', headers=headers, json=payload).get_json()
    rid = race['race_id']
    assert race['review_items'] and race['status'] == 'proposed'
    url = f'/api/capture/race/{rid}/items'

    def post(status, **data):
        return client.post(url, headers=headers,
                           json={'status': status, 'capture_id': 'clip-1', **data})

    assert client.post(url, json={}).status_code == 403
    assert post('running', capture_id='other').status_code == 404
    assert post('running').status_code == 200
    assert dash(client, tid)['tournament']['items']['counts'] == {'running': 1}
    event = {'item': 'red shell', 'seat': 1, 'action': 'used', 'second': 30.5}
    for bad in (dict(event, seat=5), dict(event, action='won'), dict(event, second=-1)):
        assert post('complete', events=[bad]).status_code == 400
    events = [event, dict(event, seat=2, action='hit', second=32),
              dict(event, item='mushroom', seat=3, second=65)]
    assert post('complete', events=events).status_code == 200
    # A lost response retried or a late failure must not replace the counts.
    assert post('complete', events=[]).status_code == 200
    assert post('failed', error='claude').status_code == 400
    assert not client.post('/api/capture/race', headers=headers, json=payload).get_json()['review_items']
    assert dash(client, tid)['tournament']['items']['leaders'] == []
    confirm(client, sid, rid, 'Summit')
    client.patch(f'/sessions/{sid}/races/{rid}', json={'drink_deductions': {'Maya': 4}})
    client.patch(f'/tournaments/{tid}', json={'renames': [{'from': 'Maya', 'to': 'Maja'}]})
    o = dash(client, tid)['tournament']
    assert o['last_race']['places'][1]['points'] == 8
    assert o['items']['leaders'] == [
        {'label': 'Items used', 'players': ['Chris', 'Maja'], 'count': 1},
        {'label': 'Red shells thrown', 'players': ['Maja'], 'count': 1},
        {'label': 'Red shell hits taken', 'players': ['Ishaan'], 'count': 1}]
    assert '0:30.5 · Maja used red shell' in client.get(f'/sessions/{sid}').get_data(as_text=True)
    client.delete(f'/sessions/{sid}/races/{rid}')
    assert dash(client, tid)['tournament']['items'] is None
    assert post('running').status_code == 404


def test_stalled_item_job_shows_error_without_affecting_score(client, monkeypatch):
    import item_stats
    login(client)
    tid = make_tournament(client, groups=named_groups(3)).get_json()['id']
    sid = tdata(client, tid)['final']['session_id']
    beerio.set_setting('auto_confirm', '1')
    body = client.post('/api/capture/race', headers={'X-Capture-Token': 'testtoken'},
                       json={'session_id': sid, 'capture_id': 'stalled', 'track_name': 'City',
                             'results': {'places': {'1st': 'A1', '2nd': 'A2', '3rd': 'A3'},
                                         'item_review': 'queued'}}).get_json()
    assert body['status'] == 'confirmed'
    from types import SimpleNamespace
    later = time.time() + 901
    monkeypatch.setattr(item_stats, 'time', SimpleNamespace(time=lambda: later))
    o = dash(client, tid)['tournament']
    assert o['items']['failures'] == {'Watcher timed out': 1}
    assert o['final']['standings'][0]['points'] == 15


def test_preshow_survives_restart_skip_undo_and_duplicate_requests(client, monkeypatch):
    login(client)
    tid = make_tournament(client, groups=named_groups(3)).get_json()['id']
    path = f'/tournaments/{tid}'
    sid = tdata(client, tid)['final']['session_id']
    add_race(client, sid, ['A1', 'A2', 'A3'])
    add_race(client, sid, ['A2', 'A1', 'A3'])
    pending = []
    schedule = beerio._schedule_crown
    monkeypatch.setattr(beerio, '_schedule_crown', lambda *args: pending.append(args))

    def start():
        response = client.post(path + '/complete', json={'preshow': True, 'champion': 'A2'})
        assert response.get_json() == {'success': True}
        o = dash(client, tid)['tournament']
        assert o['status'] == 'final' and not o['champion']
        assert 'champion' not in o['ceremony'] and 'awards' not in o
        assert o['ceremony']['awards'][0]['players'] == ['A1', 'A2']
        return o['ceremony']['started']

    stamp = start()
    assert client.get(path + '/state').get_json()['showing']
    assert client.post(path + '/complete', json={'champion': 'A1'}).status_code == 200
    assert len(pending) == 1
    assert tdata(client, tid)['ceremony']['started'] == stamp
    assert client.post(path + '/complete', json={'skip': stamp}).status_code == 200
    assert tdata(client, tid)['champion'] == 'A2'
    assert client.post(path + '/uncrown').status_code == 200
    assert not dash(client, tid)['tournament'].get('awards')
    start()
    conn = beerio.get_db()
    beerio._finish_ceremony(conn, *pending[0])
    assert not tdata(client, tid)['champion']
    # Simulate downtime ending after the last card.
    show = json.loads(pending[-1][1])
    show['ends'] = 0
    conn.execute('UPDATE tournaments SET ceremony = ? WHERE id = ?', (json.dumps(show), tid))
    conn.commit()
    conn.close()
    monkeypatch.setattr(beerio, '_schedule_crown', schedule)
    beerio.init_db()
    o = dash(client, tid)['tournament']
    assert o['champion'] == 'A2' and o['status'] == 'complete' and not o['ceremony']
    assert o['awards'][0]['title'] == 'Most Wins'


def test_host_steps_pauses_and_replays_the_awards(client, monkeypatch):
    login(client)
    tid = make_tournament(client, groups=named_groups(3)).get_json()['id']
    path = f'/tournaments/{tid}'
    sid = tdata(client, tid)['final']['session_id']
    add_race(client, sid, ['A1', 'A2', 'A3'])
    add_race(client, sid, ['A2', 'A1', 'A3'])
    rid = client.get(f'/sessions/{sid}/data').get_json()['races'][0]['id']
    client.patch(f'/sessions/{sid}/races/{rid}', json={'drink_deductions': {'A3': 1}})
    clock = [1_000_000]
    monkeypatch.setattr(beerio, '_now_ms', lambda: clock[0])
    scheduled = []
    monkeypatch.setattr(beerio, '_schedule_crown', lambda *args: scheduled.append(args))
    intro, card = beerio.AWARD_INTRO_MS, beerio.AWARD_CARD_MS

    def show():
        return tdata(client, tid)['ceremony']

    def act(action, started=None):
        started = show()['started'] if started is None else started
        return client.post(path + '/awards', json={'action': action, 'started': started})

    assert client.post(path + '/awards', json={'action': 'replay'}).status_code == 400
    client.post(path + '/complete', json={'preshow': True, 'champion': 'A2'})
    count = len(show()['awards'])
    assert count >= 2
    version = client.get(path + '/state').get_json()['showing']

    # Back during the intro stays at the start; next jumps card by card.
    assert act('prev').status_code == 200 and show()['elapsed'] == 0
    clock[0] += intro + 100
    assert act('next').status_code == 200
    assert show()['elapsed'] == intro + card
    assert client.get(path + '/state').get_json()['showing'] != version
    assert act('prev').status_code == 200 and show()['elapsed'] == intro
    assert act('prev').status_code == 200 and show()['elapsed'] == intro

    # Paused, the show holds its place and no crown is scheduled.
    clock[0] += 1500
    assert act('pause').status_code == 200
    clock[0] += 60_000
    assert show()['paused'] and show()['elapsed'] == intro + 1500
    assert json.loads(scheduled[-1][1])['ends'] is None
    assert act('resume').status_code == 200
    clock[0] += 500
    assert not show()['paused'] and show()['elapsed'] == intro + 2000
    assert act('next', started=12345).status_code == 409

    # Next on the last card crowns the chosen champion.
    for _ in range(count):
        assert act('next').status_code == 200
    o = tdata(client, tid)
    assert o['status'] == 'complete' and o['champion'] == 'A2' and not o['ceremony']

    # A replay plays the same awards and never touches the result.
    assert client.post(path + '/awards', json={'action': 'replay'}).status_code == 200
    assert show()['replay'] and len(show()['awards']) == count
    assert client.post(path + '/awards', json={'action': 'replay'}).status_code == 409
    assert tdata(client, tid)['status'] == 'complete'
    assert act('next').status_code == 200
    conn = beerio.get_db()
    beerio._finish_ceremony(conn, tid, scheduled[-1][1])
    conn.close()
    o = tdata(client, tid)
    assert not o['ceremony'] and o['champion'] == 'A2' and o['status'] == 'complete'
    assert client.post(path + '/awards', json={'action': 'replay'}).status_code == 200
    assert act('skip').status_code == 200
    o = tdata(client, tid)
    assert not o['ceremony'] and o['champion'] == 'A2' and o['status'] == 'complete'


def test_award_totals_estimates_and_missing_splits(client):
    login(client)
    tid = make_tournament(client, groups=named_groups(3)).get_json()['id']
    sid = tdata(client, tid)['final']['session_id']
    places = {'1st': 'A1', '2nd': 'A2', '3rd': 'A3'}
    headers = {'X-Capture-Token': 'testtoken'}
    race = client.post('/api/capture/race', headers=headers, json={
        'session_id': sid, 'capture_id': 'awards', 'track_name': 'Summit',
        'results': {'places': places, 'item_review': 'queued'},
        'lap_times': {'A1': [40, 40], 'A2': [50, 50]}}).get_json()
    rid = race['race_id']
    confirm(client, sid, rid, 'Summit')
    client.patch(f'/sessions/{sid}/races/{rid}', json={'drink_deductions': {'A3': 7}})
    _captured(client, sid, places, 'Summit', {'A1': [44, 44], 'A2': [100]})
    _captured(client, sid, places, 'Other', {'A2': [120, 120]})
    url = f'/api/capture/race/{rid}/items'

    def send(status, **fields):
        return client.post(url, headers=headers,
                           json=dict(status=status, capture_id='awards', **fields))

    assert send('running').status_code == 200
    events = [dict(second=i, item=item, seat=seat, action=action)
              for i, (item, seat, action) in enumerate([
                  ('red shell', 1, 'used'), ('red shell', 2, 'hit'),
                  ('blue shell', 2, 'hit'), ('red shell', 3, 'hit'),
                  ('lakitu', 2, 'rescued'), ('banana', 1, 'used'),
                  ('mushroom', 3, 'used'), ('star', 1, 'used')])]
    positions = [{'second': t, 'ranks': ranks} for t, ranks in [
        (0, [4, 1, 11]), (2, [2, 1, 5]), (4, [1, 0, 5]), (16, [1, 2, 3])]]
    for ranks in ([1], [1, 2, 25], [1, False, 0], [1, 1, 3]):
        assert send('complete', events=events, positions=[
            {'second': 0, 'ranks': ranks}]).status_code == 400
    assert send('complete', events=events, positions=positions).status_code == 200
    assert client.post(f'/tournaments/{tid}/complete', json={}).status_code == 200
    o = dash(client, tid)['tournament']
    cards = {card['title']: card for card in o['awards']}
    assert len(cards) == 13
    assert cards['Public Enemy #1']['detail'] == '2 item hits taken'
    assert cards['Shell Magnet']['players'] == ['A2', 'A3']
    assert cards['Red Shell Dealer']['players'] == ['A1']
    assert cards['Frequent Flyer']['players'] == ['A2']
    assert cards['Front Runner']['players'] == ['A2']
    assert cards['Front Runner']['detail'] == '2 seconds in first'
    assert cards['Comeback Kid']['detail'] == '8 places recovered by the finish'
    assert cards['Comeback Kid']['estimate']
    assert cards['Downward Spiral']['detail'] == '10.0% slower on a repeat course'
    assert not cards['Unfinished Business']['estimate']
    assert cards['Unfinished Business']['players'] == ['A3']


def test_review_rejects_double_scoring_and_out_of_range_positions(client):
    login(client)
    sid = make_session(client)
    beerio.set_setting('auto_confirm', '1')
    for places in ({'1st': 'P One', '2nd': 'p one ', '3rd': 'P Two'},
                   {'1st': 'P One', '1': 'P Two'}, {'1st': 'P One', '25th': 'P Two'}):
        rid = capture(client, sid, places)
        url = f'/sessions/{sid}/races/{rid}/confirm'
        assert client.post(url, json={'track_name': 'Summit'}).status_code == 400
        assert client.post(url, json={'track_name': 'Summit', 'results': {
            'places': {'1st': 'P One', '24th': 'P Two'}}}).status_code == 200


def test_score_change_cancels_pending_crown(client, monkeypatch):
    login(client)
    tid = make_tournament(client, groups=named_groups(3)).get_json()['id']
    sid = tdata(client, tid)['final']['session_id']
    add_race(client, sid, ['A1', 'A2', 'A3'])
    rid = client.get(f'/sessions/{sid}/data').get_json()['races'][0]['id']
    delayed = []
    monkeypatch.setattr(beerio, '_schedule_crown', lambda *args: delayed.append(args))
    url = f'/tournaments/{tid}/complete'
    before = tdata(client, tid)['final']['standings']
    assert client.post(url, json={'preshow': True, 'standings': before}).status_code == 200
    assert client.patch(f'/sessions/{sid}/races/{rid}',
                        json={'drink_deductions': {'A1': 8}}).status_code == 200
    assert not tdata(client, tid)['ceremony']
    conn = beerio.get_db(write=True)
    beerio._finish_ceremony(conn, *delayed[0])
    conn.close()
    assert not tdata(client, tid)['champion']
    assert client.post(url, json={'preshow': True, 'standings': before}).status_code == 409
    assert client.post(url, json={}).get_json()['champion'] == 'A2'


def test_stale_edits_preserve_drink_deductions_and_refresh_track(client):
    login(client)
    sid = make_session(client)
    add_race(client, sid, ['P One', 'P Two'])
    url = f'/sessions/{sid}'
    race = url + '/races/' + str(client.get(url + '/data').get_json()['races'][0]['id'])
    assert client.patch(race, json={'drink_deductions': {'P One': 4}}).status_code == 200
    before = client.get(url + '/state').get_json()['scores']
    order = {'places': {'1st': 'P One', '2th': 'P Two'}}
    assert client.patch(race, json={'track_name': 'Summit', 'results': order}).status_code == 200
    updated = client.get(url + '/data').get_json()
    assert updated['races'][0]['results']['drink_deductions'] == {'P One': 4}
    assert updated['scores'] != before
    assert client.get(url + '/state').get_json()['scores'] == updated['scores']
    assert client.patch(race, json={'drink_deductions': {'P Two': 2},
                                    'previous_deductions': {}}).status_code == 409


def test_timing_keys_and_mismatched_lap_count(client):
    login(client)
    sid = make_session(client)
    beerio.set_setting('auto_confirm', '1')
    def post(count):
        return client.post('/api/capture/race', headers={'X-Capture-Token': 'testtoken'},
                           json={'session_id': sid, 'track_name': 'Summit',
                                 'results': {'places': {'1st': 'P One', '2nd': 'P Two'},
                                             'expected_laps': count},
                                 'lap_times': {'P One': [10, 11, 12], 'P Two': [20, 21, 22]},
                                 'total_times': {'P One': 33, 'P Two': 63}}).get_json()
    assert post(2)['status'] == 'proposed'
    assert post(3)['status'] == 'confirmed'
    rid = client.post('/api/capture/race', headers={'X-Capture-Token': 'testtoken'},
                      json={'session_id': sid, 'track_name': 'Summit',
                            'results': {'places': {'1st': 'P One', '2nd': 'P Two'},
                                        'expected_laps': 3},
                            'lap_times': {'p ONE ': [10, None, 12]},
                            'total_times': {'P ONE': 33}}).get_json()['race_id']
    url = f'/sessions/{sid}/races/{rid}/confirm'
    confirmed = client.post(url, json={'times_na': True}).get_json()['race']
    assert len(confirmed['lap_display']) == 2
    assert confirmed['lap_display'][0]['total'] == '33.0s'
    assert confirmed['lap_display'][0]['laps'][1][0] == 'N/A'


def test_stale_final_order_cannot_reintroduce_renamed_racer(client):
    login(client)
    tid = make_tournament(client, groups=named_groups(3)).get_json()['id']
    sid = tdata(client, tid)['final']['session_id']
    places = {'1st': 'A1', '2nd': 'A2', '3rd': 'A3'}
    rid = capture(client, sid, places)
    assert client.patch(f'/tournaments/{tid}', json={
        'renames': [{'from': 'A1', 'to': 'A One'}]}).status_code == 200
    body = {'track_name': 'Summit', 'results': {'places': places, 'drink_deductions': {'A1': 3}}}
    url = f'/sessions/{sid}/races/{rid}'
    assert client.post(url + '/confirm', json=body).status_code == 409
    confirm(client, sid, rid)
    assert client.patch(url, json=body).status_code == 409
    assert tdata(client, tid)['final']['players'] == ['A One', 'A2', 'A3']
