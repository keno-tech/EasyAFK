'use strict';

/* What each account is doing in Anime Pixel Legends. The game shows it only in the banner at the top of its picture.
   Pictures that are on screen anyway are read for free. An idle account draws one now and then, never while somebody
   is steering. app.js calls the functions assigned to modes at the end. */

const MODES_KEY = 'easyafk.modes.v1';
const PIXEL_LEGENDS = '127888232241302';
const MODE_NAMES = Object.freeze({ raid: 'Raid boss', infinite: 'Infinite', other: 'Other mode' });
const READ_EVERY_MS = 3000;
const MINUTE_MS = 60000;
const LOOK_AGAIN_MS = 15 * MINUTE_MS;
const LEFT_ALONE_MS = MINUTE_MS; // After somebody lets go. They may have changed the mode with their last click.
const FORGET_MS = 45 * MINUTE_MS; // A menu can cover the banner. After this long nobody knows any more.

/* ---------- Reading the banner ---------- */

const BANNER = Object.freeze({ x: 440, y: 0, width: 400, height: 200 }); // In a picture of 1280 by 720.
const TITLE = Object.freeze({ left: 60, right: 340, top: 26, bottom: 56 });
const SHADOW = 6; // Letters have a dark edge.
// The upper edges of the buttons, above their text: left, top, right, bottom. They never move.
const BUTTONS = Object.freeze({
  pause: [0, 104, 100, 109], // Only Infinite has it.
  speedAfterPause: [145, 104, 260, 109],
  speed: [70, 104, 180, 109],
  leave: [34, 153, 178, 158],
  besideLeave: [206, 153, 350, 158],
  giveUp: [122, 157, 276, 161], // Alone in the middle
  besideGiveUp: [[50, 157, 95, 161], [305, 157, 350, 161]],
});
const RAGE = Object.freeze([132, 60, 228, 84]); // The middle of the small line
const RAGE_DOTS = 40;
const NAME_DOTS = 100;
const SURE_RAGE_DOTS = 90;
const FILLED = 0.85;
const DETAIL_WIDTH = 92; // Enough of the small line under the title for its first word.
// The button under a raid's banner. It names the mode while a Roblox message covers the banner.
const LEAVE = Object.freeze({ left: 57, right: 153, top: 164, bottom: 173 });
// LEAVE RAID in white dots, one row of 96 per line. The button never moves.
const LEAVE_DOTS = Object.freeze([
  'c07f83860cff0007f0781fdf',
  'c0e006860cc000061048060c',
  'c0600cc60cc0000e18cc061c',
  'c0e018760cc0000e1986061c',
  'c0e018760cc0000e1986060c',
  'c0ff1873b8fe000e3986060c',
  'c0e01ff1f0c0000fe1fe061c',
  'c0e01870e0c0000ef186060c',
  'c0e01870e0c0000e7186061c',
]);
const LEAVE_ALIKE = 0.7;
const NAVY_SHARE = 0.4;
const BANNER_BLUE = 85; // The blue of the banner's background, and the range in which it counts as darkened.
const DIM_BELOW = 65;
const DARKEST = 20;
const BRIGHTER = 1.3; // Text loses more than the background when it is darkened.
const BANNER_END = 96; // Nothing of the banner is lower than this.
// The game's letters are 8 dots wide, the last one empty, and 7 high. A small text is not always scaled the same.
const ACROSS = 8;
const DOWN = 7;
const TITLE_WIDTHS = Object.freeze([20.6, 20.8, 21, 21.2, 21.4]); // Of one letter, in pixels
const DETAIL_WIDTHS = Object.freeze([8.4, 8.6, 8.8, 9, 9.2, 9.4]);
const LETTER_ALIKE = 0.68;
const WORD_ALIKE = 0.78;
const LETTERS = Object.freeze({
  R: [0xfc, 0xc4, 0xc4, 0xce, 0xf8, 0xd8, 0xcc],
  A: [0x30, 0x68, 0xc6, 0xc6, 0xfe, 0xc6, 0xc6],
  I: [0x7c, 0x31, 0x30, 0x30, 0x30, 0x30, 0x7c],
  D: [0xf8, 0x88, 0x8c, 0x8c, 0x8c, 0x88, 0xf0],
  B: [0xf8, 0x8d, 0x89, 0xf9, 0x8d, 0x8d, 0xf8],
  O: [0xf8, 0x89, 0x8d, 0x88, 0x88, 0x89, 0xf8],
  S: [0xf0, 0x90, 0x80, 0xf8, 0x0c, 0x08, 0xf8],
  W: [0xc2, 0xc6, 0xd6, 0xfe, 0xfe, 0xee, 0xc6],
  V: [0x42, 0x42, 0x42, 0x66, 0x7c, 0x18, 0x00],
  E: [0x7e, 0xc0, 0xc0, 0xe0, 0xc0, 0xc0, 0xfe],
  T: [0xfe, 0x18, 0x18, 0x18, 0x18, 0x18, 0x18],
});

