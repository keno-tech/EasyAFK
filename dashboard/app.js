'use strict';

const LIST_INTERVAL_MS = 3000;
const REQUEST_TIMEOUT_MS = 13000; // Longer than the server's own worker timeout.
const CONTROL_FRAME_MS = 1000 / 60;
const FRAME_STREAMS = 2; // While steering, ask for the next frame before the last one arrives. Matches server.py.
const FOCUS_FRAME_MS = 2000;
const TILE_FRAME_MS = 6000;
const TILE_TICK_MS = 1000;
const MOVE_INTERVAL_MS = 16;
const MODE_GRACE_MS = 6000;
const WHEEL_STEP = 40;
const FEATURED_GAMES = 8;
const VIEWPORT = Object.freeze({ width: 1280, height: 720 });
const SAVER = Object.freeze({ mode: 'minimal', fps: 1 });
const MANUAL = Object.freeze({ mode: 'cpu-render', fps: 60, background: false });
const BESIDE = Object.freeze({ ...MANUAL, background: true }); // As fast, but the controlled client goes first.
const FOLLOW = Object.freeze({ mode: 'cpu-render', fps: 15 });
const PREVIEW = Object.freeze({ mode: 'cpu-render', fps: 5 });
const SYNC_FRAME_MS = 1000; // The accounts following along. The one being steered updates much faster.
const COMMAND = './scripts/check-place --dashboard PLACE_ID';

// Browser KeyboardEvent.code -> Linux evdev code.
// Each line is a run of consecutive evdev codes. Ctrl, Alt and Command stay with the browser: Ctrl+W closes the tab.
const KEYS = Object.freeze(Object.fromEntries([
  [2, 'Digit1 Digit2 Digit3 Digit4 Digit5 Digit6 Digit7 Digit8 Digit9 Digit0 Minus Equal Backspace Tab'],
  [16, 'KeyQ KeyW KeyE KeyR KeyT KeyY KeyU KeyI KeyO KeyP BracketLeft BracketRight Enter'],
  [30, 'KeyA KeyS KeyD KeyF KeyG KeyH KeyJ KeyK KeyL Semicolon Quote Backquote ShiftLeft Backslash'],
  [44, 'KeyZ KeyX KeyC KeyV KeyB KeyN KeyM Comma Period Slash ShiftRight'],
  [57, 'Space'],
  [2, 'Numpad1 Numpad2 Numpad3 Numpad4 Numpad5 Numpad6 Numpad7 Numpad8 Numpad9 Numpad0'],
  [28, 'NumpadEnter'],
  [102, 'Home ArrowUp PageUp ArrowLeft ArrowRight End ArrowDown PageDown Insert Delete'],
].flatMap(([first, names]) => names.split(' ').map((name, index) => [
  name, { code: first + index, label: name.replace(/^(Key|Digit|Numpad|Arrow)(?=.)/, '') }]))));
const SHIFT = 1; // Android's names for the keys that change a letter.
const CAPS_LOCK = 0x100000;
const MAX_TEXT = 500; // Characters in one message.

const $ = (id) => document.getElementById(id);
const stage = $('stage');
// A surface is a picture that takes the mouse and keyboard. Focus has one and Side by side has several. One is steered at a time.
const focusSurface = { node: stage, cursor: $('cursor') };
let surface = focusSurface;
// Side by side. split.js fills this in. Without it the other views still work.
const split = { update() {}, makeDraggable() {} };
// What each account is doing in its game. modes.js fills this in.
const modes = { observe() {}, update() {}, draw(tag) { tag.hidden = true; } };
// Keeping an account in a raid. raids.js fills this in.
const raids = { render() {}, note: () => null };
const tileViews = new Map();   // id -> tile elements
const frames = new Map();      // id -> { src, at }
const frameErrors = new Map(); // id -> { message, at }
const framesInFlight = new Map(); // id -> requests on their way
const visibleTiles = new Set();
const busy = new Set();        // ids with a tune or shutdown in progress
const accountViews = new Map(); // account label -> row elements
let launchRequest = null; // Local request until the server acknowledges it.
let signInWaiter = null; // { serial, resolve } while the Roblox sign-in window is open

const state = {
  clients: [],
  loaded: false,
  canLaunch: false,
  nativePrompt: false,
  launch: null,
  canSignIn: false, // The Mac and Windows apps can save Roblox accounts.
  canCheck: false,  // The Mac and Windows apps can open the Roblox app for a security check.
  check: null,      // the check being completed there: { serial, id, state, error }
  accountsProblem: null,
  accounts: [],     // saved Roblox accounts: { id, name, expired }, never sessions
  view: 'overview', // or 'focus', or 'split' for Side by side, which is in split.js
  panes: [null, null], // client id on each screen of Side by side
  filter: 'all',
  sort: 'name',
  picked: new Set(), // saved labels ticked for a bulk game change
  profiles: [],    // validated copy of the shortcuts in browser storage
  selectedId: null,
  control: null,   // { id, ids, since } - ids receive input. The first is id, the one on screen.
  sync: false,     // steer every ticked client together
  syncOff: new Set(), // clients left out of sync
  taking: false,      // control is starting
  troubled: new Set(), // synced clients that failed the last status check
  behind: new Set(),  // synced clients still working through earlier input
  draftDirty: false,
  epoch: 0,        // invalidates list responses that started before a change
  lastInput: '',
};

/* ---------- API ---------- */

async function api(body, options = {}) {
  const response = await fetch('/api', {
    method: 'POST',
    redirect: 'error',
    headers: { 'Content-Type': 'application/json', 'X-Tonic': '1' },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
    ...options,
  });
  if (['frame', 'look'].includes(body.op) && response.ok && response.headers.get('Content-Type')?.startsWith('image/')) {
    const image = await response.blob();
    const box = response.headers.get('X-Text-Box');
    if (box) image.textBox = JSON.parse(decodeURIComponent(box));
    return image;
  }
  const data = await response.json().catch(() => null);
  if (data?.error && data.license) {
    pro.update(data.license);
    if (!['frame', 'look'].includes(body.op)) pro.open();
    throw new Error(pro.needed);
  }
  if (data && data.error) throw new Error(String(data.error));
  if (!response.ok || !data) throw new Error(`Dashboard server returned HTTP ${response.status}`);
  return data;
}

const errorText = (error) => (error.name === 'TimeoutError' ? 'The request timed out' : error.message);

/* ---------- Helpers ---------- */

const findClient = (id) => state.clients.find((client) => client.id === id) || null;
const selected = () => findClient(state.selectedId);
const isRendering = (client) => client.mode === 'cpu-render';
/** Side by side keeps every client on its screens rendering, also the ones that are not steered. */
const onPane = (id) => state.view === 'split' && !document.hidden && state.panes.includes(id);
/** A server from before background was added never reports it, so then it counts as equal. */
const matches = (client, preset) => client.mode === preset.mode && client.fps === preset.fps
  && (client.background === undefined || client.background === Boolean(preset.background));
const inputLive = () => Boolean(state.control) && document.activeElement === surface.node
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

const thaiStates = {
  running: 'กำลังทำงาน', starting: 'กำลังเริ่ม', launching: 'กำลังเปิด', joining: 'กำลังเข้าร่วม',
  in_game: 'อยู่ในเกม', idle: 'ว่าง', ready: 'พร้อม', shutting_down: 'กำลังปิด',
  disconnected: 'ตัดการเชื่อมต่อ', connection_lost: 'ขาดการเชื่อมต่อ', stopped: 'ปิดแล้ว',
};

function formatState(value) {
  if (dashboardLanguage.current === 'th' && Object.hasOwn(thaiStates, value)) return thaiStates[value];
  const text = String(value || 'unknown').replace(/[_-]+/g, ' ');
  return text.charAt(0).toUpperCase() + text.slice(1);
}

function stateTone(value) {
  const text = String(value || '');
  if (/error|crash|fail|exit|stop|dead|shutting|disconnect|unreach|lost/i.test(text)) return 'bad';
  if (/start|join|boot|load|connecting/i.test(text)) return 'wait';
  return /run|game|idle|ready/i.test(text) ? 'good' : '';
}

const STOPPED = {
  security: 'Needs a security check',
  gave_up: 'Could not rejoin',
};

/* The status line for one client: what it is doing, or why it is not in its game. */
function clientStatus(client) {
  const plan = client.rejoin;
  if (!plan) return { text: formatState(client.state), tone: stateTone(client.state) };
  if (plan.phase === 'trying') return { text: tr('Rejoining…', 'กำลังเข้าเกมอีกครั้ง…'), tone: 'wait' };
  if (plan.phase === 'stopped') {
    return { text: STOPPED[plan.reason] || `Ended by Roblox (${plan.code})`, tone: 'bad' };
  }
  const wait = plan.wait_s >= 90 ? `${Math.round(plan.wait_s / 60)} min` : `${plan.wait_s} s`;
  return { text: plan.wait_s ? `Rejoining in ${wait}` : tr('Waiting to rejoin', 'รอเข้าเกมอีกครั้ง'), tone: 'wait' };
}

const needsCheck = (client) => client.rejoin?.reason === 'security';
const canRejoin = (client) => !client.demo && Boolean(client.place_id) && client.rejoin?.phase !== 'trying'
  && (Boolean(client.rejoin) || ['idle', 'disconnected', 'connection_lost'].includes(client.state));

function toast(message, tone = '', action = null) {
  const node = element('div', 'toast', message);
  node.dataset.tone = tone;
  if (action) {
    const button = element('button', 'button', action.label);
    button.type = 'button';
    button.addEventListener('click', () => { node.remove(); action.run(); });
    node.append(button);
  }
  $('toasts').append(node);
  while ($('toasts').children.length > 3) $('toasts').firstChild.remove();
  setTimeout(() => node.remove(), tone === 'bad' || action ? 7000 : 3500);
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
    state.canLaunch = Boolean(data.canLaunch);
    state.nativePrompt = Boolean(data.nativePrompt);
    state.canSignIn = Boolean(data.canSignIn);
    if (epoch === state.epoch) {
      pro.update(data.license);
      state.accounts = Array.isArray(data.accounts) ? data.accounts : [];
      if (data.accountsProblem && data.accountsProblem !== state.accountsProblem) toast(data.accountsProblem, 'bad');
      state.accountsProblem = data.accountsProblem || null;
      const before = state.launch;
      state.launch = data.launch || null;
      if (before?.state === 'pending' && state.launch?.name === before.name) {
        if (state.launch.state === 'cancelled') toast(state.canSignIn ? `${before.name} was not started.` : `${before.name} sign-in cancelled or timed out.`);
        if (state.launch.state === 'failed') toast(`${before.name} could not start. Check Docker, available memory and session validity.`, 'bad');
        if (state.launch.state === 'expired') toast(`Roblox ended the sign-in for ${before.name}. Choose Start to sign in again.`, 'bad');
        if (state.launch.state === 'failed') noteStartFailure();
      } else if (before?.state === 'pending' && !state.launch) startFailures = 0;
      settleCheck(Boolean(data.canCheck), data.check || null);
      acceptClients(data.clients);
      settleSignIn(data.signin);
      startNext();
    }
    setConnection(null);
  } catch (error) {
    setConnection(errorText(error));
  } finally {
    clearTimeout(listTimer);
    listTimer = setTimeout(refreshList, LIST_INTERVAL_MS);
  }
}

/* ---------- Saved Roblox accounts ---------- */

const findLogin = (user) => state.accounts.find((account) => account.id === user) || null;
const hasLogin = (profile) => { const login = findLogin(profile.user); return Boolean(login) && !login.expired; };
const profileUsing = (user, except = '') => state.profiles.find((item) => item.user === user && item.name !== except);

function settleSignIn(signin) {
  if (!signInWaiter) return;
  const waiter = signInWaiter;
  const ours = signin?.serial === waiter.serial;
  if (ours && signin.state === 'pending') return;
  signInWaiter = null;
  waiter.resolve(ours ? signin : { state: 'failed', error: 'The dashboard lost track of this sign-in. If you finished it, choose Add account to find it.' });
}

/** Open Roblox's sign-in window. Returns the saved account, or null if the user closed it. */
async function signIn() {
  if (signInWaiter) throw new Error('Finish or close the open Roblox sign-in window first.');
  const { serial } = await api({ op: 'signin' });
  state.epoch += 1; // A list response from before this request does not know the new window.
  const result = await new Promise((resolve) => {
    signInWaiter = { serial, resolve };
    renderLogin();
  });
  if (result.state === 'failed') throw new Error(result.error);
  return result.state === 'saved' ? result.account : null;
}

