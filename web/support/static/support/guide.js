// Search stays in this tab. A full guide is available without JavaScript.
const search = document.querySelector('.help-search input');
const topics = [...document.querySelectorAll('.help-guide > section')];
const empty = document.querySelector('.help-empty');

function filterGuide() {
  const query = search.value.trim().toLowerCase();
  for (const topic of topics) {
    const items = [...topic.querySelectorAll('details, li, dl > div, .help-spec')];
    const whole = topic.querySelector('h2').textContent.toLowerCase().includes(query);
    for (const item of items) {
      item.hidden = !whole && !item.textContent.toLowerCase().includes(query);
    }
    topic.hidden = items.every(item => item.hidden);
  }
  empty.hidden = topics.some(topic => !topic.hidden);
}

function clearSearch() {
  search.value = '';
  filterGuide();
}

search.parentElement.hidden = false;
search.addEventListener('input', filterGuide);
empty.querySelector('button').addEventListener('click', () => {
  clearSearch();
  search.focus();
});
document.querySelector('.help-nav').addEventListener('click', clearSearch);
filterGuide();
