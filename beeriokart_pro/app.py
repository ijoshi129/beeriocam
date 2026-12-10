import base64
import os
import json
import csv
import io
import hmac
import secrets
import sqlite3
import time
from datetime import datetime
from functools import wraps
from flask import (Flask, render_template, request, jsonify,
                   redirect, url_for, Response, send_from_directory,
                   session as flask_session)

import planner

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'beerio-kart-secret-key-2024')

# Two passwords: admin → full access, viewer → stats only
ADMIN_PASSWORD  = os.environ.get('ADMIN_PASSWORD',  'kart')
VIEWER_PASSWORD = os.environ.get('VIEWER_PASSWORD', 'stats')

DB_PATH = os.environ.get('DB_PATH', os.path.join(os.path.dirname(__file__), 'data', 'beerio.db'))

# Token the capture host uses to authenticate its POSTs. Normally the
# app generates one on first boot and stores it in the settings table;
# admins read (and can regenerate) it from the UI. The CAPTURE_TOKEN
# env var, when set, overrides the stored token and also seeds it the
# first time the database is created.
CAPTURE_TOKEN_ENV = os.environ.get('CAPTURE_TOKEN', '')


def get_capture_token():
    """The effective capture token (env override, else stored)."""
    if CAPTURE_TOKEN_ENV:
        return CAPTURE_TOKEN_ENV
    conn = get_db()
    row = conn.execute(
        "SELECT value FROM settings WHERE key = 'capture_token'").fetchone()
    conn.close()
    return row['value'] if row else ''


def get_setting(key, default=''):
    conn = get_db()
    row = conn.execute(
        'SELECT value FROM settings WHERE key = ?', (key,)).fetchone()
    conn.close()
    return row['value'] if row else default


def set_setting(key, value):
    conn = get_db()
    conn.execute(
        'INSERT INTO settings (key, value) VALUES (?, ?) '
        'ON CONFLICT(key) DO UPDATE SET value = excluded.value',
        (key, str(value)))
    conn.commit()
    conn.close()


# Frames the capture host sends with each race, so the proposal card can
# show the actual results screen. Lives next to the database so Docker
# volumes carry it.
CAPTURES_DIR = os.path.join(os.path.dirname(DB_PATH), 'captures')

# Learned track-name templates: the map-tooltip text crop the capture
# host saw before a race, filed under the track the admin confirmed.
# Once a track is in here, the capture host recognises it on sight and
# races arrive with the track already set.
TRACK_TEMPLATES_DIR = os.path.join(os.path.dirname(DB_PATH),
                                   'track_templates')


def capture_image_path(race_id):
    return os.path.join(CAPTURES_DIR, f'{race_id}.jpg')


def track_hint_path(race_id):
    return os.path.join(CAPTURES_DIR, f'{race_id}.track.png')


def track_template_path(slug):
    return os.path.join(TRACK_TEMPLATES_DIR, f'{slug}.png')


def learn_track_template(race_id, track_slug):
    """File a race's tooltip crop as a template variant for its
    confirmed track. A track keeps up to three variants (map zoom
    levels render names slightly differently). Best effort."""
    if not track_slug:
        return
    hint = track_hint_path(race_id)
    if not os.path.exists(hint):
        return
    candidates = [track_template_path(track_slug),
                  track_template_path(f'{track_slug}__2'),
                  track_template_path(f'{track_slug}__3')]
    target = next((p for p in candidates if not os.path.exists(p)), None)
    if target is None:
        return
    try:
        os.makedirs(TRACK_TEMPLATES_DIR, exist_ok=True)
        with open(hint, 'rb') as src, open(target, 'wb') as dst:
            dst.write(src.read())
    except OSError:
        pass

# ── Points table ──────────────────────────────────────────────
# Extends to 24th place for Mario Kart World races against CPUs, where a
# player's true finishing position can be anywhere in the field. Values
# for 1st-4th are unchanged from the original table, so historical
# sessions (max 4 human players) keep their exact standings.
POINTS = {
    1: 15, 2: 12, 3: 10, 4: 8,
    5: 7, 6: 6, 7: 6, 8: 5,
    9: 5, 10: 5, 11: 4, 12: 4,
    13: 4, 14: 3, 15: 3, 16: 3,
    17: 2, 18: 2, 19: 2,
    20: 1, 21: 1, 22: 1, 23: 1, 24: 1,
}

# The colours Mario Kart World gives players 1-4 on screen; player number
# is the order players were entered at session creation. Keep in sync
# with PLAYER_COLORS in static/js/main.js.
PLAYER_COLORS = ['#f5b81d', '#2b6bf3', '#e8442a', '#27b76d']


def _ordinal(n):
    if 10 <= n % 100 <= 20:
        suffix = 'th'
    else:
        suffix = {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')
    return f'{n}{suffix}'


def points_legend():
    """The points table as display rows, adjacent equal values grouped:
    [('1st', 15), ('2nd', 12), ..., ('6th–7th', 6), ..., ('20th–24th', 1)]."""
    groups = []
    for pos in sorted(POINTS):
        if groups and groups[-1][2] == POINTS[pos] and groups[-1][1] == pos - 1:
            groups[-1][1] = pos
        else:
            groups.append([pos, pos, POINTS[pos]])
    return [(_ordinal(a) if a == b else f'{_ordinal(a)}–{_ordinal(b)}', pts)
            for a, b, pts in groups]


# ── DB helpers ────────────────────────────────────────────────
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = get_db()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS sessions (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT    NOT NULL,
            players    TEXT    NOT NULL DEFAULT '[]',
            created_at TEXT    DEFAULT (datetime('now','localtime'))
        );
        CREATE TABLE IF NOT EXISTS races (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id INTEGER NOT NULL,
            race_num   INTEGER NOT NULL,
            track_name TEXT    NOT NULL,
            track_slug TEXT    NOT NULL DEFAULT '',
            results    TEXT    NOT NULL DEFAULT '{}',
            FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
        );
    """)
    # Migration: add players column if missing
    try:
        conn.execute("ALTER TABLE sessions ADD COLUMN players TEXT NOT NULL DEFAULT '[]'")
        conn.commit()
    except sqlite3.OperationalError:
        pass  # Column already exists

    # Migration: per-player character map on sessions
    try:
        conn.execute("ALTER TABLE sessions ADD COLUMN characters TEXT NOT NULL DEFAULT '{}'")
        conn.commit()
    except sqlite3.OperationalError:
        pass  # Column already exists

    # Migration: race lifecycle + capture metadata. A captured race lands
    # as 'proposed' and only counts once an admin confirms it; existing
    # rows migrate to 'confirmed' via the column default.
    for ddl in (
        "ALTER TABLE races ADD COLUMN status TEXT NOT NULL DEFAULT 'confirmed'",
        "ALTER TABLE races ADD COLUMN captured INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE races ADD COLUMN total_times TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE races ADD COLUMN captured_at TEXT NOT NULL DEFAULT ''",
        # Per-player lap times, JSON {player: [seconds, ...]}, captured
        # from the split-screen lap counters.
        "ALTER TABLE races ADD COLUMN lap_times TEXT NOT NULL DEFAULT ''",
    ):
        try:
            conn.execute(ddl)
            conn.commit()
        except sqlite3.OperationalError:
            pass  # Column already exists

    # Settings store; holds the capture token. Generated on first boot
    # (seeded from the CAPTURE_TOKEN env var if one is set) so the
    # capture API works with no environment configuration at all.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)
    conn.execute(
        "INSERT OR IGNORE INTO settings (key, value) VALUES ('capture_token', ?)",
        (CAPTURE_TOKEN_ENV or secrets.token_hex(16),))

    # Tournaments: groups -> grand final. Child sessions carry the link
    # (tournament_id / stage / group_label); a plain session leaves all
    # three at their defaults. No FK on tournament_id, SQLite cannot
    # ALTER one in; tournament deletion removes its sessions explicitly.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tournaments (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            name           TEXT    NOT NULL,
            races_per_heat INTEGER NOT NULL DEFAULT 3,
            status         TEXT    NOT NULL DEFAULT 'group',
            champion       TEXT    NOT NULL DEFAULT '',
            created_at     TEXT    DEFAULT (datetime('now','localtime'))
        )
    """)
    for ddl in (
        "ALTER TABLE sessions ADD COLUMN tournament_id INTEGER",
        "ALTER TABLE sessions ADD COLUMN stage TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE sessions ADD COLUMN group_label TEXT NOT NULL DEFAULT ''",
        # Night planner: how many Switches a tournament has (those with
        # capture are numbered first), and which Switch each heat plays
        # on plus its place in that Switch's queue. 0 = not seated yet.
        "ALTER TABLE tournaments ADD COLUMN switches INTEGER NOT NULL DEFAULT 2",
        "ALTER TABLE tournaments ADD COLUMN capture_switches INTEGER NOT NULL DEFAULT 1",
        "ALTER TABLE sessions ADD COLUMN switch_num INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE sessions ADD COLUMN play_order INTEGER NOT NULL DEFAULT 0",
    ):
        try:
            conn.execute(ddl)
            conn.commit()
        except sqlite3.OperationalError:
            pass  # Column already exists

    # Tournaments from before the planner have heats with no Switch:
    # seat them the way the planner would have.
    for trow in conn.execute('SELECT id, switches FROM tournaments').fetchall():
        unseated = conn.execute(
            "SELECT id, stage FROM sessions WHERE tournament_id = ? "
            'AND switch_num = 0 ORDER BY group_label, id',
            (trow['id'],)).fetchall()
        groups = [r['id'] for r in unseated if r['stage'] == 'group']
        for sid, (switch, order) in zip(
                groups, planner.assign_switches(len(groups), trow['switches'])):
            conn.execute('UPDATE sessions SET switch_num = ?, play_order = ? '
                         'WHERE id = ?', (switch, order, sid))
        for r in unseated:
            if r['stage'] != 'group':
                conn.execute('UPDATE sessions SET switch_num = 1, '
                             'play_order = 1 WHERE id = ?', (r['id'],))

    conn.commit()
    conn.close()

    # First boot: install the bundled track-name templates (harvested
    # from real capture footage) so track auto-fill works out of the
    # box. An existing library is left untouched.
    seed_dir = os.path.join(os.path.dirname(__file__),
                            'seed_track_templates')
    if os.path.isdir(seed_dir) and not os.path.isdir(TRACK_TEMPLATES_DIR):
        try:
            os.makedirs(TRACK_TEMPLATES_DIR, exist_ok=True)
            for fn in os.listdir(seed_dir):
                if fn.endswith('.png'):
                    with open(os.path.join(seed_dir, fn), 'rb') as src, \
                         open(os.path.join(TRACK_TEMPLATES_DIR, fn),
                              'wb') as dst:
                        dst.write(src.read())
        except OSError:
            pass


# ── Auth ──────────────────────────────────────────────────────
def require_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not flask_session.get('user_role'):
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated


def require_admin(f):
    """For page routes: redirect viewers to stats, unauthenticated to login.
       For API routes (JSON/DELETE/PATCH): return 403 JSON."""
    @wraps(f)
    def decorated(*args, **kwargs):
        role = flask_session.get('user_role')
        if role == 'admin':
            return f(*args, **kwargs)
        # API / AJAX request → return JSON error.
        # TODO: the last clause is convoluted, `not X is False` is just `X`.
        # Left as-is to avoid changing behaviour; the capture API uses
        # require_capture_token and does not depend on this detection.
        is_api = (request.is_json or
                  request.method in ('DELETE', 'PATCH') or
                  (request.method == 'POST' and
                   request.content_type and 'json' in request.content_type and
                   not request.path.startswith('/sessions') is False))
        if is_api:
            return jsonify({'error': 'Admin access required'}), 403
        if role == 'viewer':
            return redirect(url_for('stats'))
        return redirect(url_for('login'))
    return decorated


