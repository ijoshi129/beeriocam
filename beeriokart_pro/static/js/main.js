/* ═══════════════════════════════════════════════════════════
   Beerio Kart Pro, main.js
   Vanilla JS only. No frameworks.
   ═══════════════════════════════════════════════════════════ */

// ── State ─────────────────────────────────────────────────────
const STATE = {
  sessionId:       null,
  tracks:          [],
  tracksBySlug:    {},
  players:         [],       // canonical player names for current session
  selectedTrack:   null,
  pendingDeleteId: null,
  deleteType:      'race',   // 'race' | 'session' | 'tournament'
  nextRaceNum:     1,
  editingPendingId: null,    // race id when the modal is confirming a capture
  playerColors:    {},       // name -> results-screen colour (from the server)
};

// ── Toasts ────────────────────────────────────────────────────
// showToast('success' | 'error' | 'info', message). Replaces alert():
// non-blocking, stacks bottom-right, auto-dismisses.
function showToast(kind, message) {
  const container = document.getElementById('toastContainer');
  if (!container) return;
  const icons = { success: '✓', error: '✕', info: '★' };
  const toast = document.createElement('div');
  toast.className = `toast toast-${kind}`;
  const icon = document.createElement('span');
  icon.className = 'toast-icon';
  icon.textContent = icons[kind] || icons.info;
  const text = document.createElement('span');
  text.textContent = message;
  toast.append(icon, text);
  container.appendChild(toast);
  while (container.children.length > 4) container.firstElementChild.remove();
  setTimeout(() => {
    toast.classList.add('leaving');
    toast.addEventListener('animationend', () => toast.remove(), { once: true });
  }, 3800);
}

// Queue a toast to show after a full page navigation (session create).
function queueToast(kind, message) {
  try { sessionStorage.setItem('bk_toast', JSON.stringify({ kind, message })); }
  catch (_) { /* private mode etc., the toast is cosmetic */ }
}

function showQueuedToast() {
  try {
    const raw = sessionStorage.getItem('bk_toast');
    if (!raw) return;
    sessionStorage.removeItem('bk_toast');
    const { kind, message } = JSON.parse(raw);
    showToast(kind, message);
  } catch (_) { /* ignore */ }
}

// Minimal HTML escaping for user-entered names in string templates.
function esc(s) {
  return String(s ?? '')
    .replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;').replaceAll("'", '&#39;');
}

// ── Init ──────────────────────────────────────────────────────
document.addEventListener('DOMContentLoaded', () => {
  // Don't overwrite STATE.sessionId, session.html's extra_js already sets it correctly.
  // On pages without a session (index, stats), it stays null, which is correct.

  showQueuedToast();

  if (window.TRACKS_DATA) {
    window.TRACKS_DATA.forEach(game => {
      game.tracks.forEach(t => {
        t.game    = game.game;
        t.game_id = game.game_id;
        STATE.tracks.push(t);
        STATE.tracksBySlug[t.slug] = t;
      });
    });
  }

  buildTrackDropdown();
  initNewSessionModal();
  attachEventListeners();
});

// ── Event Listeners ───────────────────────────────────────────
function attachEventListeners() {
  const trackSearch = document.getElementById('trackSearch');
  if (trackSearch) {
    trackSearch.addEventListener('input', filterTrackDropdown);
    trackSearch.addEventListener('focus', () => openDropdown());
    trackSearch.addEventListener('keydown', handleTrackSearchKey);
  }

  document.querySelectorAll('.modal-overlay').forEach(overlay => {
    overlay.addEventListener('click', e => {
      if (e.target === overlay) closeAllModals();
    });
  });

  // Enter in session name input submits the new session form
  document.addEventListener('keydown', e => {
    if (e.key === 'Enter') {
      const nsModal = document.getElementById('newSessionModal');
      if (nsModal?.classList.contains('active') &&
          document.activeElement === document.getElementById('sessionNameInput')) {
        // Move to first player input on Enter in the name field
        const firstPlayer = document.querySelector('.player-name-input');
        if (firstPlayer) firstPlayer.focus();
      }
    }
  });
}

// ── Image resolution: local → Mario Wiki API search → placeholder ──
const _wikiCache   = {};
const _wikiQueue   = [];
let   _wikiRunning = false;

function trackImgError(img) {
  const slug = img.dataset.slug || 'unknown';
  img.onerror = null;

  if (img.dataset.wikiResolve !== 'true') {
    img.src = `/track-placeholder/${slug}`;
    return;
  }

  if (_wikiCache[slug]) {
    img.src = _wikiCache[slug];
    return;
  }

  _wikiQueue.push({ img, slug });
  _pumpWikiQueue();
}

async function _pumpWikiQueue() {
  if (_wikiRunning) return;
  _wikiRunning = true;
  while (_wikiQueue.length) {
    const { img, slug } = _wikiQueue.shift();
    if (!img.isConnected) continue;

    const url = await _findWikiImageUrl(slug);
    _wikiCache[slug] = url;
    img.src = url;
    img.onerror = () => { img.src = `/track-placeholder/${slug}`; };

    if (_wikiQueue.length) await new Promise(r => setTimeout(r, 400));
  }
  _wikiRunning = false;
}

async function _findWikiImageUrl(slug) {
  const track = STATE.tracksBySlug[slug];
  if (!track) return `/track-placeholder/${slug}`;

  const clean  = track.name.replace(/\s*\([^)]+\)\s*/g, '').trim();
  const gameId = track.game_id || '';

  const queries = [];
  if (gameId === 'bcp') {
    queries.push(`MK8DBCP ${clean} icon`);
    queries.push(`MK8D BCP ${clean} icon`);
  }
  if (['mk8dx', 'bcp'].includes(gameId)) {
    queries.push(`MK8D ${clean} icon`);
    queries.push(`MK8 ${clean} icon`);
    queries.push(`MK8DX ${clean} icon`);
  }
  queries.push(`${clean} Mario Kart icon`);

  for (const q of queries) {
    try {
      const resp = await fetch(
        `https://www.mariowiki.com/api.php?action=query&list=search` +
        `&srsearch=${encodeURIComponent(q)}&srnamespace=6&srlimit=5` +
        `&format=json&origin=*`,
        { signal: AbortSignal.timeout(7000) }
      );
      if (!resp.ok) continue;
      const data    = await resp.json();
      const results = data?.query?.search || [];
      for (const r of results) {
        const fname = r.title.replace('File:', '');
        if (fname.toLowerCase().includes('icon')) {
          return `https://www.mariowiki.com/Special:Redirect/file/${encodeURIComponent(fname)}`;
        }
      }
    } catch (_) { /* timeout / network error */ }
  }

  return `/track-placeholder/${slug}`;
}

window.trackImgError = trackImgError;

// ── Track Dropdown ────────────────────────────────────────────
function buildTrackDropdown() {
  const list = document.getElementById('trackDropdownList');
  if (!list || !window.TRACKS_DATA) return;

  list.innerHTML = '';
  window.TRACKS_DATA.forEach(game => {
    const header = document.createElement('div');
    header.className   = 'track-group-header';
    header.textContent = `${game.game} (${game.year})`;
    list.appendChild(header);

    game.tracks.forEach(track => {
      const opt = document.createElement('div');
      opt.className    = 'track-option';
      opt.dataset.slug = track.slug;
      opt.dataset.name = track.name;
      opt.dataset.game = game.game;

      const img = document.createElement('img');
      img.dataset.slug = track.slug;
      img.alt          = track.name;
      img.loading      = 'lazy';
      // Local-first: the app downloads every track image at startup and
      // /track-img never 404s. Hotlinking the wiki from here fired ~300
      // remote requests per dropdown open and failed at random.
      img.src = `/track-img/${track.slug}`;

      const info = document.createElement('div');
      info.className = 'track-option-info';

      const nameSpan = document.createElement('span');
      nameSpan.textContent = track.name;

      const gameSpan = document.createElement('span');
      gameSpan.textContent = game.game;
      gameSpan.className   = 'track-option-game';

      info.appendChild(nameSpan);
      info.appendChild(gameSpan);
      opt.appendChild(img);
      opt.appendChild(info);
      opt.addEventListener('click', () => selectTrack(track.slug, track.name, game.game, img.src));
      list.appendChild(opt);
    });
  });
}

function filterTrackDropdown() {
  const query = document.getElementById('trackSearch').value.toLowerCase().trim();
  const list  = document.getElementById('trackDropdownList');
  if (!list) return;

  let currentGroup = null;
  list.querySelectorAll('.track-group-header, .track-option').forEach(el => {
    if (el.classList.contains('track-group-header')) {
      currentGroup = el;
      el.style.display = 'none';
    } else {
      const name = el.dataset.name.toLowerCase();
      const game = el.dataset.game.toLowerCase();
      const show = !query || name.includes(query) || game.includes(query);
      el.style.display = show ? 'flex' : 'none';
      if (show && currentGroup) { currentGroup.style.display = 'block'; currentGroup = null; }
    }
  });

  openDropdown();
}

function openDropdown()  { document.getElementById('trackDropdownList')?.classList.add('open'); }
function closeDropdown() { document.getElementById('trackDropdownList')?.classList.remove('open'); }

function handleTrackSearchKey(e) {
  const list    = document.getElementById('trackDropdownList');
  const visible = [...list.querySelectorAll('.track-option:not([style*="display: none"])')];
  const focused = list.querySelector('.track-option.focused');
  let idx = focused ? visible.indexOf(focused) : -1;

  if (e.key === 'ArrowDown') {
    e.preventDefault();
    if (focused) focused.classList.remove('focused');
    idx = Math.min(idx + 1, visible.length - 1);
    if (visible[idx]) { visible[idx].classList.add('focused'); visible[idx].scrollIntoView({block:'nearest'}); }
  } else if (e.key === 'ArrowUp') {
    e.preventDefault();
    if (focused) focused.classList.remove('focused');
    idx = Math.max(idx - 1, 0);
    if (visible[idx]) { visible[idx].classList.add('focused'); visible[idx].scrollIntoView({block:'nearest'}); }
  } else if (e.key === 'Enter') {
    e.preventDefault();
    if (focused) focused.click();
  } else if (e.key === 'Escape') {
    closeDropdown();
  }
}

