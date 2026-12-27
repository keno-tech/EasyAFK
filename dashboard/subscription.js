'use strict';

// The dashboard receives only status, dates and the account URL. The device token stays in Python.
const pro = (() => {
  const dialog = document.getElementById('pro-dialog');
  const badge = document.getElementById('pro');
  const key = document.getElementById('pro-key');
  const copy = {
    en: {
      language: 'ไทย', close: 'Close', activate: 'Activate Pro', key: 'License key',
      offline: 'Pro · Reconnecting', reconnect: 'Retrying verification. Current dashboard access lasts until ',
      title: 'Activate this computer', unlinked: 'Start a trial or subscribe online, then paste the key from your EasyAFK account.',
      account: 'Open my EasyAFK account ↗', check: 'Check again', remove: 'Unlink computer',
      privacy: 'EasyAFK checks your subscription every few minutes. It sends a random device ID and a generic device name at activation. Your game data stays on this computer.',
      active: 'Pro is active', trialing: 'Free trial active', until: 'Current access ends on ',
      checking: 'Checking your subscription…', working: 'Please wait…', needed: 'Activate EasyAFK Pro to continue.',
      confirm: 'Unlink this computer?', cancel: 'Keep linked',
      explain: 'This pauses Pro controls and frees a device slot. Your subscription will continue.',
      invalid_key: 'Check the key and paste it again. It should start with EAFK-.',
      invalid_token: 'This computer was unlinked. Enter your current license key.',
      device_limit: 'Your device slots are full. Unlink another computer in your account first.',
      inactive: 'Your subscription is inactive. Check billing in your EasyAFK account, then try again.',
      unavailable: 'Unable to verify access. Check your connection and try again.',
      configuration: 'The service address is invalid. Check your installation.',
      storage: 'Unable to save or load activation. Check your disk space and file permissions.',
      rate_limited: 'Too many attempts. Wait a minute before trying again.',
      remove_online: 'Signed out locally. Open your account to finish unlinking this computer.',
    },
    th: {
      language: 'English', close: 'ปิด', activate: 'เปิดใช้งาน Pro', key: 'คีย์เปิดใช้งาน',
      offline: 'Pro · กำลังเชื่อมต่อ', reconnect: 'กำลังตรวจสอบสิทธิ์อีกครั้ง ใช้แดชบอร์ดนี้ได้ถึง ',
      title: 'เปิดใช้งานบนคอมพิวเตอร์เครื่องนี้', unlinked: 'เริ่มทดลองใช้ฟรีหรือสมัครสมาชิกบนเว็บไซต์ แล้ววางคีย์จากบัญชี EasyAFK ของคุณ',
      account: 'เปิดหน้าบัญชี EasyAFK ↗', check: 'ตรวจสอบอีกครั้ง', remove: 'ยกเลิกการเชื่อมโยง',
      privacy: 'EasyAFK ตรวจสอบสถานะสมาชิกทุกสองสามนาที เมื่อเปิดใช้งาน ระบบจะส่งรหัสอุปกรณ์แบบสุ่มและชื่อประเภทอุปกรณ์ ข้อมูลเกมจะอยู่ในเครื่องนี้เท่านั้น',
      active: 'เปิดใช้งาน Pro แล้ว', trialing: 'กำลังทดลองใช้ฟรี', until: 'ใช้งานได้ถึง ',
      checking: 'กำลังตรวจสอบสถานะสมาชิก…', working: 'โปรดรอสักครู่…', needed: 'เปิดใช้งาน EasyAFK Pro เพื่อดำเนินการต่อ',
      confirm: 'ยกเลิกการเชื่อมโยงเครื่องนี้หรือไม่', cancel: 'เชื่อมโยงต่อไป',
      explain: 'ฟีเจอร์ Pro จะหยุดทำงานบนเครื่องนี้ คุณจะเพิ่มเครื่องอื่นได้ และการสมัครสมาชิกจะยังคงมีผล',
      invalid_key: 'ตรวจสอบคีย์แล้ววางอีกครั้ง คีย์ต้องขึ้นต้นด้วย EAFK-',
      invalid_token: 'เครื่องนี้ถูกยกเลิกการเชื่อมโยงแล้ว กรุณาใส่คีย์ปัจจุบันของคุณ',
      device_limit: 'เชื่อมโยงอุปกรณ์ครบจำนวนแล้ว กรุณายกเลิกการเชื่อมโยงเครื่องอื่นในหน้าบัญชีก่อน',
      inactive: 'สมาชิกของคุณไม่พร้อมใช้งาน ตรวจสอบการชำระเงินในบัญชี EasyAFK แล้วลองอีกครั้ง',
      unavailable: 'ตรวจสอบสิทธิ์ไม่ได้ กรุณาตรวจสอบการเชื่อมต่อแล้วลองอีกครั้ง',
      configuration: 'ที่อยู่บริการไม่ถูกต้อง กรุณาตรวจสอบการติดตั้ง',
      storage: 'อ่านหรือบันทึกข้อมูลการเปิดใช้งานไม่ได้ กรุณาตรวจสอบพื้นที่ว่างและสิทธิ์เข้าถึงไฟล์',
      rate_limited: 'ลองหลายครั้งเกินไป กรุณารอหนึ่งนาทีแล้วลองใหม่',
      remove_online: 'ออกจากระบบบนเครื่องนี้แล้ว กรุณาเปิดหน้าบัญชีเพื่อยกเลิกการเชื่อมโยงให้เสร็จสิ้น',
    },
  };
  let language = dashboardLanguage.current;
  let info = null;
  let problem = '';
  let pending = false;

  function draw() {
    const t = copy[language];
    dialog.lang = badge.lang = language;
    badge.hidden = false;
    badge.dataset.locked = String(!info.active);
    setText(badge, info.offline_until ? t.offline : info.active ? 'Pro' : t.activate);
    setText($('pro-language'), t.language);
    $('pro-close').setAttribute('aria-label', t.close);
    for (const node of dialog.querySelectorAll('[data-copy-pro]')) setText(node, t[node.dataset.copyPro]);
    setText($('pro-title'), info.active ? t[info.status] : t.title);
    const description = info.active
      ? (info.offline_until ? t.reconnect : t.until) + new Date(info.offline_until || info.expires_at).toLocaleString(language, { dateStyle: 'long', timeStyle: 'short' })
      : t[info.status] || t.unavailable;
    setText($('pro-description'), description);
    setText($('pro-problem'), problem && problem !== info.status ? t[problem] || t.unavailable : '');
    $('pro-account').hidden = !info.account;
    if (info.account) $('pro-account').href = info.account;
    $('pro-form').hidden = info.linked || !info.account;
    $('pro-linked').hidden = !info.linked;
    for (const node of dialog.querySelectorAll('input, #pro-submit, #pro-check, #pro-remove')) node.disabled = pending;
    if (pending) setText($(info.linked ? 'pro-check' : 'pro-submit'), t.working);
    globalThis.cloudPreferences?.update(info, pending);
    proUpdates(info, language);
  }

  function open() {
    if (info && !dialog.open) dialog.showModal();
  }

  function update(next) {
    if (!next?.enabled || pending) return;
    const paused = !next.active && (info?.active || !info);
    const prompt = !next.active && next.status !== 'checking' && (paused || info?.status === 'checking');
    if (info?.status !== next.status || (info?.offline_until && !next.offline_until)) problem = '';
    info = next;
    draw();
    if (paused) {
      startQueue = [];
      if (state.view === 'split') setView('overview');
      else stopControl();
    }
    if (prompt) open();
  }

  async function request(body) {
    if (pending) return;
    pending = true;
    problem = '';
    key.value = '';
    draw();
    try {
      const reply = await api(body);
      state.epoch += 1; // Don't undo this result with a stale list response.
      pending = false;
      update(reply);
      problem = reply.problem;
      if (reply.active && !problem) {
        dialog.close();
        toast(copy[language][reply.status]);
      } else if (!reply.linked) key.focus();
      refreshList();
    } catch {
      problem = 'unavailable';
    } finally {
      pending = false;
      draw();
    }
  }

  badge.onclick = open;
  document.getElementById('pro-language').onclick = dashboardLanguage.toggle;
  document.addEventListener('easyafk-language', () => {
    language = dashboardLanguage.current;
    if (info) draw();
  });
  document.getElementById('pro-close').onclick = () => dialog.close();
  dialog.onclose = () => { key.value = ''; };
  document.getElementById('pro-form').onsubmit = (event) => {
    event.preventDefault();
    request({ op: 'license_activate', key: key.value });
  };
  document.getElementById('pro-check').onclick = () => request({ op: 'license_check' });
  document.getElementById('pro-remove').onclick = async () => {
    const t = copy[language];
    if (await confirmAction({ title: t.confirm, text: t.explain, accept: t.remove, cancel: t.cancel, danger: true })) {
      request({ op: 'license_deactivate' });
    }
  };

  return { update, open, get locked() { return Boolean(info && !info.active); }, get needed() { return copy[language].needed; } };
})();