/** Make sure a shortcut has a working sign-in. Returns the updated shortcut, or null to stop. */
async function ensureLogin(profile) {
  if (hasLogin(profile)) return profile;
  toast(`Sign in to ${findLogin(profile.user)?.name || profile.name} in the Roblox window.`);
  const account = await signIn();
  if (!account) return null;
  if (profile.user && profile.user !== account.id) {
    throw new Error(`you signed in as ${account.name}, which is a different Roblox account. Edit this account to switch.`);
  }
  const other = profileUsing(account.id, profile.name);
  if (other) throw new Error(`${account.name} is already saved as ${other.name}.`);
  const linked = { ...profile, user: account.id };
  saveProfiles(savedProfiles().map((item) => (item.name === profile.name ? { ...item, user: account.id } : item)));
  return linked;
}

window.addEventListener('focus', () => { if (signInWaiter) refreshList(); });

function setConnection(problem) {
  $('link').dataset.tone = problem ? 'bad' : 'good';
  setText($('link'), problem ? tr('Offline', 'ออฟไลน์') : tr('Connected', 'เชื่อมต่อแล้ว'));
  $('banner').hidden = !problem;
  if (problem) setText($('banner'), `Can't reach the dashboard server: ${problem}. Retrying every 3 seconds.`);
}

function acceptClients(clients) {
  const previous = selected();
  const known = new Set(state.clients.map((client) => client.id));
  state.clients = clients;
  if (previous && !isRendering(previous) && selected() && isRendering(selected())) wakeFocusLoop();
  const firstLoad = !state.loaded;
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
    if (!client) loseLead();
    else if (!isRendering(client) && settled) stopControl();
    if (state.control) {
      const troubled = state.control.ids.filter((id) => id !== state.control.id
        && !(findClient(id) && canSync(findClient(id)) && (isRendering(findClient(id)) || !settled)));
      dropFollowers(troubled.filter((id) => !findClient(id) || state.troubled.has(id)));
      state.troubled = new Set(troubled); // One missed status check is not enough to drop a client.
    }
  }
  state.syncOff = new Set([...state.syncOff].filter((id) => ids.has(id)));
  if (state.control && state.sync) { // A client that arrives now waits to be ticked.
    for (const client of clients) if (!known.has(client.id)) state.syncOff.add(client.id);
  }
  split.update();
  modes.update();
  // Focus needs a client. Later arrivals never pull the user out of the roster.
  if (!clients.length) state.view = 'overview';
  else if (firstLoad) state.view = 'focus';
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

const changing = new Map(); // id -> settings on their way to the client
const queued = new Map(); // id -> { settings, waiters }: the newest change asked for while an earlier one runs

/** The settings a client has, or will have once the changes under way are done. */
const heading = (id) => queued.get(id)?.settings || changing.get(id) || findClient(id);

/** Change several clients at once. Returns the ids that changed. A busy client changes as soon as it can. */
async function tuneAll(ids, settings) {
  const later = ids.filter((id) => busy.has(id));
  const [changed, ...waited] = await Promise.all([
    tuneNow(ids.filter((id) => !busy.has(id)), settings),
    ...later.map((id) => tuneLater(id, settings))]);
  return ids.filter((id) => changed.includes(id) || waited[later.indexOf(id)]);
}

function tuneLater(id, settings) {
  return new Promise((resolve) => {
    const earlier = queued.get(id);
    const same = earlier && matches(earlier.settings, settings);
    if (earlier && !same) for (const waiter of earlier.waiters) waiter(false);
    queued.set(id, { settings, waiters: [...(same ? earlier.waiters : []), resolve] });
  });
}

/** Clients are free again. Make the change that was asked for in the meantime. */
function runQueued(ids) {
  for (const id of ids) {
    const next = queued.get(id);
    if (!next) continue;
    queued.delete(id);
    const client = findClient(id);
    const change = client && client.state !== 'shutting_down' ? tuneNow([id], next.settings) : Promise.resolve([]);
    change.then((changed) => { for (const waiter of next.waiters) waiter(changed.length > 0); });
  }
}

async function tuneNow(ids, { mode, fps, background = false }) {
  if (!ids.length) return [];
  const names = (list) => list.map((id) => findClient(id)?.name || 'Client').join(', ');
  for (const id of ids) {
    busy.add(id);
    changing.set(id, { mode, fps, background });
  }
  render();
  try {
    if (mode === 'minimal') await inputsSent(); // Keys are let go of before a client slows down.
    const { failed } = await api({ op: 'tune', ids, mode, fps, background });
    const changed = ids.filter((id) => !failed.includes(id));
    for (const id of changed) {
      patchClient(id, { mode, fps, background });
      frameErrors.delete(id);
    }
    if (failed.length) toast(`${names(failed)}: could not change settings. Try again.`, 'bad');
    return changed;
  } catch (error) {
    toast(`${names(ids)}: ${errorText(error)}`, 'bad');
    return [];
  } finally {
    for (const id of ids) {
      busy.delete(id);
      changing.delete(id);
    }
    runQueued(ids);
    render();
    if (ids.includes(state.selectedId)) wakeFocusLoop();
  }
}

const tune = async (id, settings) => (await tuneAll([id], settings)).length > 0;

async function applySettings(id, settings) {
  if (settings.mode === 'minimal' && state.control) {
    if (state.control.id === id) stopControl({ save: false });
    else if (state.control.ids.includes(id)) {
      setSynced(id, false);
      return true;
    }
  }
  const ok = await tune(id, settings);
  if (ok && id === state.selectedId) state.draftDirty = false;
  render();
  return ok;
}

let turn = 0; // Goes up whenever control starts or stops, so late replies know they are out of date.

async function takeControl(settings) {
  if (pro.locked) return pro.open();
  const id = state.selectedId;
  const client = selected();
  if (!client || state.taking) return;
  if (state.control && state.control.id !== id) stopControl();
  if (state.control) {
    if (matches(heading(id), settings) || await applySettings(id, settings)) stage.focus({ preventScroll: true });
    return;
  }
  // Everyone switches at the same time, so nobody misses the first input.
  const session = ++turn;
  state.taking = true;
  const [ok, ready] = await Promise.all([
    matches(heading(id), settings) || wake([id], settings).then((woken) => woken.length > 0),
    wakeFollowers(syncTargets())]);
  state.taking = false;
  const current = ok && session === turn && state.selectedId === id && state.view === 'focus' && findClient(id) && !document.hidden;
  if (!current) {
    rest([id, ...ready]);
    return render();
  }
  // The switch may have been turned off, or a box unticked, while they were waking up.
  const wanted = state.sync ? ready.filter((item) => findClient(item) && !state.syncOff.has(item)) : [];
  rest(ready.filter((item) => !wanted.includes(item)));
  state.draftDirty = false;
  surface = focusSurface;
  state.control = { id, ids: [id, ...wanted], since: Date.now(), session };
  state.behind = new Set();
  state.lastInput = '';
  stage.focus({ preventScroll: true });
  wakeFocusLoop();
  wakeSyncLoop();
  render();
}

function stopControl({ gone = false, save = true, saveOthers = true } = {}) {
  turn += 1; // Also calls off control that is still starting.
  if (!state.control) return;
  const { id, ids } = state.control;
  if (gone) forgetInputs();
  else releaseInputs();
  state.control = null;
  state.lastInput = '';
  surface.cursor.hidden = true;
  render();
  rest(ids.filter((item) => (item === id ? save && !gone : saveOthers)));
}

/* ---------- Synced controls ---------- */

const canSync = (client) => Boolean(client.mode) && client.rejoin?.phase !== 'trying' && !['starting', 'shutting_down', 'connection_lost'].includes(client.state);
const isSynced = (id) => Boolean(state.control) && state.control.ids.length > 1 && state.control.ids.includes(id);
const syncTargets = () => (state.sync ? state.clients
  .filter((client) => client.id !== state.selectedId && canSync(client) && !state.syncOff.has(client.id))
  .map((client) => client.id) : []);

/** Only the client on screen runs at full speed. Without a graphics card, drawing at 15 FPS takes several processor cores. */
function followSettings(count) {
  if (count <= 4) return FOLLOW;
  return { mode: 'cpu-render', fps: count <= 8 ? 8 : 5 };
}

const waking = new Map(); // id -> the newest request to start it rendering

/** Start rendering on clients that will be controlled. Returns the ones that are ready. */
async function wake(ids, settings) {
  const request = {};
  for (const id of ids) waking.set(id, request);
  const ready = await tuneAll(ids, settings);
  const mine = ids.filter((id) => waking.get(id) === request); // A newer request owns the rest.
  for (const id of mine) waking.delete(id);
  // After a timeout the client may have changed anyway, so it goes back to Saver.
  rest(mine.filter((id) => !ready.includes(id)), true);
  return ready.filter((id) => mine.includes(id));
}

async function wakeFollowers(ids, following = []) {
  if (!ids.length) return [];
  const settings = followSettings(1 + following.length + ids.length);
  const slower = following.filter((id) => heading(id)?.fps > settings.fps);
  if (slower.length) tuneAll(slower, settings);
  return wake(ids, settings);
}

/** Return clients to Saver, except any that are controlled, about to be, or on a screen of Side by side. */
function rest(ids, unsure = false) {
  const resting = ids.filter((id) => findClient(id) && !waking.has(id) && !state.control?.ids.includes(id)
    && (unsure || (!onPane(id) && isRendering(heading(id)))));
  if (resting.length) tuneAll(resting, SAVER);
}

function setMembers(ids) {
  releaseInputs(); // Nobody joins or leaves with a key held down.
  state.control = { ...state.control, ids, since: Date.now() };
  state.behind = new Set([...state.behind].filter((id) => ids.includes(id)));
}

async function addFollowers(ids) {
  const { id: leader, ids: members, session } = state.control;
  const joining = ids.filter((id) => !members.includes(id));
  const ready = await wakeFollowers(joining, members.filter((id) => id !== leader));
  // Control may have ended, or the box been unticked, in the meantime.
  const wanted = ready.filter((id) => state.control?.session === session && state.sync
    && findClient(id) && !state.syncOff.has(id) && !state.control.ids.includes(id));
  if (wanted.length) setMembers([...state.control.ids, ...wanted]);
  rest(ready);
  wakeSyncLoop();
  if (wanted.length) stage.focus({ preventScroll: true });
  render();
}

function removeFollowers(ids) {
  setMembers(state.control.ids.filter((id) => !ids.includes(id)));
  rest(ids);
  stage.focus({ preventScroll: true });
  render();
}

/** Followers that stopped by themselves. */
function dropFollowers(ids) {
  if (!ids.length) return;
  for (const id of ids) state.syncOff.add(id);
  const names = ids.map((id) => findClient(id)?.name).filter(Boolean);
  removeFollowers(ids);
  toast(names.length ? `${names.join(', ')} left sync` : 'A synced client closed', 'bad');
}

/** The client on screen closed. Carry on from the next synced one. */
function loseLead() {
  const next = state.control.ids.find((id) => id !== state.control.id && findClient(id));
  if (!next) return stopControl({ gone: true });
  toast('The client you were steering closed. You now steer another synced one.', 'bad');
  state.control = { ...state.control, ids: state.control.ids.filter((id) => id !== state.control.id) };
  lead(next); // Also lets go of held keys on the clients that are left.
}

/** Steer from another synced client. Everyone stays in sync. */
function lead(id) {
  releaseInputs();
  state.selectedId = id;
  state.draftDirty = false;
  const others = state.control.ids.filter((item) => item !== id);
  state.control = { ...state.control, id, ids: [id, ...others], since: Date.now() };
  // The one on screen runs smoothly. The one it replaces drops to the pace of the rest.
  const pace = followSettings(1 + others.length);
  const faster = others.filter((item) => heading(item)?.fps > pace.fps);
  if (!matches(heading(id), MANUAL)) tuneAll([id], MANUAL);
  if (faster.length) tuneAll(faster, pace);
  stage.focus({ preventScroll: true });
  wakeFocusLoop();
}

function setSync(on) {
  state.sync = on;
  if (!on) {
    if (state.control) removeFollowers(state.control.ids.filter((id) => id !== state.control.id));
  } else if (state.control) addFollowers(syncTargets());
  else toggleControl();
  wakeSyncLoop();
  render();
}

function setSynced(id, on) {
  if (on) state.syncOff.delete(id);
  else state.syncOff.add(id);
  if (state.control && state.sync) {
    if (!on) {
      if (state.control.ids.includes(id)) removeFollowers([id]);
    } else if (!state.control.ids.includes(id)) addFollowers([id]);
  }
  render();
}

