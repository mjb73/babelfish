/* Babelfish — stage audio (or paste text), then Translate.
   Plumbing (toast, api, sse) comes from /shared/app.js; the look is strata-studio. */

(function () {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const shared = window.AppShared;

  const els = {
    app: $('app'), railToggle: $('railToggle'), railToggle2: $('railToggle2'),
    railRun: $('railRun'), railDot: $('railDot'),
    pill: $('pill'), pillDot: $('pillDot'), pillText: $('pillText'),
    voiceMeta: $('voiceMeta'), voiceBar: $('voiceBar'), langMeta: $('langMeta'),
    source: $('sourceSel'), target: $('targetSel'), voice: $('voiceSel'),
    tts: $('ttsToggle'), ttsText: $('ttsText'),
    langPanel: $('langPanel'), langToggle: $('langToggle'),
    inPanel: $('inPanel'), inToggle: $('inToggle'),
    devPanel: $('devPanel'), devToggle: $('devToggle'), devMeta: $('devMeta'),
    mic: $('micSel'), spk: $('spkSel'), devGrant: $('devGrant'),
    devTest: $('devTest'), devHint: $('devHint'),
    runPanel: $('runPanel'), runToggle: $('runToggle'), runSummary: $('runSummary'),
    drop: $('dropzone'), dzTitle: $('dzTitle'), dzSub: $('dzSub'),
    inMeta: $('inMeta'), file: $('fileInput'),
    rec: $('recBtn'), stop: $('stopBtn'),
    gaugeFill: $('gaugeFill'), gaugeValue: $('gaugeValue'),
    stage: $('stageLabel'), runDot: $('runDot'), run: $('runBtn'),
    srcText: $('srcText'), dstText: $('dstText'),
    srcGhost: $('srcGhost'), dstGhost: $('dstGhost'), srcTail: $('srcTail'),
    srcBadge: $('srcBadge'), dstBadge: $('dstBadge'),
    srcMeta: $('srcMeta'), dstMeta: $('dstMeta'),
    liveBtn: $('liveBtn'), liveHint: $('liveHint'),
    copySrc: $('copySrcBtn'), copyDst: $('copyDstBtn'),
    retrans: $('retransBtn'), speak: $('speakBtn'),
    playerPanel: $('playerPanel'), player: $('player'), pname: $('pname'),
    playBtn: $('playBtn'), pcur: $('pcur'), pdur: $('pdur'),
    ptrack: $('ptrack'), pfill: $('pfill'),
    download: $('downloadBtn'),
    history: $('historyList'), histCount: $('histCount'), histPanel: $('histPanel'),
    histToggle: $('histToggle'),
    model: $('modelSel'), asrInfo: $('asrInfo'), engineHint: $('engineHint'),
    setupMeta: $('setupMeta'), setupPanel: $('setupPanel'), setupToggle: $('setupToggle'),
    unload: $('unloadBtn')
  };

  const state = {
    settings: {}, languages: [], stream: null, recorder: null, chunks: [],
    recording: false, recStart: 0, timer: null, busy: false, pending: null,
    ready: false,      /* settings writes are ignored until the page is hydrated */
    interacted: false  /* ...and until the user has actually touched something */
  };

  const DZ_IDLE = 'Drop audio or pick a file';

  /* ---------------------------------------------------------------- status */
  function setProgress(pct, label) {
    const value = Math.max(0, Math.min(100, pct || 0));
    els.gaugeFill.style.width = value + '%';
    els.gaugeValue.textContent = Math.round(value) + '%';
    if (label !== undefined) {
      els.stage.textContent = label;
      els.runSummary.textContent = label;
    }
  }

  function setBusy(busy) {
    state.busy = busy;
    els.run.disabled = busy;
    els.railRun.disabled = busy;
    els.run.classList.toggle('busy', busy);
    els.run.textContent = busy ? 'Working…' : 'Translate';
    els.pill.classList.toggle('busy', busy);
    els.pill.classList.toggle('on', !busy);
    els.pillDot.className = 'dot ' + (busy ? 'busy' : 'on');
    els.pillText.textContent = busy ? 'Working' : 'Ready';
    els.runDot.className = 'dot ' + (busy ? 'busy' : 'on');
    els.railDot.className = 'raildot ' + (busy ? 'busy' : 'on');
    if (busy) els.runSummary.textContent = 'working…';
    else updateSummaries();
    syncStop();
  }

  /* Stop is only meaningful while recording or while a job can still be cancelled. */
  function syncStop() {
    els.stop.disabled = !(state.busy || state.recording || LIVE.id);
  }

  function setEngineOff() {
    els.pill.classList.remove('on', 'busy');
    els.pillDot.className = 'dot';
    els.pillText.textContent = 'Idle';
    els.runDot.className = 'dot';
    syncStop();
  }

  async function saveSettings(patch) {
    Object.assign(state.settings, patch);
    if (!state.ready || !state.interacted) return;   /* never persist a restored form state */
    try { await shared.api.post('/api/settings', patch); } catch (_e) { /* non-fatal */ }
  }

  function countMeta() {
    els.srcMeta.textContent = (els.srcText.value.length || 0) + ' chars';
    els.dstMeta.textContent = (els.dstText.value.length || 0) + ' chars';
    els.srcGhost.hidden = els.srcText.value.length > 0;
    els.dstGhost.hidden = els.dstText.value.length > 0;
  }

  /* ------------------------------------------------------------- languages */
  async function loadLanguages() {
    const res = await shared.api.get('/api/languages');
    state.languages = res.languages || [];
    els.source.innerHTML = '<option value="auto">Auto-detect</option>';
    els.target.innerHTML = '';
    state.languages.forEach((lang) => {
      const from = document.createElement('option');
      from.value = lang.code; from.textContent = lang.name;
      els.source.appendChild(from);

      const to = document.createElement('option');
      to.value = lang.code;
      to.textContent = lang.tts ? lang.name : lang.name + ' · text only';
      els.target.appendChild(to);
    });
    els.langMeta.textContent = state.languages.length + ' langs';
  }

  async function loadVoices(lang, keep) {
    els.voice.innerHTML = '';
    if (!lang) return;
    let voices = [], preferred = '';
    try {
      const res = await shared.api.get('/api/voices?lang=' + encodeURIComponent(lang));
      voices = res.voices || [];
      preferred = res.default || '';
    } catch (_e) { voices = []; }
    if (!voices.length) {
      const opt = document.createElement('option');
      opt.value = ''; opt.textContent = 'no voice for this language';
      els.voice.appendChild(opt);
      els.voice.disabled = true;
      return;
    }
    els.voice.disabled = false;
    voices.forEach((v) => {
      const opt = document.createElement('option');
      opt.value = v.short;
      opt.textContent = v.short.replace(/^Microsoft\s*/, '').replace(/\s*Neural$/, '')
        .replace(' - ', ' · ') + (v.gender === 'Male' ? '  ♂' : '  ♀');
      els.voice.appendChild(opt);
    });
    /* the voice this language was last used with wins over the shipped default */
    const remembered = (state.settings.voices || {})[lang];
    const has = (id) => voices.some((v) => v.short === id);
    if (keep && has(keep)) els.voice.value = keep;
    else if (remembered && has(remembered)) els.voice.value = remembered;
    else if (preferred) els.voice.value = preferred;
  }

  /* --------------------------------------------------------------- staging */
  function stage(file) {
    if (!file) return;
    state.pending = file;
    els.drop.classList.add('ready');
    els.dzTitle.textContent = file.name || 'recording';
    els.dzSub.textContent = (file.size / 1048576).toFixed(2) + ' MB · ready';
    els.inMeta.textContent = 'staged';
    setProgress(0, 'ready · press Translate');
    updateSummaries();
    els.run.focus();
  }

  function clearStage() {
    state.pending = null;
    els.drop.classList.remove('ready');
    els.dzTitle.textContent = DZ_IDLE;
    els.dzSub.textContent = 'wav · mp3 · m4a · flac · webm';
    els.inMeta.textContent = 'no input';
    updateSummaries();
  }

  /* ---------------------------------------------------------------- upload */
  async function submitAudio(file) {
    commitSettings();
    const form = new FormData();
    form.append('audio', file, file.name || 'recording.webm');
    form.append('source', els.source.value);
    form.append('target', els.target.value);
    form.append('voice', els.voice.disabled ? '' : els.voice.value);
    form.append('tts', els.tts.checked ? '1' : '0');
    form.append('model', state.settings.model || '');

    setBusy(true);
    setProgress(2, 'uploading ' + (file.name || 'audio'));
    els.inMeta.textContent = 'uploading';
    try {
      const res = await shared.api.form('/api/upload', form);
      if (!res || !res.ok) throw new Error((res && res.error) || 'upload failed');
      els.inMeta.textContent = 'running';
      follow(res.id, renderEntry);
    } catch (err) {
      setEngineOff();
      setBusy(false);
      setProgress(0, 'upload failed');
      shared.toast('Upload failed: ' + err.message, 'err');
    }
  }

  /* ---------------------------------------------------------------- devices */
  /* Labels stay blank until mic access is granted, so the list is refreshed after
     every permission-granting call and on devicechange. */
  const DEV = { granted: false, denied: false, micName: '', spkName: '' };

  /* The browser's device labels are raw PipeWire descriptions ('Jabra SPEAK 510 USB'
     for both the USB and the Bluetooth path, 'AD106M ... Pro 7' for an HDMI port).
     The server asks pactl for the same devices and sends back a readable label; we
     keep the browser's id (that is what opens the device) and swap the text. */
  let FRIENDLY = { inputs: new Map(), outputs: new Map() };

  async function loadFriendlyNames() {
    let data = null;
    try {
      data = await shared.api.get('/api/devices');
    } catch (_e) { return; }
    const into = (list) => {
      const map = new Map();
      (list || []).forEach((dev) => {
        const key = (dev.description || '').toLowerCase();
        if (!key) return;
        if (!map.has(key)) map.set(key, []);
        map.get(key).push(dev.label || dev.description);
      });
      return map;
    };
    FRIENDLY = { inputs: into(data.inputs), outputs: into(data.outputs) };
  }

  function friendlyName(device, side, fallback) {
    const map = FRIENDLY[side];
    const queue = map && map.get((device.label || '').toLowerCase());
    if (queue && queue.length) return queue.shift();
    return fallback;
  }

  function shortLabel(device, fallback) {
    const label = (device && device.label || '').trim();
    if (!label) return fallback;
    /* ALSA appends a "(hexhwaddr)" suffix; the widget clips the rest for us */
    return label.replace(/\s*\([0-9a-f:]{8,}\)\s*$/i, '');
  }

  function fillSelect(select, devices, current, fallback, what, side) {
    const previous = current !== undefined ? current : select.value;
    select.innerHTML = '';
    const def = document.createElement('option');
    def.value = ''; def.textContent = 'System default';
    select.appendChild(def);
    devices.forEach((d, i) => {
      const opt = document.createElement('option');
      opt.value = d.deviceId;
      opt.textContent = d.label
        ? friendlyName(d, side, shortLabel(d, what + ' ' + (i + 1)))
        : what + ' ' + (i + 1);
      opt.title = d.label || '';
      select.appendChild(opt);
    });
    if (previous && DEV.granted && !devices.some((d) => d.deviceId === previous)) {
      /* The saved id is not on this machine/browser any more. Show that, but keep the
         value empty so nothing tries to open the dead device. Without permission the
         ids are opaque and every saved one looks missing, so say nothing then. */
      const gone = document.createElement('option');
      gone.value = ''; gone.disabled = true;
      gone.textContent = 'saved ' + what.toLowerCase() + ' not connected';
      select.appendChild(gone);
    }
    select.value = previous || '';
    return select.selectedOptions[0] ? select.selectedOptions[0].textContent : fallback;
  }

  function trimWords(text, max) {
    if (!text || text.length <= max) return text;
    const cut = text.slice(0, max);
    const space = cut.lastIndexOf(' ');
    return (space > max * 0.5 ? cut.slice(0, space) : cut).trimEnd() + '…';
  }

  function syncDevMeta() {
    const optionText = (sel, fallback) => sel.value
      ? (sel.selectedOptions[0] || {}).textContent : fallback;
    /* the header is only ~200 px wide: the product, not the transport suffix */
    const product = (text) => trimWords((text || '').split(' · ')[0], 18);
    const mic = optionText(els.mic, 'system mic');
    const spk = optionText(els.spk, 'system out');
    els.devMeta.textContent = product(mic) + ' · ' + product(spk);
    DEV.micName = mic; DEV.spkName = spk;
    els.devHint.className = 'hint';
    if (!DEV.granted) {
      if (DEV.denied) {
        els.devHint.className = 'hint bad';
        els.devHint.textContent = 'Microphone blocked for this site — allow it from the ' +
          'browser’s address-bar icon, then reload.';
      } else {
        els.devHint.textContent = 'Names are hidden until mic access is granted — press Enable access.';
      }
    } else if (!('setSinkId' in HTMLMediaElement.prototype)) {
      els.devHint.textContent = 'This browser cannot switch speakers; playback stays on the system default.';
    } else {
      els.devHint.textContent = 'Defaults follow the OS. Test mic samples the chosen input for 2 s.';
    }
  }

  async function listDevices() {
    const blocked = !navigator.mediaDevices || !navigator.mediaDevices.enumerateDevices;
    if (blocked) {
      /* http:// on a LAN or tailnet IP is an insecure origin: browsers remove
         navigator.mediaDevices entirely, so no device can ever be listed. */
      const note = location.protocol === 'https:' || location.hostname === 'localhost' ||
        location.hostname === '127.0.0.1'
        ? 'This browser exposes no audio devices.'
        : 'Microphone needs a secure origin: open the https:// launcher link, or ' +
          'http://127.0.0.1:' + (location.port || '80') + ' on this machine.';
      [els.mic, els.spk].forEach((sel) => {
        sel.innerHTML = '<option value="">https required</option>';
        sel.disabled = true;
      });
      els.devGrant.disabled = true;
      els.devTest.disabled = true;
      els.devMeta.textContent = 'https required';
      els.devHint.className = 'hint bad';
      els.devHint.textContent = note;
      return;
    }
    els.devGrant.disabled = false;
    els.devTest.disabled = false;

    let devices = [];
    try {
      devices = await navigator.mediaDevices.enumerateDevices();
    } catch (err) {
      els.devHint.className = 'hint bad';
      els.devHint.textContent = 'device list unavailable: ' + err.message;
      return;
    }
    const ins = devices.filter((d) => d.kind === 'audioinput' && d.deviceId !== 'default');
    const outs = devices.filter((d) => d.kind === 'audiooutput' && d.deviceId !== 'default');
    DEV.granted = ins.some((d) => d.label);
    if (DEV.granted) await loadFriendlyNames();
    fillSelect(els.mic, ins, state.settings.mic, 'Microphone', 'Microphone', 'inputs');
    fillSelect(els.spk, outs, state.settings.speaker, 'Speaker', 'Speaker', 'outputs');
    if (!DEV.granted) {
      /* Blank labels mean "no microphone permission", not "no devices": until it is
         granted the browser reports a single unnamed input and output. */
      let perm = '';
      try {
        perm = (await navigator.permissions.query({ name: 'microphone' })).state;
      } catch (_e) { /* Safari/older Chromium have no microphone permission name */ }
      DEV.denied = perm === 'denied';
      if (DEV.denied) els.devGrant.disabled = true;
    } else {
      DEV.denied = false;
    }
    els.spk.disabled = !('setSinkId' in HTMLMediaElement.prototype) || !outs.length;
    if (!ins.length) {
      els.mic.innerHTML = '<option value="">no microphone found</option>';
      els.mic.disabled = true;
    } else {
      els.mic.disabled = false;
    }
    syncDevMeta();
  }

  async function applySink() {
    if (!('setSinkId' in HTMLMediaElement.prototype)) return;
    const wanted = state.settings.speaker || '';
    try {
      await els.player.setSinkId(wanted);
    } catch (err) {
      /* Before the microphone is allowed, device ids are not usable for output either;
         the default sink still plays, so that is not worth a warning. */
      if (!wanted || !DEV.granted) return;
      const named = (els.spk.selectedOptions[0] || {}).textContent || 'saved speaker';
      els.devHint.className = 'hint bad';
      els.devHint.textContent = 'speaker "' + named + '" refused: ' + err.message +
        ' — the system default is used.';
      /* A saved id from another browser profile or origin can never be opened again;
         forget it instead of warning on every load. */
      if (/not found|NotFound/i.test(err.name + ' ' + err.message)) {
        state.settings.speaker = '';
        shared.api.post('/api/settings', { speaker: '' }).catch(() => {});
        listDevices();
      }
    }
  }

  async function micStream(raw) {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      throw new Error('microphone needs https:// or localhost — open the https launcher link');
    }
    const wanted = state.settings.mic;
    /* For live translation we want what the mic actually hears. Chrome's default
       processing (AEC + noise suppression) gates a quiet USB speakerphone mic down to
       exact digital silence, which reads as "nothing is being picked up". */
    const dsp = raw
      ? { echoCancellation: false, noiseSuppression: false, autoGainControl: true, channelCount: 1 }
      : {};
    const audio = Object.assign({}, dsp, wanted ? { deviceId: { exact: wanted } } : {});
    try {
      return await navigator.mediaDevices.getUserMedia({ audio });
    } catch (err) {
      if (!wanted) throw err;
      /* the remembered device is gone: fall back rather than refuse to record */
      await saveSettings({ mic: '' });
      listDevices();
      shared.toast('Saved microphone is gone — using the system default', 'warn');
      return navigator.mediaDevices.getUserMedia({ audio: dsp });
    }
  }

  async function grantDevices() {
    els.devGrant.disabled = true;
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      stream.getTracks().forEach((t) => t.stop());
      await listDevices();
      shared.toast('Device names unlocked', 'ok');
    } catch (err) {
      els.devHint.className = 'hint bad';
      els.devHint.textContent = 'mic access denied: ' + err.message;
    } finally {
      els.devGrant.disabled = false;
    }
  }

  async function testMic() {
    els.devTest.disabled = true;
    els.devHint.className = 'hint';
    els.devHint.textContent = 'listening for 2 s…';
    let stream;
    try {
      stream = await micStream();
    } catch (err) {
      els.devHint.className = 'hint bad';
      els.devHint.textContent = 'mic unavailable: ' + err.message;
      els.devTest.disabled = false;
      return;
    }
    const Ctx = window.AudioContext || window.webkitAudioContext;
    const ctx = new Ctx();
    const analyser = ctx.createAnalyser();
    analyser.fftSize = 2048;
    ctx.createMediaStreamSource(stream).connect(analyser);
    const buf = new Float32Array(analyser.fftSize);
    let peak = 0;
    const end = performance.now() + 1900;
    while (performance.now() < end) {
      await new Promise((r) => setTimeout(r, 60));
      analyser.getFloatTimeDomainData(buf);
      for (let i = 0; i < buf.length; i++) peak = Math.max(peak, Math.abs(buf[i]));
    }
    stream.getTracks().forEach((t) => t.stop());
    if (ctx.close) ctx.close();
    els.devTest.disabled = false;

    const db = peak > 0 ? 20 * Math.log10(peak) : -100;
    const reading = 'peak ' + db.toFixed(0) + ' dBFS';
    if (db > -45) {
      els.devHint.className = 'hint';
      els.devHint.textContent = 'Signal good (' + reading + ') on ' + DEV.micName + '.';
      shared.toast('Microphone is picking up sound', 'ok');
    } else if (db > -60) {
      els.devHint.className = 'hint';
      els.devHint.textContent = 'Quiet (' + reading + ') — speak closer to ' + DEV.micName + '.';
      shared.toast('Microphone is quiet', 'warn');
    } else {
      els.devHint.className = 'hint bad';
      els.devHint.textContent = 'No signal (' + reading + ') from ' + DEV.micName + ' — check the input.';
      shared.toast('No signal from the microphone', 'err');
    }
  }


  async function toggleRecord() {
    if (state.recording) { stopRecord(); return; }
    if (state.busy) { shared.toast('Busy — wait for the current job', 'warn'); return; }
    let stream;
    try {
      stream = await micStream();
    } catch (err) {
      shared.toast(err.message && err.message.length < 90
        ? 'Recording unavailable: ' + err.message
        : 'Microphone unavailable', 'err');
      return;
    }
    listDevices();   // the permission prompt just unlocked the device names
    const mime = MediaRecorder.isTypeSupported('audio/webm;codecs=opus')
      ? 'audio/webm;codecs=opus' : '';
    state.recorder = new MediaRecorder(stream, mime ? { mimeType: mime } : undefined);
    state.chunks = [];
    state.recorder.ondataavailable = (ev) => { if (ev.data.size) state.chunks.push(ev.data); };
    state.recorder.onstop = () => {
      stream.getTracks().forEach((t) => t.stop());
      const blob = new Blob(state.chunks, { type: 'audio/webm' });
      const stamp = new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19);
      const file = new File([blob], 'recording-' + stamp + '.webm', { type: 'audio/webm' });
      els.drop.classList.remove('recording');
      els.rec.classList.remove('live');
      els.rec.textContent = '● Record';
      state.recording = false;
      syncStop();
      if (blob.size > 1200) stage(file);
      else shared.toast('Recording too short', 'warn');
    };
    state.recorder.start();
    state.recording = true;
    state.recStart = Date.now();
    els.rec.textContent = '■ Stop rec';
    els.rec.classList.add('live');
    syncStop();
    els.drop.classList.add('recording');
    els.dzTitle.textContent = 'recording 0:00';
    els.dzSub.textContent = 'press Stop when done';
    state.timer = setInterval(() => {
      const s = Math.floor((Date.now() - state.recStart) / 1000);
      els.dzTitle.textContent = 'recording ' + Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0');
    }, 500);
  }

  function stopRecord() {
    if (!state.recorder || !state.recording) return;
    state.recording = false;
    clearInterval(state.timer);
    try { state.recorder.stop(); } catch (_e) { /* already stopped */ }
  }

  /* ------------------------------------------------------------------ live */
  /* The mic is streamed to the server as raw 16 kHz mono int16 and the server
     sends back committed text, pending words and the translation as it goes.
     Nothing about this is a job: it runs until Stop. */
  const LIVE = {
    id: '', ctx: null, node: null, srcNode: null, media: null, es: null,
    buf: [], inflight: false, queue: [], playing: false, started: 0
  };

  function liveHint(text, bad) {
    els.liveHint.hidden = !text;
    els.liveHint.className = 'hint' + (bad ? ' bad' : '');
    els.liveHint.textContent = text || '';
  }

  function paintLive(live) {
    if (typeof live.transcript === 'string' && els.srcText.value !== live.transcript) {
      els.srcText.value = live.transcript;
    }
    const tail = (live.pending || '').trim();
    els.srcTail.hidden = !tail;
    els.srcTail.textContent = tail;
    if (typeof live.translation === 'string' && els.dstText.value !== live.translation) {
      els.dstText.value = live.translation;
    }
    if (live.detected) {
      els.srcBadge.textContent = langName(live.detected);
      els.dstBadge.textContent = langName(els.target.value);
    }
    if (typeof live.level === 'number') {
      const db = Math.round(live.level);
      if (live.stale) {
        liveHint('no audio arriving from the microphone — check Devices', true);
      } else if (db < -55) {
        liveHint('microphone is silent (' + db + ' dBFS) — pick another input in Devices', true);
      } else {
        liveHint('live · ' + db + ' dBFS');
      }
    }
    countMeta();
    els.srcText.scrollTop = els.srcText.scrollHeight;
    els.dstText.scrollTop = els.dstText.scrollHeight;
    if (live.audio) queueLiveAudio(live.audio);
  }

  function queueLiveAudio(url) {
    LIVE.queue.push(url);
    if (!LIVE.playing) playNextLiveAudio();
  }

  function playNextLiveAudio() {
    const url = LIVE.queue.shift();
    if (!url) { LIVE.playing = false; return; }
    LIVE.playing = true;
    showAudio(url, 'live translation');
  }

  /* Resample whatever the audio graph gives us to 16 kHz and post it as int16. */
  function pumpAudio(channel, rate) {
    if (!LIVE.id) return;
    const factor = rate / 16000;
    const n = Math.max(1, Math.floor(channel.length / factor));
    const out = new Int16Array(n);
    for (let i = 0; i < n; i += 1) {
      let v = channel[Math.min(channel.length - 1, Math.floor(i * factor))] || 0;
      v = v < -1 ? -1 : (v > 1 ? 1 : v);
      out[i] = v < 0 ? v * 0x8000 : v * 0x7fff;
    }
    LIVE.buf.push(out);
    flushAudio();
  }

  async function flushAudio() {
    if (LIVE.inflight || !LIVE.buf.length || !LIVE.id) return;
    LIVE.inflight = true;
    const id = LIVE.id;
    const chunks = LIVE.buf;
    LIVE.buf = [];
    const total = chunks.reduce((sum, c) => sum + c.length, 0);
    const merged = new Int16Array(total);
    let at = 0;
    chunks.forEach((c) => { merged.set(c, at); at += c.length; });
    try {
      await fetch('/api/live/' + encodeURIComponent(id) + '/audio', {
        method: 'POST', headers: { 'Content-Type': 'application/octet-stream' },
        body: merged.buffer
      });
    } catch (_e) { /* a dropped quarter-second is not worth a dialog */ }
    LIVE.inflight = false;
    if (LIVE.buf.length && LIVE.id === id) setTimeout(flushAudio, 0);
  }

  async function startLive() {
    if (LIVE.id) return;
    try {
      await beginLive();
    } catch (err) {
      liveHint('live failed: ' + (err && err.message ? err.message : err), true);
      shared.toast('Live failed: ' + (err && err.message ? err.message : err), 'err');
      await stopLive();
    }
  }

  async function beginLive() {
    let stream;
    try {
      stream = await micStream(true);
    } catch (err) {
      shared.toast('Microphone unavailable: ' + err.message, 'err');
      return;
    }
    commitSettings();
    const res = await shared.api.post('/api/live/start', {
      source: els.source.value, target: els.target.value,
      model: state.settings.model, voice: els.voice.value, tts: els.tts.checked
    });
    if (!res || !res.id) {
      stream.getTracks().forEach((t) => t.stop());
      throw new Error((res && res.error) || 'the server refused the session');
    }
    LIVE.media = stream;
    LIVE.id = res.id;
    LIVE.started = Date.now();
    LIVE.queue = [];
    LIVE.playing = false;
    els.liveBtn.classList.add('on');
    els.liveBtn.textContent = 'Live';
    liveHint('live — speak normally, the text appears as you go');
    els.srcText.value = '';
    els.dstText.value = '';
    els.srcText.readOnly = true;
    els.dstText.readOnly = true;
    els.rec.disabled = true;
    els.run.disabled = true;
    els.srcBadge.textContent = 'listening';
    els.dstBadge.textContent = langName(els.target.value);
    countMeta();
    syncStop();

    const Ctx = window.AudioContext || window.webkitAudioContext;
    const ctx = new Ctx({ sampleRate: 16000 });
    LIVE.ctx = ctx;
    const srcNode = ctx.createMediaStreamSource(stream);
    const node = ctx.createScriptProcessor(4096, 1, 1);
    node.onaudioprocess = (ev) => pumpAudio(ev.inputBuffer.getChannelData(0), ctx.sampleRate);
    srcNode.connect(node);
    node.connect(ctx.destination);
    LIVE.srcNode = srcNode;
    LIVE.node = node;

    LIVE.es = shared.sse('/api/events/' + encodeURIComponent(LIVE.id), {
      terminal: ['complete', 'error', 'cancelled'],
      named: {
        progress: (d) => {
          if (d.live) { try { paintLive(d.live); } catch (_e) { /* never kill the reader */ } }
          if (d.message && d.message !== 'listening') liveHint(d.message);
        },
        complete: () => finishLive(),
        error: (d) => { liveHint('live failed: ' + (d.error || 'unknown'), true); stopLive(); },
        cancelled: () => finishLive()
      },
      onError: () => liveHint('connection hiccup — reconnecting…'),
      onClose: () => {
        /* The stream ended without a terminal frame: the server went away or the
           session was closed. Do not leave the button looking live forever. */
        if (LIVE.id) {
          liveHint('stream closed — press Stop to finish', true);
          els.liveBtn.classList.remove('on');
        }
      }
    });
  }

  async function stopLive() {
    const id = LIVE.id;
    LIVE.id = '';
    if (LIVE.es) { try { LIVE.es.close(); } catch (_e) { /* fine */ } LIVE.es = null; }
    try { LIVE.node && LIVE.node.disconnect(); } catch (_e) { /* fine */ }
    try { LIVE.srcNode && LIVE.srcNode.disconnect(); } catch (_e) { /* fine */ }
    try { LIVE.ctx && LIVE.ctx.close(); } catch (_e) { /* fine */ }
    LIVE.node = LIVE.srcNode = LIVE.ctx = null;
    if (LIVE.media) { LIVE.media.getTracks().forEach((t) => t.stop()); LIVE.media = null; }
    LIVE.buf = [];
    els.liveBtn.classList.remove('on');
    els.srcText.readOnly = false;
    els.dstText.readOnly = false;
    els.rec.disabled = false;
    els.run.disabled = false;
    els.srcTail.hidden = true;
    if (id) {
      try { await shared.api.post('/api/live/' + encodeURIComponent(id) + '/stop', {}); }
      catch (_e) { /* the stream is gone anyway */ }
    }
  }

  async function finishLive() {
    const seconds = Math.max(1, Math.round((Date.now() - LIVE.started) / 1000));
    await stopLive();
    setProgress(100, 'live session · ' + clock(seconds));
    loadHistory();
    openHistoryPanel();
  }

  /* ------------------------------------------------------------------ jobs */
  function follow(jobId, onDone) {
    if (state.stream) state.stream.close();
    state.stream = shared.sse('/api/events/' + encodeURIComponent(jobId), {
      terminal: ['complete', 'error', 'cancelled'],
      named: {
        progress: (d) => setProgress(d.pct, d.message || ''),
        complete: async () => {
          try {
            const snapshot = await shared.api.get('/api/jobs/' + encodeURIComponent(jobId));
            setProgress(100, 'done in ' + (snapshot.duration ? snapshot.duration.toFixed(1) + 's' : '—'));
            if (snapshot.result && onDone) onDone(snapshot.result);
          } catch (err) {
            shared.toast('Could not read result: ' + err.message, 'err');
          }
          setBusy(false);
        },
        error: (d) => {
          setBusy(false);
          setProgress(0, d.error || 'failed');
          shared.toast('Failed: ' + (d.error || 'unknown'), 'err');
        },
        cancelled: () => {
          setBusy(false);
          setProgress(0, 'stopped');
          shared.toast('Stopped', 'warn');
        }
      }
    });
  }

  function langName(code) {
    const found = state.languages.find((l) => l.code === code);
    return found ? found.name : (code || '—');
  }

  function clock(seconds) {
    if (!isFinite(seconds) || seconds < 0) seconds = 0;
    const m = Math.floor(seconds / 60);
    return m + ':' + String(Math.floor(seconds % 60)).padStart(2, '0');
  }

  function paintPlayer() {
    const dur = els.player.duration || 0;
    const cur = els.player.currentTime || 0;
    els.pcur.textContent = clock(cur);
    els.pdur.textContent = clock(dur);
    const pct = dur ? (cur / dur) * 100 : 0;
    els.pfill.style.width = pct.toFixed(1) + '%';
    els.ptrack.setAttribute('aria-valuenow', Math.round(pct));
    els.playBtn.textContent = els.player.paused ? '▶' : '❚❚';
  }

  function showAudio(url, name, opts) {
    els.player.src = url;
    els.download.href = url;
    els.pname.textContent = name || url.split('/').pop();
    els.download.setAttribute('download', url.split('/').pop());
    els.playerPanel.hidden = false;
    els.player.load();
    applySink();          /* a fresh src is played on the chosen output */
    paintPlayer();
    if (!opts || opts.play !== false) {
      els.player.play().catch(() => { paintPlayer(); });
    }
  }

  /* Reopening the app should look like where the user left off: the last job's
     transcript, translation and audio come back with their languages. */
  async function restoreLastResult() {
    let entry = null;
    try {
      const res = await shared.api.get('/api/history');
      entry = (res.entries || [])[0] || null;
    } catch (_e) { return; }
    if (!entry) return;
    if (els.srcText.value || els.dstText.value) return;   /* never clobber a live edit */
    els.srcText.value = entry.text || '';
    els.dstText.value = entry.translation || '';
    els.srcBadge.textContent = entry.source_name || langName(entry.source);
    els.dstBadge.textContent = entry.target_name || langName(entry.target);
    els.inMeta.textContent = entry.filename || 'text';
    state.lastInput = entry.filename || 'text';
    countMeta();
    if (entry.audio) showAudio(entry.audio, entry.voice || entry.filename, { play: false });
    setProgress(100, 'restored last result');
  }

  function seekFromEvent(ev) {
    const dur = els.player.duration || 0;
    if (!dur) return;
    const box = els.ptrack.getBoundingClientRect();
    const ratio = Math.min(1, Math.max(0, (ev.clientX - box.left) / box.width));
    els.player.currentTime = ratio * dur;
    paintPlayer();
  }

  function renderEntry(entry) {
    els.srcText.value = entry.text || '';
    els.dstText.value = entry.translation || '';
    els.srcBadge.textContent = entry.source_name || langName(entry.source);
    els.dstBadge.textContent = entry.target_name || langName(entry.target);
    countMeta();
    if (entry.audio) showAudio(entry.audio, entry.voice || entry.filename);
    clearStage();
    setProgress(100, 'done');
    /* say what the run consumed: the staged file name, or that it was typed text */
    state.lastInput = entry.filename || 'text';
    els.inMeta.textContent = state.lastInput;
    loadHistory();
    openHistoryPanel();
    /* On a phone the rail sits above the panes, so fold the controls that have
       already done their job and let the text take the screen. */
    if (window.matchMedia('(max-width: 900px)').matches) {
      if (langC) langC.set(true, true);
      if (inC) inC.set(true, true);
    }
  }

  /* A run is itself an interaction: whatever the controls hold when Translate is
     pressed becomes the remembered setup, even if no change event fired. */
  function commitSettings() {
    const patch = {
      source: els.source.value,
      target: els.target.value,
      voice: els.voice.disabled ? '' : els.voice.value,
      tts: els.tts.checked,
      model: state.settings.model || ''
    };
    Object.assign(state.settings, patch);
    if (!state.ready) return;
    const voices = Object.assign({}, state.settings.voices || {});
    if (patch.target && patch.voice) voices[patch.target] = patch.voice;
    state.settings.voices = voices;
    shared.api.post('/api/settings', Object.assign({ voices: voices }, patch))
      .catch(() => { /* a run must not fail because remembering did */ });
  }

  /* -------------------------------------------------------------- actions */
  function primary() {
    if (state.busy) { shared.toast('Busy — wait for the current job', 'warn'); return; }
    if (state.pending) { submitAudio(state.pending); return; }
    const text = els.srcText.value.trim();
    if (text) { retranslate(); return; }
    shared.toast('Drop a file, record, or paste text first', 'warn');
  }

  async function retranslate() {
    const text = els.srcText.value.trim();
    if (!text) { shared.toast('Nothing to translate', 'warn'); return; }
    if (state.busy) { shared.toast('Busy', 'warn'); return; }
    /* Re-read the picker at the moment of the click: it is the authority, not whatever
       the last save or the last history entry left behind. A target change saves the
       voice list asynchronously, so state.settings can still hold the old language. */
    const target = els.target.value || state.settings.target;
    state.settings.target = target;
    commitSettings();
    setBusy(true);
    setProgress(5, 'translating → ' + langName(target));
    try {
      const res = await shared.api.post('/api/translate', {
        text: text,
        source: els.source.value,
        target: target,
        target_name: langName(target),
        voice: els.voice.disabled ? '' : els.voice.value,
        tts: els.tts.checked,
        model: state.settings.model || ''
      });
      if (!res.ok) throw new Error(res.error || 'failed');
      if (res.target && res.target !== target) {
        /* the server resolved a different language than asked for — say so rather
           than showing a translation in a language nobody picked */
        shared.toast('Server used ' + (res.target_name || res.target), 'warn');
      }
      follow(res.id, renderEntry);
    } catch (err) {
      setBusy(false);
      shared.toast('Translate failed: ' + err.message, 'err');
    }
  }

  async function speakTranslation() {
    const text = els.dstText.value.trim();
    if (!text) { shared.toast('Nothing to speak', 'warn'); return; }
    if (state.busy) { shared.toast('Busy', 'warn'); return; }
    setBusy(true);
    setProgress(8, 'synthesising speech');
    try {
      const res = await shared.api.post('/api/speak', {
        text: text,
        voice: els.voice.disabled ? '' : els.voice.value,
        target: els.target.value
      });
      if (!res.ok) throw new Error(res.error || 'failed');
      follow(res.id, (result) => { if (result.audio) showAudio(result.audio, 'speech'); });
    } catch (err) {
      setBusy(false);
      shared.toast('Speak failed: ' + err.message, 'err');
    }
  }

  function copy(text, label) {
    if (!text) { shared.toast('Nothing to copy', 'warn'); return; }
    navigator.clipboard.writeText(text)
      .then(() => shared.toast(label + ' copied', 'ok'))
      .catch(() => shared.toast('Copy failed', 'err'));
  }

  /* -------------------------------------------------------------- history */
  function openHistoryPanel() {
    if (histC) histC.set(false, true);
  }

  async function loadHistory() {
    let entries = [];
    try {
      const res = await shared.api.get('/api/history');
      entries = res.entries || [];
    } catch (_e) { return; }
    els.histCount.textContent = entries.length ? entries.length + ' saved' : 'empty';
    els.history.innerHTML = '';
    if (!entries.length) {
      els.history.innerHTML = '<div class="hempty">Nothing yet.</div>';
      return;
    }
    entries.slice(0, 60).forEach((entry) => {
      const row = document.createElement('div');
      row.className = 'hrow';
      const when = (entry.when || '').replace('T', ' ').slice(5, 16);
      row.innerHTML =
        '<span class="t">' + shared.escape(entry.source_name + ' → ' + entry.target_name) +
          '<span style="color:#5b6573;font-weight:400"> · ' + shared.escape(entry.filename || '') + '</span></span>' +
        '<span class="m">' + shared.escape(when) + ' · ' + shared.escape(String(entry.seconds || 0)) + 's' +
          (entry.voice ? ' · ' + shared.escape(entry.voice) : '') + '</span>' +
        '<span class="a">' +
          (entry.audio ? '<button data-play title="Play">▶</button>' : '') +
          '<button data-del title="Delete">✕</button>' +
        '</span>';

      row.addEventListener('click', (ev) => {
        if (ev.target.closest('button')) return;
        renderEntry(entry);
        els.player.pause();
        clearStage();
      });
      const playBtn = row.querySelector('[data-play]');
      if (playBtn) playBtn.addEventListener('click', () => { if (entry.audio) showAudio(entry.audio, entry.filename); });
      row.querySelector('[data-del]').addEventListener('click', async () => {
        try {
          await shared.api.post('/api/history/delete', { id: entry.id });
          row.remove();
          shared.toast('Deleted', 'ok');
          loadHistory();
        } catch (err) { shared.toast('Delete failed: ' + err.message, 'err'); }
      });
      els.history.appendChild(row);
    });
  }

  /* ---------------------------------------------------------------- setup */
  async function loadModels() {
    try {
      const res = await shared.api.get('/api/models');
      els.model.innerHTML = '';
      /* Local weights first, cloud (…-cloud) after, current pinned on top: with 45
         entries the one you actually run should not be buried mid-list. */
      const names = (res.models || []).slice();
      const current = res.current || names[0] || '';
      const rank = (n) => (n === current ? 0 : /-cloud$/.test(n) ? 2 : 1);
      names.sort((a, b) => rank(a) - rank(b) || a.localeCompare(b));
      names.forEach((name) => {
        const opt = document.createElement('option');
        opt.value = name;
        opt.textContent = name === current ? name + ' · current'
          : /-cloud$/.test(name) ? name : name + ' · local';
        els.model.appendChild(opt);
      });
      els.model.value = current;
      state.settings.model = els.model.value;
      els.setupMeta.textContent = els.model.value.split(':')[0];
    } catch (_e) { /* ollama down — keep whatever is saved */ }
  }

  async function refreshStatus() {
    try {
      const res = await shared.api.get('/api/status');
      const map = { cold: 'cold', loading: 'loading', ready: 'loaded', error: 'error' };
      const device = res.asr_device ? ' · ' + res.asr_device : '';
      els.asrInfo.textContent = res.asr_model + ' · ' + (map[res.asr] || res.asr) + device;
      els.voiceMeta.textContent = res.voices + ' voices';
      els.voiceBar.style.width = Math.min(100, (res.voices / 400) * 100).toFixed(0) + '%';
      els.engineHint.className = 'hint' + (res.asr_error ? ' bad' : '');
      els.engineHint.textContent = res.asr_error
        ? res.asr_error
        : 'Ollama translates · edge-tts speaks · speech model unloads after 10 min idle';
      if (!state.busy) {
        els.runDot.className = 'dot ' + (res.asr === 'ready' ? 'on' : '');
        if (els.pillText.textContent === 'Idle' && res.asr === 'ready') {
          els.pill.classList.add('on');
          els.pillDot.className = 'dot on';
          els.pillText.textContent = 'Ready';
        }
      }
    } catch (_e) { /* server restarting */ }
  }

  /* ------------------------------------------------------------------ init */
  /* Put the stored settings back into the controls. Called after hydration and again
     shortly after, because Chrome's form-state restoration can write stale values into
     selects *after* loadSettings has already set them. */
  function applyDomFromSettings() {
    const s = state.settings || {};
    const has = (sel, value) => !!value && [...sel.options].some((o) => o.value === value);
    if (has(els.source, s.source)) els.source.value = s.source;
    else els.source.value = 'auto';
    if (has(els.target, s.target)) els.target.value = s.target;
    els.tts.checked = s.tts !== false;
    els.ttsText.textContent = els.tts.checked ? 'spoken translation' : 'text only';
    const remembered = (s.voices || {})[els.target.value];
    if (has(els.voice, s.voice)) els.voice.value = s.voice;
    else if (has(els.voice, remembered)) els.voice.value = remembered;
    updateSummaries();
  }

  async function loadSettings() {
    try {
      const res = await shared.api.get('/api/settings');
      state.settings = res.settings || {};
    } catch (_e) { state.settings = {}; }
    const s = state.settings;
    if (s.source) els.source.value = s.source;
    els.target.value = s.target || 'es';
    if (!els.target.value) els.target.value = 'es';
    els.tts.checked = s.tts !== false;
    els.ttsText.textContent = els.tts.checked ? 'spoken translation' : 'text only';
    state.settings.model = s.model;
    state.settings.mic = s.mic || '';
    state.settings.speaker = s.speaker || '';
    await loadVoices(els.target.value, s.voice);
  }

  /* A live session survives a page reload (the server keeps listening); without this
     the reloaded tab shows an empty idle app while the old session still runs, which
     reads as "the app crashed". Reclaim it so Stop and the panes work again. */
  async function adoptLive() {
    if (LIVE.id) return;
    let res;
    try { res = await shared.api.get('/api/live/active'); } catch (_e) { return; }
    const sess = (res && res.sessions && res.sessions[0]) || null;
    if (!sess || sess.idle > 15) return;
    LIVE.id = sess.id;
    els.liveBtn.classList.add('on');
    liveHint('reclaimed a live session — press Stop to finish', true);
    els.srcText.readOnly = true;
    els.dstText.readOnly = true;
    els.rec.disabled = true;
    els.run.disabled = true;
    syncStop();
    LIVE.es = shared.sse('/api/events/' + encodeURIComponent(LIVE.id), {
      terminal: ['complete', 'error', 'cancelled'],
      named: {
        progress: (d) => { if (d.live) { try { paintLive(d.live); } catch (_e) { /* keep reading */ } } },
        complete: () => finishLive(),
        error: () => stopLive(),
        cancelled: () => finishLive()
      },
      onClose: () => { if (LIVE.id) liveHint('stream closed — press Stop to finish', true); }
    });
  }

  async function init() {
    wireRail();
    setRail(railCollapsed, false);
    await loadLanguages();
    await loadSettings();
    await Promise.all([loadModels(), loadHistory(), refreshStatus(), listDevices()]);
    applySink();
    await restoreLastResult();
    setInterval(refreshStatus, 5000);
    if (navigator.mediaDevices && navigator.mediaDevices.addEventListener) {
      navigator.mediaDevices.addEventListener('devicechange', () => {
        listDevices().then(() => shared.toast('Audio devices changed', 'warn'));
      });
    }
    countMeta();
    syncStop();
    setTimeout(adoptLive, 1200);
    updateSummaries();
    applyDomFromSettings();
    /* Browsers restore form state on reload — sometimes after this point. Re-assert the
       stored settings until the user actually touches something. */
    [300, 900, 1800].forEach((ms) => setTimeout(() => {
      if (!state.interacted) applyDomFromSettings();
    }, ms));
    state.ready = true;
  }

  /* wiring */
  els.drop.addEventListener('click', () => els.file.click());
  els.drop.addEventListener('keydown', (ev) => {
    if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); els.file.click(); }
  });
  els.file.addEventListener('change', () => {
    if (els.file.files && els.file.files[0]) stage(els.file.files[0]);
    els.file.value = '';
  });
  ['dragenter', 'dragover'].forEach((name) => {
    els.drop.addEventListener(name, (ev) => { ev.preventDefault(); els.drop.classList.add('drag'); });
  });
  ['dragleave', 'drop'].forEach((name) => {
    els.drop.addEventListener(name, (ev) => { ev.preventDefault(); els.drop.classList.remove('drag'); });
  });
  els.drop.addEventListener('drop', (ev) => {
    const file = ev.dataTransfer && ev.dataTransfer.files && ev.dataTransfer.files[0];
    if (file) stage(file);
  });

  els.rec.addEventListener('click', toggleRecord);
  els.liveBtn.addEventListener('click', () => {
    if (LIVE.id) { finishLive(); } else { startLive(); }
  });
  els.player.addEventListener('ended', () => {
    paintPlayer();
    if (LIVE.queue.length) playNextLiveAudio();
  });
  els.stop.addEventListener('click', () => {
    if (LIVE.id) { finishLive(); return; }
    if (state.recording) { stopRecord(); return; }
    if (state.busy) {
      shared.api.post('/api/cancel', {})
        .then(() => shared.toast('Stopped', 'warn'))
        .catch(() => {});
      return;
    }
    clearStage();
    setProgress(0, 'ready');
  });

  els.run.addEventListener('click', primary);
  els.railRun.addEventListener('click', primary);
  els.railToggle.addEventListener('click', () => setRail(!railCollapsed, true));
  els.railToggle2.addEventListener('click', () => {
    setRail(false, true);
    els.runToggle.focus();
  });

  els.target.addEventListener('change', async () => {
    /* the picker is the authority the moment it moves: record it synchronously, before
       any await, so a Retranslate pressed during the voice fetch cannot read the old one */
    state.settings.target = els.target.value;
    state.interacted = true;
    /* clear the voice immediately: a Translate pressed before the new list lands
       must not submit the previous language's voice */
    els.voice.innerHTML = '<option value="">loading voices…</option>';
    els.voice.disabled = true;
    updateSummaries();
    await saveSettings({ target: els.target.value, voice: '' });
    await loadVoices(els.target.value, '');
    updateSummaries();
  });
  els.source.addEventListener('change', () => {
    saveSettings({ source: els.source.value });
    updateSummaries();
  });
  els.voice.addEventListener('change', () => {
    /* remember the choice per target language, so switching back restores it */
    const chosen = els.voice.value;
    const lang = els.target.value;
    const voices = Object.assign({}, state.settings.voices || {});
    if (lang && chosen) voices[lang] = chosen;
    state.settings.voices = voices;
    saveSettings({ voice: chosen, voices: voices });
  });
  els.tts.addEventListener('change', () => {
    els.ttsText.textContent = els.tts.checked ? 'spoken translation' : 'text only';
    saveSettings({ tts: els.tts.checked });
    updateSummaries();
  });
  els.model.addEventListener('change', () => {
    saveSettings({ model: els.model.value });
    els.setupMeta.textContent = els.model.value.split(':')[0];
  });

  els.retrans.addEventListener('click', retranslate);
  els.speak.addEventListener('click', speakTranslation);
  els.copySrc.addEventListener('click', () => copy(els.srcText.value, 'Transcript'));
  els.copyDst.addEventListener('click', () => copy(els.dstText.value, 'Translation'));
  els.srcText.addEventListener('input', countMeta);
  els.dstText.addEventListener('input', countMeta);

  /* ---------------------------------------------------------- collapsible */
  /* One factory for every rail section: the row snaps (this Chromium never lands a
     grid-template-rows transition) and the inner box carries the fade. State lives in
     its own localStorage key; absent = the state written in the markup. */
  function makeConcertina(panel, toggle, key, defaultCollapsed) {
    let saved = null;
    try { saved = localStorage.getItem(key); } catch (_e) { /* private mode */ }
    let collapsed = saved === null ? defaultCollapsed : saved === '1';

    function apply(next, persist) {
      collapsed = next;
      panel.classList.toggle('collapsed', collapsed);
      toggle.setAttribute('aria-expanded', String(!collapsed));
      if (persist) { try { localStorage.setItem(key, collapsed ? '1' : '0'); } catch (_e) {} }
    }

    apply(collapsed, false);
    toggle.addEventListener('click', () => apply(!collapsed, true));
    return { set: (next, persist) => apply(next, persist !== false),
             isCollapsed: () => collapsed };
  }

  let langC, inC, devC, runC, histC, setupC;

  function wireRail() {
    langC = makeConcertina(els.langPanel, els.langToggle, 'babelfish.langCollapsed', false);
    inC = makeConcertina(els.inPanel, els.inToggle, 'babelfish.inCollapsed', false);
    devC = makeConcertina(els.devPanel, els.devToggle, 'babelfish.devCollapsed', true);
    runC = makeConcertina(els.runPanel, els.runToggle, 'babelfish.runCollapsed', false);
    histC = makeConcertina(els.histPanel, els.histToggle, 'babelfish.histCollapsed', true);
    setupC = makeConcertina(els.setupPanel, els.setupToggle, 'babelfish.setupCollapsed', true);
  }

  /* The whole rail folds to a 58 px strip so the panes get the width. */
  let railCollapsed = false;
  try { railCollapsed = localStorage.getItem('babelfish.railCollapsed') === '1'; } catch (_e) {}

  function setRail(collapsed, persist) {
    railCollapsed = collapsed;
    els.app.classList.toggle('rail-collapsed', collapsed);
    els.railToggle.setAttribute('aria-expanded', String(!collapsed));
    els.railToggle2.setAttribute('aria-expanded', String(!collapsed));
    els.railToggle.textContent = collapsed ? '›' : '‹';
    els.railToggle.title = collapsed
      ? 'Show the controls'
      : 'Fold the controls away for more text room';
    if (persist) {
      try { localStorage.setItem('babelfish.railCollapsed', collapsed ? '1' : '0'); } catch (_e) {}
    }
  }

  /* Header summaries: what a section holds while it is closed. */
  function updateSummaries() {
    const from = els.source.value === 'auto' ? 'Auto' : langName(els.source.value);
    els.langMeta.textContent = from + ' → ' + langName(els.target.value);
    els.inMeta.textContent = state.pending
      ? (state.pending.name || 'staged')
      : (state.recording ? 'recording' : (state.lastInput || 'no input'));
    if (!state.busy) els.runSummary.textContent = els.stage.textContent || 'ready';
  }

  /* custom transport: the native audio widget is a bright white island in a dark app */
  els.playBtn.addEventListener('click', () => {
    if (els.player.paused) els.player.play().catch(() => {});
    else els.player.pause();
  });
  els.player.addEventListener('timeupdate', paintPlayer);
  els.player.addEventListener('loadedmetadata', paintPlayer);
  els.player.addEventListener('durationchange', paintPlayer);
  els.player.addEventListener('play', paintPlayer);
  els.player.addEventListener('pause', paintPlayer);
  els.player.addEventListener('ended', paintPlayer);
  els.ptrack.addEventListener('click', seekFromEvent);
  els.ptrack.addEventListener('keydown', (ev) => {
    const dur = els.player.duration || 0;
    if (!dur) return;
    if (ev.key === 'ArrowRight') { els.player.currentTime = Math.min(dur, els.player.currentTime + 5); paintPlayer(); }
    if (ev.key === 'ArrowLeft') { els.player.currentTime = Math.max(0, els.player.currentTime - 5); paintPlayer(); }
    if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); els.playBtn.click(); }
  });

  els.unload.addEventListener('click', async () => {
    try {
      await shared.api.post('/api/unload', {});
      shared.toast('Speech model unloaded', 'ok');
      refreshStatus();
    } catch (err) { shared.toast('Unload failed: ' + err.message, 'err'); }
  });

  /* devices */
  els.mic.addEventListener('change', () => {
    state.settings.mic = els.mic.value;
    saveSettings({ mic: els.mic.value });
    syncDevMeta();
  });
  els.spk.addEventListener('change', () => {
    state.settings.speaker = els.spk.value;
    saveSettings({ speaker: els.spk.value });
    syncDevMeta();
    applySink();   /* called from the user's gesture, which is what the prompt needs */
  });
  els.devGrant.addEventListener('click', grantDevices);
  els.devTest.addEventListener('click', testMic);

  /* A real click or keystroke is what marks the DOM as the user's, not the browser's.
     The same first gesture asks for the microphone once: without permission the
     browser reports every device with an empty label, so the lists can only say
     "Microphone 1". */
  let accessAsked = false;
  async function askAccessOnce() {
    if (accessAsked || DEV.granted) return;
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) return;
    accessAsked = true;
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      stream.getTracks().forEach((t) => t.stop());
      await listDevices();
    } catch (_e) {
      els.devHint.className = 'hint bad';
      els.devHint.textContent = 'mic access blocked — allow the microphone in your browser’s site settings';
    }
  }

  ['pointerdown', 'keydown'].forEach((name) => {
    document.addEventListener(name, () => {
      state.interacted = true;
      askAccessOnce();
    }, { capture: true, once: true });
  });

  /* Ctrl/Cmd+Enter = translate / retranslate; Esc = clear the staged file */
  document.addEventListener('keydown', (ev) => {
    if ((ev.ctrlKey || ev.metaKey) && ev.key === 'Enter') { ev.preventDefault(); primary(); }
    if (ev.key === 'Escape' && state.pending && !state.busy) { clearStage(); setProgress(0, 'ready'); }
  });

  init();
})();
