'use strict';

/* Side by side: several clients on screen at once, each steered on its own.
   Every client on a screen keeps rendering, so moving from one to the next is instant.
   Input goes only to state.control, as in Focus. app.js calls the functions assigned to split at the end. */

const WATCH_RETRY_MS = 500;
const OLDER_SERVER_MS = 30;
const WATCH_HEAD = 68; // Client ID and length in front of every picture. Matches server.py.
const PNG_START = 0x89; // Clients started by an older version send PNG.
const DRAG_START_PX = 6;
const COLUMNS = 24; // Widths snap to these, so screens line up. Matches style.css.
const MIN_SPAN = 4;
const ROW_PX = 4; // Matches style.css.
const PANE_GAP_PX = 16;
const PANE_CHROME_PX = 88; // Title, status line and spacing above and below a picture.
const FIT_COLUMNS = [1, 2, 3, 4, 6];
const FIT_MIN_PX = 230;
const FIT_ABOVE_PX = 190; // Top bar and heading
const LAYOUT_KEY = 'easyafk.split.v1';

const paneViews = []; // One per screen, in order. They stay when their client changes.
const pending = new Set(); // Clients to start rendering as soon as they can.
const seenPanes = new Set(); // Screens scrolled into view. The others need no new pictures.
let layout = { all: null, sizes: [], wide: false }; // Widths in columns, or null to fit. sizes has one per screen and wins over all.

const paneIds = () => state.panes.filter(Boolean);
const paneClient = (index) => findClient(state.panes[index]);
const steeredPane = (index) => Boolean(state.control) && state.control.id === state.panes[index];

/** Every screen runs at full speed. When the processor is full, the steered one goes first. */
const paneSettings = (id) => (state.control?.id === id ? MANUAL : BESIDE);

/* ---------- Which client is on which screen ---------- */

/** Replace the clients on screen. The ones that leave go back to Saver. */
function setPanes(panes, sizes = layout.sizes) {
  const before = paneIds();
  // A steered client that moves to another screen is released, so keys never follow it by surprise.
  if (state.control && panes.indexOf(state.control.id) !== state.panes.indexOf(state.control.id)) stopControl();
  state.panes = panes;
  layout = { ...layout, sizes: panes.map((_, index) => sizes[index] ?? null) };
  const now = paneIds();
  for (const id of now) if (!before.includes(id)) pending.add(id);
  for (const id of before) if (!now.includes(id)) pending.delete(id);
  rest(before.filter((id) => !now.includes(id)));
  wakePanes();
  saveLayout();
  render();
}

/** Put a client on a screen. If it is already on one, the two trade places. */
function putClient(id, index) {
  const from = state.panes.indexOf(id);
  if (from === index || !findClient(id)) return;
  setPanes(state.panes.map((item, at) => (at === index ? id : at === from ? state.panes[index] : item)));
}

/** Fill the free screens, then add as many as needed. */
function addClients(ids) {
  const waiting = ids.filter((id) => !state.panes.includes(id) && findClient(id));
  const filled = state.panes.map((id) => id || waiting.shift() || null);
  setPanes([...filled, ...waiting]);
}

/** A click in the list: go to the client's screen, or give it one. */
function placeClient(id) {
  const index = state.panes.indexOf(id);
  if (index >= 0) return claimPane(index);
  addClients([id]);
}

function removePane(index) {
  const keep = (_, at) => at !== index;
  if (state.panes.length > 1) setPanes(state.panes.filter(keep), layout.sizes.filter(keep));
  else setPanes([null]);
}

const spareClients = () => state.clients.filter((client) => canSync(client) && !state.panes.includes(client.id)).map((client) => client.id);

/* The arrangement is remembered by label, because a client gets a new id every time it starts. */

function saveLayout() {
  const names = state.panes.map((id) => findClient(id)?.name || null);
  try {
    localStorage.setItem(LAYOUT_KEY, JSON.stringify({ ...layout, names }));
  } catch {
    // Storage is blocked. The arrangement lasts until the page closes.
  }
}

const validSpan = (value) => (Number.isInteger(value) && value >= MIN_SPAN && value <= COLUMNS ? value : null);

