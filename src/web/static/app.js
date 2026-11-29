// Browser half of the Phase 1 voice agent.
//
// Two audio contexts, deliberately. Capture runs at the model's input rate so
// the browser resamples the microphone for us; playback runs at the model's
// output rate. One shared context would force a resample on whichever side
// lost, and resampling speech badly is audible.

const state = {
  socket: null,
  micAnalyser: null,
  agentAnalyser: null,
  playbackBus: null,
  levelFrame: null,
  captureContext: null,
  playbackContext: null,
  stream: null,
  scheduled: [],      // playback nodes we may still need to abandon
  playheadAt: 0,
  running: false,
  turns: [],
  config: null,
  // Why the call is over, said by the server before it closes the socket.
  // Kept apart from the status line because stop() clears that line, and
  // the reason used to be wiped a moment after it was shown.
  ending: null,
};

const el = (id) => document.getElementById(id);

// The orb is the primary state indicator - it is what someone across the room
// sees. The text line underneath is the detail, not the signal.
// The button holds an icon beside its label, so only the label is rewritten -
// setting textContent would throw the SVG away.
function setCtaLabel(text) {
  el('toggle').querySelector('span').textContent = text;
}

const ORB_STATE = {
  '': 'idle', live: 'listening', agent: 'agent', bad: 'error',
};

function setStatus(text, kind) {
  const node = el('status');
  node.textContent = text;
  node.className = 'state ' + (kind || '');
  document.body.dataset.state = ORB_STATE[kind || ''] || 'idle';
}

function setOrb(name) {
  document.body.dataset.state = name;
}

function log(text, kind) {
  const line = document.createElement('div');
  line.className = 'line ' + (kind || '');
  line.textContent = text;
  el('transcript').appendChild(line);
  el('transcript').scrollTop = el('transcript').scrollHeight;
}

// --- audio level ----------------------------------------------------------
//
// What makes the orb read as alive is that it moves with the actual voice, not
// with a timer. Two analysers - one on the microphone, one on the agent's
// playback - and whichever is louder drives it.
//
// The value is written straight to a CSS custom property. It changes about
// sixty times a second, and routing that through any kind of application state
// would re-render the page at 60Hz to animate one blob.

function analyserFor(context, node) {
  const analyser = context.createAnalyser();
  analyser.fftSize = 256;
  analyser.smoothingTimeConstant = 0.75;
  if (node) node.connect(analyser);
  return analyser;
}

function readLevel(analyser) {
  if (!analyser) return 0;
  const bins = new Uint8Array(analyser.frequencyBinCount);
  analyser.getByteTimeDomainData(bins);
  let sum = 0;
  for (let i = 0; i < bins.length; i++) {
    const v = (bins[i] - 128) / 128;
    sum += v * v;
  }
  // Root mean square, then a curve - speech sits low in a linear scale and the
  // orb would barely move.
  return Math.min(1, Math.sqrt(sum / bins.length) * 3.2);
}

function startLevelLoop() {
  const orb = document.querySelector('.orb');
  const tick = () => {
    const level = Math.max(readLevel(state.micAnalyser), readLevel(state.agentAnalyser));
    orb.style.setProperty('--level', level.toFixed(3));
    state.levelFrame = requestAnimationFrame(tick);
  };
  tick();
}

function stopLevelLoop() {
  if (state.levelFrame) cancelAnimationFrame(state.levelFrame);
  state.levelFrame = null;
  state.micAnalyser = state.agentAnalyser = state.playbackBus = null;
  const orb = document.querySelector('.orb');
  if (orb) orb.style.setProperty('--level', '0');
}

// --- playback -------------------------------------------------------------

