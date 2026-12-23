'use strict';

const LIST_INTERVAL_MS = 3000;
const REQUEST_TIMEOUT_MS = 13000; // Longer than the server's own worker timeout.
const CONTROL_FRAME_MS = 1000 / 30;
const FOCUS_FRAME_MS = 2000;
const TILE_FRAME_MS = 6000;
const TILE_TICK_MS = 1000;
const MOVE_INTERVAL_MS = 16;
const MODE_GRACE_MS = 6000;
const WHEEL_STEP = 40;
const VIEWPORT = Object.freeze({ width: 1280, height: 720 });
const SAVER = Object.freeze({ mode: 'minimal', fps: 1 });
const MANUAL = Object.freeze({ mode: 'cpu-render', fps: 15 });
const PREVIEW = Object.freeze({ mode: 'cpu-render', fps: 5 });
const COMMAND = './scripts/check-place --dashboard PLACE_ID';

// Browser KeyboardEvent.code -> Linux evdev code.
const KEYS = Object.freeze({
  KeyW: { code: 17, label: 'W' },
  KeyA: { code: 30, label: 'A' },
  KeyS: { code: 31, label: 'S' },
  KeyD: { code: 32, label: 'D' },
  Space: { code: 57, label: 'Space' },
});

const $ = (id) => document.getElementById(id);
const stage = $('stage');
const tileViews = new Map();   // id -> tile elements
const frames = new Map();      // id -> { src, at }
const frameErrors = new Map(); // id -> { message, at }
const framesInFlight = new Set();
const visibleTiles = new Set();
const busy = new Set();        // ids with a tune or shutdown in progress

const state = {
  clients: [],
  loaded: false,
  view: 'focus',
  selectedId: null,
  control: null,   // { id, since } - the only client that can receive input
  draftDirty: false,
  epoch: 0,        // invalidates list responses that started before a change
  lastInput: '',
};

/* ---------- API ---------- */

async function api(body, options = {}) {
  const response = await fetch('/api', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Tonic': '1' },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
    ...options,
  });
  if (body.op === 'frame' && response.ok && response.headers.get('Content-Type') === 'image/png') {
    return response.blob();
  }
  const data = await response.json().catch(() => null);
  if (data && data.error) throw new Error(String(data.error));
  if (!response.ok || !data) throw new Error(`Dashboard server returned HTTP ${response.status}`);
  return data;
}

const errorText = (error) => (error.name === 'TimeoutError' ? 'The request timed out' : error.message);

/* ---------- Helpers ---------- */

const findClient = (id) => state.clients.find((client) => client.id === id) || null;
const selected = () => findClient(state.selectedId);
const isRendering = (client) => client.mode === 'cpu-render';
const matches = (client, preset) => client.mode === preset.mode && client.fps === preset.fps;
const inputLive = () => Boolean(state.control) && document.activeElement === stage
  && document.hasFocus() && !document.hidden;

function setText(node, text) {
  if (node.textContent !== text) node.textContent = text;
}

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text) node.textContent = text;
  return node;
}

function svgUse(href, className) {
  const ns = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(ns, 'svg');
  const use = document.createElementNS(ns, 'use');
  if (className) svg.setAttribute('class', className);
  svg.setAttribute('aria-hidden', 'true');
  use.setAttribute('href', href);
  svg.append(use);
  return svg;
}

function formatMemory(kib) {
  if (!Number.isFinite(kib)) return '–';
  const mib = kib / 1024;
  return mib >= 1024 ? `${(mib / 1024).toFixed(1)} GiB` : `${Math.round(mib)} MiB`;
}

function formatCpu(pct) {
  return Number.isFinite(pct) ? `${pct.toFixed(1)}%` : '–';
}

function formatUptime(ms) {
  if (!Number.isFinite(ms)) return '–';
  const seconds = Math.floor(ms / 1000);
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  if (hours) return `${hours}h ${minutes}m`;
  return minutes ? `${minutes}m ${seconds % 60}s` : `${seconds}s`;
}

