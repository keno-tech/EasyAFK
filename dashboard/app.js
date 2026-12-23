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
const FEATURED_GAMES = 8;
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
const accountViews = new Map(); // account label -> row elements
let launchRequest = null; // Local request until the server acknowledges it.
let signInWaiter = null; // { serial, resolve } while the Roblox sign-in window is open

const state = {
  clients: [],
  loaded: false,
  canLaunch: false,
  nativePrompt: false,
  launch: null,
  canSignIn: false, // The Mac app can save Roblox accounts.
  accountsProblem: null,
  accounts: [],     // saved Roblox accounts: { id, name, expired }, never sessions
  view: 'overview',
  filter: 'all',
  sort: 'name',
  picked: new Set(), // saved labels ticked for a bulk game change
  profiles: [],    // validated copy of the shortcuts in browser storage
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
      state.accounts = Array.isArray(data.accounts) ? data.accounts : [];
      if (data.accountsProblem && data.accountsProblem !== state.accountsProblem) toast(data.accountsProblem, 'bad');
      state.accountsProblem = data.accountsProblem || null;
      const before = state.launch;
      state.launch = data.launch || null;
      if (before?.state === 'pending' && state.launch?.name === before.name) {
        if (state.launch.state === 'cancelled') toast(state.canSignIn ? `${before.name} was not started.` : `${before.name} sign-in cancelled or timed out.`);
        if (state.launch.state === 'failed') toast(`${before.name} could not start. Check Docker, available memory and session validity.`, 'bad');
        if (state.launch.state === 'expired') toast(`Roblox ended the sign-in for ${before.name}. Choose Start to sign in again.`, 'bad');
      }
      acceptClients(data.clients);
      settleSignIn(data.signin);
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
  setText($('link'), problem ? 'Offline' : 'Connected');
  $('banner').hidden = !problem;
  if (problem) setText($('banner'), `Can't reach the dashboard server: ${problem}. Retrying every 3 seconds.`);
}

function acceptClients(clients) {
  const previous = selected();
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
    if (!client) stopControl({ gone: true });
    else if (!isRendering(client) && settled) stopControl();
  }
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
    title: 'Shut down client?', text: `${client.name} will disconnect and stop.`,
    accept: 'Shut down', cancel: 'Keep running', danger: true,
  });
  if (!confirmed || busy.has(client.id)) return;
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
  if (view === 'focus' && !selected()) return;
  if (view === 'overview') stopControl();
  state.view = view;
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
  const client = selected();
  document.body.dataset.view = state.view;
  $('focus').hidden = state.view !== 'focus' || !client;
  $('accounts').hidden = $('popular').hidden = !state.canLaunch;
  setText($('total-clients'), state.loaded ? String(clients.length) : '–');
  setText($('total-rendering'), state.loaded ? String(clients.filter(isRendering).length) : '–');
  setText($('total-memory'), state.loaded
    ? formatMemory(clients.reduce((sum, item) => sum + (item.container_kib ?? item.rss_kib ?? 0), 0)) : '–');
  $('saver-all').disabled = !clients.length || busy.size > 0;
  for (const button of document.querySelectorAll('[data-view-button]')) {
    button.setAttribute('aria-pressed', String(button.dataset.viewButton === state.view));
    if (button.dataset.viewButton === 'focus') {
      button.disabled = !client;
      button.title = client ? '' : 'Start a client to use Focus';
    }
  }
  renderTiles();
  renderRoster();
  if ($('profiles').open) renderLogin();
  if (client) {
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
const gameName = (place) => byPlace.get(place)?.name || 'Custom game';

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
  renderRosterEmpty(state.loaded && !running && !saved.length, query);
}

function renderSelection(listed) {
  const total = state.picked.size;
  const shown = listed.filter((profile) => state.picked.has(profile.name)).length;
  $('pick-all').checked = shown > 0 && shown === listed.length;
  $('pick-all').indeterminate = shown > 0 && shown < listed.length;
  $('bulk-bar').hidden = total === 0;
  setText($('bulk-count'), `${total} selected${total > shown ? `, ${total - shown} not shown` : ''}`);
}

function pickAccounts(names, picked) {
  const rest = [...state.picked].filter((name) => !names.includes(name));
  state.picked = new Set(picked ? [...rest, ...names] : rest);
  renderRoster();
}