document.addEventListener('click', e => {
  if (!e.target.closest('.track-search-wrap')) closeDropdown();
});

function selectTrack(slug, name, game, imgSrc) {
  STATE.selectedTrack = { slug, name, game, imgSrc };

  const trackSearch = document.getElementById('trackSearch');
  if (trackSearch) trackSearch.value = name;
  closeDropdown();

  const preview     = document.getElementById('trackPreviewPanel');
  const previewImg  = document.getElementById('trackPreviewImg');
  const previewName = document.getElementById('trackPreviewName');
  const previewGame = document.getElementById('trackPreviewGame');
  if (preview) {
    previewImg.dataset.slug = slug;
    previewName.textContent = name;
    previewGame.textContent = game;
    previewImg.onerror = null;
    previewImg.src = `/track-img/${slug}`;   // local, never 404s
    preview.classList.add('visible');
  }
}

// ── New Session Modal ─────────────────────────────────────────
function initNewSessionModal() {
  // Build initial player inputs (2 by default)
  const list = document.getElementById('playerInputsList');
  if (!list) return;
  list.innerHTML = '';
  addPlayerInput();
  addPlayerInput();
}

// In-game player colours: Mario Kart World marks P1-P4 with these fixed
// colours on the results screen, which is how auto-capture tells the
// players apart. The chips here mirror them so the mapping is visible.
// Keep in sync with PLAYER_COLORS in app.py.
const PLAYER_COLORS = ['#f5b81d', '#2b6bf3', '#e8442a', '#27b76d'];

// A small coloured square for a player's in-game colour, or '' for
// players beyond P4. Player number = position in the session list.
function playerDot(name) {
  const idx = STATE.players.findIndex(
    p => p.toLowerCase() === (name || '').toLowerCase());
  if (idx < 0 || idx >= PLAYER_COLORS.length) return '';
  const c = PLAYER_COLORS[idx];
  // color drives the glow (box-shadow uses currentColor)
  return `<span class="pdot" style="background:${c}; color:${c}"></span>`;
}

function addPlayerInput() {
  const list = document.getElementById('playerInputsList');
  if (!list) return;

  const existing = list.querySelectorAll('.player-input-row').length;
  if (existing >= 8) return;

  const num = existing + 1;
  const row = document.createElement('div');
  row.className = 'player-input-row';

  row.innerHTML = `
    <span class="player-num">P${num}</span>
    <input type="text" class="form-control player-name-input"
           placeholder="Player ${num} name…"
           maxlength="30" autocomplete="off">
    <button class="btn btn-red player-remove-btn" onclick="removePlayerInput(this)"
            title="Remove player" style="padding:6px 8px; font-size:9px;">✕</button>
  `;
  list.appendChild(row);

  // Renumber all P labels
  renumberPlayerInputs();

  // Focus new input
  const inp = row.querySelector('.player-name-input');
  if (inp) inp.focus();
}

function removePlayerInput(btn) {
  const list = document.getElementById('playerInputsList');
  if (!list) return;
  if (list.querySelectorAll('.player-input-row').length <= 2) {
    // Keep at least 2 rows; just clear the value instead
    const inp = btn.closest('.player-input-row').querySelector('.player-name-input');
    if (inp) inp.value = '';
    return;
  }
  btn.closest('.player-input-row').remove();
  renumberPlayerInputs();
}

function renumberPlayerInputs() {
  const list = document.getElementById('playerInputsList');
  if (!list) return;
  list.querySelectorAll('.player-input-row').forEach((row, i) => {
    const numEl = row.querySelector('.player-num');
    if (numEl) {
      numEl.textContent = `P${i + 1}`;
      const color = PLAYER_COLORS[i];
      numEl.style.background = color || '';
      numEl.style.color = color ? '#fff' : '';
      numEl.title = color ? `Player ${i + 1}'s colour on the results screen`
                          : '';
    }
    const inp = row.querySelector('.player-name-input');
    if (inp) inp.placeholder = `Player ${i + 1} name…`;
  });
}

function openNewSessionModal() {
  const modal = document.getElementById('newSessionModal');
  if (!modal) return;
  modal.classList.add('active');
  // Reset form
  const nameInput = document.getElementById('sessionNameInput');
  if (nameInput) { nameInput.value = ''; }
  initNewSessionModal();
  setTimeout(() => { if (nameInput) nameInput.focus(); }, 50);
}

function closeNewSessionModal() {
  document.getElementById('newSessionModal')?.classList.remove('active');
}

async function submitNewSession() {
  const nameInput = document.getElementById('sessionNameInput');
  const name = nameInput?.value.trim();
  if (!name) { nameInput?.focus(); return; }

  // Collect player names in row order, the order defines each player's
  // in-game number (P1, P2, …) that auto-capture matches on.
  const seen    = {};
  const players = [];
  document.querySelectorAll('.player-input-row').forEach(row => {
    const pname = row.querySelector('.player-name-input')?.value.trim() || '';
    if (!pname) return;
    const pl = pname.toLowerCase();
    if (!seen[pl]) { seen[pl] = true; players.push({ name: pname }); }
  });

  if (players.length < 2) {
    showToast('error', 'Please enter at least 2 player names!');
    return;
  }

  const btn = document.getElementById('createSessionBtn');
  btn.disabled    = true;
  btn.textContent = 'CREATING…';

  try {
    const resp = await fetch('/sessions', {
      method:  'POST',
      headers: {'Content-Type': 'application/json'},
      body:    JSON.stringify({ name, players }),
    });
    const data = await resp.json();
    if (data.redirect) {
      queueToast('success', `Session "${name}" created. Race on!`);
      window.location.href = data.redirect;
    } else {
      btn.disabled    = false;
      btn.textContent = '▶ CREATE SESSION';
      showToast('error', data.error || 'Something went wrong');
    }
  } catch (err) {
    console.error(err);
    btn.disabled    = false;
    btn.textContent = '▶ CREATE SESSION';
    showToast('error', 'Network error creating session');
  }
}

// ── Rename Session / Tournament (index page) ──────────────────
let _renameSessionId = null;
let _renameType      = 'session';   // 'session' | 'tournament'

function openRenameModal(sessionId, currentName, type = 'session') {
  _renameSessionId = sessionId;
  _renameType      = type;
  const inp = document.getElementById('renameInput');
  if (inp) inp.value = currentName;
  document.getElementById('renameSessionModal')?.classList.add('active');
  setTimeout(() => inp?.focus(), 50);
}

function closeRenameModal() {
  document.getElementById('renameSessionModal')?.classList.remove('active');
  _renameSessionId = null;
  _renameType      = 'session';
}

async function submitRename() {
  const name = document.getElementById('renameInput')?.value.trim();
  const id   = _renameSessionId;
  const type = _renameType;
  if (!name || !id) return;

  // A tournament rename also rebuilds its child session names server-side.
  const url = type === 'tournament' ? `/tournaments/${id}` : `/sessions/${id}`;
  try {
    const resp = await fetch(url, {
      method:  'PATCH',
      headers: {'Content-Type': 'application/json'},
      body:    JSON.stringify({ name }),
    });
    const data = await resp.json();
    if (data.success) {
      // Update card in DOM
      const card = document.querySelector(type === 'tournament'
        ? `[data-tournament-id="${id}"]` : `[data-session-id="${id}"]`);
      if (card) {
        const nameEl = card.querySelector('.session-name');
        if (nameEl) nameEl.textContent = `🏆 ${name}`;
        card.dataset.sessionName = name.toLowerCase();
      }
      closeRenameModal();
      showToast('success', `${type === 'tournament' ? 'Tournament' : 'Session'} renamed to "${name}"`);
    } else {
      showToast('error', data.error || 'Rename failed');
    }
  } catch (err) {
    console.error(err);
    showToast('error', `Network error renaming ${type}`);
  }
}

// ── Delete Session (index page) ───────────────────────────────
function confirmDeleteSession(sessionId, sessionName) {
  STATE.pendingDeleteId = sessionId;
  STATE.deleteType      = 'session';
  const title = document.getElementById('confirmTitle');
  const msg   = document.getElementById('confirmMsg');
  if (title) title.textContent = '🗑️ DELETE SESSION?';
  if (msg)   msg.textContent   = `Delete "${sessionName}" and ALL its races? This cannot be undone.`;
  document.getElementById('confirmOverlay')?.classList.add('active');
}

// ── Tournaments (index page) ──────────────────────────────────
// Creation modal: enter who is here and how many Switches are set up.
// The planner (planner.py, asked through /api/plan) answers with the
// format and the schedule, shown live in the plan box. 🎲 DRAW GROUPS
// then shuffles the players into the groups the plan calls for (≤4
// each, the most the colour capture can read per Switch). Rows drag
// between/within groups; row order inside a group is that Switch's
// P1-P4 controller order.

let _tPlan    = null;   // the planner's answer for the current inputs
let _tPlanSeq = 0;      // drops replies that arrive out of order
let _tPlanTimer = null;

// "With capture" options for a Switch count: 0..switches.
function fillCaptureSelect(selectId, switches, selected) {
  const sel = document.getElementById(selectId);
  if (!sel) return;
  const n    = parseInt(switches, 10) || 1;
  const keep = selected ?? (sel.value === '' ? 1 : parseInt(sel.value, 10));
  sel.innerHTML = '';
  for (let i = 0; i <= n; i++) {
    const label = i === 0 ? 'No capture'
                : i === n && n > 1 ? 'All with capture'
                : `${i} with capture`;
    sel.insertAdjacentHTML('beforeend', `<option value="${i}">${label}</option>`);
  }
  sel.value = String(Math.min(Math.max(keep, 0), n));
}

function tournamentSwitchesChanged() {
  fillCaptureSelect('tournamentCaptureSelect',
                    document.getElementById('tournamentSwitchesSelect')?.value);
  refreshTournamentPlan();
}

function _tournamentSetup() {
  return {
    switches: parseInt(document.getElementById('tournamentSwitchesSelect')?.value, 10) || 1,
    capture:  parseInt(document.getElementById('tournamentCaptureSelect')?.value, 10) || 0,
    races:    parseInt(document.getElementById('tournamentRacesSelect')?.value, 10) || 3,
  };
}