const isNavy = (r, g, b) => r >= 28 && r <= 80 && g <= 60 && b >= 60 && b <= 125 && b > r + 15;
const isGold = (r, g, b) => r > 165 && g > 130 && r - b > 80;
const isWhite = (r, g, b) => r > 185 && g > 185 && b > 185;
const isLilac = (r, g, b) => b > 125 && r > 110 && g > 100 && b > g;
const isRed = (r, g, b) => r > 150 && g < 110 && b < 115 && r - g > 75;
const isEmber = (r, g, b) => r > 150 && r - b > 70 && g < 150 && r - g > 45;
const isGreen = (r, g, b) => g > 120 && g - r > 50 && g - b > 40;
const isBlue = (r, g, b) => b > 170 && b - r > 90 && g > 100 && g < b - 40;
const isPurple = (r, g, b) => b > 170 && r > 95 && r - g > 20 && b - r > 45;
const isGrey = (r, g, b) => r > 70 && r < 125 && g > 65 && g < 115 && b > 90 && b < 150 && b > r;

/** Which dots of an area have a colour, and how many of them. */
function mask({ data, width }, area, wanted) {
  const columns = area.right - area.left;
  const rows = area.bottom - area.top;
  const dots = new Uint8Array(columns * rows);
  let count = 0;
  for (let y = 0; y < rows; y += 1) for (let x = 0; x < columns; x += 1) {
    const at = ((y + area.top) * width + x + area.left) * 4;
    if (wanted(data[at], data[at + 1], data[at + 2])) {
      dots[y * columns + x] = 1;
      count += 1;
    }
  }
  return { dots, columns, rows, share: count / dots.length };
}

/** Where the text in a mask is: its tallest line, and the columns that have dots there. */
function findText({ dots, columns, rows }) {
  const inRow = (y) => dots.subarray(y * columns, (y + 1) * columns).reduce((sum, dot) => sum + dot, 0);
  let line = { top: 0, bottom: 0 };
  for (let y = 0, top = -1; y <= rows; y += 1) {
    const filled = y < rows && inRow(y) >= 3;
    if (filled && top < 0) top = y;
    if (!filled && top >= 0) {
      if (y - top > line.bottom - line.top) line = { top, bottom: y };
      top = -1;
    }
  }
  const inColumn = (x) => {
    let sum = 0;
    for (let y = line.top; y < line.bottom; y += 1) sum += dots[y * columns + x];
    return sum;
  };
  let left = 0;
  let right = columns;
  while (left < right && inColumn(left) < 2) left += 1;
  while (right > left && inColumn(right - 1) < 2) right -= 1;
  return { ...line, left, right };
}

