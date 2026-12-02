(function () {
  if (window.__orionsoftWidgetLoaded) return;
  window.__orionsoftWidgetLoaded = true;

  var script = document.currentScript;
  var scriptOrigin = '';
  if (script && script.src) {
    try {
      scriptOrigin = new URL(script.src).origin;
    } catch {}
  }
  var baseUrl = (script && script.getAttribute('data-base-url')) || scriptOrigin || window.location.origin;
  baseUrl = baseUrl.replace(/\/$/, '');

  var BOT_ICON = '<svg xmlns="http://www.w3.org/2000/svg" width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 8V4H8"/><rect width="16" height="12" x="4" y="8" rx="2"/><path d="M2 14h2"/><path d="M20 14h2"/><path d="M15 13v2"/><path d="M9 13v2"/></svg>';
  var CLOSE_ICON = '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 6 6 18"/><path d="m6 6 12 12"/></svg>';

  var launcher = document.createElement('button');
  launcher.setAttribute('aria-label', 'Open OrionSoft assistant');
  launcher.innerHTML = BOT_ICON;
  Object.assign(launcher.style, {
    position: 'fixed',
    bottom: '24px',
    right: '24px',
    width: '60px',
    height: '60px',
    borderRadius: '50%',
    border: 'none',
    cursor: 'pointer',
    zIndex: '2147483000',
    background: '#2563eb',
    color: '#ffffff',
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'center',
    boxShadow: '0 8px 24px rgba(37, 99, 235, 0.35)',
    transition: 'transform 0.15s ease, background 0.15s ease'
  });

  var container = document.createElement('div');
  Object.assign(container.style, {
    position: 'fixed',
    bottom: '96px',
    right: '24px',
    width: '360px',
    height: '520px',
    maxWidth: 'calc(100vw - 32px)',
    maxHeight: 'calc(100vh - 120px)',
    border: '1px solid #e2e8f0',
    borderRadius: '16px',
    overflow: 'hidden',
    boxShadow: '0 20px 50px rgba(0, 0, 0, 0.18)',
    zIndex: '2147482999',
    display: 'none',
    background: '#ffffff'
  });
  // On phones, 100vh includes the browser address bar, so the top of the box
  // was cut off. 100dvh is the visible height; old browsers ignore it and keep
  // the 100vh value above.
  container.style.maxHeight = 'calc(100dvh - 120px)';

  var iframe = document.createElement('iframe');
  iframe.src = baseUrl + '/widget';
  iframe.setAttribute('title', 'OrionSoft Assistant');
  Object.assign(iframe.style, { width: '100%', height: '100%', border: 'none' });

  container.appendChild(iframe);

  launcher.addEventListener('click', function () {
    var isOpen = container.style.display !== 'none';
    container.style.display = isOpen ? 'none' : 'block';
    launcher.innerHTML = isOpen ? BOT_ICON : CLOSE_ICON;
  });

  window.addEventListener('message', function (e) {
    if (e.data && e.data.type === 'orionsoft:close') {
      container.style.display = 'none';
      launcher.innerHTML = BOT_ICON;
    }
  });

  document.body.appendChild(launcher);
  document.body.appendChild(container);
})();