function play(pcmBytes) {
  const ctx = state.playbackContext;
  if (!ctx) return;
  state.chunksPlayed = (state.chunksPlayed || 0) + 1;

  // A context can be suspended again by the browser at any point - a
  // background tab, a device change. Scheduling into a suspended context is
  // silent and raises nothing, so check every time rather than once at start.
  if (ctx.state === 'suspended') ctx.resume().catch(() => {});

  const samples = new Int16Array(pcmBytes);
  const buffer = ctx.createBuffer(1, samples.length, ctx.sampleRate);
  const channel = buffer.getChannelData(0);
  for (let i = 0; i < samples.length; i++) channel[i] = samples[i] / 0x8000;

  if (!state.playbackBus) {
    state.playbackBus = ctx.createGain();
    state.agentAnalyser = analyserFor(ctx, state.playbackBus);
    state.playbackBus.connect(ctx.destination);
  }

  const node = ctx.createBufferSource();
  node.buffer = buffer;
  node.connect(state.playbackBus);

  // Schedule back-to-back. Starting every chunk at "now" would overlap them
  // into noise whenever chunks arrive faster than they play.
  const startAt = Math.max(ctx.currentTime, state.playheadAt);
  node.start(startAt);
  state.playheadAt = startAt + buffer.duration;

  state.scheduled.push(node);
  node.onended = () => {
    const i = state.scheduled.indexOf(node);
    if (i >= 0) state.scheduled.splice(i, 1);
  };
}

function flushPlayback() {
  // Barge-in. Everything already scheduled in the audio graph has to be
  // stopped explicitly - dropping references would let it play to the end.
  for (const node of state.scheduled) {
    try { node.stop(); } catch (_) { /* already finished */ }
  }
  state.scheduled = [];
  state.playheadAt = 0;
}

// --- session --------------------------------------------------------------

// Show what we are running before anyone clicks anything - if the word cap or
// the thinking budget is not what was intended, that should be visible before
// money is spent, not after.
// Sample rates and the greeting, nothing else. The page has no business
// knowing which model is behind it, and anything it knows is public.
async function loadConfig() {
  state.config = await (await fetch('/api/v1/config')).json();
  return state.config;
}

async function start() {
  el('toggle').disabled = true;
  setStatus('connecting…');

  try {
    if (!state.config) await loadConfig();
    // Chrome waits here for the microphone permission. Say so, or a page
    // that is waiting for a click looks exactly like one that has hung.
    setStatus('allow the microphone to start', 'live');
    state.stream = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true },
    });
  } catch (error) {
    setStatus('microphone blocked', 'bad');
    log('Could not open the microphone: ' + error.message, 'bad');
    el('toggle').disabled = false;
    setCtaLabel('Start Call');
    return;
  }

  state.captureContext = new AudioContext({ sampleRate: state.config.capture_sample_rate });
  state.playbackContext = new AudioContext({ sampleRate: state.config.playback_sample_rate });

  // An AudioContext can be born suspended even when it was created inside a
  // click handler, and a suspended context accepts everything you schedule and
  // plays none of it - no error, no sound. Resume both explicitly.
  await Promise.all([state.captureContext.resume(), state.playbackContext.resume()]
    .map(p => p.catch(() => {})));

  await state.captureContext.audioWorklet.addModule('/static/capture-worklet.js');

  const url = (location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/ws';
  state.socket = new WebSocket(url);
  state.socket.binaryType = 'arraybuffer';

  state.socket.onmessage = (event) => {
    if (event.data instanceof ArrayBuffer) {
      state.bytesIn = (state.bytesIn || 0) + event.data.byteLength;
      play(event.data);
      return;
    }
    const message = JSON.parse(event.data);
    switch (message.type) {
      case 'ready':      setStatus('listening', 'live'); break;
      case 'flush':      flushPlayback(); break;
      case 'barge_in':   flushPlayback(); log('— you interrupted —', 'dim'); break;
      case 'transcript': log(message.text, 'agent'); break;
      case 'state':
        if (message.agent_speaking) { setStatus('Shopping Assistant is speaking', 'agent'); }
        else if (message.caller_speaking !== undefined) {
          setStatus(message.caller_speaking ? 'listening to you' : 'listening', 'live');
          setOrb(message.caller_speaking ? 'caller' : 'listening');
        }
        break;
      case 'turn':    addTurn(message); break;
      case 'cost':    showCost(message.cost); break;
      case 'summary':
        showCost(message.cost);
        showTrace(message.trace, message.trace_file);
        break;
      case 'trace_saved': el('t-file').textContent = message.trace_file || '—'; break;
      // The agent said goodbye, or a ceiling stopped the call. The server
      // closes the socket next; this is the sentence to leave on screen.
      case 'ended':
        state.ending = { text: message.message || CALL_ENDED, kind: '' };
        break;
      case 'error':
        state.ending = { text: message.message || CALL_FAILED, kind: 'bad' };
        setStatus(state.ending.text, 'bad');
        break;
    }
  };

  // Fires only when the SERVER ends it: stop() detaches this before it
  // closes the socket itself, so hanging up is never reported as a failure.
  state.socket.onclose = (event) => {
    const wasRunning = state.running;
    // A message said why first, or the close frame does ("voice calls are
    // paused for today"). 1000 is a call that finished; anything else is
    // one that was refused or fell over.
    let ending = state.ending;
    if (!ending && event && event.reason) {
      ending = { text: event.reason, kind: event.code === 1000 ? '' : 'bad' };
    }
    if (!ending) {
      ending = wasRunning
        ? { text: CALL_ENDED, kind: '' }
        : { text: 'the call ended before it started', kind: 'bad' };
    }
    // Always, running or not: the microphone was opened before the socket,
    // so a call refused at the door still has it, and its light stayed on.
    stop();
    // After stop(), which clears the status line. Showing the reason first
    // meant it was on screen for one frame.
    setStatus(ending.text, ending.kind);
    if (wasRunning) log(ending.text, ending.kind || 'dim');
  };
  state.socket.onerror = () => setStatus('connection failed', 'bad');

  state.socket.onopen = () => {
    try {
      startAudio();
    } catch (error) {
      console.error('could not start audio', error);
      setStatus('could not start audio: ' + error.message, 'bad');
      el('toggle').disabled = false;
      setCtaLabel('Start Call');
      if (state.socket) state.socket.close();
    }
  };
}