/** Bring back the last arrangement. Accounts that are not running lose their screen. */
function loadLayout() {
  let saved = null;
  try {
    saved = JSON.parse(localStorage.getItem(LAYOUT_KEY));
  } catch {
    // Unreadable. Start with the usual two screens.
  }
  if (!Array.isArray(saved?.names)) return;
  const screens = saved.names.map((name, index) => ({
    name, id: state.clients.find((client) => client.name === name)?.id || null, size: validSpan(saved.sizes?.[index]),
  })).filter((screen, index, all) => (screen.id ? all.findIndex((other) => other.id === screen.id) === index : !screen.name));
  layout = { all: validSpan(saved.all), sizes: screens.map((screen) => screen.size), wide: Boolean(saved.wide) };
  if (screens.length) state.panes = screens.map((screen) => screen.id);
  else layout = { ...layout, sizes: [] };
}

let layoutLoaded = false;

/** Coming from Focus, keep the client that is being watched there. */
function openPanes() {
  if (!layoutLoaded) loadLayout();
  layoutLoaded = true;
  const client = selected();
  if (state.view === 'focus' && isRendering(client) && !paneIds().length) state.panes = state.panes.with(0, client.id);
  for (const id of paneIds()) pending.add(id);
}

/* ---------- Rendering or resting ---------- */

/** Start the clients that wait for it, and let the steered one go first. */
async function wakePanes() {
  watchPanes();
  // Changing the pace of a client whose start is still queued would call off that start. The next list update does it.
  const queuedStart = (id) => waking.has(id) && queued.has(id);
  const ready = paneIds().filter((id) => onPane(id) && canSync(findClient(id)) && !queuedStart(id) && !matches(heading(id), paneSettings(id)));
  const running = ready.filter((id) => isRendering(heading(id)));
  const starting = ready.filter((id) => pending.has(id) && !running.includes(id));
  for (const id of paneIds()) if (canSync(findClient(id))) pending.delete(id);
  const steered = running.filter((id) => id === state.control?.id);
  const others = running.filter((id) => !steered.includes(id));
  // If a change of pace fails, they carry on at the old one.
  if (steered.length) tuneAll(steered, MANUAL);
  if (others.length) tuneAll(others, paneSettings(others[0]));
  if (!starting.length) return;
  rest(await wake(starting, paneSettings(starting[0]))); // Any that left the screen in the meantime.
}

/** The page is hidden or another view is open. Call it before stopControl, which rests the steered client. */
function restPanes() {
  for (const id of paneIds()) if (isRendering(heading(id))) pending.add(id);
  rest(paneIds());
  watchPanes();
}

/** The list of clients changed. */
function updatePanes() {
  const gone = paneIds().filter((id) => !findClient(id));
  for (const id of gone) pending.delete(id);
  if (gone.length) state.panes = state.panes.map((id) => (gone.includes(id) ? null : id));
  if (state.view === 'split' && !document.hidden) wakePanes();
}

let watching = { key: '', leave: new AbortController() }; // The clients whose pictures are arriving

/** Get the pictures of all screens in sight over one connection. The steered one uses the loop of Focus. */
function watchPanes() {
  const open = !document.hidden && state.view === 'split';
  const ids = state.panes.filter((id, index) => open && id && id !== state.control?.id && seenPanes.has(index)
    && findClient(id) && isRendering(findClient(id)));
  const key = ids.join();
  if (key === watching.key) return;
  watching.leave.abort();
  watching = { key, leave: new AbortController() };
  if (ids.length) followPanes(ids, watching);
}

async function followPanes(ids, mine) {
  while (mine === watching) {
    let older = false; // The page is newer than the server until EasyAFK restarts.
    try {
      older = (await receiveFrames(ids, mine)) === 400;
    } catch {
      // The connection ended. Open it again.
    }
    if (older) await askFrames(ids, mine);
    await new Promise((resolve) => setTimeout(resolve, older ? OLDER_SERVER_MS : WATCH_RETRY_MS));
  }
}