/** How much of each of a letter's dots is filled, between 0 and 1. */
function shrink({ dots, columns }, { top, bottom }, left, width) {
  const filled = new Float32Array(ACROSS * DOWN);
  const seen = new Float32Array(ACROSS * DOWN);
  for (let y = top; y < bottom; y += 1) for (let x = Math.max(0, Math.round(left)); x < Math.min(columns, Math.round(left + width)); x += 1) {
    const across = Math.min(ACROSS - 1, Math.max(0, Math.floor(((x + 0.5 - left) / width) * ACROSS)));
    const at = Math.floor(((y + 0.5 - top) / (bottom - top)) * DOWN) * ACROSS + across;
    filled[at] += dots[y * columns + x];
    seen[at] += 1;
  }
  return filled.map((sum, at) => (seen[at] ? sum / seen[at] : 0));
}

function likeness(cells, rows) {
  const off = cells.reduce((sum, cell, at) => sum
    + Math.abs(cell - ((rows[Math.floor(at / ACROSS)] >> (ACROSS - 1 - (at % ACROSS))) & 1)), 0);
  return 1 - off / cells.length;
}

/** How well a word fits at one place and size, or 0 as soon as one letter does not. */
function wordFit(area, text, word, left, width) {
  let sum = 0;
  for (let at = 0; at < word.length; at += 1) {
    if (word[at] === ' ') continue;
    const score = likeness(shrink(area, text, left + at * width, width), LETTERS[word[at]]);
    if (score < LETTER_ALIKE) return 0;
    sum += score;
  }
  return sum / word.replaceAll(' ', '').length;
}

/** True if a text starts with a word. */
const startsWith = (area, text, word, widths) => widths.some((width) => [0, -1, 1]
  .some((shift) => wordFit(area, text, word, text.left + shift, width) >= WORD_ALIKE));

/** The game darkens everything behind a message, such as the result of a raid. Returns how much, 1 for not at all. */
function dimming({ data, width }) {
  const blues = [];
  for (let y = TITLE.top; y < TITLE.bottom; y += 3) for (let x = TITLE.left; x < TITLE.right; x += 5) blues.push(data[(y * width + x) * 4 + 2]);
  const middle = blues.sort((a, b) => a - b)[blues.length >> 1];
  return middle >= DIM_BELOW || middle < DARKEST ? 1 : BANNER_BLUE / middle;
}

/** Where the small line starts. The banner jumps with every new wave, so its edges are looked for from the title. */
function findDetail(image, titleLeft, titleBottom) {
  const navy = (left, right, top, bottom) => mask(image, { left, right, top, bottom }, isNavy).share;
  let left = titleLeft - SHADOW; // Followed between the two lines, where only the banner's background is.
  while (left > 0 && navy(left - 1, left, titleBottom + 2, titleBottom + 10) >= 0.5) left -= 1;
  let bottom = BANNER_END;
  while (bottom > titleBottom && navy(left, titleLeft - SHADOW, bottom - 1, bottom) < 0.6) bottom -= 1;
  const top = titleBottom + 4;
  return bottom - top >= 10 ? { left: Math.max(0, left - 1), right: left - 1 + DETAIL_WIDTH, top, bottom } : null;
}

const brighten = ({ data, width }, gain) => ({ data: Uint8ClampedArray.from(data, (value) => value * gain), width });

/** True if almost all of an area has a colour. */
const filled = (image, [left, top, right, bottom], wanted) => mask(image, { left, right, top, bottom }, wanted).share >= FILLED;
const countOf = (image, [left, top, right, bottom], wanted) => mask(image, { left, right, top, bottom }, wanted).dots
  .reduce((sum, dot) => sum + dot, 0);

/** The mode by the buttons under the banner, whatever language they are in. dashboard/raidscreen.py has the same rules. */
function readButtons(image) {
  if (filled(image, BUTTONS.pause, isPurple) && filled(image, BUTTONS.speedAfterPause, isBlue)) return 'infinite';
  if (!filled(image, BUTTONS.speed, isBlue)) return null;
  const leave = filled(image, BUTTONS.leave, isRed) && [isGreen, isGrey].some((wanted) => filled(image, BUTTONS.besideLeave, wanted));
  const ember = countOf(image, RAGE, isEmber); // How angry the boss is. The story has a name there.
  if (ember >= SURE_RAGE_DOTS || (leave && ember + countOf(image, RAGE, isGold) >= RAGE_DOTS)) return 'raid';
  if (leave) return countOf(image, RAGE, isLilac) >= NAME_DOTS ? 'other' : null;
  const wide = BUTTONS.besideGiveUp.some(([left, top, right, bottom]) => mask(image, { left, right, top, bottom }, isRed).share > 0.1);
  return !wide && filled(image, BUTTONS.giveUp, isRed) ? 'other' : null;
}