def require_capture_token(f):
    """Header-token auth for the capture host. Independent of the cookie
    login, the capture host is a script with no browser session."""
    @wraps(f)
    def decorated(*args, **kwargs):
        token = get_capture_token()
        if not token:
            return jsonify({'error': 'Capture API is disabled'}), 503
        supplied = request.headers.get('X-Capture-Token', '')
        if not hmac.compare_digest(supplied, token):
            return jsonify({'error': 'Invalid capture token'}), 403
        return f(*args, **kwargs)
    return decorated


@app.context_processor
def inject_user():
    return {'user_role': flask_session.get('user_role')}


@app.route('/login', methods=['GET', 'POST'])
def login():
    role = flask_session.get('user_role')
    if role == 'admin':
        return redirect(url_for('index'))
    if role == 'viewer':
        return redirect(url_for('stats'))

    error = None
    if request.method == 'POST':
        password = request.form.get('password', '').strip()
        if password == ADMIN_PASSWORD:
            flask_session['user_role'] = 'admin'
            return redirect(url_for('index'))
        elif password == VIEWER_PASSWORD:
            flask_session['user_role'] = 'viewer'
            return redirect(url_for('stats'))
        else:
            error = 'Wrong password, no karts for you! 🚫'

    return render_template('login.html', error=error)


@app.route('/logout')
def logout():
    flask_session.clear()
    return redirect(url_for('login'))


# ── Standings / Stats logic ───────────────────────────────────
def calculate_standings(races, canonical_players=None):
    """Return list of (player, stats_dict) sorted by points desc.

    canonical_players: optional list of known player names used to
    normalize casing (case-insensitive match → use stored canonical name).
    """
    players = {}  # lowercase_key → {display, points, wins, dqs, races, penalties, positions}

    def canonical(name):
        nl = name.lower()
        if canonical_players:
            for p in canonical_players:
                if p.lower() == nl:
                    return p
        return name

    for race in races:
        raw     = race['results']
        results = json.loads(raw) if isinstance(raw, str) else raw
        places  = results.get('places', {})
        dqs     = results.get('dqs', [])
        pens    = results.get('penalties', {})

        dqs_lower = {d.lower() for d in dqs}
        pen_lower = {k.lower() for k in pens.keys()}

        for place_str, player in places.items():
            if not player or not player.strip():
                continue
            player = canonical(player.strip())
            pk     = player.lower()
            if pk not in players:
                players[pk] = {
                    'display': player, 'points': 0, 'wins': 0,
                    'dqs': 0, 'races': 0, 'penalties': 0, 'positions': []
                }
            players[pk]['races'] += 1

            if pk in dqs_lower:
                players[pk]['dqs'] += 1
            else:
                try:
                    place_num = int(''.join(c for c in place_str if c.isdigit()))
                    pts = POINTS.get(place_num, 0)
                    players[pk]['points'] += pts
                    if place_num == 1:
                        players[pk]['wins'] += 1
                    players[pk]['positions'].append(place_num)
                except (ValueError, TypeError):
                    pass

            if pk in pen_lower:
                players[pk]['penalties'] += 1

    result = []
    for stats in players.values():
        display   = stats.pop('display')
        positions = stats.pop('positions')
        stats['avg_position'] = (round(sum(positions) / len(positions), 1)
                                 if positions else None)
        result.append((display, stats))

    return sorted(result, key=lambda x: (-x[1]['points'], -x[1]['wins']))


