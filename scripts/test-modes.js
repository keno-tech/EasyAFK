// Reads the game's banner from real pictures, and checks when idle accounts are looked at. Run: node --test scripts/test-modes.js
'use strict';
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const { inflateSync } = require('node:zlib');

const SOURCE = readFileSync(path.join(__dirname, '../dashboard/modes.js'), 'utf8');
const PLACE = '127888232241302';
const MINUTE = 60000;

/** The page around modes.js, with accounts that do as they are told. */
function load({ page = true, saved = null } = {}) {
  const world = {
    now: 1e12, asked: [], drawn: 0, answer: () => 'raid', stored: saved, busy: new Set(), startQueue: [], launchRequest: null,
    document: { hidden: false }, PREVIEW: { fps: 5 },
    state: { clients: [], control: null, taking: false, launch: null }, Blob,
    clientPlace: (client) => client.place, isRendering: (client) => client.mode === 'cpu-render',
    formatTime: () => '16:20', setText: (node, text) => { node.text = text; }, render: () => { world.drawn += 1; },
    api: async ({ op, id }) => {
      world.asked.push(`${op} ${id}`);
      const mode = world.answer(id);
      if (mode instanceof Error) throw mode;
      return mode === 'busy' ? { busy: true } : new Blob([mode || '']);
    },
    localStorage: { getItem: () => world.stored, setItem: (_, text) => { world.stored = text; } },
  };
  world.findClient = (id) => world.state.clients.find((client) => client.id === id) || null;
  world.Date = { now: () => world.now };
  if (page) Object.assign(world, { modes: {}, raids: { note: () => null } });
  vm.createContext(world);
  vm.runInContext(`${SOURCE}\n${page ? 'readPicture = async (blob) => (await blob.text()) || null;' : ''}
    this.inner = { readBanner, learn, known };`, world);
  return world;
}

const idle = (id, more = {}) => ({ id, place: PLACE, state: 'in_game', mode: 'minimal', fps: 1, ...more });
const settle = () => new Promise((done) => { setTimeout(done, 5); });
const tag = (world, id) => {
  const node = { dataset: {} };
  world.modes.draw(node, world.findClient(id));
  return node.hidden ? null : node.text;
};