// Ask the planner about the current head count and Switch setup.
// Resolves to the plan, or null (too few players, or an error that is
// already shown in the plan box).
async function fetchTournamentPlan() {
  const seq   = ++_tPlanSeq;
  const count = currentTournamentNames().length;
  const box   = document.getElementById('tPlanBox');
  const show  = html => {
    if (!box) return;
    box.innerHTML = html;
    box.style.display = '';
  };
  if (count < 3) {
    _tPlan = null;
    show('<div class="plan-empty">Add at least 3 players to see the plan.</div>');
    return null;
  }
  const { switches, capture, races } = _tournamentSetup();
  try {
    const resp = await fetch(`/api/plan?players=${count}&switches=${switches}` +
                             `&capture=${capture}&races=${races}`);
    const data = await resp.json();
    if (seq !== _tPlanSeq) return _tPlan;   // a newer request is in flight
    if (!resp.ok) {
      _tPlan = null;
      show(`<div class="plan-empty plan-error">${esc(data.error || 'No plan for that')}</div>`);
      return null;
    }
    _tPlan = data;
    show('<div class="plan-title">📋 THE PLAN</div><ol class="plan-steps">' +
         data.steps.map(step => `<li>${esc(step)}</li>`).join('') + '</ol>' +
         `<div class="plan-total">${data.total_races} races in total</div>`);
    relabelTournamentGroups();
    return data;
  } catch (err) {
    console.error(err);
    if (seq === _tPlanSeq) {
      _tPlan = null;
      show('<div class="plan-empty plan-error">Could not reach the planner.</div>');
    }
    return null;
  }
}

// Debounced, for keystrokes in the player list.
function refreshTournamentPlan() {
  clearTimeout(_tPlanTimer);
  _tPlanTimer = setTimeout(fetchTournamentPlan, 150);
}

function openNewTournamentModal() {
  const modal = document.getElementById('newTournamentModal');
  if (!modal) return;
  modal.classList.add('active');
  const nameInput = document.getElementById('tournamentNameInput');
  if (nameInput) nameInput.value = '';
  const races = document.getElementById('tournamentRacesSelect');
  if (races) races.value = '3';
  const switches = document.getElementById('tournamentSwitchesSelect');
  if (switches) switches.value = '2';
  fillCaptureSelect('tournamentCaptureSelect', 2, 1);
  _tPlan = null;
  const list = document.getElementById('tPlayerInputsList');
  if (list) {
    list.innerHTML = '';
    for (let i = 0; i < 4; i++) addTournamentPlayerInput();
  }
  const cols = document.getElementById('tGroupCols');
  if (cols) cols.innerHTML = '';
  _bindTournamentDrag();
  _bindTournamentInputs();
  refreshTournamentDraw();
  setTimeout(() => nameInput?.focus(), 50);
}

// Live-sync the draw area while player names are typed.
let _tInputsBound = false;
function _bindTournamentInputs() {
  if (_tInputsBound) return;
  _tInputsBound = true;
  document.getElementById('tPlayerInputsList')
    ?.addEventListener('input', refreshTournamentDraw);
  document.getElementById('tournamentRacesSelect')
    ?.addEventListener('change', refreshTournamentPlan);
}

function closeNewTournamentModal() {
  document.getElementById('newTournamentModal')?.classList.remove('active');
}

function addTournamentPlayerInput() {
  const list = document.getElementById('tPlayerInputsList');
  if (!list) return;
  if (list.querySelectorAll('.t-player-row').length >= 16) return;

  const row = document.createElement('div');
  row.className = 'player-input-row t-player-row';
  row.innerHTML = `
    <span class="player-num">·</span>
    <input type="text" class="form-control t-player-name"
           placeholder="Player name…"
           maxlength="30" autocomplete="off">
    <button class="btn btn-red player-remove-btn" onclick="removeTournamentPlayerInput(this)"
            title="Remove player" style="padding:6px 8px; font-size:9px;">✕</button>
  `;
  list.appendChild(row);
  renumberTournamentPlayerInputs();
}

function removeTournamentPlayerInput(btn) {
  const list = document.getElementById('tPlayerInputsList');
  if (!list) return;
  if (list.querySelectorAll('.t-player-row').length <= 2) {
    const inp = btn.closest('.t-player-row')?.querySelector('.t-player-name');
    if (inp) inp.value = '';
  } else {
    btn.closest('.t-player-row').remove();
    renumberTournamentPlayerInputs();
  }
  refreshTournamentDraw();
}

// Plain numbers here, controller order is set by the group draw below,
// not by this list.
function renumberTournamentPlayerInputs() {
  document.querySelectorAll('#tPlayerInputsList .t-player-row').forEach((row, i) => {
    const numEl = row.querySelector('.player-num');
    if (numEl) numEl.textContent = `${i + 1}`;
    const inp = row.querySelector('.t-player-name');
    if (inp) inp.placeholder = `Player ${i + 1} name…`;
  });
}

// Distinct non-empty player names in input order.
function currentTournamentNames() {
  const seen  = new Set();
  const names = [];
  document.querySelectorAll('#tPlayerInputsList .t-player-name').forEach(inp => {
    const n = inp.value.trim();
    if (!n) return;
    const l = n.toLowerCase();
    if (!seen.has(l)) { seen.add(l); names.push(n); }
  });
  return names;
}

// Keeps the draw area and the plan in step with the player list. Up
// to 4 players there is nothing to draw, the single GRAND FINAL column
// renders live from the list (order preserved, drag to reorder) and
// the DRAW GROUPS button stays hidden; from 5 players the button
// takes over.
function refreshTournamentDraw() {
  const names    = currentTournamentNames();
  const controls = document.getElementById('drawControls');
  const cols     = document.getElementById('tGroupCols');
  if (!cols) return;
  if (names.length <= 4) {
    if (controls) controls.style.display = 'none';
    renderSingleFinalColumn(names);
  } else {
    if (controls) controls.style.display = '';
    // A draw only counts while it holds exactly the players on the
    // list: a name added, removed or retyped since makes it stale (as
    // does the auto-rendered single column), so it is cleared rather
    // than submitted with the wrong people in it.
    const drawn = [...cols.querySelectorAll('.draw-row .who')]
      .map(el => el.textContent.trim().toLowerCase()).sort();
    const want  = names.map(n => n.toLowerCase()).sort();
    if (cols.children.length === 1 ||
        drawn.length !== want.length || drawn.some((n, i) => n !== want[i])) {
      cols.innerHTML = '';
    }
  }
  refreshTournamentPlan();
}

// Rebuild the single final column, keeping the dragged order for names
// that are still on the list and appending new names at the bottom.
function renderSingleFinalColumn(names) {
  const cols = document.getElementById('tGroupCols');
  if (!cols) return;
  if (!names.length) { cols.innerHTML = ''; return; }
  const existing = cols.children.length === 1
    ? [...cols.querySelectorAll('.draw-row .who')].map(el => el.textContent.trim())
    : [];
  const wanted    = new Set(names.map(n => n.toLowerCase()));
  const kept      = existing.filter(n => wanted.has(n.toLowerCase()));
  const keptLower = new Set(kept.map(n => n.toLowerCase()));
  const ordered   = kept.concat(names.filter(n => !keptLower.has(n.toLowerCase())));
  renderGroupAssignment([ordered]);
}

async function drawTournamentGroups() {
  const names = currentTournamentNames();
  if (names.length < 3 || names.length > 16) {
    showToast('error', 'A tournament needs 3–16 players');
    return;
  }
  // The planner decides how many groups and how big; this only decides
  // who lands where.
  clearTimeout(_tPlanTimer);
  const plan = await fetchTournamentPlan();
  if (!plan) {
    showToast('error', 'No plan for these players yet');
    return;
  }

  // Fisher–Yates shuffle, then deal into the planned group sizes. Up
  // to 4 players skip the group stage, the single column IS the final.
  for (let i = names.length - 1; i > 0; i--) {
    const j = Math.floor(Math.random() * (i + 1));
    [names[i], names[j]] = [names[j], names[i]];
  }
  const sizes  = plan.final_only ? [names.length] : plan.groups.map(g => g.size);
  const groups = [];
  let at = 0;
  sizes.forEach(size => {
    groups.push(names.slice(at, at + size));
    at += size;
  });
  renderGroupAssignment(groups);
}

// Column title for group `gi` of `total`: which Switch it plays on,
// whether that Switch records itself, and who it waits for.
function tournamentGroupTitle(gi, total) {
  if (total === 1) return 'GRAND FINAL · NO GROUP STAGE';
  const label = String.fromCharCode(65 + gi);
  const g = _tPlan && !_tPlan.final_only && _tPlan.groups.length === total
    ? _tPlan.groups[gi] : null;
  if (!g) return `GROUP ${label}`;
  const before = _tPlan.groups.find(
    o => o.switch === g.switch && o.order === g.order - 1);
  return `GROUP ${label} · SWITCH ${g.switch}${g.capture ? ' 📸' : ''}` +
         (before ? ` · AFTER ${before.label}` : '');
}

// The plan changed (another Switch, capture moved): retitle the drawn
// columns without touching who is in them.
function relabelTournamentGroups() {
  const cols = document.querySelectorAll('#tGroupCols .draw-col');
  cols.forEach((col, gi) => {
    const h4 = col.querySelector('h4');
    if (h4) h4.textContent = tournamentGroupTitle(gi, cols.length);
  });
}

function renderGroupAssignment(groups) {
  const cols = document.getElementById('tGroupCols');
  if (!cols) return;
  cols.innerHTML = groups.map((players, gi) => `
    <div class="draw-col">
      <h4>${esc(tournamentGroupTitle(gi, groups.length))}</h4>
      <div class="draw-rows">
        ${players.map(p => `
          <div class="draw-row">
            <span class="drag-handle" title="Drag to move or reorder">⠿</span>
            <span class="pdot"></span>
            <span class="who">${esc(p)}</span>
          </div>`).join('')}
      </div>
      <div class="col-warn">⚠ max 4 per group. Drag someone out</div>
    </div>`).join('');
  recolourTournamentGroups();
}

