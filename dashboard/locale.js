'use strict';

// Translate only declared UI labels. Names, API replies and game titles stay verbatim.
const dashboardLanguage = (() => {
  let language = navigator.language.startsWith('th') ? 'th' : 'en';
  try {
    const saved = localStorage.getItem('easyafk.language');
    if (saved === 'en' || saved === 'th') language = saved;
  } catch {} // Storage may be unavailable in a private browser.

  const labels = [];
  for (const field of ['textContent', 'placeholder', 'title', 'aria-label']) {
    const attribute = field === 'textContent' ? 'data-th' : 'data-th-' + field;
    for (const node of document.querySelectorAll('[' + attribute + ']')) {
      const en = field === 'textContent' ? node.textContent : node.getAttribute(field);
      labels.push({ node, field, en, th: node.getAttribute(attribute) });
    }
  }
  function paint() {
    document.documentElement.lang = language;
    for (const label of labels) {
      if (label.field === 'textContent') label.node.textContent = label[language];
      else label.node.setAttribute(label.field, label[language]);
    }
  }
  function toggle() {
    language = language === 'th' ? 'en' : 'th';
    try { localStorage.setItem('easyafk.language', language); } catch {}
    paint();
    document.dispatchEvent(new Event('easyafk-language'));
  }
  document.getElementById('language').onclick = toggle;
  paint();
  return { toggle, get current() { return language; } };
})();

const tr = (en, th) => dashboardLanguage.current === 'th' ? th : en;