async function saverAll() {
  stopControl({ save: false, saveOthers: false });
  const targets = state.clients.filter((client) => !matches(heading(client.id), SAVER));
  if (!targets.length) return toast('Every client is already in Saver');
  const changed = await tuneAll(targets.map((client) => client.id), SAVER);
  if (changed.includes(state.selectedId)) state.draftDirty = false;
  const saved = changed.length;
  toast(`${saved} of ${targets.length} clients switched to Saver`, saved === targets.length ? '' : 'bad');
  render();
}

async function confirmAction({ title, text, accept, cancel, danger = false }) {
  const dialog = $('confirm');
  setText($('confirm-title'), title);
  setText($('confirm-text'), text);
  setText($('confirm-accept'), accept);
  setText($('confirm-cancel'), cancel);
  $('confirm-accept').className = `button ${danger ? 'danger' : 'primary'}`;
  dialog.returnValue = 'cancel';
  dialog.showModal();
  await new Promise((resolve) => dialog.addEventListener('close', resolve, { once: true }));
  return dialog.returnValue === 'accept';
}

async function shutdownSelected() {
  const client = selected();
  if (!client) return;
  const confirmed = await confirmAction({
    title: tr('Shut down client?', 'ปิดไคลเอนต์หรือไม่'), text: tr(`${client.name} will disconnect and stop.`, `ระบบจะตัดการเชื่อมต่อและปิด ${client.name}`),
    accept: tr('Shut down', 'ปิดไคลเอนต์'), cancel: tr('Keep running', 'เปิดต่อ'), danger: true,
  });
  if (!confirmed || busy.has(client.id)) return;
  if (await shutDown(client)) toast(tr(`${client.name} is shutting down`, `กำลังปิด ${client.name}`));
}

async function shutDown(client) {
  if (state.control && state.control.id === client.id) stopControl({ save: false });
  busy.add(client.id);
  render();
  try {
    await api({ op: 'shutdown', id: client.id });
    patchClient(client.id, { state: 'shutting_down' });
    return true;
  } catch (error) {
    toast(`${client.name}: ${errorText(error)}`, 'bad');
    return false;
  } finally {
    busy.delete(client.id);
    runQueued([client.id]);
    render();
  }
}

const canShutDown = (client) => client.state !== 'shutting_down' && !busy.has(client.id);

async function shutdownAll() {
  const names = state.clients.filter(canShutDown).map((client) => client.name).join(', ');
  const confirmed = await confirmAction({
    title: tr('Shut down all clients?', 'ปิดไคลเอนต์ทั้งหมดหรือไม่'), text: tr(`${names} will disconnect and stop.`, `ระบบจะตัดการเชื่อมต่อและปิด ${names}`),
    accept: tr('Shut down all', 'ปิดทั้งหมด'), cancel: tr('Keep running', 'เปิดต่อ'), danger: true,
  });
  if (!confirmed) return;
  startQueue = [];
  stopControl({ save: false, saveOthers: false });
  const targets = state.clients.filter(canShutDown);
  const done = (await Promise.all(targets.map(shutDown))).filter(Boolean).length;
  const late = state.launch?.state === 'pending' ? ` ${state.launch.name} is still starting and will appear when it is ready.` : '';
  toast(`Shutting down ${done} of ${targets.length} clients.${late}`, done === targets.length ? '' : 'bad');
}

/* Start all: one account after another, because each join needs the computer to itself. */

let startQueue = []; // Names still waiting for their turn.
let startFailures = 0;

/** Saved accounts that can start without asking for anything. */
const startable = () => (state.canLaunch && state.nativePrompt ? state.profiles.filter((profile) => !isRunning(profile.name)
  && (!state.canSignIn || hasLogin(profile))
  && !(state.launch?.state === 'pending' && sameName(state.launch.name, profile.name))) : []);

function startAll() {
  if (pro.locked) return pro.open();
  if (startQueue.length) {
    startQueue = [];
    toast('The remaining accounts will not start.');
    return render();
  }
  const ready = sortProfiles(startable());
  const skipped = state.profiles.filter((profile) => !isRunning(profile.name) && state.canSignIn && !hasLogin(profile)).length;
  startQueue = ready.map((profile) => profile.name);
  startFailures = 0;
  toast(`Starting ${ready.length} account${ready.length === 1 ? '' : 's, one at a time. Keep this page open'}.${skipped ? ` Sign-in needed for ${skipped} more.` : ''}`);
  startNext();
  render();
}

function startNext() {
  if (!startQueue.length || launchRequest || state.launch?.state === 'pending') return;
  const [name, ...rest] = startQueue;
  startQueue = rest;
  if (startable().some((profile) => profile.name === name)) launchProfile(name, { quiet: true });
  else startNext();
}

/** A start failed. One bad account is skipped, but two in a row means the computer is full. */
function noteStartFailure() {
  startFailures += 1;
  if (startFailures < 2 || !startQueue.length) return;
  toast(`Stopped starting accounts after two failures in a row. ${startQueue.length} did not start.`, 'bad');
  startQueue = [];
}

function selectClient(id) {
  if (state.view === 'split') return split.place(id);
  if (id !== state.selectedId && isSynced(id)) lead(id);
  else if (id !== state.selectedId) {
    stopControl();
    state.selectedId = id;
    state.draftDirty = false;
  }
  setView('focus');
  if (window.matchMedia('(max-width: 1080px)').matches) stage.scrollIntoView({ block: 'center' });
}

function setView(view) {
  if (view === 'split' && pro.locked) return pro.open();
  if ((view !== 'overview' && !selected()) || (view === 'split' && state.view === 'split')) return;
  if (view === 'split') split.open();
  const leaving = state.view === 'split';
  state.view = view; // First, so a client taken from Focus to Side by side is not sent to Saver and back.
  if (leaving) split.rest();
  if (view !== 'focus' || leaving) stopControl();
  if (view === 'split') split.wake();
  wakeFocusLoop();
  render();
}

/* ---------- Previews: focused client on its own loop, tiles one at a time ---------- */

let frameOrder = 0;

async function fetchFrame(id, streams = 1) {
  if (pro.locked) return;
  const waiting = framesInFlight.get(id) || 0;
  if (waiting >= streams) return;
  framesInFlight.set(id, waiting + 1);
  const order = ++frameOrder;
  try {
    const data = await api({ op: 'frame', id });
    if (!(data instanceof Blob) || !data.size) throw new Error('No frame returned');
    keepFrame(id, data, order);
  } catch (error) {
    frameErrors.set(id, { message: errorText(error), at: Date.now() });
  } finally {
    const left = framesInFlight.get(id) - 1;
    if (left) framesInFlight.set(id, left);
    else framesInFlight.delete(id);
    drawFrame(id);
  }
}

function keepFrame(id, blob, order) {
  if (!findClient(id) || order < frames.get(id)?.order) return; // A newer one overtook it.
  if (frames.has(id)) URL.revokeObjectURL(frames.get(id).src);
  frames.set(id, { src: URL.createObjectURL(blob), blob, order, at: Date.now() });
  frameErrors.delete(id);
  modes.observe(id, blob);
}

function drawFrame(id) {
  const client = findClient(id);
  if (!client) return;
  renderTile(client);
  if (state.view === 'split') split.renderClient(client);
  else if (id === state.selectedId) renderStage(client);
  else renderFollower(client);
}

/**
 * Draws frames on a canvas. They are decoded off the main thread, so a fast view never blocks input. One at a time:
 * if the browser cannot keep up, frames are left out instead of piling up and arriving late.
 */
function createPainter(canvas) {
  const blank = (id) => ({ id, asked: 0, next: null, decoding: false, times: [] }); // asked is the order of the newest frame
  let picture = blank(null);
  let rate = { at: 0, text: '' };
  return {
    async paint(id, frame) {
      if (picture.id !== id) picture = blank(id);
      const mine = picture;
      if (frame.order <= mine.asked) return;
      mine.asked = frame.order;
      mine.next = frame;
      if (mine.decoding) return;
      mine.decoding = true;
      while (mine === picture && mine.next) {
        const { blob } = mine.next;
        mine.next = null;
        try {
          const bitmap = await createImageBitmap(blob);
          if (mine !== picture) return bitmap.close();
          // The drawing itself never changes the canvas's own shape.
          if (canvas.width !== bitmap.width) canvas.width = bitmap.width;
          if (canvas.height !== bitmap.height) canvas.height = bitmap.height;
          canvas.getContext('bitmaprenderer').transferFromImageBitmap(bitmap);
          const now = performance.now();
          mine.times = [...mine.times.filter((at) => now - at < 1000), now];
        } catch {
          // A damaged frame. The next one replaces it.
        }
      }
      mine.decoding = false;
    },
    /** Frames shown per second. Changes once a second, so it stays readable. */
    rate() {
      const now = performance.now();
      if (now - rate.at >= 1000) rate = { at: now, text: `${picture.times.filter((at) => now - at < 1000).length} FPS on screen` };
      return rate.text;
    },
  };
}

const stagePainter = createPainter($('stage-image'));

const focusTimers = [];
let focusRun = 0;

function wakeFocusLoop() {
  focusRun += 1;
  for (let stream = 0; stream < FRAME_STREAMS; stream += 1) {
    clearTimeout(focusTimers[stream]);
    focusTimers[stream] = setTimeout(focusStep, stream * CONTROL_FRAME_MS, focusRun, stream);
  }
}

async function focusStep(run, stream) {
  const client = selected();
  const shown = state.view === 'focus' || onPane(state.selectedId);
  if (document.hidden || !shown || !client || !isRendering(client)) return;
  const steering = () => state.control && !frameErrors.has(client.id);
  // Clients started by an older version send PNG, one at a time.
  const streams = () => (frames.get(client.id)?.blob.type === 'image/jpeg' ? FRAME_STREAMS : 1);
  const started = performance.now();
  const needed = !stream || (steering() && stream < streams());
  if (needed) await fetchFrame(client.id, streams());
  if (run !== focusRun) return;
  let interval = FOCUS_FRAME_MS;
  if (steering()) interval = needed ? Math.max(CONTROL_FRAME_MS, 1000 / client.fps) * streams() : 250;
  // Leave a gap so a slow capture never runs back to back.
  const delay = Math.max(1, interval - (performance.now() - started));
  focusTimers[stream] = setTimeout(focusStep, delay, run, stream);
}

let syncTimer = 0;

function wakeSyncLoop() {
  clearTimeout(syncTimer);
  syncTimer = setTimeout(syncStep, 0);
}