/** One picture of each client, two at a time. */
async function askFrames(ids, mine) {
  const left = [...ids];
  const ask = async () => { while (left.length && mine === watching) await fetchFrame(left.shift()); };
  await Promise.all([ask(), ask()]);
}

/** Show pictures as they arrive. Returns the status if the server refuses. */
async function receiveFrames(ids, mine) {
  const response = await fetch('/api', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Tonic': '1' },
    body: JSON.stringify({ op: 'watch', ids }),
    signal: mine.leave.signal,
  });
  if (!response.ok) return response.status;
  const take = byteReader(response.body.getReader());
  while (mine === watching) {
    const head = await take(WATCH_HEAD);
    const id = new TextDecoder().decode(head.subarray(0, 64));
    const image = await take(new DataView(head.buffer).getUint32(64));
    if (mine !== watching) break;
    if (!arrived.size) requestAnimationFrame(showArrived);
    arrived.set(id, image);
  }
  return response.status;
}

const arrived = new Map(); // id -> its newest picture. The ones it replaces before the browser draws are never seen.

function showArrived() {
  const pictures = [...arrived];
  arrived.clear();
  for (const [id, image] of pictures) {
    if (image.length) keepFrame(id, new Blob([image], { type: image[0] === PNG_START ? 'image/png' : 'image/jpeg' }), ++frameOrder);
    else frameErrors.set(id, { message: 'The client did not send one.', at: Date.now() });
    drawFrame(id);
  }
}

/** Returns take(count), which waits for that many bytes. */
function byteReader(reader) {
  let chunks = [];
  let held = 0;
  return async (count) => {
    while (held < count) {
      const { done, value } = await reader.read();
      if (done) throw new Error('The stream ended');
      chunks.push(value);
      held += value.length;
    }
    const bytes = new Uint8Array(count);
    let at = 0;
    while (at < count) {
      const [first, ...later] = chunks;
      const part = first.subarray(0, count - at);
      bytes.set(part, at);
      at += part.length;
      chunks = part.length < first.length ? [first.subarray(part.length), ...later] : later;
    }
    held -= count;
    return bytes;
  };
}

/* ---------- Steering ---------- */

/** Give this screen the mouse and keyboard. Returns false if its client cannot take them yet. */
function claimPane(index) {
  const client = paneClient(index);
  if (!client) return false;
  if (!isRendering(client)) {
    pending.add(client.id);
    wakePanes();
    return false;
  }
  const target = paneViews[index].surface;
  if (!steeredPane(index)) {
    releaseInputs(); // The last screen lets go of its keys first.
    surface.cursor.hidden = true;
    turn += 1;
    surface = target;
    state.control = { id: client.id, ids: [client.id], since: Date.now(), session: turn };
    state.behind = new Set();
    state.lastInput = '';
    state.selectedId = client.id; // Focus opens on the client used last.
    state.draftDirty = false;
    wakePanes(); // This one goes first from now on, and the last one no longer does.
  }
  target.node.focus({ preventScroll: true });
  wakeFocusLoop();
  render();
  return true;
}

// Alt is never sent to a game, so Alt and a number is free for changing screens.
document.addEventListener('keydown', (event) => {
  if (state.view !== 'split' || !event.altKey || event.ctrlKey || event.metaKey || event.repeat
    || document.querySelector('dialog[open]')) return;
  const index = /^Digit[1-9]$/.test(event.code) ? Number(event.code.at(-1)) - 1 : -1;
  if (index < 0 || !paneClient(index)) return;
  event.preventDefault();
  claimPane(index);
});

/* ---------- Dragging ---------- */

/* Follows the pointer itself. After the browser's own drag and drop, Safari loses the next click. */

function paneAt(event) {
  const root = document.elementFromPoint(event.clientX, event.clientY)?.closest('.pane');
  return paneViews.findIndex((view) => view.root === root);
}

function markTarget(index) {
  paneViews.forEach((view, at) => { view.root.dataset.over = String(at === index); });
}