function renderRosterEmpty(show, query) {
  $('roster-empty').hidden = !show;
  if (!show) return;
  let title = 'No clients yet';
  let text = 'Use the launch command to start one. It will appear here automatically.';
  let action = '';
  if (query) {
    [title, text, action] = ['No matches', 'Try another account, game or Place ID.', 'Clear search'];
  } else if (state.filter !== 'all') {
    title = state.filter === 'running' ? 'Nothing is running' : 'No other saved accounts';
    text = state.filter === 'running' ? 'Started clients appear here automatically.' : 'Every saved account is already running.';
    if (state.filter === 'stopped' && (!state.canLaunch || !state.profiles.length)) text = 'There are no saved accounts to start.';
    action = 'Show all';
  } else if (state.canLaunch) {
    [title, text, action] = ['Save your first account', state.canSignIn
      ? 'Sign in with Roblox and pick a game. After that, Start is all you need.'
      : 'Give it a label and a game, then start it from this list whenever you need it.', 'Add account'];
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

function createAccountRow(name) {
  const root = element('li', 'account');
  const pick = element('label', 'pick');
  const check = element('input');
  check.type = 'checkbox';
  check.setAttribute('aria-label', `Select ${name}`);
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
  edit.title = 'Edit account';
  edit.setAttribute('aria-label', `Edit ${name}`);
  edit.append(svgUse('#i-edit', 'icon'));
  edit.addEventListener('click', () => editProfile(name));
  const start = element('button', 'button start');
  start.type = 'button';
  start.setAttribute('aria-label', `Start ${name}`);
  const startLabel = element('span', '', 'Start');
  start.append(svgUse('#i-play', 'icon'), startLabel);
  start.addEventListener('click', () => launchProfile(name));
  label.title = name;
  actions.append(edit, start);
  root.append(pick, art, label, game, place, status, actions);
  return { root, check, art, game, place, status, start, startLabel };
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
    const messages = { signin: 'Signing in…', pending: 'Starting…', cancelled: 'Cancelled', failed: 'Launch failed' };
    const signInNeeded = state.canSignIn && !hasLogin(profile);
    setText(view.status, messages[launch] || (signInNeeded ? 'Sign-in needed' : 'Not running'));
    const active = launch === 'pending' || launch === 'signin';
    view.status.dataset.tone = active ? 'wait' : launch === 'failed' ? 'bad' : '';
    view.root.dataset.launched = String(active);
    view.start.disabled = current?.state === 'pending' || current?.state === 'signin';
    view.start.title = view.start.disabled ? 'Wait for the current start or sign-in to finish.' : '';
    setText(view.startLabel, launch === 'signin' ? 'Signing in…' : active ? 'Starting…' : launch === 'failed' ? 'Retry' : 'Start');
  });
}

async function launchProfile(name) {
  let profile = state.profiles.find((item) => item.name === name);
  if (!profile || launchRequest || state.launch?.state === 'pending') return;
  if (!state.nativePrompt) return toast('Restart the dashboard server to enable macOS sign-in.', 'bad');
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
    toast(saved ? `Starting ${name}. It appears here once it is running.`
      : `Preparing ${name}. Complete the private macOS prompt when it appears.`);
  } catch (error) {
    toast(`${name}: ${errorText(error)}`, 'bad');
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
  const edit = element('button', 'tile-edit');
  edit.type = 'button';
  edit.title = 'Edit account';
  edit.append(svgUse('#i-edit', 'icon'));
  edit.addEventListener('click', () => {
    const profile = findClient(id) && profileFor(findClient(id));
    if (profile) editProfile(profile.name);
  });
  root.append(main, edit, toggle);
  tileObserver.observe(root);
  return { root, main, image, pattern, note, art, edit, name, status, meta, usage, toggle, use: icon.firstChild, shownAt: 0 };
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
  view.note.title = note;
  view.note.dataset.error = String(rendering && Boolean(failure));
  setArt(view.art, clientPlace(client));
  setText(view.note.lastChild, note);

  setText(view.name, client.name);
  view.name.title = client.name;
  view.edit.hidden = !profileFor(client);
  view.edit.setAttribute('aria-label', `Edit ${client.name}`);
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
    setText($('stage-empty-title'), failure ? 'Preview unavailable' : 'Waiting for preview');
    setText($('stage-empty-text'), failure ? failure.message : '');
  } else if (!frame) {
    setText($('stage-empty-title'), client.mode ? 'Preview is off' : 'Client is starting');
    setText($('stage-empty-text'), client.mode
      ? 'Show the preview to watch, or take control to play.' : '');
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
  let text = 'View only';
  if (live) text = state.lastInput || 'Mouse · WASD · Space · Esc to release';
  else if (state.control) text = 'Paused · Click preview to resume';
  setText(status, text);
  for (const button of $('keypad').children) {
    button.disabled = !state.control;
    button.dataset.held = String(heldKeys.has(button.dataset.key));
  }
}