function startAudio() {
    const sourceNode = state.captureContext.createMediaStreamSource(state.stream);
    state.micAnalyser = analyserFor(state.captureContext, sourceNode);
    startLevelLoop();
    const worklet = new AudioWorkletNode(state.captureContext, 'capture-processor', {
      processorOptions: { frameMs: 20 },
    });
    worklet.port.onmessage = (event) => {
      if (state.socket && state.socket.readyState === WebSocket.OPEN) {
        state.socket.send(event.data.buffer);
      }
    };
    sourceNode.connect(worklet);
    state.running = true;
    startMeter();
    el('toggle').disabled = false;
    setCtaLabel('End Call');
    el('toggle').classList.add('stop');
    el('sub').textContent = 'Speak whenever you like — you can talk over it';
}

function stop() {
  state.running = false;
  state.ending = null;
  stopMeter();
  stopLevelLoop();
  flushPlayback();
  if (state.socket) {
    // Ours to close, so not an ending to report. Left attached, onclose ran
    // after every hang-up and wrote "the call ended before it started".
    state.socket.onclose = null;
    state.socket.onerror = null;
    state.socket.close();
  }
  if (state.stream) state.stream.getTracks().forEach((t) => t.stop());  // releases the OS mic light
  if (state.captureContext) state.captureContext.close();
  if (state.playbackContext) state.playbackContext.close();
  state.socket = state.stream = state.captureContext = state.playbackContext = null;
  setStatus('');
  setOrb('idle');
  setCtaLabel('Start Call');
  el('toggle').classList.remove('stop');
  el('toggle').disabled = false;
  el('sub').textContent = 'Click to start a voice conversation';
}

// --- metrics --------------------------------------------------------------

window.audioDiagnostics = () => ({
  playbackState: state.playbackContext && state.playbackContext.state,
  playbackRate: state.playbackContext && state.playbackContext.sampleRate,
  captureState: state.captureContext && state.captureContext.state,
  bytesReceived: state.bytesIn || 0,
  chunksPlayed: state.chunksPlayed || 0,
  scheduled: state.scheduled.length,
  playheadAhead: state.playbackContext
    ? +(state.playheadAt - state.playbackContext.currentTime).toFixed(2) : null,
});