/** The mode in a banner of normal brightness. */
function readTitle(image) {
  if (mask(image, TITLE, isNavy).share < NAVY_SHARE) return null; // Covered by a menu or a message.
  const title = mask(image, TITLE, isGold);
  const text = findText(title);
  if (text.bottom - text.top < 14 || text.right - text.left < 40) return null;
  if (startsWith(title, text, 'RAID BOSS', TITLE_WIDTHS)) return 'raid';
  if (!startsWith(title, text, 'WAVE', TITLE_WIDTHS)) return 'other';
  // Story has waves too. Only Infinite shows the best one.
  const area = findDetail(image, TITLE.left + text.left, TITLE.top + text.bottom);
  const detail = area && mask(image, area, isLilac);
  return detail && startsWith(detail, findText(detail), 'BEST', DETAIL_WIDTHS) ? 'infinite' : 'other';
}

/** True if most of the dots of LEAVE RAID are there, and few others. */
function showsLeave(image) {
  const { dots, columns } = mask(image, LEAVE, isWhite);
  let both = 0;
  let either = 0;
  LEAVE_DOTS.forEach((row, y) => {
    for (let x = 0; x < columns; x += 1) {
      const wanted = (parseInt(row[x >> 2], 16) >> (3 - (x % 4))) & 1;
      both += wanted & dots[y * columns + x];
      either += wanted | dots[y * columns + x];
    }
  });
  return both / either >= LEAVE_ALIKE;
}

/** The mode a picture shows, 'other' for a banner this does not know, or null if nothing names it. */
function readBanner(image) {
  const buttons = readButtons(image);
  if (buttons) return buttons;
  const gain = dimming(image);
  // Something in front may cover a part of a darkened banner, so an unknown one means nothing.
  const mode = gain === 1 ? readTitle(image) : [gain, gain * BRIGHTER]
    .map((more) => readTitle(brighten(image, more))).find((found) => found && found !== 'other');
  return mode || (showsLeave(image) ? 'raid' : null);
}

/* ---------- What is known about each account ---------- */

/** What is known after a picture was read. next is when an idle account is worth another look. */
function learn(before, mode, live, now) {
  const tries = live ? 0 : (before?.tries || 0) + 1;
  const wait = live ? LEFT_ALONE_MS : Math.min(LOOK_AGAIN_MS, MINUTE_MS * 2 ** (tries - 1));
  // One odd picture must not put a wrong tag on an account, so an unknown banner has to be seen twice.
  const sure = mode && (mode !== 'other' || before?.last === 'other');
  if (!sure) return { mode: before?.mode || null, seen: before?.seen || 0, last: mode, next: now + wait, tries };
  return { mode, seen: now, last: mode, next: now + (live ? LEFT_ALONE_MS : LOOK_AGAIN_MS), tries: 0 };
}

const known = new Map(); // id -> { mode, seen, last, next, tries }
const lastRead = new Map(); // id -> when a picture on screen was last read
let looking = false;

const hasMode = (client) => !client.demo && client.state === 'in_game' && !client.rejoin && clientPlace(client) === PIXEL_LEGENDS;

function loadKnown() {
  try {
    const saved = JSON.parse(localStorage.getItem(MODES_KEY));
    for (const [id, item] of Object.entries(saved || {})) {
      if ((item?.mode === null || Object.hasOwn(MODE_NAMES, item?.mode)) && [item.seen, item.next, item.tries].every(Number.isFinite)) known.set(id, item);
    }
  } catch {
    // Blocked or unreadable. The accounts are looked at again.
  }
}