const formatTime = (at) => new Date(at).toLocaleTimeString([], {
  hour: '2-digit', minute: '2-digit', second: '2-digit',
});

function formatState(value) {
  const text = String(value || 'unknown').replace(/[_-]+/g, ' ');
  return text.charAt(0).toUpperCase() + text.slice(1);
}

function stateTone(value) {
  const text = String(value || '');
  if (/error|crash|fail|exit|stop|dead|shutting|disconnect|unreach|lost/i.test(text)) return 'bad';
  if (/start|join|boot|load|connecting/i.test(text)) return 'wait';
  return /run|game|idle|ready/i.test(text) ? 'good' : '';
}

function toast(message, tone = '') {
  const node = element('div', 'toast', message);
  node.dataset.tone = tone;
  $('toasts').append(node);
  while ($('toasts').children.length > 3) $('toasts').firstChild.remove();
  setTimeout(() => node.remove(), tone === 'bad' ? 7000 : 3500);
}

/* ---------- Client list ---------- */

let listTimer = 0;

async function refreshList() {
  clearTimeout(listTimer);
  if (document.hidden) return;
  const epoch = state.epoch;
  try {
    const data = await api({ op: 'list' });
    if (!Array.isArray(data.clients)) throw new Error('Unexpected response from the dashboard server');
    if (epoch === state.epoch) acceptClients(data.clients);
    setConnection(null);
  } catch (error) {
    setConnection(errorText(error));
  } finally {
    clearTimeout(listTimer);
    listTimer = setTimeout(refreshList, LIST_INTERVAL_MS);
  }
}

function setConnection(problem) {
  $('link').dataset.tone = problem ? 'bad' : 'good';
  setText($('link'), problem ? 'Offline' : 'Connected');
  $('banner').hidden = !problem;
  if (problem) setText($('banner'), `Can't reach the dashboard server: ${problem}. Retrying every 3 seconds.`);
}

function acceptClients(clients) {
  const previous = selected();
  state.clients = clients;
  if (previous && !isRendering(previous) && selected() && isRendering(selected())) wakeFocusLoop();
  state.loaded = true;
  const ids = new Set(clients.map((client) => client.id));
  for (const id of [...frames.keys()]) if (!ids.has(id)) {
    URL.revokeObjectURL(frames.get(id).src);
    frames.delete(id);
  }
  for (const id of [...frameErrors.keys()]) if (!ids.has(id)) frameErrors.delete(id);

  if (state.control) {
    const client = findClient(state.control.id);
    const settled = Date.now() - state.control.since > MODE_GRACE_MS;
    if (!client) stopControl({ gone: true });
    else if (!isRendering(client) && settled) stopControl();
  }
  if (!ids.has(state.selectedId)) {
    state.selectedId = clients.length ? clients[0].id : null;
    state.draftDirty = false;
    wakeFocusLoop();
  }
  render();
}

function patchClient(id, changes) {
  state.epoch += 1;
  state.clients = state.clients.map((client) => (client.id === id ? { ...client, ...changes } : client));
}

/* ---------- Actions ---------- */

async function tune(id, { mode, fps }) {
  if (busy.has(id)) return false;
  busy.add(id);
  render();
  try {
    await api({ op: 'tune', id, mode, fps });
    patchClient(id, { mode, fps });
    frameErrors.delete(id);
    return true;
  } catch (error) {
    const client = findClient(id);
    toast(`${client ? client.name : 'Client'}: ${errorText(error)}`, 'bad');
    return false;
  } finally {
    busy.delete(id);
    render();
    if (id === state.selectedId) wakeFocusLoop();
  }
}

async function applySettings(id, settings) {
  if (settings.mode === 'minimal' && state.control && state.control.id === id) stopControl({ save: false });
  const ok = await tune(id, settings);
  if (ok && id === state.selectedId) state.draftDirty = false;
  render();
  return ok;
}

