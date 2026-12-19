// The host and the TV use the server's position in the show, so polling,
// refreshing or joining late never restarts it. No player browser chooses
// the winner. `control(action, started)` is the host's remote: back, pause,
// next and skip, also on the arrow keys and space. Screens without it watch.
const showAwards = (() => {
  let stage, timer, current, keys;
  function close() {
    clearTimeout(timer);
    if (keys) document.removeEventListener('keydown', keys);
    stage?.close();
    stage?.remove();
    stage = current = keys = null;
  }
  return (tournament, refresh, control) => {
    const show = tournament?.ceremony;
    if (!show) return close();
    clearTimeout(timer);
    const {started, elapsed, intro, duration, awards, paused, replay} = show;
    const start = performance.now() - elapsed;
    if (!stage) {
      stage = document.createElement('dialog');
      stage.className = 'awards-stage';
      stage.setAttribute('aria-label', 'Tournament awards');
      stage.addEventListener('cancel', e => e.preventDefault());
      stage.innerHTML = `
        <div class="award-rays" aria-hidden="true"></div>
        <header><span>★ Tournament awards</span><b></b></header>
        <article aria-live="polite" aria-atomic="true"></article>
        <footer>
          <span></span>
          ${control ? `<nav class="admin-only award-remote">
            <button data-act="prev" title="Back (←)">‹ Back</button>
            <button data-act="pause" title="Pause (space)">Pause</button>
            <button data-act="next" title="Next (→)">Next ›</button>
            <button data-act="skip">${replay ? 'End replay' : 'Skip to champion'} →</button>
          </nav>` : ''}
          <div class="award-progress"></div>
        </footer>`;
      document.body.appendChild(stage);
      stage.showModal();
    }
    stage.classList.toggle('paused', !!paused);
    if (control) {
      const act = action => control(action === 'pause' && paused ? 'resume' : action, started);
      stage.querySelectorAll('.award-remote button').forEach(b => {
        b.onclick = () => act(b.dataset.act);
      });
      stage.querySelector('[data-act="pause"]').textContent = paused ? 'Resume' : 'Pause';
      if (keys) document.removeEventListener('keydown', keys);
      keys = e => {
        const action = {ArrowLeft: 'prev', ArrowRight: 'next', ' ': 'pause'}[e.key];
        if (!action || e.repeat) return;
        e.preventDefault();
        act(action);
      };
      document.addEventListener('keydown', keys);
    }

    function advance() {
      const now = paused ? elapsed : performance.now() - start;
      const index = now < intro ? -1 : Math.floor((now - intro) / duration);
      if (index >= awards.length && !paused) {
        // Keep the last card up until we have the official result.
        timer = setTimeout(refresh, 100);
        return;
      }
      const remaining = intro + (index + 1) * duration - now;
      const key = `${tournament.id}-${started}-${index}-${paused}`;
      if (current !== key) {
        const card = `${tournament.id}-${started}-${index}`;
        const fresh = !current?.startsWith(card + '-');
        current = key;
        const award = awards[index];
        const num = n => String(n).padStart(2, '0');
        stage.querySelector('header b').textContent = award
          ? `${num(index+1)} / ${num(awards.length)}` : 'Grand Final';
        stage.querySelector('footer span').textContent = (paused ? 'Paused · ' : '') + (
          index + 1 === awards.length ? 'Up next · Champion reveal'
          : replay ? 'Grand Final · Awards replay' : 'Grand Final · Awards');
        const winners = award?.players.join('  /  ') || 'Awards';
        if (fresh) stage.querySelector('article').innerHTML = `
          <div class="award-medal" aria-hidden="true">${award?.image
            ? `<img src="${esc(award.image)}" alt="">` : award?.icon || '🏆'}</div>
          <h2>${esc(award?.title || tournament.name)}</h2>
          <strong style="--letters:${Math.max(10, winners.length)}">${esc(winners)}</strong>
          <p>${esc(award?.detail || 'Before we crown the champion…')}</p>`;
        stage.querySelector('.award-progress').innerHTML = awards.map((_, i) =>
          `<i class="${i < index ? 'past' : i === index ? 'playing' : ''}"></i>`).join('');
        stage.style.setProperty('--remaining', remaining + 'ms');
        stage.style.setProperty('--done', index < 0 ? 0 : 1 - remaining / duration);
      }
      if (!paused) timer = setTimeout(advance, remaining + 15);
    }
    advance();
  };
})();