/** Let the user drag a client from this element onto a screen. With touch, tapping the list does the same. */
function makeDraggable(node, clientId) {
  node.addEventListener('dragstart', (event) => event.preventDefault()); // The browser would drag the picture alone.
  node.addEventListener('pointerdown', (event) => {
    const id = clientId();
    if (state.view !== 'split' || !id || event.button !== 0 || event.pointerType === 'touch'
      || event.target.closest('.icon-only, .tile-toggle')) return;
    followDrag(id, event);
  });
}

/** Track one press until it ends. end(event) gets no event if it was called off, with Esc for example. */
function followPointer(move, end) {
  const listeners = new AbortController();
  const on = (type, run) => window.addEventListener(type, run, { capture: true, signal: listeners.signal });
  const finish = (event) => {
    listeners.abort();
    end(event);
  };
  on('pointermove', move);
  on('pointerup', finish);
  on('keydown', (event) => { if (event.key === 'Escape') finish(); });
  on('pointercancel', () => finish());
  on('blur', (event) => { if (event.target === window) finish(); });
}

function followDrag(id, start) {
  let label = null; // Follows the pointer once it has moved far enough to be a drag.
  const inside = (event) => Boolean(document.elementFromPoint(event.clientX, event.clientY)?.closest('#split'));
  followPointer((event) => {
    if (!label) {
      if (Math.hypot(event.clientX - start.clientX, event.clientY - start.clientY) < DRAG_START_PX) return;
      label = element('div', 'drag-label', findClient(id)?.name);
      document.body.append(label);
      document.body.dataset.dragging = 'true';
    }
    event.stopPropagation(); // A game never sees the drag.
    label.style.translate = `${event.clientX + 12}px ${event.clientY + 12}px`;
    markTarget(paneAt(event));
  }, (event) => {
    label?.remove();
    delete document.body.dataset.dragging;
    markTarget(-1);
    if (!label || !event) return;
    event.stopPropagation();
    ignoreNextClick();
    const index = paneAt(event);
    if (index >= 0) putClient(id, index);
    else if (inside(event) && !state.panes.includes(id)) addClients([id]); // Beside the screens
  });
}

/** Letting go over the element where the drag began counts as a click too. */
function ignoreNextClick() {
  const stop = (event) => { event.preventDefault(); event.stopPropagation(); };
  window.addEventListener('click', stop, { capture: true });
  setTimeout(() => window.removeEventListener('click', stop, { capture: true }), 50);
}

/* ---------- Sizes ---------- */

/** The widest equal size at which every screen fits in the window. */
function fitSpan() {
  const width = $('panes').clientWidth;
  const height = window.innerHeight - FIT_ABOVE_PX;
  const roomy = FIT_COLUMNS.filter((columns) => columns === 1 || width / columns >= FIT_MIN_PX);
  const fits = (columns) => Math.ceil(state.panes.length / columns) * ((width / columns - PANE_GAP_PX) * (9 / 16) + PANE_CHROME_PX) <= height;
  return COLUMNS / (roomy.find(fits) || roomy.at(-1));
}

const paneSpan = (index) => layout.sizes[index] || layout.all || fitSpan();

function sizePanes() {
  if (state.view !== 'split') return;
  const fit = fitSpan();
  paneViews.forEach((view, index) => {
    const span = layout.sizes[index] || layout.all || fit;
    view.root.style.gridColumnEnd = `span ${span}`;
    view.grip.setAttribute('aria-valuenow', String(span));
    view.grip.setAttribute('aria-valuetext', `${Math.round((span / COLUMNS) * 100)}% of the width`);
  });
  $('pane-size').value = String(layout.all || fit);
  $('fit-panes').disabled = !layout.all && !layout.sizes.some(Boolean);
}

function setSize(index, span) {
  const next = span && Math.min(COLUMNS, Math.max(MIN_SPAN, Math.round(span)));
  if (next === layout.sizes[index]) return;
  layout = { ...layout, sizes: state.panes.map((_, at) => (at === index ? next : layout.sizes[at] ?? null)) };
  sizePanes();
}