/** Refresh the clients following along, one at a time, so steering stays smooth. */
async function syncStep() {
  clearTimeout(syncTimer);
  if (document.hidden || !state.control || state.control.ids.length < 2) return;
  const now = Date.now();
  const [next] = state.control.ids
    .filter((id) => id !== state.control.id && findClient(id) && isRendering(findClient(id)) && now - lastAttempt(id) >= SYNC_FRAME_MS)
    .sort((a, b) => lastAttempt(a) - lastAttempt(b));
  if (next) await fetchFrame(next);
  clearTimeout(syncTimer);
  syncTimer = setTimeout(syncStep, next ? 30 : 150);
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
      && !(state.view === 'focus' && client.id === state.selectedId) && !isSynced(client.id) && !onPane(client.id)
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

/** Accounts Roblox wants a security check for. They stay open, so nothing has to be started again. */
function renderChecks() {
  const waiting = state.clients.filter(needsCheck);
  $('checks').hidden = !waiting.length;
  if (!waiting.length) return;
  const one = waiting.length === 1;
  setText($('checks-title'), one ? `${waiting[0].name} needs a Roblox security check.` : `${waiting.length} accounts need a Roblox security check.`);
  setText($('checks-text'), checkAdvice(waiting));
  const list = $('checks-list');
  const shown = new Map([...list.children].map((button) => [button.dataset.key, button]));
  const wanted = waiting.flatMap((client) => [
    ...(canOpenRoblox(client) ? [{ key: `open ${client.id}`, text: `Open Roblox: ${client.name}`, run: () => openRoblox(client.id) }] : []),
    { key: `join ${client.id}`, text: `Join again: ${client.name}`, run: () => rejoinClient(client.id) },
  ].map((item) => ({ ...item, off: busy.has(client.id) })));
  wanted.forEach(({ key, text, run, off }, index) => {
    const button = shown.get(key) || element('button', key.startsWith('open') ? 'button primary' : 'button');
    if (!shown.has(key)) {
      button.type = 'button';
      button.dataset.key = key;
      button.addEventListener('click', run);
    }
    shown.delete(key);
    setText(button, text);
    button.disabled = off;
    if (list.children[index] !== button) list.insertBefore(button, list.children[index] || null);
  });
  for (const button of shown.values()) button.remove();
}

/** Whether Roblox's own page can open already signed in as this account. */
function canOpenRoblox(client) {
  const profile = profileFor(client);
  return state.canCheck && Boolean(profile) && hasLogin(profile);
}

function checkAdvice(waiting) {
  const current = waiting.find((client) => client.id === state.check?.id);
  if (current && state.check.state === 'window') return `Press Play in the Roblox window for ${current.name}.`;
  if (current && state.check.state === 'app') {
    return `Complete the check in the Roblox app. ${current.name} joins here by itself once it is in the game there.`;
  }
  const one = waiting.length === 1;
  if (waiting.some(canOpenRoblox)) return 'Open Roblox, press Play and complete the check in the Roblox app. The account then joins here by itself.';
  return `Join a game with ${one ? 'it' : 'each one'} in the Roblox app and complete the check. Then join again here.`;
}

/** Take in how the check in the Roblox app is going, and say how it ended. */
function settleCheck(canCheck, check) {
  const before = state.check;
  state.canCheck = canCheck;
  state.check = check;
  if (!before || before.serial !== check?.serial || before.state === check.state) return;
  const name = findClient(check.id)?.name || 'The account';
  if (check.state === 'passed') toast(`${name} got into the game in the Roblox app. Joining here now.`);
  if (check.state === 'failed') toast(`${name}: ${check.error}`, 'bad');
  if (check.state === 'expired') toast(`Roblox ended the sign-in for ${name}. Shut it down and start it to sign in again.`, 'bad');
}

async function openRoblox(id) {
  const client = findClient(id);
  const profile = client && profileFor(client);
  if (!profile || busy.has(id)) return;
  busy.add(id);
  render();
  try {
    const { serial } = await api({ op: 'check', id, user: profile.user });
    state.check = { serial, id, state: 'window' };
  } catch (error) {
    toast(`${client.name}: ${errorText(error)}`, 'bad');
  } finally {
    busy.delete(id);
    runQueued([id]);
    render();
  }
}

function render() {
  const { clients } = state;
  const client = selected();
  document.body.dataset.view = state.view;
  $('focus').hidden = state.view !== 'focus' || !client;
  $('split').hidden = state.view !== 'split';
  $('accounts').hidden = $('popular').hidden = !state.canLaunch;
  setText($('total-clients'), state.loaded ? String(clients.length) : '–');
  setText($('total-rendering'), state.loaded ? String(clients.filter(isRendering).length) : '–');
  setText($('total-memory'), state.loaded
    ? formatMemory(clients.reduce((sum, item) => sum + (item.container_kib ?? item.rss_kib ?? 0), 0)) : '–');
  $('saver-all').disabled = !clients.length || busy.size > 0;
  for (const button of document.querySelectorAll('[data-view-button]')) {
    button.setAttribute('aria-pressed', String(button.dataset.viewButton === state.view));
    if (button.dataset.viewButton !== 'overview') {
      button.disabled = !client;
      button.title = client ? '' : tr('Start a client to use this view', 'เริ่มเกมเพื่อใช้มุมมองนี้');
    }
  }
  renderChecks();
  renderTiles();
  renderSync();
  renderRoster();
  if ($('profiles').open) renderLogin();
  if (state.view === 'split') split.render();
  else if (client) {
    renderStage(client);
    renderPanels(client);
  }
}

/* ---------- Roster: running clients, then saved accounts that are not running ---------- */

const sameName = (a, b) => a.toLowerCase() === b.toLowerCase();
const compareNames = (a, b) => a.name.localeCompare(b.name, undefined, { numeric: true, sensitivity: 'base' });
const profileFor = (client) => (state.canLaunch && !client.demo
  && state.profiles.find((profile) => sameName(profile.name, client.name))) || null;
const isRunning = (name) => state.clients.some((client) => !client.demo && sameName(client.name, name));
const gameName = (place) => byPlace.get(place)?.name || tr('Custom game', 'เกมที่กำหนดเอง');

function clientPlace(client) {
  if (client.place_id != null) return String(client.place_id);
  return profileFor(client)?.place || '';
}

function setArt(slot, place) {
  if (slot.firstChild && slot.dataset.place === place) return;
  slot.dataset.place = place;
  slot.replaceChildren(cover(byPlace.get(place)));
}

function matchesSearch(name, place, query) {
  if (!query) return true;
  if (name.toLowerCase().includes(query) || place.includes(query)) return true;
  const game = byPlace.get(place);
  const plain = normalizeGame(query);
  return Boolean(game) && (game.name.toLowerCase().includes(query)
    || Boolean(plain && normalizeGame(game.name).includes(plain)));
}

function sortProfiles(profiles) {
  if (state.sort === 'recent') return profiles; // Storage keeps the latest save first.
  const byGame = (a, b) => gameName(a.place).localeCompare(gameName(b.place)) || compareNames(a, b);
  return [...profiles].sort(state.sort === 'game' ? byGame : compareNames);
}

function renderRoster() {
  const query = $('search').value.trim().toLowerCase();
  const stopped = state.canLaunch ? state.profiles.filter((profile) => !isRunning(profile.name)) : [];
  let running = 0;
  for (const client of state.clients) {
    const show = state.filter !== 'stopped' && matchesSearch(client.name, clientPlace(client), query);
    tileViews.get(client.id).root.hidden = !show;
    if (show) running += 1;
  }
  const saved = state.filter === 'running' ? []
    : sortProfiles(stopped.filter((profile) => matchesSearch(profile.name, profile.place, query)));

  $('roster-loading').hidden = state.loaded;
  $('running-section').hidden = running === 0;
  $('saved-section').hidden = saved.length === 0;
  setText($('count-all'), state.loaded ? String(state.clients.length + stopped.length) : '');
  setText($('count-running'), state.loaded ? String(state.clients.length) : '');
  setText($('count-stopped'), state.loaded ? String(stopped.length) : '');
  for (const button of document.querySelectorAll('[data-filter]')) {
    button.setAttribute('aria-pressed', String(button.dataset.filter === state.filter));
  }
  const names = new Set(stopped.map((profile) => profile.name));
  if (state.loaded) state.picked = new Set([...state.picked].filter((name) => names.has(name)));
  renderAccounts(saved);
  renderSelection(saved);
  renderAllButtons();
  renderRosterEmpty(state.loaded && !running && !saved.length, query);
}

function renderAllButtons() {
  const overview = state.view === 'overview';
  const ready = startable().length;
  const up = state.clients.filter((client) => client.state !== 'shutting_down').length;
  $('start-all').hidden = !overview || (!ready && !startQueue.length);
  $('start-all').classList.toggle('primary', !startQueue.length);
  $('start-all-icon').setAttribute('href', startQueue.length ? '#i-close' : '#i-play');
  setText($('start-all-label'), startQueue.length ? `Stop starting (${startQueue.length} left)` : tr(`Start all (${ready})`, `เริ่มทั้งหมด (${ready})`));
  $('shutdown-all').hidden = !overview || !up;
  $('shutdown-all').disabled = !state.clients.some(canShutDown);
  setText($('shutdown-all-label'), tr(`Shut down all (${up})`, `ปิดทั้งหมด (${up})`));
}

function renderSelection(listed) {
  const total = state.picked.size;
  const shown = listed.filter((profile) => state.picked.has(profile.name)).length;
  $('pick-all').checked = shown > 0 && shown === listed.length;
  $('pick-all').indeterminate = shown > 0 && shown < listed.length;
  $('bulk-bar').hidden = total === 0;
  setText($('bulk-count'), tr(
    `${total} selected${total > shown ? `, ${total - shown} not shown` : ''}`,
    `เลือก ${total} บัญชี${total > shown ? ` (ซ่อนอยู่ ${total - shown})` : ''}`));
}

function pickAccounts(names, picked) {
  const rest = [...state.picked].filter((name) => !names.includes(name));
  state.picked = new Set(picked ? [...rest, ...names] : rest);
  renderRoster();
}

function renderRosterEmpty(show, query) {
  $('roster-empty').hidden = !show;
  if (!show) return;
  let title = tr('No clients yet', 'ยังไม่มีไคลเอนต์');
  let text = tr('Use the launch command to start one. It will appear here automatically.', 'ใช้คำสั่งเปิดเกม แล้วไคลเอนต์จะปรากฏที่นี่');
  let action = '';
  if (query) {
    [title, text, action] = [tr('No matches', 'ไม่พบผลลัพธ์'), tr('Try another account, game or Place ID.', 'ลองค้นหาบัญชี เกม หรือ Place ID อื่น'), tr('Clear search', 'ล้างการค้นหา')];
  } else if (state.filter !== 'all') {
    title = state.filter === 'running' ? tr('Nothing is running', 'ยังไม่มีเกมที่เปิดอยู่') : tr('No other saved accounts', 'ไม่มีบัญชีอื่นที่บันทึกไว้');
    text = state.filter === 'running' ? tr('Started clients appear here automatically.', 'เมื่อเปิดเกมแล้วจะแสดงที่นี่โดยอัตโนมัติ') : tr('Every saved account is already running.', 'เปิดเกมทุกบัญชีแล้ว');
    if (state.filter === 'stopped' && (!state.canLaunch || !state.profiles.length)) text = tr('There are no saved accounts to start.', 'ยังไม่มีบัญชีที่บันทึกไว้');
    action = tr('Show all', 'แสดงทั้งหมด');
  } else if (state.canLaunch) {
    [title, text, action] = [tr('Save your first account', 'บันทึกบัญชีแรกของคุณ'), state.canSignIn
      ? tr('Sign in with Roblox and pick a game. After that, Start is all you need.', 'เข้าสู่ระบบด้วย Roblox แล้วเลือกเกม ครั้งถัดไปเพียงกดเริ่ม')
      : tr('Give it a label and a game, then start it from this list whenever you need it.', 'ตั้งชื่อบัญชีและเลือกเกม จากนั้นเริ่มเกมได้จากรายการนี้'), tr('Add account', 'เพิ่มบัญชี')];
  }
  setText($('roster-empty-title'), title);
  setText($('roster-empty-text'), text);
  setText($('roster-empty-action'), action);
  $('roster-empty-action').hidden = !action;
}

function resetFilters() {
  $('search').value = '';
  state.filter = 'all';
  render();
}

function labelAccountRow({ check, edit, start }, name) {
  check.setAttribute('aria-label', tr(`Select ${name}`, `เลือก ${name}`));
  edit.title = tr('Edit account', 'แก้ไขบัญชี');
  edit.setAttribute('aria-label', tr(`Edit ${name}`, `แก้ไข ${name}`));
  start.setAttribute('aria-label', tr(`Start ${name}`, `เริ่ม ${name}`));
}

function createAccountRow(name) {
  const root = element('li', 'account');
  const pick = element('label', 'pick');
  const check = element('input');
  check.type = 'checkbox';
  check.addEventListener('change', () => pickAccounts([name], check.checked));
  pick.append(check);
  const art = element('span', 'art');
  const label = element('span', 'account-name', name);
  const game = element('span', 'account-game');
  const place = element('span', 'account-place');
  const status = element('span', 'account-status state');
  const actions = element('span', 'account-actions');
  const edit = element('button', 'button icon-only quiet');
  edit.type = 'button';
  edit.append(svgUse('#i-edit', 'icon'));
  edit.addEventListener('click', () => editProfile(name));
  const start = element('button', 'button start');
  start.type = 'button';
  labelAccountRow({ check, edit, start }, name);
  const startLabel = element('span', '', tr('Start', 'เริ่ม'));
  start.append(svgUse('#i-play', 'icon'), startLabel);
  start.addEventListener('click', () => launchProfile(name));
  label.title = name;
  actions.append(edit, start);
  root.append(pick, art, label, game, place, status, actions);
  return { root, check, art, game, place, status, edit, start, startLabel };
}

function renderAccounts(profiles) {
  const names = new Set(profiles.map((profile) => profile.name));
  for (const [name, view] of [...accountViews]) if (!names.has(name)) {
    view.root.remove();
    accountViews.delete(name);
  }
  const list = $('saved-profiles');
  profiles.forEach((profile, index) => {
    const { name, place } = profile;
    if (!accountViews.has(name)) accountViews.set(name, createAccountRow(name));
    const view = accountViews.get(name);
    if (list.children[index] !== view.root) list.insertBefore(view.root, list.children[index] || null);
    const current = launchRequest || state.launch;
    const launch = current && sameName(name, current.name) ? current.state : null;
    view.check.checked = state.picked.has(name);
    view.root.dataset.picked = String(view.check.checked);
    setArt(view.art, place);
    setText(view.game, gameName(place));
    view.game.title = `${gameName(place)}, Place ID ${place}`;
    setText(view.place, place);
    const messages = { signin: tr('Signing in…', 'กำลังเข้าสู่ระบบ…'), pending: tr('Starting…', 'กำลังเริ่ม…'), cancelled: tr('Cancelled', 'ยกเลิกแล้ว'), failed: tr('Launch failed', 'เปิดเกมไม่สำเร็จ') };
    const signInNeeded = state.canSignIn && !hasLogin(profile);
    const waiting = startQueue.includes(name);
    setText(view.status, waiting ? tr('Waiting to start', 'รอเริ่มเกม') : messages[launch] || (signInNeeded ? tr('Sign-in needed', 'ต้องเข้าสู่ระบบ') : tr('Not running', 'ยังไม่เปิด')));
    const active = launch === 'pending' || launch === 'signin';
    view.status.dataset.tone = active ? 'wait' : launch === 'failed' ? 'bad' : '';
    view.root.dataset.launched = String(active);
    view.start.disabled = current?.state === 'pending' || current?.state === 'signin';
    view.start.title = view.start.disabled ? tr('Wait for the current start or sign-in to finish.', 'รอให้เปิดเกมหรือเข้าสู่ระบบเสร็จก่อน') : '';
    setText(view.startLabel, launch === 'signin' ? tr('Signing in…', 'กำลังเข้าสู่ระบบ…') : active ? tr('Starting…', 'กำลังเริ่ม…') : launch === 'failed' ? tr('Retry', 'ลองอีกครั้ง') : tr('Start', 'เริ่ม'));
  });
}

async function launchProfile(name, { quiet = false } = {}) {
  if (pro.locked) return pro.open();
  let profile = state.profiles.find((item) => item.name === name);
  if (!profile || launchRequest || state.launch?.state === 'pending') return;
  if (!state.nativePrompt) return toast('Restart the dashboard to enable sign-in.', 'bad');
  const saved = state.canSignIn;
  launchRequest = { name, state: saved && !hasLogin(profile) ? 'signin' : 'pending' };
  render();
  try {
    if (saved) {
      profile = await ensureLogin(profile);
      if (!profile) return;
      launchRequest = { name, state: 'pending' };
      render();
    }
    await api({ op: 'launch', name, place: profile.place, ...(saved && { user: profile.user }) });
    state.epoch += 1;
    state.launch = launchRequest;
    if (!quiet) toast(saved ? tr(`Starting ${name}. It appears here once it is running.`, `กำลังเปิด ${name} เมื่อพร้อมจะแสดงที่นี่`)
      : `Preparing ${name}. Complete the private macOS prompt when it appears.`);
  } catch (error) {
    toast(`${name}: ${errorText(error)}`, 'bad');
    noteStartFailure();
  } finally {
    launchRequest = null;
    render();
  }
}

$('search').addEventListener('input', renderRoster);
$('pick-all').addEventListener('change', () => pickAccounts([...accountViews.keys()], $('pick-all').checked));
$('bulk-clear').addEventListener('click', () => pickAccounts([...state.picked], false));
$('bulk-assign').addEventListener('click', openBulkAssign);
$('sort').addEventListener('change', () => { state.sort = $('sort').value; renderRoster(); });
for (const button of document.querySelectorAll('[data-filter]')) {
  button.addEventListener('click', () => { state.filter = button.dataset.filter; renderRoster(); });
}
$('roster-empty-action').addEventListener('click', () => {
  if ($('search').value.trim() || state.filter !== 'all') {
    resetFilters();
    $('search').focus();
  } else openProfiles();
});
document.addEventListener('keydown', (event) => {
  if (event.key !== '/' || event.ctrlKey || event.metaKey || event.altKey || event.isComposing) return;
  if (inputLive() || document.querySelector('dialog[open]')
    || event.target.closest?.('input, select, textarea')) return;
  event.preventDefault();
  $('search').focus();
  $('search').select();
});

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
  const art = element('span', 'art');
  note.append(art, element('span'));
  const body = element('span', 'tile-body');
  const name = element('span', 'tile-name');
  const status = element('span', 'state');
  const doing = element('span', 'tag');
  const line = element('span', 'tile-status');
  line.append(status, doing);
  const meta = element('span', 'tile-meta');
  const usage = element('span', 'tile-meta');
  body.append(name, line, meta, usage);
  main.append(shot, body);
  main.addEventListener('click', () => selectClient(id));
  const toggle = element('button', 'tile-toggle');
  toggle.type = 'button';
  const icon = svgUse('#i-eye-off', 'icon');
  toggle.append(icon);
  toggle.addEventListener('click', () => {
    const client = findClient(id);
    if (client) applySettings(id, isRendering(client) ? SAVER : onPane(id) ? split.settings(id) : PREVIEW);
  });
  const edit = element('button', 'tile-edit');
  edit.type = 'button';
  edit.title = tr('Edit account', 'แก้ไขบัญชี');
  edit.append(svgUse('#i-edit', 'icon'));
  edit.addEventListener('click', () => {
    const profile = findClient(id) && profileFor(findClient(id));
    if (profile) editProfile(profile.name);
  });
  root.append(main, edit, toggle);
  split.makeDraggable(root, () => id);
  tileObserver.observe(root);
  return { root, main, image, pattern, note, art, edit, name, status, doing, meta, usage, toggle, use: icon.firstChild, shownAt: 0 };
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

const followerViews = new Map(); // id -> card elements

function createFollower(id) {
  const root = element('li', 'synced-card');
  const shot = element('button', 'synced-shot');
  shot.type = 'button';
  const image = element('img');
  image.alt = '';
  const note = element('span');
  shot.append(image, note, element('b'));
  shot.addEventListener('click', () => { selectClient(id); });
  const pick = element('label', 'synced-pick');
  const check = element('input');
  check.type = 'checkbox';
  check.addEventListener('change', () => setSynced(id, check.checked));
  const name = element('strong');
  const doing = element('span', 'tag');
  const status = element('small');
  pick.append(check, name, doing, status);
  root.append(shot, pick);
  return { root, shot, image, note, check, name, doing, status };
}

function renderFollower(client) {
  const view = followerViews.get(client.id);
  if (!view) return;
  const synced = isSynced(client.id);
  const ready = canSync(client);
  const frame = frames.get(client.id);
  view.root.dataset.synced = String(synced);
  if (frame && view.image.src !== frame.src) view.image.src = frame.src;
  view.image.hidden = !frame;
  view.note.hidden = Boolean(frame);
  setText(view.note, client.demo ? 'Demo signal' : 'No picture yet');
  setText(view.name, client.name);
  view.name.title = client.name;
  modes.draw(view.doing, client);
  view.shot.setAttribute('aria-label', `Steer from ${client.name}`);
  view.shot.title = `Steer from ${client.name}`;
  view.check.checked = ready && !state.syncOff.has(client.id);
  view.check.disabled = !ready || busy.has(client.id);
  view.check.setAttribute('aria-label', `Sync ${client.name}`);
  let text = 'Ready';
  if (!ready) text = clientStatus(client).text;
  else if (busy.has(client.id)) text = 'Switching…';
  else if (synced) text = state.behind.has(client.id) ? 'Catching up' : tr('Synced', 'ซิงค์แล้ว');
  else if (state.syncOff.has(client.id)) text = 'Left out';
  setText(view.status, text);
}

function renderSync() {
  const others = state.clients.filter((client) => client.id !== state.selectedId);
  const show = state.sync && others.length > 0 && state.view !== 'split';
  const possible = state.clients.filter(canSync).length;
  document.body.dataset.synced = String(show);
  $('sync').checked = state.sync;
  $('sync').disabled = state.taking || (!state.sync && (possible < 2 || busy.has(state.selectedId)));
  $('sync-switch').title = possible < 2 ? 'Start a second account to use this.'
    : 'Send your mouse and keys to every running account at once.';
  $('sync-all').disabled = state.taking || busy.size > 0;
  $('sync-all').hidden = state.view !== 'overview' || possible < 2;
  setText($('sync-all-label'), `Control all ${possible} together`);
  $('synced').hidden = !show;
  const shown = show ? others : [];
  const ids = new Set(shown.map((client) => client.id));
  for (const [id, view] of [...followerViews]) if (!ids.has(id)) {
    view.root.remove();
    followerViews.delete(id);
  }
  shown.forEach((client, index) => {
    if (!followerViews.has(client.id)) followerViews.set(client.id, createFollower(client.id));
    const { root } = followerViews.get(client.id);
    const current = $('synced-list').children[index];
    if (current !== root) $('synced-list').insertBefore(root, current || null);
    renderFollower(client);
  });
}

function renderTile(client) {
  const view = tileViews.get(client.id);
  if (!view) return;
  const rendering = isRendering(client);
  const isSelected = (client.id === state.selectedId && state.view === 'focus') || onPane(client.id);
  const controlled = Boolean(state.control) && state.control.ids.includes(client.id);
  const frame = frames.get(client.id);
  const failure = frameErrors.get(client.id);

  view.root.dataset.selected = String(isSelected);
  view.root.dataset.control = String(controlled);
  if (isSelected) view.main.setAttribute('aria-current', 'true');
  else view.main.removeAttribute('aria-current');

  // A client that is shown large updates often; its thumbnail does not need to.
  if (frame && !document.hidden && frame.at !== view.shownAt && (!(controlled || onPane(client.id)) || frame.at - view.shownAt >= FOCUS_FRAME_MS)) {
    view.image.src = frame.src;
    view.shownAt = frame.at;
  }
  view.image.hidden = !frame;
  view.image.dataset.demo = String(Boolean(client.demo));
  view.image.dataset.stale = String(!rendering || Boolean(failure));
  view.pattern.hidden = !client.demo || !frame;
  view.note.hidden = Boolean(frame);
  let note = tr('Preview off', 'ปิดภาพตัวอย่าง');
  if (rendering) note = failure ? tr('Preview unavailable', 'ไม่มีภาพตัวอย่าง') : tr('Waiting for frame', 'กำลังรอภาพ');
  view.note.title = note;
  view.note.dataset.error = String(rendering && Boolean(failure));
  setArt(view.art, clientPlace(client));
  setText(view.note.lastChild, note);

  setText(view.name, client.name);
  view.name.title = client.name;
  view.edit.hidden = !profileFor(client);
  view.edit.setAttribute('aria-label', tr(`Edit ${client.name}`, `แก้ไข ${client.name}`));
  setText(view.status, controlled ? (isSynced(client.id) ? tr('Synced', 'ซิงค์แล้ว') : tr('You have control', 'คุณกำลังควบคุม')) : clientStatus(client).text);
  view.status.dataset.tone = controlled ? 'wait' : clientStatus(client).tone;
  modes.draw(view.doing, client);
  const mode = rendering ? tr('Render', 'แสดงภาพ') : tr('Minimal', 'ขั้นต่ำ');
  const seen = frame && (!rendering || failure) ? `, frame ${formatTime(frame.at)}` : '';
  setText(view.meta, client.mode ? `${mode} ${client.fps} FPS${client.parked ? ', parked' : ''}${seen}` : tr('Waiting for status', 'กำลังรอสถานะ'));
  view.meta.title = view.meta.textContent;
  setText(view.usage, formatMemory(client.container_kib ?? client.rss_kib) + ' · CPU ' + formatCpu(client.cpu_pct));
  view.usage.title = 'Container RAM and CPU as a percentage of one core';

  const action = rendering ? tr('Turn preview off', 'ปิดภาพตัวอย่าง') : tr('Turn preview on', 'เปิดภาพตัวอย่าง');
  view.toggle.setAttribute('aria-pressed', String(rendering));
  view.toggle.setAttribute('aria-label', `${client.name}: preview`);
  view.toggle.title = `${action} (${rendering ? 'Saver, 1' : 'Render, 5'} FPS)`;
  view.toggle.disabled = busy.has(client.id);
  view.use.setAttribute('href', rendering ? '#i-eye' : '#i-eye-off');
}

/** Roblox leaves the text of the box being typed in to the phone's keyboard, so draw it here. */
function renderTextBox(node, box) {
  node.hidden = !box;
  if (!box) return;
  const percent = (value, size) => `${(value / size) * 100}%`;
  Object.assign(node.style, {
    left: percent(box.x, VIEWPORT.width), top: percent(box.y, VIEWPORT.height),
    width: percent(box.width, VIEWPORT.width), height: percent(box.height, VIEWPORT.height),
    fontSize: `${(box.font_size / VIEWPORT.width) * 100}cqw`,
    color: `#${(box.color & 0xffffff).toString(16).padStart(6, '0')}`,
    textAlign: ['left', 'right', 'center'][box.align] || 'left',
  });
  node.dataset.multiline = String(box.multiline);
  const [before, caret, after] = node.children;
  setText(before, box.text.slice(0, box.caret));
  setText(after, box.text.slice(box.caret));
  node.scrollLeft = Math.max(0, caret.offsetLeft - node.clientWidth + 4); // Keep the caret in view.
  node.scrollTop = Math.max(0, caret.offsetTop + caret.offsetHeight - node.clientHeight);
}

function renderStage(client) {
  const frame = frames.get(client.id);
  const failure = frameErrors.get(client.id);
  const rendering = isRendering(client);
  const image = $('stage-image');
  if (frame) stagePainter.paint(client.id, frame);
  image.hidden = !frame;
  image.setAttribute('aria-label', `Latest frame from ${client.name}`);
  image.dataset.demo = String(Boolean(client.demo));
  image.dataset.stale = String(!rendering);
  $('stage-pattern').hidden = !client.demo || !frame;
  setText($('pattern-name'), client.name);
  renderTextBox($('game-text'), rendering && state.control ? frame?.blob.textBox : null);

  $('stage-empty').hidden = Boolean(frame);
  if (!frame && rendering) {
    setText($('stage-empty-title'), failure ? tr('Preview unavailable', 'ไม่มีภาพตัวอย่าง') : tr('Waiting for preview', 'กำลังรอภาพตัวอย่าง'));
    setText($('stage-empty-text'), failure ? failure.message : '');
  } else if (!frame) {
    setText($('stage-empty-title'), client.mode ? tr('Preview is off', 'ปิดภาพตัวอย่างอยู่') : tr('Client is starting', 'กำลังเปิดไคลเอนต์'));
    setText($('stage-empty-text'), client.mode
      ? tr('Show the preview to watch, or take control to play.', 'เปิดภาพตัวอย่างเพื่อดู หรือเลือกควบคุมเพื่อเล่น') : '');
  }

  let frameStatus = '';
  if (frame && !rendering) frameStatus = `Preview off. Last frame ${formatTime(frame.at)}`;
  else if (frame && failure) frameStatus = `Preview failed: ${failure.message}. Last frame ${formatTime(frame.at)}`;
  else if (frame && state.control) frameStatus = stagePainter.rate();
  else if (frame) frameStatus = `Frame ${formatTime(frame.at)}`;
  setText($('frame-status'), frameStatus);
  renderInput();
}

function renderInput() {
  if (state.view === 'split') return split.renderInput();
  const live = inputLive();
  stage.dataset.control = state.control ? (live ? 'live' : 'paused') : 'off';
  const status = $('input-status');
  status.dataset.live = String(live);
  const many = state.control ? state.control.ids.length : 0;
  let text = tr('View only', 'ดูอย่างเดียว');
  if (live) text = state.lastInput || tr(
    `${many > 1 ? `Controlling ${many} accounts · ` : ''}Mouse · Keyboard · Esc to release`,
    `${many > 1 ? `ควบคุม ${many} บัญชี · ` : ''}เมาส์ · แป้นพิมพ์ · กด Esc เพื่อหยุดควบคุม`);
  else if (state.control) text = tr('Paused · Click preview to resume', 'หยุดชั่วคราว · คลิกภาพเพื่อเล่นต่อ');
  setText(status, text);
  $('type-text').disabled = $('type-send').disabled = !state.control;
  for (const button of $('keypad').children) {
    button.disabled = !state.control;
    button.dataset.held = String(heldKeys.has(button.dataset.key));
  }
}

function renderPanels(client) {
  const working = busy.has(client.id);
  const place = clientPlace(client);
  const mode = isRendering(client) ? tr('Render', 'แสดงภาพ') : tr('Minimal', 'ขั้นต่ำ');
  setArt($('focus-art'), place);
  setArt($('stage-art'), place);
  setText($('focus-game'), [place && gameName(place),
    client.mode && `${mode} at ${client.fps} FPS${client.parked ? ', parked' : ''}`].filter(Boolean).join(' · '));
  $('focus-edit').hidden = !profileFor(client);
  $('focus-preview').disabled = working || Boolean(state.control);
  setText($('focus-preview-label'), isRendering(client) ? tr('Hide preview', 'ซ่อนภาพตัวอย่าง') : tr('Show preview', 'แสดงภาพตัวอย่าง'));
  $('focus-preview-icon').setAttribute('href', isRendering(client) ? '#i-eye-off' : '#i-eye');
  setText($('focus-name'), client.name);
  $('focus-demo').hidden = !client.demo;
  const status = clientStatus(client);
  setText($('focus-state'), status.text);
  $('focus-state').dataset.tone = status.tone;
  modes.draw($('focus-mode'), client);
  raids.render(client);
  $('focus-rejoin').hidden = !canRejoin(client);
  $('focus-rejoin').disabled = working;
  setText($('focus-rejoin'), needsCheck(client) ? tr('Join again', 'เข้าร่วมอีกครั้ง') : tr('Rejoin game', 'เข้าเกมอีกครั้ง'));
  const group = state.control ? state.control.ids.length : 1 + syncTargets().length;
  const everyone = group === state.clients.filter(canSync).length ? 'all ' : '';
  setText($('control-label'), state.taking ? tr('Getting ready…', 'กำลังเตรียม…') : group > 1 ? `${state.control ? 'Release' : 'Control'} ${everyone}${group}` : state.control ? tr('Release control', 'หยุดควบคุม') : tr('Take control', 'ควบคุม'));
  $('control').dataset.active = String(Boolean(state.control));
  $('control').disabled = working || state.taking;
  $('preset-saver').setAttribute('aria-pressed', String(matches(client, SAVER)));
  $('preset-manual').setAttribute('aria-pressed', String(matches(client, MANUAL)));
  $('preset-saver').disabled = working;
  $('preset-manual').disabled = working;
  if (!state.draftDirty) {
    const settings = client.mode ? client : SAVER; // A starting client has no settings yet.
    for (const input of $('tune-form').elements.mode) input.checked = input.value === settings.mode;
    $('fps-range').value = $('fps-number').value = String(settings.fps);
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

/* ---------- Manual input: ordered queue, always addressed to state.control.ids ---------- */

const heldKeys = new Set();
let modifiers = 0;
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
  if (body.action === 'move' && tail?.body.action === 'move' && tail.body.ids === state.control.ids) {
    inputQueue.pop();
  }
  inputQueue.push({ body: { ...body, ids: state.control.ids }, label });
  drainInput();
}

let drained = Promise.resolve();

/** Wait for input on its way out, but not for a client that has stopped answering. */
const inputsSent = () => Promise.race([drained, new Promise((resolve) => setTimeout(resolve, 1000))]);

function drainInput() {
  if (!sending) drained = sendQueued();
}

async function sendQueued() {
  sending = true;
  while (inputQueue.length) {
    const { body, label } = inputQueue.shift();
    try {
      const { failed, behind } = await api(body);
      if (state.control?.ids !== body.ids) continue;
      noteBehind(behind);
      if (failed.length && body.action !== 'move') {
        toast(`Input did not reach ${failed.map((id) => findClient(id)?.name || 'a closed client').join(', ')}`, 'bad');
      }
      if (label) {
        const reached = body.ids.length - failed.length;
        state.lastInput = `${label} sent${body.ids.length > 1 ? ` to ${reached} accounts` : ''}. Esc releases.`;
        renderInput();
      }
    } catch (error) {
      if (body.action !== 'move') toast(`Input failed: ${errorText(error)}`, 'bad');
    }
  }
  sending = false;
}

function noteBehind(ids) {
  if (ids.length === state.behind.size && ids.every((id) => state.behind.has(id))) return;
  state.behind = new Set(ids);
  for (const id of followerViews.keys()) if (findClient(id)) renderFollower(findClient(id));
}

const mouseBody = (action, button = 0, wheel = 0) => ({
  op: 'send_mouse', action, x: pointer.x, y: pointer.y, button, wheel,
});
const keyBody = (key, down) => ({ op: 'send_key', evdev_code: KEYS[key].code, down, modifiers });

function noteModifiers(event) {
  modifiers = (event.shiftKey ? SHIFT : 0) | (event.getModifierState('CapsLock') ? CAPS_LOCK : 0);
}

/** Type into the text box that is selected in the game. Any language works here. */
function sendText(text, submit) {
  if (!state.control || !text) return;
  const characters = [...text.replaceAll('\0', '')];
  if (characters.length > MAX_TEXT) toast(`Only the first ${MAX_TEXT} characters were sent`, 'bad');
  sendInput({ op: 'send_text', text: characters.slice(0, MAX_TEXT).join(''), submit }, 'Text');
}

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
  surface.cursor.dataset.down = $('synced-list').dataset.down = 'false';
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
  const { ids } = state.control || { ids: [] };
  // Clients that are still waking up, or waiting to go back to Saver, count too.
  const resting = [...new Set([...ids, ...waking.keys(), ...state.panes.filter(onPane), ...[...queued].filter(([, next]) => matches(next.settings, SAVER)).map(([id]) => id)])];
  if (!resting.length) return;
  turn += 1;
  cancelMove();
  const pending = inputQueue.map((item) => item.body)
    .filter((body) => body.down === false || body.action === 'button-up');
  const held = [...heldKeys].map((key) => ({ ...keyBody(key, false), ids }));
  const mouse = mouseHeld ? [{ ...mouseBody('button-up', 1), ids }] : [];
  forgetInputs();
  for (const body of [...pending, ...(ids.length ? [...held, ...mouse] : [])]) api(body, { keepalive: true }).catch(() => {});
  api({ op: 'tune', ids: resting, ...SAVER }, { keepalive: true }).catch(() => {});
  state.control = null;
}

function trackPointer(event) {
  const rect = surface.node.getBoundingClientRect();
  const scale = (offset, size, max) => Math.round(Math.min(1, Math.max(0, offset / size)) * (max - 1));
  pointer = {
    x: scale(event.clientX - rect.left, rect.width, VIEWPORT.width),
    y: scale(event.clientY - rect.top, rect.height, VIEWPORT.height),
  };
  const { cursor } = surface;
  cursor.hidden = false;
  cursor.style.left = `${(pointer.x / VIEWPORT.width) * 100}%`;
  cursor.style.top = `${(pointer.y / VIEWPORT.height) * 100}%`;
  $('synced-list').dataset.pointer = 'true';
  $('synced-list').style.setProperty('--pointer-x', cursor.style.left);
  $('synced-list').style.setProperty('--pointer-y', cursor.style.top);
  cursor.dataset.flipX = String(pointer.x > VIEWPORT.width * 0.8);
  cursor.dataset.flipY = String(pointer.y > VIEWPORT.height * 0.85);
  setText(cursor.firstElementChild, `${pointer.x}, ${pointer.y}`);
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

/** Send the mouse and keyboard on a surface to the game. claim() takes control of a surface that is not steered yet. */
function bindSurface(target, claim = () => false) {
  const { node, cursor } = target;
  const steered = () => surface === target && Boolean(state.control);
  const live = () => surface === target && inputLive();
  node.addEventListener('pointerdown', (event) => {
    if (event.button !== 0) return;
    const wasLive = inputLive(); // On any surface: going straight from one screen to the next loses no click.
    if (!steered() && !claim()) return;
    event.preventDefault();
    if (!wasLive) { // The click that resumes input is not forwarded.
      node.focus({ preventScroll: true });
      return;
    }
    if (mouseHeld) return;
    node.setPointerCapture(event.pointerId);
    trackPointer(event);
    cancelMove();
    mouseHeld = true;
    cursor.dataset.down = $('synced-list').dataset.down = 'true';
    sendInput(mouseBody('button-down', 1), `Press ${pointer.x}, ${pointer.y}`);
  });
  node.addEventListener('pointermove', (event) => {
    if (!live()) return;
    trackPointer(event);
    queueMove();
  });
  node.addEventListener('pointerup', (event) => {
    if (event.button !== 0 || !mouseHeld || surface !== target) return;
    trackPointer(event);
    cancelMove();
    releaseMouse();
  });
  const letGo = () => { if (surface === target) releaseMouse(); };
  node.addEventListener('pointercancel', letGo);
  node.addEventListener('lostpointercapture', letGo);
  node.addEventListener('pointerleave', () => {
    if (mouseHeld) return;
    cursor.hidden = true;
    $('synced-list').dataset.pointer = 'false';
  });
  node.addEventListener('contextmenu', (event) => { if (steered()) event.preventDefault(); });
  node.addEventListener('wheel', (event) => {
    if (!live()) return;
    event.preventDefault();
    trackPointer(event);
    wheelTotal += event.deltaY * (event.deltaMode === 1 ? 16 : 1);
    if (Math.abs(wheelTotal) < WHEEL_STEP) return;
    const direction = wheelTotal > 0 ? -1 : 1; // Positive wheel means scroll up.
    wheelTotal = 0;
    sendInput(mouseBody('wheel', 0, direction), `Wheel ${direction > 0 ? 'up' : 'down'}`);
  }, { passive: false });
  node.addEventListener('keydown', (event) => {
    if (!live()) return;
    if (event.code === 'Escape') return stopControl();
    if (!Object.hasOwn(KEYS, event.code) || event.ctrlKey || event.metaKey || event.altKey) return;
    event.preventDefault();
    noteModifiers(event);
    if (!event.repeat) pressKey(event.code);
    else if (event.code === 'Backspace' && heldKeys.has(event.code)) sendInput(keyBody(event.code, true)); // Holding it clears a text box.
  });
  node.addEventListener('paste', (event) => {
    if (!live()) return;
    event.preventDefault();
    sendText(event.clipboardData.getData('text/plain'), false);
  });
  node.addEventListener('focus', renderInput);
  node.addEventListener('blur', () => { releaseInputs(); renderInput(); });
}

bindSurface(focusSurface);
$('type-form').addEventListener('submit', (event) => {
  event.preventDefault();
  sendText($('type-text').value, true);
  $('type-text').value = '';
});
window.addEventListener('keyup', (event) => {
  noteModifiers(event);
  releaseKey(event.code);
  // macOS drops keyup for letters held together with Command.
  if (event.key === 'Meta') for (const key of [...heldKeys]) releaseKey(key);
});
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

function toggleControl() {
  const client = selected();
  if (state.control) stopControl();
  else if (client) takeControl(MANUAL);
}
$('control').addEventListener('click', toggleControl);
$('start-all').addEventListener('click', startAll);
$('shutdown-all').addEventListener('click', shutdownAll);
$('sync').addEventListener('change', () => setSync($('sync').checked));
$('sync-all').addEventListener('click', () => {
  if (!canSync(selected())) {
    state.selectedId = state.clients.find(canSync).id;
    state.draftDirty = false;
  }
  state.syncOff = new Set(); // The button says all, so nobody is left out.
  setView('focus');
  setSync(true);
});
$('preset-saver').addEventListener('click', () => applySettings(state.selectedId, SAVER));
$('preset-manual').addEventListener('click', () => takeControl(MANUAL));
$('saver-all').addEventListener('click', saverAll);
$('focus-preview').addEventListener('click', () => {
  const client = selected();
  if (client && !state.control) applySettings(client.id, isRendering(client) ? SAVER : PREVIEW);
});
$('focus-rejoin').addEventListener('click', () => { if (selected()) rejoinClient(selected().id); });
async function rejoinClient(id) {
  const client = findClient(id);
  if (!client || busy.has(client.id)) return;
  busy.add(client.id);
  render();
  try {
    await api({ op: 'rejoin', id: client.id });
    patchClient(client.id, { rejoin: { phase: 'waiting', wait_s: 0 } });
  } catch (error) {
    toast(`${client.name}: ${errorText(error)}`, 'bad');
  } finally {
    busy.delete(client.id);
    runQueued([client.id]);
    render();
  }
}
$('focus-edit').addEventListener('click', () => {
  const profile = selected() && profileFor(selected());
  if (profile) editProfile(profile.name);
});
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
for (const button of document.querySelectorAll('[data-copy]')) button.addEventListener('click', async () => {
  try {
    await navigator.clipboard.writeText(COMMAND);
    toast('Command copied');
  } catch {
    toast('Copy is blocked here. Select the command instead.', 'bad');
  }
});

document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    if (state.view === 'split') split.rest();
    stopControl();
    renderInput();
    return;
  }
  if (state.view === 'split') split.wake();
  wakeSyncLoop();
  refreshList();
  wakeFocusLoop();
  tileStep();
});