function addTurn(turn) {
  state.turns.push(turn);
  const row = document.createElement('tr');
  const cost = turn.cost;
  const rate = cost ? cost.total_inr_per_min : null;
  const target = cost ? cost.target_inr_per_min : 2.5;
  const latency = turn.first_audio_ms == null ? '—' : Math.round(turn.first_audio_ms) + ' ms';
  const slow = turn.first_audio_ms != null && turn.first_audio_ms > 2000;
  row.innerHTML =
    '<td>' + turn.turn_id + '</td>' +
    '<td class="' + (slow ? 'bad' : '') + '">' + latency + '</td>' +
    '<td>' + turn.response_tokens + '</td>' +
    '<td class="' + (turn.thinking_tokens ? 'warn' : '') + '">' + turn.thinking_tokens + '</td>' +
    // The whole bill per connected minute, GST in, against the target it
    // is measured against. On screen during the call, because after it is
    // too late.
    '<td class="' + rateClass(rate, target) + '">' +
      (rate == null ? '—' : '₹' + rate.toFixed(2)) + '</td>';
  el('turns').appendChild(row);
  if (cost) showCost(cost);
  setStatus('listening', 'live');
  setOrb('listening');
  updatePercentiles();
}

// Coloured against the TARGET - what a minute is supposed to cost - not
// against the ceiling, which is a runaway guard sitting far above it. Red at
// or over the target, amber in the last fifteen percent below it, green
// under that. Calls are over the target today, so this panel is mostly red,
// and it is meant to be: the honest reading is the one that shows the gap.
// The percentage next to the figure says how far over, because "red" alone
// does not tell you whether you are a rupee out or four.
function rateClass(rate, target) {
  if (rate == null) return '';
  if (rate >= target) return 'bad';
  if (rate >= target * 0.85) return 'warn';
  return 'good';
}

function updatePercentiles() {
  const values = state.turns.map((t) => t.first_audio_ms).filter((v) => v != null).sort((a, b) => a - b);
  if (!values.length) return;
  const at = (f) => values[Math.min(Math.round(f * (values.length - 1)), values.length - 1)];
  const p50 = at(0.5), p95 = at(0.95);
  el('p50').textContent = Math.round(p50) + ' ms';
  el('p95').textContent = Math.round(p95) + ' ms';
  el('p50').className = p50 <= 1000 ? 'good' : 'bad';
  el('p95').className = p95 <= 2000 ? 'good' : 'bad';
  el('verdict').textContent =
    (p50 <= 1000 && p95 <= 2000 ? 'PASS' : 'MISS') + ' · ' + values.length + ' turns';
}

// The counters that answer "why did that call go wrong" without a console:
// did audio arrive, was any of it thrown away, and who did the interrupting.
function showTrace(trace, file) {
  if (!trace) return;
  el('trace').hidden = false;
  el('t-turns').textContent = trace.turns;
  el('t-chunks').textContent = trace.audio_chunks;
  el('t-dropped').textContent = trace.audio_dropped_abandoned;
  el('t-dropped').className = trace.audio_dropped_abandoned ? 'bad' : 'good';
  el('t-barge').textContent = trace.barge_ins_local;
  el('t-model').textContent = trace.interrupts_from_model;
  el('t-file').textContent = file || '—';
}

// What the call cost, for someone who has never heard of a token.
//
// The developer table below says "Prompt + tools + text history". That is
// accurate and it is unreadable, and the person who has to decide whether
// this agent is affordable is not the person who wrote it. So the same
// numbers, in words about the CALL rather than about the API - and in
// rupees, because rupees is what the shop is billed in.
//
// Nothing here is a second calculation. Every figure comes off the same
// payload the table uses; a cost panel that disagreed with the cost panel
// would be worse than no panel.
const PLAIN = {
  in_audio:  'Listening to you',
  in_text:   'Remembering the chat',
  thinking:  'Working out the answer',
  out_audio: 'Speaking back',
  out_text:  'Putting it on screen',
  grok:      'Writing itself notes',
  grok_tts:  'Speaking back',
  brain:     'Working out the answer',
  transcription: 'Understanding your words',
};
// Which side of the meter each line sits on. Said as "taking in" and
// "giving back" rather than input and output, which mean nothing to anyone
// who has not read a pricing page.
const TAKES_IN = ['in_audio', 'in_text', 'transcription'];
// Who the money actually goes to. Two companies one letter apart, so they
// are named by company and not by model: "Grok" and "Groq" in the same list
// would be a bill nobody could check. Every charge line that is not the
// memory note is the Gemini socket - it hears, decides, speaks and thinks on
// one connection, so one vendor carries almost all of it.
const VENDORS = [
  // `brain` is the cascade's text model, which is also Gemini. It prices
  // itself on flash-lite's card and crosses as dollars rather than tokens,
  // so it has its own key - but the money still goes to the same company.
  { who: 'Google · Gemini', keys: ['in_audio', 'in_text', 'out_audio', 'out_text', 'thinking', 'brain', 'transcription'] },
  { who: 'xAI · Grok', keys: ['grok', 'grok_tts'] },
];

