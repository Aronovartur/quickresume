(function () {
  'use strict';

  // ---- live status while the recording is saving / transcribing -------------
  const box = document.getElementById('status-box');
  if (box && box.dataset.poll === '1') {
    const startStatus = box.dataset.status;
    const poll = async () => {
      try {
        const response = await fetch(box.dataset.statusUrl, { credentials: 'same-origin' });
        if (!response.ok) return;
        const data = await response.json();
        if (data.status !== startStatus || data.stale) {
          window.location.reload();
          return;
        }
        const bar = box.querySelector('[data-role=bar]');
        const percent = box.querySelector('[data-role=percent]');
        if (bar) bar.style.width = `${data.progress}%`;
        if (percent) percent.textContent = data.progress;
      } catch (err) { /* transient: try again on the next tick */ }
    };
    setInterval(poll, 3000);
  }

  // ---- click a time to play from there --------------------------------------
  const players = Array.from(document.querySelectorAll('audio[data-track]'));
  function playFrom(seconds) {
    if (!players.length) return;
    players.forEach((audio) => {
      try { audio.currentTime = seconds; } catch (e) { /* metadata not loaded yet */ }
      audio.play().catch(() => {});
    });
  }
  document.addEventListener('click', (event) => {
    const link = event.target.closest('.seg .ts, .seg-link');
    if (!link) return;
    const start = parseFloat((link.closest('.seg') || link).dataset.start);
    if (!Number.isNaN(start)) playFrom(start);
  });

  // Keep several tracks in step: pausing or scrubbing one does the same to the others.
  if (players.length > 1) {
    players.forEach((audio) => {
      audio.addEventListener('pause', () => players.forEach((o) => { if (o !== audio && !o.paused) o.pause(); }));
      audio.addEventListener('play', () => players.forEach((o) => {
        if (o !== audio) { try { o.currentTime = audio.currentTime; } catch (e) {} if (o.paused) o.play().catch(() => {}); }
      }));
      audio.addEventListener('seeked', () => players.forEach((o) => {
        if (o !== audio && Math.abs(o.currentTime - audio.currentTime) > 0.5) o.currentTime = audio.currentTime;
      }));
    });
  }

  // ---- highlight the line being played --------------------------------------
  const lines = Array.from(document.querySelectorAll('.seg'));
  if (players.length && lines.length) {
    players[0].addEventListener('timeupdate', () => {
      const t = players[0].currentTime;
      lines.forEach((line) => {
        line.classList.toggle('playing', t >= parseFloat(line.dataset.start) && t < parseFloat(line.dataset.end));
      });
    });
  }

  // ---- transcript search ----------------------------------------------------
  const search = document.getElementById('transcript-search');
  if (search) {
    search.addEventListener('input', () => {
      const needle = search.value.trim().toLowerCase();
      lines.forEach((line) => {
        line.style.display = !needle || line.textContent.toLowerCase().includes(needle) ? '' : 'none';
      });
    });
  }
})();