/** Like the browser's ImageData, whose size is not copied with its other properties. */
class CanvasPicture {
  #width;
  constructor(data, width) {
    this.data = data;
    this.#width = width;
  }
  get width() { return this.#width; }
}

/** An 8-bit RGB PNG as canvas data. The pictures were saved from a browser, which decodes colours in its own way. */
function picture(name) {
  const file = readFileSync(path.join(__dirname, 'banners', `${name}.png`));
  const width = file.readUInt32BE(16);
  const height = file.readUInt32BE(20);
  assert.deepEqual([...file.subarray(24, 29)], [8, 2, 0, 0, 0]);
  const parts = [];
  for (let at = 8; at < file.length; at += 12 + file.readUInt32BE(at)) {
    if (file.toString('latin1', at + 4, at + 8) === 'IDAT') parts.push(file.subarray(at + 8, at + 8 + file.readUInt32BE(at)));
  }
  const raw = inflateSync(Buffer.concat(parts));
  const line = width * 3;
  const rgb = Buffer.alloc(line * height);
  const paeth = (a, b, c) => {
    const [pa, pb, pc] = [Math.abs(b - c), Math.abs(a - c), Math.abs(a + b - 2 * c)];
    return pa <= pb && pa <= pc ? a : pb <= pc ? b : c;
  };
  for (let y = 0; y < height; y += 1) for (let x = 0; x < line; x += 1) {
    const at = y * line + x;
    const a = x >= 3 ? rgb[at - 3] : 0;
    const b = y ? rgb[at - line] : 0;
    const c = x >= 3 && y ? rgb[at - line - 3] : 0;
    rgb[at] = raw[y * (line + 1) + 1 + x] + [0, a, b, (a + b) >> 1, paeth(a, b, c)][raw[y * (line + 1)]];
  }
  const data = new Uint8ClampedArray(width * height * 4).fill(255);
  for (let at = 0; at < width * height; at += 1) data.set(rgb.subarray(at * 3, at * 3 + 3), at * 4);
  return new CanvasPicture(data, width);
}

const paint = (image, [left, top, right, bottom], colour) => {
  const data = image.data.slice();
  for (let y = top; y < bottom; y += 1) for (let x = left; x < right; x += 1) data.set(colour, (y * image.width + x) * 4);
  return new CanvasPicture(data, image.width);
};
const NAVY = [45, 32, 85];
const withoutButtons = (image) => paint(image, [0, 100, 400, 200], NAVY); // Only the words are left.
/** Other marks of the same colours in every place with a text, as in a language this never saw. */
const translate = (image) => [[60, 24, 340, 58], [2, 62, 110, 86], [132, 60, 228, 84], [0, 110, 100, 128], [66, 110, 180, 128],
  [206, 110, 340, 128], [36, 160, 176, 180], [206, 162, 348, 180]].reduce((from, [left, top, right, bottom]) => {
  const data = from.data.slice();
  const dots = right - left;
  for (let y = top; y < bottom; y += 1) for (let x = 0; x < dots; x += 1) {
    const at = (y * from.width + left + ((x * 37) % dots)) * 4;
    data.set(from.data.subarray(at, at + 4), (y * from.width + left + x) * 4);
  }
  return new CanvasPicture(data, from.width);
}, image);

test('the banner names the mode', () => {
  const { readBanner } = load({ page: false }).inner;
  assert.equal(readBanner(picture('raid')), 'raid');
  assert.equal(readBanner(picture('infinite')), 'infinite');
  assert.equal(readBanner(picture('infinite-jump')), 'infinite');
  assert.equal(readBanner(picture('infinite-edge')), 'infinite');
  assert.equal(readBanner(picture('raid-cleared')), 'raid'); // Darkened behind the result.
  assert.equal(readBanner(picture('infinite-welcome')), 'infinite'); // Darker still, behind the message after a rejoin.
});

test('the buttons under the banner name the mode in every language', () => {
  const { readBanner } = load({ page: false }).inner;
  const modes = { raid: 'raid', 'raid-trade': 'raid', 'raid-warning': 'raid', infinite: 'infinite', 'infinite-jump': 'infinite',
    'infinite-edge': 'infinite', story: 'other', 'boss-rush': 'other', dummy: 'other' };
  for (const [name, mode] of Object.entries(modes)) {
    assert.equal(readBanner(picture(name)), mode, name);
    assert.equal(readBanner(translate(picture(name))), mode, `${name} in another language`);
  }
});

test('the words name the mode when the buttons are covered', () => {
  const { readBanner } = load({ page: false }).inner;
  assert.equal(readBanner(withoutButtons(picture('raid'))), 'raid');
  for (const name of ['infinite', 'infinite-jump', 'infinite-edge']) assert.equal(readBanner(withoutButtons(picture(name))), 'infinite');
});

test('a darkened banner is read, but never guessed', () => {
  const { readBanner } = load({ page: false }).inner;
  const darken = (image) => new CanvasPicture(image.data.map((value) => value * 0.4), image.width);
  assert.equal(readBanner(darken(picture('infinite'))), 'infinite');
  assert.equal(readBanner(darken(paint(picture('infinite'), [2, 62, 110, 86], NAVY))), null); // A message covers the small line.
});

test('nothing is guessed when the banner is covered or empty', () => {
  const { readBanner } = load({ page: false }).inner;
  assert.equal(readBanner(picture('covered')), null);
  assert.equal(readBanner(withoutButtons(paint(picture('infinite'), [60, 24, 340, 58], NAVY))), null);
});

test('the buttons name the mode while a message covers the banner', () => {
  const { readBanner } = load({ page: false }).inner;
  const message = (image) => paint(image, [0, 0, 400, 82], [35, 38, 45]);
  assert.equal(readBanner(message(picture('raid'))), 'raid');
  assert.equal(readBanner(message(picture('infinite'))), 'infinite');
  assert.equal(readBanner(message(picture('story'))), null); // Without its name it could be a raid in another language.
  assert.equal(readBanner(message(picture('raid-cleared'))), null);
});

test('a banner this does not know is another mode, also one with waves but no best wave', () => {
  const { readBanner } = load({ page: false }).inner;
  assert.equal(readBanner(withoutButtons(paint(picture('raid'), [96, 24, 180, 58], NAVY))), 'other'); // Only BOSS is left.
  assert.equal(readBanner(withoutButtons(paint(picture('infinite'), [18, 62, 110, 96], NAVY))), 'other');
});

test('idle accounts are looked at once, one at a time, and again much later', async () => {
  const world = load();
  world.state.clients = [idle('a'), idle('b')];
  world.answer = (id) => (id === 'a' ? 'raid' : 'infinite');
  world.modes.update();
  world.modes.update();
  assert.deepEqual(world.asked, ['look a']);
  await settle();
  world.modes.update();
  await settle();
  assert.deepEqual([tag(world, 'a'), tag(world, 'b')], ['Raid boss', 'Infinite']);
  world.now += 14 * MINUTE;
  world.modes.update();
  assert.equal(world.asked.length, 2);
  world.now += MINUTE;
  world.modes.update();
  assert.equal(world.asked.length, 3);
});

test('nobody is looked at while somebody plays, or in another game', () => {
  const world = load();
  const refuses = (change, undo) => {
    change();
    world.modes.update();
    assert.deepEqual(world.asked, []);
    undo?.();
  };
  world.state.clients = [idle('a')];
  refuses(() => { world.state.control = {}; }, () => { world.state.control = null; });
  refuses(() => { world.document.hidden = true; }, () => { world.document.hidden = false; });
  refuses(() => { world.state.clients = [idle('a'), idle('b', { mode: 'cpu-render', fps: 60 })]; });
  refuses(() => { world.state.clients = [idle('a', { place: '1818' }), idle('b', { state: 'joining' }), idle('c', { demo: true }), idle('d', { rejoin: {} })]; });
  world.state.clients = [idle('a'), idle('b', { mode: 'cpu-render', fps: 5 })]; // A preview may stay on.
  world.modes.update();
  assert.deepEqual(world.asked, ['look a']);
});

test('a picture on screen is read for free, and checked once more after somebody lets go', async () => {
  const world = load();
  world.state.clients = [idle('a', { mode: 'cpu-render', fps: 60 })];
  world.modes.observe('a', new Blob(['infinite']));
  world.modes.observe('a', new Blob(['raid'])); // Too soon to read again.
  await settle();
  assert.equal(tag(world, 'a'), 'Infinite');
  world.state.clients = [idle('a')];
  world.modes.update();
  assert.deepEqual(world.asked, []);
  world.now += MINUTE;
  world.modes.update();
  await settle();
  assert.equal(tag(world, 'a'), 'Raid boss');
});

test('a covered banner keeps the tag for a while, and is tried less and less often', async () => {
  const world = load();
  world.state.clients = [idle('a')];
  world.modes.update();
  await settle();
  world.answer = () => null;
  const start = world.now;
  while (world.now - start < 60 * MINUTE) {
    world.now += MINUTE;
    if (world.now - start === 44 * MINUTE) assert.equal(tag(world, 'a'), 'Raid boss');
    world.modes.update();
    await settle();
  }
  assert.equal(tag(world, 'a'), null);
  assert.equal(world.asked.length, 8); // At 0, 15, 16, 18, 22, 30, 45 and 60 minutes.
});

test('an unknown banner has to be seen twice', async () => {
  const world = load();
  world.state.clients = [idle('a')];
  world.answer = () => 'other';
  world.modes.update();
  await settle();
  assert.equal(tag(world, 'a'), null);
  world.now += MINUTE;
  world.modes.update();
  await settle();
  assert.equal(tag(world, 'a'), 'Other mode');
});

test('a failed look is not repeated at once', async () => {
  const world = load();
  world.state.clients = [idle('a')];
  world.answer = () => new Error('HTTP 400');
  world.modes.update();
  await settle();
  world.modes.update();
  assert.equal(world.asked.length, 1);
});

test('while another window looks, this one waits for its turn', async () => {
  const world = load();
  world.state.clients = [idle('a')];
  world.answer = () => 'busy';
  world.modes.update();
  await settle();
  world.answer = () => 'raid';
  world.modes.update();
  await settle();
  assert.equal(tag(world, 'a'), 'Raid boss');
});

test('an account that left its game is looked at again', async () => {
  const world = load();
  world.state.clients = [idle('a')];
  world.modes.update();
  await settle();
  world.state.clients = [idle('a', { state: 'disconnected' })];
  world.modes.update();
  assert.equal(tag(world, 'a'), null);
  world.state.clients = [idle('a')];
  world.modes.update();
  assert.equal(world.asked.length, 2);
});

test('what is known survives a reload, and damaged storage does not matter', async () => {
  const first = load();
  first.state.clients = [idle('a')];
  first.modes.update();
  await settle();
  const second = load({ saved: first.stored });
  second.state.clients = [idle('a')];
  second.modes.update();
  assert.deepEqual(second.asked, []);
  assert.equal(tag(second, 'a'), 'Raid boss');
  for (const saved of ['{', '[1]', '{"a":{"mode":"<b>","seen":1,"next":1,"tries":0}}', '{"a":null}']) {
    const world = load({ saved });
    world.state.clients = [idle('a')];
    world.modes.update();
    assert.deepEqual(world.asked, ['look a'], saved);
  }
});

test('an account the server keeps in a raid needs no look of its own', async () => {
  const world = load();
  world.state.clients = [idle('a', { raid: { phase: 'in', seen_s: 60 } }), idle('b', { raid: { phase: 'going', seen_s: null } })];
  world.modes.update();
  await settle();
  assert.deepEqual(world.asked, ['look b']);
  assert.equal(tag(world, 'a'), 'Raid boss');
  world.raids.note = () => ({ text: 'Raid problem', mode: 'problem', title: 'Why' });
  assert.equal(tag(world, 'a'), 'Raid problem');
});