function showSpend(cost) {
  el('spend').hidden = false;
  const minutes = cost.minutes > 0 ? cost.minutes : 1 / 60;
  const rupees = (n) => '₹' + n.toFixed(2);

  el('spend-total').textContent = rupees(cost.total_inr);
  el('spend-rate').textContent = rupees(cost.total_inr_per_min);
  el('spend-rate').className = rateClass(cost.total_inr_per_min, cost.target_inr_per_min);

  const over = cost.total_inr_per_min - cost.target_inr_per_min;
  el('spend-cap').textContent = over > 0.005
    ? rupees(over) + ' a minute over the ' + rupees(cost.target_inr_per_min) + ' target'
    : 'inside the ' + rupees(cost.target_inr_per_min) + ' a minute target';

  // Rupees for the WHOLE call, not per minute: the headline is what this
  // call cost, and rows that did not add up to it would invite the one
  // question the panel exists to answer.
  //
  // Split as a share of the headline rather than rate x minutes. Each
  // inr_per_min arrives rounded to three places, so multiplying them out
  // left the rows a paisa above the total - true to the arithmetic and
  // unanswerable to anyone reading it.
  const perMin = cost.lines.reduce((sum, line) => sum + line.inr_per_min, 0) || 1;
  const rows = cost.lines
    .map((line) => ({
      key: line.key,
      what: PLAIN[line.key] || line.label,
      inr: cost.total_inr * (line.inr_per_min / perMin),
      share: line.share,
    }))
    .filter((row) => row.inr >= 0.005)
    .sort((a, b) => b.inr - a.inr);

  const widest = Math.max(...rows.map((r) => r.share), 0.001);
  el('spend-rows').innerHTML = rows.map((row) =>
    '<div class="row"><span class="what">' + row.what + '</span>' +
    '<span class="bar"><i style="width:' +
      Math.round((row.share / widest) * 100) + '%"></i></span>' +
    '<span class="amt">' + rupees(row.inr) + '</span></div>'
  ).join('');

  const side = (keys) => rupees(rows
    .filter((row) => keys.includes(row.key) === true)
    .reduce((sum, row) => sum + row.inr, 0));
  el('spend-in').textContent = side(TAKES_IN);
  el('spend-out').textContent = rupees(rows
    .filter((row) => !TAKES_IN.includes(row.key))
    .reduce((sum, row) => sum + row.inr, 0));

  // A vendor with nothing on the clock is still shown. "Grok: 0.00" answers
  // the question; a missing row leaves someone wondering whether it was
  // billed somewhere they could not see.
  el('spend-vendors').innerHTML = VENDORS.map((vendor) => {
    const paid = rows
      .filter((row) => vendor.keys.includes(row.key))
      .reduce((sum, row) => sum + row.inr, 0);
    return '<div class="row"><span class="what">' + vendor.who + '</span>' +
      '<span class="amt">' + rupees(paid) + '</span></div>';
  }).join('');

  // Every figure above includes GST, because that is the number the shop is
  // held to and the target is set in. Split out here because the tax may be
  // reclaimable as input credit, and if it is, the real cost of this call is
  // the first of these three lines and not the last.
  const net = cost.total_inr / (1 + cost.gst_rate);
  el('spend-net').textContent = rupees(net);
  el('spend-gst-label').textContent = 'GST ' + Math.round(cost.gst_rate * 100) + '%';
  el('spend-gst').textContent = rupees(cost.total_inr - net);
  el('spend-gross').textContent = rupees(cost.total_inr);
}

// The cost panel. One row per charge line, because "the call costs ₹2.40" is
// not actionable and "₹1.19 of it is the agent's voice and ₹0.56 is the
// standing prompt being re-processed" is: the first number is physics, the
// second is a setting. The bar widths are each line's share of the total, so
// the thing to go and fix is the widest one.
// --- the meter ------------------------------------------------------------
//
// Two numbers, on screen for the whole call. They are kept by DIFFERENT
// clocks on purpose.
//
// The time ticks locally, every second, because the browser knows exactly
// how long the call has been up and nothing has to be asked for it.
//
// The rupees do NOT tick. They step, when the server sends a figure it has
// actually counted. Smoothing them between updates - rate x elapsed, say -
// would read better and would put a number on screen that nobody charged,
// in the one panel whose entire job is to be checkable against a bill. So
// between updates it holds the last real figure, and before the first one
// it says nothing rather than zero: a call that has cost something and
// reads "Rs 0.00" is worse than one that admits it does not know yet.