async function takeControl(settings) {
  const id = state.selectedId;
  const client = selected();
  if (!client) return;
  if (state.control && state.control.id !== id) stopControl();
  if (!matches(client, settings) && !(await applySettings(id, settings))) return;
  if (state.selectedId !== id || state.view !== 'focus' || !findClient(id)) return;
  state.control = { id, since: Date.now() };
  state.lastInput = '';
  stage.focus({ preventScroll: true });
  wakeFocusLoop();
  render();
}

function stopControl({ gone = false, save = true } = {}) {
  const id = state.control?.id;
  if (!state.control) return;
  if (gone) forgetInputs();
  else releaseInputs();
  state.control = null;
  state.lastInput = '';
  $('cursor').hidden = true;
  render();
  if (save && !gone && findClient(id) && isRendering(findClient(id))) tune(id, SAVER);
}

async function saverAll() {
  stopControl({ save: false });
  const targets = state.clients.filter((client) => !matches(client, SAVER));
  if (!targets.length) return toast('Every client is already in Saver');
  const results = await Promise.all(targets.map((client) => applySettings(client.id, SAVER)));
  const saved = results.filter(Boolean).length;
  toast(`${saved} of ${targets.length} clients switched to Saver`, saved === targets.length ? '' : 'bad');
  render();
}

async function shutdownSelected() {
  const client = selected();
  if (!client) return;
  const dialog = $('confirm');
  setText($('confirm-text'), `${client.name} will leave its place and its process will stop. Restart it from the terminal.`);
  dialog.returnValue = 'cancel';
  dialog.showModal();
  await new Promise((resolve) => dialog.addEventListener('close', resolve, { once: true }));
  if (dialog.returnValue !== 'shutdown' || busy.has(client.id)) return;
  if (state.control && state.control.id === client.id) stopControl({ save: false });
  busy.add(client.id);
  render();
  try {
    await api({ op: 'shutdown', id: client.id });
    patchClient(client.id, { state: 'shutting_down' });
    toast(`${client.name} is shutting down`);
  } catch (error) {
    toast(`${client.name}: ${errorText(error)}`, 'bad');
  } finally {
    busy.delete(client.id);
    render();
  }
}

function selectClient(id) {
  if (id !== state.selectedId) {
    stopControl();
    state.selectedId = id;
    state.draftDirty = false;
  }
  setView('focus');
  if (window.matchMedia('(max-width: 1080px)').matches) stage.scrollIntoView({ block: 'center' });
}

function setView(view) {
  if (view === 'overview') stopControl();
  state.view = view;
  document.body.dataset.view = view;
  wakeFocusLoop();
  render();
}

/* ---------- Previews: focused client on its own loop, tiles one at a time ---------- */

async function fetchFrame(id) {
  if (framesInFlight.has(id)) return;
  framesInFlight.add(id);
  try {
    const data = await api({ op: 'frame', id });
    if (!(data instanceof Blob) || !data.size) throw new Error('No frame returned');
    if (!findClient(id)) return;
    if (frames.has(id)) URL.revokeObjectURL(frames.get(id).src);
    frames.set(id, { src: URL.createObjectURL(data), at: Date.now() });
    frameErrors.delete(id);
  } catch (error) {
    frameErrors.set(id, { message: errorText(error), at: Date.now() });
  } finally {
    framesInFlight.delete(id);
    const client = findClient(id);
    if (client) renderTile(client);
    if (client && id === state.selectedId) renderStage(client);
  }
}

let focusTimer = 0;
let focusRun = 0;

function wakeFocusLoop() {
  clearTimeout(focusTimer);
  focusRun += 1;
  focusTimer = setTimeout(focusStep, 0, focusRun);
}

async function focusStep(run) {
  const client = selected();
  if (document.hidden || state.view !== 'focus' || !client || !isRendering(client)) return;
  const started = performance.now();
  await fetchFrame(client.id);
  if (run !== focusRun) return;
  const interval = state.control && !frameErrors.has(client.id)
    ? Math.max(CONTROL_FRAME_MS, 1000 / client.fps) : FOCUS_FRAME_MS;
  // Always leave a gap so a slow capture never runs back to back.
  const delay = Math.max(5, interval - (performance.now() - started));
  focusTimer = setTimeout(focusStep, delay, run);
}

