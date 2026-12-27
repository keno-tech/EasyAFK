'use strict';

// The Pro dialog only sends a request after confirmation. No background sync.
globalThis.cloudPreferences = (() => {
  const panel = $('pro-preferences');
  const heading = element('h3', 'field-title');
  heading.id = 'preferences-title';
  panel.setAttribute('aria-labelledby', heading.id);
  const description = element('p');
  const actions = element('div', 'dialog-actions');
  const status = element('p');
  status.setAttribute('role', 'status');
  panel.style.cssText = 'border-top:1px solid var(--line); padding-top:14px';
  description.style.cssText = 'color:var(--muted); font-size:.9rem; margin-bottom:12px';
  status.style.cssText = 'margin-top:8px; font-size:.9rem';
  panel.append(heading, description, actions, status);

  const copy = {
    en: {
      title: 'Cloud backup',
      description: 'Save only the language, list sort and filter, default screen width and list visibility in Side by side. No automatic sync.',
      save: 'Save', restore: 'Restore', delete: 'Delete', cancel: 'Cancel',
      saveTitle: 'Save dashboard settings?',
      saveText: 'This replaces the cloud backup shared by your linked computers. Account names and game data stay on this computer.',
      restoreTitle: 'Restore dashboard settings?',
      restoreText: 'Apply the backup to this dashboard. Sort and filter last for this session. Individual screen sizes stay unchanged.',
      deleteTitle: 'Delete the cloud backup?',
      deleteText: 'This permanently deletes the shared backup. Each computer keeps its local settings.',
      working: 'Please wait…', saved: 'Backup saved.', restored: 'Dashboard settings restored.',
      deleted: 'Cloud backup removed.', empty: 'No backup yet. Choose Save to create one.',
      inactive: 'Check your Pro subscription and try again.', invalid_token: 'Check that this computer is still linked.',
      rate_limited: 'Wait a minute before trying again.', unavailable: 'Could not complete the request. Please try again.',
    },
    th: {
      title: 'สำรองข้อมูลบนคลาวด์',
      description: 'บันทึกเฉพาะภาษา การเรียงและกรองรายการ ความกว้างเริ่มต้นของหน้าจอและการแสดงรายการในมุมมองแบ่งจอ ไม่มีการซิงค์อัตโนมัติ',
      save: 'บันทึก', restore: 'กู้คืน', delete: 'ลบ', cancel: 'ยกเลิก',
      saveTitle: 'บันทึกการตั้งค่าแดชบอร์ดหรือไม่',
      saveText: 'ข้อมูลนี้จะแทนที่ข้อมูลสำรองบนคลาวด์ที่ใช้ร่วมกันทุกเครื่องที่เชื่อมโยง ชื่อบัญชีและข้อมูลเกมจะอยู่ในเครื่องนี้เท่านั้น',
      restoreTitle: 'กู้คืนการตั้งค่าแดชบอร์ดหรือไม่',
      restoreText: 'ใช้ข้อมูลสำรองกับแดชบอร์ดนี้ การเรียงและกรองรายการจะมีผลเฉพาะครั้งนี้ ขนาดที่กำหนดแยกแต่ละหน้าจอจะคงเดิม',
      deleteTitle: 'ลบข้อมูลสำรองบนคลาวด์หรือไม่',
      deleteText: 'ข้อมูลสำรองที่ใช้ร่วมกันจะถูกลบถาวร การตั้งค่าในแต่ละเครื่องจะยังคงเดิม',
      working: 'โปรดรอสักครู่…', saved: 'บันทึกข้อมูลสำรองแล้ว', restored: 'กู้คืนการตั้งค่าแดชบอร์ดแล้ว',
      deleted: 'ลบข้อมูลสำรองบนคลาวด์แล้ว', empty: 'ยังไม่มีข้อมูลสำรอง เลือกบันทึกเพื่อสร้างข้อมูลสำรอง',
      inactive: 'ตรวจสอบสถานะสมาชิก Pro แล้วลองอีกครั้ง', invalid_token: 'ตรวจสอบว่าเครื่องนี้ยังเชื่อมโยงอยู่',
      rate_limited: 'รอหนึ่งนาทีแล้วลองอีกครั้ง', unavailable: 'ดำเนินการไม่สำเร็จ โปรดลองอีกครั้ง',
    },
  };

  // split.js reads the layout lazily. Leave local names and individual widths in
  // place even when restoring before the first visit to Side by side.
  function storedLayout() {
    try {
      const saved = JSON.parse(localStorage.getItem(LAYOUT_KEY));
      if (Array.isArray(saved?.names)) return saved;
    } catch {} // Same in-memory fallback as split.js.
    return { ...layout, names: [null, null] };
  }

  function current() {
    const local = layoutLoaded ? layout : storedLayout();
    return {
      language: dashboardLanguage.current, sort: state.sort, filter: state.filter,
      width: validSpan(local.all), hide_list: local.wide === true,
    };
  }

  function valid(p) {
    return p && Object.keys(p).length === 5 && ['en', 'th'].includes(p.language)
      && ['name', 'game', 'recent'].includes(p.sort) && ['all', 'running', 'stopped'].includes(p.filter)
      && (p.width === null || validSpan(p.width) !== null) && typeof p.hide_list === 'boolean';
  }

  function restore(p) {
    const defaults = { all: p.width, wide: p.hide_list };
    layout = { ...layout, ...defaults };
    // Merging the saved object also preserves names of temporarily offline accounts.
    try { localStorage.setItem(LAYOUT_KEY, JSON.stringify({ ...storedLayout(), ...defaults })); } catch {}
    state.sort = $('sort').value = p.sort;
    state.filter = p.filter;
    if (dashboardLanguage.current !== p.language) dashboardLanguage.toggle(); // Also repaints the dashboard.
    else render();
  }

  const buttons = {};
  let message = '';
  let working = false;
  let checking = false;

  function draw() {
    const t = copy[dashboardLanguage.current];
    setText(heading, t.title);
    setText(description, t.description);
    for (const [action, button] of Object.entries(buttons)) {
      setText(button, t[action]);
      button.disabled = checking || working;
    }
    status.hidden = !message;
    setText(status, t[message] || '');
  }

  async function request(action) {
    if (panel.hidden || checking || working) return;
    const t = copy[dashboardLanguage.current];
    working = true;
    message = '';
    draw();
    try {
      const confirmed = await confirmAction({
        title: t[action + 'Title'], text: t[action + 'Text'], accept: t[action],
        cancel: t.cancel, danger: action === 'delete',
      });
      if (!confirmed || panel.hidden || checking) return;
      const body = { op: 'preferences', action };
      if (action === 'save') {
        body.preferences = current();
        if (!valid(body.preferences)) throw new Error();
      }
      message = 'working';
      draw();
      const result = await api(body, { credentials: 'omit' });
      if (panel.hidden) return;
      if (['empty', 'inactive', 'invalid_token', 'rate_limited'].includes(result.problem)) message = result.problem;
      else if (action === 'restore' && valid(result.preferences)) {
        restore(result.preferences);
        message = 'restored';
      } else if (action !== 'restore' && result.ok === true) message = action === 'save' ? 'saved' : 'deleted';
      else message = 'unavailable';
    } catch {
      message = 'unavailable';
    } finally {
      working = false;
      draw();
    }
  }
  for (const action of ['save', 'restore', 'delete']) {
    const button = element('button', 'button' + (action === 'delete' ? ' danger' : ''));
    button.id = 'preferences-' + action;
    button.type = 'button';
    button.style.flex = '1 1 auto';
    button.onclick = () => request(action);
    actions.append(button);
    buttons[action] = button;
  }

  function update(info, pending) {
    panel.hidden = !(info.enabled && info.active && info.linked);
    if (panel.hidden) message = '';
    checking = pending;
    draw();
  }
  // A fast initial list response may already have painted the Pro badge.
  update({ enabled: !$('pro').hidden, active: $('pro').dataset.locked === 'false', linked: !$('pro-linked').hidden },
    $('pro-check').disabled);
  return { update };
})();