const meter = { started: 0, timer: null };

function meterClock() {
  const seconds = Math.floor((Date.now() - meter.started) / 1000);
  const mm = Math.floor(seconds / 60);
  const ss = seconds % 60;
  el('meter-time').textContent = mm + ':' + String(ss).padStart(2, '0');
}

function startMeter() {
  meter.started = Date.now();
  el('meter').hidden = false;
  el('meter-time').textContent = '0:00';
  el('meter-rs').textContent = '\u2014';
  el('meter-rs').className = 'rs waiting';
  el('meter-rate').innerHTML = '&nbsp;';
  meterClock();
  meter.timer = setInterval(meterClock, 1000);
}

function stopMeter() {
  if (meter.timer) clearInterval(meter.timer);
  meter.timer = null;
  // Left on screen, not hidden. The last thing you want after hanging up is
  // for the figure you were watching to vanish before you have read it.
}

function meterCost(cost) {
  el('meter-rs').textContent = '\u20b9' + cost.total_inr.toFixed(2);
  el('meter-rs').className = 'rs';
  el('meter-rate').textContent = '\u20b9' + cost.total_inr_per_min.toFixed(2) + ' a minute';
  el('meter-rate').className = 'per ' + rateClass(cost.total_inr_per_min, cost.target_inr_per_min);
}

function showCost(cost) {
  meterCost(cost);
  showSpend(cost);
  el('cost').hidden = false;
  const target = cost.target_inr_per_min;

  el('cost-total').textContent = '₹' + cost.total_inr_per_min.toFixed(2);
  el('cost-total').className = rateClass(cost.total_inr_per_min, target);
  el('cost-ceiling').textContent = '₹' + target.toFixed(2);
  el('cost-pct').textContent =
    Math.round((cost.total_inr_per_min / target) * 100) + '% of target';
  el('cost-pct').className = rateClass(cost.total_inr_per_min, target);
  el('cost-call').textContent = '₹' + cost.total_inr.toFixed(2);
  el('cost-mins').textContent = cost.minutes.toFixed(2) + ' min · '
    + cost.turns + ' turns · ' + cost.turns_per_minute.toFixed(1) + '/min';
  el('cost-floor').textContent = '₹' + cost.voice_floor_inr_per_min.toFixed(2);

  const body = el('cost-lines');
  body.innerHTML = '';
  for (const line of cost.lines) {
    const tr = document.createElement('tr');
    const pct = Math.round(line.share * 100);
    tr.innerHTML =
      '<td>' + line.label + (line.key === 'thinking' && cost.thinking_rate_unconfirmed
        ? ' <span class="qm" title="Google does not document whether thinking '
          + 'bills at the text ($4.50) or audio ($12.00) output rate. Priced '
          + 'here at the text rate; if it is the audio rate this line is 2.7x.'
          + '">?</span>'
        : '') + '</td>' +
      '<td class="num">' + line.tokens.toLocaleString() + '</td>' +
      '<td class="num">₹' + line.inr_per_min.toFixed(2) + '</td>' +
      '<td class="bar"><i style="width:' + pct + '%"></i><b>' + pct + '%</b></td>';
    body.appendChild(tr);
  }
}

// What the page says when the server ends a call without saying why.
const CALL_ENDED = 'The call has ended.';
const CALL_FAILED = 'the conversation ended unexpectedly';

const VOICE_OFF = 'Live voice calling is currently disabled. ' +
  'To enable it locally, start the server with LIVE_VOICE=1 (native voice) ' +
  'or LIVE_VOICE=1 and VOICE_ROUTE_B=1 (the cheaper cascade). ' +
  'You can switch to Chat or Guided yourself if you want to keep going.';

