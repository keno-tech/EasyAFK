'use strict';

/* The panel that keeps an account in a raid of Anime Pixel Legends. The server does the work, also while this page
   is closed. app.js calls the functions assigned to raids at the end. */

const RAID_DEFAULT = Object.freeze({ boss: 'siege-golem', difficulty: 'normal' }); // The easiest. The user picks the rest.
const RAID_PROBLEMS = Object.freeze({
  unknown: 'Could not read the game’s picture.',
  boss: 'This boss is not in the raid menu now.',
  refused: 'The game did not start this raid.',
  stuck: 'Could not get through the game’s menu.',
  falls: 'It keeps losing this raid. An easier one may work better.',
});

const canRaid = (client) => !client.demo && clientPlace(client) === PIXEL_LEGENDS;
const optionText = (select, value) => [...select.options].find((option) => option.value === value)?.text || value;
const raidName = ({ boss, difficulty }) => `${optionText($('raid-boss'), boss)}, ${optionText($('raid-difficulty'), difficulty)}`;
const inMinutes = (seconds) => (seconds >= 90 ? `${Math.round(seconds / 60)} minutes` : 'a minute');

function raidStatus(client) {
  const { raid } = client;
  if (!raid) return 'Off. After a disconnect the game puts this account in Infinite.';
  if (client.state !== 'in_game' || client.rejoin) return 'It goes to this raid once it is back in the game.';
  if (raid.phase === 'going') return 'Going to the raid now.';
  if (raid.phase === 'failed') return `${RAID_PROBLEMS[raid.reason] || RAID_PROBLEMS.unknown} It checks again in ${inMinutes(raid.again_s)}.`;
  if (raid.phase === 'in' && raid.reason === 'list') return 'In this raid, but easier than you chose. Roblox’s player list is stuck over the difficulty. The next time this account joins, it picks the right one.';
  if (raid.phase === 'in') return `Seen in a raid at ${formatTime(Date.now() - raid.seen_s * 1000)}. It checks every 10 minutes.`;
  if (isRendering(client) && client.fps > PREVIEW.fps) return 'It goes to this raid a few minutes after you let go.';
  return 'It goes to this raid soon.';
}

function renderRaid(client) {
  $('raid-panel').hidden = !canRaid(client);
  if ($('raid-panel').hidden) return;
  const working = busy.has(client.id);
  // While it is off, the lists keep what was picked for this account.
  if (client.raid || $('raid-panel').dataset.id !== client.id) {
    const { boss, difficulty } = client.raid || RAID_DEFAULT;
    for (const [id, value] of [['raid-boss', boss], ['raid-difficulty', difficulty]]) if (document.activeElement !== $(id) || !client.raid) $(id).value = value;
  }
  $('raid-panel').dataset.id = client.id;
  $('raid-on').checked = Boolean(client.raid);
  for (const id of ['raid-on', 'raid-boss', 'raid-difficulty']) $(id).disabled = working;
  setText($('raid-status'), raidStatus(client));
}

async function saveRaid() {
  const client = selected();
  if (!client || busy.has(client.id)) return;
  const on = $('raid-on').checked;
  const choice = { boss: $('raid-boss').value, difficulty: $('raid-difficulty').value };
  busy.add(client.id);
  try {
    await api({ op: 'raid', id: client.id, ...(on ? choice : {}) });
    patchClient(client.id, { raid: on ? { ...choice, phase: 'waiting', reason: '', again_s: null, seen_s: null } : undefined });
    toast(on ? `${client.name} will always go to ${raidName(choice)}` : `${client.name} stays where the game puts it`);
  } catch (error) {
    toast(`${client.name}: ${errorText(error)}`, 'bad');
  } finally {
    busy.delete(client.id);
    render();
  }
}

/** What the tag of an account says instead of its mode, or null. */
function raidNote(client) {
  if (!client?.raid || !canRaid(client) || client.state !== 'in_game' || client.rejoin) return null;
  if (client.raid.phase === 'going') return { text: 'Going to raid', mode: 'raid', title: raidName(client.raid) };
  if (client.raid.phase === 'failed') return { text: 'Raid problem', mode: 'problem', title: raidStatus(client) };
  return null;
}

$('raid-on').addEventListener('change', saveRaid);
for (const id of ['raid-boss', 'raid-difficulty']) $(id).addEventListener('change', () => { if ($('raid-on').checked) saveRaid(); });
Object.assign(raids, { render: renderRaid, note: raidNote });
render();