// pdots follow row position (P1 yellow … P4 green); a 5th row flags the
// column red until it's fixed.
function recolourTournamentGroups() {
  document.querySelectorAll('#tGroupCols .draw-col').forEach(col => {
    const rows = col.querySelectorAll('.draw-row');
    rows.forEach((row, i) => {
      const dot = row.querySelector('.pdot');
      const c   = PLAYER_COLORS[i];
      if (dot) {
        dot.style.background = c || 'transparent';
        dot.style.color      = c || 'transparent';
      }
    });
    col.classList.toggle('overfull', rows.length > 4);
  });
}

// Pointer-based drag (mouse + touch): the dragged row gets
// pointer-events:none so elementFromPoint sees what's underneath.
let _tDragBound = false;
let _tDragging  = null;

function _bindTournamentDrag() {
  if (_tDragBound) return;
  _tDragBound = true;

  document.addEventListener('pointerdown', e => {
    const handle = e.target.closest('#tGroupCols .drag-handle');
    if (!handle) return;
    _tDragging = handle.closest('.draw-row');
    _tDragging.classList.add('dragging');
    e.preventDefault();
  });

  document.addEventListener('pointermove', e => {
    if (!_tDragging) return;
    e.preventDefault();
    const under = document.elementFromPoint(e.clientX, e.clientY);
    if (!under) return;
    const overRow = under.closest('#tGroupCols .draw-row');
    const overCol = under.closest('#tGroupCols .draw-col');
    if (overRow && overRow !== _tDragging) {
      const r      = overRow.getBoundingClientRect();
      const before = e.clientY < r.top + r.height / 2;
      overRow.parentNode.insertBefore(_tDragging,
                                      before ? overRow : overRow.nextSibling);
      recolourTournamentGroups();
    } else if (overCol && !overCol.contains(_tDragging)) {
      overCol.querySelector('.draw-rows')?.appendChild(_tDragging);
      recolourTournamentGroups();
    }
  }, { passive: false });

  document.addEventListener('pointerup', () => {
    if (!_tDragging) return;
    _tDragging.classList.remove('dragging');
    _tDragging = null;
    recolourTournamentGroups();
  });
}

async function submitNewTournament() {
  const nameInput = document.getElementById('tournamentNameInput');
  const name = nameInput?.value.trim();
  if (!name) { nameInput?.focus(); return; }
  const races = parseInt(document.getElementById('tournamentRacesSelect')?.value, 10) || 3;

  const cols = [...document.querySelectorAll('#tGroupCols .draw-col')];
  if (!cols.length) {
    showToast('error', currentTournamentNames().length
      ? 'Hit 🎲 DRAW GROUPS to split the players first'
      : 'Enter the players first');
    return;
  }
  // Group membership and P1-P4 order come straight from the column DOM.
  const groups = cols.map(col =>
    [...col.querySelectorAll('.draw-row .who')].map(el => ({ name: el.textContent.trim() })));
  const total = groups.reduce((n, g) => n + g.length, 0);
  if (groups.some(g => g.length > 4)) {
    showToast('error', 'A group can hold at most 4 players');
    return;
  }
  if (groups.some(g => g.length < 2)) {
    showToast('error', 'Each group needs at least 2 players');
    return;
  }
  if (total < 3 || total > 16) {
    showToast('error', 'A tournament needs 3–16 players');
    return;
  }
  const setup = _tournamentSetup();

  const btn = document.getElementById('createTournamentBtn');
  btn.disabled    = true;
  btn.textContent = 'STARTING…';

  try {
    const resp = await fetch('/tournaments', {
      method:  'POST',
      headers: {'Content-Type': 'application/json'},
      body:    JSON.stringify({ name, races_per_heat: races, groups,
                                switches: setup.switches,
                                capture_switches: setup.capture }),
    });
    const data = await resp.json();
    if (data.redirect) {
      queueToast('success', `Tournament "${name}" created. Good luck!`);
      window.location.href = data.redirect;
    } else {
      btn.disabled    = false;
      btn.textContent = '🏁 START TOURNAMENT';
      showToast('error', data.error || 'Something went wrong');
    }
  } catch (err) {
    console.error(err);
    btn.disabled    = false;
    btn.textContent = '🏁 START TOURNAMENT';
    showToast('error', 'Network error creating tournament');
  }
}

function confirmDeleteTournament(tournamentId, tournamentName) {
  STATE.pendingDeleteId = tournamentId;
  STATE.deleteType      = 'tournament';
  const title = document.getElementById('confirmTitle');
  const msg   = document.getElementById('confirmMsg');
  if (title) title.textContent = '🗑️ DELETE TOURNAMENT?';
  if (msg)   msg.textContent   = `Delete "${tournamentName}" with all its groups, final and races? This cannot be undone.`;
  document.getElementById('confirmOverlay')?.classList.add('active');
}

// ── Race Modal ────────────────────────────────────────────────
function openRaceModal() {
  const num = STATE.nextRaceNum || 1;
  STATE.editingPendingId = null;
  STATE.selectedTrack    = null;

  const title = document.getElementById('raceModalTitle');
  if (title) title.textContent = `🏁 ADD RACE #${num}`;
  const saveBtn = document.getElementById('saveRaceBtn');
  if (saveBtn) saveBtn.textContent = '💾 SAVE RACE';

  // Reset form
  const trackSearch = document.getElementById('trackSearch');
  if (trackSearch) trackSearch.value = '';
  closeDropdown();
  document.getElementById('trackPreviewPanel')?.classList.remove('visible');

  for (let i = 1; i <= 8; i++) {
    const sel = document.getElementById(`place${i}`);
    if (sel) sel.value = '';
  }
  const penInput = document.getElementById('penaltiesInput');
  if (penInput) penInput.value = '';
  const newPlayerInput = document.getElementById('newPlayerInput');
  if (newPlayerInput) newPlayerInput.value = '';

  rebuildPlayerSelects();
  rebuildDqCheckboxes();

  document.getElementById('raceModal')?.classList.add('active');
  setTimeout(() => trackSearch?.focus(), 50);
}

function closeRaceModal() {
  STATE.editingPendingId = null;
  document.getElementById('raceModal')?.classList.remove('active');
}

// Rebuild <select> elements for each place position
function rebuildPlayerSelects() {
  const currentValues = [];
  for (let i = 1; i <= 8; i++) {
    const sel = document.getElementById(`place${i}`);
    currentValues.push(sel ? sel.value : '');
  }

  for (let i = 1; i <= 8; i++) {
    const sel = document.getElementById(`place${i}`);
    if (!sel) continue;

    const current = currentValues[i - 1];
    sel.innerHTML = '<option value="">not set</option>';

    STATE.players.forEach(player => {
      const opt = document.createElement('option');
      opt.value       = player;
      opt.textContent = player;
      // Disable if already selected in another position
      const usedElsewhere = currentValues.some(
        (v, idx) => idx !== (i - 1) && v === player
      );
      if (usedElsewhere) opt.disabled = true;
      if (player === current) opt.selected = true;
      sel.appendChild(opt);
    });
  }
}

function rebuildDqCheckboxes() {
  const container = document.getElementById('dqCheckboxes');
  if (!container) return;

  const selected  = getSelectedPlayers();
  const allPlayers = [...new Set([...STATE.players, ...selected])].filter(Boolean);

  if (allPlayers.length === 0) {
    container.innerHTML = '<span class="dq-empty-msg">Select players above first</span>';
    return;
  }

  const checked = new Set(
    [...container.querySelectorAll('input[type=checkbox]:checked')].map(cb => cb.value)
  );

  container.innerHTML = '';
  allPlayers.forEach(player => {
    const label = document.createElement('label');
    label.className = 'dq-check-label';

    const cb    = document.createElement('input');
    cb.type     = 'checkbox';
    cb.name     = 'dq';
    cb.value    = player;
    cb.checked  = checked.has(player);

    label.appendChild(cb);
    label.appendChild(document.createTextNode(player));
    container.appendChild(label);
  });
}

function getSelectedPlayers() {
  const players = [];
  for (let i = 1; i <= 8; i++) {
    const sel = document.getElementById(`place${i}`);
    if (sel && sel.value) players.push(sel.value);
  }
  return players;
}

// Update selects + DQ checkboxes when any select changes
document.addEventListener('change', e => {
  if (e.target.id?.startsWith('place')) {
    rebuildPlayerSelects();
    rebuildDqCheckboxes();
  }
});

// ── Add player to session mid-race ───────────────────────────
async function addPlayerToSession() {
  const input  = document.getElementById('newPlayerInput');
  const name   = input?.value.trim();
  if (!name) return;

  // Case-insensitive duplicate check
  if (STATE.players.some(p => p.toLowerCase() === name.toLowerCase())) {
    showToast('error', `"${name}" is already in the player list!`);
    input.value = '';
    return;
  }

  try {
    await fetch(`/sessions/${STATE.sessionId}`, {
      method:  'PATCH',
      headers: {'Content-Type': 'application/json'},
      body:    JSON.stringify({ add_player: name }),
    });
    STATE.players.push(name);
    if (input) input.value = '';
    rebuildPlayerSelects();
    rebuildDqCheckboxes();

    // Update player count display
    const pcEl = document.getElementById('playerCount');
    if (pcEl) pcEl.textContent = STATE.players.length;
    showToast('success', `${name} joined the session`);
  } catch (err) {
    console.error(err);
    showToast('error', 'Could not add player');
  }
}