el('toggle').addEventListener('click', async () => {
  if (state.running) return stop();
  if (!state.config) await loadConfig().catch(() => null);
  // Stay on this tab. Live voice is off unless the server says otherwise.
  if (!state.config?.live_voice) {
    const note = el('voice-notice');
    if (note) {
      note.hidden = false;
      note.textContent = VOICE_OFF;
    }
    setStatus('');
    return;
  }
  const note = el('voice-notice');
  if (note) note.hidden = true;
  return start();
});
// Known before the first click, so that click opens the right voice at once.
loadConfig().catch(() => null);

el('share').addEventListener('click', async () => {
  await navigator.clipboard.writeText(location.href).catch(() => {});
  // Flash a tick without losing the icon: swap a class, not the contents.
  const button = el('share');
  button.classList.add('copied');
  setTimeout(() => button.classList.remove('copied'), 1200);
});
loadConfig().catch(() => setStatus('cannot reach the server', 'bad'));


// --- tabs -------------------------------------------------------------------
//
// A real tablist, which two buttons and an aria-selected attribute were not.
// The pattern the ARIA practices guide specifies: one tab in the page's tab
// order at a time, arrows to move between them, Home and End to jump. Without
// it a keyboard user tabs into the list and cannot leave it except by tabbing
// through every tab, and a screen reader is never told how many there are.

const TABS = ['tab-guided', 'tab-voice', 'tab-chat'];
const NAMES = { 'tab-guided': 'guided', 'tab-voice': 'voice', 'tab-chat': 'chat' };

function showTab(which, focusPanel) {
  TABS.forEach((id) => {
    const selected = NAMES[id] === which;
    el(NAMES[id] + '-panel').hidden = !selected;
    const tab = el(id);
    tab.setAttribute('aria-selected', String(selected));
    // Roving tabindex: only the selected tab is in the page's tab order, so
    // Tab moves past the whole list rather than through it.
    tab.tabIndex = selected ? 0 : -1;
  });
  // Said once, here, rather than reached for from the modules that own the
  // panels. focusPanel is false when the arrow keys brought us here: in a
  // tablist the arrows move between TABS, and the panel is entered with
  // Tab. Moving focus into the panel on an arrow press traps a keyboard
  // user, who cannot then reach the other tabs at all.
  document.dispatchEvent(
    new CustomEvent('tab:' + which, { detail: { focusPanel: Boolean(focusPanel) } })
  );
}

function focusTab(index) {
  const id = TABS[(index + TABS.length) % TABS.length];
  showTab(NAMES[id], false);
  // After showTab, so the panel it reveals cannot take the focus back.
  el(id).focus();
}

const embedQuery = new URLSearchParams(location.search);
if (embedQuery.get('embed') === '1') document.body.classList.add('sa-embed');
const initialPanel = embedQuery.get('panel');
if (initialPanel === 'guided' || initialPanel === 'voice' || initialPanel === 'chat') {
  showTab(initialPanel, false);
}

TABS.forEach((id, index) => {
  el(id).addEventListener('click', () => showTab(NAMES[id], true));
  el(id).addEventListener('keydown', (event) => {
    const moves = {
      ArrowRight: index + 1, ArrowLeft: index - 1,
      Home: 0, End: TABS.length - 1,
    };
    if (!(event.key in moves)) return;
    event.preventDefault();
    focusTab(moves[event.key]);
  });
});


// --- telling the server when the page breaks --------------------------------
//
// The rule asks for frontend errors as well as backend ones, and the browser
// does not get a DSN to report them with: a key in a page is a key anyone can
// read. So the page says what broke and the server reports it, through the
// same scrubber as everything else.
//
// A message, a file and a line. Deliberately no stack: a browser stack
// carries whatever was in scope, and on this page that is the conversation.

let reported = 0;

function reportToServer(message, source, line) {
  // Three per page load. A render loop that throws every frame would
  // otherwise post a thousand times a minute, which is a denial of service
  // we would be performing on ourselves.
  if (reported >= 3) return;
  reported += 1;
  fetch('/api/v1/client-errors', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({
      message: String(message).slice(0, 300),
      source: String(source || '').split('/').pop().slice(0, 200),
      line: Number(line) || 0,
    }),
  }).catch(() => {});
}

window.addEventListener('error', (event) => {
  reportToServer(event.message, event.filename, event.lineno);
});

window.addEventListener('unhandledrejection', (event) => {
  const reason = event.reason;
  reportToServer(
    (reason && reason.message) || String(reason), 'promise', 0
  );
});