let tileTimer = 0;

const lastAttempt = (id) => Math.max(
  frames.has(id) ? frames.get(id).at : 0, frameErrors.has(id) ? frameErrors.get(id).at : 0);

async function tileStep() {
  clearTimeout(tileTimer);
  if (document.hidden) return;
  const now = Date.now();
  const [next] = state.clients
    .filter((client) => isRendering(client) && visibleTiles.has(client.id)
      && !(state.view === 'focus' && client.id === state.selectedId)
      && now - lastAttempt(client.id) >= TILE_FRAME_MS)
    .sort((a, b) => lastAttempt(a.id) - lastAttempt(b.id));
  if (next) await fetchFrame(next.id);
  clearTimeout(tileTimer);
  tileTimer = setTimeout(tileStep, next ? 250 : TILE_TICK_MS);
}

const tileObserver = new IntersectionObserver((entries) => {
  for (const entry of entries) {
    if (entry.isIntersecting) visibleTiles.add(entry.target.dataset.id);
    else visibleTiles.delete(entry.target.dataset.id);
  }
});

/* ---------- Rendering ---------- */

function render() {
  const { clients } = state;
  $('empty').hidden = !state.loaded || clients.length > 0;
  $('workspace').hidden = clients.length === 0;
  setText($('total-clients'), state.loaded ? String(clients.length) : '–');
  setText($('total-rendering'), state.loaded ? String(clients.filter(isRendering).length) : '–');
  setText($('total-memory'), state.loaded
    ? formatMemory(clients.reduce((sum, client) => sum + (client.container_kib ?? client.rss_kib ?? 0), 0)) : '–');
  $('saver-all').disabled = !clients.length || busy.size > 0;
  for (const button of document.querySelectorAll('[data-view-button]')) {
    button.setAttribute('aria-pressed', String(button.dataset.viewButton === state.view));
  }
  renderTiles();
  const client = selected();
  if (client) {
    renderStage(client);
    renderPanels(client);
  }
}

function createTile(id) {
  const root = element('li', 'tile');
  root.dataset.id = id;
  const main = element('button', 'tile-main');
  main.type = 'button';
  const shot = element('span', 'shot');
  const image = element('img');
  image.alt = '';
  image.hidden = true;
  const pattern = element('span', 'pattern');
  const plate = element('span', 'plate');
  plate.append(element('strong', '', 'Demo signal'));
  pattern.append(svgUse('#test-pattern'), plate);
  const note = element('span', 'shot-note');
  shot.append(image, pattern, note);
  const body = element('span', 'tile-body');
  const name = element('span', 'tile-name');
  const status = element('span', 'state');
  const meta = element('span', 'tile-meta');
  const usage = element('span', 'tile-meta');
  body.append(name, status, meta, usage);
  main.append(shot, body);
  main.addEventListener('click', () => selectClient(id));
  const toggle = element('button', 'tile-toggle');
  toggle.type = 'button';
  const icon = svgUse('#i-eye-off', 'icon');
  toggle.append(icon);
  toggle.addEventListener('click', () => {
    const client = findClient(id);
    if (client) applySettings(id, isRendering(client) ? SAVER : PREVIEW);
  });
  root.append(main, toggle);
  tileObserver.observe(root);
  return { root, main, image, pattern, note, name, status, meta, usage, toggle, use: icon.firstChild, shownAt: 0 };
}

function renderTiles() {
  const ids = new Set(state.clients.map((client) => client.id));
  for (const [id, view] of [...tileViews]) {
    if (ids.has(id)) continue;
    tileObserver.unobserve(view.root);
    visibleTiles.delete(id);
    view.root.remove();
    tileViews.delete(id);
  }
  state.clients.forEach((client, index) => {
    if (!tileViews.has(client.id)) tileViews.set(client.id, createTile(client.id));
    const { root } = tileViews.get(client.id);
    const current = $('tiles').children[index];
    if (current !== root) $('tiles').insertBefore(root, current || null);
    renderTile(client);
  });
}

