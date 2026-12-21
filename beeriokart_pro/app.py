import base64
import os
import json
import csv
import io
import math
import re
import hashlib
import hmac
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from functools import wraps
import jwt
import requests
from flask import (Flask, g, render_template, request, jsonify,
                   redirect, url_for, Response, send_from_directory,
                   session as flask_session)

from awards import tournament_awards
import item_stats
import planner

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'beerio-kart-secret-key-2024')

# ── Sign-in: Cloudflare Access (Zero Trust) SSO ───────────────
# Cloudflare Access sits in front of the app and handles the Google
# sign-in. Every request it lets through carries a signed JWT in the
# Cf-Access-Jwt-Assertion header (and the CF_Authorization cookie);
# the app verifies that JWT against the team's public keys and takes the
# user's email from it. The signature check matters: anything reaching
# the app without going through Access (the LAN port, say) cannot just
# claim an email.
#
#   CF_ACCESS_TEAM_DOMAIN  e.g. yourteam.cloudflareaccess.com
#   CF_ACCESS_AUD          the Access application's AUD tag (comma-separate
#                          several if more than one application fronts it)
#   ADMIN_EMAILS           comma-separated emails that are always admins;
#                          bootstraps the first admin
#   NEW_USER_ACCESS        what a first-time user gets: none (default,
#                          waits for an admin), stats, or kart
#   AUTH_DEV_EMAIL         local development only: with no Access config,
#                          treat every request as this user. Never set it
#                          on a deployed instance.
CF_ACCESS_TEAM_DOMAIN = (os.environ.get('CF_ACCESS_TEAM_DOMAIN', '')
                         .strip().removeprefix('https://')
                         .removeprefix('http://').rstrip('/'))
CF_ACCESS_AUD = [a.strip() for a in os.environ.get('CF_ACCESS_AUD', '')
                 .split(',') if a.strip()]
ADMIN_EMAILS = {e.strip().lower() for e in os.environ.get('ADMIN_EMAILS', '')
                .split(',') if e.strip()}
NEW_USER_ACCESS = os.environ.get('NEW_USER_ACCESS', 'none').strip().lower()
AUTH_DEV_EMAIL = os.environ.get('AUTH_DEV_EMAIL', '').strip().lower()

# Access levels an admin can give a user. Admins (a separate flag)
# always have everything, plus user management and app settings.
ACCESS_LEVELS = ('none', 'stats', 'kart')
if NEW_USER_ACCESS not in ACCESS_LEVELS:
    NEW_USER_ACCESS = 'none'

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


MONTHS = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
          'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')


@app.template_filter('nice_date')
def nice_date(value):
    """'2026-12-13 19:04:11' -> 'Dec 13', with the year added only when
    it is not this year. Anything that is not a date is shown as is."""
    text = str(value or '')
    try:
        year, month, day = (int(part) for part in text[:10].split('-'))
        label = f'{MONTHS[month - 1]} {day}'
    except (ValueError, IndexError):
        return text[:10]
    return label if year == datetime.now().year else f'{label}, {year}'


@app.template_filter('ordinal')
def ordinal_filter(n):
    return _ordinal(int(n))


def _ordinal(n):
    if 10 <= n % 100 <= 20:
        suffix = 'th'
    else:
        suffix = {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')
    return f'{n}{suffix}'


def points_legend(max_place=None):
    """The points table as display rows, adjacent equal values grouped:
    [('1st', 15), ('2nd', 12), ..., ('6th–7th', 6), ..., ('20th–24th', 1)].
    With `max_place`, the table stops at the group holding that place,
    so a four-player couch is not shown what 24th is worth."""
    groups = []
    for pos in sorted(POINTS):
        if max_place and pos > max_place and (
                not groups or groups[-1][1] >= max_place):
            break
        if groups and groups[-1][2] == POINTS[pos] and groups[-1][1] == pos - 1:
            groups[-1][1] = pos
        else:
            groups.append([pos, pos, POINTS[pos]])
    return [(_ordinal(a) if a == b else f'{_ordinal(a)}–{_ordinal(b)}', pts)
            for a, b, pts in groups]


# ── DB helpers ────────────────────────────────────────────────
def get_db(*, snapshot=False, write=False):
    """Use a single snapshot for multi-query live views. Reserve the writer
    before reading state that determines what a request will write."""
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if write:
        conn.execute("BEGIN IMMEDIATE")
    elif snapshot:
        conn.execute("BEGIN")
    return conn


def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = get_db()
    # WAL lets the dashboard and run sheet keep reading while a race is
    # saved, instead of a write waiting on (or blocking) those polls.
    # The setting is stored in the database file, so once is enough.
    conn.execute('PRAGMA journal_mode = WAL')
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
        # When the race started counting. A captured race can wait in
        # review, so its id does not say when it was confirmed. Rows from
        # before this column stay '' and fall back to id order.
        "ALTER TABLE races ADD COLUMN confirmed_at TEXT NOT NULL DEFAULT ''",
        # The watcher's own id for a post. A post it retries after a
        # network failure carries the same id, so it never lands twice.
        "ALTER TABLE races ADD COLUMN capture_id TEXT NOT NULL DEFAULT ''",
        # Why the watcher wants a human to look (e.g. a suggested DQ),
        # shown on the review card.
        "ALTER TABLE races ADD COLUMN review_note TEXT NOT NULL DEFAULT ''",
        # Separate from results so race review and late item counts cannot
        # overwrite one another.
        "ALTER TABLE races ADD COLUMN item_review TEXT NOT NULL DEFAULT ''",
    ):
        try:
            conn.execute(ddl)
            conn.commit()
        except sqlite3.OperationalError:
            pass  # Column already exists

    conn.execute("CREATE INDEX IF NOT EXISTS races_session_capture "
                 "ON races(session_id, capture_id)")

    # Settings store; holds the capture token. Generated on first boot
    # (seeded from the CAPTURE_TOKEN env var if one is set) so the
    # capture API works with no environment configuration at all.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)
    # Accounts: one row per person who has signed in through Cloudflare
    # Access. access is none / stats / kart; is_admin is separate and
    # implies everything (ADMIN_EMAILS are admins regardless of it).
    # player_name links the account to the racer it belongs to.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            email       TEXT    NOT NULL UNIQUE,
            name        TEXT    NOT NULL DEFAULT '',
            access      TEXT    NOT NULL DEFAULT 'none',
            is_admin    INTEGER NOT NULL DEFAULT 0,
            player_name TEXT    NOT NULL DEFAULT '',
            created_at  TEXT    NOT NULL DEFAULT '',
            last_seen   TEXT    NOT NULL DEFAULT ''
        )
    """)
    conn.execute(
        "INSERT OR IGNORE INTO settings (key, value) VALUES ('capture_token', ?)",
        (CAPTURE_TOKEN_ENV or secrets.token_hex(16),))
    # Read-only token for the export API, made the same way.
    conn.execute(
        "INSERT OR IGNORE INTO settings (key, value) VALUES ('export_token', ?)",
        (secrets.token_hex(16),))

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
        "ALTER TABLE tournaments ADD COLUMN final_races INTEGER",
        "ALTER TABLE tournaments ADD COLUMN ceremony TEXT NOT NULL DEFAULT ''",
        # Night planner: how many Switches a tournament has (those with
        # capture are numbered first), and which Switch each heat plays
        # on plus its place in that Switch's queue. 0 = not seated yet.
        "ALTER TABLE tournaments ADD COLUMN switches INTEGER NOT NULL DEFAULT 2",
        "ALTER TABLE tournaments ADD COLUMN capture_switches INTEGER NOT NULL DEFAULT 1",
        "ALTER TABLE sessions ADD COLUMN switch_num INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE sessions ADD COLUMN play_order INTEGER NOT NULL DEFAULT 0",
        # Casual rotation nights share the tournaments table: kind
        # 'rotation', a roster of {name, active}, and how the night's
        # table is ranked. Their sessions are stage 'round', one per
        # Switch per round.
        "ALTER TABLE tournaments ADD COLUMN kind TEXT NOT NULL DEFAULT 'tournament'",
        "ALTER TABLE tournaments ADD COLUMN ranking TEXT NOT NULL DEFAULT 'average'",
        "ALTER TABLE tournaments ADD COLUMN roster TEXT NOT NULL DEFAULT '[]'",
        "ALTER TABLE sessions ADD COLUMN round_num INTEGER NOT NULL DEFAULT 0",
    ):
        try:
            conn.execute(ddl)
            conn.commit()
        except sqlite3.OperationalError:
            pass  # Column already exists

    # Preserve the original race count for existing finals, even if the
    # host later changes the length of the group stage.
    conn.execute("UPDATE tournaments SET final_races = races_per_heat "
                 "WHERE kind = 'tournament' AND final_races IS NULL")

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

    pending = conn.execute(
        "SELECT id, ceremony FROM tournaments "
        "WHERE status IN ('final', 'complete') AND ceremony != ''"
    ).fetchall()
    conn.commit()
    conn.close()
    for row in pending:
        _schedule_crown(row['id'], row['ceremony'])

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
# Public keys Cloudflare signs Access JWTs with, keyed by kid. Refetched
# hourly, or early when a token names a key we have not seen (Cloudflare
# rotates them), but at most once a minute so junk tokens cannot make
# the app hammer the certs endpoint. 'tried' is the last attempt, whether
# or not it worked: when Cloudflare cannot be reached the keys already
# held keep working, and the app waits a minute before asking again
# instead of stalling every request on a fetch that will time out.
_access_keys = {'keys': {}, 'fetched': 0.0, 'tried': 0.0}
ACCESS_KEYS_TTL = 3600
ACCESS_KEYS_MIN_REFETCH = 60


def access_configured():
    return bool(CF_ACCESS_TEAM_DOMAIN and CF_ACCESS_AUD)


def _fetch_access_certs():
    """The team's JWKS document: {'keys': [jwk, ...]}."""
    resp = requests.get(
        f'https://{CF_ACCESS_TEAM_DOMAIN}/cdn-cgi/access/certs', timeout=5)
    resp.raise_for_status()
    return resp.json()


def _access_key(kid):
    now = time.time()
    stale = now - _access_keys['fetched'] > ACCESS_KEYS_TTL
    unknown = kid not in _access_keys['keys']
    if ((stale or unknown) and
            now - _access_keys.get('tried', 0.0) > ACCESS_KEYS_MIN_REFETCH):
        _access_keys['tried'] = now      # a failed attempt counts too
        try:
            certs = _fetch_access_certs()
            _access_keys['keys'] = {
                k['kid']: jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(k))
                for k in certs.get('keys', []) if k.get('kid')}
            _access_keys['fetched'] = now
        except (requests.RequestException, ValueError, KeyError) as e:
            app.logger.warning('Could not fetch Cloudflare Access certs: %s', e)
    return _access_keys['keys'].get(kid)


def verify_access_jwt(token):
    """Verify a Cloudflare Access JWT; return its claims, or None if it
    is missing, forged, expired or for another application."""
    if not token or not access_configured():
        return None
    try:
        kid = jwt.get_unverified_header(token).get('kid')
        key = _access_key(kid)
        if key is None:
            return None
        return jwt.decode(token, key, algorithms=['RS256'],
                          audience=CF_ACCESS_AUD,
                          issuer=f'https://{CF_ACCESS_TEAM_DOMAIN}',
                          # A token with no expiry would never lapse.
                          options={'require': ['exp', 'iat']},
                          leeway=30)
    except jwt.PyJWTError:
        return None


def _request_email():
    """The signed-in user's email for this request, or ''."""
    if not access_configured():
        return AUTH_DEV_EMAIL
    token = (request.headers.get('Cf-Access-Jwt-Assertion') or
             request.cookies.get('CF_Authorization', ''))
    claims = verify_access_jwt(token) or {}
    # Service tokens carry no email; they are not people.
    return str(claims.get('email') or '').strip().lower()


def _user_dict(row):
    u = dict(row)
    u['is_admin'] = bool(u['is_admin']) or u['email'] in ADMIN_EMAILS
    u['admin_locked'] = u['email'] in ADMIN_EMAILS
    u['can_kart'] = u['is_admin'] or u['access'] == 'kart'
    u['can_stats'] = u['can_kart'] or u['access'] == 'stats'
    return u


def load_user(email):
    """The users row for email, created on first sign-in."""
    if not email:
        return None
    conn = get_db()
    row = conn.execute('SELECT * FROM users WHERE email = ?',
                       (email,)).fetchone()
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    if row is None:
        conn.execute(
            'INSERT OR IGNORE INTO users (email, name, access, is_admin, '
            'created_at, last_seen) VALUES (?, ?, ?, ?, ?, ?)',
            (email, email.split('@')[0], NEW_USER_ACCESS,
             1 if email in ADMIN_EMAILS else 0, now, now))
        conn.commit()
        row = conn.execute('SELECT * FROM users WHERE email = ?',
                           (email,)).fetchone()
    elif row['last_seen'][:16] != now[:16]:
        # Once a minute is plenty for "last seen".
        conn.execute('UPDATE users SET last_seen = ? WHERE id = ?',
                     (now, row['id']))
        conn.commit()
    conn.close()
    return _user_dict(row)


def current_user():
    """The signed-in user (dict) for this request, or None. Cached on g."""
    if '_user' not in g:
        g._user = load_user(_request_email())
    return g._user


def landing_url(user):
    """Where a user goes after signing in: kart users to the session
    list, stats users to their own player page (or the stats page if
    they are not linked to a racer yet), everyone else to their account
    page to wait for access."""
    if user is None:
        return url_for('login')
    if user['can_kart']:
        return url_for('index')
    if user['can_stats']:
        if user.get('player_name'):
            return url_for('player_stats', player_name=user['player_name'])
        return url_for('stats')
    return url_for('account')


def _wants_json():
    # Page navigations are plain GETs; everything else the app sends
    # (fetch calls with JSON, PATCH/DELETE) wants a JSON error back.
    return (request.is_json or request.method != 'GET' or
            request.path.startswith('/api/') or
            request.path.endswith(('/data', '/state')))


def _deny(user, message):
    if _wants_json():
        return jsonify({'error': message}), (401 if user is None else 403)
    return redirect(landing_url(user))


def require_auth(f):
    """Stats access: any user an admin has let in."""
    @wraps(f)
    def decorated(*args, **kwargs):
        user = current_user()
        if not (user and user['can_stats']):
            return _deny(user, 'Sign in required' if user is None
                         else 'Stats access required')
        return f(*args, **kwargs)
    return decorated


def require_kart(f):
    """Kart access: running sessions, tournaments and nights."""
    @wraps(f)
    def decorated(*args, **kwargs):
        user = current_user()
        if not (user and user['can_kart']):
            return _deny(user, 'Sign in required' if user is None
                         else 'Kart access required')
        return f(*args, **kwargs)
    return decorated


def require_admin(f):
    """Admins only: user management and app settings."""
    @wraps(f)
    def decorated(*args, **kwargs):
        user = current_user()
        if not (user and user['is_admin']):
            return _deny(user, 'Sign in required' if user is None
                         else 'Admin access required')
        return f(*args, **kwargs)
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


def require_export_token(f):
    """Header-token auth for the read-only export API. A separate token
    from the capture host's, so holding it never allows a change."""
    @wraps(f)
    def decorated(*args, **kwargs):
        token = get_setting('export_token')
        supplied = request.headers.get('X-Export-Token', '')
        if not token or not hmac.compare_digest(supplied.encode(),
                                                token.encode()):
            return jsonify({'error': 'Invalid export token'}), 403
        return f(*args, **kwargs)
    return decorated