/** Drag the right edge or the corner. The height follows, because the picture keeps its shape. */
function makeResizable(node, index) {
  node.addEventListener('pointerdown', (start) => {
    if (start.button !== 0) return;
    start.preventDefault();
    const before = layout.sizes[index] ?? null;
    const first = paneSpan(index);
    const column = $('panes').clientWidth / COLUMNS;
    const corner = node.dataset.part === 'grip';
    document.body.dataset.sizing = corner ? 'corner' : 'edge';
    followPointer((event) => {
      event.stopPropagation();
      const across = event.clientX - start.clientX;
      const down = corner ? (event.clientY - start.clientY) * (16 / 9) : 0;
      setSize(index, first + (Math.abs(down) > Math.abs(across) ? down : across) / column);
    }, (event) => {
      delete document.body.dataset.sizing;
      if (!event) setSize(index, before);
      event?.stopPropagation();
      saveLayout();
    });
  });
  node.addEventListener('dblclick', () => {
    setSize(index, null);
    saveLayout();
  });
}

function resizeWithKeys(event, index) {
  const step = { ArrowRight: 1, ArrowUp: 1, ArrowLeft: -1, ArrowDown: -1 }[event.key];
  if (!step) return;
  event.preventDefault();
  setSize(index, paneSpan(index) + step);
  saveLayout();
}

// Tall and short screens pack together because each takes as many thin rows as its own height needs.
// The next frame, because changing sizes while the browser reports sizes makes it complain.
const paneHeights = new ResizeObserver(() => requestAnimationFrame(sizeRows));

/** Screens of one width take the same number of rows, so a fraction of a pixel never puts neighbours out of line. */
function sizeRows() {
  const shown = paneViews.filter((view) => view.root.offsetHeight).map(({ root }) => ({ root, width: root.style.gridColumnEnd, height: root.offsetHeight }));
  for (const { root, width } of shown) {
    const height = Math.max(...shown.filter((other) => other.width === width).map((other) => other.height));
    root.style.gridRowEnd = `span ${Math.ceil(height / ROW_PX)}`;
  }
}

new ResizeObserver(() => requestAnimationFrame(sizePanes)).observe($('panes'));
window.addEventListener('resize', sizePanes);

const paneSight = new IntersectionObserver((entries) => {
  for (const entry of entries) {
    const index = paneViews.findIndex((view) => view.root === entry.target);
    if (entry.isIntersecting) seenPanes.add(index);
    else seenPanes.delete(index);
  }
  watchPanes();
});

/* ---------- Drawing ---------- */

function createPane(index) {
  const root = $('pane-template').content.firstElementChild.cloneNode(true);
  const part = (name) => root.querySelector(`[data-part=${name}]`);
  const parts = Object.fromEntries(['head', 'art', 'name', 'state', 'doing', 'clear', 'stage', 'image', 'text', 'empty', 'title', 'hint', 'cursor', 'input', 'rate', 'edge', 'grip']
    .map((name) => [name, part(name)]));
  setText(part('number'), String(index + 1));
  parts.stage.setAttribute('aria-label', `Screen ${index + 1}`);
  parts.clear.addEventListener('click', () => removePane(index));
  parts.grip.setAttribute('aria-label', `Size of screen ${index + 1}`);
  parts.grip.addEventListener('keydown', (event) => resizeWithKeys(event, index));
  makeResizable(parts.edge, index);
  makeResizable(parts.grip, index);
  const view = { root, ...parts, painter: createPainter(parts.image), surface: { node: parts.stage, cursor: parts.cursor } };
  bindSurface(view.surface, () => claimPane(index));
  makeDraggable(parts.head, () => state.panes[index]);
  return view;
}

function renderPanes() {
  while (paneViews.length < state.panes.length) {
    paneViews.push(createPane(paneViews.length));
    const { root } = paneViews.at(-1);
    $('panes').append(root);
    paneHeights.observe(root);
    paneSight.observe(root);
  }
  paneViews.forEach((view, index) => {
    view.root.hidden = index >= state.panes.length;
    if (!view.root.hidden) renderPane(index);
  });
  const spare = spareClients().length;
  $('add-all').hidden = !spare;
  setText($('add-all-label'), `Add all running (${spare})`);
  $('clear-panes').hidden = !paneIds().length;
  document.body.dataset.wide = String(layout.wide);
  setText($('toggle-list'), layout.wide ? 'Show list' : 'Hide list');
  sizePanes();
  watchPanes();
}