# ── Lap-time stats ────────────────────────────────────────────
def _parse_laps(raw):
    """The lap_times column as a dict {player: [seconds, ...]}."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw else {}
        except (ValueError, TypeError):
            raw = {}
    return raw if isinstance(raw, dict) else {}


def course_records(races):
    """Best timed lap per track across the given races:
    {track_name: {'slug', 'time', 'player'}}."""
    records = {}
    for race in races:
        for name, laps in _parse_laps(race['lap_times']).items():
            for lap in laps:
                if not isinstance(lap, (int, float)):
                    continue
                rec = records.get(race['track_name'])
                if rec is None or lap < rec['time']:
                    records[race['track_name']] = {
                        'slug': race['track_slug'],
                        'time': lap,
                        'player': name.strip(),
                    }
    return records


def _annotate_lap_feats(conn, races_display):
    """Mark each confirmed race that set a course record or a personal
    best at the moment it arrived: rd['feats'] = [{kind, player, time,
    track}]. Comparisons run against all confirmed races (any session)
    with a smaller id, so a feat is stable, the session page fires the
    celebration once, when the race first appears. A first-ever timed
    lap on a track is not a feat; something must be beaten."""
    for rd in races_display:
        rd['feats'] = []
    if not any(rd.get('lap_times') for rd in races_display):
        return
    rows = conn.execute(
        "SELECT id, track_name, lap_times FROM races "
        "WHERE status = 'confirmed' ORDER BY id").fetchall()
    history = []   # (race_id, track, player_lower, best_lap)
    for row in rows:
        for name, laps in _parse_laps(row['lap_times']).items():
            vals = [lap for lap in laps if isinstance(lap, (int, float))]
            if vals:
                history.append((row['id'], row['track_name'],
                                name.strip().lower(), min(vals)))
    for rd in races_display:
        own = []
        for name, laps in (rd.get('lap_times') or {}).items():
            vals = [lap for lap in laps if isinstance(lap, (int, float))]
            if vals:
                own.append((name, min(vals)))
        if not own:
            continue
        prior = [h for h in history
                 if h[0] < rd['id'] and h[1] == rd['track_name']]
        prior_record = min((h[3] for h in prior), default=None)
        race_best_name, race_best = min(own, key=lambda nv: nv[1])
        record_holder = None
        if prior_record is not None and race_best < prior_record:
            record_holder = race_best_name
            rd['feats'].append({'kind': 'record', 'player': race_best_name,
                                'time': _fmt_secs(race_best),
                                'track': rd['track_name']})
        for name, best in own:
            if name == record_holder:
                continue
            mine = [h[3] for h in prior if h[2] == name.strip().lower()]
            if mine and best < min(mine):
                rd['feats'].append({'kind': 'pb', 'player': name,
                                    'time': _fmt_secs(best),
                                    'track': rd['track_name']})


def _drunk_curve(races_display):
    """Per-player average lap per confirmed race, for the session page's
    drunk-curve chart: [{player, points: [{race, track, avg}]}]."""
    series = {}
    for rd in races_display:
        for name, laps in (rd.get('lap_times') or {}).items():
            vals = [lap for lap in laps if isinstance(lap, (int, float))]
            if not vals:
                continue
            series.setdefault(name, []).append({
                'race': rd['race_num'],
                'track': rd['track_name'],
                'avg': round(sum(vals) / len(vals), 2),
            })
    return [{'player': name, 'points': pts}
            for name, pts in series.items()]


# ── Watcher presence ──────────────────────────────────────────
# The capture host beacons every few seconds while it runs; the session
# page shows a "capture live" badge while the beacons are fresh. Kept in
# memory, presence is ephemeral and the app is a single process.
_watcher_seen = {}          # session_id -> time.time() of the last beat
WATCHER_STALE_SECONDS = 15


def watcher_online(session_id):
    seen = _watcher_seen.get(session_id)
    return bool(seen and time.time() - seen < WATCHER_STALE_SECONDS)


# ── Tournaments ───────────────────────────────────────────────
# A tournament is a thin layer over ordinary sessions: each group and
# the grand final are real sessions (so capture, review, laps and
# standings all work unchanged), linked back via sessions.tournament_id.

def _tournament_children(conn, tournament_id):
    return conn.execute(
        'SELECT * FROM sessions WHERE tournament_id = ? '
        'ORDER BY group_label, id', (tournament_id,)).fetchall()


def _tournament_session_block(conn, sess, races_target):
    """One child session (group or final) summarised for the overview."""
    sid     = sess['id']
    races   = conn.execute(
        "SELECT * FROM races WHERE session_id = ? AND status = 'confirmed' "
        'ORDER BY race_num', (sid,)).fetchall()
    pending = conn.execute(
        "SELECT COUNT(*) AS n FROM races WHERE session_id = ? "
        "AND status = 'proposed'", (sid,)).fetchone()['n']
    players = json.loads(sess['players'] or '[]')
    return {
        'session_id':    sid,
        'label':         sess['group_label'],
        'name':          sess['name'],
        'switch':        sess['switch_num'] or 1,
        'order':         sess['play_order'],
        'players':       players,
        'player_colors': {name: PLAYER_COLORS[i]
                          for i, name in enumerate(players[:4])},
        'standings':     _standings_json(
            calculate_standings(races, canonical_players=players)),
        'race_count':    len(races),
        'races_target':  races_target,
        'done':          len(races) >= races_target,
        'pending_count': pending,
        'watcher':       watcher_online(sid),
    }


def _tournament_qualifiers(groups):
    """Default Grand Final roster in controller order: group winners
    first, then runners-up, 2 groups advance their top 2 (A1, B1, A2,
    B2); 3 groups advance their winners plus the best runner-up by
    (points, wins); 4 groups advance their winners only (the rule
    itself lives in planner.advance_rule). A group never advances
    whole, so a 2-player head-to-head group sends only its winner.
    Sets each group's
    advance_slots and flags a group whose cut line is an exact
    points+wins tie (the advance modal is the tiebreak)."""
    per_group, wildcard = planner.advance_rule(len(groups))
    winners = []
    runners = []
    for g in groups:
        rows  = g['standings']
        slots = planner.advance_slots(len(groups), len(g['players']))
        g['advance_slots'] = slots
        cut_i = slots - 1
        g['tie'] = bool(
            len(rows) > slots and
            rows[cut_i]['points'] == rows[slots]['points'] and
            rows[cut_i]['wins'] == rows[slots]['wins'])
        if rows:
            winners.append({'player': rows[0]['player'],
                            'group': g['label'], 'place': 1})
        if len(rows) > 1:
            runners.append({'player': rows[1]['player'],
                            'group': g['label'], 'place': 2,
                            'points': rows[1]['points'],
                            'wins': rows[1]['wins'],
                            'slots': slots})
    if per_group >= 2:
        return winners + [{'player': r['player'], 'group': r['group'],
                           'place': 2} for r in runners
                          if r['slots'] >= 2]
    if not wildcard:
        return winners
    # Single wildcard seat: best runner-up across the groups. An exact
    # points+wins tie between runners-up is flagged the same way as a
    # group cut-line tie, the advance modal is the tiebreak.
    runners.sort(key=lambda r: (-r['points'], -r['wins']))
    picks = []
    if runners:
        r = runners[0]
        tie = (len(runners) > 1 and
               runners[1]['points'] == r['points'] and
               runners[1]['wins'] == r['wins'])
        picks.append({'player': r['player'], 'group': r['group'],
                      'place': 2, 'wildcard': True, 'tie': tie})
    return winners + picks


def _tournament_overview(conn, trow):
    """The dict behind both the tournament page render and its /data
    poll: per-group blocks, the computed qualifiers, and the final.
    A final-only tournament (3-4 players, no group stage) simply has an
    empty groups list."""
    target   = trow['races_per_heat']
    children = _tournament_children(conn, trow['id'])
    groups   = [_tournament_session_block(conn, s, target)
                for s in children if s['stage'] == 'group']
    finals   = [s for s in children if s['stage'] == 'final']
    final    = (_tournament_session_block(conn, finals[0], target)
                if finals else None)
    qualifiers  = _tournament_qualifiers(groups)
    final_seats = (min(4, sum(g['advance_slots'] for g in groups) +
                       (1 if planner.advance_rule(len(groups))[1] else 0))
                   if groups else 0)
    all_players = [p for g in groups for p in g['players']]
    if not all_players and final:
        all_players = final['players']
    return {
        'id':             trow['id'],
        'name':           trow['name'],
        'status':         trow['status'],
        'races_per_heat': target,
        'champion':       trow['champion'],
        'created_at':     trow['created_at'],
        'groups':         groups,
        'final_seats':    final_seats,
        'qualifiers':     qualifiers,
        'all_players':    all_players,
        'final':          final,
        'switches':         trow['switches'],
        'capture_switches': trow['capture_switches'],
        # What is on each Switch now, what is next, and what to do.
        'run_sheet':      planner.build_run_sheet(
            trow['status'], groups, final, trow['switches'],
            trow['capture_switches'], champion=trow['champion']),
    }


def _delete_session_captures(conn, session_id):
    """Remove capture frames and track hints for every race of a session
    that is about to be deleted (mirrors delete_race's cleanup)."""
    rows = conn.execute('SELECT id FROM races WHERE session_id = ?',
                        (session_id,)).fetchall()
    for row in rows:
        for path in (capture_image_path(row['id']),
                     track_hint_path(row['id'])):
            try:
                os.remove(path)
            except OSError:
                pass


# ── Tracks helper ─────────────────────────────────────────────
_tracks_cache = None

def get_tracks():
    global _tracks_cache
    if _tracks_cache is None:
        path = os.path.join(app.static_folder, 'tracks.json')
        with open(path, 'r', encoding='utf-8') as f:
            _tracks_cache = json.load(f)
    return _tracks_cache


_track_wiki_map = None

def _get_track_wiki_map():
    global _track_wiki_map
    if _track_wiki_map is None:
        _track_wiki_map = {}
        for game in get_tracks():
            for t in game.get('tracks', []):
                if t.get('wiki_file'):
                    _track_wiki_map[t['slug']] = t['wiki_file']
    return _track_wiki_map


def track_image_path(slug):
    """Always the local /track-img route: it serves the PNG downloaded at
    startup and falls back to an SVG placeholder, so it never 404s and
    never depends on Mario Wiki being reachable or tolerant of
    hotlinking (which is what used to make images fail at random)."""
    if not slug:
        return url_for('track_placeholder', slug='unknown')
    return url_for('track_img', slug=slug)


# ── Routes ────────────────────────────────────────────────────

@app.route('/track-img/<slug>')
def track_img(slug):
    """Serve local PNG if it exists, otherwise inline SVG placeholder. Never 404."""
    path = os.path.join(app.static_folder, 'img', 'tracks', f'{slug}.png')
    if os.path.exists(path):
        return send_from_directory(os.path.join(app.static_folder, 'img', 'tracks'), f'{slug}.png')
    return track_placeholder(slug)


@app.route('/track-placeholder/<slug>')
def track_placeholder(slug):
    label  = slug.replace('_', ' ').title()
    colors = ['#FFD700', '#FF6B35', '#9B5DE5', '#00BBF9', '#00F5D4', '#F15BB5']
    color  = colors[hash(slug) % len(colors)]
    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" width="128" height="96" viewBox="0 0 128 96">
  <rect width="128" height="96" fill="{color}" stroke="#000" stroke-width="4" rx="4"/>
  <rect x="6" y="6" width="116" height="84" fill="none" stroke="rgba(255,255,255,0.5)" stroke-width="2" rx="2"/>
  <text x="64" y="42" text-anchor="middle" font-family="monospace" font-size="9" font-weight="bold" fill="#000">{label[:16]}</text>
  <text x="64" y="56" text-anchor="middle" font-family="monospace" font-size="9" font-weight="bold" fill="#000">{label[16:32]}</text>
  <text x="64" y="78" text-anchor="middle" font-family="monospace" font-size="8" fill="rgba(0,0,0,0.6)">🏁</text>
</svg>'''
    return Response(svg, mimetype='image/svg+xml')


@app.route('/')
@require_admin
def index():
    conn = get_db()
    # Tournament group/final sessions live on their tournament's page,
    # not in the session history.
    rows = conn.execute("""
        SELECT s.*, COUNT(r.id) as race_count
        FROM sessions s
        LEFT JOIN races r ON r.session_id = s.id AND r.status = 'confirmed'
        WHERE s.tournament_id IS NULL
        GROUP BY s.id
        ORDER BY s.created_at DESC
    """).fetchall()

    sessions_data = []
    for row in rows:
        races = conn.execute(
            "SELECT results FROM races WHERE session_id = ? "
            "AND status = 'confirmed' ORDER BY race_num",
            (row['id'],)
        ).fetchall()
        canonical = json.loads(row['players'] or '[]')
        standings = calculate_standings(races, canonical_players=canonical)
        sessions_data.append({
            'session': dict(row),
            'standings': standings[:3],
        })

    tournaments_data = [
        _tournament_overview(conn, trow) for trow in conn.execute(
            'SELECT * FROM tournaments ORDER BY created_at DESC').fetchall()
    ]
    conn.close()
    return render_template('index.html', sessions=sessions_data,
                           tournaments=tournaments_data)


@app.route('/sessions', methods=['POST'])
@require_admin
def create_session():
    data    = request.get_json(silent=True) or {}
    name    = data.get('name', '').strip()
    players = data.get('players', [])

    if not name:
        return jsonify({'error': 'Session name is required'}), 400

    # Players arrive as {name, character} objects (older callers may send
    # plain name strings). Deduplicate names case-insensitively.
    seen = {}
    canonical_players = []
    characters = {}
    for p in players:
        if isinstance(p, dict):
            pname = (p.get('name') or '').strip()
            pchar = (p.get('character') or '').strip()
        else:
            pname = str(p).strip()
            pchar = ''
        if not pname:
            continue
        pl = pname.lower()
        if pl not in seen:
            seen[pl] = True
            canonical_players.append(pname)
            if pchar:
                characters[pname] = pchar

    conn = get_db()
    cur  = conn.execute(
        'INSERT INTO sessions (name, players, characters) VALUES (?, ?, ?)',
        (name, json.dumps(canonical_players), json.dumps(characters))
    )
    sid  = cur.lastrowid
    conn.commit()
    conn.close()
    return jsonify({'id': sid, 'redirect': url_for('session_detail', session_id=sid)})


@app.route('/sessions/<int:session_id>', methods=['PATCH'])
@require_admin
def update_session(session_id):
    data = request.get_json(silent=True) or {}
    conn = get_db()
    sess = conn.execute('SELECT * FROM sessions WHERE id = ?', (session_id,)).fetchone()
    if not sess:
        conn.close()
        return jsonify({'error': 'Session not found'}), 404

    # Rename
    if 'name' in data:
        new_name = data['name'].strip()
        if new_name:
            conn.execute('UPDATE sessions SET name = ? WHERE id = ?', (new_name, session_id))

    # Add a player to session's player list. Tournament group/final
    # rosters are fixed by the draw, a 5th player would have no capture
    # colour and would break the qualifier maths.
    if 'add_player' in data:
        if dict(sess).get('tournament_id'):
            conn.close()
            return jsonify({'error': 'Tournament rosters are fixed. '
                                     'Edit the tournament instead'}), 400
        player = data['add_player'].strip()
        if player:
            existing = json.loads(sess['players'] or '[]')
            existing_lower = {p.lower() for p in existing}
            if player.lower() not in existing_lower:
                existing.append(player)
                conn.execute('UPDATE sessions SET players = ? WHERE id = ?',
                             (json.dumps(existing), session_id))

    conn.commit()
    conn.close()
    return jsonify({'success': True})


@app.route('/sessions/<int:session_id>', methods=['DELETE'])
@require_admin
def delete_session(session_id):
    conn = get_db()
    _delete_session_captures(conn, session_id)
    conn.execute('DELETE FROM sessions WHERE id = ?', (session_id,))
    conn.commit()
    conn.close()
    return jsonify({'success': True})


@app.route('/sessions/<int:session_id>')
@require_admin
def session_detail(session_id):
    conn = get_db()
    sess = conn.execute('SELECT * FROM sessions WHERE id = ?', (session_id,)).fetchone()
    if not sess:
        conn.close()
        return redirect(url_for('index'))

    races_raw = conn.execute(
        "SELECT * FROM races WHERE session_id = ? AND status = 'confirmed' "
        "ORDER BY race_num",
        (session_id,)
    ).fetchall()
    pending_raw = conn.execute(
        "SELECT * FROM races WHERE session_id = ? AND status = 'proposed' "
        "ORDER BY id",
        (session_id,)
    ).fetchall()
    races_display = [_race_display(r) for r in races_raw]
    _annotate_lap_feats(conn, races_display)

    sess_dict    = dict(sess)
    players_list = json.loads(sess_dict.get('players') or '[]')

    # Group/final sessions link back to their tournament page.
    tournament = None
    if sess_dict.get('tournament_id'):
        trow = conn.execute('SELECT id, name FROM tournaments WHERE id = ?',
                            (sess_dict['tournament_id'],)).fetchone()
        if trow:
            tournament = {'id': trow['id'], 'name': trow['name'],
                          'stage': sess_dict.get('stage', ''),
                          'group_label': sess_dict.get('group_label', ''),
                          'switch': sess_dict.get('switch_num') or 0}
    conn.close()

    # Fallback for old sessions: detect players from race results
    if not players_list:
        detected = set()
        for r in races_raw:
            res = json.loads(r['results']) if isinstance(r['results'], str) else r['results']
            for p in res.get('places', {}).values():
                if p and p.strip():
                    detected.add(p.strip())
        players_list = sorted(detected)

    standings = calculate_standings(races_raw, canonical_players=players_list)
    tracks    = get_tracks()

    pending_display = [_race_display(r) for r in pending_raw]
    _decorate_pending(pending_display, players_list)

    # First four players wear their in-game colours around the page.
    player_colors = {name: PLAYER_COLORS[i]
                     for i, name in enumerate(players_list[:4])}

    return render_template('session.html',
                           session=sess_dict,
                           players_list=players_list,
                           races=races_display,
                           pending_races=pending_display,
                           standings=standings,
                           tracks=tracks,
                           tracks_json=json.dumps(tracks),
                           players_json=json.dumps(players_list),
                           player_colors=player_colors,
                           points_legend=points_legend(),
                           fastlap=_fastest_lap(races_display),
                           drunk_curve=_drunk_curve(races_display),
                           watcher=watcher_online(session_id),
                           fanfare_style=get_setting('fanfare_style',
                                                     'takeover'),
                           tournament=tournament,
                           next_race_num=len(races_raw) + 1)


def _decorate_pending(pending_display, players_list):
    """Review cards show the frame the capture was read from, and flag
    any session player the reader did not see on the panel."""
    for rd in pending_display:
        if os.path.exists(capture_image_path(rd['id'])):
            rd['capture_image'] = url_for('capture_image', race_id=rd['id'])
        read_names = {str(n).strip().lower()
                      for n in rd['results'].get('places', {}).values()}
        rd['missing_players'] = [p for p in players_list
                                 if p.strip().lower() not in read_names]


def _fastest_lap(races_display):
    """The single fastest lap across a session's confirmed races, for
    the callout under the standings. None when no laps were timed."""
    best = None
    for rd in races_display:
        for name, laps in (rd.get('lap_times') or {}).items():
            for lap in laps:
                if not isinstance(lap, (int, float)):
                    continue
                if best is None or lap < best[0]:
                    best = (lap, name, rd['track_name'])
    if best is None:
        return None
    return {'player': best[1], 'track': best[2], 'time': _fmt_secs(best[0])}


@app.route('/sessions/<int:session_id>/state')
@require_admin
def session_state(session_id):
    """Cheap poll target for the live session page: which races exist
    and in which status. The page refetches the full data when this
    changes."""
    conn = get_db()
    rows = conn.execute(
        'SELECT id, status FROM races WHERE session_id = ? ORDER BY id',
        (session_id,)
    ).fetchall()
    conn.close()
    return jsonify({
        'pending':   [r['id'] for r in rows if r['status'] == 'proposed'],
        'confirmed': [r['id'] for r in rows if r['status'] == 'confirmed'],
        'watcher':   watcher_online(session_id),
    })


@app.route('/sessions/<int:session_id>/data')
@require_admin
def session_data(session_id):
    """Everything the session page needs to redraw its lists without a
    reload: display-ready races and pending races, standings, and the
    fastest-lap callout."""
    conn = get_db()
    sess = conn.execute('SELECT * FROM sessions WHERE id = ?', (session_id,)).fetchone()
    if not sess:
        conn.close()
        return jsonify({'error': 'Session not found'}), 404
    races_raw = conn.execute(
        "SELECT * FROM races WHERE session_id = ? AND status = 'confirmed' "
        "ORDER BY race_num",
        (session_id,)
    ).fetchall()
    pending_raw = conn.execute(
        "SELECT * FROM races WHERE session_id = ? AND status = 'proposed' "
        "ORDER BY id",
        (session_id,)
    ).fetchall()
    races_display = [_race_display(r) for r in races_raw]
    _annotate_lap_feats(conn, races_display)
    conn.close()

    players_list = json.loads(dict(sess).get('players') or '[]')
    standings    = calculate_standings(races_raw, canonical_players=players_list)

    pending_display = [_race_display(r) for r in pending_raw]
    _decorate_pending(pending_display, players_list)

    player_colors = {name: PLAYER_COLORS[i]
                     for i, name in enumerate(players_list[:4])}

    return jsonify({
        'races':         races_display,
        'pending':       pending_display,
        'standings':     _standings_json(standings),
        'players':       players_list,
        'player_colors': player_colors,
        'fastlap':       _fastest_lap(races_display),
        'drunk_curve':   _drunk_curve(races_display),
        'fanfare_style': get_setting('fanfare_style', 'takeover'),
        'next_race_num': len(races_raw) + 1,
    })


@app.route('/sessions/<int:session_id>/races', methods=['POST'])
@require_admin
def add_race(session_id):
    data       = request.get_json(silent=True) or {}
    track_name = data.get('track_name', '').strip()
    track_slug = data.get('track_slug', '').strip()
    results    = data.get('results', {})

    if not track_name:
        return jsonify({'error': 'Track name is required'}), 400

    conn     = get_db()
    max_row  = conn.execute(
        "SELECT COALESCE(MAX(race_num),0) as m FROM races "
        "WHERE session_id = ? AND status = 'confirmed'",
        (session_id,)
    ).fetchone()
    next_num = max_row['m'] + 1

    conn.execute(
        'INSERT INTO races (session_id, race_num, track_name, track_slug, results) VALUES (?,?,?,?,?)',
        (session_id, next_num, track_name, track_slug, json.dumps(results))
    )

    # Auto-add new players to session's player list
    sess = conn.execute('SELECT players FROM sessions WHERE id = ?', (session_id,)).fetchone()
    existing_players = json.loads(sess['players'] or '[]')
    existing_lower   = {p.lower() for p in existing_players}
    changed = False
    for p in results.get('places', {}).values():
        if p and p.strip() and p.strip().lower() not in existing_lower:
            existing_players.append(p.strip())
            existing_lower.add(p.strip().lower())
            changed = True
    if changed:
        conn.execute('UPDATE sessions SET players = ? WHERE id = ?',
                     (json.dumps(existing_players), session_id))

    conn.commit()

    races_raw = conn.execute(
        "SELECT results FROM races WHERE session_id = ? "
        "AND status = 'confirmed' ORDER BY race_num",
        (session_id,)
    ).fetchall()
    standings = calculate_standings(races_raw, canonical_players=existing_players)
    conn.close()

    return jsonify({
        'success':   True,
        'race_num':  next_num,
        'standings': _standings_json(standings),
        'players':   existing_players,
    })


@app.route('/sessions/<int:session_id>/races/<int:race_id>', methods=['DELETE'])
@require_admin
def delete_race(session_id, race_id):
    for path in (capture_image_path(race_id), track_hint_path(race_id)):
        try:
            os.remove(path)
        except OSError:
            pass  # manual race, or the file was never sent
    conn = get_db()
    conn.execute('DELETE FROM races WHERE id = ? AND session_id = ?', (race_id, session_id))

    remaining = conn.execute(
        "SELECT id FROM races WHERE session_id = ? AND status = 'confirmed' "
        "ORDER BY race_num",
        (session_id,)
    ).fetchall()
    for i, row in enumerate(remaining, 1):
        conn.execute('UPDATE races SET race_num = ? WHERE id = ?', (i, row['id']))

    conn.commit()

    races_raw    = conn.execute(
        "SELECT * FROM races WHERE session_id = ? AND status = 'confirmed' "
        "ORDER BY race_num", (session_id,)
    ).fetchall()
    sess         = conn.execute('SELECT players FROM sessions WHERE id = ?', (session_id,)).fetchone()
    players_list = json.loads(sess['players'] or '[]') if sess else []
    standings    = calculate_standings(races_raw, canonical_players=players_list)

    races_out = [_race_display(r) for r in races_raw]

    conn.close()
    return jsonify({
        'success':   True,
        'standings': _standings_json(standings),
        'races':     races_out,
    })


# ── Tournament routes ─────────────────────────────────────────
def _switch_counts(data, switches, capture):
    """Read {switches, capture_switches} from a request body, falling
    back to the given current values. Returns (switches, capture) or
    raises ValueError with the message to show."""
    try:
        if 'switches' in data:
            switches = int(data['switches'])
        if 'capture_switches' in data:
            capture = int(data['capture_switches'])
    except (TypeError, ValueError):
        raise ValueError('Switch counts must be numbers')
    if not 1 <= switches <= planner.MAX_SWITCHES:
        raise ValueError(f'Switches must be 1-{planner.MAX_SWITCHES}')
    if not 0 <= capture <= switches:
        raise ValueError('Capture cannot exceed the number of Switches')
    return switches, capture


@app.route('/api/plan')
@require_admin
def plan_preview():
    """The planner's answer for a head count and a Switch count, for
    the new-tournament modal: ?players=13&switches=2&capture=1&races=3."""
    try:
        plan = planner.plan_tournament(
            int(request.args.get('players', 0)),
            switches=int(request.args.get('switches', 1)),
            capture=int(request.args.get('capture', 0)),
            races_per_heat=int(request.args.get('races', 3)))
    except planner.PlanError as exc:
        return jsonify({'error': str(exc)}), 400
    except (TypeError, ValueError):
        return jsonify({'error': 'Counts must be numbers'}), 400
    return jsonify(plan)


@app.route('/tournaments', methods=['POST'])
@require_admin
def create_tournament():
    """Create a tournament and one session per group. Body:
    {name, races_per_heat, switches, capture_switches,
    groups: [[{name, character}, ...], ...]}, player order inside a
    group is the P1-P4 controller order on that group's Switch,
    exactly as at session creation. A single group means final-only
    (3-4 players): no group stage, the one session is the Grand Final
    and the tournament starts in the final stage. Groups are seated on
    Switches by the planner, in waves when there are more groups than
    Switches."""
    data      = request.get_json(silent=True) or {}
    name      = (data.get('name') or '').strip()
    groups_in = data.get('groups') or []
    try:
        races_per_heat = int(data.get('races_per_heat', 3))
    except (TypeError, ValueError):
        races_per_heat = 0

    if not name:
        return jsonify({'error': 'Tournament name is required'}), 400
    if not 2 <= races_per_heat <= 6:
        return jsonify({'error': 'Races per heat must be 2-6'}), 400
    if not 1 <= len(groups_in) <= planner.MAX_GROUPS:
        return jsonify({'error': 'A tournament needs '
                                 f'1-{planner.MAX_GROUPS} groups'}), 400
    try:
        switches, capture = _switch_counts(data, 2, 1)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400

    seen   = set()
    groups = []
    total  = 0
    for players_in in groups_in:
        canonical  = []
        characters = {}
        for p in players_in or []:
            if isinstance(p, dict):
                pname = (p.get('name') or '').strip()
                pchar = (p.get('character') or '').strip()
            else:
                pname = str(p).strip()
                pchar = ''
            if not pname:
                continue
            pl = pname.lower()
            if pl in seen:
                return jsonify({'error': f'Duplicate player: {pname}'}), 400
            seen.add(pl)
            canonical.append(pname)
            if pchar:
                characters[pname] = pchar
        if not 2 <= len(canonical) <= 4:
            return jsonify({'error': 'Each group needs 2-4 players'}), 400
        total += len(canonical)
        groups.append((canonical, characters))
    if not planner.MIN_PLAYERS <= total <= planner.MAX_PLAYERS:
        return jsonify({'error': 'A tournament needs '
                                 f'{planner.MIN_PLAYERS}-'
                                 f'{planner.MAX_PLAYERS} players'}), 400

    final_only = len(groups) == 1
    conn = get_db()
    cur  = conn.execute(
        'INSERT INTO tournaments (name, races_per_heat, status, switches,'
        ' capture_switches) VALUES (?, ?, ?, ?, ?)',
        (name, races_per_heat, 'final' if final_only else 'group',
         switches, capture))
    tid = cur.lastrowid
    if final_only:
        players, characters = groups[0]
        conn.execute(
            'INSERT INTO sessions (name, players, characters, tournament_id,'
            ' stage, group_label, switch_num, play_order)'
            ' VALUES (?,?,?,?,?,?,?,?)',
            (f'{name} - GRAND FINAL', json.dumps(players),
             json.dumps(characters), tid, 'final', '', 1, 1))
    else:
        seating = planner.assign_switches(len(groups), switches)
        for i, (players, characters) in enumerate(groups):
            label = chr(ord('A') + i)
            switch, order = seating[i]
            conn.execute(
                'INSERT INTO sessions (name, players, characters,'
                ' tournament_id, stage, group_label, switch_num,'
                ' play_order) VALUES (?,?,?,?,?,?,?,?)',
                (f'{name} - Group {label}', json.dumps(players),
                 json.dumps(characters), tid, 'group', label,
                 switch, order))
    conn.commit()
    conn.close()
    return jsonify({'id': tid,
                    'redirect': url_for('tournament_detail',
                                        tournament_id=tid)})


@app.route('/tournaments/<int:tournament_id>', methods=['PATCH'])
@require_admin
def update_tournament(tournament_id):
    """Edit a tournament after creation: rename it (child session names
    follow), change races_per_heat, change how many Switches (and
    capture sticks) are in play, or fix player-name typos. A rename
    propagates everywhere the name is stored, rosters, characters,
    recorded race results, lap/total times, and the champion. Group
    membership and seat order stay fixed (that is the draw)."""
    data = request.get_json(silent=True) or {}
    conn = get_db()
    trow = conn.execute('SELECT * FROM tournaments WHERE id = ?',
                        (tournament_id,)).fetchone()
    if not trow:
        conn.close()
        return jsonify({'error': 'Tournament not found'}), 404
    children = _tournament_children(conn, tournament_id)

    new_name = trow['name']
    if 'name' in data:
        new_name = (data.get('name') or '').strip()
        if not new_name:
            conn.close()
            return jsonify({'error': 'Tournament name is required'}), 400

    rph = trow['races_per_heat']
    if 'races_per_heat' in data:
        try:
            rph = int(data['races_per_heat'])
        except (TypeError, ValueError):
            rph = 0
        if not 2 <= rph <= 6:
            conn.close()
            return jsonify({'error': 'Races per heat must be 2-6'}), 400

    try:
        switches, capture = _switch_counts(
            data, trow['switches'], trow['capture_switches'])
    except ValueError as exc:
        conn.close()
        return jsonify({'error': str(exc)}), 400

    # Current roster across every child session: lowercase -> display.
    display = {}
    for c in children:
        for p in json.loads(c['players'] or '[]'):
            display.setdefault(p.lower(), p)

    mapping = {}   # lowercase old name -> new display name
    for r in data.get('renames') or []:
        frm = (r.get('from') or '').strip()
        to  = (r.get('to') or '').strip()
        if not frm or not to or frm == to:
            continue
        if frm.lower() not in display:
            conn.close()
            return jsonify({'error': f'{frm} is not in this tournament'}), 400
        mapping[frm.lower()] = to

    # The renamed roster must stay unique (case-insensitively). Applied
    # as one pass over the original names, so swapping two names works.
    final_set = set()
    for low, disp in display.items():
        out = mapping.get(low, disp).lower()
        if out in final_set:
            conn.close()
            return jsonify({'error': 'Duplicate player name: '
                                     f'{mapping.get(low, disp)}'}), 400
        final_set.add(out)

    def rn(name):
        return mapping.get(str(name).strip().lower(), name)

    for c in children:
        players = [rn(p) for p in json.loads(c['players'] or '[]')]
        chars   = {rn(k): v
                   for k, v in json.loads(c['characters'] or '{}').items()}
        sess_name = (f'{new_name} - GRAND FINAL' if c['stage'] == 'final'
                     else f"{new_name} - Group {c['group_label']}")
        conn.execute(
            'UPDATE sessions SET name = ?, players = ?, characters = ? '
            'WHERE id = ?',
            (sess_name, json.dumps(players), json.dumps(chars), c['id']))
        if not mapping:
            continue
        for race in conn.execute(
                'SELECT id, results, lap_times, total_times FROM races '
                'WHERE session_id = ?', (c['id'],)).fetchall():
            res = json.loads(race['results'] or '{}')
            res['places']    = {k: rn(v) for k, v
                                in (res.get('places') or {}).items()}
            res['dqs']       = [rn(x) for x in (res.get('dqs') or [])]
            res['penalties'] = {rn(k): v for k, v
                                in (res.get('penalties') or {}).items()}
            updates = {'results': json.dumps(res)}
            for col in ('lap_times', 'total_times'):
                raw = race[col]
                if raw:
                    try:
                        d = json.loads(raw)
                    except (ValueError, TypeError):
                        continue
                    if isinstance(d, dict):
                        updates[col] = json.dumps({rn(k): v
                                                   for k, v in d.items()})
            conn.execute(
                'UPDATE races SET ' +
                ', '.join(f'{col} = ?' for col in updates) +
                ' WHERE id = ?',
                (*updates.values(), race['id']))

    champion = rn(trow['champion']) if trow['champion'] else ''
    conn.execute(
        'UPDATE tournaments SET name = ?, races_per_heat = ?, champion = ?, '
        'switches = ?, capture_switches = ? WHERE id = ?',
        (new_name, rph, champion, switches, capture, tournament_id))
    # A Switch that went home takes its heats with it: each one joins
    # the back of the shortest remaining queue.
    for c in children:
        if c['switch_num'] > switches:
            _seat_heat(conn, tournament_id, c['id'],
                       _quietest_switch(conn, tournament_id, switches))
    conn.commit()
    conn.close()
    return jsonify({'success': True})


def _seat_heat(conn, tournament_id, session_id, switch):
    """Move a heat to the back of a Switch's queue."""
    last = conn.execute(
        'SELECT COALESCE(MAX(play_order), 0) AS m FROM sessions '
        'WHERE tournament_id = ? AND switch_num = ? AND id != ?',
        (tournament_id, switch, session_id)).fetchone()['m']
    conn.execute('UPDATE sessions SET switch_num = ?, play_order = ? '
                 'WHERE id = ?', (switch, last + 1, session_id))


def _quietest_switch(conn, tournament_id, switches):
    """The Switch (1..switches) with the fewest heats queued on it."""
    load = {n: 0 for n in range(1, switches + 1)}
    for row in conn.execute(
            'SELECT switch_num FROM sessions WHERE tournament_id = ?',
            (tournament_id,)).fetchall():
        if row['switch_num'] in load:
            load[row['switch_num']] += 1
    return min(load, key=lambda n: (load[n], n))


@app.route('/tournaments/<int:tournament_id>/heats/<int:session_id>/switch',
           methods=['POST'])
@require_admin
def tournament_move_heat(tournament_id, session_id):
    """Move a heat (a group or the final) to another Switch: body
    {switch}. It joins the back of that Switch's queue, so moving a
    waiting heat onto a free Switch makes it the one playing there."""
    data = request.get_json(silent=True) or {}
    conn = get_db()
    trow = conn.execute('SELECT switches FROM tournaments WHERE id = ?',
                        (tournament_id,)).fetchone()
    sess = conn.execute(
        'SELECT id, switch_num FROM sessions WHERE id = ? '
        'AND tournament_id = ?', (session_id, tournament_id)).fetchone()
    if not trow or not sess:
        conn.close()
        return jsonify({'error': 'Heat not found'}), 404
    try:
        switch = int(data.get('switch'))
    except (TypeError, ValueError):
        switch = 0
    if not 1 <= switch <= trow['switches']:
        conn.close()
        return jsonify({'error': 'This tournament has Switches '
                                 f"1-{trow['switches']}"}), 400
    if switch != sess['switch_num']:
        _seat_heat(conn, tournament_id, session_id, switch)
        conn.commit()
    conn.close()
    return jsonify({'success': True})


@app.route('/tournaments/<int:tournament_id>')
@require_auth
def tournament_detail(tournament_id):
    # Viewers get the page read-only: the admin controls are hidden by
    # role (body.role-viewer in CSS) and every mutating route below
    # keeps its admin guard.
    conn = get_db()
    trow = conn.execute('SELECT * FROM tournaments WHERE id = ?',
                        (tournament_id,)).fetchone()
    if not trow:
        conn.close()
        return redirect(url_for('index'))
    overview = _tournament_overview(conn, trow)
    conn.close()
    return render_template('tournament.html', tournament=overview)


@app.route('/tournaments/<int:tournament_id>/state')
@require_auth
def tournament_state(tournament_id):
    """Cheap poll target for the tournament page, mirroring
    session_state across every child session. The page refetches the
    full overview when any of this changes."""
    conn = get_db()
    trow = conn.execute(
        'SELECT status, switches, capture_switches, races_per_heat '
        'FROM tournaments WHERE id = ?', (tournament_id,)).fetchone()
    if not trow:
        conn.close()
        return jsonify({'error': 'Tournament not found'}), 404
    sessions = {}
    for child in conn.execute(
            'SELECT id, switch_num, play_order FROM sessions '
            'WHERE tournament_id = ?', (tournament_id,)).fetchall():
        sid  = child['id']
        rows = conn.execute(
            'SELECT id, status FROM races WHERE session_id = ? ORDER BY id',
            (sid,)).fetchall()
        sessions[sid] = {
            'pending':   [r['id'] for r in rows if r['status'] == 'proposed'],
            'confirmed': [r['id'] for r in rows if r['status'] == 'confirmed'],
            'watcher':   watcher_online(sid),
            'switch':    child['switch_num'],
            'order':     child['play_order'],
        }
    conn.close()
    return jsonify({'status': trow['status'], 'sessions': sessions,
                    'setup': [trow['switches'], trow['capture_switches'],
                              trow['races_per_heat']]})


@app.route('/tournaments/<int:tournament_id>/data')
@require_auth
def tournament_data(tournament_id):
    conn = get_db()
    trow = conn.execute('SELECT * FROM tournaments WHERE id = ?',
                        (tournament_id,)).fetchone()
    if not trow:
        conn.close()
        return jsonify({'error': 'Tournament not found'}), 404
    overview = _tournament_overview(conn, trow)
    conn.close()
    return jsonify(overview)


@app.route('/tournaments/<int:tournament_id>/advance', methods=['POST'])
@require_admin
def tournament_advance(tournament_id):
    """Create the Grand Final session. Body {players: [names]} in P1-P4
    controller order; the client pre-fills the computed qualifiers and
    the admin may swap in any group-stage player (that is the tiebreak
    for a points+wins tie at the cut line)."""
    data  = request.get_json(silent=True) or {}
    picks = [str(p).strip() for p in (data.get('players') or [])
             if str(p).strip()]
    conn = get_db()
    trow = conn.execute('SELECT * FROM tournaments WHERE id = ?',
                        (tournament_id,)).fetchone()
    if not trow:
        conn.close()
        return jsonify({'error': 'Tournament not found'}), 404
    if trow['status'] != 'group':
        conn.close()
        return jsonify({'error': 'Tournament is not in the group stage'}), 400

    roster = {}   # lowercase name -> (canonical name, character)
    for sess in _tournament_children(conn, tournament_id):
        if sess['stage'] != 'group':
            continue
        chars = json.loads(sess['characters'] or '{}')
        for p in json.loads(sess['players'] or '[]'):
            roster[p.lower()] = (p, chars.get(p, ''))

    finalists  = []
    characters = {}
    for pick in picks:
        entry = roster.get(pick.lower())
        if not entry:
            conn.close()
            return jsonify({'error': f'{pick} is not in this tournament'}), 400
        if entry[0] in finalists:
            conn.close()
            return jsonify({'error': f'Duplicate finalist: {entry[0]}'}), 400
        finalists.append(entry[0])
        if entry[1]:
            characters[entry[0]] = entry[1]
    if not 2 <= len(finalists) <= 4:
        conn.close()
        return jsonify({'error': 'The final needs 2-4 players'}), 400

    conn.execute(
        'INSERT INTO sessions (name, players, characters, tournament_id,'
        ' stage, group_label, switch_num, play_order)'
        ' VALUES (?,?,?,?,?,?,?,?)',
        (f"{trow['name']} - GRAND FINAL", json.dumps(finalists),
         json.dumps(characters), tournament_id, 'final', '', 1, 1))
    conn.execute("UPDATE tournaments SET status = 'final' WHERE id = ?",
                 (tournament_id,))
    conn.commit()
    conn.close()
    return jsonify({'success': True})


@app.route('/tournaments/<int:tournament_id>/complete', methods=['POST'])
@require_admin
def tournament_complete(tournament_id):
    """Crown the champion: the final's standings leader, or an explicit
    {champion} override naming one of the finalists."""
    data = request.get_json(silent=True) or {}
    conn = get_db()
    trow = conn.execute('SELECT * FROM tournaments WHERE id = ?',
                        (tournament_id,)).fetchone()
    if not trow:
        conn.close()
        return jsonify({'error': 'Tournament not found'}), 404
    if trow['status'] != 'final':
        conn.close()
        return jsonify({'error': 'There is no grand final to complete'}), 400
    final = conn.execute(
        "SELECT * FROM sessions WHERE tournament_id = ? AND stage = 'final'",
        (tournament_id,)).fetchone()
    if not final:
        conn.close()
        return jsonify({'error': 'There is no grand final to complete'}), 400
    races = conn.execute(
        "SELECT * FROM races WHERE session_id = ? AND status = 'confirmed'",
        (final['id'],)).fetchall()
    if not races:
        conn.close()
        return jsonify({'error': 'The final has no confirmed races yet'}), 400

    players  = json.loads(final['players'] or '[]')
    override = (data.get('champion') or '').strip()
    if override:
        champion = next((p for p in players
                         if p.lower() == override.lower()), None)
        if not champion:
            conn.close()
            return jsonify({'error': f'{override} is not a finalist'}), 400
    else:
        standings = calculate_standings(races, canonical_players=players)
        if not standings:
            conn.close()
            return jsonify({'error': 'No readable results in the final '
                                     'yet. Check its races'}), 400
        champion = standings[0][0]

    conn.execute(
        "UPDATE tournaments SET status = 'complete', champion = ? "
        'WHERE id = ?', (champion, tournament_id))
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'champion': champion})


@app.route('/tournaments/<int:tournament_id>/uncrown', methods=['POST'])
@require_admin
def tournament_uncrown(tournament_id):
    """Undo a mistaken crowning: back to the final stage with the
    champion cleared. The final session and its races are untouched."""
    conn = get_db()
    trow = conn.execute('SELECT status FROM tournaments WHERE id = ?',
                        (tournament_id,)).fetchone()
    if not trow:
        conn.close()
        return jsonify({'error': 'Tournament not found'}), 404
    if trow['status'] != 'complete':
        conn.close()
        return jsonify({'error': 'No champion to undo'}), 400
    conn.execute(
        "UPDATE tournaments SET status = 'final', champion = '' "
        'WHERE id = ?', (tournament_id,))
    conn.commit()
    conn.close()
    return jsonify({'success': True})


@app.route('/tournaments/<int:tournament_id>/final', methods=['DELETE'])
@require_admin
def tournament_reopen_groups(tournament_id):
    """Escape hatch for a mistaken advance (or group races changed after
    it): delete the final session and its races, back to the group
    stage."""
    conn = get_db()
    trow = conn.execute('SELECT id FROM tournaments WHERE id = ?',
                        (tournament_id,)).fetchone()
    if not trow:
        conn.close()
        return jsonify({'error': 'Tournament not found'}), 404
    has_groups = conn.execute(
        "SELECT 1 FROM sessions WHERE tournament_id = ? AND stage = 'group' "
        'LIMIT 1', (tournament_id,)).fetchone()
    if not has_groups:
        conn.close()
        return jsonify({'error': 'This tournament has no group stage'}), 400
    final = conn.execute(
        "SELECT id FROM sessions WHERE tournament_id = ? AND stage = 'final'",
        (tournament_id,)).fetchone()
    if final:
        _delete_session_captures(conn, final['id'])
        conn.execute('DELETE FROM sessions WHERE id = ?', (final['id'],))
    conn.execute(
        "UPDATE tournaments SET status = 'group', champion = '' "
        'WHERE id = ?', (tournament_id,))
    conn.commit()
    conn.close()
    return jsonify({'success': True})


@app.route('/tournaments/<int:tournament_id>', methods=['DELETE'])
@require_admin
def delete_tournament(tournament_id):
    conn = get_db()
    for child in conn.execute(
            'SELECT id FROM sessions WHERE tournament_id = ?',
            (tournament_id,)).fetchall():
        _delete_session_captures(conn, child['id'])
        conn.execute('DELETE FROM sessions WHERE id = ?', (child['id'],))
    conn.execute('DELETE FROM tournaments WHERE id = ?', (tournament_id,))
    conn.commit()
    conn.close()
    return jsonify({'success': True})


# ── Capture settings (admin UI) ───────────────────────────────
@app.route('/api/settings/capture-token', methods=['GET'])
@require_admin
def capture_token_info():
    """The capture token and where to point the capture host, for the
    admin settings modal."""
    return jsonify({
        'token': get_capture_token(),
        'env_override': bool(CAPTURE_TOKEN_ENV),
        'base_url': request.host_url.rstrip('/'),
        'auto_confirm': get_setting('auto_confirm', '0') == '1',
        'fanfare_style': get_setting('fanfare_style', 'takeover'),
    })


@app.route('/api/settings/auto-confirm', methods=['POST'])
@require_admin
def set_auto_confirm():
    """Toggle auto-confirm: captured races that read every session
    player commit straight into the standings; incomplete reads still
    wait for review."""
    data = request.get_json(silent=True) or {}
    enabled = bool(data.get('enabled'))
    set_setting('auto_confirm', '1' if enabled else '0')
    return jsonify({'success': True, 'auto_confirm': enabled})


@app.route('/api/settings/fanfare-style', methods=['POST'])
@require_admin
def set_fanfare_style():
    """How the session page celebrates a new course record: a
    full-screen takeover or a big banner."""
    data = request.get_json(silent=True) or {}
    style = data.get('style', '')
    if style not in ('takeover', 'banner'):
        return jsonify({'error': 'Unknown celebration style'}), 400
    set_setting('fanfare_style', style)
    return jsonify({'success': True, 'fanfare_style': style})


@app.route('/api/settings/capture-token/regenerate', methods=['POST'])
@require_admin
def capture_token_regenerate():
    """Replace the stored capture token. The old token stops working
    immediately; the capture host's config must be updated to match."""
    if CAPTURE_TOKEN_ENV:
        return jsonify({'error': 'The token is set by the CAPTURE_TOKEN '
                                 'environment variable. Change it there '
                                 'instead.'}), 400
    token = secrets.token_hex(16)
    conn = get_db()
    conn.execute(
        "UPDATE settings SET value = ? WHERE key = 'capture_token'", (token,))
    conn.commit()
    conn.close()
    return jsonify({'token': token})


# ── Capture host API ──────────────────────────────────────────
@app.route('/api/capture/track-templates', methods=['GET'])
@require_capture_token
def capture_track_templates():
    """The learned track-name templates, for the capture host to match
    map tooltips against: {slug: {name, png_b64}}."""
    name_map = {}
    for game in get_tracks():
        for t in game.get('tracks', []):
            name_map[t['slug']] = t['name']
    templates = {}
    if os.path.isdir(TRACK_TEMPLATES_DIR):
        for fn in sorted(os.listdir(TRACK_TEMPLATES_DIR)):
            if not fn.endswith('.png'):
                continue
            slug = fn[:-4].split('__', 1)[0]   # variants: slug__2.png
            try:
                with open(os.path.join(TRACK_TEMPLATES_DIR, fn), 'rb') as f:
                    png_b64 = base64.b64encode(f.read()).decode('ascii')
            except OSError:
                continue
            entry = templates.setdefault(slug, {
                'name': name_map.get(slug, slug.replace('_', ' ').title()),
                'masks_b64': [],
            })
            entry['masks_b64'].append(png_b64)
    return jsonify({'templates': templates})


def _switch_targets(conn, trow, current=None):
    """For each Switch of a tournament, the heat its watcher should be
    capturing right now (planner.capture_target), shaped like a
    /api/capture/sessions entry so the watcher treats it as one:
    {switch: session-dict or None}."""
    target   = trow['races_per_heat']
    children = _tournament_children(conn, trow['id'])
    rows     = {s['id']: s for s in children}
    blocks   = [_tournament_session_block(conn, s, target) for s in children]
    groups   = [b for b in blocks if rows[b['session_id']]['stage'] == 'group']
    finals   = [b for b in blocks if rows[b['session_id']]['stage'] == 'final']
    out = {}
    for switch in range(1, trow['switches'] + 1):
        heat = planner.capture_target(
            trow['status'], groups, finals[0] if finals else None, switch,
            current=current)
        if heat is None:
            out[switch] = None
            continue
        sess    = rows[heat['session_id']]
        players = heat['players']
        out[switch] = {
            'id': sess['id'], 'name': sess['name'],
            'title': ('GRAND FINAL' if sess['stage'] == 'final'
                      else f"GROUP {sess['group_label']}"),
            'players': players,
            'player_numbers': {name: i for i, name in enumerate(players, 1)},
            'characters': json.loads(sess['characters'] or '{}'),
            'race_count': heat['race_count'],
            'pending_count': heat['pending_count'],
            'races_target': heat['races_target'],
        }
    return out


@app.route('/api/capture/targets', methods=['GET'])
@require_capture_token
def capture_targets():
    """Tournaments a watcher can follow, with what each Switch should
    be capturing right now. A watcher that follows a Switch re-points
    itself as the run sheet moves on, instead of being restarted for
    every heat."""
    conn = get_db()
    tournaments = []
    for trow in conn.execute(
            "SELECT * FROM tournaments WHERE status != 'complete' "
            'ORDER BY created_at DESC, id DESC').fetchall():
        targets = _switch_targets(conn, trow)
        tournaments.append({
            'id': trow['id'], 'name': trow['name'], 'status': trow['status'],
            'switches': [{'switch': n,
                          'capture': n <= trow['capture_switches'],
                          'target': targets[n]}
                         for n in sorted(targets)],
        })
    conn.close()
    return jsonify({'tournaments': tournaments})


@app.route('/api/capture/sessions', methods=['GET'])
@require_capture_token
def capture_sessions():
    """List sessions so the capture host can pick one. Each carries its
    players, the {player: number} map used to match captures by bar
    colour (player order = in-game P1-P4), and the legacy character map
    used by the cloud reader backends."""
    conn = get_db()
    rows = conn.execute(
        'SELECT id, name, players, characters, created_at FROM sessions '
        'ORDER BY created_at DESC'
    ).fetchall()
    conn.close()
    sessions = []
    for r in rows:
        players = json.loads(r['players'] or '[]')
        sessions.append({
            'id': r['id'], 'name': r['name'],
            'players': players,
            'player_numbers': {name: i for i, name in enumerate(players, 1)},
            'characters': json.loads(r['characters'] or '{}'),
            'created_at': r['created_at'],
        })
    return jsonify({'sessions': sessions})


@app.route('/api/capture/heartbeat', methods=['POST'])
@require_capture_token
def capture_heartbeat():
    """Presence beacon from the capture host. Fresh beats light up the
    'capture live' badge on the session page.

    A watcher following a Switch sends {tournament_id, switch} (plus
    the session_id it is currently posting to, if any) and gets back
    the heat that Switch should be capturing: {status, target}."""
    data = request.get_json(silent=True) or {}
    session_id = data.get('session_id')
    if data.get('tournament_id'):
        try:
            tournament_id = int(data['tournament_id'])
            switch        = int(data.get('switch') or 0)
            current       = int(session_id) if session_id else None
        except (TypeError, ValueError):
            return jsonify({'error': 'ids must be numbers'}), 400
        conn = get_db()
        trow = conn.execute('SELECT * FROM tournaments WHERE id = ?',
                            (tournament_id,)).fetchone()
        if not trow:
            conn.close()
            return jsonify({'error': 'Tournament not found'}), 404
        if not 1 <= switch <= trow['switches']:
            conn.close()
            return jsonify({'error': 'This tournament has Switches '
                                     f"1-{trow['switches']}"}), 400
        target = _switch_targets(conn, trow, current=current)[switch]
        conn.close()
        # The badge belongs to the heat the watcher is actually on; it
        # catches up to a new target between races.
        seen = current or (target['id'] if target else None)
        if seen:
            _watcher_seen[seen] = time.time()
        return jsonify({'success': True, 'status': trow['status'],
                        'target': target})
    if not session_id:
        return jsonify({'error': 'session_id is required'}), 400
    try:
        _watcher_seen[int(session_id)] = time.time()
    except (TypeError, ValueError):
        return jsonify({'error': 'session_id must be a number'}), 400
    return jsonify({'success': True})


@app.route('/api/capture/race', methods=['POST'])
@require_capture_token
def capture_race():
    """Receive an auto-captured race. It lands as 'proposed' for admin
    review, or straight as 'confirmed' when the auto-confirm setting is
    on and every session player was read (a race with someone missing
    always waits for review)."""
    data        = request.get_json(silent=True) or {}
    session_id  = data.get('session_id')
    results     = data.get('results', {})
    total_times = data.get('total_times', {})
    lap_times   = data.get('lap_times', {})
    track_name  = (data.get('track_name') or '').strip()
    track_slug  = (data.get('track_slug') or '').strip()
    frame_jpeg  = data.get('frame_jpeg') or ''
    track_hint  = data.get('track_hint') or ''

    if not session_id:
        return jsonify({'error': 'session_id is required'}), 400
    if not isinstance(results, dict) or not results.get('places'):
        return jsonify({'error': 'results.places is required'}), 400

    conn = get_db()
    sess = conn.execute('SELECT id, players FROM sessions WHERE id = ?',
                        (session_id,)).fetchone()
    if not sess:
        conn.close()
        return jsonify({'error': 'Session not found'}), 404

    # Session players the capture did not see (case-insensitive).
    read_names = {str(n).strip().lower()
                  for n in results.get('places', {}).values()}
    missing = [p for p in json.loads(sess['players'] or '[]')
               if p.strip().lower() not in read_names]

    auto_confirm = get_setting('auto_confirm', '0') == '1'
    # A race whose track name was seen but not recognised waits for
    # review even under auto-confirm: picking the track once teaches
    # the template, and every later race on it commits untouched.
    unknown_track = bool(track_hint) and not track_slug
    # The watcher marks derived results (finish order reconstructed
    # from lap timing rather than read off a panel) as needing review.
    needs_review = bool(data.get('needs_review'))
    status, race_num = 'proposed', 0
    if auto_confirm and not missing and not unknown_track and not needs_review:
        max_row = conn.execute(
            "SELECT COALESCE(MAX(race_num),0) as m FROM races "
            "WHERE session_id = ? AND status = 'confirmed'",
            (session_id,)).fetchone()
        status, race_num = 'confirmed', max_row['m'] + 1

    cur = conn.execute(
        'INSERT INTO races (session_id, race_num, track_name, track_slug, '
        'results, status, captured, total_times, captured_at, lap_times) '
        'VALUES (?,?,?,?,?,?,?,?,?,?)',
        (session_id, race_num, track_name or 'Unknown Track', track_slug,
         json.dumps(results), status, 1, json.dumps(total_times),
         datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
         json.dumps(lap_times))
    )
    race_id = cur.lastrowid
    conn.commit()
    conn.close()

    # The frame the reader saw, shown on the review card. Best effort.
    if frame_jpeg:
        try:
            os.makedirs(CAPTURES_DIR, exist_ok=True)
            with open(capture_image_path(race_id), 'wb') as f:
                f.write(base64.b64decode(frame_jpeg))
        except (OSError, ValueError):
            pass

    # The map-tooltip crop for this race. Kept so confirming the race
    # can teach the track's name; if the watcher already identified the
    # track, its template exists and this is just kept for reference.
    if track_hint:
        try:
            os.makedirs(CAPTURES_DIR, exist_ok=True)
            with open(track_hint_path(race_id), 'wb') as f:
                f.write(base64.b64decode(track_hint))
        except (OSError, ValueError):
            pass

    return jsonify({'success': True, 'race_id': race_id,
                    'status': status, 'missing_players': missing})


@app.route('/sessions/<int:session_id>/races/<int:race_id>/reopen', methods=['POST'])
@require_admin
def reopen_race(session_id, race_id):
    """Flip a confirmed captured race back to proposed so the review
    flow can fix it, the escape hatch for auto-confirmed races. The
    race keeps its number and returns to the standings on re-confirm."""
    conn = get_db()
    race = conn.execute(
        'SELECT * FROM races WHERE id = ? AND session_id = ?',
        (race_id, session_id)).fetchone()
    if not race:
        conn.close()
        return jsonify({'error': 'Race not found'}), 404
    if not race['captured'] or race['status'] != 'confirmed':
        conn.close()
        return jsonify({'error': 'Only confirmed captured races reopen'}), 400
    conn.execute("UPDATE races SET status = 'proposed' WHERE id = ?",
                 (race_id,))
    conn.commit()
    conn.close()
    return jsonify({'success': True})


@app.route('/captures/<int:race_id>.jpg')
@require_auth
def capture_image(race_id):
    """The frame the capture host read a race from."""
    return send_from_directory(CAPTURES_DIR, f'{race_id}.jpg')


@app.route('/sessions/<int:session_id>/races/<int:race_id>/confirm', methods=['POST'])
@require_admin
def confirm_race(session_id, race_id):
    """Commit a proposed race: assign a race number and flip it to
    confirmed. The admin may correct the track or results first."""
    data = request.get_json(silent=True) or {}
    conn = get_db()
    race = conn.execute(
        'SELECT * FROM races WHERE id = ? AND session_id = ?',
        (race_id, session_id)
    ).fetchone()
    if not race:
        conn.close()
        return jsonify({'error': 'Race not found'}), 404
    if race['status'] != 'proposed':
        conn.close()
        return jsonify({'error': 'Race is not pending'}), 400

    track_name = (data.get('track_name') or race['track_name'] or '').strip()
    track_slug = (data.get('track_slug') or race['track_slug'] or '').strip()
    results    = data.get('results')
    if results is None:
        results = json.loads(race['results']) if isinstance(race['results'], str) else race['results']
    if not track_name:
        conn.close()
        return jsonify({'error': 'Track name is required'}), 400

    # A reopened race keeps its number; a fresh proposal gets the next.
    if race['race_num']:
        next_num = race['race_num']
    else:
        max_row = conn.execute(
            "SELECT COALESCE(MAX(race_num),0) as m FROM races "
            "WHERE session_id = ? AND status = 'confirmed'",
            (session_id,)
        ).fetchone()
        next_num = max_row['m'] + 1

    conn.execute(
        "UPDATE races SET status = 'confirmed', race_num = ?, track_name = ?, "
        "track_slug = ?, results = ? WHERE id = ?",
        (next_num, track_name, track_slug, json.dumps(results), race_id)
    )

    # The confirmed track names the tooltip crop captured with this race,
    # so the watcher recognises this track by sight from now on.
    learn_track_template(race_id, track_slug)

    # Auto-add new players to the session's player list (same as add_race)
    sess = conn.execute('SELECT players FROM sessions WHERE id = ?', (session_id,)).fetchone()
    existing_players = json.loads(sess['players'] or '[]')
    existing_lower   = {p.lower() for p in existing_players}
    changed = False
    for p in results.get('places', {}).values():
        if p and p.strip() and p.strip().lower() not in existing_lower:
            existing_players.append(p.strip())
            existing_lower.add(p.strip().lower())
            changed = True
    if changed:
        conn.execute('UPDATE sessions SET players = ? WHERE id = ?',
                     (json.dumps(existing_players), session_id))

    conn.commit()

    races_raw = conn.execute(
        "SELECT results FROM races WHERE session_id = ? "
        "AND status = 'confirmed' ORDER BY race_num",
        (session_id,)
    ).fetchall()
    standings = calculate_standings(races_raw, canonical_players=existing_players)
    confirmed = conn.execute('SELECT * FROM races WHERE id = ?',
                             (race_id,)).fetchone()
    confirmed_display = _race_display(confirmed)
    _annotate_lap_feats(conn, [confirmed_display])
    conn.close()

    return jsonify({
        'success':   True,
        'race_num':  next_num,
        'standings': _standings_json(standings),
        'players':   existing_players,
        # The full display dict so the page can draw the confirmed row
        # (lap times included) without a reload.
        'race':      confirmed_display,
    })


@app.route('/sessions/<int:session_id>/export.csv')
@require_auth
def export_csv(session_id):
    conn   = get_db()
    sess   = conn.execute('SELECT * FROM sessions WHERE id = ?', (session_id,)).fetchone()
    races  = conn.execute(
        "SELECT * FROM races WHERE session_id = ? AND status = 'confirmed' "
        "ORDER BY race_num", (session_id,)
    ).fetchall()
    conn.close()

    output = io.StringIO()
    w = csv.writer(output)
    w.writerow(['Beerio Kart Export', sess['name'], sess['created_at']])
    w.writerow([])
    w.writerow(['Race #', 'Track', '1st', '2nd', '3rd', '4th', '5th', '6th', '7th', '8th', 'DQs', 'Penalties'])

    for race in races:
        r    = json.loads(race['results']) if isinstance(race['results'], str) else race['results']
        pl   = r.get('places', {})
        dqs  = r.get('dqs', [])
        pens = r.get('penalties', {})
        w.writerow([
            race['race_num'], race['track_name'],
            pl.get('1st',''), pl.get('2nd',''), pl.get('3rd',''), pl.get('4th',''),
            pl.get('5th',''), pl.get('6th',''), pl.get('7th',''), pl.get('8th',''),
            ', '.join(dqs),
            '; '.join(f"{k}: {v}" for k, v in pens.items()),
        ])

    w.writerow([])
    w.writerow(['=== FINAL STANDINGS ==='])
    w.writerow(['Rank', 'Player', 'Points', 'Wins', 'Avg Position', 'DQs', 'Penalties', 'Races'])
    standings = calculate_standings(races)
    for i, (player, stats) in enumerate(standings, 1):
        w.writerow([i, player, stats['points'], stats['wins'],
                    stats.get('avg_position', ''), stats['dqs'], stats['penalties'], stats['races']])

    return Response(
        output.getvalue(),
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename=beerio_session_{session_id}.csv'},
    )


@app.route('/export-all.csv')
@require_auth
def export_all_csv():
    conn          = get_db()
    sessions_list = conn.execute('SELECT * FROM sessions ORDER BY created_at DESC').fetchall()

    output = io.StringIO()
    w = csv.writer(output)
    w.writerow(['Beerio Kart – All Sessions Export', datetime.now().strftime('%Y-%m-%d')])
    w.writerow([])

    all_races_combined = []
    for sess in sessions_list:
        races = conn.execute(
            "SELECT * FROM races WHERE session_id = ? AND status = 'confirmed' "
            "ORDER BY race_num", (sess['id'],)
        ).fetchall()
        w.writerow([f'=== SESSION: {sess["name"]} ===', sess['created_at']])
        w.writerow(['Race #', 'Track', '1st', '2nd', '3rd', '4th', '5th', '6th', '7th', '8th', 'DQs', 'Penalties'])
        for race in races:
            r    = json.loads(race['results']) if isinstance(race['results'], str) else race['results']
            pl   = r.get('places', {})
            dqs  = r.get('dqs', [])
            pens = r.get('penalties', {})
            w.writerow([
                race['race_num'], race['track_name'],
                pl.get('1st',''), pl.get('2nd',''), pl.get('3rd',''), pl.get('4th',''),
                pl.get('5th',''), pl.get('6th',''), pl.get('7th',''), pl.get('8th',''),
                ', '.join(dqs),
                '; '.join(f"{k}: {v}" for k, v in pens.items()),
            ])
            all_races_combined.append(race)
        w.writerow([])

    w.writerow(['=== ALL-TIME STANDINGS ==='])
    w.writerow(['Rank', 'Player', 'Points', 'Wins', 'Avg Position', 'DQs', 'Penalties', 'Races'])
    standings = calculate_standings(all_races_combined)
    for i, (player, stats) in enumerate(standings, 1):
        w.writerow([i, player, stats['points'], stats['wins'],
                    stats.get('avg_position', ''), stats['dqs'], stats['penalties'], stats['races']])

    conn.close()
    return Response(
        output.getvalue(),
        mimetype='text/csv',
        headers={'Content-Disposition': 'attachment; filename=beerio_all_sessions.csv'},
    )


@app.route('/stats')
@require_auth
def stats():
    conn          = get_db()
    sessions_list = conn.execute("""
        SELECT s.*, COUNT(r.id) as race_count
        FROM sessions s
        LEFT JOIN races r ON r.session_id = s.id AND r.status = 'confirmed'
        GROUP BY s.id
        ORDER BY s.created_at DESC
    """).fetchall()
    all_races = conn.execute(
        "SELECT * FROM races WHERE status = 'confirmed' "
        "ORDER BY session_id, race_num").fetchall()
    trows = conn.execute(
        'SELECT id, name, status, champion, created_at FROM tournaments '
        'ORDER BY created_at DESC').fetchall()
    conn.close()

    all_standings = calculate_standings(all_races)

    # Tournaments card (viewers reach bracket pages from here) and a
    # per-player title count attached to the leaderboard rows.
    tournaments_list = [
        {'id': t['id'], 'name': t['name'], 'status': t['status'],
         'champion': t['champion'], 'date': (t['created_at'] or '')[:10]}
        for t in trows]
    title_counts = {}
    for t in trows:
        if t['status'] == 'complete' and t['champion']:
            title_counts[t['champion'].lower()] = \
                title_counts.get(t['champion'].lower(), 0) + 1
    for player, pstats in all_standings:
        pstats['titles'] = title_counts.get(player.lower(), 0)

    sessions_data = []
    for sess in sessions_list:
        sess_races    = [r for r in all_races if r['session_id'] == sess['id']]
        canonical     = json.loads(sess['players'] or '[]')
        sess_standings = calculate_standings(sess_races, canonical_players=canonical)
        sessions_data.append({
            'session':   dict(sess),
            'standings': sess_standings,
        })

    # Top-10 most-played tracks
    track_counts = {}
    for race in all_races:
        name = race['track_name']
        if name not in track_counts:
            track_counts[name] = {'count': 0, 'slug': race['track_slug']}
        track_counts[name]['count'] += 1
    top_tracks = sorted(track_counts.items(), key=lambda x: -x[1]['count'])[:10]

    # Course records: the best timed lap ever driven on each track.
    records = course_records(all_races)
    records_list = sorted(
        ({'track': track, 'slug': info['slug'], 'player': info['player'],
          'time_str': _fmt_secs(info['time'])}
         for track, info in records.items()),
        key=lambda r: records[r['track']]['time'])

    return render_template('stats.html',
                           all_standings=all_standings,
                           sessions_data=sessions_data,
                           course_records=records_list,
                           top_tracks=top_tracks,
                           tournaments_list=tournaments_list,
                           total_sessions=len(sessions_list),
                           total_races=len(all_races))


@app.route('/players/<player_name>')
@require_auth
def player_stats(player_name):
    conn = get_db()
    all_races    = conn.execute(
        "SELECT * FROM races WHERE status = 'confirmed' "
        "ORDER BY session_id, race_num").fetchall()
    all_sessions = conn.execute('SELECT * FROM sessions').fetchall()
    title_rows = conn.execute(
        "SELECT name, created_at FROM tournaments WHERE status = 'complete' "
        'AND lower(champion) = ? ORDER BY created_at DESC',
        (player_name.lower(),)).fetchall()
    conn.close()

    pk             = player_name.lower()
    canonical_name = player_name

    titles = [{'tournament': t['name'], 'date': (t['created_at'] or '')[:10]}
              for t in title_rows]

    # ── Collect per-race data for this player ──
    player_races = []
    for race in all_races:
        results  = json.loads(race['results']) if isinstance(race['results'], str) else race['results']
        places   = results.get('places', {})
        dqs_set  = {d.lower() for d in results.get('dqs', [])}
        pens_set = {k.lower() for k in results.get('penalties', {}).keys()}

        my_pos = None
        for place_str, name in places.items():
            if name and name.strip().lower() == pk:
                canonical_name = name.strip()
                try:
                    my_pos = int(''.join(c for c in place_str if c.isdigit()))
                except (ValueError, TypeError):
                    pass
                break

        if my_pos is None:
            continue

        dqed      = pk in dqs_set
        penalized = pk in pens_set
        pts       = 0 if dqed else POINTS.get(my_pos, 0)
        player_races.append({
            'session_id': race['session_id'],
            'race_num':   race['race_num'],
            'track_name': race['track_name'],
            'track_slug': race['track_slug'],
            'position':   my_pos,
            'points':     pts,
            'dqed':       dqed,
            'penalized':  penalized,
        })

    if not player_races:
        return render_template('player.html', player_name=player_name, not_found=True)

    # ── Overall stats ──
    total_races      = len(player_races)
    total_points     = sum(r['points'] for r in player_races)
    wins             = sum(1 for r in player_races if r['position'] == 1 and not r['dqed'])
    total_dqs        = sum(1 for r in player_races if r['dqed'])
    penalties        = sum(1 for r in player_races if r['penalized'])
    valid_positions  = [r['position'] for r in player_races if not r['dqed']]
    avg_position     = round(sum(valid_positions) / len(valid_positions)) if valid_positions else None
    podiums          = sum(1 for p in valid_positions if p <= 3)
    podium_rate      = round(podiums / total_races * 100) if total_races else 0
    win_rate         = round(wins / total_races * 100) if total_races else 0

    # ── Position distribution ──
    pos_dist = {}
    for r in player_races:
        if not r['dqed']:
            pos_dist[r['position']] = pos_dist.get(r['position'], 0) + 1

    # ── Track performance ──
    track_stats = {}
    for r in player_races:
        t = r['track_name']
        if t not in track_stats:
            track_stats[t] = {'slug': r['track_slug'], 'races': 0, 'wins': 0,
                              'positions': [], 'points': 0}
        track_stats[t]['races']  += 1
        track_stats[t]['points'] += r['points']
        if not r['dqed']:
            track_stats[t]['positions'].append(r['position'])
            if r['position'] == 1:
                track_stats[t]['wins'] += 1

    for info in track_stats.values():
        pos = info.pop('positions')
        info['avg_position'] = round(sum(pos) / len(pos)) if pos else None

    qualified = [(n, i) for n, i in track_stats.items()
                 if i['races'] >= 2 and i['avg_position'] is not None]
    if not qualified:
        qualified = [(n, i) for n, i in track_stats.items() if i['avg_position'] is not None]

    best_tracks  = sorted(qualified, key=lambda x:  x[1]['avg_position'])[:3]
    worst_tracks = sorted(qualified, key=lambda x: -x[1]['avg_position'])[:3]

    # ── Head-to-head ──
    h2h = {}
    for race in all_races:
        results  = json.loads(race['results']) if isinstance(race['results'], str) else race['results']
        places   = results.get('places', {})
        dqs_set  = {d.lower() for d in results.get('dqs', [])}
        my_dqed  = pk in dqs_set
        my_pos   = None
        others   = {}
        for place_str, name in places.items():
            if not name or not name.strip():
                continue
            nl = name.strip().lower()
            try:
                pos = int(''.join(c for c in place_str if c.isdigit()))
            except (ValueError, TypeError):
                continue
            if nl == pk:
                my_pos = pos
            else:
                others[nl] = {'name': name.strip(), 'pos': pos, 'dqed': nl in dqs_set}
        if my_pos is None:
            continue
        for other_pk, oi in others.items():
            if other_pk not in h2h:
                h2h[other_pk] = {'name': oi['name'], 'races': 0, 'wins': 0, 'losses': 0}
            h2h[other_pk]['races'] += 1
            if my_dqed:
                h2h[other_pk]['losses'] += 1
            elif oi['dqed']:
                h2h[other_pk]['wins'] += 1
            elif my_pos < oi['pos']:
                h2h[other_pk]['wins'] += 1
            elif my_pos > oi['pos']:
                h2h[other_pk]['losses'] += 1

    h2h_list = sorted(h2h.values(), key=lambda x: -x['races'])

    # ── Session history ──
    session_map     = {s['id']: dict(s) for s in all_sessions}
    session_history = {}
    for r in player_races:
        sid = r['session_id']
        if sid not in session_history:
            s = session_map.get(sid, {})
            session_history[sid] = {
                'session_id': sid,
                'name':       s.get('name', f'Session {sid}'),
                'created_at': s.get('created_at', ''),
                'races': 0, 'points': 0, 'wins': 0, 'positions': [],
            }
        session_history[sid]['races']  += 1
        session_history[sid]['points'] += r['points']
        if r['position'] == 1 and not r['dqed']:
            session_history[sid]['wins'] += 1
        if not r['dqed']:
            session_history[sid]['positions'].append(r['position'])

    for sh in session_history.values():
        pos = sh.pop('positions')
        sh['avg_position'] = round(sum(pos) / len(pos)) if pos else None

    session_history_list = sorted(session_history.values(),
                                  key=lambda x: x.get('created_at', ''), reverse=True)

    # ── Best laps per track, course records starred ──
    my_bests = {}
    for race in all_races:
        for name, laps in _parse_laps(race['lap_times']).items():
            if name.strip().lower() != pk:
                continue
            for lap in laps:
                if not isinstance(lap, (int, float)):
                    continue
                cur = my_bests.get(race['track_name'])
                if cur is None or lap < cur['time']:
                    my_bests[race['track_name']] = {
                        'slug': race['track_slug'], 'time': lap}
    records = course_records(all_races)
    best_laps = [
        {'track': track, 'slug': info['slug'],
         'time_str': _fmt_secs(info['time']),
         'is_record': records.get(track, {}).get('player', '').lower() == pk}
        for track, info in sorted(my_bests.items(),
                                  key=lambda kv: kv[1]['time'])]

    # ── Recent races (last 10) ──
    recent_races = sorted(player_races,
                          key=lambda x: (x['session_id'], x['race_num']), reverse=True)[:10]

    return render_template('player.html',
                           player_name=canonical_name,
                           not_found=False,
                           total_races=total_races,
                           total_points=total_points,
                           wins=wins,
                           total_dqs=total_dqs,
                           penalties=penalties,
                           avg_position=avg_position,
                           win_rate=win_rate,
                           podium_rate=podium_rate,
                           podiums=podiums,
                           pos_dist=pos_dist,
                           best_tracks=best_tracks,
                           worst_tracks=worst_tracks,
                           h2h_list=h2h_list,
                           best_laps=best_laps,
                           session_history=session_history_list,
                           recent_races=recent_races,
                           titles=titles,
                           tracks_json=json.dumps(get_tracks()))


# ── Internal helpers ──────────────────────────────────────────
def _standings_json(standings):
    return [{'player': p, **s} for p, s in standings]


def _place_sort_key(place_str):
    """Numeric finishing position from a place key like '1st' or '11th'."""
    digits = ''.join(c for c in str(place_str) if c.isdigit())
    return int(digits) if digits else 0


def _fmt_secs(value):
    """54.68 -> '54.7', 155.56 -> '2:35.6'. Falls back to str()."""
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return str(value)
    if seconds < 60:
        return f'{seconds:.1f}'
    minutes = int(seconds // 60)
    return f'{minutes}:{seconds - minutes * 60:04.1f}'


def _race_display(row):
    """Turn a races row into a template/JSON-ready dict: parsed results,
    a track image URL, places ordered by finishing position (so positions
    past 8th render), parsed total times, and formatted lap times."""
    rd = dict(row)
    rd['results'] = json.loads(rd['results']) if isinstance(rd['results'], str) else rd['results']
    rd['image_url'] = (track_image_path(rd['track_slug'])
                       if rd['track_slug'] else url_for('track_placeholder', slug='unknown'))
    places = rd['results'].get('places', {}) if isinstance(rd['results'], dict) else {}
    rd['ordered_places'] = sorted(places.items(), key=lambda kv: _place_sort_key(kv[0]))
    tt = rd.get('total_times')
    if isinstance(tt, str) and tt:
        try:
            rd['total_times'] = json.loads(tt)
        except (ValueError, TypeError):
            rd['total_times'] = {}
    elif not isinstance(tt, dict):
        rd['total_times'] = {}

    # Lap times -> display rows in finishing order, best lap flagged.
    lt = rd.get('lap_times')
    if isinstance(lt, str):
        try:
            lt = json.loads(lt) if lt else {}
        except (ValueError, TypeError):
            lt = {}
    lt = lt if isinstance(lt, dict) else {}
    rd['lap_times'] = lt
    rd['lap_display'] = []
    if lt:
        best = min((lap for laps in lt.values() for lap in laps),
                   default=None)
        order = [name for _, name in rd['ordered_places']]
        for name in order + [n for n in lt if n not in order]:
            laps = lt.get(name)
            if not laps:
                continue
            rd['lap_display'].append({
                'name': name,
                'laps': [(_fmt_secs(lap), lap == best) for lap in laps],
                'total': (_fmt_secs(rd['total_times'][name])
                          if name in rd['total_times'] else None),
            })
    rd['total_display'] = {name: _fmt_secs(v)
                           for name, v in rd['total_times'].items()}
    return rd


# ── Boot ──────────────────────────────────────────────────────
if __name__ == '__main__':
    init_db()
    app.run(host='0.0.0.0', port=5001, debug=False)