@app.context_processor
def inject_user():
    user = current_user()
    can_kart = bool(user and user['can_kart'])
    return {'current_user': user,
            'can_kart': can_kart,
            'is_admin': bool(user and user['is_admin']),
            # Drives the body.role-* class: 'viewer' hides the kart
            # controls on pages stats users can see.
            'user_role': ('kart' if can_kart else
                          'viewer' if user and user['can_stats'] else None),
            # Track pictures for every template: the local route that
            # falls back to a placeholder, so a thumbnail never breaks.
            'track_image': track_image_path}


@app.errorhandler(404)
def page_not_found(error):
    """An address that leads nowhere gets a page that looks like the
    rest of the app, with a way back, instead of Flask's bare one."""
    if request.method != 'GET' or request.path.startswith(('/api/', '/static/')):
        return jsonify({'error': 'Not found'}), 404
    return render_template('notfound.html'), 404


@app.route('/login')
def login():
    """Cloudflare Access does the actual sign-in before a request ever
    gets here. This only sends a signed-in user on to their landing
    page, or explains why there is no signed-in user."""
    user = current_user()
    if user is not None:
        return redirect(landing_url(user))
    return render_template('login.html',
                           configured=access_configured() or
                           bool(AUTH_DEV_EMAIL)), 401


@app.route('/logout')
def logout():
    flask_session.clear()
    if access_configured():
        # Ends the Access session; the next visit goes back through
        # Google sign-in.
        return redirect('/cdn-cgi/access/logout')
    return redirect(url_for('login'))


# ── Accounts ──────────────────────────────────────────────────
def _known_players(conn):
    """Every racer name that appears in any session, for linking a user
    account to the racer they are."""
    names = {}
    for row in conn.execute('SELECT players FROM sessions').fetchall():
        for p in json.loads(row['players'] or '[]'):
            name = p.get('name') if isinstance(p, dict) else p
            if name:
                names.setdefault(str(name).lower(), str(name))
    return sorted(names.values(), key=str.lower)


def _clean_player_name(value):
    return str(value or '').strip()[:60]


@app.route('/account', methods=['GET'])
def account():
    user = current_user()
    if user is None:
        return redirect(url_for('login'))
    conn = get_db()
    players = _known_players(conn)
    conn.close()
    return render_template('account.html', user=user, players=players)


@app.route('/account', methods=['PATCH'])
def account_update():
    """A user may set their own display name and which racer they are.
    Access is only ever changed by an admin."""
    user = current_user()
    if user is None:
        return jsonify({'error': 'Sign in required'}), 401
    data = request.get_json(silent=True) or {}
    name = str(data.get('name', user['name'])).strip()[:60] or user['name']
    player = _clean_player_name(data.get('player_name', user['player_name']))
    conn = get_db()
    conn.execute('UPDATE users SET name = ?, player_name = ? WHERE id = ?',
                 (name, player, user['id']))
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'name': name, 'player_name': player})


@app.route('/admin/users')
@require_admin
def admin_users():
    conn = get_db()
    users = [_user_dict(r) for r in conn.execute(
        'SELECT * FROM users ORDER BY is_admin DESC, '
        "CASE access WHEN 'none' THEN 0 ELSE 1 END, lower(name)").fetchall()]
    players = _known_players(conn)
    conn.close()
    return render_template('users.html', users=users, players=players,
                           access_levels=ACCESS_LEVELS,
                           new_user_access=NEW_USER_ACCESS)


@app.route('/admin/users/<int:user_id>', methods=['PATCH'])
@require_admin
def admin_user_update(user_id):
    me = current_user()
    data = request.get_json(silent=True) or {}
    conn = get_db()
    row = conn.execute('SELECT * FROM users WHERE id = ?',
                       (user_id,)).fetchone()
    if row is None:
        conn.close()
        return jsonify({'error': 'No such user'}), 404
    target = _user_dict(row)
    access = data.get('access', target['access'])
    if access not in ACCESS_LEVELS:
        conn.close()
        return jsonify({'error': 'Unknown access level'}), 400
    is_admin = bool(data.get('is_admin', bool(row['is_admin'])))
    if target['id'] == me['id'] and not is_admin and not target['admin_locked']:
        # Stops the last admin locking everyone out by accident.
        conn.close()
        return jsonify({'error': "You can't remove your own admin "
                                 'access'}), 400
    player = _clean_player_name(data.get('player_name',
                                         target['player_name']))
    conn.execute('UPDATE users SET access = ?, is_admin = ?, player_name = ? '
                 'WHERE id = ?', (access, 1 if is_admin else 0, player,
                                  user_id))
    conn.commit()
    row = conn.execute('SELECT * FROM users WHERE id = ?',
                       (user_id,)).fetchone()
    conn.close()
    u = _user_dict(row)
    return jsonify({'success': True, 'user': {
        k: u[k] for k in ('id', 'email', 'name', 'access', 'is_admin',
                          'player_name', 'admin_locked')}})


@app.route('/admin/users/<int:user_id>', methods=['DELETE'])
@require_admin
def admin_user_delete(user_id):
    """Forget a user. If Cloudflare still lets them in they come back as
    a brand-new user with the default access, so revoke them in the
    Access policy too if the point is to keep them out."""
    me = current_user()
    if user_id == me['id']:
        return jsonify({'error': "You can't delete yourself"}), 400
    conn = get_db()
    conn.execute('DELETE FROM users WHERE id = ?', (user_id,))
    conn.commit()
    conn.close()
    return jsonify({'success': True})


# ── Standings / Stats logic ───────────────────────────────────
def _validate_results(results, original=None):
    """Drink deductions are whole points per finisher. Old penalty notes
    are free text and never change the score."""
    if not isinstance(results, dict) or not isinstance(results.get('places'), dict):
        return 'A finishing order is required'
    # Allow empty seats for gaps in CPU races. Never let
    # two entries for the same player or position score on confirmation.
    places = results['places']
    if any(not isinstance(name, str) for name in places.values()):
        return 'Enter a player name for each finisher'
    placed = {pos: name.strip() for pos, name in places.items() if name.strip()}
    if _unclear_order(placed):
        return 'Each finisher needs one distinct position from 1 to 24'
    results['places'] = placed
    if original and 'drink_deductions' in original:
        # Omission by an older client is not an instruction to clear points.
        results.setdefault('drink_deductions', original['drink_deductions'])
    amounts = results.get('drink_deductions', {})
    if not isinstance(amounts, dict):
        return 'Enter drink deductions by player'
    if not amounts:
        return
    finishers = {n.lower() for n in placed.values()}
    clean = {}
    for name, amount in amounts.items():
        key = name.strip().lower()
        if key not in finishers or key in clean:
            return 'Choose a player in this race for each deduction'
        if type(amount) is not int or not 0 <= amount <= 2**53 - 1:
            return 'Enter whole points of zero or more to deduct'
        clean[key] = amount
    results['drink_deductions'] = {
        name: clean[name.lower()] for name in placed.values() if clean.get(name.lower())}


def _race_roster(conn, session_id, results):
    """Plain sessions allow new racers. A stale edit must never add an
    extra seat or bring back a previous spelling in a fixed draw."""
    sess = conn.execute('SELECT players, tournament_id FROM sessions WHERE id = ?',
                        (session_id,)).fetchone()
    if not sess:
        return None, (jsonify({'error': 'Session not found'}), 404)
    players = json.loads(sess['players'] or '[]')
    known = {p.lower() for p in players}
    new = [p for p in results['places'].values() if p.lower() not in known]
    if new:
        if sess['tournament_id']:
            return None, (jsonify({'error': 'Players do not match this heat. '
                                            'Reopen the race and check the names.'}), 409)
        players.extend(new)
        conn.execute('UPDATE sessions SET players = ? WHERE id = ?',
                     (json.dumps(players), session_id))
    return players, None


def _deductions(results):
    return {name.strip().lower(): amount
            for name, amount in results.get('drink_deductions', {}).items()}


def _race_points(position, dq, deduction):
    return (0 if dq else POINTS.get(position, 0)) - deduction


def _penalty_lines(results):
    return [f"{name} −{amount} pts · unfinished beer"
            for name, amount in results.get('drink_deductions', {}).items()] + [
        f"{name}: {note}" for name, note in results.get('penalties', {}).items()]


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
        deductions = _deductions(results)
        pen_lower = {k.strip().lower() for k in pens} | deductions.keys()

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

            place_num = _place_num(place_str)
            dq = pk in dqs_lower
            players[pk]['points'] += _race_points(place_num, dq, deductions.get(pk, 0))
            if dq:
                players[pk]['dqs'] += 1
            elif place_num:
                if place_num == 1:
                    players[pk]['wins'] += 1
                players[pk]['positions'].append(place_num)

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
def _now_precise():
    """Local time to the microsecond, for races.confirmed_at: two races
    confirmed in the same second must still sort in order."""
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')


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


def _drunk_curve(races_display, players):
    """Per-player average lap per confirmed race, for the session and dashboard
    drunk-curve chart: [{player, points: [{race, track, avg}]}]."""
    canon = {p.lower(): p for p in players}
    series = {}
    for rd in races_display:
        for name, laps in (rd.get('lap_times') or {}).items():
            vals = [lap for lap in laps if isinstance(lap, (int, float))]
            if not vals:
                continue
            name = canon.get(name.strip().lower(), name.strip())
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
_watcher_seen = {}  # session id or (tournament, switch) -> (session id, time)
_watcher_lock = threading.Lock()
WATCHER_STALE_SECONDS = 15


def _watcher_beat(source, session_id):
    # One live badge per follower, even when the previous heat ended
    # less than WATCHER_STALE_SECONDS ago.
    now = time.monotonic()
    with _watcher_lock:
        for key, (_, seen) in list(_watcher_seen.items()):
            if now - seen >= WATCHER_STALE_SECONDS:
                del _watcher_seen[key]
        # A follower still beacons between heats. Keep its Switch alive
        # without marking any session as capturing during the handoff.
        _watcher_seen[source] = (session_id, now)