function renderTile(client) {
  const view = tileViews.get(client.id);
  if (!view) return;
  const rendering = isRendering(client);
  const isSelected = client.id === state.selectedId && state.view === 'focus';
  const controlled = Boolean(state.control) && state.control.id === client.id;
  const frame = frames.get(client.id);
  const failure = frameErrors.get(client.id);

  view.root.dataset.selected = String(isSelected);
  view.root.dataset.control = String(controlled);
  if (isSelected) view.main.setAttribute('aria-current', 'true');
  else view.main.removeAttribute('aria-current');

  // The controlled client updates often; its thumbnail does not need to.
  if (frame && frame.at !== view.shownAt && (!controlled || frame.at - view.shownAt >= FOCUS_FRAME_MS)) {
    view.image.src = frame.src;
    view.shownAt = frame.at;
  }
  view.image.hidden = !frame;
  view.image.dataset.demo = String(Boolean(client.demo));
  view.image.dataset.stale = String(!rendering || Boolean(failure));
  view.pattern.hidden = !client.demo || !frame;
  view.note.hidden = Boolean(frame);
  let note = 'Preview off';
  if (rendering) note = failure ? 'Preview unavailable' : 'Waiting for frame';
  setText(view.note, client.demo ? `Demo: ${note.toLowerCase()}` : note);

  setText(view.name, client.name);
  view.name.title = client.name;
  setText(view.status, controlled ? 'You have control' : formatState(client.state));
  view.status.dataset.tone = controlled ? 'wait' : stateTone(client.state);
  const mode = rendering ? 'Render' : 'Minimal';
  const seen = frame && (!rendering || failure) ? `, frame ${formatTime(frame.at)}` : '';
  setText(view.meta, client.mode ? `${mode} ${client.fps} FPS${client.parked ? ', parked' : ''}${seen}` : 'Waiting for status');
  view.meta.title = view.meta.textContent;
  setText(view.usage, formatMemory(client.container_kib ?? client.rss_kib) + ' · CPU ' + formatCpu(client.cpu_pct));
  view.usage.title = 'Container RAM and CPU as a percentage of one core';

  const action = rendering ? 'Turn preview off' : 'Turn preview on';
  view.toggle.setAttribute('aria-pressed', String(rendering));
  view.toggle.setAttribute('aria-label', `${client.name}: preview`);
  view.toggle.title = `${action} (${rendering ? 'Saver, 1' : 'CPU render, 5'} FPS)`;
  view.toggle.disabled = busy.has(client.id);
  view.use.setAttribute('href', rendering ? '#i-eye' : '#i-eye-off');
}

function renderStage(client) {
  const frame = frames.get(client.id);
  const failure = frameErrors.get(client.id);
  const rendering = isRendering(client);
  const image = $('stage-image');
  if (frame && image.src !== frame.src) image.src = frame.src;
  image.hidden = !frame;
  image.alt = `Latest frame from ${client.name}`;
  image.dataset.demo = String(Boolean(client.demo));
  image.dataset.stale = String(!rendering);
  $('stage-pattern').hidden = !client.demo || !frame;
  setText($('pattern-name'), client.name);

  $('stage-empty').hidden = Boolean(frame);
  if (!frame && rendering) {
    setText($('stage-empty-title'), failure ? 'Preview unavailable' : 'Waiting for the first frame');
    setText($('stage-empty-text'), failure ? failure.message : '');
  } else if (!frame) {
    setText($('stage-empty-title'), client.mode ? 'Preview is off' : 'Client is starting');
    setText($('stage-empty-text'), client.mode
      ? 'Minimal mode does not render. Take control to see this client.' : '');
  }

  let frameStatus = '';
  if (frame && !rendering) frameStatus = `Preview off. Last frame ${formatTime(frame.at)}`;
  else if (frame && failure) frameStatus = `Preview failed: ${failure.message}. Last frame ${formatTime(frame.at)}`;
  else if (frame) frameStatus = `Frame ${formatTime(frame.at)}`;
  setText($('frame-status'), frameStatus);
  renderInput();
}

