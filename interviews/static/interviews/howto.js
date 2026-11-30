/*
 * Tab strips for the interview setup instructions.
 *
 * Markup: <div data-tabs="name"> <div class="howto-tabs" role="tablist"><button data-tab="x">…</button></div>
 *         <div data-tab-panel="x">…</div> </div>
 * Without JavaScript every panel simply stays visible, one after the other.
 * A group with data-tabs-os picks the visitor's operating system first.
 */
(function () {
  'use strict';

  function detectOS() {
    const hint = ((navigator.userAgentData && navigator.userAgentData.platform) || navigator.platform || navigator.userAgent || '').toLowerCase();
    if (/mac|iphone|ipad/.test(hint)) return 'mac';
    if (/win/.test(hint)) return 'win';
    if (/linux|x11|cros/.test(hint)) return 'linux';
    return '';
  }

  function panelsOf(group) {
    return Array.from(group.children).filter((n) => n.hasAttribute('data-tab-panel'));
  }

  function buttonsOf(group) {
    const strip = Array.from(group.children).find((n) => n.classList.contains('howto-tabs'));
    return strip ? Array.from(strip.querySelectorAll('button[data-tab]')) : [];
  }

  function activate(group, name, focus) {
    const buttons = buttonsOf(group);
    if (!buttons.some((b) => b.dataset.tab === name)) return false;
    buttons.forEach((b) => {
      const on = b.dataset.tab === name;
      b.setAttribute('aria-selected', on ? 'true' : 'false');
      b.tabIndex = on ? 0 : -1;
      if (on && focus) b.focus();
    });
    panelsOf(group).forEach((p) => { p.hidden = p.dataset.tabPanel !== name; });
    return true;
  }

  function init(group) {
    const buttons = buttonsOf(group);
    if (!buttons.length) return;
    buttons[0].parentNode.setAttribute('role', 'tablist');
    buttons.forEach((b) => {
      b.setAttribute('role', 'tab');
      b.addEventListener('click', () => activate(group, b.dataset.tab, false));
      b.addEventListener('keydown', (event) => {
        const step = { ArrowRight: 1, ArrowLeft: -1 }[event.key];
        if (!step) return;
        event.preventDefault();
        const next = buttons[(buttons.indexOf(b) + step + buttons.length) % buttons.length];
        activate(group, next.dataset.tab, true);
      });
    });
    panelsOf(group).forEach((p) => p.setAttribute('role', 'tabpanel'));

    let first = buttons[0].dataset.tab;
    if (group.hasAttribute('data-tabs-os')) {
      const os = detectOS();
      if (buttons.some((b) => b.dataset.tab === os)) first = os;
    }
    activate(group, first, false);
  }

  const groups = Array.from(document.querySelectorAll('[data-tabs]'));
  groups.forEach(init);

  // /interviews/setup/#tab or #loopback opens that method.
  function fromHash() {
    const name = (location.hash || '').replace('#', '');
    if (!name) return;
    groups.forEach((group) => { if (group.dataset.tabs === 'method') activate(group, name, false); });
  }
  fromHash();
  window.addEventListener('hashchange', fromHash);
})();
