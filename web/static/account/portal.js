(() => {
  const th = document.documentElement.lang === 'th';
  const copy = document.getElementById('copy');
  if (copy) {
    const key = document.getElementById('key');
    const status = document.getElementById('copy-status');
    copy.hidden = false;
    copy.addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(key.textContent);
        status.textContent = th ? 'คัดลอกแล้ว' : 'Key copied';
      } catch {
        key.focus();
        window.getSelection().selectAllChildren(key);
        status.textContent = th ? 'โปรดคัดลอกข้อความที่เลือก' : 'Copy the selected text manually.';
      }
    });
  }
  document.querySelectorAll('[data-confirm]').forEach(button => {
    button.form.addEventListener('submit', event => {
      if (!window.confirm(button.dataset.confirm)) event.preventDefault();
    });
  });
  // The server renders UTC so dates remain usable without JavaScript or Intl.
  const dates = document.querySelectorAll('time[datetime]');
  if (dates.length) {
    try {
      const format = new Intl.DateTimeFormat(th ? 'th-TH' : 'en', {
        day: 'numeric', month: 'short', year: 'numeric',
        hour: 'numeric', minute: '2-digit', timeZoneName: 'short',
      });
      dates.forEach(el => {
        const date = new Date(el.dateTime);
        if (!Number.isFinite(date.getTime())) return;
        el.title = el.textContent;
        el.textContent = format.format(date);
      });
    } catch { /* Keep UTC and continue polling. */ }
  }
  const devices = document.getElementById('devices');
  if (devices) {
    // Avoid interrupting anyone replacing a key or editing device settings.
    const idle = () => !document.hidden && !document.querySelector('details[open], form:focus-within');
    setInterval(async () => {
      if (!idle()) return;
      try {
        const response = await fetch('/account/status/', {cache: 'no-store'});
        if (!response.ok) return;
        if (response.redirected) return window.location.replace('/login/');
        const {version} = await response.json();
        if (idle() && devices.dataset.version !== version) window.location.reload();
      } catch { /* The manual refresh button still works. */ }
    }, 60000);
  }
  if (document.querySelector('[data-waiting]')) {
    // A redirect is never proof of purchase. Wait for the server-rendered grant.
    let tries = 0;
    async function check() {
      try {
        const response = await fetch('/account/status/', {cache: 'no-store'});
        if (response.ok && (await response.json()).ready) {
          window.location.replace('/account/');
          return;
        }
      } catch { /* Leave the manual refresh link available. */ }
      if (++tries < 10) setTimeout(check, 3000);
    }
    setTimeout(check, 2500);
  }
})();