def watcher_online(session_id):
    now = time.monotonic()
    with _watcher_lock:
        return any(sid == session_id and now - seen < WATCHER_STALE_SECONDS
                   for sid, seen in _watcher_seen.values())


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
    final    = (_tournament_session_block(conn, finals[0], trow['final_races'])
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
        'final_races':    trow['final_races'],
        'champion':       trow['champion'],
        'ceremony':       _public_ceremony(trow['ceremony']),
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


def _has_track_art(slug):
    return bool(slug) and os.path.basename(slug) == slug and os.path.isfile(
        os.path.join(app.static_folder, 'img', 'tracks', f'{slug}.png'))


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
    if _has_track_art(slug):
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
@require_kart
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

    trows = conn.execute(
        'SELECT * FROM tournaments ORDER BY created_at DESC, id DESC'
    ).fetchall()
    tournaments_data = [_tournament_overview(conn, trow) for trow in trows
                        if not _is_night(trow)]
    nights_data = [_night_overview(conn, trow) for trow in trows
                   if _is_night(trow)]
    conn.close()
    return render_template('index.html', sessions=sessions_data,
                           tournaments=tournaments_data, nights=nights_data)


@app.route('/sessions', methods=['POST'])
@require_kart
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
@require_kart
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
            if sess['stage'] == 'round':
                return jsonify({'error': 'This table was seated by the '
                                         'rotation. Add players on the '
                                         "night's page instead"}), 400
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
@require_kart
def delete_session(session_id):
    conn = get_db(write=True)
    _cancel_final_crown(conn, session_id)
    _delete_session_captures(conn, session_id)
    conn.execute('DELETE FROM sessions WHERE id = ?', (session_id,))
    conn.commit()
    conn.close()
    return jsonify({'success': True})


def _next_race_number(conn, session_id):
    # A reopened race reserves its number until it is confirmed or deleted.
    return conn.execute(
        'SELECT COALESCE(MAX(race_num), 0) + 1 FROM races WHERE session_id = ?',
        (session_id,)).fetchone()[0]


@app.route('/sessions/<int:session_id>')
@require_kart
def session_detail(session_id):
    conn = get_db(snapshot=True)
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
    next_num = _next_race_number(conn, session_id)
    _annotate_lap_feats(conn, races_display)

    sess_dict    = dict(sess)
    players_list = json.loads(sess_dict.get('players') or '[]')

    # Group/final sessions link back to their tournament page.
    tournament = None
    if sess_dict.get('tournament_id'):
        trow = conn.execute(
            'SELECT id, name, kind FROM tournaments WHERE id = ?',
            (sess_dict['tournament_id'],)).fetchone()
        if trow:
            tournament = {'id': trow['id'], 'name': trow['name'],
                          'kind': trow['kind'],
                          'round': sess_dict.get('round_num') or 0,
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
                           # Only the places this session can reach:
                           # its head count, or lower if a race against
                           # CPUs recorded one.
                           points_legend=points_legend(max(
                               [4, len(players_list)] +
                               [_place_sort_key(pos) for rd in races_display
                                for pos, _ in rd['ordered_places']])),
                           fastlap=_fastest_lap(races_display),
                           drunk_curve=_drunk_curve(races_display, players_list),
                           watcher=watcher_online(session_id),
                           fanfare_style=get_setting('fanfare_style',
                                                     'takeover'),
                           tournament=tournament,
                           next_race_num=next_num)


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


def _score_version(rows):
    """An in-place penalty edit changes neither race ID nor status.
    Include results in the poll key without sending every race to viewers."""
    digest = hashlib.blake2s(digest_size=12)
    for row in sorted(rows, key=lambda r: r['id']):
        digest.update(json.dumps([row['track_name'], row['track_slug']]).encode())
        digest.update(row['results'].encode())
        if row['item_review']:
            digest.update(json.dumps(item_stats.load(row['item_review'])).encode())
    return digest.hexdigest()


@app.route('/sessions/<int:session_id>/state')
@require_kart
def session_state(session_id):
    """Cheap poll target for the live session page: which races exist
    and in which status. The page refetches the full data when this
    changes."""
    conn = get_db()
    rows = conn.execute(
        'SELECT id, status, results, track_name, track_slug, item_review '
        'FROM races WHERE session_id = ? ORDER BY id', (session_id,)
    ).fetchall()
    conn.close()
    return jsonify({
        'scores':    _score_version(rows),
        'pending':   [r['id'] for r in rows if r['status'] == 'proposed'],
        'confirmed': [r['id'] for r in rows if r['status'] == 'confirmed'],
        'watcher':   watcher_online(session_id),
    })


@app.route('/sessions/<int:session_id>/data')
@require_kart
def session_data(session_id):
    """Everything the session page needs to redraw its lists without a
    reload: display-ready races and pending races, standings, and the
    fastest-lap callout."""
    conn = get_db(snapshot=True)
    sess = conn.execute('SELECT * FROM sessions WHERE id = ?', (session_id,)).fetchone()
    if not sess:
        conn.close()
        return jsonify({'error': 'Session not found'}), 404
    payload = _session_payload(conn, sess)
    conn.close()
    return jsonify(payload)


def _session_payload(conn, sess):
    """The dict behind a session's /data poll and its export."""
    session_id = sess['id']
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
    next_num = _next_race_number(conn, session_id)
    _annotate_lap_feats(conn, races_display)

    players_list = json.loads(dict(sess).get('players') or '[]')
    standings    = calculate_standings(races_raw, canonical_players=players_list)

    pending_display = [_race_display(r) for r in pending_raw]
    _decorate_pending(pending_display, players_list)

    player_colors = {name: PLAYER_COLORS[i]
                     for i, name in enumerate(players_list[:4])}

    return {
        'scores':        _score_version([*races_raw, *pending_raw]),
        'races':         races_display,
        'pending':       pending_display,
        'standings':     _standings_json(standings),
        'players':       players_list,
        'player_colors': player_colors,
        'fastlap':       _fastest_lap(races_display),
        'drunk_curve':   _drunk_curve(races_display, players_list),
        'fanfare_style': get_setting('fanfare_style', 'takeover'),
        'next_race_num': next_num,
    }


@app.route('/sessions/<int:session_id>/races', methods=['POST'])
@require_kart
def add_race(session_id):
    data       = request.get_json(silent=True) or {}
    track_name = data.get('track_name', '').strip()
    track_slug = data.get('track_slug', '').strip()
    results    = data.get('results', {})

    if not track_name:
        return jsonify({'error': 'Track name is required'}), 400

    error = _validate_results(results)
    if error:
        return jsonify({'error': error}), 400
    results.pop('timing', None)  # Only the watcher supplies timing metadata.
    conn = get_db(write=True)
    existing_players, conflict = _race_roster(conn, session_id, results)
    if conflict:
        conn.close()
        return conflict
    next_num = _next_race_number(conn, session_id)

    conn.execute(
        'INSERT INTO races (session_id, race_num, track_name, track_slug, results, confirmed_at) '
        'VALUES (?,?,?,?,?,?)',
        (session_id, next_num, track_name, track_slug, json.dumps(results),
         _now_precise())
    )

    _cancel_final_crown(conn, session_id)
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


@app.route('/sessions/<int:session_id>/races/<int:race_id>', methods=['PATCH'])
@require_kart
def update_race(session_id, race_id):
    """Fix a confirmed race in place: the track, the finishing order,
    DQs and penalties. The race keeps its number, and any lap times
    captured with it. (A captured race can also be reopened for a full
    review against its frame; this is the only way to fix one that
    was entered by hand.)"""
    data       = request.get_json(silent=True) or {}
    track_name = (data.get('track_name') or '').strip()
    track_slug = (data.get('track_slug') or '').strip()
    results    = data.get('results')

    conn = get_db(write=True)
    race = conn.execute(
        'SELECT * FROM races WHERE id = ? AND session_id = ?',
        (race_id, session_id)).fetchone()
    if not race:
        conn.close()
        return jsonify({'error': 'Race not found'}), 404
    if race['status'] != 'confirmed':
        conn.close()
        return jsonify({'error': 'This race is waiting for review. '
                                 'Confirm it instead'}), 400
    original = json.loads(race['results'])
    if ('previous_deductions' in data and
            data['previous_deductions'] != original.get('drink_deductions', {})):
        conn.close()
        return jsonify({'error': 'Drink penalties changed. Reopen this race to see them.'}), 409
    if 'drink_deductions' in data:
        # The shortcut edits only the deductions. Never reopen the race
        # or overwrite a corrected track/order with an older copy.
        track_name, track_slug = race['track_name'], race['track_slug']
        results = {**original, 'drink_deductions': data['drink_deductions']}
    if not track_name:
        conn.close()
        return jsonify({'error': 'Track name is required'}), 400
    if not isinstance(results, dict) or not results.get('places'):
        conn.close()
        return jsonify({'error': 'A finishing order is required'}), 400

    results.pop('timing', None)
    if original.get('timing'):
        results['timing'] = original['timing']
    error = _validate_results(results, original)
    if error:
        conn.close()
        return jsonify({'error': error}), 400
    existing_players, conflict = _race_roster(conn, session_id, results)
    if conflict:
        conn.close()
        return conflict

    conn.execute(
        'UPDATE races SET track_name = ?, track_slug = ?, results = ? '
        'WHERE id = ?',
        (track_name, track_slug, json.dumps(results), race_id))

    if results != original:
        _cancel_final_crown(conn, session_id)
    conn.commit()

    races_raw = conn.execute(
        "SELECT results FROM races WHERE session_id = ? "
        "AND status = 'confirmed' ORDER BY race_num",
        (session_id,)).fetchall()
    standings = calculate_standings(races_raw,
                                    canonical_players=existing_players)
    conn.close()
    return jsonify({
        'success':   True,
        'race_num':  race['race_num'],
        'standings': _standings_json(standings),
        'players':   existing_players,
    })


def _remove_race(conn, session_id, race_id):
    """Delete a race and its capture files, renumber the session's
    numbered races (including reopened ones), and commit."""
    deleted = conn.execute('SELECT status FROM races WHERE id = ? AND session_id = ?',
                           (race_id, session_id)).fetchone()
    if not deleted:
        conn.rollback()
        return
    conn.execute('DELETE FROM races WHERE id = ?', (race_id,))
    if deleted['status'] == 'confirmed':
        _cancel_final_crown(conn, session_id)
    for path in (capture_image_path(race_id), track_hint_path(race_id)):
        try:
            os.remove(path)
        except OSError:
            pass  # manual race, or the file was never sent
    remaining = conn.execute(
        "SELECT id FROM races WHERE session_id = ? AND race_num > 0 "
        "ORDER BY race_num",
        (session_id,)
    ).fetchall()
    for i, row in enumerate(remaining, 1):
        conn.execute('UPDATE races SET race_num = ? WHERE id = ?',
                     (i, row['id']))
    conn.commit()


@app.route('/sessions/<int:session_id>/races/<int:race_id>', methods=['DELETE'])
@require_kart
def delete_race(session_id, race_id):
    conn = get_db(write=True)
    _remove_race(conn, session_id, race_id)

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
@require_kart
def plan_preview():
    """The planner's answer for a head count and a Switch count, for
    the new-night modal: ?players=13&switches=2&capture=1&races=3, plus
    mode=rotation (and ranking=average|total) for a casual night."""
    try:
        players  = int(request.args.get('players', 0))
        switches = int(request.args.get('switches', 1))
        capture  = int(request.args.get('capture', 0))
        if request.args.get('mode') == 'rotation':
            plan = planner.plan_rotation(
                players, switches=switches, capture=capture,
                races_per_round=int(request.args.get('races', 2)),
                ranking=request.args.get('ranking', 'average'))
        else:
            plan = planner.plan_tournament(
                players, switches=switches, capture=capture,
                races_per_heat=int(request.args.get('races', 3)),
                final_races=int(request.args['final_races'])
                if 'final_races' in request.args else None)
    except planner.PlanError as exc:
        return jsonify({'error': str(exc)}), 400
    except (TypeError, ValueError):
        return jsonify({'error': 'Counts must be numbers'}), 400
    return jsonify(plan)


def _integer_or_zero(value):
    # Accept integer strings from forms without truncating fractional JSON numbers.
    try:
        return int(str(value))
    except ValueError:
        return 0


def _race_count(value, label):
    value = _integer_or_zero(value)
    if not 2 <= value <= 6:
        raise ValueError(f'{label} must be 2-6')
    return value


def _switch_number(value, switches):
    value = _integer_or_zero(value)
    if not 1 <= value <= switches:
        raise ValueError(f'This tournament has Switches 1-{switches}')
    return value


def _tournament_counts(data, existing=None):
    heat_default = existing['races_per_heat'] if existing else 3
    heats = _race_count(data.get('races_per_heat', heat_default), 'Races per heat')
    final_default = existing['final_races'] if existing else heats
    return heats, _race_count(data.get('final_races', final_default), 'Grand Final races')


@app.route('/tournaments', methods=['POST'])
@require_kart
def create_tournament():
    """Create a tournament and one session per group. Body:
    {name, races_per_heat, final_races, switches, capture_switches,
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
    if not name:
        return jsonify({'error': 'Tournament name is required'}), 400
    if not 1 <= len(groups_in) <= planner.MAX_GROUPS:
        return jsonify({'error': 'A tournament needs '
                                 f'1-{planner.MAX_GROUPS} groups'}), 400
    try:
        races_per_heat, final_races = _tournament_counts(data)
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
        ' capture_switches, final_races) VALUES (?, ?, ?, ?, ?, ?)',
        (name, races_per_heat, 'final' if final_only else 'group',
         switches, capture, final_races))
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
@require_kart
def update_tournament(tournament_id):
    """Edit a tournament after creation: rename it (child session names
    follow), change the race counts, change how many Switches (and
    capture sticks) are in play, or fix player-name typos. A rename
    propagates everywhere the name is stored, rosters, characters,
    recorded race results, lap/total times, and the champion. Group
    membership and seat order stay fixed (that is the draw)."""
    data = request.get_json(silent=True) or {}
    conn = get_db(write=True)
    trow = conn.execute('SELECT * FROM tournaments WHERE id = ?',
                        (tournament_id,)).fetchone()
    if not trow or _is_night(trow):
        conn.close()
        return jsonify({'error': 'Tournament not found'}), 404
    if trow['ceremony']:
        conn.close()
        return jsonify({'error': 'Finish the awards before editing the tournament'}), 409
    children = _tournament_children(conn, tournament_id)

    new_name = trow['name']
    if 'name' in data:
        new_name = (data.get('name') or '').strip()
        if not new_name:
            conn.close()
            return jsonify({'error': 'Tournament name is required'}), 400

    try:
        rph, final_races = _tournament_counts(data, trow)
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
        if mapping:
            _rename_in_races(conn, c['id'], rn)

    champion = rn(trow['champion']) if trow['champion'] else ''
    conn.execute(
        'UPDATE tournaments SET name = ?, races_per_heat = ?, champion = ?, '
        'switches = ?, capture_switches = ?, final_races = ? WHERE id = ?',
        (new_name, rph, champion, switches, capture, final_races, tournament_id))
    # A Switch that went home takes its heats with it: each one joins
    # the back of the shortest remaining queue.
    for c in children:
        if c['switch_num'] > switches:
            _seat_heat(conn, tournament_id, c['id'],
                       _quietest_switch(conn, tournament_id, switches))
    conn.commit()
    conn.close()
    return jsonify({'success': True})


def _rename_in_races(conn, session_id, rn):
    """Apply a name-mapping function to everything a session's races
    store names in: results, lap times and total times."""
    for race in conn.execute(
            'SELECT id, results, lap_times, total_times, item_review FROM races '
            'WHERE session_id = ?', (session_id,)).fetchall():
        res = json.loads(race['results'] or '{}')
        res['places']    = {k: rn(v) for k, v
                            in (res.get('places') or {}).items()}
        res['dqs']       = [rn(x) for x in (res.get('dqs') or [])]
        res['penalties'] = {rn(k): v for k, v
                            in (res.get('penalties') or {}).items()}
        if res.get('timing'):
            holes = res['timing']['holes']
            res['timing']['holes'] = {rn(k): v for k, v in holes.items()}
        if 'drink_deductions' in res:
            res['drink_deductions'] = {rn(k): v for k, v in res['drink_deductions'].items()}
        updates = {'results': json.dumps(res)}
        if race['item_review']:
            review = json.loads(race['item_review'])
            if 'players' in review:
                review['players'] = [rn(name) for name in review['players']]
                updates['item_review'] = json.dumps(review)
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


def _seat_heat(conn, tournament_id, session_id, switch):
    """Move a heat to the back of a Switch's queue."""
    last = conn.execute(
        'SELECT COALESCE(MAX(play_order), 0) AS m FROM sessions '
        'WHERE tournament_id = ? AND switch_num = ? AND id != ?',
        (tournament_id, switch, session_id)).fetchone()['m']
    conn.execute('UPDATE sessions SET switch_num = ?, play_order = ? '
                 'WHERE id = ?', (switch, last + 1, session_id))
    with _watcher_lock:
        for key, (sid, seen) in list(_watcher_seen.items()):
            if sid == session_id and isinstance(key, tuple):
                _watcher_seen[key] = (None, seen)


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
@require_kart
def tournament_move_heat(tournament_id, session_id):
    """Move a heat (a group or the final) to another Switch: body
    {switch}. It joins the back of that Switch's queue, so moving a
    waiting heat onto a free Switch makes it the one playing there."""
    data = request.get_json(silent=True) or {}
    conn = get_db(write=True)
    trow = conn.execute(
        "SELECT switches FROM tournaments WHERE id = ? "
        "AND kind = 'tournament'", (tournament_id,)).fetchone()
    sess = conn.execute(
        'SELECT id, switch_num FROM sessions WHERE id = ? '
        'AND tournament_id = ?', (session_id, tournament_id)).fetchone()
    if not trow or not sess:
        conn.close()
        return jsonify({'error': 'Heat not found'}), 404
    try:
        switch = _switch_number(data.get('switch'), trow['switches'])
    except ValueError as exc:
        conn.close()
        return jsonify({'error': str(exc)}), 400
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
    conn = get_db(snapshot=True)
    trow = conn.execute('SELECT * FROM tournaments WHERE id = ?',
                        (tournament_id,)).fetchone()
    if not trow:
        conn.close()
        return redirect(url_for('index'))
    if _is_night(trow):
        conn.close()
        return redirect(url_for('night_detail', night_id=tournament_id))
    overview = _tournament_overview(conn, trow)
    conn.close()
    return render_template('tournament.html', tournament=overview)


@app.route('/tournaments/<int:tournament_id>/state')
@require_auth
def tournament_state(tournament_id):
    """Cheap poll target for the tournament page, mirroring
    session_state across every child session. The page refetches the
    full overview when any of this changes."""
    conn = get_db(snapshot=True)
    trow = conn.execute(
        "SELECT status, ceremony, switches, capture_switches, races_per_heat, final_races "
        "FROM tournaments WHERE id = ? AND kind = 'tournament'",
        (tournament_id,)).fetchone()
    if not trow:
        conn.close()
        return jsonify({'error': 'Tournament not found'}), 404
    sessions = {}
    for child in conn.execute(
            'SELECT id, switch_num, play_order FROM sessions '
            'WHERE tournament_id = ?', (tournament_id,)).fetchall():
        sid  = child['id']
        rows = conn.execute(
            'SELECT id, status, results, track_name, track_slug, item_review '
            'FROM races WHERE session_id = ? ORDER BY id', (sid,)).fetchall()
        sessions[sid] = {
            'scores':    _score_version(rows),
            'pending':   [r['id'] for r in rows if r['status'] == 'proposed'],
            'confirmed': [r['id'] for r in rows if r['status'] == 'confirmed'],
            'watcher':   watcher_online(sid),
            'switch':    child['switch_num'],
            'order':     child['play_order'],
        }
    conn.close()
    return jsonify({'status': trow['status'], 'sessions': sessions,
                    # Changes on every step or pause, so other screens follow.
                    'showing': _show_version(trow['ceremony']),
                    'setup': [trow['switches'], trow['capture_switches'],
                              trow['races_per_heat'], trow['final_races']]})


@app.route('/tournaments/<int:tournament_id>/data')
@require_auth
def tournament_data(tournament_id):
    conn = get_db(snapshot=True)
    trow = conn.execute('SELECT * FROM tournaments WHERE id = ?',
                        (tournament_id,)).fetchone()
    if not trow or _is_night(trow):
        conn.close()
        return jsonify({'error': 'Tournament not found'}), 404
    overview = _tournament_overview(conn, trow)
    conn.close()
    return jsonify(overview)


@app.route('/tournaments/<int:tournament_id>/advance', methods=['POST'])
@require_kart
def tournament_advance(tournament_id):
    """Create the Grand Final session. Body {switch, final_races, players}
    with players in P1-P4 controller order. The client pre-fills the
    computed qualifiers and the admin may swap in any group-stage player
    (that is the tiebreak for a points+wins tie at the cut line)."""
    data  = request.get_json(silent=True) or {}
    picks = [str(p).strip() for p in (data.get('players') or [])
             if str(p).strip()]
    conn = get_db(write=True)
    trow = conn.execute('SELECT * FROM tournaments WHERE id = ?',
                        (tournament_id,)).fetchone()
    if not trow:
        conn.close()
        return jsonify({'error': 'Tournament not found'}), 404
    if trow['status'] != 'group':
        conn.close()
        return jsonify({'error': 'Tournament is not in the group stage'}), 400

    try:
        switch = _switch_number(data.get('switch', 1), trow['switches'])
        final_races = _race_count(data.get('final_races', trow['final_races']),
                                  'Grand Final races')
    except ValueError as exc:
        conn.close()
        return jsonify({'error': str(exc)}), 400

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
         json.dumps(characters), tournament_id, 'final', '', switch, 1))
    conn.execute("UPDATE tournaments SET status = 'final', final_races = ? "
                 "WHERE id = ?", (final_races, tournament_id))
    conn.commit()
    conn.close()
    return jsonify({'success': True})


