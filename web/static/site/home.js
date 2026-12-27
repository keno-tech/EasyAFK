(() => {
  'use strict';

  const selector = document.querySelector('.selector');
  const updatePick = () => {
    const choice = name => selector.querySelector('input[name="' + name + '"]:checked').value;
    document.getElementById('pick').textContent = choice('boss') + ' · ' + choice('level');
  };
  selector.addEventListener('change', updatePick);
  window.addEventListener('pageshow', updatePick);
  updatePick();

  const breakdown = document.querySelector('.breakdown');
  const cost = document.getElementById('per-profile');
  function average() {
    const number = Number(breakdown.querySelector('input:checked').value);
    const cents = Math.round(Number(breakdown.dataset.cents) / number);
    cost.textContent = '$' + (cents / 100).toFixed(2);
  }
  breakdown.addEventListener('change', average);
  window.addEventListener('pageshow', average);
  average();
  breakdown.hidden = false;

  const container = document.querySelector('.tour .container');
  const figure = container.querySelector('figure');
  const clips = container.querySelector('.clips');
  const video = figure.querySelector('video');
  const button = figure.querySelector('.play');
  const dialog = document.getElementById('tour-dialog');
  let selected = clips.querySelector('[aria-current]');
  // Each demo is also an ordinary video link if JavaScript is disabled.
  function play(clip) {
    if (clip !== selected) {
      video.pause();
      selected.removeAttribute('aria-current');
      selected = clip;
      selected.setAttribute('aria-current', 'true');
      video.setAttribute('aria-label', clip.querySelector('strong').textContent);
      video.poster = clip.dataset.poster;
      video.src = clip.href;
    } else {
      video.currentTime = 0;
    }
    button.hidden = true;
    video.controls = true;
    video.play().catch(() => { video.controls = true; });
  }
  function ordinaryClick(event) {
    return !(event.ctrlKey || event.metaKey || event.shiftKey || event.altKey);
  }
  button.hidden = false;
  video.controls = false;
  button.addEventListener('click', () => play(selected));
  video.addEventListener('play', () => { button.hidden = true; video.controls = true; });
  video.addEventListener('ended', () => { button.hidden = false; video.controls = false; });
  clips.addEventListener('click', event => {
    const choice = event.target.closest('.clip');
    if (!choice || !ordinaryClick(event)) return;
    event.preventDefault();
    play(choice);
    if (!dialog.open && video.getBoundingClientRect().top < 0) {
      figure.scrollIntoView({block: 'start'});
    }
  });
  if (typeof dialog.showModal !== 'function') return;
  document.querySelectorAll('[data-watch], [data-show-profiles]').forEach(link => {
    link.addEventListener('click', event => {
      if (!ordinaryClick(event)) return;
      event.preventDefault();
      dialog.append(figure, clips);
      dialog.showModal();
      play(link.hasAttribute('data-show-profiles') ? clips.querySelector('[data-clip="profiles"]') : selected);
    });
  });
  dialog.addEventListener('click', event => {
    if (event.target === dialog || event.target.closest('.close-tour')) dialog.close();
  });
  dialog.addEventListener('close', () => {
    video.pause();
    video.load();
    video.controls = false;
    button.hidden = false;
    container.append(clips, figure);
  });
})();