/* ---------- Local account shortcuts ---------- */

const profileKey = 'easyafk.profiles.v1';
const profileMessage = (text) => setText($('profile-message'), text);

const picker = $('game-picker');
const gameSearch = $('game-search');
const placeInput = $('profile-place');
const catalog = $('game-catalog');
const games = [...catalog.content.children].map((img, index) => ({
  name: img.alt, place: img.dataset.place, img, rank: index + 1,
}));
const byPlace = new Map(games.map(game => [game.place, game]));
const validPlace = value => /^[1-9][0-9]{0,18}$/.test(value);
const normalizeGame = text => text.toLowerCase().replace(/[^\p{L}\p{N}]/gu, '');
let matchesShown = [];
let highlighted = -1;
let editing = '';
let assigning = []; // labels receiving one game, or empty when editing a single account
setText($('chart-date'), catalog.dataset.date);

function cover(game) {
  if (!game?.img?.hasAttribute('src')) return svgUse('#i-logo', 'cover fallback');
  const image = game.img.cloneNode();
  image.alt = '';
  image.className = 'cover';
  image.loading = 'lazy';
  return image;
}

function gameInfo(game) {
  const info = element('span', 'game-info');
  info.append(element('strong', '', game.name), element('small', '', 'Place ID ' + game.place));
  return info;
}

