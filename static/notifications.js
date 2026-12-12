/* Optional local browser notifications. No remote destination or telemetry. */
(() => {
  const enabledKey = 'ops.notifications.enabled';
  const seenKey = 'ops.notifications.states';
  let timer;
  let busy = false;
  const storage = {
    get(key) { try { return localStorage.getItem(key); } catch { return null; } },
    set(key, value) { try { localStorage.setItem(key, value); return true; } catch { return false; } },
    remove(key) { try { localStorage.removeItem(key); } catch { /* private browser */ } }
  };
  function enabled() { return storage.get(enabledKey) === 'true'; }
  function available() { return 'Notification' in window && window.isSecureContext; }
  function render() {
    const button = document.getElementById('notifications-toggle');
    const state = document.getElementById('notifications-state');
    if (button) {
      button.textContent = enabled() ? 'Disable browser notifications' : 'Enable browser notifications';
      button.setAttribute('aria-pressed', enabled() ? 'true' : 'false');
      button.disabled = !available();
    }
    if (state) state.textContent = !available()
      ? 'Browser notifications need HTTPS or localhost and a supported browser. In-app status is always available.'
      : enabled() ? 'Enabled in this browser while OPS is open. Only new connection problems and recovery are announced.'
      : 'Off. Nothing is sent to an external service.';
  }
  async function poll() {
    if (busy || document.hidden || !enabled() || !available() || Notification.permission !== 'granted') return;
    busy = true;
    try {
      const response = await fetch('/system/attention', { credentials: 'same-origin', cache: 'no-store' });
      if (!response.ok || !(response.headers.get('content-type') || '').includes('application/json')) return;
      const data = await response.json();
      if (!Array.isArray(data.events)) return;
      let previous = null;
      try { previous = JSON.parse(storage.get(seenKey)); } catch { /* baseline again */ }
      const current = {};
      for (const event of data.events.slice(0, 100)) {
        if (typeof event.key !== 'string' || !['active', 'recovered'].includes(event.state)) continue;
        current[event.key] = event.state;
      }
      // First opt-in baselines old history. Never flood with prior incidents.
      storage.set(seenKey, JSON.stringify(current));
      if (!previous || typeof previous !== 'object') return;
      for (const event of data.events.slice(0, 100)) {
        if (!(event.key in current) || previous[event.key] === event.state) continue;
        if (previous[event.key] === undefined && event.state === 'recovered') continue;
        new Notification(`OPS · ${event.provider || 'Service'}`, {
          body: event.message || 'Check connection status in OPS.',
          tag: `ops-${event.key}`,
        });
      }
    } catch { /* transient API failures do not create notification loops */ }
    finally { busy = false; }
  }
  function start() {
    clearInterval(timer);
    render();
    if (enabled()) { poll(); timer = setInterval(poll, 60000); }
  }
  document.getElementById('notifications-toggle')?.addEventListener('click', async () => {
    if (enabled()) {
      storage.set(enabledKey, 'false');
    } else if (available()) {
      const permission = await Notification.requestPermission();
      if (permission === 'granted') {
        storage.remove(seenKey);
        storage.set(enabledKey, 'true');
      }
    }
    start();
  });
  window.addEventListener('storage', (event) => { if (event.key === enabledKey) start(); });
  document.addEventListener('visibilitychange', () => { if (!document.hidden) poll(); });
  start();
})();
