'use strict';

// The server owns the timer, including when this page is closed.
function luckStatus(client) {
  const { luck } = client;
  if (!luck) return 'Off. The first tap is due as soon as this account is idle.';
  if (luck.working) return 'Checking Guild → Treasury → Boosts…';
  if (client.state !== 'in_game' || client.rejoin) return 'Waiting for this account to rejoin the game.';
  if (isRendering(client) && client.fps > PREVIEW.fps) return 'Paused while this account is in use.';
  const next = luck.next_s ? `Next check at ${formatTime(Date.now() + luck.next_s * 1000)}.` : 'Due when idle.';
  const issue = {
    busy: 'Account was busy.',
    save: 'Could not save the timer.',
    unavailable: 'Could not verify the 150K Luck Boost.',
    screen: 'Could not verify the menu.',
  }[luck.reason];
  const last = luck.last ? `Last attempt at ${formatTime(luck.last * 1000)}. ` : '';
  return (issue ? issue + ' ' : last) + next;
}

function renderLuck(client) {
  const panel = $('luck-panel');
  panel.hidden = client.demo || clientPlace(client) !== PIXEL_LEGENDS;
  if (panel.hidden) return;
  const input = $('luck-minutes');
  if (panel.dataset.id !== client.id || (client.luck && document.activeElement !== input)) {
    input.value = String(client.luck?.minutes ?? 14);
  }
  panel.dataset.id = client.id;
  $('luck-on').checked = Boolean(client.luck);
  input.disabled = $('luck-on').disabled = busy.has(client.id);
  setText($('luck-status'), luckStatus(client));
}

async function saveLuck() {
  const client = selected();
  if (!client || busy.has(client.id)) return;
  const on = $('luck-on').checked;
  const input = $('luck-minutes');
  if (on && !input.reportValidity()) {
    $('luck-on').checked = Boolean(client.luck);
    return;
  }
  const minutes = input.valueAsNumber;
  busy.add(client.id);
  try {
    const { luck } = await api({ op: 'luck', id: client.id, ...(on ? { minutes } : {}) });
    patchClient(client.id, { luck });
    toast(on ? `${client.name} · Luck Boost every ${minutes} min` : `${client.name} · Luck Boost off`);
  } catch (error) {
    if (selected()?.id === client.id && client.luck) input.value = String(client.luck.minutes);
    toast(`${client.name}: ${errorText(error)}`, 'bad');
  } finally {
    busy.delete(client.id);
    render();
  }
}

$('luck-on').addEventListener('change', saveLuck);
$('luck-minutes').addEventListener('change', () => { if ($('luck-on').checked) saveLuck(); });
boosts.render = renderLuck;
render();