function highlight(index, scroll = true) {
  picker.children[highlighted]?.setAttribute('aria-selected', 'false');
  highlighted = index;
  const row = picker.children[index];
  if (!row) return gameSearch.removeAttribute('aria-activedescendant');
  row.setAttribute('aria-selected', 'true');
  gameSearch.setAttribute('aria-activedescendant', row.id);
  if (scroll) row.scrollIntoView({ block: 'nearest' });
}

function showGames(open, browseAll = false) {
  $('suggestions').hidden = !open;
  $('chosen-game').hidden = open || !placeInput.value;
  gameSearch.setAttribute('aria-expanded', String(open));
  if (!open) return highlight(-1);
  const raw = browseAll ? '' : gameSearch.value.trim();
  const query = normalizeGame(raw);
  matchesShown = games.filter(game => !raw || game.place.includes(raw)
    || (query && normalizeGame(game.name).includes(query)));
  if (validPlace(raw)) {
    matchesShown = [byPlace.get(raw) || { name: tr('Use custom Place ID', 'ใช้ Place ID นี้'), place: raw },
      ...matchesShown.filter(game => game.place !== raw)];
  } else if (raw) {
    matchesShown.sort((a, b) => Number(normalizeGame(b.name).startsWith(query))
      - Number(normalizeGame(a.name).startsWith(query)));
  }
  setText($('match-count'), raw ? matchesShown.length + tr(' results', ' ผลลัพธ์') : tr('Top playing now · ', 'เกมยอดนิยม · ') + games.length);
  picker.replaceChildren(...matchesShown.map((game, index) => {
    const row = element('div', 'game-row');
    row.id = 'game-' + game.place;
    row.setAttribute('role', 'option');
    row.setAttribute('aria-selected', 'false');
    row.append(cover(game), gameInfo(game), element('small', 'rank', game.rank ? '#' + game.rank : tr('Custom', 'กำหนดเอง')));
    row.onmousedown = event => event.preventDefault();
    row.onclick = () => selectGame(game);
    return row;
  }));
  picker.scrollTop = 0;
  if (!matchesShown.length) picker.append(element('div', 'no-games', tr('No games found. Try a shorter name or a numeric Place ID.', 'ไม่พบเกม ลองใช้ชื่อที่สั้นลงหรือระบุ Place ID เป็นตัวเลข')));
  highlight(matchesShown.length ? 0 : -1, false);
}