# One server clock for the host and all spectator displays. Keep the
# chosen champion private until the last card has finished.
AWARD_INTRO_MS = 2200
AWARD_CARD_MS = 4200


def _ceremony_awards(races, players):
    def inputs():
        for row in races:
            results = json.loads(row['results'])
            track = row['track_name'].strip()
            yield {'id': row['id'], 'results': results,
                   'track': '' if _unknown_track(track) else track.casefold(),
                   'lap_times': _parse_laps(row['lap_times']),
                   'item_review': row['item_review'],
                   'finishes': [(_place_num(pos), name) for pos, name in
                                results.get('places', {}).items()]}

    return tournament_awards(inputs(), players)


def _now_ms():
    return int(time.time() * 1000)


def _show_length(show):
    return show['intro'] + len(show['awards']) * show['duration']


def _show_position(show, now=None):
    """Milliseconds into the show. The host can step and pause, so the
    position is kept as `at` measured at server time `anchor` (a show
    saved before stepping existed simply started at 0)."""
    now = _now_ms() if now is None else now
    at = show.get('at', 0)
    if not show.get('paused'):
        at += now - show.get('anchor', show['started'])
    return max(0, min(at, _show_length(show)))


def _public_ceremony(raw):
    if raw:
        show = json.loads(raw)
        return {'awards': show['awards'], 'started': show['started'],
                'elapsed': _show_position(show),
                'paused': bool(show.get('paused')),
                'replay': bool(show.get('replay')),
                'intro': show['intro'], 'duration': show['duration']}


def _new_show(conn, tournament_id, champion, replay=False):
    """A fresh awards show from every confirmed race of the tournament."""
    rows = conn.execute(
        'SELECT r.* FROM races r JOIN sessions s ON r.session_id = s.id '
        "WHERE s.tournament_id = ? AND r.status = 'confirmed'", (tournament_id,))
    roster = [p for child in _tournament_children(conn, tournament_id)
              for p in json.loads(child['players'])]
    awards = _ceremony_awards(rows, roster)
    started = _now_ms()
    show = dict(awards=awards, champion=champion, started=started,
                intro=AWARD_INTRO_MS, duration=AWARD_CARD_MS,
                anchor=started, at=0, paused=False, replay=replay)
    show['ends'] = started + _show_length(show)
    return show


def _show_version(raw):
    if not raw:
        return ''
    show = json.loads(raw)
    return f"{show['started']}:{show.get('anchor', 0)}:{show.get('paused', False)}"


def _cancel_final_crown(conn, session_id):
    """Invalidate the old choice in the same transaction that changes a
    confirmed final. The timer only settles its own exact snapshot."""
    conn.execute(
        "UPDATE tournaments SET ceremony = '' WHERE ceremony != '' AND id = "
        "(SELECT tournament_id FROM sessions WHERE id = ? AND stage = 'final')",
        (session_id,))


def _finish_ceremony(conn, tournament_id, raw):
    """The exact snapshot guards against skip, undo, and a later re-crown.
    A replay only ends the show: the champion was settled long ago."""
    show = json.loads(raw)
    if show.get('replay'):
        changed = conn.execute(
            "UPDATE tournaments SET ceremony = '' WHERE id = ? AND ceremony = ?",
            (tournament_id, raw)).rowcount
    else:
        changed = conn.execute(
            "UPDATE tournaments SET status = 'complete', champion = ?, ceremony = '' "
            "WHERE id = ? AND status = 'final' AND ceremony = ?",
            (show['champion'], tournament_id, raw)).rowcount
    conn.commit()
    if changed:
        bump_change()


def _schedule_crown(tournament_id, raw):
    """Independent of browser tabs. Startup resumes pending shows and
    immediately settles any that expired while the app was offline."""
    def finish():
        conn = get_db()
        try:
            _finish_ceremony(conn, tournament_id, raw)
        finally:
            conn.close()

    ends = json.loads(raw).get('ends')
    if ends is None:
        return   # paused: the host's next step schedules it again
    remaining = ends / 1000 - time.time()
    if remaining <= 0:
        finish()
    else:
        timer = threading.Timer(remaining, finish)
        timer.daemon = True
        timer.start()


@app.route('/tournaments/<int:tournament_id>/complete', methods=['POST'])
@require_kart
def tournament_complete(tournament_id):
    """Crown the champion: the final's standings leader, or an explicit
    {champion} override naming one of the finalists."""
    data = request.get_json(silent=True) or {}
    conn = get_db(write=True)
    trow = conn.execute('SELECT * FROM tournaments WHERE id = ?',
                        (tournament_id,)).fetchone()
    if not trow:
        conn.close()
        return jsonify({'error': 'Tournament not found'}), 404
    if trow['status'] != 'final':
        conn.close()
        return jsonify({'error': 'There is no grand final to complete'}), 400
    if trow['ceremony']:
        show = json.loads(trow['ceremony'])
        if data.get('skip') == show['started']:
            _finish_ceremony(conn, tournament_id, trow['ceremony'])
        conn.close()
        return jsonify({'success': True})
    if 'skip' in data:
        conn.close()
        return jsonify({'error': 'No awards in progress'}), 409
    final = conn.execute(
        "SELECT * FROM sessions WHERE tournament_id = ? AND stage = 'final'",
        (tournament_id,)).fetchone()
    if not final:
        conn.close()
        return jsonify({'error': 'There is no grand final to complete'}), 400
    races = conn.execute(
        "SELECT * FROM races WHERE session_id = ? AND status = 'confirmed' ORDER BY race_num",
        (final['id'],)).fetchall()
    if not races:
        conn.close()
        return jsonify({'error': 'The final has no confirmed races yet'}), 400

    players  = json.loads(final['players'] or '[]')
    standings = calculate_standings(races, canonical_players=players)
    if 'standings' in data and data['standings'] != _standings_json(standings):
        conn.close()
        return jsonify({'error': 'Standings changed. Check the final before crowning.'}), 409
    override = (data.get('champion') or '').strip()
    if override:
        champion = next((p for p in players
                         if p.lower() == override.lower()), None)
        if not champion:
            conn.close()
            return jsonify({'error': f'{override} is not a finalist'}), 400
    else:
        if not standings:
            conn.close()
            return jsonify({'error': 'No readable results in the final '
                                     'yet. Check its races'}), 400
        champion = standings[0][0]

    if data.get('preshow'):
        raw = json.dumps(_new_show(conn, tournament_id, champion))
        conn.execute('UPDATE tournaments SET ceremony = ? WHERE id = ?',
                     (raw, tournament_id))
        conn.commit()
        conn.close()
        _schedule_crown(tournament_id, raw)
        return jsonify({'success': True})

    conn.execute(
        "UPDATE tournaments SET status = 'complete', champion = ? "
        'WHERE id = ?', (champion, tournament_id))
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'champion': champion})


@app.route('/tournaments/<int:tournament_id>/awards', methods=['POST'])
@require_kart
def tournament_awards_control(tournament_id):
    """The host steers the awards show: {action: 'prev' | 'next' |
    'pause' | 'resume' | 'skip', started} while it plays, or
    {action: 'replay'} to play it again after the crowning. Every screen
    follows, since they all read the show's position from here."""
    data = request.get_json(silent=True) or {}
    action = data.get('action')
    conn = get_db(write=True)
    try:
        trow = conn.execute(
            "SELECT * FROM tournaments WHERE id = ? AND kind = 'tournament'",
            (tournament_id,)).fetchone()
        if not trow:
            return jsonify({'error': 'Tournament not found'}), 404

        if action == 'replay':
            if trow['status'] != 'complete' or not trow['champion']:
                return jsonify({'error': 'Crown a champion first'}), 400
            if trow['ceremony']:
                return jsonify({'error': 'The awards are already playing'}), 409
            raw = json.dumps(_new_show(conn, tournament_id, trow['champion'],
                                       replay=True))
            conn.execute('UPDATE tournaments SET ceremony = ? WHERE id = ?',
                         (raw, tournament_id))
            conn.commit()
            _schedule_crown(tournament_id, raw)
            return jsonify({'success': True})

        if action not in ('prev', 'next', 'pause', 'resume', 'skip'):
            return jsonify({'error': 'Unknown awards action'}), 400
        # A click from a screen showing an older show must not steer a new one.
        if not trow['ceremony'] or json.loads(trow['ceremony'])['started'] != data.get('started'):
            return jsonify({'error': 'Those awards are no longer playing'}), 409
        show = json.loads(trow['ceremony'])
        if action == 'skip':
            _finish_ceremony(conn, tournament_id, trow['ceremony'])
            return jsonify({'success': True})

        now = _now_ms()
        at = _show_position(show, now)
        intro, duration, count = show['intro'], show['duration'], len(show['awards'])
        card = -1 if at < intro else min(count - 1, (at - intro) // duration)
        if action == 'prev':
            at = 0 if card < 0 else intro + max(card - 1, 0) * duration
        elif action == 'next':
            if card + 1 >= count:
                _finish_ceremony(conn, tournament_id, trow['ceremony'])
                return jsonify({'success': True})
            at = intro + (card + 1) * duration
        show.update(at=at, anchor=now,
                    paused={'pause': True, 'resume': False}.get(action, show.get('paused', False)))
        show['ends'] = None if show['paused'] else now + _show_length(show) - at
        raw = json.dumps(show)
        conn.execute('UPDATE tournaments SET ceremony = ? WHERE id = ?',
                     (raw, tournament_id))
        conn.commit()
        _schedule_crown(tournament_id, raw)
        return jsonify({'success': True})
    finally:
        conn.close()


@app.route('/tournaments/<int:tournament_id>/uncrown', methods=['POST'])
@require_kart
def tournament_uncrown(tournament_id):
    """Undo a mistaken crowning: back to the final stage with the
    champion cleared. The final session and its races are untouched."""
    conn = get_db()
    trow = conn.execute(
        "SELECT status FROM tournaments WHERE id = ? "
        "AND kind = 'tournament'", (tournament_id,)).fetchone()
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
@require_kart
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
        "UPDATE tournaments SET status = 'group', champion = '', ceremony = '' "
        'WHERE id = ?', (tournament_id,))
    conn.commit()
    conn.close()
    return jsonify({'success': True})


@app.route('/tournaments/<int:tournament_id>', methods=['DELETE'])
@require_kart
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


# ── Casual rotation nights ────────────────────────────────────
# A night with no bracket: every round the planner seats the active
# players across the Switches, and one leaderboard runs over all of it.
# Like a tournament it is a thin layer over ordinary sessions (one per
# table per round), stored in the tournaments table with kind
# 'rotation', so capture, review, laps and the watcher's follow mode
# all work unchanged.

def _is_night(trow):
    return trow['kind'] == 'rotation'


def _get_night(conn, night_id):
    trow = conn.execute('SELECT * FROM tournaments WHERE id = ?',
                        (night_id,)).fetchone()
    return trow if trow and _is_night(trow) else None


def _night_roster(trow):
    """[{name, active}] in the order players joined."""
    try:
        roster = json.loads(trow['roster'] or '[]')
    except (ValueError, TypeError):
        roster = []
    return [{'name': str(p.get('name', '')).strip(),
             'active': bool(p.get('active', True))}
            for p in roster if isinstance(p, dict) and p.get('name')]


def _night_rounds(conn, night_id):
    """A night's table sessions by round: {round_num: [rows by Switch]}."""
    rounds = {}
    for row in conn.execute(
            "SELECT * FROM sessions WHERE tournament_id = ? "
            "AND stage = 'round' ORDER BY round_num, switch_num, id",
            (night_id,)).fetchall():
        rounds.setdefault(row['round_num'], []).append(row)
    return rounds


def _night_history(rounds):
    """Past rounds as planner.plan_round takes them, oldest first."""
    return [[{'switch': s['switch_num'],
              'players': json.loads(s['players'] or '[]')}
             for s in rounds[n]] for n in sorted(rounds)]


def _plan_next_round(trow, roster, rounds):
    """(round number, seating) for the round after the last one. The
    seed is fixed per night and round, so the preview on the page and
    the round that actually starts are the same draw. May raise
    planner.PlanError (fewer than two active players)."""
    number = (max(rounds) if rounds else 0) + 1
    active = [p['name'] for p in roster if p['active']]
    return number, planner.plan_round(
        active, trow['switches'], _night_history(rounds),
        seed=trow['id'] * 1000 + number)


def _round_session_name(night_name, round_num, switch):
    return f'{night_name} - Round {round_num} - Switch {switch}'


def _create_round(conn, trow, number, seating):
    for table in seating['tables']:
        conn.execute(
            'INSERT INTO sessions (name, players, characters, tournament_id,'
            ' stage, group_label, switch_num, play_order, round_num)'
            ' VALUES (?,?,?,?,?,?,?,?,?)',
            (_round_session_name(trow['name'], number, table['switch']),
             json.dumps(table['players']), '{}', trow['id'], 'round', '',
             table['switch'], number, number))


def _night_overview(conn, trow):
    """The dict behind the night page and its /data poll: this round's
    tables, who is sitting out, the next round as it would be drawn
    right now, the roster and the leaderboard."""
    roster    = _night_roster(trow)
    rounds    = _night_rounds(conn, trow['id'])
    round_num = max(rounds) if rounds else 0
    target    = trow['races_per_heat']

    tables = []
    for sess in rounds.get(round_num, []):
        table = _tournament_session_block(conn, sess, target)
        table['capture'] = table['switch'] <= trow['capture_switches']
        tables.append(table)
    playing = {p.lower() for t in tables for p in t['players']}
    bench   = [p['name'] for p in roster
               if p['active'] and p['name'].lower() not in playing]

    # One leaderboard across every table of every round.
    names = [p['name'] for p in roster]
    ids   = [s['id'] for n in rounds for s in rounds[n]]
    races = conn.execute(
        "SELECT * FROM races WHERE status = 'confirmed' AND session_id IN "
        f"({','.join('?' * len(ids))}) ORDER BY id", ids).fetchall() \
        if ids else []
    standings = _standings_json(
        calculate_standings(races, canonical_players=names))
    ranked = {row['player'].lower() for row in standings}
    for name in names:
        if name.lower() not in ranked:
            standings.append({'player': name, 'points': 0, 'wins': 0,
                              'dqs': 0, 'races': 0, 'penalties': 0,
                              'avg_position': None})
    leaderboard = planner.rank_night(standings, trow['ranking'])

    try:
        number, seating = _plan_next_round(trow, roster, rounds)
        upcoming = {'round': number, **seating}
    except planner.PlanError as exc:
        upcoming = {'round': round_num + 1, 'tables': [], 'bench': [],
                    'error': str(exc)}

    rounds_played = {}
    for n in rounds:
        for sess in rounds[n]:
            for name in json.loads(sess['players'] or '[]'):
                rounds_played[name.lower()] = \
                    rounds_played.get(name.lower(), 0) + 1
    sheet = planner.build_rotation_sheet(
        trow['status'], round_num, tables, bench, upcoming,
        winner=trow['champion'])
    return {
        'id':              trow['id'],
        'name':            trow['name'],
        'kind':            'rotation',
        'status':          trow['status'],
        'winner':          trow['champion'],
        'ranking':         trow['ranking'],
        'races_per_round': target,
        'switches':         trow['switches'],
        'capture_switches': trow['capture_switches'],
        'created_at':      trow['created_at'],
        'round':           round_num,
        'tables':          tables,
        'bench':           bench,
        'upcoming':        upcoming,
        'action':          sheet['action'],
        'headline':        sheet['headline'],
        # The latest round can be taken back while nobody has raced it.
        'can_undo':        (trow['status'] == 'playing' and round_num > 1
                            and not any(t['race_count'] or t['pending_count']
                                        for t in tables)),
        'roster': [{'name': p['name'], 'active': p['active'],
                    'playing': p['name'].lower() in playing,
                    'rounds': rounds_played.get(p['name'].lower(), 0)}
                   for p in roster],
        'all_players':     names,
        'leaderboard':     leaderboard,
        'total_races':     len(races),
        'watcher':         any(t['watcher'] for t in tables),
        'history': [{'round': n,
                     'tables': [{'session_id': s['id'],
                                 'switch': s['switch_num'],
                                 'players': json.loads(s['players'] or '[]')}
                                for s in rounds[n]]}
                    for n in sorted(rounds, reverse=True)],
    }