function saveKnown() {
  try {
    localStorage.setItem(MODES_KEY, JSON.stringify(Object.fromEntries(known)));
  } catch {
    // Storage is blocked. What is known lasts until the page closes.
  }
}

async function readPicture(blob) {
  const { x, y, width, height } = BANNER;
  const bitmap = await createImageBitmap(blob, x, y, width, height);
  try {
    const canvas = document.createElement('canvas');
    canvas.width = width;
    canvas.height = height;
    const context = canvas.getContext('2d', { willReadFrequently: true });
    context.drawImage(bitmap, 0, 0);
    return readBanner(context.getImageData(0, 0, width, height));
  } finally {
    bitmap.close();
  }
}

async function note(id, blob, live) {
  const mode = await readPicture(blob);
  const client = findClient(id);
  if (!client || !hasMode(client)) return;
  known.set(id, learn(known.get(id), mode, live, Date.now()));
  saveKnown();
  render();
}

/** Read a picture that is on screen anyway. */
function observe(id, blob) {
  const client = findClient(id);
  const now = Date.now();
  if (!client || !hasMode(client) || now - (lastRead.get(id) || 0) < READ_EVERY_MS) return;
  lastRead.set(id, now);
  note(id, blob, true).catch(() => {}); // A damaged frame. The next one is read instead.
}

/** A small preview may stay on. Anything faster means that somebody is playing, maybe in another window. */
const quiet = () => !document.hidden && !state.control && !state.taking && !startQueue.length && !launchRequest
  && state.launch?.state !== 'pending' && !busy.size
  && !state.clients.some((client) => isRendering(client) && client.fps > PREVIEW.fps);

/** Look at the idle account that has waited longest, if nobody needs the processor. */
async function lookAround() {
  if (looking || !quiet()) return;
  const now = Date.now();
  const due = (client) => known.get(client.id)?.next || 0;
  const [client] = state.clients.filter((item) => hasMode(item) && due(item) <= now).sort((a, b) => due(a) - due(b));
  if (!client) return;
  looking = true;
  try {
    const picture = await api({ op: 'look', id: client.id });
    if (picture instanceof Blob) await note(client.id, picture, false); // Otherwise another window is looking.
  } catch {
    // It was picked up, or an older server cannot look. Later is soon enough: nobody asked for this.
    known.set(client.id, learn(known.get(client.id), null, false, Date.now()));
  } finally {
    looking = false;
  }
}

/** The server also looks at accounts that should always raid. What it saw saves a look. */
function borrow(client) {
  if (client.raid?.phase !== 'in' || !hasMode(client)) return;
  const seen = Date.now() - client.raid.seen_s * 1000;
  const item = known.get(client.id);
  if (item && item.seen >= seen - READ_EVERY_MS) return;
  known.set(client.id, learn(item, 'raid', false, seen));
}

/** Runs after every status check. An account that left its game may come back doing something else. */
function update() {
  for (const id of [...known.keys()]) {
    const client = findClient(id);
    if (client && hasMode(client)) continue;
    known.delete(id);
    lastRead.delete(id);
  }
  state.clients.forEach(borrow);
  lookAround();
}

function draw(tag, client) {
  const note = raids.note(client);
  if (note) {
    tag.hidden = false;
    setText(tag, note.text);
    Object.assign(tag.dataset, { mode: note.mode });
    tag.title = note.title;
    return;
  }
  const item = client && hasMode(client) ? known.get(client.id) : null;
  const show = Boolean(item?.mode) && Date.now() - item.seen < FORGET_MS;
  tag.hidden = !show;
  if (!show) return;
  setText(tag, MODE_NAMES[item.mode]);
  tag.dataset.mode = item.mode;
  tag.title = `Seen in the game at ${formatTime(item.seen)}`;
}

if (typeof modes !== 'undefined') { // The test loads this file alone.
  loadKnown();
  Object.assign(modes, { observe, update, draw });
}
