/* ═══════════════════════════════════════════════════════════
   Beerio Kart Pro, tournament.js
   The tournament page: bracket, group standings, advance/crown
   flow, and the same 5s live refresh the session page uses.
   Relies on helpers from main.js (showToast, esc, PLAYER_COLORS).
   ═══════════════════════════════════════════════════════════ */

let _tOverview   = null;   // last rendered overview payload
let _tLiveKey    = null;   // normalized /state key of that payload
let _tRefreshing = false;
let _tDoneGroups = null;   // group labels already announced as finished
let _tPrevStatus = null;   // to catch the crowning moment

function pdotc(color) {
  if (!color) return '';
  return `<span class="pdot" style="background:${color}; color:${color}"></span>`;
}

// Standings only contain players who have raced; pad with the rest of
// the roster at 0 points so every seat is always visible.
function groupRows(block) {
  const rows = (block.standings || []).slice();
  const have = new Set(rows.map(r => r.player.toLowerCase()));
  (block.players || []).forEach(p => {
    if (!have.has(p.toLowerCase())) {
      rows.push({ player: p, points: 0, wins: 0, dqs: 0 });
    }
  });
  return rows;
}

// ── Bracket ───────────────────────────────────────────────────
function _bSub(block) {
  return block.done
    ? `<span class="b-sub done">${block.race_count}/${block.races_target} ✓</span>`
    : `<span class="b-sub">${block.race_count}/${block.races_target} RACES</span>`;
}

function _bBoxGroup(g) {
  const rows = groupRows(g).map((r, i) => {
    const adv = i < g.advance_slots ? ' adv' : '';
    const tie = g.tie && (i === g.advance_slots - 1 || i === g.advance_slots)
      ? ' ⚠' : '';
    return `<div class="b-row${adv}">${pdotc(g.player_colors[r.player])}` +
           `${esc(r.player)}<span class="pts">${r.points}${tie}</span></div>`;
  }).join('');
  return `<div class="b-box"><div class="b-head"><span>GROUP ${esc(g.label)}` +
         `</span>${_bSub(g)}</div>${rows}</div>`;
}

function _bBoxFinal(o) {
  let sub, rows, foot = '';
  if (o.final) {
    const f = o.final;
    sub  = _bSub(f);
    rows = groupRows(f).map((r, i) => {
      const lead  = (i === 0 && f.standings.length) ? ' lead' : '';
      const medal = o.status === 'complete'
        ? (['🥇', '🥈', '🥉'][i] ? ['🥇', '🥈', '🥉'][i] + ' ' : '') : '';
      return `<div class="b-row${lead}">${pdotc(f.player_colors[r.player])}` +
             `${medal}${esc(r.player)}<span class="pts">${r.points}</span></div>`;
    }).join('');
  } else {
    sub = '<span class="b-sub">PROJECTED</span>';
    const parts = [];
    const seats = o.final_seats || 4;
    for (let i = 0; i < seats; i++) {
      const q = o.qualifiers[i];
      const dot = pdotc(PLAYER_COLORS[i]);
      if (q) {
        const grp  = o.groups.find(g => g.label === q.group);
        const warn = (q.tie || (q.place > 1 && grp && grp.tie)) ? ' ⚠' : '';
        parts.push(`<div class="b-row tbd">${dot}${esc(q.player)}` +
                   `<span class="pts">${esc(q.group)} · ` +
                   `${q.place === 1 ? '1st' : '2nd'}${warn}</span></div>`);
      } else {
        parts.push(`<div class="b-row tbd">${dot}-<span class="pts">TBD</span></div>`);
      }
    }
    rows = parts.join('');
    if (o.status === 'group') {
      foot = '<div class="b-foot admin-only">' +
             '<button class="btn btn-yellow btn-nav" onclick="openAdvanceModal()">' +
             '⏫ ADVANCE TO FINAL</button></div>';
    }
  }
  return `<div class="b-box"><div class="b-head"><span>GRAND FINAL</span>` +
         `${sub}</div>${rows}${foot}</div>`;
}