@app.route('/nights', methods=['POST'])
@require_kart
def create_night():
    """Start a casual night and seat its first round. Body: {name,
    players: [{name}], switches, capture_switches, races_per_round,
    ranking}."""
    data = request.get_json(silent=True) or {}
    name = (data.get('name') or '').strip()
    if not name:
        return jsonify({'error': 'A name is required'}), 400
    try:
        races = int(data.get('races_per_round', 2))
    except (TypeError, ValueError):
        races = 0
    if not 1 <= races <= 6:
        return jsonify({'error': 'Races per round must be 1-6'}), 400
    ranking = data.get('ranking', 'average')
    if ranking not in planner.RANKINGS:
        return jsonify({'error': 'Ranking must be average or total'}), 400
    try:
        switches, capture = _switch_counts(data, 2, 1)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400

    roster, seen = [], set()
    for p in data.get('players') or []:
        pname = ((p.get('name') if isinstance(p, dict) else str(p)) or '')
        pname = pname.strip()
        if not pname:
            continue
        if pname.lower() in seen:
            return jsonify({'error': f'Duplicate player: {pname}'}), 400
        seen.add(pname.lower())
        roster.append({'name': pname, 'active': True})
    if not 2 <= len(roster) <= planner.MAX_ROSTER:
        return jsonify({'error': 'A casual night needs '
                                 f'2-{planner.MAX_ROSTER} players'}), 400

    conn = get_db()
    cur = conn.execute(
        'INSERT INTO tournaments (name, races_per_heat, status, switches,'
        ' capture_switches, kind, ranking, roster)'
        " VALUES (?, ?, 'playing', ?, ?, 'rotation', ?, ?)",
        (name, races, switches, capture, ranking, json.dumps(roster)))
    trow = conn.execute('SELECT * FROM tournaments WHERE id = ?',
                        (cur.lastrowid,)).fetchone()
    number, seating = _plan_next_round(trow, roster, {})
    _create_round(conn, trow, number, seating)
    conn.commit()
    conn.close()
    return jsonify({'id': trow['id'],
                    'redirect': url_for('night_detail', night_id=trow['id'])})


@app.route('/nights/<int:night_id>')
@require_auth
def night_detail(night_id):
    # Viewers get the page read-only, like tournaments.
    conn = get_db(snapshot=True)
    trow = _get_night(conn, night_id)
    if not trow:
        conn.close()
        return redirect(url_for('index'))
    overview = _night_overview(conn, trow)
    conn.close()
    return render_template('night.html', night=overview)


@app.route('/nights/<int:night_id>/data')
@require_auth
def night_data(night_id):
    conn = get_db(snapshot=True)
    trow = _get_night(conn, night_id)
    if not trow:
        conn.close()
        return jsonify({'error': 'Night not found'}), 404
    overview = _night_overview(conn, trow)
    conn.close()
    return jsonify(overview)


@app.route('/nights/<int:night_id>/state')
@require_auth
def night_state(night_id):
    """Cheap poll target for the night page: everything that would
    change what it shows. The page refetches /data when this differs."""
    conn = get_db()
    trow = _get_night(conn, night_id)
    if not trow:
        conn.close()
        return jsonify({'error': 'Night not found'}), 404
    sessions = {}
    for row in conn.execute(
            "SELECT id FROM sessions WHERE tournament_id = ?",
            (night_id,)).fetchall():
        sessions[row['id']] = {'pending': [], 'confirmed': [],
                               'watcher': watcher_online(row['id'])}
    rows = conn.execute(
            'SELECT r.id, r.status, r.session_id, r.results, r.track_name, r.track_slug, r.item_review FROM races r '
            'JOIN sessions s ON s.id = r.session_id '
            'WHERE s.tournament_id = ? ORDER BY r.id',
            (night_id,)).fetchall()
    for race in rows:
        key = 'pending' if race['status'] == 'proposed' else 'confirmed'
        sessions[race['session_id']][key].append(race['id'])
    conn.close()
    return jsonify({
        'status': trow['status'],
        'scores': _score_version(rows),
        'setup': [trow['name'], trow['switches'], trow['capture_switches'],
                  trow['races_per_heat'], trow['ranking'], trow['roster']],
        'sessions': sessions,
    })


@app.route('/nights/<int:night_id>', methods=['PATCH'])
@require_kart
def update_night(night_id):
    """Edit a night: {name, races_per_round, switches, capture_switches,
    ranking}, any subset. Switch and race counts apply from the next
    round; the ranking re-sorts the leaderboard at once."""
    data = request.get_json(silent=True) or {}
    conn = get_db()
    trow = _get_night(conn, night_id)
    if not trow:
        conn.close()
        return jsonify({'error': 'Night not found'}), 404

    name = trow['name']
    if 'name' in data:
        name = (data.get('name') or '').strip()
        if not name:
            conn.close()
            return jsonify({'error': 'A name is required'}), 400
    races = trow['races_per_heat']
    if 'races_per_round' in data:
        try:
            races = int(data['races_per_round'])
        except (TypeError, ValueError):
            races = 0
        if not 1 <= races <= 6:
            conn.close()
            return jsonify({'error': 'Races per round must be 1-6'}), 400
    ranking = data.get('ranking', trow['ranking'])
    if ranking not in planner.RANKINGS:
        conn.close()
        return jsonify({'error': 'Ranking must be average or total'}), 400
    try:
        switches, capture = _switch_counts(
            data, trow['switches'], trow['capture_switches'])
    except ValueError as exc:
        conn.close()
        return jsonify({'error': str(exc)}), 400

    conn.execute(
        'UPDATE tournaments SET name = ?, races_per_heat = ?, ranking = ?, '
        'switches = ?, capture_switches = ? WHERE id = ?',
        (name, races, ranking, switches, capture, night_id))
    if name != trow['name']:
        for sess in conn.execute(
                "SELECT id, round_num, switch_num FROM sessions "
                "WHERE tournament_id = ? AND stage = 'round'",
                (night_id,)).fetchall():
            conn.execute(
                'UPDATE sessions SET name = ? WHERE id = ?',
                (_round_session_name(name, sess['round_num'],
                                     sess['switch_num']), sess['id']))
    conn.commit()
    conn.close()
    return jsonify({'success': True})


@app.route('/nights/<int:night_id>/rounds', methods=['POST'])
@require_kart
def night_next_round(night_id):
    """Seat and start the next round with whoever is active right now."""
    conn = get_db()
    trow = _get_night(conn, night_id)
    if not trow:
        conn.close()
        return jsonify({'error': 'Night not found'}), 404
    if trow['status'] != 'playing':
        conn.close()
        return jsonify({'error': 'This night has ended. Resume it first'}), 400
    try:
        number, seating = _plan_next_round(
            trow, _night_roster(trow), _night_rounds(conn, night_id))
    except planner.PlanError as exc:
        conn.close()
        return jsonify({'error': str(exc)}), 400
    _create_round(conn, trow, number, seating)
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'round': number, **seating})


@app.route('/nights/<int:night_id>/rounds/latest', methods=['DELETE'])
@require_kart
def night_undo_round(night_id):
    """Take back the latest round while nobody has raced in it (a
    mis-tap, or the roster changed right after it started)."""
    conn = get_db()
    trow = _get_night(conn, night_id)
    if not trow:
        conn.close()
        return jsonify({'error': 'Night not found'}), 404
    rounds = _night_rounds(conn, night_id)
    number = max(rounds) if rounds else 0
    if number <= 1:
        conn.close()
        return jsonify({'error': 'There is no round to take back'}), 400
    ids = [s['id'] for s in rounds[number]]
    raced = conn.execute(
        'SELECT COUNT(*) AS n FROM races WHERE session_id IN '
        f"({','.join('?' * len(ids))})", ids).fetchone()['n']
    if raced:
        conn.close()
        return jsonify({'error': f'Round {number} already has races. '
                                 'Delete them first'}), 400
    for sid in ids:
        conn.execute('DELETE FROM sessions WHERE id = ?', (sid,))
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'round': number - 1})


@app.route('/nights/<int:night_id>/roster', methods=['POST'])
@require_kart
def night_roster(night_id):
    """Change who is in the rotation, from the next round on. Body is
    one of: {add: name}, {name, active: bool} (a break, or back from
    one), {rename: {from, to}} (carried through recorded races)."""
    data = request.get_json(silent=True) or {}
    conn = get_db()
    trow = _get_night(conn, night_id)
    if not trow:
        conn.close()
        return jsonify({'error': 'Night not found'}), 404
    roster = _night_roster(trow)
    by_low = {p['name'].lower(): p for p in roster}

    def fail(message, code=400):
        conn.close()
        return jsonify({'error': message}), code

    if 'add' in data:
        name = (data.get('add') or '').strip()
        if not name:
            return fail('A name is required')
        if name.lower() in by_low:
            return fail(f'{name} is already on the list')
        if len(roster) >= planner.MAX_ROSTER:
            return fail(f'A night holds at most {planner.MAX_ROSTER} players')
        roster.append({'name': name, 'active': True})
    elif 'rename' in data:
        change = data.get('rename') or {}
        frm = (change.get('from') or '').strip()
        to  = (change.get('to') or '').strip()
        if frm.lower() not in by_low:
            return fail(f'{frm} is not on the list')
        if not to:
            return fail('A name is required')
        if to.lower() != frm.lower() and to.lower() in by_low:
            return fail(f'{to} is already on the list')
        old = by_low[frm.lower()]['name']
        by_low[frm.lower()]['name'] = to

        def rn(value):
            return to if str(value).strip().lower() == old.lower() else value

        for sess in conn.execute(
                'SELECT id, players FROM sessions WHERE tournament_id = ?',
                (night_id,)).fetchall():
            players = [rn(p) for p in json.loads(sess['players'] or '[]')]
            conn.execute('UPDATE sessions SET players = ? WHERE id = ?',
                         (json.dumps(players), sess['id']))
            _rename_in_races(conn, sess['id'], rn)
        if trow['champion'].lower() == old.lower():
            conn.execute('UPDATE tournaments SET champion = ? WHERE id = ?',
                         (to, night_id))
    else:
        name = (data.get('name') or '').strip()
        if name.lower() not in by_low:
            return fail(f'{name} is not on the list')
        by_low[name.lower()]['active'] = bool(data.get('active'))

    conn.execute('UPDATE tournaments SET roster = ? WHERE id = ?',
                 (json.dumps(roster), night_id))
    conn.commit()
    conn.close()
    return jsonify({'success': True})


@app.route('/nights/<int:night_id>/end', methods=['POST'])
@require_kart
def night_end(night_id):
    """Call it a night: the leaderboard's leader, under the current
    ranking, is recorded as the winner. Not a tournament title."""
    conn = get_db()
    trow = _get_night(conn, night_id)
    if not trow:
        conn.close()
        return jsonify({'error': 'Night not found'}), 404
    if trow['status'] != 'playing':
        conn.close()
        return jsonify({'error': 'This night has already ended'}), 400
    board = _night_overview(conn, trow)['leaderboard']
    top = next((row for row in board if row['races']), None)
    winner = top['player'] if top else ''
    conn.execute("UPDATE tournaments SET status = 'complete', champion = ? "
                 'WHERE id = ?', (winner, night_id))
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'winner': winner})


@app.route('/nights/<int:night_id>/resume', methods=['POST'])
@require_kart
def night_resume(night_id):
    """One more round after all: reopen an ended night."""
    conn = get_db()
    trow = _get_night(conn, night_id)
    if not trow:
        conn.close()
        return jsonify({'error': 'Night not found'}), 404
    if trow['status'] != 'complete':
        conn.close()
        return jsonify({'error': 'This night is still going'}), 400
    conn.execute("UPDATE tournaments SET status = 'playing', champion = '' "
                 'WHERE id = ?', (night_id,))
    conn.commit()
    conn.close()
    return jsonify({'success': True})


# ── Tournament dashboard (idle monitor) ───────────────────────
# A single, non-scrolling screen for a monitor that sits beside the
# Switches during a tournament: the run sheet, the standings, the last
# race and the fastest lap. /dashboard follows whichever tournament is
# running, so the monitor can be left on it across nights.

def _current_tournament(conn):
    """The tournament a wall monitor should show: the newest one. A
    finished tournament keeps its champion on screen until the next one
    is created, and an older tournament abandoned mid-way never takes
    the screen back from a newer one."""
    return conn.execute(
        "SELECT * FROM tournaments WHERE kind = 'tournament' "
        'ORDER BY created_at DESC, id DESC LIMIT 1').fetchone()


def _dashboard_watchers(overview):
    """Switch health is independent of a particular heat or browser tab."""
    targets = {c['num']: c['now'] for c in overview['run_sheet']['switches']}
    now = time.monotonic()
    watchers = []
    with _watcher_lock:
        for num in range(1, overview['switches'] + 1):
            target = targets.get(num)
            beat = _watcher_seen.get((overview['id'], num))
            if (target and target['watcher'] and
                    target['race_count'] + target['pending_count'] < target['races_target']):
                state = 'active'
            elif beat and now - beat[1] < WATCHER_STALE_SECONDS:
                state = 'standby'
            else:
                state = 'offline' if num <= overview['capture_switches'] else 'manual'
            watchers.append({'switch': num, 'state': state})
    return watchers


def _dashboard_recap(displays, blocks):
    """Compare measured splits across all heats and the final. Use raw
    seconds for ties and format only the winning/slowest times."""
    tracks, drinks = {}, {}
    for sid, races in displays.items():
        canonical = {p.lower(): p for p in blocks[sid]['players']}
        for race in races:
            track = race['track_name'].strip()
            if not _unknown_track(track):
                for player, laps in race['lap_times'].items():
                    name = canonical.get(player.strip().lower(), player.strip())
                    for lap in laps:
                        if type(lap) in (int, float) and 0 < lap < math.inf:
                            tracks.setdefault(track, []).append((lap, name))
            for key, amount in _deductions(race['results']).items():
                row = drinks.setdefault(key, {'player': canonical.get(key, key),
                                              'count': 0, 'points': 0})
                row['count'] += 1
                row['points'] += amount

    def record(times, pick):
        value = pick(t for t, _ in times)
        return {'time': _fmt_secs(value),
                'players': sorted({p for t, p in times if t == value}, key=str.lower)}

    return {
        'tracks': [{'track': name, 'fastest': record(times, min),
                    'slowest': record(times, max)} for name, times in tracks.items()],
        'drinks': sorted(drinks.values(), key=lambda d: (
            -d['count'], -d['points'], d['player'].lower())),
    }