function selectGame(game) {
  placeInput.value = game.place;
  gameSearch.value = game.rank ? game.name : game.place;
  gameSearch.setCustomValidity('');
  $('chosen-game').replaceChildren(cover(game), gameInfo(byPlace.get(game.place) ||
    { name: tr('Custom game', 'เกมที่กำหนดเอง'), place: game.place }), svgUse('#i-check', 'icon check'));
  showGames(false);
}

gameSearch.onfocus = () => {
  if (placeInput.value) gameSearch.select();
  else showGames(true);
};
gameSearch.oninput = event => {
  placeInput.value = '';
  gameSearch.setCustomValidity('');
  showGames(true);
  const typed = gameSearch.value;
  const first = matchesShown[0];
  if (first && (matchesShown.length === 1 || validPlace(typed.trim()))) {
    placeInput.value = first.place;
  }
  // Select only the suggested suffix so the next keystroke replaces it.
  if (first && event.inputType === 'insertText' && !event.isComposing
      && typed.length >= 2 && gameSearch.selectionStart === typed.length
      && first.name.toLowerCase().startsWith(typed.toLowerCase()) && !validPlace(typed)) {
    gameSearch.value = first.name;
    gameSearch.setSelectionRange(typed.length, first.name.length);
    placeInput.value = first.place;
  }
};
gameSearch.onkeydown = event => {
  if (event.isComposing) return;
  const open = !$('suggestions').hidden;
  if (event.key === 'Escape' && open) {
    event.preventDefault();
    event.stopPropagation();
    if (placeInput.value) selectGame(byPlace.get(placeInput.value) || { place: placeInput.value });
    else showGames(false);
  } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    event.preventDefault();
    if (!open) showGames(true, true);
    else if (matchesShown.length) highlight((highlighted + (event.key === 'ArrowDown' ? 1 : -1)
      + matchesShown.length) % matchesShown.length);
  } else if (open && (event.key === 'Enter' || event.key === 'Tab')) {
    if (event.key === 'Enter') event.preventDefault();
    if (highlighted >= 0 && (event.key === 'Enter' || gameSearch.value.trim())) selectGame(matchesShown[highlighted]);
    else if (event.key === 'Tab') showGames(false);
  }
};
$('toggle-games').onclick = () => {
  const open = !$('suggestions').hidden;
  gameSearch.focus();
  if (open && placeInput.value) selectGame(byPlace.get(placeInput.value) || { place: placeInput.value });
  else showGames(!open, true);
};
$('browse-games').onclick = () => openProfiles(null, true);
for (const game of games.slice(0, FEATURED_GAMES)) {
  const item = element('li');
  const card = element('button', 'game-card');
  card.type = 'button';
  card.title = `Add an account for ${game.name}`;
  card.append(cover(game), element('span', '', game.name));
  card.onclick = () => openProfiles(game);
  item.append(card);
  $('featured-games').append(item);
}

function savedProfiles() {
  const profiles = JSON.parse(localStorage.getItem(profileKey) || '[]');
  return profiles.filter(p => typeof p?.name === 'string' && /^[A-Za-z0-9_][A-Za-z0-9_-]{0,31}$/.test(p.name)
    && typeof p.place === 'string' && validPlace(p.place) && (p.user === undefined || validPlace(p.user)));
}

function loadProfiles() {
  try {
    state.profiles = savedProfiles();
  } catch {
    toast('Unable to read saved accounts from browser storage.', 'bad');
  }
  render();
}

function saveProfiles(profiles) {
  localStorage.setItem(profileKey, JSON.stringify(profiles));
  state.profiles = profiles;
  render();
}

/* The Roblox account chosen in the editor. */
let loginUser = '';
let editorVisit = 0; // Changes whenever the editor is reused, so a late sign-in cannot fill the wrong form.