async function saveRace() {
  if (!STATE.selectedTrack) {
    showToast('error', 'Please select a track!');
    return;
  }

  const places  = {};
  const suffixes = ['st','nd','rd','th','th','th','th','th'];
  let hasPlayer  = false;

  for (let i = 1; i <= 8; i++) {
    const sel = document.getElementById(`place${i}`);
    const val = sel ? sel.value.trim() : '';
    if (val) {
      places[`${i}${suffixes[i-1]}`] = val;
      hasPlayer = true;
    }
  }

  if (!hasPlayer) {
    showToast('error', 'Select at least one player in the finishing order!');
    return;
  }

  const dqs = [...document.querySelectorAll('#dqCheckboxes input[type=checkbox]:checked')]
    .map(cb => cb.value);

  const penaltyRaw = document.getElementById('penaltiesInput')?.value.trim() || '';
  const penalties  = {};
  if (penaltyRaw) {
    penaltyRaw.split(',').forEach(part => {
      const [nameP, ...rest] = part.split(':');
      if (nameP && rest.length) {
        penalties[nameP.trim()] = rest.join(':').trim();
      }
    });
  }

  const btn = document.getElementById('saveRaceBtn');
  const editingId = STATE.editingPendingId;
  btn.disabled    = true;
  btn.textContent = 'SAVING…';

  try {
    const url = editingId
      ? `/sessions/${STATE.sessionId}/races/${editingId}/confirm`
      : `/sessions/${STATE.sessionId}/races`;
    const resp = await fetch(url, {
      method:  'POST',
      headers: {'Content-Type': 'application/json'},
      body:    JSON.stringify({
        track_name: STATE.selectedTrack.name,
        track_slug: STATE.selectedTrack.slug,
        results:    { places, dqs, penalties },
      }),
    });
    const data = await resp.json();
    if (data.success) {
      closeRaceModal();
      // Update players if server added new ones
      if (data.players) STATE.players = data.players;
      showToast('success',
        editingId
          ? `Race #${data.race_num} confirmed: ${STATE.selectedTrack.name}`
          : `Race #${data.race_num} saved: ${STATE.selectedTrack.name}`);
      // Redraw races, pending, standings and the fastest lap in one go.
      await refreshSessionData();
    } else {
      showToast('error', data.error || 'Something went wrong');
    }
  } catch (err) {
    console.error(err);
    showToast('error', 'Network error saving race');
  } finally {
    btn.disabled    = false;
    btn.textContent = editingId ? '✓ CONFIRM RACE' : '💾 SAVE RACE';
  }
}

// ── Pending (auto-captured) races ─────────────────────────────
// Open the race modal pre-filled with a captured race so the admin can
// check it, set the track, and confirm it into the session.
function reviewPendingRace(raceId) {
  const card = document.querySelector(`.pending-race-row[data-race-id="${raceId}"]`);
  if (!card) return;

  let captured = {};
  try { captured = JSON.parse(card.dataset.results || '{}'); } catch (_) { /* keep empty */ }
  const places = captured.places     || {};
  const dqs    = captured.dqs        || [];
  const pens   = captured.penalties  || {};

  STATE.editingPendingId = raceId;
  STATE.selectedTrack    = null;

  // Every captured name must be a selectable option
  Object.values(places).forEach(name => {
    const n = (name || '').trim();
    if (n && !STATE.players.some(p => p.toLowerCase() === n.toLowerCase())) {
      STATE.players.push(n);
    }
  });

  const title = document.getElementById('raceModalTitle');
  if (title) title.textContent = '🔎 REVIEW CAPTURED RACE';
  const saveBtn = document.getElementById('saveRaceBtn');
  if (saveBtn) saveBtn.textContent = '✓ CONFIRM RACE';

  // Reset the track picker + side inputs
  const trackSearch = document.getElementById('trackSearch');
  if (trackSearch) trackSearch.value = '';
  closeDropdown();
  document.getElementById('trackPreviewPanel')?.classList.remove('visible');
  const penInput = document.getElementById('penaltiesInput');
  const newPlayerInput = document.getElementById('newPlayerInput');
  if (newPlayerInput) newPlayerInput.value = '';

  // Pre-fill the finishing-order selects (positions 1–8)
  for (let i = 1; i <= 8; i++) {
    const sel = document.getElementById(`place${i}`);
    if (sel) sel.value = '';
  }
  rebuildPlayerSelects();
  Object.entries(places).forEach(([pos, name]) => {
    const n = parseInt(pos, 10);
    if (n >= 1 && n <= 8) {
      const sel = document.getElementById(`place${n}`);
      if (sel) sel.value = name;
    }
  });
  rebuildPlayerSelects();
  rebuildDqCheckboxes();

  // Tick any DQ boxes the capture flagged
  if (dqs.length) {
    document.querySelectorAll('#dqCheckboxes input[type=checkbox]').forEach(cb => {
      if (dqs.includes(cb.value)) cb.checked = true;
    });
  }
  if (penInput) {
    penInput.value = Object.entries(pens).map(([k, v]) => `${k}: ${v}`).join(', ');
  }

  // Pre-select the track if the capture identified one
  const tslug = card.dataset.trackSlug || '';
  const tdata = STATE.tracksBySlug[tslug];
  if (tslug && tdata) {
    selectTrack(tslug, tdata.name, tdata.game || '', '');
  }

  document.getElementById('raceModal')?.classList.add('active');
  setTimeout(() => trackSearch?.focus(), 50);
}

async function discardPendingRace(raceId) {
  if (!confirm('Discard this captured race? It will not be saved.')) return;
  try {
    const resp = await fetch(`/sessions/${STATE.sessionId}/races/${raceId}`, {
      method: 'DELETE',
    });
    const data = await resp.json();
    if (data.success) {
      const card = document.querySelector(`.pending-race-row[data-race-id="${raceId}"]`);
      if (card) card.remove();
      refreshPendingSection();
      showToast('success', 'Captured race discarded');
    } else {
      showToast('error', data.error || 'Discard failed');
    }
  } catch (err) {
    console.error(err);
    showToast('error', 'Network error');
  }
}

// Hide the pending section once its last card is gone
function refreshPendingSection() {
  const list    = document.getElementById('pendingList');
  const section = document.getElementById('pendingSection');
  if (list && section && list.querySelectorAll('.pending-race-row').length === 0) {
    section.style.display = 'none';
  }
}

// ── DOM race row builder ──────────────────────────────────────
// The per-player lap table shown on race cards. Mirrors the lap_table
// macro in templates/session.html.
function lapTableHTML(race) {
  const rows = (race && race.lap_display) || [];
  if (!rows.length) return '';
  const body = rows.map(row => {
    const laps = row.laps.map(([lap, best]) =>
      `<span class="lap-cell${best ? ' best-lap' : ''}">${lap}</span>`).join('');
    const total = row.total ? `<span class="lap-total">${row.total}</span>` : '';
    return `<div class="lap-row"><span class="lap-name">${row.name}</span>${laps}${total}</div>`;
  }).join('');
  return `<div class="race-times"><span class="race-times-icon">⏱</span><div class="lap-rows">${body}</div></div>`;
}

// A player's colour square from the server-provided colour map (falls
// back to the P1-P4 index mapping when the map is not loaded yet).
function pdotHTML(name) {
  const c = (STATE.playerColors || {})[name];
  if (!c) return playerDot(name);
  return `<span class="pdot" style="background:${c}; color:${c}"></span>`;
}

// One pending (captured, needs review) card. Mirrors the pending card
// markup in templates/session.html, keep them in sync.
function pendingCardHTML(race) {
  const results = race.results || {};
  const placeStr = (race.ordered_places || [])
    .map(([pos, name]) =>
      `<span>${pdotHTML(name)}${esc(pos)}: ${esc(name)}</span>`)
    .join('');

  const thumb = race.capture_image
    ? `<img class="track-thumb capture-thumb" src="${race.capture_image}"
            alt="Captured results screen"
            title="The frame this race was read from" loading="lazy">`
    : `<img class="track-thumb" src="${race.image_url}"
            data-slug="${esc(race.track_slug || 'unknown')}"
            onerror="trackImgError(this)"
            alt="${esc(race.track_name)}" loading="lazy">`;

  const trackName = (race.track_name && race.track_name !== 'Unknown Track')
    ? esc(race.track_name)
    : '<span style="color:var(--mut);">Track not set. Choose on review</span>';

  const missing = (race.missing_players || []).length
    ? `<div class="race-warn">⚠ not read: ${esc(race.missing_players.join(', '))}.
       Check before confirming</div>`
    : '';

  let times = '';
  if (race.lap_display && race.lap_display.length) {
    times = lapTableHTML(race);
  } else if (race.total_display && Object.keys(race.total_display).length) {
    times = `<div class="race-times">⏱ ${Object.entries(race.total_display)
      .map(([p, t]) => `${esc(p)} ${esc(t)}`).join(' · ')}</div>`;
  }

  const card = document.createElement('div');
  card.className = 'pending-race-row';
  card.dataset.raceId    = race.id;
  card.dataset.results   = JSON.stringify(results);
  card.dataset.trackName = race.track_name || '';
  card.dataset.trackSlug = race.track_slug || '';
  card.innerHTML = `
    <div class="race-num pending-badge">?</div>
    ${thumb}
    <div class="race-info">
      <div class="track-name">${trackName}</div>
      <div class="race-places pending-places">${placeStr}</div>
      ${missing}
      ${times}
    </div>
    <div class="pending-actions">
      <button class="btn btn-green" onclick="reviewPendingRace(${race.id})">✓ REVIEW</button>
      <button class="btn btn-red" onclick="discardPendingRace(${race.id})">✕ DISCARD</button>
    </div>
  `;
  return card;
}

function rebuildPendingList(pending) {
  const list    = document.getElementById('pendingList');
  const section = document.getElementById('pendingSection');
  if (!list || !section) return;
  list.innerHTML = '';
  pending.forEach(race => list.appendChild(pendingCardHTML(race)));
  section.style.display = pending.length ? '' : 'none';
}

// ── Live session refresh ──────────────────────────────────────
// The session page polls a cheap id/status endpoint every few seconds
// while visible; when the set of races changes (the watcher posted a
// capture, or another device edited the session), it refetches the
// rendered data and redraws through the rebuild functions above.
let _liveKey     = null;   // last seen {pending, confirmed} id sets
let _knownPending = null;  // pending ids already announced with a toast
let _knownConfirmed = null; // confirmed ids already on the page
let _refreshing  = false;

function _stateKey(state) {
  const norm = ids => [...ids].map(Number).sort((a, b) => a - b);
  return JSON.stringify({ p: norm(state.pending), c: norm(state.confirmed) });
}

function _stateFromDOM() {
  const pending = [...document.querySelectorAll('.pending-race-row[data-race-id]')]
    .map(el => el.dataset.raceId);
  const confirmed = [...document.querySelectorAll('#racesList .race-row[data-race-id]')]
    .map(el => el.dataset.raceId);
  return { pending, confirmed };
}