function renderInput() {
  const live = inputLive();
  stage.dataset.control = state.control ? (live ? 'live' : 'paused') : 'off';
  const status = $('input-status');
  status.dataset.live = String(live);
  let text = 'View only. Take control to send mouse and keys.';
  if (live) text = state.lastInput || 'Input is live: mouse, WASD and Space. Esc releases.';
  else if (state.control) text = 'Input paused. Click the preview to resume.';
  setText(status, text);
  for (const button of $('keypad').children) {
    button.disabled = !state.control;
    button.dataset.held = String(heldKeys.has(button.dataset.key));
  }
}

function renderPanels(client) {
  const working = busy.has(client.id);
  setText($('focus-name'), client.name);
  $('focus-demo').hidden = !client.demo;
  setText($('focus-state'), formatState(client.state));
  $('focus-state').dataset.tone = stateTone(client.state);
  setText($('control-label'), state.control ? 'Release control' : 'Take control');
  $('control').dataset.active = String(Boolean(state.control));
  $('control').disabled = working;
  $('preset-saver').setAttribute('aria-pressed', String(matches(client, SAVER)));
  $('preset-manual').setAttribute('aria-pressed', String(matches(client, MANUAL)));
  $('preset-saver').disabled = working;
  $('preset-manual').disabled = working;
  if (!state.draftDirty) {
    const { mode, fps } = client.mode ? client : SAVER; // A starting client has no settings yet.
    for (const input of $('tune-form').elements.mode) input.checked = input.value === mode;
    $('fps-range').value = $('fps-number').value = String(fps);
  }
  $('apply').disabled = working || !state.draftDirty;
  setText($('fact-place'), client.place_id == null ? 'None' : String(client.place_id));
  setText($('fact-uptime'), formatUptime(client.uptime_ms));
  setText($('fact-memory'), formatMemory(client.container_kib));
  setText($('fact-rss'), formatMemory(client.rss_kib));
  setText($('fact-working'), formatMemory(client.working_kib));
  setText($('fact-cpu'), formatCpu(client.cpu_pct));
  $('shutdown').disabled = working;
}

/* ---------- Manual input: ordered queue, always addressed to state.control.id ---------- */

const heldKeys = new Set();
let mouseHeld = false;
let pointer = { x: VIEWPORT.width / 2, y: VIEWPORT.height / 2 };
let inputQueue = [];
let sending = false;
let moveTimer = 0;
let lastMoveAt = 0;
let wheelTotal = 0;

function sendInput(body, label) {
  if (!state.control) return;
  // Slow captures can stall the worker. Only the latest consecutive move matters.
  const tail = inputQueue.at(-1);
  if (body.action === 'move' && tail?.body.action === 'move' && tail.body.id === state.control.id) {
    inputQueue.pop();
  }
  inputQueue.push({ body: { ...body, id: state.control.id }, label });
  drainInput();
}

async function drainInput() {
  if (sending) return;
  sending = true;
  while (inputQueue.length) {
    const { body, label } = inputQueue.shift();
    try {
      await api(body);
      if (label && state.control && state.control.id === body.id) {
        state.lastInput = `${label} sent. Esc releases.`;
        renderInput();
      }
    } catch (error) {
      if (body.action !== 'move') toast(`Input failed: ${errorText(error)}`, 'bad');
    }
  }
  sending = false;
}

const mouseBody = (action, button = 0, wheel = 0) => ({
  op: 'send_mouse', action, x: pointer.x, y: pointer.y, button, wheel,
});
const keyBody = (key, down) => ({ op: 'send_key', evdev_code: KEYS[key].code, down });

function pressKey(key) {
  if (!state.control || heldKeys.has(key)) return;
  heldKeys.add(key);
  sendInput(keyBody(key, true), `${KEYS[key].label} down`);
  renderInput();
}