function _bBoxChampion(o) {
  const crowned = o.status === 'complete' && o.champion;
  return `<div class="b-box b-champ">` +
         `<span class="b-crown"${crowned ? '' : ' style="filter:grayscale(1) opacity(.45);"'}>👑</span>` +
         `<div class="b-champ-label">CHAMPION</div>` +
         `<div class="b-champ-name${crowned ? '' : ' tbd'}">` +
         `${crowned ? esc(o.champion) : '?'}</div></div>`;
}

function renderBracket(o) {
  const box = document.getElementById('bracketBox');
  if (!box) return;
  box.classList.toggle('done', o.status === 'complete');
  box.classList.toggle('final-only', !o.groups.length);
  if (!o.groups.length) {
    // Final-only tournament: no group column, just final → champion.
    box.innerHTML =
      `<div class="b-col">${_bBoxFinal(o)}</div>` +
      '<div class="b-conn single"></div>' +
      `<div class="b-col">${_bBoxChampion(o)}</div>`;
    return;
  }
  box.innerHTML =
    `<div class="b-col">${o.groups.map(g => _bBoxGroup(g)).join('')}</div>` +
    '<div class="b-conn"></div>' +
    `<div class="b-col">${_bBoxFinal(o)}</div>` +
    '<div class="b-conn single"></div>' +
    `<div class="b-col">${_bBoxChampion(o)}</div>`;
}

// ── Status strip / champion banner ───────────────────────────
function renderStatusStrip(o) {
  const labels = { group: 'GROUP STAGE', final: 'GRAND FINAL', complete: 'CHAMPION' };
  const order  = { group: 0, final: 1, complete: 2 };
  const cur   = order[o.status] ?? 0;
  const strip = document.getElementById('statusStrip');
  if (strip) strip.classList.toggle('final-only', !o.groups.length);
  document.querySelectorAll('#statusStrip .status-step').forEach(el => {
    if (el.dataset.step === 'group') {
      el.style.display = o.groups.length ? '' : 'none';
    }
    const idx = order[el.dataset.step];
    el.classList.toggle('active', idx === cur);
    el.classList.toggle('done', idx < cur);
    el.textContent = labels[el.dataset.step] + (idx < cur ? ' ✓' : '');
  });
}

function renderChampionBanner(o) {
  const banner = document.getElementById('championBanner');
  if (!banner) return;
  if (o.status !== 'complete' || !o.champion) {
    banner.style.display = 'none';
    return;
  }
  const nameEl = document.getElementById('championName');
  const subEl  = document.getElementById('championSub');
  if (nameEl) nameEl.textContent = o.champion.toUpperCase();
  const st = o.final && (o.final.standings || []).find(
    s => s.player.toLowerCase() === o.champion.toLowerCase());
  if (subEl) {
    subEl.textContent = st
      ? `Grand Final: ${st.points} pts · ${st.wins} win${st.wins === 1 ? '' : 's'}`
      : '';
  }
  banner.style.display = '';
}

// ── Group / final panels (full standings tables) ─────────────
function _panelRows(block, opts) {
  const slots = block.advance_slots || 0;
  return groupRows(block).map((r, i) => {
    const rank = i + 1;
    const cls  = [];
    if (rank === 1 && r.points > 0) cls.push('rank-1');
    if (opts.advance && i < slots) cls.push('advance-row');
    let tail = '';
    if (opts.advance) {
      if (block.tie && (i === slots - 1 || i === slots)) {
        tail = '<span class="chip tie-chip">⚠ TIED</span>';
      } else if (i < slots) {
        tail = '<span class="advance-tag">▲ FINAL</span>';
      }
    }
    return `<tr class="${cls.join(' ')}">` +
           `<td><span class="rank-badge">${rank}</span></td>` +
           `<td class="player-name">${pdotc(block.player_colors[r.player])}${esc(r.player)}</td>` +
           `<td class="points-cell">${r.points}</td>` +
           `<td class="wins-cell">${r.wins}</td>` +
           `<td>${tail}</td></tr>`;
  }).join('');
}

function _panelHeader(title, block) {
  const watch = `<span class="watcher-badge" id="watcherBadge-${block.session_id}"` +
                `${block.watcher ? '' : ' style="display:none;"'}>CAPTURE LIVE</span>`;
  const prog  = block.done
    ? `<span class="chip progress-chip done">${block.race_count}/${block.races_target} ✓</span>`
    : `<span class="chip progress-chip">${block.race_count}/${block.races_target} RACES</span>`;
  const pend  = block.pending_count
    ? `<span class="chip pending-chip">${block.pending_count} TO REVIEW</span>` : '';
  return `<div class="session-card-header"><span class="group-title">${title}</span>` +
         `<div class="group-meta">${watch}${prog}${pend}</div></div>`;
}

