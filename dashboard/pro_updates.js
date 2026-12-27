'use strict';

// A notice never interrupts a running session. Only the user can open the download page.
const proUpdates = (() => {
  const notice = document.createElement('section');
  const message = document.createElement('p');
  const actions = document.createElement('div');
  const download = document.createElement('a');
  const later = document.createElement('button');
  notice.id = 'pro-update';
  notice.className = 'checks';
  notice.hidden = true;
  message.setAttribute('role', 'status');
  actions.className = 'checks-list';
  download.className = 'button primary';
  download.target = '_blank';
  download.rel = 'noopener noreferrer';
  later.className = 'button quiet';
  later.type = 'button';
  actions.append(download, later);
  notice.append(message, actions);
  document.getElementById('banner').after(notice);

  let dismissed;
  later.onclick = () => {
    dismissed = notice.dataset.version;
    notice.hidden = true;
  };

  return (info, language) => {
    const version = info.update;
    if (!info.active || !info.account || !/^[0-9]{1,5}(\.[0-9]{1,5}){2}$/.test(version) || version === dismissed) {
      notice.hidden = true;
      return;
    }
    // The origin comes from the local subscription configuration, never the update response.
    let page;
    try {
      page = new URL('/download/', info.account);
    } catch {
      notice.hidden = true;
      return;
    }
    const local = page.protocol === 'http:' && ['localhost', '127.0.0.1', '[::1]'].includes(page.hostname);
    if ((page.protocol !== 'https:' && !local) || page.username || page.password) {
      notice.hidden = true;
      return;
    }
    if (!notice.hidden && notice.dataset.version === version && notice.lang === language && download.href === page.href) return;
    notice.dataset.version = version;
    notice.lang = language;
    download.href = page.href;
    const thai = language === 'th';
    message.textContent = thai
      ? `EasyAFK Pro รุ่น ${version} พร้อมให้ดาวน์โหลดแล้ว เข้าสู่ระบบเพื่อดาวน์โหลดและติดตั้งเมื่อคุณพร้อม`
      : `EasyAFK Pro ${version} is available. Sign in to download and install it when you're ready.`;
    download.textContent = thai ? 'ไปที่หน้าดาวน์โหลด ↗' : 'Open downloads ↗';
    later.textContent = thai ? 'ไว้ภายหลัง' : 'Later';
    notice.hidden = false;
  };
})();