function releaseKey(key) {
  if (!heldKeys.delete(key)) return;
  sendInput(keyBody(key, false), `${KEYS[key].label} up`);
  renderInput();
}

function cancelMove() {
  clearTimeout(moveTimer);
  moveTimer = 0;
}

function releaseMouse() {
  if (!mouseHeld) return;
  mouseHeld = false;
  $('cursor').dataset.down = 'false';
  sendInput(mouseBody('button-up', 1), `Click ${pointer.x}, ${pointer.y}`);
}

function releaseInputs() {
  cancelMove();
  for (const key of [...heldKeys]) releaseKey(key);
  releaseMouse();
}

function forgetInputs() {
  cancelMove();
  heldKeys.clear();
  mouseHeld = false;
  inputQueue = [];
}

// Leaving the page: bypass the queue, because it will not get to run.
function releaseOnExit() {
  if (!state.control) return;
  const { id } = state.control;
  cancelMove();
  const pending = inputQueue.map((item) => item.body)
    .filter((body) => body.down === false || body.action === 'button-up');
  const held = [...heldKeys].map((key) => ({ ...keyBody(key, false), id }));
  const mouse = mouseHeld ? [{ ...mouseBody('button-up', 1), id }] : [];
  forgetInputs();
  api({ op: 'tune', id, ...SAVER }, { keepalive: true }).catch(() => {});
  for (const body of [...pending, ...held, ...mouse]) api(body, { keepalive: true }).catch(() => {});
  state.control = null;
}

function trackPointer(event) {
  const rect = stage.getBoundingClientRect();
  const scale = (offset, size, max) => Math.round(Math.min(1, Math.max(0, offset / size)) * (max - 1));
  pointer = {
    x: scale(event.clientX - rect.left, rect.width, VIEWPORT.width),
    y: scale(event.clientY - rect.top, rect.height, VIEWPORT.height),
  };
  const cursor = $('cursor');
  cursor.hidden = false;
  cursor.style.left = `${(pointer.x / VIEWPORT.width) * 100}%`;
  cursor.style.top = `${(pointer.y / VIEWPORT.height) * 100}%`;
  cursor.dataset.flipX = String(pointer.x > VIEWPORT.width * 0.8);
  cursor.dataset.flipY = String(pointer.y > VIEWPORT.height * 0.85);
  setText($('cursor-text'), `${pointer.x}, ${pointer.y}`);
}

function queueMove() {
  if (moveTimer) return;
  const wait = Math.max(0, MOVE_INTERVAL_MS - (performance.now() - lastMoveAt));
  moveTimer = setTimeout(() => {
    moveTimer = 0;
    lastMoveAt = performance.now();
    // Under backpressure keep only the newest position.
    const last = inputQueue[inputQueue.length - 1];
    if (last && last.body.action === 'move') inputQueue.pop();
    sendInput(mouseBody('move'));
  }, wait);
}

stage.addEventListener('pointerdown', (event) => {
  if (!state.control || event.button !== 0) return;
  event.preventDefault();
  if (!inputLive()) { // The click that resumes input is not forwarded.
    stage.focus({ preventScroll: true });
    return;
  }
  if (mouseHeld) return;
  stage.setPointerCapture(event.pointerId);
  trackPointer(event);
  cancelMove();
  mouseHeld = true;
  $('cursor').dataset.down = 'true';
  sendInput(mouseBody('button-down', 1), `Press ${pointer.x}, ${pointer.y}`);
});
stage.addEventListener('pointermove', (event) => {
  if (!inputLive()) return;
  trackPointer(event);
  queueMove();
});
stage.addEventListener('pointerup', (event) => {
  if (event.button !== 0 || !mouseHeld) return;
  trackPointer(event);
  cancelMove();
  releaseMouse();
});
stage.addEventListener('pointercancel', releaseMouse);
stage.addEventListener('lostpointercapture', releaseMouse);
stage.addEventListener('pointerleave', () => { if (!mouseHeld) $('cursor').hidden = true; });
stage.addEventListener('contextmenu', (event) => { if (state.control) event.preventDefault(); });
stage.addEventListener('wheel', (event) => {
  if (!inputLive()) return;
  event.preventDefault();
  trackPointer(event);
  wheelTotal += event.deltaY * (event.deltaMode === 1 ? 16 : 1);
  if (Math.abs(wheelTotal) < WHEEL_STEP) return;
  const direction = wheelTotal > 0 ? -1 : 1; // Positive wheel means scroll up.
  wheelTotal = 0;
  sendInput(mouseBody('wheel', 0, direction), `Wheel ${direction > 0 ? 'up' : 'down'}`);
}, { passive: false });