const _panelTableHead =
  '<thead><tr><th>#</th><th>PLAYER</th><th>PTS</th><th>WINS</th><th></th></tr></thead>';

function renderGroups(o) {
  const section = document.getElementById('groupsSection');
  const wrap    = document.getElementById('tourneyGroups');
  if (!wrap) return;
  if (section) section.style.display = o.groups.length ? '' : 'none';
  // With three groups there are only two Switches: A and B start on
  // Switch 1 and 2, C plays on whichever frees up first.
  const hint = o.groups.length === 3
    ? '<div class="form-hint" style="grid-column: 1 / -1; margin:0;">Groups A and B ' +
      'start on Switches 1 and 2. Group C plays on whichever frees up first.</div>'
    : '';
  wrap.innerHTML = hint + o.groups.map(g =>
    `<div class="session-card tourney-group-card">` +
    _panelHeader(`GROUP ${esc(g.label)}`, g) +
    `<table class="standings-table">${_panelTableHead}` +
    `<tbody>${_panelRows(g, { advance: true })}</tbody></table>` +
    `<div class="group-foot admin-only">` +
    `<a href="/sessions/${g.session_id}">OPEN SESSION →</a></div></div>`
  ).join('');
}

function renderFinal(o) {
  const section = document.getElementById('finalSection');
  const panel   = document.getElementById('finalPanel');
  if (!section || !panel) return;
  if (!o.final) {
    section.style.display = 'none';
    panel.innerHTML = '';
    return;
  }
  const f = o.final;
  let controls = '<span></span>';
  if (o.status === 'final') {
    controls = '<span style="display:flex; gap:10px; flex-wrap:wrap;">' +
      '<button class="btn btn-gray btn-nav" onclick="backToGroups()">↩ BACK TO GROUPS</button>' +
      '<button class="btn btn-yellow btn-nav" onclick="submitComplete()">👑 CROWN CHAMPION</button>' +
      '</span>';
  } else if (o.status === 'complete') {
    controls =
      '<button class="btn btn-gray btn-nav" onclick="submitUncrown()">↩ UNDO CROWN</button>';
  }
  panel.innerHTML =
    '<div class="session-card">' +
    _panelHeader('👑 GRAND FINAL', f) +
    `<table class="standings-table">${_panelTableHead}` +
    `<tbody>${_panelRows(f, { advance: false })}</tbody></table>` +
    '<div class="group-foot admin-only" style="justify-content:space-between; align-items:center;">' +
    `${controls}<a href="/sessions/${f.session_id}">OPEN SESSION →</a></div></div>`;
  section.style.display = '';
}

// ── Champion fanfare ──────────────────────────────────────────
// Crowning takes over the page, the record-takeover machinery from
// main.js (confetti, Web Audio fanfare, click-to-dismiss) with the
// texts swapped. Safe to repurpose: course-record fanfares only fire
// on session pages, never here.
function celebrateChampion(o) {
  const tk = document.getElementById('recordTakeover');
  if (!tk) return;
  const kicker = tk.querySelector('.rt-kicker');
  const title  = tk.querySelector('.rt-title');
  if (kicker) kicker.textContent = '★ YOUR CHAMPION ★';
  if (title)  title.innerHTML = 'TOURNAMENT<br>CHAMPION';
  celebrateRecord({ player: o.champion, time: '👑', track: o.name,
                    style: 'takeover' });
}

// ── Apply + live refresh ──────────────────────────────────────
function applyTournamentData(o) {
  if (_tDoneGroups) {
    o.groups.forEach(g => {
      if (g.done && !_tDoneGroups.has(g.label)) {
        showToast('info', `🏁 Group ${g.label} has finished its races`);
      }
    });
  }
  _tDoneGroups = new Set(o.groups.filter(g => g.done).map(g => g.label));

  // Finalists' seat colours drive the champion's name colour and the
  // confetti palette in the takeover.
  STATE.playerColors = (o.final && o.final.player_colors) || {};

  const wasCrowned = (_tPrevStatus && _tPrevStatus !== 'complete' &&
                      o.status === 'complete' && o.champion);
  _tPrevStatus = o.status;

  _tOverview = o;
  renderStatusStrip(o);
  renderBracket(o);
  renderGroups(o);
  renderFinal(o);
  renderChampionBanner(o);

  if (wasCrowned) celebrateChampion(o);
}

