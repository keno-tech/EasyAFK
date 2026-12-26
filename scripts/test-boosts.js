'use strict';
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = readFileSync(path.join(__dirname, '../dashboard/boosts.js'), 'utf8');

function panel() {
  const nodes = {};
  const $ = id => nodes[id] ??= { dataset: {}, addEventListener(type, fn) { this[type] = fn; } };
  const input = $('luck-minutes');
  Object.defineProperty(input, 'valueAsNumber', { get: () => Number(input.value) });
  input.reportValidity = () => input.valueAsNumber > 0;
  const place = '127888232241302';
  const client = { id: 'a', name: 'Tester', state: 'in_game', place };
  const requests = [];
  const world = {
    $, boosts: {}, busy: new Set(), document: {}, PIXEL_LEGENDS: place, clientPlace: c => c.place,
    selected: () => client, render: () => world.boosts.render(client), isRendering: () => false,
    setText: (node, text) => { node.text = text; }, formatTime: () => '14:00', toast() {},
    patchClient: (id, data) => { assert.equal(id, client.id); Object.assign(client, data); },
    api: async body => {
      requests.push({ ...body });
      return { luck: body.minutes ? { minutes: body.minutes, next_s: 0 } : null };
    },
  };
  vm.runInNewContext(source, world);
  return { $, input, client, requests, world, toggle: $('luck-on') };
}

test('opt in, edit the interval and switch off for a single account', async () => {
  const { client, toggle, input, requests, world } = panel();
  assert.equal(toggle.checked, false);
  assert.equal(input.value, '14');
  input.value = '21';
  input.change();
  world.render();
  assert.equal(input.value, '21');
  assert.equal(requests.length, 0);
  toggle.checked = true;
  await toggle.change();
  assert.equal(client.luck.minutes, 21);
  input.value = '14';
  input.change();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(client.luck.minutes, 14);
  toggle.checked = false;
  await toggle.change();
  assert.equal(client.luck, null);
  assert.deepEqual(requests, [{ op: 'luck', id: 'a', minutes: 21 }, { op: 'luck', id: 'a', minutes: 14 },
    { op: 'luck', id: 'a' }]);
});

test('invalid intervals send nothing and switching accounts restores their settings', async () => {
  const { $, input, toggle, requests, client, world } = panel();
  input.value = '0';
  toggle.checked = true;
  await toggle.change();
  assert.deepEqual(requests, []);
  assert.equal(toggle.checked, false);
  world.boosts.render({ ...client, id: 'b', luck: { minutes: 19, next_s: 55, last: 123 } });
  assert.equal(input.value, '19');
  assert.equal(toggle.checked, true);
  assert.match($('luck-status').text, /Last attempt.*Next check/);
  world.render();
  assert.equal(input.value, '14');
  assert.equal(toggle.checked, false);
  world.boosts.render({ ...client, place: '123' });
  assert.equal($('luck-panel').hidden, true);
  world.boosts.render({ ...client, demo: true });
  assert.equal($('luck-panel').hidden, true);
});