stage.addEventListener('keydown', (event) => {
  if (!inputLive()) return;
  if (event.code === 'Escape') return stopControl();
  if (!Object.hasOwn(KEYS, event.code) || event.ctrlKey || event.metaKey || event.altKey) return;
  event.preventDefault();
  if (!event.repeat) pressKey(event.code);
});
window.addEventListener('keyup', (event) => {
  releaseKey(event.code);
  // macOS drops keyup for letters held together with Command.
  if (event.key === 'Meta') for (const key of [...heldKeys]) releaseKey(key);
});
stage.addEventListener('focus', renderInput);
stage.addEventListener('blur', () => { releaseInputs(); renderInput(); });
window.addEventListener('blur', () => { releaseInputs(); renderInput(); });
window.addEventListener('focus', renderInput);
window.addEventListener('pagehide', releaseOnExit);

for (const button of $('keypad').children) {
  const { key } = button.dataset;
  button.addEventListener('mousedown', (event) => event.preventDefault());
  button.addEventListener('contextmenu', (event) => event.preventDefault());
  button.addEventListener('pointerdown', (event) => {
    if (!state.control || event.button !== 0) return;
    event.preventDefault();
    stage.focus({ preventScroll: true });
    button.setPointerCapture(event.pointerId);
    pressKey(key);
  });
  for (const type of ['pointerup', 'pointercancel', 'lostpointercapture']) {
    button.addEventListener(type, () => releaseKey(key));
  }
}

/* ---------- Controls ---------- */

$('control').addEventListener('click', () => {
  const client = selected();
  if (state.control) stopControl();
  else if (client) takeControl(isRendering(client) && client.fps >= 15 ? { mode: client.mode, fps: client.fps } : MANUAL);
});
$('preset-saver').addEventListener('click', () => applySettings(state.selectedId, SAVER));
$('preset-manual').addEventListener('click', () => takeControl(MANUAL));
$('saver-all').addEventListener('click', saverAll);
$('shutdown').addEventListener('click', shutdownSelected);

$('tune-form').addEventListener('input', (event) => {
  state.draftDirty = true;
  if (event.target === $('fps-range')) $('fps-number').value = $('fps-range').value;
  if (event.target === $('fps-number') && $('fps-number').validity.valid) $('fps-range').value = $('fps-number').value;
  $('apply').disabled = busy.has(state.selectedId);
});
$('tune-form').addEventListener('submit', (event) => {
  event.preventDefault();
  const fps = Number($('fps-number').value);
  const mode = $('tune-form').elements.mode.value;
  if (!Number.isInteger(fps) || fps < 1 || fps > 60 || !mode) return;
  applySettings(state.selectedId, { mode, fps });
});

for (const button of document.querySelectorAll('[data-view-button]')) {
  button.addEventListener('click', () => setView(button.dataset.viewButton));
}
document.querySelector('[data-copy]').addEventListener('click', async () => {
  try {
    await navigator.clipboard.writeText(COMMAND);
    toast('Command copied');
  } catch {
    toast('Copy is blocked here. Select the command instead.', 'bad');
  }
});

document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    stopControl();
    renderInput();
    return;
  }
  refreshList();
  wakeFocusLoop();
  tileStep();
});

refreshList();
tileStep();
