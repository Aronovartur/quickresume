(() => {
  if (window.__qrClipperLoaded) return;
  window.__qrClipperLoaded = true;
  let picking = false;
  let highlighted = null;
  let savedOutline = '';

  function applyHighlight(el) {
    if (highlighted === el) return;
    removeHighlight();
    if (!el || el === document.body || el === document.documentElement) return;
    highlighted = el;
    savedOutline = el.style.outline;
    el.style.outline = '3px solid #3b82f6';
    el.style.outlineOffset = '2px';
  }

  function removeHighlight() {
    if (!highlighted) return;
    highlighted.style.outline = savedOutline;
    highlighted.style.outlineOffset = '';
    highlighted = null;
    savedOutline = '';
  }

  function onMouseOver(e) {
    applyHighlight(e.target);
  }

  function onClick(e) {
    e.preventDefault();
    e.stopImmediatePropagation();

    const el = e.target;
    removeHighlight();
    exitPickMode();

    showToast('Clipping…', '#6b7280');
    chrome.runtime.sendMessage({
      action: 'elementPicked',
      text: (el.innerText || el.textContent || '').replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim(),
      jobPosting: findJobPostingJsonLd(),
      url: window.location.href,
      pageTitle: document.title,
    });
  }

  // schema.org JobPosting from the page's JSON-LD, so most job boards need no LLM.
  function findJobPostingJsonLd() {
    const isPosting = (n) => n && [].concat(n['@type'] || []).includes('JobPosting');
    const walk = (node) => {
      if (Array.isArray(node)) return node.map(walk).find(Boolean);
      if (!node || typeof node !== 'object') return null;
      if (isPosting(node)) return node;
      return walk(node['@graph']);
    };
    for (const script of document.querySelectorAll('script[type="application/ld+json"]')) {
      try {
        const posting = walk(JSON.parse(script.textContent));
        if (!posting) continue;
        const org = posting.hiringOrganization;
        return {
          title: typeof posting.title === 'string' ? posting.title : '',
          company: typeof org === 'string' ? org : (org && org.name) || '',
          description: typeof posting.description === 'string' ? posting.description.slice(0, 60000) : '',
        };
      } catch (_) { /* malformed JSON-LD: try the next block */ }
    }
    return null;
  }

  function onKeyDown(e) {
    if (e.key === 'Escape') {
      removeHighlight();
      exitPickMode();
      showToast('Cancelled', '#6b7280', 1500);
    }
  }

  function enterPickMode() {
    picking = true;
    document.addEventListener('mouseover', onMouseOver, true);
    document.addEventListener('click', onClick, true);
    document.addEventListener('keydown', onKeyDown, true);
    document.body.style.cursor = 'crosshair';
  }

  function exitPickMode() {
    picking = false;
    document.removeEventListener('mouseover', onMouseOver, true);
    document.removeEventListener('click', onClick, true);
    document.removeEventListener('keydown', onKeyDown, true);
    document.body.style.cursor = '';
  }

  function showToast(message, bgColor = '#16a34a', duration = 3500) {
    const existing = document.getElementById('__qr_toast__');
    if (existing) existing.remove();

    const toast = document.createElement('div');
    toast.id = '__qr_toast__';
    Object.assign(toast.style, {
      position: 'fixed',
      bottom: '28px',
      right: '28px',
      maxWidth: '380px',
      background: bgColor,
      color: '#fff',
      padding: '12px 16px',
      borderRadius: '8px',
      fontSize: '13px',
      lineHeight: '1.5',
      fontFamily: '-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif',
      fontWeight: '500',
      zIndex: '2147483647',
      boxShadow: '0 4px 16px rgba(0,0,0,0.35)',
      opacity: '1',
      transition: 'opacity 0.3s ease',
      pointerEvents: 'none',
      wordBreak: 'break-word',
    });
    toast.textContent = message;
    document.body.appendChild(toast);

    setTimeout(() => {
      toast.style.opacity = '0';
      setTimeout(() => toast.remove(), 300);
    }, duration);
  }

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (msg.action === 'startPicking') {
      if (!picking) enterPickMode();
      sendResponse({ ok: true });
    } else if (msg.action === 'showToast') {
      if (msg.success) {
        showToast('✓ JD Added', '#16a34a', 3500);
      } else {
        // Longer display + larger toast so the full error is readable
        showToast('✗ ' + (msg.message || 'Unknown error'), '#dc2626', 8000);
      }
      sendResponse({ ok: true });
    }
    return true;
  });
})();