function applySessionData(data) {
  // New captures get a toast before the list is redrawn
  if (_knownPending) {
    data.pending.forEach(race => {
      if (!_knownPending.has(race.id)) {
        showToast('info', '📸 Race captured, ready to review');
      }
    });
  }
  _knownPending = new Set(data.pending.map(r => r.id));

  STATE.players      = data.players || STATE.players;
  STATE.playerColors = data.player_colors || {};
  STATE.nextRaceNum  = data.next_race_num;
  if (data.fanfare_style) STATE.fanfareStyle = data.fanfare_style;

  // Races arriving since the page loaded celebrate their feats: the
  // record fanfare, a toast per personal best.
  if (_knownConfirmed) {
    data.races.forEach(race => {
      if (_knownConfirmed.has(race.id)) return;
      (race.feats || []).forEach(f => {
        if (f.kind === 'record') {
          celebrateRecord(f);
        } else {
          showToast('info', `⚡ PB: ${f.player} · ${f.time} on ${f.track}`);
        }
      });
    });
  }
  _knownConfirmed = new Set(data.races.map(r => r.id));

  rebuildPendingList(data.pending);
  rebuildRaceList(data.races);
  updateStandings(data.standings);

  const raceCountEl = document.getElementById('raceCount');
  if (raceCountEl) raceCountEl.textContent = data.races.length;
  const pcEl = document.getElementById('playerCount');
  if (pcEl) pcEl.textContent = (data.players || []).length;
  const addBtn = document.getElementById('addRaceBtn');
  if (addBtn) addBtn.textContent = `🏁 ADD RACE #${STATE.nextRaceNum}`;

  const fastlapBox = document.getElementById('fastlapBox');
  if (fastlapBox) {
    if (data.fastlap) {
      fastlapBox.innerHTML = `⚡ Fastest lap tonight:
        <b>${esc(data.fastlap.player)} · ${esc(data.fastlap.time)}</b>
        on ${esc(data.fastlap.track)}`;
      fastlapBox.style.display = '';
    } else {
      fastlapBox.style.display = 'none';
    }
  }

  renderDrunkCurve(data.drunk_curve || []);

  _liveKey = _stateKey({
    pending:   data.pending.map(r => r.id),
    confirmed: data.races.map(r => r.id),
  });
}

async function refreshSessionData() {
  if (!STATE.sessionId || _refreshing) return;
  _refreshing = true;
  try {
    const resp = await fetch(`/sessions/${STATE.sessionId}/data`);
    if (!resp.ok || !(resp.headers.get('content-type') || '').includes('json')) return;
    applySessionData(await resp.json());
  } catch (err) {
    console.error('session refresh failed', err);
  } finally {
    _refreshing = false;
  }
}

async function pollSessionState() {
  if (!STATE.sessionId || document.visibilityState !== 'visible') return;
  try {
    const resp = await fetch(`/sessions/${STATE.sessionId}/state`);
    if (!resp.ok || !(resp.headers.get('content-type') || '').includes('json')) return;
    const state = await resp.json();
    const badge = document.getElementById('watcherBadge');
    if (badge) badge.style.display = state.watcher ? '' : 'none';
    const key = _stateKey(state);
    if (key !== _liveKey) await refreshSessionData();
  } catch (_) { /* offline blip, try again next tick */ }
}

function startSessionPolling() {
  if (!STATE.sessionId) return;
  const dom = _stateFromDOM();
  _liveKey        = _stateKey(dom);
  _knownPending   = new Set(dom.pending.map(Number));
  _knownConfirmed = new Set(dom.confirmed.map(Number));
  setInterval(pollSessionState, 5000);
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') pollSessionState();
  });
}

// ── Drunk curve ───────────────────────────────────────────────
// Average lap time per race, one 2px line per player, inline SVG.
// Line colours are darkened steps of the players' results-screen hues
// (yellow/blue/red/green), tuned for contrast and colourblind
// separation on the card surface; the legend and tooltip carry
// identity, so the on-screen pdot colours stay the bright originals.
const CURVE_COLORS = ['#b78812', '#2b6bf3', '#e8442a', '#219a5c'];

function fmtLapSecs(s) {
  if (s < 60) return s.toFixed(1);
  const m = Math.floor(s / 60);
  return `${m}:${(s - m * 60).toFixed(1).padStart(4, '0')}`;
}

function renderDrunkCurve(curve) {
  const box    = document.getElementById('drunkCurveBox');
  const chart  = document.getElementById('drunkCurveChart');
  const legend = document.getElementById('drunkCurveLegend');
  if (!box || !chart || !legend) return;

  const series = (curve || []).filter(s => (s.points || []).length);
  // A curve needs at least one player with two timed races.
  if (!series.some(s => s.points.length >= 2)) {
    box.style.display = 'none';
    return;
  }
  box.style.display = '';

  // Colour follows the player's roster slot, so it never changes as
  // races come in.
  const order = STATE.players || [];
  series.sort((a, b) => order.indexOf(a.player) - order.indexOf(b.player));
  const colorOf = name => {
    const i = order.indexOf(name);
    return i >= 0 && i < CURVE_COLORS.length ? CURVE_COLORS[i] : '#8b90a8';
  };

  // ── scales ──
  const W = 460, H = 210, padL = 44, padR = 76, padT = 12, padB = 26;
  const plotW = W - padL - padR, plotH = H - padT - padB;
  const all  = series.flatMap(s => s.points);
  const xmin = Math.min(...all.map(p => p.race));
  const xmax = Math.max(...all.map(p => p.race));
  let lo = Math.min(...all.map(p => p.avg));
  let hi = Math.max(...all.map(p => p.avg));
  if (hi - lo < 0.5) { lo -= 1; hi += 1; }
  const step = [0.5, 1, 2, 5, 10, 15, 30, 60, 120]
    .find(s => s >= (hi - lo) / 3) || 300;
  lo = Math.floor(lo / step) * step;
  hi = Math.ceil(hi / step) * step;
  const X = r => padL + (r - xmin) / (xmax - xmin) * plotW;
  const Y = v => padT + (1 - (v - lo) / (hi - lo)) * plotH;

  // ── grid + axes (hairline, recessive) ──
  const parts = [];
  for (let v = lo; v <= hi + 1e-9; v += step) {
    parts.push(`<line x1="${padL}" y1="${Y(v)}" x2="${W - padR}" y2="${Y(v)}"
      stroke="var(--line)" stroke-width="1"/>`);
    parts.push(`<text x="${padL - 7}" y="${Y(v) + 3.5}" text-anchor="end"
      font-size="10" fill="var(--mut)">${fmtLapSecs(v)}</text>`);
  }
  const xstep = Math.max(1, Math.ceil((xmax - xmin) / 7));
  for (let r = xmin; r <= xmax; r += xstep) {
    parts.push(`<text x="${X(r)}" y="${H - 8}" text-anchor="middle"
      font-size="10" fill="var(--mut)">R${r}</text>`);
  }

  // ── lines, markers, end labels ──
  const placedLabels = [];
  series.forEach(s => {
    const color = colorOf(s.player);
    const pts = [...s.points].sort((a, b) => a.race - b.race);
    if (pts.length >= 2) {
      parts.push(`<polyline fill="none" stroke="${color}" stroke-width="2"
        stroke-linejoin="round" stroke-linecap="round"
        points="${pts.map(p => `${X(p.race)},${Y(p.avg)}`).join(' ')}"/>`);
    }
    pts.forEach(p => {
      parts.push(`<circle cx="${X(p.race)}" cy="${Y(p.avg)}" r="4"
        fill="${color}" stroke="var(--card)" stroke-width="2"/>`);
    });
    // Direct label at the line end, skipped on collision (the legend
    // always carries identity).
    const last = pts[pts.length - 1];
    const ly = Y(last.avg) + 3.5;
    if (!placedLabels.some(prev => Math.abs(prev - ly) < 12)) {
      placedLabels.push(ly);
      const short = s.player.length > 8 ? s.player.slice(0, 7) + '…' : s.player;
      parts.push(`<text x="${X(last.race) + 9}" y="${ly}" font-size="10"
        font-weight="800" fill="var(--mut)">${esc(short)}</text>`);
    }
  });

  parts.push(`<line class="dc-hair" x1="0" y1="${padT}" x2="0" y2="${H - padB}"
    stroke="var(--mut)" stroke-width="1" style="display:none"/>`);

  chart.innerHTML = `<svg viewBox="0 0 ${W} ${H}" role="img"
    aria-label="Average lap time per race, one line per player"
    font-family="var(--body-font)">${parts.join('')}</svg>`;

  // ── legend (always, for 2+ series) ──
  legend.innerHTML = series.length >= 2
    ? series.map(s =>
        `<span class="dc-key"><i style="background:${colorOf(s.player)}"></i>${esc(s.player)}</span>`
      ).join('')
    : '';

  // ── screen-reader / no-hover table twin ──
  const races  = [...new Set(all.map(p => p.race))].sort((a, b) => a - b);
  const byRace = {};
  series.forEach(s => s.points.forEach(p => {
    (byRace[p.race] = byRace[p.race] || { track: p.track, rows: [] })
      .rows.push({ player: s.player, avg: p.avg });
  }));
  chart.insertAdjacentHTML('beforeend',
    '<table class="visually-hidden"><caption>Average lap time per race (seconds)</caption>'
    + '<thead><tr><th>Race</th>'
    + series.map(s => `<th>${esc(s.player)}</th>`).join('') + '</tr></thead><tbody>'
    + races.map(r => `<tr><td>R${r} ${esc(byRace[r].track)}</td>`
        + series.map(s => {
            const p = s.points.find(p => p.race === r);
            return `<td>${p ? fmtLapSecs(p.avg) : '-'}</td>`;
          }).join('') + '</tr>').join('')
    + '</tbody></table>');

  // ── hover: nearest race column + tooltip ──
  const svg  = chart.querySelector('svg');
  const hair = chart.querySelector('.dc-hair');
  const tip  = document.createElement('div');
  tip.className = 'dc-tip';
  chart.appendChild(tip);

  svg.addEventListener('mousemove', e => {
    const rect = svg.getBoundingClientRect();
    const vx = (e.clientX - rect.left) / rect.width * W;
    let near = races[0];
    races.forEach(r => {
      if (Math.abs(X(r) - vx) < Math.abs(X(near) - vx)) near = r;
    });
    const info = byRace[near];
    hair.setAttribute('x1', X(near));
    hair.setAttribute('x2', X(near));
    hair.style.display = '';
    tip.innerHTML = `<div class="dc-tip-h">R${near} · ${esc(info.track)}</div>`
      + info.rows.map(row =>
          `<div class="dc-tip-row"><i style="background:${colorOf(row.player)}"></i>`
          + `${esc(row.player)}<b>${fmtLapSecs(row.avg)}</b></div>`).join('');
    tip.style.display = 'block';
    const px = X(near) / W * rect.width;
    tip.style.left = Math.min(Math.max(px, 70), rect.width - 70) + 'px';
    tip.style.top  = '8px';
  });
  svg.addEventListener('mouseleave', () => {
    hair.style.display = 'none';
    tip.style.display = 'none';
  });
}

