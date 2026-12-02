/*
  OrionSoft website chat launcher (orionsofttechnologies.com).

  Embed once in WordPress, then never edit WordPress again:
    <script src="https://gentic-rag-frontend.netlify.app/orionsoft-site.js" async></script>

  Every change to this file or the app ships with the next Netlify deploy.
  Look matches the snippet previously pasted into WordPress (left-side button,
  "Chat with OrionAI" label), with a smaller box that is never cut off on phones.
*/
(function () {
  if (window.__orionsoftSiteChatLoaded) return;
  window.__orionsoftSiteChatLoaded = true;

  var script = document.currentScript;
  var baseUrl = 'https://gentic-rag-frontend.netlify.app';
  if (script && script.src) {
    try { baseUrl = new URL(script.src).origin; } catch {}
  }

  var CHAT_ICON =
    '<svg width="28" height="28" viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">' +
    '<path d="M21 11.5C21 16.1944 16.9706 20 12 20C10.8487 20 9.74783 19.7958 8.73666 19.4223L4 21L5.26334 16.8926C4.46933 15.6245 4 14.1244 4 12.5C4 7.80558 8.02944 4 12 4C16.9706 4 21 7.80558 21 11.5Z" stroke="white" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>' +
    '<circle cx="8.5" cy="12" r="1.2" fill="white"/><circle cx="12" cy="12" r="1.2" fill="white"/><circle cx="15.5" cy="12" r="1.2" fill="white"/>' +
    '</svg>';
  var CLOSE_ICON =
    '<svg width="24" height="24" viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">' +
    '<path d="M6 6L18 18M6 18L18 6" stroke="white" stroke-width="2.5" stroke-linecap="round"/>' +
    '</svg>';
  var BUTTON_ANIMATION = 'osGradientMove 4s ease infinite, osPulseRing 2.5s infinite';

  var f = document.createElement('iframe');
  var b = document.createElement('button');
  var label = document.createElement('div');

  f.src = baseUrl + '/widget';
  f.title = 'OrionSoft AI Assistant';
  f.style.cssText = [
    'position:fixed',
    'left:10px',
    'bottom:95px',
    'width:min(360px,90vw)',
    'height:520px',
    // 100vh counts the phone address bar, which pushed the top off-screen.
    // 100dvh is the visible height; old browsers ignore it and keep 100vh.
    'max-height:calc(100vh - 115px)',
    'max-height:calc(100dvh - 115px)',
    'border:0',
    'border-radius:18px',
    'box-shadow:0 20px 60px rgba(0,0,0,0.3)',
    'z-index:99999',
    'display:none',
    'background:#fff',
    'overflow:hidden',
    'opacity:0',
    'transform:translateY(20px) scale(0.95)',
    'transition:opacity 0.3s ease, transform 0.3s ease'
  ].join(';');

  b.type = 'button';
  b.setAttribute('aria-label', 'Open AI Assistant');
  b.innerHTML = CHAT_ICON;
  b.style.cssText = [
    'position:fixed',
    'left:20px',
    'bottom:20px',
    'width:62px',
    'height:62px',
    'border:0',
    'border-radius:50%',
    'cursor:pointer',
    'z-index:100000',
    'background:linear-gradient(135deg,#1155cc 0%,#2563eb 50%,#0284c7 100%)',
    'background-size:200% 200%',
    'color:#fff',
    'display:flex',
    'align-items:center',
    'justify-content:center',
    'padding:0',
    'box-shadow:0 8px 24px rgba(17,85,204,0.45), 0 0 0 0 rgba(17,85,204,0.6)',
    'transition:transform 0.3s cubic-bezier(0.34,1.56,0.64,1), box-shadow 0.3s ease',
    'animation:' + BUTTON_ANIMATION
  ].join(';');

  label.textContent = 'Chat with OrionAI';
  label.style.cssText = [
    'position:fixed',
    'left:92px',
    'bottom:30px',
    'z-index:100000',
    "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif",
    'font-size:14px',
    'font-weight:800',
    'line-height:1.2',
    'color:#1155cc',
    'background:#fff',
    'padding:8px 16px',
    'border-radius:20px',
    'box-shadow:0 4px 14px rgba(17,85,204,0.2)',
    'white-space:nowrap',
    'cursor:pointer',
    'user-select:none',
    'opacity:1',
    'transition:opacity 0.3s ease, transform 0.3s ease, box-shadow 0.2s ease',
    'border:1.5px solid rgba(17,85,204,0.2)'
  ].join(';');

  label.onmouseenter = function () {
    label.style.transform = 'scale(1.05)';
    label.style.boxShadow = '0 6px 20px rgba(17,85,204,0.35)';
    label.style.background = '#eff6ff';
  };
  label.onmouseleave = function () {
    label.style.transform = 'scale(1)';
    label.style.boxShadow = '0 4px 14px rgba(17,85,204,0.2)';
    label.style.background = '#fff';
  };
  b.onmouseenter = function () {
    b.style.transform = 'scale(1.12) rotate(6deg)';
    b.style.boxShadow = '0 12px 32px rgba(17,85,204,0.6)';
  };
  b.onmouseleave = function () {
    b.style.transform = 'scale(1) rotate(0deg)';
    b.style.boxShadow = '0 8px 24px rgba(17,85,204,0.45)';
  };

  var open = false;
  var hideTimer = null;

  function setOpen(next) {
    open = next;
    if (open) {
      clearTimeout(hideTimer);
      f.style.display = 'block';
      requestAnimationFrame(function () {
        f.style.opacity = '1';
        f.style.transform = 'translateY(0) scale(1)';
      });
      b.innerHTML = CLOSE_ICON;
      b.style.animation = 'none';
      b.setAttribute('aria-label', 'Close AI Assistant');
      label.style.opacity = '0';
      label.style.transform = 'translateX(10px)';
      label.style.pointerEvents = 'none';
    } else {
      f.style.opacity = '0';
      f.style.transform = 'translateY(20px) scale(0.95)';
      hideTimer = setTimeout(function () { f.style.display = 'none'; }, 300);
      b.innerHTML = CHAT_ICON;
      b.style.animation = BUTTON_ANIMATION;
      b.setAttribute('aria-label', 'Open AI Assistant');
      label.style.opacity = '1';
      label.style.transform = 'translateX(0)';
      label.style.pointerEvents = 'auto';
    }
  }

  b.onclick = function () { setOpen(!open); };
  label.onclick = function () { setOpen(!open); };

  // The chat's own close button asks the host page to close the box.
  window.addEventListener('message', function (e) {
    if (e.origin === baseUrl && e.data && e.data.type === 'orionsoft:close' && open) {
      setOpen(false);
    }
  });

  var style = document.createElement('style');
  style.textContent =
    '@keyframes osGradientMove{0%{background-position:0% 50%}50%{background-position:100% 50%}100%{background-position:0% 50%}}' +
    '@keyframes osPulseRing{0%{box-shadow:0 8px 24px rgba(17,85,204,0.45),0 0 0 0 rgba(17,85,204,0.6)}70%{box-shadow:0 8px 24px rgba(17,85,204,0.45),0 0 0 18px rgba(17,85,204,0)}100%{box-shadow:0 8px 24px rgba(17,85,204,0.45),0 0 0 0 rgba(17,85,204,0)}}';

  function mount() {
    document.head.appendChild(style);
    document.body.appendChild(f);
    document.body.appendChild(b);
    document.body.appendChild(label);
  }
  if (document.body) mount();
  else document.addEventListener('DOMContentLoaded', mount);
})();