def _dashboard_payload(conn, trow):
    """Add confirmed results by heat, watcher health and tournament highlights."""
    overview = _tournament_overview(conn, trow)
    blocks = {b['session_id']: b for b in overview['groups']}
    if overview['final']:
        blocks[overview['final']['session_id']] = overview['final']

    # Confirmation order, so a captured race that sat in review shows
    # as the last race when it is finally confirmed.
    races = conn.execute(
        'SELECT r.* FROM races r JOIN sessions s ON s.id = r.session_id '
        "WHERE s.tournament_id = ? AND r.status = 'confirmed' "
        'ORDER BY r.confirmed_at, r.id', (trow['id'],)).fetchall()

    pending_items = conn.execute(
        'SELECT r.status, r.item_review FROM races r JOIN sessions s ON s.id = r.session_id '
        "WHERE s.tournament_id = ? AND r.status = 'proposed' AND r.item_review != ''",
        (trow['id'],)).fetchall()
    overview['items'] = item_stats.dashboard([*races, *pending_items])

    displays = {sid: [] for sid in blocks}
    for block in blocks.values():
        block['races'] = []
    last_race = None
    for row in races:
        block = blocks[row['session_id']]
        rd = _race_display(row)
        displays[row['session_id']].append(rd)
        colors = block.get('player_colors', {})
        # Same name matching and DQ rule as calculate_standings, so the
        # podium agrees with the standings beside it.
        canon = {p.lower(): p for p in block.get('players', [])}
        res = rd['results'] if isinstance(rd['results'], dict) else {}
        dqs = {d.strip().lower() for d in (res.get('dqs') or [])}
        deductions = _deductions(res)
        timed = {t['name'].strip().lower(): t for t in rd['lap_display']}
        places = []
        for place, name in rd['ordered_places']:
            if not name or not name.strip():
                continue
            name = canon.get(name.strip().lower(), name.strip())
            dq = name.lower() in dqs
            deduction = deductions.get(name.lower(), 0)
            laps = timed.get(name.lower())
            raw = rd['lap_times'].get(laps['name'], []) if laps else []
            # Missing splits have display cells but no numeric time.
            indices = [i for i, (t, _) in enumerate(laps['laps'])
                       if t != 'N/A'] if raw else []
            places.append({'place': place, 'player': name, 'dq': dq,
                           'color': colors.get(name, ''),
                           'deduction': deduction,
                           'points': _race_points(_place_num(place), dq, deduction),
                           # Lap times as the session page shows them,
                           # the race's best lap flagged.
                           'laps': [{'time': t, 'best': best}
                                    for t, best in laps['laps']] if laps else [],
                           'fastest': indices[raw.index(min(raw))] if raw else None,
                           'total': laps['total'] if laps else None})
        title = ('GRAND FINAL' if overview['final'] and
                 row['session_id'] == overview['final']['session_id']
                 else f"GROUP {block.get('label', '')}".strip())
        last_race = {
            'id':        row['id'],
            'session_id': row['session_id'],
            # Sorts in confirmation order; the page flashes only a key
            # newer than any it has shown.
            'order_key': f"{row['confirmed_at']}#{row['id']:010d}",
            'track':     row['track_name'],
            'image_url': rd['image_url'],
            'has_art':   _has_track_art(row['track_slug']),
            'heat':      title,
            'race_num':  row['race_num'],
            'places':    places,
        }
        block['races'].append(last_race)

    for sid, block in blocks.items():
        # Compare against the standings just before the latest confirmation
        # in this heat. A reopened race can have an earlier race number.
        previous = sorted(displays[sid][:-1], key=lambda r: r['race_num'])
        block['previous_order'] = [name for name, _ in calculate_standings(
            previous, canonical_players=block['players'])]
        block['races'].sort(key=lambda race: race['race_num'])

    fastest = None
    for track, rec in course_records(races).items():
        if fastest is None or rec['time'] < fastest['time']:
            fastest = {'track': track, **rec}
    if fastest:
        # A record only if it beats every lap driven on that track
        # outside this tournament; equalling an old record is not one.
        prior = course_records(conn.execute(
            'SELECT r.track_name, r.track_slug, r.lap_times FROM races r '
            'JOIN sessions s ON s.id = r.session_id '
            "WHERE r.status = 'confirmed' AND r.track_name = ? "
            'AND (s.tournament_id IS NULL OR s.tournament_id != ?)',
            (fastest['track'], trow['id'])).fetchall()).get(fastest['track'])
        fastest = {
            'player':    fastest['player'],
            'track':     fastest['track'],
            'time':      _fmt_secs(fastest['time']),
            'seconds':   fastest['time'],
            'image_url': track_image_path(fastest['slug']),
            'all_time':  prior is None or fastest['time'] < prior['time'],
        }

    if overview['status'] == 'complete':
        overview['recap'] = _dashboard_recap(displays, blocks)
        overview['awards'] = _ceremony_awards(races, overview['all_players'])
    overview['watchers'] = _dashboard_watchers(overview)
    overview['last_race'] = last_race
    overview['fastest_lap'] = fastest
    overview['races_done'] = len(races)
    overview['races_total'] = (
        sum(g['races_target'] for g in overview['groups']) +
        overview['final_races'])
    return overview


@app.route('/dashboard')
@app.route('/tournaments/<int:tournament_id>/dashboard')
@require_auth
def tournament_dashboard(tournament_id=None):
    """The idle-monitor view. Without an id it follows the current
    tournament; with one it stays pinned to that tournament."""
    if tournament_id is not None:
        conn = get_db()
        trow = conn.execute('SELECT * FROM tournaments WHERE id = ?',
                            (tournament_id,)).fetchone()
        conn.close()
        if not trow or _is_night(trow):
            return redirect(url_for('tournament_dashboard'))
    return render_template('dashboard.html', pinned_id=tournament_id)


@app.route('/dashboard/data')
@require_auth
def tournament_dashboard_data():
    """Poll target for the dashboard. ?t=<id> pins a tournament;
    otherwise this is whatever _current_tournament picks, so a new
    tournament takes over the screen by itself."""
    conn = get_db(snapshot=True)
    tid = request.args.get('t', type=int)
    trow = (conn.execute("SELECT * FROM tournaments WHERE id = ? "
                         "AND kind = 'tournament'", (tid,)).fetchone()
            if tid else _current_tournament(conn))
    payload = _dashboard_payload(conn, trow) if trow else None
    conn.close()
    # A pinned page whose tournament was deleted says so, rather than
    # promising that the next tournament will appear on its own.
    return jsonify({'tournament': payload,
                    'missing': bool(tid and not trow)})


