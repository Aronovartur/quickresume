/*
 * Interview recorder.
 *
 * Records two separate audio tracks in the browser — "their" audio (a loopback
 * device such as BlackHole / VB-Cable, or a shared browser tab) and your own
 * microphone — and uploads each as small chunks while recording, so a closed tab
 * loses seconds rather than the whole interview. Nothing joins the meeting; the
 * audio never leaves your own QuickResume server.
 */
(function () {
  'use strict';

  const root = document.getElementById('recorder');
  if (!root) return;

  const TIMESLICE_MS = 5000;     // one chunk per track every 5 s
  const MAX_TRIES = 6;           // per chunk, with exponential backoff
  const SILENCE_WARN_MS = 20000; // no sound on "their" track for this long -> warn
  const LOUD_RMS = 0.01;
  const TAB = '__tab__';
  const STORAGE_KEY = 'quickresume.interview.devices';
  const LOOPBACK_RE = /blackhole|vb-?cable|cable output|loopback|soundflower|stereo mix|what u hear|monitor of|virtual/i;

  const $ = (id) => document.getElementById(id);
  const el = {
    title: $('rec-title'), application: $('rec-application'), meeting: $('rec-meeting'),
    openMeeting: $('open-meeting'), consent: $('rec-consent'), consentNote: $('rec-consent-note'),
    modeTab: $('mode-tab'), modeLoop: $('mode-loop'), themTab: $('them-tab'), themLoop: $('them-loop'),
    howtoTab: $('howto-tab'), howtoLoop: $('howto-loop'), howtoName: $('howto-name'),
    srcThem: $('src-them'), srcYou: $('src-you'), meterThem: $('meter-them'), meterYou: $('meter-you'),
    refresh: $('refresh-devices'), test: $('test-levels'), deviceNote: $('device-note'),
    dot: $('rec-dot'), timer: $('rec-timer'), state: $('rec-state'), warning: $('rec-warning'),
    sent: $('stat-sent'), chunks: $('stat-chunks'), pending: $('stat-pending'), failed: $('stat-failed'),
    start: $('btn-start'), stop: $('btn-stop'), retry: $('btn-retry'), unsupported: $('unsupported'),
  };
  const csrf = (root.querySelector('[name=csrfmiddlewaretoken]') || {}).value || '';

  const state = {
    phase: 'idle',            // idle | testing | recording | finishing
    session: null,
    tracks: {},               // speaker -> {stream, owned, recorder, seq, mime, level, lastLoud, source}
    queue: [], uploading: false, uploaded: 0, sent: 0, failed: [],
    startedAt: 0, timerId: 0, rafId: 0, ctx: null,
  };

  // ------------------------------------------------------------------ helpers

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  function formatClock(seconds) {
    const s = Math.floor(seconds);
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
    const pad = (n) => String(n).padStart(2, '0');
    return h ? `${h}:${pad(m)}:${pad(r)}` : `${m}:${pad(r)}`;
  }

  function formatBytes(n) {
    if (n < 1024 * 1024) return `${Math.round(n / 1024)} KB`;
    return `${(n / 1024 / 1024).toFixed(1)} MB`;
  }

  function store(key, value) {
    try {
      const all = JSON.parse(localStorage.getItem(STORAGE_KEY) || '{}');
      all[key] = value;
      localStorage.setItem(STORAGE_KEY, JSON.stringify(all));
    } catch (e) { /* private mode: remembering devices is a convenience only */ }
  }

  function stored(key) {
    try { return (JSON.parse(localStorage.getItem(STORAGE_KEY) || '{}'))[key] || ''; } catch (e) { return ''; }
  }

  // Zoom's desktop-app links can't be captured by a browser; its web client can.
  function meetingUrl(raw) {
    let u;
    try { u = new URL(raw); } catch (e) { return ''; }
    if (u.protocol !== 'https:' && u.protocol !== 'http:') return '';
    if (/(^|\.)zoom\.(us|com)$/i.test(u.hostname)) {
      const m = u.pathname.match(/^\/j\/(\d+)/);
      if (m) return `${u.origin}/wc/join/${m[1]}${u.search}`;
    }
    return u.toString();
  }

  function showWarning(message) {
    el.warning.textContent = message || '';
    el.warning.style.display = message ? '' : 'none';
  }

  function setFieldErrors(errors) {
    root.querySelectorAll('[data-error-for]').forEach((node) => {
      const list = errors && errors[node.dataset.errorFor];
      node.textContent = list ? list.join(' ') : '';
    });
  }

  // ------------------------------------------------------------------ capability check

  const supported = !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia && window.MediaRecorder);
  if (!supported || !window.isSecureContext) {
    el.unsupported.style.display = '';
    el.unsupported.textContent = !window.isSecureContext
      ? 'Browsers only allow audio capture on https:// pages or on localhost. Open QuickResume over HTTPS (or at http://localhost:8000).'
      : 'This browser can\'t record audio here. Use a current Chrome, Edge, Firefox or Safari.';
    el.start.disabled = true;
    el.test.disabled = true;
    return;
  }
  // Only Chromium browsers can share a tab's audio; Safari and Firefox share video only.
  const canShareTab = !!navigator.mediaDevices.getDisplayMedia && /\b(Chrome|Chromium|Edg)\//.test(navigator.userAgent);

  // ------------------------------------------------------------------ capture method

  // 'tab' = share a browser tab; 'loop' = read a loopback input device.
  function themMode() { return el.modeTab.checked ? 'tab' : 'loop'; }
  function themValue() { return themMode() === 'tab' ? TAB : el.srcThem.value; }

  function applyMode(mode) {
    if (mode === 'tab' && !canShareTab) mode = 'loop';
    el.modeTab.checked = mode === 'tab';
    el.modeLoop.checked = mode === 'loop';
    el.themTab.style.display = mode === 'tab' ? '' : 'none';
    el.themLoop.style.display = mode === 'loop' ? '' : 'none';
    el.howtoTab.style.display = mode === 'tab' ? '' : 'none';
    el.howtoLoop.style.display = mode === 'loop' ? '' : 'none';
    el.howtoName.textContent = mode === 'tab' ? 'Browser tab' : 'loopback device';
    checkSameDevice();
  }

  function chooseMode(mode) {
    if (state.phase === 'testing') stopTest();
    store('mode', mode);
    applyMode(mode);
    refreshNote();
  }

  if (!canShareTab) {
    el.modeTab.disabled = true;
    el.modeTab.parentNode.title = 'Sharing a tab\u2019s audio works in Chrome and Edge only.';
  }

  // ------------------------------------------------------------------ devices

  async function loadDevices() {
    el.deviceNote.textContent = '';
    state.micBlocked = false;
    try {
      // Device names are blank until the page has been granted microphone access once.
      const probe = await navigator.mediaDevices.getUserMedia({ audio: true });
      probe.getTracks().forEach((t) => t.stop());
    } catch (err) {
      state.micBlocked = true;
      el.deviceNote.textContent = 'Microphone access was blocked, so devices can\'t be listed. Allow it in the address bar and press “Refresh devices”.';
    }
    const inputs = (await navigator.mediaDevices.enumerateDevices())
      .filter((d) => d.kind === 'audioinput' && d.deviceId !== 'communications');

    const fill = (select) => {
      const previous = select.value;
      select.innerHTML = '';
      inputs.forEach((d, i) => {
        const o = document.createElement('option');
        o.value = d.deviceId;
        o.textContent = d.label || `Audio input ${i + 1}`;
        select.appendChild(o);
      });
      return previous;
    };
    fill(el.srcThem);
    fill(el.srcYou);

    const has = (select, value) => value && Array.from(select.options).some((o) => o.value === value);
    const loopback = inputs.find((d) => LOOPBACK_RE.test(d.label));
    const themChoice = [stored('them'), loopback && loopback.deviceId].find((v) => has(el.srcThem, v));
    if (themChoice) el.srcThem.value = themChoice;
    state.loopbackFound = !!loopback;
    // First visit: a detected loopback device wins, otherwise tab sharing needs no setup at all.
    const savedMode = stored('mode');
    applyMode(savedMode === 'tab' || savedMode === 'loop' ? savedMode : (loopback || !canShareTab ? 'loop' : 'tab'));
    const youChoice = [stored('you'), 'default'].find((v) => has(el.srcYou, v))
      || (inputs.find((d) => !LOOPBACK_RE.test(d.label)) || {}).deviceId;
    if (youChoice) el.srcYou.value = youChoice;

    refreshNote();
    checkSameDevice();
  }

  function refreshNote() {
    if (state.micBlocked) return;
    if (themMode() === 'tab') {
      el.deviceNote.textContent = '';
    } else if (!state.loopbackFound) {
      el.deviceNote.textContent = canShareTab
        ? 'No loopback device found. Install one (steps below) and press “Refresh devices”, or switch to Browser tab, which needs no setup.'
        : 'No loopback device found. Install one (steps below) and press “Refresh devices”. Sharing a tab’s audio needs Chrome or Edge.';
    } else {
      el.deviceNote.textContent = '';
    }
  }

  function checkSameDevice() {
    if (themMode() === 'loop' && el.srcThem.value && el.srcThem.value === el.srcYou.value) {
      showWarning('“Their audio” and “Your microphone” are the same device, so both tracks would hold the same sound.');
    } else if (state.phase !== 'recording') {
      showWarning('');
    }
  }

  // ------------------------------------------------------------------ audio sources and meters

  function audioContext() {
    if (!state.ctx) state.ctx = new (window.AudioContext || window.webkitAudioContext)();
    if (state.ctx.state === 'suspended') state.ctx.resume();
    return state.ctx;
  }

  async function openSource(value, isThem) {
    if (value === TAB) {
      const display = await navigator.mediaDevices.getDisplayMedia({
        video: true, // required by browsers even though only the audio is used
        audio: { echoCancellation: false, noiseSuppression: false, autoGainControl: false },
      });
      const audio = display.getAudioTracks();
      if (!audio.length) {
        display.getTracks().forEach((t) => t.stop());
        throw new Error('No audio was shared. In the share dialog pick a Chrome Tab and tick “Also share tab audio”.');
      }
      return { stream: new MediaStream(audio), owned: display };
    }
    const processing = !isThem; // processing helps a microphone but would mangle a loopback feed
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        deviceId: value ? { exact: value } : undefined,
        echoCancellation: processing, noiseSuppression: processing, autoGainControl: processing,
      },
    });
    return { stream, owned: stream };
  }

  function attachMeter(track) {
    const ctx = audioContext();
    const analyser = ctx.createAnalyser();
    analyser.fftSize = 1024;
    ctx.createMediaStreamSource(track.stream).connect(analyser); // not routed to the speakers: no echo
    track.analyser = analyser;
    track.samples = new Uint8Array(analyser.fftSize);
    track.level = 0;
    track.lastLoud = Date.now();
  }

  function measure(track) {
    track.analyser.getByteTimeDomainData(track.samples);
    let sum = 0;
    for (let i = 0; i < track.samples.length; i++) {
      const v = (track.samples[i] - 128) / 128;
      sum += v * v;
    }
    track.level = Math.sqrt(sum / track.samples.length);
    if (track.level > LOUD_RMS) track.lastLoud = Date.now();
  }

  function drawMeters() {
    ['you', 'them'].forEach((speaker) => {
      const track = state.tracks[speaker];
      const meter = speaker === 'you' ? el.meterYou : el.meterThem;
      if (!track || !track.analyser) { meter.firstElementChild.style.width = '0'; return; }
      measure(track);
      const pct = Math.min(100, Math.round(Math.sqrt(track.level) * 140));
      meter.firstElementChild.style.width = `${pct}%`;
      meter.classList.toggle('hot', pct > 92);
    });
    if (state.phase === 'recording') {
      const them = state.tracks.them;
      if (them && Date.now() - them.lastLoud > SILENCE_WARN_MS && !them.ended) {
        showWarning('No sound on “Their audio” for a while. Check that the meeting’s speaker output is routed to your loopback device (see the setup guide).');
      } else if (!state.failed.length && !(state.tracks.you && state.tracks.you.endedNote) && !(them && them.endedNote)) {
        showWarning('');
      }
    }
    state.rafId = requestAnimationFrame(drawMeters);
  }

  async function openTracks() {
    // Tab sharing needs the click's user activation, so it is requested before anything else.
    const order = themMode() === 'tab' ? ['them', 'you'] : ['you', 'them'];
    const opened = {};
    try {
      for (const speaker of order) {
        const value = speaker === 'them' ? themValue() : el.srcYou.value;
        const { stream, owned } = await openSource(value, speaker === 'them');
        opened[speaker] = { speaker, stream, owned, source: value, seq: 0, mime: '' };
        attachMeter(opened[speaker]);
        stream.getAudioTracks()[0].addEventListener('ended', () => onSourceEnded(opened[speaker]));
      }
    } catch (err) {
      Object.values(opened).forEach(releaseTrack);
      throw err;
    }
    state.tracks = opened;
  }

  function releaseTrack(track) {
    try { track.owned.getTracks().forEach((t) => t.stop()); } catch (e) { /* already stopped */ }
    try { track.stream.getTracks().forEach((t) => t.stop()); } catch (e) { /* already stopped */ }
  }

  function releaseAll() {
    Object.values(state.tracks).forEach(releaseTrack);
    state.tracks = {};
    cancelAnimationFrame(state.rafId);
    drawMetersOnce();
  }

  function drawMetersOnce() {
    el.meterYou.firstElementChild.style.width = '0';
    el.meterThem.firstElementChild.style.width = '0';
  }

  function onSourceEnded(track) {
    if (state.phase !== 'recording') return;
    track.ended = true;
    track.endedNote = true;
    const label = track.speaker === 'them' ? 'Their audio' : 'Your microphone';
    showWarning(`${label} stopped (the device was unplugged or sharing ended). The other track is still recording.`);
  }

  // ------------------------------------------------------------------ test mode

  async function startTest() {
    if (state.phase !== 'idle') return;
    try {
      await openTracks();
    } catch (err) {
      showWarning(err.message || 'Could not open the selected audio sources.');
      return;
    }
    state.phase = 'testing';
    el.test.textContent = 'Stop test';
    el.start.disabled = true;
    drawMeters();
  }

  function stopTest() {
    releaseAll();
    state.phase = 'idle';
    el.test.textContent = 'Test levels';
    el.start.disabled = false;
  }

  // ------------------------------------------------------------------ upload queue

  function updateStats() {
    el.sent.textContent = formatBytes(state.sent);
    el.chunks.textContent = String(state.uploaded);
    el.pending.textContent = String(state.queue.length);
    el.failed.textContent = String(state.failed.length);
    el.retry.style.display = state.failed.length ? '' : 'none';
  }

  async function sendChunk(item) {
    const body = new FormData();
    body.append('chunk', item.blob, 'chunk.bin');
    body.append('seq', String(item.seq));
    body.append('speaker', item.speaker);
    body.append('mime', item.mime);
    const response = await fetch(state.session.chunk_url, {
      method: 'POST', body, headers: { 'X-CSRFToken': csrf }, credentials: 'same-origin',
    });
    if (response.status === 400 || response.status === 403 || response.status === 404) {
      const permanent = new Error(`Upload rejected (${response.status})`);
      permanent.permanent = true;
      throw permanent;
    }
    if (!response.ok) throw new Error(`Upload failed (${response.status})`);
  }

  async function pump() {
    if (state.uploading) return;
    state.uploading = true;
    try {
      while (state.queue.length) {
        const item = state.queue[0];
        try {
          await sendChunk(item);
          state.queue.shift();
          state.uploaded += 1;
          state.sent += item.blob.size;
        } catch (err) {
          item.tries = (item.tries || 0) + (err.permanent ? MAX_TRIES : 1);
          if (item.tries >= MAX_TRIES) {
            state.queue.shift();
            state.failed.push(item);
            showWarning('Some audio could not be uploaded. Check your connection, then press “Retry failed uploads”.');
          } else {
            await sleep(Math.min(1000 * 2 ** item.tries, 15000));
          }
        }
        updateStats();
      }
    } finally {
      state.uploading = false;
      updateStats();
    }
  }

  function enqueue(track, blob) {
    state.queue.push({ speaker: track.speaker, seq: track.seq, blob, mime: track.mime, tries: 0 });
    track.seq += 1;
    updateStats();
    pump();
  }

  async function drainQueue() {
    while (state.queue.length || state.uploading) await sleep(250);
  }

  // ------------------------------------------------------------------ recording

  function pickMime() {
    const candidates = ['audio/webm;codecs=opus', 'audio/webm', 'audio/ogg;codecs=opus', 'audio/mp4'];
    return candidates.find((t) => MediaRecorder.isTypeSupported(t)) || '';
  }

  function setPhase(phase, label, badge) {
    state.phase = phase;
    el.state.textContent = label;
    el.state.className = `badge ${badge}`;
    el.dot.classList.toggle('live', phase === 'recording');
    const recording = phase === 'recording' || phase === 'finishing';
    el.start.style.display = recording ? 'none' : '';
    el.stop.style.display = phase === 'recording' ? '' : 'none';
    el.test.disabled = recording;
    el.refresh.disabled = recording;
    [el.title, el.application, el.meeting, el.consent, el.consentNote, el.srcThem, el.srcYou, el.modeTab, el.modeLoop]
      .forEach((node) => { node.disabled = recording || (node === el.modeTab && !canShareTab); });
  }

  async function startRecording() {
    setFieldErrors(null);
    showWarning('');
    if (state.phase === 'testing') stopTest();

    const title = el.title.value.trim() || `Interview ${new Date().toLocaleString()}`;
    if (!el.consent.checked) {
      setFieldErrors({ consent_confirmed: ['Confirm that you are allowed to record this conversation.'] });
      return;
    }
    el.start.disabled = true;
    try {
      await openTracks();
    } catch (err) {
      showWarning(err.message || 'Could not open the selected audio sources.');
      el.start.disabled = false;
      return;
    }

    const form = new FormData();
    form.append('title', title);
    form.append('application', el.application.value);
    form.append('meeting_url', el.meeting.value.trim());
    form.append('consent_confirmed', 'on');
    form.append('consent_note', el.consentNote.value.trim());
    let response;
    try {
      response = await fetch(root.dataset.startUrl, {
        method: 'POST', body: form, headers: { 'X-CSRFToken': csrf }, credentials: 'same-origin',
      });
    } catch (err) {
      releaseAll();
      showWarning('Could not reach the server to start the recording.');
      el.start.disabled = false;
      return;
    }
    if (!response.ok) {
      releaseAll();
      const data = await response.json().catch(() => ({}));
      setFieldErrors(data.errors);
      showWarning('Fix the highlighted fields and try again.');
      el.start.disabled = false;
      return;
    }
    state.session = await response.json();
    state.queue = []; state.failed = []; state.uploaded = 0; state.sent = 0;
    updateStats();

    const mimeType = pickMime();
    Object.values(state.tracks).forEach((track) => {
      track.recorder = new MediaRecorder(track.stream, mimeType ? { mimeType, audioBitsPerSecond: 64000 } : undefined);
      track.mime = track.recorder.mimeType || mimeType;
      track.recorder.ondataavailable = (event) => { if (event.data && event.data.size) enqueue(track, event.data); };
      track.stopped = new Promise((resolve) => { track.recorder.onstop = resolve; });
      track.recorder.start(TIMESLICE_MS);
    });

    state.startedAt = Date.now();
    el.timer.textContent = '0:00';
    state.timerId = setInterval(() => { el.timer.textContent = formatClock((Date.now() - state.startedAt) / 1000); }, 500);
    el.start.disabled = false;
    setPhase('recording', 'Recording', 'badge-red');
    cancelAnimationFrame(state.rafId);
    drawMeters();
  }

  async function finish(force) {
    const counts = {};
    Object.values(state.tracks).forEach((track) => { counts[track.speaker] = track.seq; });
    const duration = (state.finishedAt - state.startedAt) / 1000;
    const response = await fetch(state.session.finish_url, {
      method: 'POST', credentials: 'same-origin',
      headers: { 'X-CSRFToken': csrf, 'Content-Type': 'application/json' },
      body: JSON.stringify({ counts, duration, force: !!force }),
    });
    if (response.ok) {
      const data = await response.json();
      window.location.href = data.detail_url;
      return;
    }
    if (response.status === 409) {
      showWarning('Some audio chunks never reached the server. Retry the failed uploads, or finish with what was received.');
      el.retry.style.display = '';
      el.retry.textContent = 'Retry failed uploads';
      showFinishAnyway();
      return;
    }
    showWarning('The server could not finish the recording. Your audio is safe — open the interview from the list to finish it.');
  }

  function showFinishAnyway() {
    let button = $('btn-finish-anyway');
    if (!button) {
      button = document.createElement('button');
      button.type = 'button';
      button.id = 'btn-finish-anyway';
      button.className = 'btn btn-secondary';
      button.textContent = 'Finish with what was received';
      button.addEventListener('click', () => finish(true));
      el.retry.parentNode.appendChild(button);
    }
  }

  async function stopRecording() {
    if (state.phase !== 'recording') return;
    state.finishedAt = Date.now();
    setPhase('finishing', 'Uploading…', 'badge-yellow');
    clearInterval(state.timerId);

    const stops = Object.values(state.tracks).map((track) => {
      if (track.recorder && track.recorder.state !== 'inactive') track.recorder.stop();
      return track.stopped;
    });
    await Promise.all(stops);
    await drainQueue();
    cancelAnimationFrame(state.rafId);
    drawMetersOnce();

    // Counts are read before the streams are released.
    await finish(false);
    Object.values(state.tracks).forEach(releaseTrack);
  }

  async function retryFailed() {
    const items = state.failed.splice(0);
    items.forEach((item) => { item.tries = 0; });
    state.queue.push(...items);
    updateStats();
    showWarning('');
    pump();
    if (state.phase === 'finishing') {
      await drainQueue();
      await finish(false);
    }
  }

  // ------------------------------------------------------------------ wiring

  el.srcThem.addEventListener('change', () => { store('them', el.srcThem.value); checkSameDevice(); if (state.phase === 'testing') { stopTest(); startTest(); } });
  el.modeTab.addEventListener('change', () => chooseMode('tab'));
  el.modeLoop.addEventListener('change', () => chooseMode('loop'));
  el.srcYou.addEventListener('change', () => { store('you', el.srcYou.value); checkSameDevice(); if (state.phase === 'testing') { stopTest(); startTest(); } });
  el.refresh.addEventListener('click', loadDevices);
  el.test.addEventListener('click', () => (state.phase === 'testing' ? stopTest() : startTest()));
  el.start.addEventListener('click', startRecording);
  el.stop.addEventListener('click', stopRecording);
  el.retry.addEventListener('click', retryFailed);
  el.meeting.addEventListener('input', () => { el.openMeeting.disabled = !meetingUrl(el.meeting.value.trim()); });
  el.openMeeting.addEventListener('click', () => {
    const url = meetingUrl(el.meeting.value.trim());
    if (url) window.open(url, '_blank', 'noopener');
  });

  window.addEventListener('beforeunload', (event) => {
    if (state.phase === 'recording' || state.phase === 'finishing' || state.queue.length) {
      event.preventDefault();
      event.returnValue = '';
    }
  });

  if (navigator.mediaDevices.addEventListener) {
    navigator.mediaDevices.addEventListener('devicechange', () => { if (state.phase === 'idle') loadDevices(); });
  }

  updateStats();
  loadDevices().catch(() => { el.deviceNote.textContent = 'Could not list audio devices.'; });
})();