function renderPanels(client) {
  const working = busy.has(client.id);
  const place = clientPlace(client);
  const mode = isRendering(client) ? 'CPU render' : 'Minimal';
  setArt($('focus-art'), place);
  setArt($('stage-art'), place);
  setText($('focus-game'), [place && gameName(place),
    client.mode && `${mode} at ${client.fps} FPS${client.parked ? ', parked' : ''}`].filter(Boolean).join(' · '));
  $('focus-edit').hidden = !profileFor(client);
  $('focus-preview').disabled = working || Boolean(state.control);
  setText($('focus-preview-label'), isRendering(client) ? 'Hide preview' : 'Show preview');
  $('focus-preview-icon').setAttribute('href', isRendering(client) ? '#i-eye-off' : '#i-eye');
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
$('focus-preview').addEventListener('click', () => {
  const client = selected();
  if (client && !state.control) applySettings(client.id, isRendering(client) ? SAVER : PREVIEW);
});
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
    stopControl();
    renderInput();
    return;
  }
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
    matchesShown = [byPlace.get(raw) || { name: 'Use custom Place ID', place: raw },
      ...matchesShown.filter(game => game.place !== raw)];
  } else if (raw) {
    matchesShown.sort((a, b) => Number(normalizeGame(b.name).startsWith(query))
      - Number(normalizeGame(a.name).startsWith(query)));
  }
  setText($('match-count'), raw ? matchesShown.length + ' results' : 'Top playing now · ' + games.length);
  picker.replaceChildren(...matchesShown.map((game, index) => {
    const row = element('div', 'game-row');
    row.id = 'game-' + game.place;
    row.setAttribute('role', 'option');
    row.setAttribute('aria-selected', 'false');
    row.append(cover(game), gameInfo(game), element('small', 'rank', game.rank ? '#' + game.rank : 'Custom'));
    row.onmousedown = event => event.preventDefault();
    row.onclick = () => selectGame(game);
    return row;
  }));
  picker.scrollTop = 0;
  if (!matchesShown.length) picker.append(element('div', 'no-games', 'No games found. Try a shorter name or a numeric Place ID.'));
  highlight(matchesShown.length ? 0 : -1, false);
}