function _tStateKey(state) {
  const sessions = {};
  Object.keys(state.sessions || {}).sort().forEach(sid => {
    const s = state.sessions[sid];
    const norm = ids => [...ids].map(Number).sort((a, b) => a - b);
    sessions[sid] = { p: norm(s.pending), c: norm(s.confirmed) };
  });
  return JSON.stringify({ status: state.status, sessions });
}

async function refreshTournamentData() {
  if (!_tOverview || _tRefreshing) return false;
  _tRefreshing = true;
  try {
    const resp = await fetch(`/tournaments/${_tOverview.id}/data`);
    if (!resp.ok || !(resp.headers.get('content-type') || '').includes('json')) return false;
    applyTournamentData(await resp.json());
    return true;
  } catch (err) {
    console.error('tournament refresh failed', err);
    return false;
  } finally {
    _tRefreshing = false;
  }
}

async function pollTournamentState() {
  if (!_tOverview || document.visibilityState !== 'visible') return;
  try {
    const resp = await fetch(`/tournaments/${_tOverview.id}/state`);
    if (!resp.ok || !(resp.headers.get('content-type') || '').includes('json')) return;
    const state = await resp.json();
    Object.entries(state.sessions || {}).forEach(([sid, s]) => {
      const badge = document.getElementById(`watcherBadge-${sid}`);
      if (badge) badge.style.display = s.watcher ? '' : 'none';
    });
    const key = _tStateKey(state);
    if (key !== _tLiveKey && await refreshTournamentData()) _tLiveKey = key;
  } catch (_) { /* offline blip, try again next tick */ }
}

function startTournamentPolling() {
  setInterval(pollTournamentState, 5000);
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') pollTournamentState();
  });
}

// ── Advance to final ──────────────────────────────────────────
function openAdvanceModal() {
  const o = _tOverview;
  if (!o || o.status !== 'group') return;
  const unfinished = o.groups.filter(g => !g.done).map(g => g.label);
  if (unfinished.length && !confirm(
      `Group${unfinished.length > 1 ? 's' : ''} ${unfinished.join(', ')} ` +
      `${unfinished.length > 1 ? 'have' : 'has'} races left. Advance anyway?`)) {
    return;
  }

  const slots = document.getElementById('advanceSlots');
  if (!slots) return;
  const COLOR_NAMES = ['YELLOW', 'BLUE', 'RED', 'GREEN'];
  const seats = o.final_seats || 4;
  slots.innerHTML = '';
  for (let i = 0; i < seats; i++) {
    const q = o.qualifiers[i];
    const opts = ['<option value="">empty seat</option>'].concat(
      o.all_players.map(p =>
        `<option value="${esc(p)}"${q && q.player === p ? ' selected' : ''}>${esc(p)}</option>`));
    slots.insertAdjacentHTML('beforeend',
      `<div class="form-group">` +
      `<label class="form-label">${pdotc(PLAYER_COLORS[i])} P${i + 1} · ${COLOR_NAMES[i]}</label>` +
      `<select class="form-control advance-select">${opts.join('')}</select></div>`);
  }
  const tied = o.groups.filter(g => g.tie).map(g => g.label);
  if (tied.length) {
    slots.insertAdjacentHTML('beforeend',
      `<div class="form-hint">⚠ Points+wins tie at the cut line in group` +
      `${tied.length > 1 ? 's' : ''} ${tied.join(', ')}. Your picks here are the tiebreak.</div>`);
  }
  if (o.qualifiers.some(q => q.tie)) {
    slots.insertAdjacentHTML('beforeend',
      '<div class="form-hint">⚠ Runners-up are tied for the wildcard seat. ' +
      'Your pick here is the tiebreak.</div>');
  }
  slots.insertAdjacentHTML('beforeend',
    '<div class="form-hint">Seat order = P1–P4 controller order in the final ' +
    '(drives auto-capture colours).</div>');
  document.getElementById('advanceModal')?.classList.add('active');
}