// ── Record celebration ────────────────────────────────────────
// A new course record takes over the page (or drops a banner, the
// style is a setting in the capture modal) with a Web Audio fanfare.
// Personal bests get a toast. Fired from applySessionData when a race
// the page has not seen before arrives carrying feats.
let _fanfareTimer   = null;
let _fanfarePlaying = false;
const _fanfareQueue = [];
let _audioCtx;

function _fanfareNote(freq, t0, dur, type, gain) {
  const osc = _audioCtx.createOscillator();
  const g   = _audioCtx.createGain();
  osc.type = type;
  osc.frequency.value = freq;
  g.gain.setValueAtTime(0, t0);
  g.gain.linearRampToValueAtTime(gain, t0 + 0.012);
  g.gain.exponentialRampToValueAtTime(0.001, t0 + dur);
  osc.connect(g);
  g.connect(_audioCtx.destination);
  osc.start(t0);
  osc.stop(t0 + dur + 0.05);
}

function playFanfare() {
  // Browsers gate audio behind a user gesture; on a page that has been
  // touched at least once this plays, otherwise it stays silent.
  try {
    _audioCtx = _audioCtx || new (window.AudioContext || window.webkitAudioContext)();
    if (_audioCtx.state === 'suspended') _audioCtx.resume();
    const t = _audioCtx.currentTime + 0.03;
    [[523, 0], [659, .11], [784, .22], [1047, .33]].forEach(([f, d]) => {
      _fanfareNote(f, t + d, .14, 'square', .12);
      _fanfareNote(f / 2, t + d, .14, 'triangle', .10);
    });
    [523, 659, 784, 1047].forEach(f => {
      _fanfareNote(f, t + .5, .8, 'square', .07);
      _fanfareNote(f * 1.005, t + .5, .8, 'square', .05);
    });
    _fanfareNote(131, t + .5, .5, 'triangle', .22);
  } catch (_) { /* no audio, the visuals carry it */ }
}

function _confettiBurst(host) {
  const colors = Object.values(STATE.playerColors || {});
  const palette = colors.length ? [...colors, '#eceef8']
    : ['#f5b81d', '#2b6bf3', '#e8442a', '#27b76d', '#eceef8'];
  for (let i = 0; i < 60; i++) {
    const c = document.createElement('div');
    c.className = 'rt-confetti';
    c.style.left = Math.random() * 100 + 'vw';
    c.style.background = palette[i % palette.length];
    c.style.animationDuration = (2.2 + Math.random() * 2.5) + 's';
    c.style.animationDelay = (Math.random() * 1.2) + 's';
    host.appendChild(c);
    c.addEventListener('animationend', () => c.remove());
  }
}

function celebrateRecord(feat) {
  _fanfareQueue.push(feat);
  if (!_fanfarePlaying) _nextFanfare();
}

function _nextFanfare() {
  const feat = _fanfareQueue.shift();
  if (!feat) { _fanfarePlaying = false; return; }
  _fanfarePlaying = true;

  const style = feat.style || STATE.fanfareStyle || 'takeover';
  const color = (STATE.playerColors || {})[feat.player] || '';
  const el = document.getElementById(
    style === 'banner' ? 'recordBanner' : 'recordTakeover');
  if (!el) { _fanfarePlaying = false; return; }

  const ids = style === 'banner'
    ? { name: 'rbName', time: 'rbTime', track: 'rbTrack' }
    : { name: 'rtName', time: 'rtTime', track: 'rtTrack' };
  const nameEl = document.getElementById(ids.name);
  nameEl.textContent = feat.player.toUpperCase();
  nameEl.style.color = color;
  document.getElementById(ids.time).textContent  = feat.time;
  document.getElementById(ids.track).textContent = feat.track;

  el.classList.remove('leaving');
  el.classList.add('on');
  if (style !== 'banner') {
    el.querySelectorAll('.rt-confetti').forEach(c => c.remove());
    _confettiBurst(el);
  }
  playFanfare();
  clearTimeout(_fanfareTimer);
  _fanfareTimer = setTimeout(dismissFanfare, 6000);
}

function dismissFanfare() {
  clearTimeout(_fanfareTimer);
  let leaving = false;
  ['recordTakeover', 'recordBanner'].forEach(id => {
    const el = document.getElementById(id);
    if (el && el.classList.contains('on')) {
      leaving = true;
      el.classList.add('leaving');
      setTimeout(() => el.classList.remove('on', 'leaving'), 460);
    }
  });
  // Play the next queued celebration, if any.
  setTimeout(_nextFanfare, leaving ? 520 : 0);
}

async function setFanfareStyle(style) {
  try {
    const resp = await fetch('/api/settings/fanfare-style', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ style }),
    });
    const data = await resp.json();
    if (data.success) {
      STATE.fanfareStyle = data.fanfare_style;
      showToast('success', style === 'banner'
        ? 'Records announce with the big banner'
        : 'Records take over the whole screen');
    } else {
      showToast('error', data.error || 'Could not change the setting');
    }
  } catch (err) {
    console.error(err);
    showToast('error', 'Network error saving the setting');
  }
}

function testFanfare() {
  const sel = document.getElementById('fanfareStyleSelect');
  celebrateRecord({
    kind:   'record',
    player: (STATE.players && STATE.players[0]) || 'Mike',
    time:   '40.1',
    track:  'Mario Bros. Circuit',
    style:  sel ? sel.value : undefined,
  });
}

// ── Capture settings modal ────────────────────────────────────
async function openCaptureModal() {
  const modal = document.getElementById('captureModal');
  if (!modal) return;
  modal.classList.add('active');
  try {
    const resp = await fetch('/api/settings/capture-token');
    const data = await resp.json();
    const input = document.getElementById('captureTokenInput');
    if (input) input.value = data.token || '(no token)';
    const base = document.getElementById('captureBaseUrl');
    if (base) base.textContent = data.base_url || window.location.origin;
    const regen = document.getElementById('regenTokenBtn');
    const note  = document.getElementById('regenTokenNote');
    if (regen) regen.disabled = !!data.env_override;
    if (note && data.env_override) {
      note.textContent = 'The token is set by the CAPTURE_TOKEN environment '
        + 'variable on the server, so it cannot be regenerated here.';
    }
    const auto = document.getElementById('autoConfirmToggle');
    if (auto) auto.checked = !!data.auto_confirm;
    const styleSel = document.getElementById('fanfareStyleSelect');
    if (styleSel && data.fanfare_style) styleSel.value = data.fanfare_style;
  } catch (err) {
    console.error(err);
  }
}

async function setAutoConfirm(enabled) {
  try {
    const resp = await fetch('/api/settings/auto-confirm', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ enabled }),
    });
    const data = await resp.json();
    if (data.success) {
      showToast('success', enabled
        ? 'Auto-confirm on: complete reads commit on their own'
        : 'Auto-confirm off: captures wait for review');
    } else {
      showToast('error', data.error || 'Could not change the setting');
      const auto = document.getElementById('autoConfirmToggle');
      if (auto) auto.checked = !enabled;
    }
  } catch (err) {
    console.error(err);
  }
}

async function reopenRace(raceId) {
  if (!confirm('Reopen this race for review? It leaves the standings '
               + 'until it is confirmed again.')) return;
  try {
    const resp = await fetch(`/sessions/${STATE.sessionId}/races/${raceId}/reopen`, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
    });
    const data = await resp.json();
    if (data.success) window.location.reload();
    else showToast('error', data.error || 'Could not reopen the race');
  } catch (err) {
    console.error(err);
    showToast('error', 'Network error');
  }
}

function closeCaptureModal() {
  document.getElementById('captureModal')?.classList.remove('active');
}

async function copyCaptureToken() {
  const input = document.getElementById('captureTokenInput');
  const btn   = document.getElementById('copyTokenBtn');
  if (!input) return;
  try {
    await navigator.clipboard.writeText(input.value);
  } catch (_) {
    input.select();
    document.execCommand('copy');
  }
  if (btn) {
    btn.textContent = 'COPIED!';
    setTimeout(() => { btn.textContent = 'COPY'; }, 1200);
  }
}

async function regenerateCaptureToken() {
  if (!confirm('Regenerate the capture token? The watcher will stop '
               + 'working until its config.json is updated to match.')) return;
  try {
    const resp = await fetch('/api/settings/capture-token/regenerate', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
    });
    const data = await resp.json();
    if (data.token) {
      const input = document.getElementById('captureTokenInput');
      if (input) input.value = data.token;
      showToast('success', 'New capture token generated. Update the watcher config');
    } else {
      showToast('error', data.error || 'Could not regenerate the token');
    }
  } catch (err) {
    console.error(err);
    showToast('error', 'Network error');
  }
}

// ── Delete Race / Session ─────────────────────────────────────
function confirmDelete(raceId, raceName) {
  STATE.pendingDeleteId = raceId;
  STATE.deleteType      = 'race';
  const title = document.getElementById('confirmTitle');
  const msg   = document.getElementById('confirmMsg');
  if (title) title.textContent = '🗑️ DELETE RACE?';
  if (msg)   msg.textContent   = `Delete "${raceName}"? Standings will be recalculated.`;
  document.getElementById('confirmOverlay')?.classList.add('active');
}

function closeConfirm() {
  STATE.pendingDeleteId = null;
  STATE.deleteType      = 'race';
  document.getElementById('confirmOverlay')?.classList.remove('active');
}