/** What to show on a screen without a picture. */
function emptyText(client) {
  if (!client) return ['Drag a running account here', 'Or click one in the list.'];
  if (!canSync(client)) return [clientStatus(client).text, 'The picture appears when it is ready.'];
  if (isRendering(client)) return frameErrors.has(client.id) ? ['No picture', frameErrors.get(client.id).message] : ['Waiting for the picture', ''];
  return wakingUp(client) ? ['Getting ready…', ''] : ['Paused', 'Click to resume.'];
}

const wakingUp = (client) => pending.has(client.id) || heading(client.id).mode === 'cpu-render';

function renderPane(index) {
  const view = paneViews[index];
  const client = paneClient(index);
  const frame = client && frames.get(client.id);
  const rendering = Boolean(client) && isRendering(client);
  const status = client ? clientStatus(client) : { text: 'Empty', tone: '' };
  view.root.dataset.filled = String(Boolean(client));
  view.art.hidden = !client;
  if (client) setArt(view.art, clientPlace(client));
  setText(view.name, client ? client.name : `Screen ${index + 1}`);
  view.name.title = client ? client.name : '';
  setText(view.state, status.text);
  view.state.dataset.tone = status.tone;
  modes.draw(view.doing, client);
  view.clear.hidden = !client && state.panes.length === 1;
  const clearing = client ? `Take ${client.name} off this screen` : 'Remove this screen';
  view.clear.setAttribute('aria-label', clearing);
  view.clear.title = clearing;

  if (frame) view.painter.paint(client.id, frame);
  view.image.hidden = !frame;
  view.image.setAttribute('aria-label', client ? `Latest frame from ${client.name}` : '');
  view.image.dataset.stale = String(!rendering);
  renderTextBox(view.text, rendering && steeredPane(index) ? frame?.blob.textBox : null);
  view.empty.hidden = Boolean(frame) && rendering;
  const [title, hint] = emptyText(client);
  setText(view.title, title);
  setText(view.hint, hint);
  renderPaneInput(index);
}

function renderPaneInput(index) {
  const view = paneViews[index];
  const client = paneClient(index);
  const steered = steeredPane(index);
  const live = steered && inputLive();
  view.stage.dataset.control = steered ? (live ? 'live' : 'paused') : 'off';
  view.input.dataset.live = String(live);
  let text = '';
  if (live) text = state.lastInput || 'Mouse · Keyboard · Esc to release';
  else if (steered) text = 'Paused · Click to resume';
  else if (client && isRendering(client)) text = 'Click to control';
  setText(view.input, text);
  setText(view.rate, live ? view.painter.rate() : '');
}

$('add-pane').addEventListener('click', () => {
  setPanes([...state.panes, null]);
  paneViews[state.panes.length - 1].root.scrollIntoView({ block: 'nearest' });
});
$('add-all').addEventListener('click', () => addClients(spareClients()));
$('clear-panes').addEventListener('click', () => setPanes([null, null], []));
$('pane-size').addEventListener('input', () => {
  layout = { ...layout, all: Number($('pane-size').value), sizes: [] };
  sizePanes();
});
$('pane-size').addEventListener('change', saveLayout);
$('fit-panes').addEventListener('click', () => {
  layout = { ...layout, all: null, sizes: [] };
  sizePanes();
  saveLayout();
});
$('toggle-list').addEventListener('click', () => {
  layout = { ...layout, wide: !layout.wide };
  saveLayout();
  render();
});

Object.assign(split, {
  open: openPanes,
  wake: wakePanes,
  rest: restPanes,
  update: updatePanes,
  place: placeClient,
  settings: paneSettings,
  makeDraggable,
  render: renderPanes,
  renderClient: (client) => { if (state.panes.includes(client.id)) renderPane(state.panes.indexOf(client.id)); },
  renderInput: () => state.panes.forEach((_, index) => { if (paneViews[index]) renderPaneInput(index); }),
});
$('open-split').hidden = false;