function closeAdvanceModal() {
  document.getElementById('advanceModal')?.classList.remove('active');
}

async function submitAdvance() {
  const seats = [...document.querySelectorAll('.advance-select')].map(s => s.value);
  // Seat index = controller number: a gap would silently renumber every
  // seat after it, so empty seats are only allowed at the end.
  const filled = seats.filter(Boolean);
  const packed = seats.slice(0, filled.length);
  if (packed.some(v => !v)) {
    showToast('error', 'Fill seats from P1 down with no gaps (seat = controller)');
    return;
  }
  const picks = filled;
  if (picks.length < 2) {
    showToast('error', 'The final needs at least 2 players');
    return;
  }
  if (new Set(picks.map(p => p.toLowerCase())).size !== picks.length) {
    showToast('error', 'The same player is in two seats');
    return;
  }
  const btn = document.getElementById('advanceBtn');
  if (btn) btn.disabled = true;
  try {
    const resp = await fetch(`/tournaments/${_tOverview.id}/advance`, {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify({ players: picks }),
    });
    const data = await resp.json();
    if (data.success) {
      closeAdvanceModal();
      showToast('success', '🏁 Grand Final created, finalists locked in');
      await refreshTournamentData();
    } else {
      showToast('error', data.error || 'Advance failed');
    }
  } catch (err) {
    console.error(err);
    showToast('error', 'Network error');
  } finally {
    if (btn) btn.disabled = false;
  }
}

// ── Crown / undo ──────────────────────────────────────────────
async function submitComplete() {
  const o = _tOverview;
  const f = o && o.final;
  if (!f) return;
  if (!(f.standings || []).length) {
    showToast('error', 'The final has no confirmed races yet');
    return;
  }
  const st     = f.standings;
  const leader = st[0].player;
  let champion = '';
  // Exact points+wins tie at the top: the leader order is arbitrary, so
  // the admin picks the champion by name.
  if (st.length > 1 && st[1].points === st[0].points && st[1].wins === st[0].wins) {
    const tied  = st.filter(s => s.points === st[0].points && s.wins === st[0].wins)
                    .map(s => s.player);
    const entry = prompt(
      `${tied.join(' and ')} are tied on points and wins. Type the champion's name:`,
      leader);
    if (entry === null) return;
    const match = (f.players || []).find(p => p.toLowerCase() === entry.trim().toLowerCase());
    if (!match) {
      showToast('error', `${entry.trim()} is not a finalist`);
      return;
    }
    champion = match;
  } else if (!confirm(`Crown ${leader} as tournament champion?`)) {
    return;
  }
  try {
    const resp = await fetch(`/tournaments/${o.id}/complete`, {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify(champion ? { champion } : {}),
    });
    const data = await resp.json();
    if (data.success) {
      showToast('success', `👑 ${data.champion} is the champion!`);
      await refreshTournamentData();
    } else {
      showToast('error', data.error || 'Could not crown a champion');
    }
  } catch (err) {
    console.error(err);
    showToast('error', 'Network error');
  }
}

async function submitUncrown() {
  const o = _tOverview;
  if (!o) return;
  if (!confirm('Undo the crowning and go back to the Grand Final? (Its races are kept.)')) return;
  try {
    const resp = await fetch(`/tournaments/${o.id}/uncrown`, {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    '{}',
    });
    const data = await resp.json();
    if (data.success) {
      showToast('success', 'Crown removed, back to the Grand Final');
      await refreshTournamentData();
    } else {
      showToast('error', data.error || 'Could not undo the crowning');
    }
  } catch (err) {
    console.error(err);
    showToast('error', 'Network error');
  }
}

async function backToGroups() {
  const o = _tOverview;
  if (!o) return;
  if (!confirm('Delete the Grand Final and ALL its races, and reopen the group stage?')) return;
  try {
    const resp = await fetch(`/tournaments/${o.id}/final`, { method: 'DELETE' });
    const data = await resp.json();
    if (data.success) {
      showToast('success', 'Back to the group stage');
      await refreshTournamentData();
    } else {
      showToast('error', data.error || 'Could not reopen the groups');
    }
  } catch (err) {
    console.error(err);
    showToast('error', 'Network error');
  }
}