function renderLogin() {
  const show = state.canSignIn && !assigning.length;
  $('login-field').hidden = !show;
  setText($('prompt-note'), state.canSignIn
    ? tr('Labels and Place IDs stay in this browser. Removing an account also deletes its saved sign-in.', 'ชื่อบัญชีและ Place ID เก็บในเบราว์เซอร์นี้ การลบบัญชีจะลบข้อมูลเข้าสู่ระบบที่บันทึกไว้ด้วย')
    : tr('Only labels and Place IDs stay in this browser. Start opens a private macOS sign-in prompt. The client then runs in the background.', 'เก็บเฉพาะชื่อบัญชีและ Place ID ในเบราว์เซอร์ เมื่อกดเริ่ม macOS จะเปิดหน้าต่างเข้าสู่ระบบส่วนตัว แล้วเกมจะทำงานในพื้นหลัง'));
  if (!show) return;
  const login = findLogin(loginUser);
  const ready = login && !login.expired;
  setText($('login-status'), signInWaiter ? tr('Finish signing in in the Roblox window.', 'เข้าสู่ระบบในหน้าต่าง Roblox ให้เสร็จ')
    : ready ? tr(`Signed in as ${login.name}`, `เข้าสู่ระบบเป็น ${login.name}`) : loginUser ? tr('This account needs a new sign-in.', 'โปรดเข้าสู่ระบบบัญชีนี้อีกครั้ง') : tr('Not signed in yet', 'ยังไม่ได้เข้าสู่ระบบ'));
  $('login-status').dataset.tone = signInWaiter ? 'wait' : ready ? 'good' : '';
  setText($('login-start'), ready ? tr('Use another account', 'ใช้บัญชีอื่น') : tr('Sign in with Roblox', 'เข้าสู่ระบบด้วย Roblox'));
  $('login-start').className = `button${ready ? '' : ' primary'}`;
  $('login-start').disabled = Boolean(signInWaiter);
  const free = loginUser ? [] : state.accounts.filter((account) => !profileUsing(account.id));
  $('login-choices').hidden = !free.length;
  const key = free.map((account) => `${account.id} ${account.name} ${account.expired}`).join();
  if ($('login-choices').dataset.key === key) return; // Keep focus while the list refreshes.
  $('login-choices').dataset.key = key;
  $('login-choices').replaceChildren(element('span', 'muted', tr('Saved, not in your list:', 'บัญชีที่บันทึกไว้นอกรายการ')), ...free.map((account) => {
    const group = element('span', 'login-choice');
    const use = element('button', 'button', account.expired ? `${account.name} (expired)` : account.name);
    use.type = 'button';
    use.disabled = account.expired;
    use.addEventListener('click', () => chooseLogin(account));
    const forget = element('button', 'button icon-only quiet');
    forget.type = 'button';
    forget.title = 'Delete this saved sign-in';
    forget.setAttribute('aria-label', `Delete the saved sign-in for ${account.name}`);
    forget.append(svgUse('#i-close', 'icon'));
    forget.addEventListener('click', () => forgetLogin(account));
    group.append(use, forget);
    return group;
  }));
}

async function forgetLogin(account) {
  try {
    await api({ op: 'forget', user: account.id });
    state.epoch += 1;
    state.accounts = state.accounts.filter((item) => item.id !== account.id);
    profileMessage(`Deleted the saved sign-in for ${account.name}.`);
  } catch (error) {
    profileMessage(errorText(error));
  }
  renderLogin();
}

function chooseLogin(account) {
  const other = profileUsing(account.id, editing);
  if (other) return profileMessage(`${account.name} is already saved as ${other.name}.`);
  loginUser = account.id;
  if (!$('profile-name').value) $('profile-name').value = account.name;
  profileMessage('');
  renderLogin();
  gameSearch.focus();
}

async function signInFromEditor() {
  const visit = editorVisit;
  const here = () => visit === editorVisit && $('profiles').open;
  $('login-start').disabled = true;
  profileMessage('');
  try {
    const account = await signIn();
    if (account && here()) chooseLogin(account);
    else if (account) toast(`Saved the sign-in for ${account.name}. Choose Add account to use it.`);
  } catch (error) {
    if (here()) profileMessage(errorText(error)); else toast(errorText(error), 'bad');
  } finally {
    renderLogin();
  }
}

function resetProfile() {
  editing = '';
  loginUser = '';
  editorVisit += 1;
  assigning = [];
  $('bulk-names').hidden = true;
  $('name-field').hidden = $('profile-name').disabled = false;
  setText($('editor-title'), tr('Add account', 'เพิ่มบัญชี'));
  setText($('save-profile'), tr('Save account', 'บันทึกบัญชี'));
  $('save-another').hidden = false;
  $('remove-profile').hidden = true;
  $('profile-name').readOnly = false;
  setText($('name-hint'), tr('Letters, numbers, underscores and hyphens.', 'ใช้ตัวอักษรอังกฤษ ตัวเลข ขีดล่างและขีดกลาง'));
  $('profile-name').value = gameSearch.value = placeInput.value = '';
  gameSearch.setCustomValidity('');
  profileMessage('');
  renderLogin();
  showGames(true);
}

function openProfiles(game, browse = false) {
  stopControl();
  resetProfile();
  if (game) selectGame(game);
  $('profiles').showModal();
  (browse ? gameSearch : state.canSignIn ? $('login-start') : $('profile-name')).focus();
}

function editProfile(name) {
  const profile = state.profiles.find((item) => item.name === name);
  if (!profile) return;
  stopControl();
  resetProfile();
  editing = name;
  loginUser = profile.user || '';
  renderLogin();
  setText($('editor-title'), tr(`Edit ${name}`, `แก้ไข ${name}`));
  setText($('save-profile'), tr('Save changes', 'บันทึกการแก้ไข'));
  $('save-another').hidden = true;
  $('remove-profile').hidden = false;
  $('profile-name').value = name;
  if (isRunning(name)) { // The running client keeps the label it started with.
    $('profile-name').readOnly = true;
    setText($('name-hint'), tr('Shut down this client to rename it. A new game applies the next time you start it.', 'ปิดเกมก่อนเปลี่ยนชื่อ เกมใหม่จะมีผลเมื่อเริ่มครั้งถัดไป'));
  }
  selectGame(byPlace.get(profile.place) || { place: profile.place });
  $('profiles').showModal();
  gameSearch.focus();
}

const countAccounts = (count) => tr(`${count} ${count === 1 ? 'account' : 'accounts'}`, `${count} บัญชี`);

function openBulkAssign() {
  if (!state.picked.size) return;
  stopControl();
  resetProfile();
  assigning = [...state.picked].sort((a, b) => compareNames({ name: a }, { name: b }));
  setText($('editor-title'), tr('Assign a game to ', 'กำหนดเกมให้ ') + countAccounts(assigning.length));
  setText($('bulk-names'), assigning.join(', '));
  $('bulk-names').hidden = false;
  $('name-field').hidden = $('profile-name').disabled = true;
  renderLogin();
  $('save-another').hidden = true;
  setText($('save-profile'), tr('Assign game', 'กำหนดเกม'));
  $('profiles').showModal();
  gameSearch.focus();
}

async function assignGame(place) {
  const names = new Set(assigning);
  const count = countAccounts(names.size);
  const label = byPlace.get(place)?.name || `Place ID ${place}`;
  const confirmed = await confirmAction({
    title: tr(`Assign to ${count}?`, `กำหนดเกมให้ ${count} หรือไม่`),
    text: tr(`${label} replaces the saved game for ${count}. Nothing will start.`, `เปลี่ยนเกมที่บันทึกไว้ของ ${count} เป็น ${label} โดยไม่เปิดเกม`),
    accept: tr(`Assign to ${count}`, `กำหนดให้ ${count}`), cancel: tr('Go back', 'ย้อนกลับ'),
  });
  if (!confirmed) return;
  try {
    const profiles = savedProfiles();
    const changed = profiles.filter((profile) => names.has(profile.name)).length;
    saveProfiles(profiles.map((profile) => (names.has(profile.name) ? { ...profile, place } : profile)));
    pickAccounts([...names], false);
    $('profiles').close();
    toast(`${label} assigned to ${countAccounts(changed)}`);
  } catch {
    profileMessage(tr('Unable to save. Allow local storage in this browser.', 'บันทึกไม่ได้ โปรดอนุญาตการจัดเก็บข้อมูลในเบราว์เซอร์นี้'));
  }
}

function revealAccount(name) {
  const root = accountViews.get(name)?.root;
  if (!root) return;
  root.scrollIntoView({ block: 'nearest' });
  root.dataset.fresh = 'true';
  setTimeout(() => delete root.dataset.fresh, 1600);
}

function saveProfile(addAnother) {
  const name = $('profile-name').value;
  const place = placeInput.value;
  profileMessage('');
  if (!validPlace(place)) {
    gameSearch.setCustomValidity(tr('Choose a game or enter a numeric Place ID.', 'เลือกเกมหรือใส่ Place ID เป็นตัวเลข'));
    gameSearch.reportValidity();
    return;
  }
  if (assigning.length) {
    assignGame(place);
    return;
  }
  try {
    const others = savedProfiles().filter((profile) => profile.name !== editing);
    if (others.some((profile) => sameName(profile.name, name))) {
      profileMessage(tr(`${name} is already saved. Choose another label.`, `มีชื่อ ${name} แล้ว โปรดใช้ชื่ออื่น`));
      $('profile-name').focus();
      return;
    }
    const twin = loginUser && others.find((profile) => profile.user === loginUser);
    if (twin) return profileMessage(`This Roblox account is already saved as ${twin.name}.`);
    saveProfiles([{ name, place, ...(loginUser && { user: loginUser }) }, ...others]);
  } catch {
    profileMessage(tr('Unable to save. Allow local storage in this browser.', 'บันทึกไม่ได้ โปรดอนุญาตการจัดเก็บข้อมูลในเบราว์เซอร์นี้'));
    return;
  }
  if (addAnother) {
    resetProfile();
    selectGame(byPlace.get(place) || { place });
    profileMessage(state.canSignIn ? tr(`Saved ${name}. Sign in to the next account.`, `บันทึก ${name} แล้ว เข้าสู่ระบบบัญชีถัดไป`) : tr(`Saved ${name}. Enter the next label.`, `บันทึก ${name} แล้ว ใส่ชื่อบัญชีถัดไป`));
    (state.canSignIn ? $('login-start') : $('profile-name')).focus();
    return;
  }
  $('profiles').close();
  if (!isRunning(name) && !accountViews.has(name)) resetFilters();
  revealAccount(name);
  toast(tr(`Saved ${name}`, `บันทึก ${name} แล้ว`));
}

async function removeProfile() {
  const name = editing;
  const user = state.canSignIn && state.profiles.find((profile) => profile.name === name)?.user;
  if (user) {
    const confirmed = await confirmAction({
      title: tr(`Remove ${name}?`, `ลบ ${name} หรือไม่`),
      text: tr('This deletes its saved sign-in from this computer. It does not sign the account out of Roblox. Do that in Roblox settings.', 'ระบบจะลบข้อมูลการเข้าสู่ระบบในเครื่องนี้ หากต้องการออกจากระบบ Roblox ให้ทำในการตั้งค่า Roblox'),
      accept: tr('Remove', 'ลบ'), cancel: tr('Keep', 'เก็บไว้'), danger: true,
    });
    if (!confirmed) return;
    try {
      await api({ op: 'forget', user });
    } catch (error) {
      profileMessage(errorText(error));
      return;
    }
  }
  let removed;
  try {
    const profiles = savedProfiles();
    removed = profiles.find((profile) => profile.name === name);
    saveProfiles(profiles.filter((profile) => profile.name !== name));
  } catch {
    profileMessage(tr('Unable to update browser storage.', 'แก้ไขข้อมูลในเบราว์เซอร์ไม่ได้'));
    return;
  }
  $('profiles').close();
  toast(tr(`Removed ${name} from this browser.`, `ลบ ${name} ออกจากเบราว์เซอร์แล้ว`), '', removed && !user && { label: tr('Undo', 'เลิกทำ'), run: () => restoreProfile(removed) });
}

function restoreProfile(profile) {
  try {
    const profiles = savedProfiles();
    if (!profiles.some((item) => sameName(item.name, profile.name))) saveProfiles([profile, ...profiles]);
  } catch {
    toast(`Unable to restore ${profile.name}. Browser storage is blocked.`, 'bad');
  }
}

$('accounts').onclick = () => openProfiles();
$('login-start').onclick = signInFromEditor;
$('close-profiles').onclick = () => $('profiles').close();
$('remove-profile').onclick = removeProfile;
$('save-another').onclick = () => { if ($('profile-form').reportValidity()) saveProfile(true); };
$('profile-form').onsubmit = (event) => {
  event.preventDefault();
  saveProfile(false);
};
// Another tab may add or remove accounts.
window.addEventListener('storage', (event) => {
  if (event.key === profileKey || event.key === null) loadProfiles();
});

loadProfiles();
refreshList();
tileStep();

document.addEventListener('easyafk-language', () => {
  for (const [name, view] of accountViews) labelAccountRow(view, name);
  const tone = $('link').dataset.tone;
  setText($('link'), tone === 'wait' ? tr('Connecting', 'กำลังเชื่อมต่อ')
    : tone === 'good' ? tr('Connected', 'เชื่อมต่อแล้ว') : tr('Offline', 'ออฟไลน์'));
  render();
});