async function executeDelete() {
  const id   = STATE.pendingDeleteId;
  const type = STATE.deleteType;   // capture BEFORE closeConfirm() resets it
  if (!id) return;
  closeConfirm();

  if (type === 'tournament') {
    const card = document.querySelector(`[data-tournament-id="${id}"]`);
    if (card) card.style.animation = 'skidOut 0.5s ease-in forwards';

    try {
      const resp = await fetch(`/tournaments/${id}`, { method: 'DELETE' });
      const data = await resp.json();
      if (data.success) {
        setTimeout(() => { if (card) card.remove(); }, 520);
        showToast('success', 'Tournament deleted');
      } else {
        if (card) card.style.animation = '';
        showToast('error', data.error || 'Delete failed');
      }
    } catch (err) {
      console.error(err);
      showToast('error', 'Network error');
    }
    return;
  }

  if (type === 'session') {
    const card = document.querySelector(`[data-session-id="${id}"]`);
    if (card) card.style.animation = 'skidOut 0.5s ease-in forwards';

    try {
      const resp = await fetch(`/sessions/${id}`, { method: 'DELETE' });
      const data = await resp.json();
      if (data.success) {
        setTimeout(() => {
          if (card) card.remove();
          // Update session count
          const countEl = document.getElementById('sessionCount');
          if (countEl) {
            const n = parseInt(countEl.textContent) - 1;
            countEl.textContent = `${n} session${n !== 1 ? 's' : ''}`;
          }
        }, 520);
        showToast('success', 'Session deleted');
      } else {
        if (card) card.style.animation = '';
        showToast('error', data.error || 'Delete failed');
      }
    } catch (err) {
      console.error(err);
      showToast('error', 'Network error');
    }
    return;
  }

  // Race delete
  const row = document.querySelector(`[data-race-id="${id}"]`);
  if (row) row.classList.add('deleting');

  try {
    const resp = await fetch(`/sessions/${STATE.sessionId}/races/${id}`, {
      method: 'DELETE',
    });
    const data = await resp.json();
    if (data.success) {
      setTimeout(() => {
        if (row) row.remove();
        // Full redraw keeps the standings, fastest lap and race numbers
        // consistent after renumbering.
        refreshSessionData();
      }, 520);
      showToast('success', 'Race deleted, standings recalculated');
    } else {
      if (row) row.classList.remove('deleting');
      showToast('error', data.error || 'Delete failed');
    }
  } catch (err) {
    console.error(err);
    if (row) row.classList.remove('deleting');
    showToast('error', 'Network error');
  }
}

function rebuildRaceList(races) {
  const list = document.getElementById('racesList');
  if (!list) return;
  list.innerHTML = '';

  if (races.length === 0) {
    list.innerHTML = '<div class="empty-state" id="noRacesMsg">'
      + '<span class="insert-coin">INSERT COIN</span>'
      + 'No races yet! Hit <strong>ADD RACE</strong> above.</div>';
    return;
  }

  races.forEach(race => {
    const results   = race.results    || {};
    const ordered   = race.ordered_places
      || Object.entries(results.places || {})
           .sort((a, b) => parseInt(a[0]) - parseInt(b[0]));
    const dqs       = results.dqs       || [];
    const penalties = results.penalties || {};

    const placeStr = ordered.map(([pos, name]) => {
      const isDq = dqs.includes(name);
      return `<span class="${isDq ? 'race-dq' : ''}">${esc(pos)}: ${esc(name)}${isDq ? ' \u{1F6AB}' : ''}</span>`;
    }).join('');

    const penNames = Object.keys(penalties).map(esc).join(', ');

    const row = document.createElement('div');
    row.className       = 'race-row';
    row.dataset.raceId  = race.id;
    row.dataset.players = Object.values(results.places || {}).join(',');

    row.innerHTML = `
      <div class="race-num">#${race.race_num}</div>
      <img class="track-thumb"
           src="/track-img/${esc(race.track_slug || 'unknown')}"
           data-slug="${esc(race.track_slug || 'unknown')}"
           alt="${esc(race.track_name)}" loading="lazy">
      <div class="race-info">
        <div class="track-name">${esc(race.track_name)}${race.captured
          ? ' <span title="Auto-captured from the TV feed">\u{1F4F8}</span>' : ''}</div>
        <div class="race-places">${placeStr || '<i>No results</i>'}</div>
        ${lapTableHTML(race)}
        ${penNames ? `<div class="race-warn">\u{1F37A} ${penNames}</div>` : ''}
      </div>
      <div class="row-actions"></div>
    `;

    const actions = row.querySelector('.row-actions');
    if (race.captured) {
      const reopen = document.createElement('button');
      reopen.className = 'btn btn-yellow btn-icon';
      reopen.title = 'Reopen for review (fix the read or the track)';
      reopen.textContent = '✏️';
      reopen.addEventListener('click', () => reopenRace(race.id));
      actions.appendChild(reopen);
    }
    const del = document.createElement('button');
    del.className = 'btn btn-red btn-icon';
    del.title = 'Delete this race';
    del.textContent = '\u{1F5D1}️';
    del.addEventListener('click', () =>
      confirmDelete(race.id, `Race #${race.race_num} – ${race.track_name}`));
    actions.appendChild(del);

    list.appendChild(row);
  });
}

// ── Standings Update ──────────────────────────────────────────
// Points that changed tick upward digit by digit while the cell does
// the coin-spin, one coin per race position, roughly.
function animatePoints(cell, from, to) {
  const valueEl = cell.querySelector('.pts-value');
  if (!valueEl) return;
  if (from === to || !Number.isFinite(from)) {
    valueEl.textContent = to;
    return;
  }
  const duration = 700;
  const start = performance.now();
  cell.classList.remove('coin-spin');
  void cell.offsetWidth;
  cell.classList.add('coin-spin');
  cell.addEventListener('animationend', () => cell.classList.remove('coin-spin'), { once: true });
  function tick(now) {
    const t = Math.min(1, (now - start) / duration);
    const eased = 1 - Math.pow(1 - t, 3);
    valueEl.textContent = Math.round(from + (to - from) * eased);
    if (t < 1) requestAnimationFrame(tick);
  }
  requestAnimationFrame(tick);
}

function updateStandings(standings) {
  const tbody = document.getElementById('standingsTbody');
  if (!tbody || !standings) return;

  // Remember each player's points before the redraw so changed cells
  // can count up from their old value.
  const oldPoints = {};
  tbody.querySelectorAll('tr[data-player]').forEach(tr => {
    const v = tr.querySelector('.pts-value');
    if (v) oldPoints[tr.dataset.player] = parseInt(v.textContent, 10);
  });

  if (standings.length === 0) {
    tbody.innerHTML = '<tr><td colspan="5" class="empty-state" style="padding:24px; text-align:center;">Add a race to see standings</td></tr>';
    return;
  }

  tbody.innerHTML = '';
  standings.forEach((s, idx) => {
    const rank      = idx + 1;
    const rankClass = rank === 1 ? 'rank-1' : rank === 2 ? 'rank-2' : rank === 3 ? 'rank-3' : 'rank-other';
    const medals    = ['🥇', '🥈', '🥉'];
    const from      = oldPoints[s.player];

    const tr = document.createElement('tr');
    tr.className = rankClass;
    tr.dataset.player = s.player;
    tr.innerHTML = `
      <td><span class="rank-badge">${rank}</span></td>
      <td>
        ${pdotHTML(s.player)}<span class="player-name">${esc(s.player)}</span>
        ${rank <= 3 ? `<span>${medals[rank - 1] || ''}</span>` : ''}
      </td>
      <td class="points-cell"><span class="pts-value">${Number.isFinite(from) ? from : s.points}</span> <span class="pts-label">PTS</span></td>
      <td class="wins-cell">${s.wins} 🏆</td>
      <td class="dqs-cell">${s.dqs > 0 ? `${s.dqs} 🚫` : '-'}</td>
    `;
    tbody.appendChild(tr);

    setTimeout(() => animatePoints(tr.querySelector('.points-cell'), from, s.points), idx * 60);
  });
}

// ── Utility ───────────────────────────────────────────────────
function closeAllModals() {
  document.querySelectorAll('.modal-overlay').forEach(m => m.classList.remove('active'));
  closeConfirm();
}

// Expose globals for inline onclick handlers
window.openRaceModal          = openRaceModal;
window.closeRaceModal         = closeRaceModal;
window.saveRace               = saveRace;
window.openNewSessionModal    = openNewSessionModal;
window.closeNewSessionModal   = closeNewSessionModal;
window.submitNewSession       = submitNewSession;
window.addPlayerInput         = addPlayerInput;
window.removePlayerInput      = removePlayerInput;
window.addPlayerToSession     = addPlayerToSession;
window.confirmDelete          = confirmDelete;
window.closeConfirm           = closeConfirm;
window.executeDelete          = executeDelete;
window.closeAllModals         = closeAllModals;
window.openRenameModal        = openRenameModal;
window.closeRenameModal       = closeRenameModal;
window.submitRename           = submitRename;
window.confirmDeleteSession   = confirmDeleteSession;
window.reviewPendingRace      = reviewPendingRace;
window.discardPendingRace     = discardPendingRace;
window.openCaptureModal       = openCaptureModal;
window.closeCaptureModal      = closeCaptureModal;
window.copyCaptureToken       = copyCaptureToken;
window.regenerateCaptureToken = regenerateCaptureToken;
window.setAutoConfirm         = setAutoConfirm;
window.reopenRace             = reopenRace;
window.showToast              = showToast;
window.startSessionPolling    = startSessionPolling;
window.renderDrunkCurve       = renderDrunkCurve;
window.celebrateRecord        = celebrateRecord;
window.dismissFanfare         = dismissFanfare;
window.setFanfareStyle        = setFanfareStyle;
window.testFanfare            = testFanfare;
window.openNewTournamentModal      = openNewTournamentModal;
window.closeNewTournamentModal     = closeNewTournamentModal;
window.addTournamentPlayerInput    = addTournamentPlayerInput;
window.removeTournamentPlayerInput = removeTournamentPlayerInput;
window.drawTournamentGroups        = drawTournamentGroups;
window.tournamentSwitchesChanged   = tournamentSwitchesChanged;
window.refreshTournamentPlan       = refreshTournamentPlan;
window.fillCaptureSelect           = fillCaptureSelect;
window.submitNewTournament         = submitNewTournament;
window.confirmDeleteTournament     = confirmDeleteTournament;