// ── Edit tournament ───────────────────────────────────────────
function openEditTournamentModal() {
  const o = _tOverview;
  if (!o) return;
  const nameInput = document.getElementById('editTournamentName');
  if (nameInput) nameInput.value = o.name;
  const races = document.getElementById('editTournamentRaces');
  if (races) races.value = String(o.races_per_heat);

  // One input per player, grouped like the draw. Group rosters cover
  // everyone; a final-only tournament lists its finalists instead.
  const wrap = document.getElementById('editTournamentPlayers');
  if (wrap) {
    const blocks = o.groups.length
      ? o.groups.map(g => ({ title: `GROUP ${g.label}`, block: g }))
      : (o.final ? [{ title: 'GRAND FINAL', block: o.final }] : []);
    wrap.innerHTML = blocks.map(({ title, block }) =>
      `<div class="form-label" style="margin-top:10px;">${esc(title)}</div>` +
      block.players.map(p =>
        `<div class="player-input-row">` +
        `<span class="player-num">${pdotc(block.player_colors[p]) || '·'}</span>` +
        `<input type="text" class="form-control edit-player-name"` +
        ` value="${esc(p)}" data-original="${esc(p)}" maxlength="30" autocomplete="off">` +
        `</div>`).join('')
    ).join('');
  }
  document.getElementById('editTournamentModal')?.classList.add('active');
  setTimeout(() => nameInput?.focus(), 50);
}

function closeEditTournamentModal() {
  document.getElementById('editTournamentModal')?.classList.remove('active');
}

async function submitEditTournament() {
  const o = _tOverview;
  if (!o) return;
  const name = document.getElementById('editTournamentName')?.value.trim();
  if (!name) {
    document.getElementById('editTournamentName')?.focus();
    return;
  }
  const races = parseInt(document.getElementById('editTournamentRaces')?.value, 10) || o.races_per_heat;

  const renames = [];
  let bad = false;
  document.querySelectorAll('#editTournamentPlayers .edit-player-name').forEach(inp => {
    const from = inp.dataset.original;
    const to   = inp.value.trim();
    if (!to) { bad = true; inp.focus(); return; }
    if (to !== from) renames.push({ from, to });
  });
  if (bad) {
    showToast('error', 'Player names cannot be empty');
    return;
  }

  const btn = document.getElementById('editTournamentBtn');
  if (btn) btn.disabled = true;
  try {
    const resp = await fetch(`/tournaments/${o.id}`, {
      method:  'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify({ name, races_per_heat: races, renames }),
    });
    const data = await resp.json();
    if (data.success) {
      closeEditTournamentModal();
      showToast('success', 'Tournament updated');
      // The marquee is server-rendered, keep it in step without a reload.
      const h1 = document.querySelector('.marquee h1');
      if (h1) h1.textContent = `🏆 ${name}`;
      document.title = `🏆 ${name} – Beerio Kart Pro`;
      await refreshTournamentData();
    } else {
      showToast('error', data.error || 'Update failed');
    }
  } catch (err) {
    console.error(err);
    showToast('error', 'Network error');
  } finally {
    if (btn) btn.disabled = false;
  }
}

// ── Big screen (spectator) mode ───────────────────────────────
function enterBigScreen() {
  document.documentElement.requestFullscreen?.();
}

// ── Init ──────────────────────────────────────────────────────
document.addEventListener('DOMContentLoaded', () => {
  if (!window.TOURNAMENT_SEED) return;
  applyTournamentData(window.TOURNAMENT_SEED);
  startTournamentPolling();
});

window.openAdvanceModal  = openAdvanceModal;
window.closeAdvanceModal = closeAdvanceModal;
window.submitAdvance     = submitAdvance;
window.submitComplete    = submitComplete;
window.submitUncrown     = submitUncrown;
window.backToGroups      = backToGroups;
window.enterBigScreen    = enterBigScreen;
window.openEditTournamentModal  = openEditTournamentModal;
window.closeEditTournamentModal = closeEditTournamentModal;
window.submitEditTournament     = submitEditTournament;