# ── Capture settings (admin UI) ───────────────────────────────
@app.route('/api/settings/capture-token', methods=['GET'])
@require_admin
def capture_token_info():
    """The capture token and where to point the capture host, for the
    admin settings modal."""
    return jsonify({
        'token': get_capture_token(),
        'env_override': bool(CAPTURE_TOKEN_ENV),
        'export_token': get_setting('export_token'),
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


@app.route('/api/settings/export-token/regenerate', methods=['POST'])
@require_admin
def export_token_regenerate():
    """Replace the export token. The old one stops working at once."""
    token = secrets.token_hex(16)
    set_setting('export_token', token)
    return jsonify({'token': token})


# ── Export API (read-only, for scripts such as a video edit) ──
def _export_sessions(conn, rows):
    return [{**_session_payload(conn, s),
             'id': s['id'], 'name': s['name'], 'created_at': s['created_at'],
             'stage': s['stage'], 'group_label': s['group_label'],
             'characters': json.loads(s['characters'] or '{}')}
            for s in rows]


@app.route('/api/export', methods=['GET'])
@require_export_token
def export_index():
    """What there is to export: every tournament and casual night, and
    the sessions that belong to neither."""
    conn = get_db(snapshot=True)
    tournaments = [dict(r) for r in conn.execute(
        'SELECT id, name, kind, status, champion, created_at '
        'FROM tournaments ORDER BY created_at DESC, id DESC')]
    sessions = [dict(r) for r in conn.execute(
        'SELECT id, name, created_at FROM sessions '
        'WHERE tournament_id IS NULL ORDER BY created_at DESC, id DESC')]
    conn.close()
    return jsonify({'tournaments': tournaments, 'sessions': sessions})


@app.route('/api/export/tournaments/<int:tournament_id>', methods=['GET'])
@require_export_token
def export_tournament(tournament_id):
    """A whole tournament or casual night in one document: the overview
    its page shows, plus every session with its races in full."""
    conn = get_db(snapshot=True)
    trow = conn.execute('SELECT * FROM tournaments WHERE id = ?',
                        (tournament_id,)).fetchone()
    if not trow:
        conn.close()
        return jsonify({'error': 'Tournament not found'}), 404
    overview = (_night_overview if _is_night(trow)
                else _tournament_overview)(conn, trow)
    rows = conn.execute('SELECT * FROM sessions WHERE tournament_id = ? '
                        'ORDER BY id', (tournament_id,)).fetchall()
    sessions = _export_sessions(conn, rows)
    conn.close()
    return jsonify({'overview': overview, 'sessions': sessions,
                    'points': POINTS})


@app.route('/api/export/sessions/<int:session_id>', methods=['GET'])
@require_export_token
def export_session(session_id):
    """One session with its races in full."""
    conn = get_db(snapshot=True)
    rows = conn.execute('SELECT * FROM sessions WHERE id = ?',
                        (session_id,)).fetchall()
    sessions = _export_sessions(conn, rows)
    conn.close()
    if not sessions:
        return jsonify({'error': 'Session not found'}), 404
    return jsonify({**sessions[0], 'points': POINTS})


@app.route('/api/export/captures/<int:race_id>.jpg', methods=['GET'])
@require_export_token
def export_capture(race_id):
    """The frame a race was read from."""
    return send_from_directory(CAPTURES_DIR, f'{race_id}.jpg')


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
    target = trow['races_per_heat']
    if _is_night(trow):
        # A casual night: the table seated on each Switch this round.
        rounds  = _night_rounds(conn, trow['id'])
        current = rounds[max(rounds)] if rounds else []
        if trow['status'] != 'playing':
            current = []
        rows   = {s['id']: s for s in current}
        tables = [_tournament_session_block(conn, s, target) for s in current]
        out = {}
        for switch in range(1, trow['switches'] + 1):
            table = planner.rotation_capture_target(tables, switch)
            out[switch] = (_target_payload(rows[table['session_id']], table)
                           if table else None)
        return out
    children = _tournament_children(conn, trow['id'])
    rows     = {s['id']: s for s in children}
    blocks = [_tournament_session_block(
        conn, s, trow['final_races'] if s['stage'] == 'final' else target)
        for s in children]
    groups   = [b for b in blocks if rows[b['session_id']]['stage'] == 'group']
    finals   = [b for b in blocks if rows[b['session_id']]['stage'] == 'final']
    out = {}
    for switch in range(1, trow['switches'] + 1):
        heat = planner.capture_target(
            trow['status'], groups, finals[0] if finals else None, switch,
            current=current)
        out[switch] = (_target_payload(rows[heat['session_id']], heat)
                       if heat else None)
    return out


def _target_payload(sess, heat):
    """One heat (a group, the final, or a round's table) shaped like a
    /api/capture/sessions entry."""
    players = heat['players']
    if sess['stage'] == 'final':
        title = 'GRAND FINAL'
    elif sess['stage'] == 'round':
        title = f"ROUND {sess['round_num']}"
    else:
        title = f"GROUP {sess['group_label']}"
    return {
        'id': sess['id'], 'name': sess['name'], 'title': title,
        'players': players,
        'player_numbers': {name: i for i, name in enumerate(players, 1)},
        'characters': json.loads(sess['characters'] or '{}'),
        'race_count': heat['race_count'],
        'pending_count': heat['pending_count'],
        'races_target': heat['races_target'],
    }


@app.route('/api/capture/targets', methods=['GET'])
@require_capture_token
def capture_targets():
    """Tournaments a watcher can follow, with what each Switch should
    be capturing right now. A watcher that follows a Switch re-points
    itself as the run sheet moves on, instead of being restarted for
    every heat."""
    conn = get_db(snapshot=True)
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
    # A casual night makes a session per table per round; a watcher
    # follows its Switch through those (see /api/capture/targets), so
    # they stay out of this list.
    rows = conn.execute(
        'SELECT id, name, players, characters, created_at FROM sessions '
        "WHERE stage != 'round' ORDER BY created_at DESC"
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
        conn = get_db(snapshot=True)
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
        # Never light another Switch's badge from a stale session id.
        # A follower changing rosters will report its new id next beat.
        seen = target['id'] if target and current in (None, target['id']) else None
        _watcher_beat((tournament_id, switch), seen)
        conn.close()
        return jsonify({'success': True, 'status': trow['status'],
                        'target': target})
    if not session_id:
        return jsonify({'error': 'session_id is required'}), 400
    try:
        sid = int(session_id)
        _watcher_beat(sid, sid)
    except (TypeError, ValueError):
        return jsonify({'error': 'session_id must be a number'}), 400
    return jsonify({'success': True})


def _unknown_track(value):
    # A slug is an artwork/learning key. It cannot stand in for a name.
    key = re.sub(r'[\W_]+', '', value.lower())
    return key in {'', 'unknown', 'unknowntrack', 'unknownmap', 'unknowncourse',
                   'unrecognized', 'unrecognised', 'na', 'none', 'null'}


def _unclear_order(places):
    """A results panel can have gaps for CPU drivers, but each human
    needs a distinct, readable place."""
    names = [name.strip().lower() for name in places.values()]
    positions = [int(match[1]) if (match := re.fullmatch(
        r'(\d{1,2})(?:st|nd|rd|th)?', place, re.I)) else 0
        for place in places]
    return (not names or not all(names)
            or len(set(names)) != len(names)
            or len(set(positions)) != len(positions)
            or any(pos not in POINTS for pos in positions))


def _capture_timing(results, laps, totals, players):
    """Separate missing splits from measured times. Numeric lists stay
    usable by the record, average and graph code, even after an N/A review."""
    def valid(t):
        return type(t) in (float, int) and 0 < t < math.inf

    expected = results.pop('expected_laps', None)
    results.pop('timing', None)
    # Legacy watchers send no count. Any times prove timing was enabled.
    if expected is None and not laps and not totals:
        return {}, {}, [], False
    # Match timing to the actual finishers even if a name was read
    # with different casing or whitespace. Keep unread players' times.
    names = {p.strip().lower(): p for p in players}
    names.update({p.strip().lower(): p.strip() for p in results['places'].values() if p.strip()})

    def by_player(values):
        if not isinstance(values, dict):
            return {}
        return {names.get(k.strip().lower(), k.strip()): v
                for k, v in values.items() if k.strip()}

    laps, totals = by_player(laps), by_player(totals)
    splits = {name: values for name, values in laps.items() if isinstance(values, list)}
    count = max((len(v) for v in splits.values()), default=0)
    expected_valid = type(expected) is int and 0 < expected <= 99
    mismatch = expected is not None and (not expected_valid or count > expected)
    if expected_valid:
        count = max(count, expected)
    count = max(count, 1)
    clean_laps = {}
    holes = {}
    for name, values in splits.items():
        times = [t for t in values if valid(t)]
        if times:
            clean_laps[name] = times
        if len(times) != len(values):
            holes[name] = [i for i, t in enumerate(values) if not valid(t)]
    clean_totals = {n: t for n, t in totals.items() if valid(t)}
    incomplete = [name for name in names.values() if name and (
        name not in clean_totals or len(clean_laps.get(name, [])) != count)]
    if incomplete:
        results['timing'] = {'laps': count, 'holes': holes}
    return clean_laps, clean_totals, incomplete, mismatch


@app.route('/api/capture/race', methods=['POST'])
@require_capture_token
def capture_race():
    """Receive an auto-captured race. It lands as 'proposed' for admin
    review, or straight as 'confirmed' when auto-confirm is on and
    the track, order and any enabled timing are complete."""
    data        = request.get_json(silent=True) or {}
    session_id  = data.get('session_id')
    results     = data.get('results', {})
    total_times = data.get('total_times', {})
    lap_times   = data.get('lap_times', {})
    track_name  = (data.get('track_name') or '').strip()
    track_slug  = (data.get('track_slug') or '').strip()
    frame_jpeg  = data.get('frame_jpeg') or ''
    track_hint  = data.get('track_hint') or ''
    capture_id  = str(data.get('capture_id') or '').strip()[:64]
    review_note = str(data.get('review_note') or '').strip()[:300]

    if not session_id:
        return jsonify({'error': 'session_id is required'}), 400
    if not isinstance(results, dict) or not isinstance(results.get('places'), dict):
        return jsonify({'error': 'results.places is required'}), 400
    if results.pop('drink_deductions', {}) != {}:
        return jsonify({'error': 'Set drink deductions in the app'}), 400
    places = results['places']
    for pos, name in places.items():
        if not isinstance(name, str):
            places[pos] = ''

    following = 'tournament_id' in data or 'switch' in data
    if following:
        try:
            tournament_id = int(data['tournament_id'])
            switch = int(data['switch'])
        except (KeyError, TypeError, ValueError):
            return jsonify({'error': 'Provide both tournament_id and switch'}), 400

    # A simultaneous retry, review or manual entry must see the result
    # of the previous write before checking capacity or assigning a number.
    conn = get_db(write=True)
    sess = conn.execute('SELECT id, players FROM sessions WHERE id = ?',
                        (session_id,)).fetchone()
    if not sess:
        conn.close()
        return jsonify({'error': 'Session not found'}), 404

    if capture_id:
        # A retry of a post that did arrive (the reply was what got
        # lost): answer as before instead of adding the race again.
        seen = conn.execute(
            'SELECT id, status, item_review FROM races WHERE session_id = ? AND capture_id = ?',
            (session_id, capture_id)).fetchone()
        if seen:
            conn.close()
            return jsonify({'success': True, 'race_id': seen['id'],
                            'status': seen['status'], 'missing_players': [],
                            'review_items': item_stats.load(seen['item_review']).get('status') == 'queued',
                            'duplicate': True})

    if following:
        # Validate the original destination, never redirect a delayed post
        # to today's roster. A lost acknowledgement above is still safe
        # to retry after the Switch has advanced.
        trow = conn.execute('SELECT * FROM tournaments WHERE id = ?',
                            (tournament_id,)).fetchone()
        target = (_switch_targets(conn, trow, current=sess['id']).get(switch)
                  if trow else None)
        if not target or target['id'] != sess['id']:
            conn.close()
            return jsonify({'error': 'This heat is no longer the capture target '
                                     f'for Switch {switch}. Check the run sheet.'}), 409

    # Session players the capture did not see (case-insensitive).
    read_names = {str(n).strip().lower()
                  for n in results.get('places', {}).values()}
    players = json.loads(sess['players'] or '[]')
    roster = {p.strip().lower() for p in players}
    if following:
        timed = {str(p).strip().lower() for times in (lap_times, total_times)
                 if isinstance(times, dict) for p in times}
        if (read_names | timed) - roster - {''}:
            conn.close()
            return jsonify({'error': 'Captured players do not match this heat. '
                                     'Check the controller order.'}), 409
    missing = [p for p in players if p.strip().lower() not in read_names]

    auto_confirm = conn.execute(
        "SELECT 1 FROM settings WHERE key = 'auto_confirm' AND value = '1'"
    ).fetchone() is not None
    # A race with no recognised track waits for review even under
    # auto-confirm. When the name was seen, picking the track once
    # teaches the template and later races on it commit untouched;
    # when it was never seen, the race must not land as Unknown Track.
    unknown_track = _unknown_track(track_name)
    if unknown_track:
        track_name, track_slug = '', ''
    unclear_order = _unclear_order(places) or not read_names <= roster
    lap_times, total_times, incomplete, mismatch = _capture_timing(
        results, lap_times, total_times, players or places.values())
    # The watcher marks derived results (finish order reconstructed
    # from lap timing rather than read off a panel) as needing review.
    if mismatch:
        review_note = (review_note + ' Check the lap count against the recorded splits.').strip()
    needs_review = bool(data.get('needs_review') or review_note)
    status, race_num = 'proposed', 0
    held_because = ''
    if auto_confirm and not (missing or unclear_order or unknown_track
                             or incomplete or needs_review):
        status, race_num = 'confirmed', _next_race_number(conn, session_id)
    elif auto_confirm:
        # Say why auto-confirm let this one wait, on the race card and
        # in the watcher's log.
        reasons = []
        if missing:
            reasons.append(f"{', '.join(missing)} not read off the results")
        if unclear_order:
            reasons.append('check the players and finishing positions')
        if unknown_track and track_hint:
            reasons.append('track not recognised (pick it once and later '
                           'races on it confirm themselves)')
        elif unknown_track:
            reasons.append('no track name was seen (pick the track)')
        if incomplete:
            reasons.append(f"incomplete lap or finish times for {', '.join(incomplete)}")
        if needs_review:
            reasons.append(review_note.rstrip('.') if review_note
                           else 'the watcher asked for a check')
        held_because = 'Auto-confirm held this race: ' + '; '.join(reasons) + '.'
        review_note = held_because[:300]
    elif incomplete:
        review_note = (review_note + ' Incomplete lap or finish times for '
                       + ', '.join(incomplete) + '.').strip()

    item_request = results.pop('item_review', None)
    item_review = item_stats.initial(item_request, players) if capture_id else ''
    cur = conn.execute(
        'INSERT INTO races (session_id, race_num, track_name, track_slug, '
        'results, status, captured, total_times, captured_at, lap_times, '
        'confirmed_at, capture_id, review_note, item_review) '
        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (session_id, race_num, track_name or 'Unknown Track', track_slug,
         json.dumps(results), status, 1, json.dumps(total_times),
         datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
         json.dumps(lap_times),
         _now_precise() if status == 'confirmed' else '', capture_id,
         review_note, item_review)
    )
    race_id = cur.lastrowid
    if status == 'confirmed':
        _cancel_final_crown(conn, session_id)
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
                    'status': status, 'missing_players': missing,
                    'review_items': item_stats.load(item_review).get('status') == 'queued',
                    'held_because': held_because})


@app.route('/api/capture/race/<int:race_id>/items', methods=['POST'])
@require_capture_token
def capture_items(race_id):
    """The original watcher can finish a job after the heat has changed."""
    data = request.get_json(silent=True) or {}
    conn = get_db(write=True)
    try:
        row = conn.execute(
            "SELECT item_review FROM races WHERE id = ? AND captured = 1 "
            "AND capture_id = ? AND item_review != ''",
            (race_id, data.get('capture_id'))).fetchone()
        if not row:
            return jsonify({'error': 'Item review not found'}), 404
        try:
            review = item_stats.transition(json.loads(row['item_review']), data)
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        conn.execute('UPDATE races SET item_review = ? WHERE id = ?',
                     (json.dumps(review), race_id))
        conn.commit()
        return jsonify({'success': True})
    finally:
        conn.close()


# How long after posting the watcher may take a race back. Long enough
# to notice a wrong read on the dashboard, short enough that the token
# cannot be used to rewrite a night's results after the fact.
CAPTURE_UNDO_MINUTES = 15


@app.route('/api/capture/race/<int:race_id>/undo', methods=['POST'])
@require_capture_token
def capture_undo_race(race_id):
    """Take back a race the watcher just posted (the dashboard's undo
    key). Only captured races, and only for a short while after."""
    conn = get_db(write=True)
    race = conn.execute(
        'SELECT id, session_id, captured, captured_at FROM races '
        'WHERE id = ?', (race_id,)).fetchone()
    if not race:
        conn.close()
        return jsonify({'error': 'Race not found'}), 404
    try:
        posted = datetime.strptime(race['captured_at'], '%Y-%m-%d %H:%M:%S')
    except (TypeError, ValueError):
        posted = None
    if (not race['captured'] or posted is None
            or datetime.now() - posted
            > timedelta(minutes=CAPTURE_UNDO_MINUTES)):
        conn.close()
        return jsonify({'error': 'Too late to undo from the watcher; '
                                 'delete it in the app'}), 409
    _remove_race(conn, race['session_id'], race_id)
    conn.close()
    return jsonify({'success': True})


@app.route('/sessions/<int:session_id>/races/<int:race_id>/reopen', methods=['POST'])
@require_kart
def reopen_race(session_id, race_id):
    """Flip a confirmed captured race back to proposed so the review
    flow can fix it, the escape hatch for auto-confirmed races. The
    race keeps its number and returns to the standings on re-confirm."""
    conn = get_db(write=True)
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
    _cancel_final_crown(conn, session_id)
    conn.commit()
    conn.close()
    return jsonify({'success': True})


@app.route('/captures/<int:race_id>.jpg')
@require_auth
def capture_image(race_id):
    """The frame the capture host read a race from."""
    return send_from_directory(CAPTURES_DIR, f'{race_id}.jpg')


@app.route('/sessions/<int:session_id>/races/<int:race_id>/confirm', methods=['POST'])
@require_kart
def confirm_race(session_id, race_id):
    """Commit a proposed race: assign a race number and flip it to
    confirmed. The admin may correct the track or results first."""
    data = request.get_json(silent=True) or {}
    conn = get_db(write=True)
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
    original = json.loads(race['results'])
    if results is None:
        results = original.copy()
    if _unknown_track(track_name):
        conn.close()
        return jsonify({'error': 'Track name is required'}), 400

    error = _validate_results(results, original)
    if error:
        conn.close()
        return jsonify({'error': error}), 400
    existing_players, conflict = _race_roster(conn, session_id, results)
    if conflict:
        conn.close()
        return conflict

    results.pop('timing', None)
    if original.get('timing'):
        results['timing'] = original['timing']
        if data.get('times_na') is True:
            results['timing']['na'] = True

    # A reopened race keeps its number; a fresh proposal gets the next.
    next_num = race['race_num'] or _next_race_number(conn, session_id)

    conn.execute(
        "UPDATE races SET status = 'confirmed', race_num = ?, track_name = ?, "
        "track_slug = ?, results = ?, confirmed_at = ? WHERE id = ?",
        (next_num, track_name, track_slug, json.dumps(results),
         _now_precise(), race_id)
    )

    # The confirmed track names the tooltip crop captured with this race,
    # so the watcher recognises this track by sight from now on.
    learn_track_template(race_id, track_slug)

    _cancel_final_crown(conn, session_id)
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
        w.writerow([
            race['race_num'], race['track_name'],
            pl.get('1st',''), pl.get('2nd',''), pl.get('3rd',''), pl.get('4th',''),
            pl.get('5th',''), pl.get('6th',''), pl.get('7th',''), pl.get('8th',''),
            ', '.join(dqs),
            '; '.join(_penalty_lines(r)),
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
            w.writerow([
                race['race_num'], race['track_name'],
                pl.get('1st',''), pl.get('2nd',''), pl.get('3rd',''), pl.get('4th',''),
                pl.get('5th',''), pl.get('6th',''), pl.get('7th',''), pl.get('8th',''),
                ', '.join(dqs),
                '; '.join(_penalty_lines(r)),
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


# ── Live updates ──────────────────────────────────────────────
# Every successful write bumps a counter; open pages hold an
# EventSource on /events and refresh the moment it moves, instead of
# waiting for their next poll. The polls stay as the fallback. In
# memory: the app is a single process, and a restart just reconnects.
_change = {'version': 0}
_change_cond = threading.Condition()
# Writes that change nothing anyone is looking at.
_QUIET_ENDPOINTS = {'capture_heartbeat', 'login', 'logout'}
EVENTS_STREAM_SECONDS = 300   # then the browser reconnects by itself
EVENTS_PING_SECONDS = 15


def bump_change():
    with _change_cond:
        _change['version'] += 1
        _change_cond.notify_all()


@app.after_request
def _note_change(resp):
    if (request.method in ('POST', 'PATCH', 'PUT', 'DELETE')
            and resp.status_code < 400
            and request.endpoint not in _QUIET_ENDPOINTS):
        bump_change()
    return resp


@app.route('/events')
@require_auth
def live_events():
    """Server-sent events: one `data: <version>` line whenever anything
    changes, a comment ping in between (which also notices a closed
    tab), and a clean end after a few minutes so no thread is held
    forever."""
    def stream():
        with _change_cond:
            seen = _change['version']
        yield f'retry: 3000\ndata: {seen}\n\n'
        deadline = time.monotonic() + EVENTS_STREAM_SECONDS
        while time.monotonic() < deadline:
            with _change_cond:
                _change_cond.wait_for(lambda: _change['version'] != seen,
                                      timeout=EVENTS_PING_SECONDS)
                now = _change['version']
            if now != seen:
                seen = now
                yield f'data: {now}\n\n'
            else:
                yield ': ping\n\n'
    return Response(stream(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache',
                             'X-Accel-Buffering': 'no'})


# ── Recap: one event at a glance ──────────────────────────────
def _place_num(place_str):
    try:
        return int(''.join(c for c in place_str if c.isdigit()))
    except ValueError:
        return None


def _event_recap(conn, session_ids, canonical=None, ranking='points'):
    """Everything the recap page shows for a set of sessions (one plain
    session, or every table of a night or heat of a tournament): the
    podium, awards, records broken, and the tracks played."""
    rows = []
    if session_ids:
        marks = ','.join('?' * len(session_ids))
        rows = conn.execute(
            f"SELECT * FROM races WHERE status = 'confirmed' "
            f"AND session_id IN ({marks}) ORDER BY id",
            list(session_ids)).fetchall()
    races = [_race_display(r) for r in rows]
    _annotate_lap_feats(conn, races)

    standings = calculate_standings(rows, canonical_players=canonical)
    table = []
    for name, st in standings:
        st = dict(st)
        st['player'] = name
        st['avg_points'] = (round(st['points'] / st['races'], 1)
                            if st['races'] else 0)
        table.append(st)
    most_races = max((t['races'] for t in table), default=0)
    for t in table:
        # Same rule as the night's own leaderboard (planner.rank_night):
        # under average ranking, one lucky race does not top the table.
        t['provisional'] = bool(ranking == 'average'
                                and t['races'] * 2 < most_races)
    if ranking == 'average':
        # Averages compared to two places, as rank_night does, so the
        # recap and the night page never disagree on a close call.
        table.sort(key=lambda t: (
            t['provisional'],
            -(round(t['points'] / t['races'], 2) if t['races'] else 0),
            -t['wins'], -t['points']))
    else:
        table.sort(key=lambda t: (-t['points'], -t['wins']))
    for t in table:
        t['score'] = (f"{t['avg_points']} avg" if ranking == 'average'
                      else f"{t['points']} pts")

    awards = []

    def award(icon, title, player, detail):
        awards.append({'icon': icon, 'title': title, 'player': player,
                       'detail': detail})

    if table:
        top = max(table, key=lambda t: (t['wins'], -t['races']))
        if top['wins']:
            award('🏆', 'MOST WINS', top['player'],
                  f"{top['wins']} win{'s' if top['wins'] != 1 else ''}")
    fast = _fastest_lap(races)
    if fast:
        award('⚡', 'FASTEST LAP', fast['player'],
              f"{fast['time']} on {fast['track']}")
    regulars = [t for t in table if t['avg_position']
                and t['races'] * 2 >= most_races]
    if regulars:
        best = min(regulars, key=lambda t: t['avg_position'])
        award('🎯', 'BEST AVERAGE FINISH', best['player'],
              f"avg {best['avg_position']}")

    # Longest run of consecutive race wins, in race order.
    streak, best_streak, holder = {}, 0, None
    for rd in races:
        dqs = {d.lower() for d in rd['results'].get('dqs', [])}
        winner = next((name for pos, name in rd['ordered_places']
                       if _place_num(pos) == 1
                       and name.lower() not in dqs), None)
        for name in list(streak):
            if name != (winner or '').lower():
                streak[name] = 0
        if winner:
            key = winner.lower()
            streak[key] = streak.get(key, 0) + 1
            if streak[key] > best_streak:
                best_streak, holder = streak[key], winner
    if best_streak >= 2:
        award('🔥', 'HOT STREAK', holder, f"{best_streak} wins in a row")

    if table:
        thirsty = max(table, key=lambda t: t['dqs'])
        if thirsty['dqs']:
            award('🍺', 'MOST DQS', thirsty['player'],
                  f"{thirsty['dqs']} DQ{'s' if thirsty['dqs'] != 1 else ''}")

    feats = [f for rd in races for f in rd['feats']]
    records = [f for f in feats if f['kind'] == 'record']
    pbs = [f for f in feats if f['kind'] == 'pb']

    tracks = {}
    for rd in races:
        name = rd['track_name']
        if not name or name == 'Unknown Track':
            continue
        entry = tracks.setdefault(name, {'track': name, 'count': 0,
                                         'slug': rd['track_slug']})
        entry['count'] += 1
    tracks = sorted(tracks.values(), key=lambda t: -t['count'])

    return {
        'race_count': len(races),
        'standings': table,
        'podium': table[:3],
        'podium_from_final': False,
        'awards': awards,
        'records': records,
        'pb_count': len(pbs),
        'tracks': tracks,
        'ranking': ranking,
    }


def _final_podium(conn, tournament_id, champion=''):
    """The top three of a tournament's Grand Final, champion first, or
    [] before the final has a confirmed race. A tournament is decided
    by its final, so its recap podium comes from here and not from the
    points of every heat added together: a finalist with a big group
    stage could otherwise out-total the champion."""
    final = conn.execute(
        "SELECT id, players FROM sessions WHERE tournament_id = ? "
        "AND stage = 'final'", (tournament_id,)).fetchone()
    if not final:
        return []
    rows = conn.execute(
        "SELECT * FROM races WHERE status = 'confirmed' AND session_id = ? "
        "ORDER BY id", (final['id'],)).fetchall()
    if not rows:
        return []
    standings = calculate_standings(
        rows, canonical_players=json.loads(final['players'] or '[]'))
    ranked = sorted(standings, key=lambda e: (
        e[0].lower() != champion.lower() if champion else False,
        -e[1]['points'], -e[1]['wins']))
    podium = []
    for name, st in ranked[:3]:
        entry = dict(st)
        entry['player'] = name
        entry['score'] = f"{st['points']} pts in the final"
        podium.append(entry)
    return podium


def _render_recap(recap, title, kicker, back_url, date='', champion=''):
    return render_template('recap.html', recap=recap, title=title,
                           kicker=kicker, back_url=back_url, date=date,
                           champion=champion)


@app.route('/sessions/<int:session_id>/recap')
@require_auth
def session_recap(session_id):
    conn = get_db()
    sess = conn.execute('SELECT * FROM sessions WHERE id = ?',
                        (session_id,)).fetchone()
    if not sess:
        conn.close()
        return redirect(url_for('stats'))
    recap = _event_recap(conn, [session_id],
                         canonical=json.loads(sess['players'] or '[]'))
    conn.close()
    return _render_recap(recap, sess['name'], 'GAME NIGHT RECAP',
                         url_for('session_detail', session_id=session_id),
                         date=(sess['created_at'] or '')[:10])


def _tournament_recap(tournament_id, night):
    conn = get_db()
    trow = conn.execute('SELECT * FROM tournaments WHERE id = ?',
                        (tournament_id,)).fetchone()
    if not trow or _is_night(trow) != night:
        conn.close()
        return redirect(url_for('stats'))
    sessions = conn.execute(
        'SELECT id, players FROM sessions WHERE tournament_id = ?',
        (tournament_id,)).fetchall()
    canonical = []
    for row in sessions:
        for name in json.loads(row['players'] or '[]'):
            if name.lower() not in {c.lower() for c in canonical}:
                canonical.append(name)
    recap = _event_recap(conn, [r['id'] for r in sessions],
                         canonical=canonical,
                         ranking=trow['ranking'] if night else 'points')
    champion = (trow['champion'] if not night
                and trow['status'] == 'complete' else '')
    if not night:
        podium = _final_podium(conn, tournament_id, champion)
        if podium:
            recap['podium'] = podium
            recap['podium_from_final'] = True
    conn.close()
    if night:
        return _render_recap(recap, trow['name'], 'CASUAL NIGHT RECAP',
                             url_for('night_detail', night_id=tournament_id),
                             date=(trow['created_at'] or '')[:10])
    return _render_recap(
        recap, trow['name'], 'TOURNAMENT RECAP',
        url_for('tournament_detail', tournament_id=tournament_id),
        date=(trow['created_at'] or '')[:10],
        champion=champion)


@app.route('/nights/<int:night_id>/recap')
@require_auth
def night_recap(night_id):
    return _tournament_recap(night_id, night=True)


@app.route('/tournaments/<int:tournament_id>/recap')
@require_auth
def tournament_recap(tournament_id):
    return _tournament_recap(tournament_id, night=False)


# ── Tracks ────────────────────────────────────────────────────
@app.route('/tracks')
@require_auth
def tracks_index():
    """Every track ever raced, with play count and course record."""
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM races WHERE status = 'confirmed' "
        "AND track_name != 'Unknown Track'").fetchall()
    conn.close()
    records = course_records(rows)
    tracks = {}
    for race in rows:
        entry = tracks.setdefault(race['track_name'], {
            'track': race['track_name'], 'slug': race['track_slug'],
            'count': 0, 'record': None})
        entry['count'] += 1
        entry['slug'] = entry['slug'] or race['track_slug']
    for name, rec in records.items():
        if name in tracks:
            tracks[name]['record'] = {'time': _fmt_secs(rec['time']),
                                      'player': rec['player']}
    listing = sorted(tracks.values(), key=lambda t: (-t['count'], t['track']))
    return render_template('tracks.html', tracks=listing)


@app.route('/tracks/<path:track_name>')
@require_auth
def track_detail(track_name):
    conn = get_db()
    rows = conn.execute(
        "SELECT r.*, s.name AS session_name, s.created_at AS session_date "
        "FROM races r JOIN sessions s ON s.id = r.session_id "
        "WHERE r.status = 'confirmed' AND lower(r.track_name) = ? "
        "ORDER BY r.id", (track_name.lower(),)).fetchall()
    conn.close()
    if not rows:
        return render_template('track.html', track=track_name,
                               not_found=True)
    name = rows[-1]['track_name']
    slug = next((r['track_slug'] for r in reversed(rows) if r['track_slug']),
                '')

    # Per player: races, wins, average finish, points per race, best lap.
    players = {}
    for row in rows:
        results = json.loads(row['results'] or '{}')
        dqs = {d.lower() for d in results.get('dqs', [])}
        deductions = _deductions(results)
        for pos, who in results.get('places', {}).items():
            who = (who or '').strip()
            if not who:
                continue
            p = players.setdefault(who.lower(), {
                'player': who, 'races': 0, 'wins': 0, 'points': 0,
                'positions': [], 'best_lap': None, 'dqs': 0})
            p['races'] += 1
            num = _place_num(pos)
            p['points'] += _race_points(num, who.lower() in dqs,
                                        deductions.get(who.lower(), 0))
            if who.lower() in dqs:
                p['dqs'] += 1
            elif num:
                p['positions'].append(num)
                if num == 1:
                    p['wins'] += 1
        for who, laps in _parse_laps(row['lap_times']).items():
            vals = [lap for lap in laps if isinstance(lap, (int, float))]
            if not vals:
                continue
            p = players.setdefault(who.strip().lower(), {
                'player': who.strip(), 'races': 0, 'wins': 0, 'points': 0,
                'positions': [], 'best_lap': None, 'dqs': 0})
            if p['best_lap'] is None or min(vals) < p['best_lap']:
                p['best_lap'] = min(vals)
    table = []
    for p in players.values():
        if not p['races']:
            continue
        pos = p.pop('positions')
        p['avg_position'] = round(sum(pos) / len(pos), 1) if pos else None
        p['avg_points'] = round(p['points'] / p['races'], 1)
        p['best_lap_str'] = _fmt_secs(p['best_lap']) if p['best_lap'] else ''
        table.append(p)
    table.sort(key=lambda p: (-p['wins'], -p['avg_points']))

    # How the course record came down over time.
    # One entry per race that lowered it, and only when the new time
    # reads differently from the last one shown.
    history, best = [], None
    for row in rows:
        race_best = min(((lap, who.strip())
                         for who, laps in _parse_laps(row['lap_times']).items()
                         for lap in laps if isinstance(lap, (int, float))),
                        default=None)
        if race_best is None or (best is not None and race_best[0] >= best):
            continue
        best = race_best[0]
        shown = _fmt_secs(best)
        entry = {'time': shown, 'player': race_best[1],
                 'date': (row['session_date'] or '')[:10],
                 'session': row['session_name']}
        if history and history[-1]['time'] == shown:
            history[-1] = entry
        else:
            history.append(entry)
    history.reverse()

    recent = []
    for row in reversed(rows[-10:]):
        rd = _race_display(row)
        recent.append({'session': row['session_name'],
                       'session_id': row['session_id'],
                       'date': (row['session_date'] or '')[:10],
                       'places': rd['ordered_places']})

    return render_template('track.html', track=name, slug=slug,
                           plays=len(rows), players=table,
                           history=history, recent=recent,
                           first=(rows[0]['session_date'] or '')[:10],
                           last=(rows[-1]['session_date'] or '')[:10],
                           not_found=False)


@app.route('/stats')
@require_auth
def stats():
    conn          = get_db()
    # The groups and final of a tournament, and the tables of a casual
    # night, are that one event: each has its own section below instead
    # of flooding the session breakdown and inflating the count.
    sessions_list = conn.execute("""
        SELECT s.*, COUNT(r.id) as race_count
        FROM sessions s
        LEFT JOIN races r ON r.session_id = s.id AND r.status = 'confirmed'
        WHERE s.tournament_id IS NULL
        GROUP BY s.id
        ORDER BY s.created_at DESC
    """).fetchall()
    all_races = conn.execute(
        "SELECT * FROM races WHERE status = 'confirmed' "
        "ORDER BY session_id, race_num").fetchall()
    every = conn.execute(
        'SELECT * FROM tournaments ORDER BY created_at DESC, id DESC'
    ).fetchall()
    trows = [t for t in every if not _is_night(t)]
    nights_list = []
    for t in every:
        if not _is_night(t):
            continue
        o = _night_overview(conn, t)
        top = next((r for r in o['leaderboard'] if r['races']), None)
        nights_list.append({
            'id': t['id'], 'name': t['name'], 'status': t['status'],
            'date': (t['created_at'] or '')[:10], 'round': o['round'],
            'races': o['total_races'], 'ranking': t['ranking'],
            'leader': top['player'] if top else '',
            'leader_score': (top['avg_points'] if t['ranking'] == 'average'
                             else top['points']) if top else None,
        })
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
                           nights_list=nights_list,
                           total_sessions=(len(sessions_list) + len(trows)
                                           + len(nights_list)),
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
        "AND kind = 'tournament' AND lower(champion) = ? "
        'ORDER BY created_at DESC', (player_name.lower(),)).fetchall()
    event_rows = {t['id']: t for t in conn.execute(
        'SELECT id, name, kind, created_at FROM tournaments').fetchall()}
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
        deduction = _deductions(results).get(pk, 0)
        penalized = pk in pens_set or deduction > 0
        pts       = _race_points(my_pos, dqed, deduction)
        player_races.append({
            'session_id': race['session_id'],
            'race_num':   race['race_num'],
            'track_name': race['track_name'],
            'track_slug': race['track_slug'],
            'position':   my_pos,
            'points':     pts,
            'dqed':       dqed,
            'penalized':  penalized,
            'deduction':  deduction,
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
    avg_position     = (round(sum(valid_positions) / len(valid_positions), 1)
                        if valid_positions else None)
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
        info['avg_position'] = (round(sum(pos) / len(pos), 2)
                                if pos else None)

    qualified = [(n, i) for n, i in track_stats.items()
                 if i['races'] >= 2 and i['avg_position'] is not None]
    if not qualified:
        qualified = [(n, i) for n, i in track_stats.items() if i['avg_position'] is not None]

    # Best first by average finish, more races breaking ties. A track
    # is never both: the worst list only draws on what the best list
    # left over, and only on tracks that really went worse than the
    # last of the best.
    ranked = sorted(qualified,
                    key=lambda x: (x[1]['avg_position'], -x[1]['races']))
    best_tracks  = ranked[:3]
    worst_tracks = [t for t in reversed(ranked[3:])
                    if t[1]['avg_position'] > best_tracks[-1][1]['avg_position']
                    ][:3]
    for _, info in ranked:
        info['avg_position'] = round(info['avg_position'], 1)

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
    for entry in h2h_list:
        entry['ties'] = entry['races'] - entry['wins'] - entry['losses']

    # ── Session history ──
    session_map     = {s['id']: dict(s) for s in all_sessions}
    session_history = {}
    for r in player_races:
        sid = r['session_id']
        s   = session_map.get(sid, {})
        # Every table of a casual night is the one night, and every
        # group plus the final is the one tournament.
        event = event_rows.get(s.get('tournament_id'))
        if event:
            sid = f"event-{event['id']}"
        if sid not in session_history:
            night = bool(event) and event['kind'] == 'rotation'
            if event:
                link = (url_for('night_detail', night_id=event['id'])
                        if night else
                        url_for('tournament_detail',
                                tournament_id=event['id']))
            else:
                link = url_for('session_detail', session_id=r['session_id'])
            session_history[sid] = {
                'session_id': r['session_id'],
                'name':       (event['name'] if event
                               else s.get('name', f'Session {sid}')),
                'created_at': (event['created_at'] if event
                               else s.get('created_at', '')),
                'url':        link,
                # Viewers can open tournaments and nights, not sessions.
                'public':     bool(event),
                'icon':       ('🍻' if night else '🏆') if event else '',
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
        sh['avg_position'] = round(sum(pos) / len(pos), 1) if pos else None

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
                           h2h_has_ties=any(e['ties'] for e in h2h_list),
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
    """54.68 -> '54.7s', 155.56 -> '2:35.6'. Falls back to str()."""
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return str(value)
    if seconds < 60:
        return f'{seconds:.1f}s'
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
    rd['penalty_lines'] = _penalty_lines(rd['results'])
    rd['item_review'] = item_stats.describe(item_stats.load(rd.get('item_review')))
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
    lt = _parse_laps(rd.get('lap_times'))
    rd['lap_times'] = lt
    rd['lap_display'] = []
    timing = rd['results'].get('timing', {})
    # Keep the original lap columns on the pending card too. Otherwise
    # a timed third lap after a missed second looks like lap two.
    show_na = timing.get('na') or (timing and rd.get('status') == 'proposed')
    missing = 'N/A' if timing.get('na') else '—'
    if lt or show_na:
        best = min((lap for laps in lt.values() for lap in laps),
                   default=None)
        order = [name for _, name in rd['ordered_places']]
        for name in dict.fromkeys([*order, *lt, *rd['total_times']]):
            laps = lt.get(name, [])
            if not name or (not laps and not show_na):
                continue
            cells = [(_fmt_secs(lap), lap == best) for lap in laps]
            if show_na:
                for i in timing['holes'].get(name, []):
                    cells.insert(i, (missing, False))
                cells.extend([(missing, False)] * (timing['laps'] - len(cells)))
            rd['lap_display'].append({
                'name': name,
                'laps': cells,
                'total': (_fmt_secs(rd['total_times'][name])
                          if name in rd['total_times'] else missing if show_na else None),
            })
    rd['total_display'] = {name: _fmt_secs(v)
                           for name, v in rd['total_times'].items()}
    return rd


# ── Boot ──────────────────────────────────────────────────────
if __name__ == '__main__':
    init_db()
    app.run(host='0.0.0.0', port=5001, debug=False)