function selectGame(game) {
  placeInput.value = game.place;
  gameSearch.value = game.rank ? game.name : game.place;
  gameSearch.setCustomValidity('');
  $('chosen-game').replaceChildren(cover(game), gameInfo(byPlace.get(game.place) ||
    { name: 'Custom game', place: game.place }), svgUse('#i-check', 'icon check'));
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
    ? 'Labels and Place IDs stay in this browser. Removing an account also deletes its saved sign-in.'
    : 'Only labels and Place IDs stay in this browser. Start opens a private macOS sign-in prompt. The client then runs in the background.');
  if (!show) return;
  const login = findLogin(loginUser);
  const ready = login && !login.expired;
  setText($('login-status'), signInWaiter ? 'Finish signing in in the Roblox window.'
    : ready ? `Signed in as ${login.name}` : loginUser ? 'This account needs a new sign-in.' : 'Not signed in yet');
  $('login-status').dataset.tone = signInWaiter ? 'wait' : ready ? 'good' : '';
  setText($('login-start'), ready ? 'Use another account' : 'Sign in with Roblox');
  $('login-start').className = `button${ready ? '' : ' primary'}`;
  $('login-start').disabled = Boolean(signInWaiter);
  const free = loginUser ? [] : state.accounts.filter((account) => !profileUsing(account.id));
  $('login-choices').hidden = !free.length;
  const key = free.map((account) => `${account.id} ${account.name} ${account.expired}`).join();
  if ($('login-choices').dataset.key === key) return; // Keep focus while the list refreshes.
  $('login-choices').dataset.key = key;
  $('login-choices').replaceChildren(element('span', 'muted', 'Saved, not in your list:'), ...free.map((account) => {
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
  setText($('editor-title'), 'Add account');
  setText($('save-profile'), 'Save account');
  $('save-another').hidden = false;
  $('remove-profile').hidden = true;
  $('profile-name').readOnly = false;
  setText($('name-hint'), 'Letters, numbers, underscores and hyphens.');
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
  setText($('editor-title'), `Edit ${name}`);
  setText($('save-profile'), 'Save changes');
  $('save-another').hidden = true;
  $('remove-profile').hidden = false;
  $('profile-name').value = name;
  if (isRunning(name)) { // The running client keeps the label it started with.
    $('profile-name').readOnly = true;
    setText($('name-hint'), 'Shut down this client to rename it. A new game applies the next time you start it.');
  }
  selectGame(byPlace.get(profile.place) || { place: profile.place });
  $('profiles').showModal();
  gameSearch.focus();
}

const countAccounts = (count) => `${count} ${count === 1 ? 'account' : 'accounts'}`;

function openBulkAssign() {
  if (!state.picked.size) return;
  stopControl();
  resetProfile();
  assigning = [...state.picked].sort((a, b) => compareNames({ name: a }, { name: b }));
  setText($('editor-title'), `Assign a game to ${countAccounts(assigning.length)}`);
  setText($('bulk-names'), assigning.join(', '));
  $('bulk-names').hidden = false;
  $('name-field').hidden = $('profile-name').disabled = true;
  renderLogin();
  $('save-another').hidden = true;
  setText($('save-profile'), 'Assign game');
  $('profiles').showModal();
  gameSearch.focus();
}

async function assignGame(place) {
  const names = new Set(assigning);
  const count = countAccounts(names.size);
  const label = byPlace.get(place)?.name || `Place ID ${place}`;
  const confirmed = await confirmAction({
    title: `Assign to ${count}?`,
    text: `${label} replaces the saved game for ${count}. Nothing will start.`,
    accept: `Assign to ${count}`, cancel: 'Go back',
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
    profileMessage('Unable to save. Allow local storage in this browser.');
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
    gameSearch.setCustomValidity('Choose a game or enter a numeric Place ID.');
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
      profileMessage(`${name} is already saved. Choose another label.`);
      $('profile-name').focus();
      return;
    }
    const twin = loginUser && others.find((profile) => profile.user === loginUser);
    if (twin) return profileMessage(`This Roblox account is already saved as ${twin.name}.`);
    saveProfiles([{ name, place, ...(loginUser && { user: loginUser }) }, ...others]);
  } catch {
    profileMessage('Unable to save. Allow local storage in this browser.');
    return;
  }
  if (addAnother) {
    resetProfile();
    selectGame(byPlace.get(place) || { place });
    profileMessage(state.canSignIn ? `Saved ${name}. Sign in to the next account.` : `Saved ${name}. Enter the next label.`);
    (state.canSignIn ? $('login-start') : $('profile-name')).focus();
    return;
  }
  $('profiles').close();
  if (!isRunning(name) && !accountViews.has(name)) resetFilters();
  revealAccount(name);
  toast(`Saved ${name}`);
}

async function removeProfile() {
  const name = editing;
  const user = state.canSignIn && state.profiles.find((profile) => profile.name === name)?.user;
  if (user) {
    const confirmed = await confirmAction({
      title: `Remove ${name}?`,
      text: 'This deletes its saved sign-in from this Mac. It does not sign the account out of Roblox. Do that in Roblox settings.',
      accept: 'Remove', cancel: 'Keep', danger: true,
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
    profileMessage('Unable to update browser storage.');
    return;
  }
  $('profiles').close();
  toast(`Removed ${name} from this browser.`, '', removed && !user && { label: 'Undo', run: () => restoreProfile(removed) });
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
