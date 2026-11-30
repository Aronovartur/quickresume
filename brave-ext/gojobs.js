// Ontario Public Service board capture (gojobs.gov.on.ca only).
//
// Unlike the general JD clipper, this does NOT call an LLM. The OPS board
// renders its postings as label/value pairs in stable server-side markup, so
// the fields can be read straight off the DOM — no API key, no per-posting
// cost, no extraction variance.
//
// It only ever reads the page you are already looking at. It does not follow
// links, request other pages, or crawl in the background.
(() => {
  if (window.__qrGojobsLoaded) return;
  window.__qrGojobsLoaded = true;

  // Label text on the board -> the key the capture endpoint expects.
  const FIELD_LABELS = {
    'job id': 'external_id',
    'organization': 'organization',
    'ministry': 'organization',
    'division': 'division',
    'city': 'city',
    'location': 'location',
    'region': 'region',
    'job term': 'job_term',
    'position term': 'job_term',
    'salary': 'salary',
    'salary range': 'salary',
    'job code': 'category',
    'category': 'category',
    'job category': 'category',
    'language of position': 'language',
    'language': 'language',
    'closing date': 'closing_date',
    'closing': 'closing_date',
    'posted on': 'posted_on',
    'posted': 'posted_on',
    'job status': 'status',
    'position status': 'status',
    'status': 'status',
  };

  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const labelKey = (s) => clean(s).replace(/:$/, '').toLowerCase();

  function jobIdFromUrl(href) {
    const m = /[?&]JobID=(\d+)/i.exec(href || '');
    return m ? m[1] : '';
  }

  // The board mixes <dt>/<dd>, <th>/<td>, and "<strong>Label:</strong> value"
  // inline markup, so read the value for whichever shape a label appears in.
  function valueFor(labelNode) {
    const tag = labelNode.tagName.toLowerCase();
    const next = labelNode.nextElementSibling;

    if (tag === 'dt' && next && next.tagName.toLowerCase() === 'dd') return clean(next.textContent);
    if (tag === 'th') {
      if (next && next.tagName.toLowerCase() === 'td') return clean(next.textContent);
      const row = labelNode.closest('tr');
      const below = row && row.nextElementSibling;
      const cell = below && below.querySelector('td');
      if (cell) return clean(cell.textContent);
    }
    const tail = clean(labelNode.nextSibling && labelNode.nextSibling.nodeType === Node.TEXT_NODE
      ? labelNode.nextSibling.textContent : '');
    if (tail) return tail;
    if (next && ['span', 'div', 'td', 'p'].includes(next.tagName.toLowerCase())) {
      return clean(next.textContent);
    }
    return '';
  }

  function readLabelledFields(root) {
    const out = {};
    root.querySelectorAll('dt, th, strong, b, label').forEach((node) => {
      const key = FIELD_LABELS[labelKey(node.textContent)];
      if (!key || out[key]) return;
      const value = valueFor(node);
      if (value) out[key] = value;
    });
    return out;
  }

  function descriptionText() {
    const el = document.querySelector('.job-description, #jobDescription, main') || document.body;
    // innerText, not textContent: textContent runs block elements together
    // ("Lead policy work.Advise the ministry.") and would also pull in
    // <script>/<style> bodies. innerText reflects what is actually rendered,
    // line breaks intact. It is layout-dependent, so fall back to textContent
    // if the element is not being rendered.
    const text = el.innerText || el.textContent || '';
    return text.replace(/[ \t\u00a0]+/g, ' ').replace(/\n\s*\n+/g, '\n\n').trim();
  }

  // A Preview.aspx page: one posting, in full.
  function capturePreviewPage() {
    if (/not current|no longer available/i.test(document.body.textContent)) return [];

    const fields = readLabelledFields(document);
    const id = jobIdFromUrl(location.href) || fields.external_id;
    if (!id) return [];

    const heading = document.querySelector('h1, h2');
    return [{
      ...fields,
      external_id: id,
      title: clean(heading && heading.textContent),
      description: descriptionText(),
      source_url: location.href,
    }];
  }

  // A results page: the summary rows the user is looking at.
  function captureResultsPage() {
    const seen = new Set();
    const rows = [];
    document.querySelectorAll('a[href*="Preview.aspx"]').forEach((link) => {
      const id = jobIdFromUrl(link.getAttribute('href'));
      const title = clean(link.textContent);
      if (!id || !title || seen.has(id)) return;
      seen.add(id);

      // Fields for this posting live in the row that contains its link.
      const row = link.closest('tr, li, article, .job, div');
      const fields = row ? readLabelledFields(row) : {};
      rows.push({
        ...fields,
        external_id: id,
        title,
        source_url: new URL(link.getAttribute('href'), location.origin).href,
      });
    });
    return rows;
  }

  function toast(message, colour) {
    const el = document.createElement('div');
    el.textContent = message;
    Object.assign(el.style, {
      position: 'fixed', bottom: '20px', right: '20px', zIndex: 2147483647,
      background: colour || '#16a34a', color: '#fff', padding: '10px 14px',
      borderRadius: '6px', font: '14px/1.4 system-ui, sans-serif',
      boxShadow: '0 2px 10px rgba(0,0,0,.25)', maxWidth: '320px',
    });
    document.body.appendChild(el);
    setTimeout(() => el.remove(), 4000);
  }

  function sendPostings(postings) {
    if (!postings.length) return;
    chrome.runtime.sendMessage(
      { action: 'gojobsCaptured', postings },
      (reply) => {
        if (chrome.runtime.lastError) return;
        if (!reply) return;
        if (reply.error) {
          toast(`QuickResume: ${reply.error}`, '#dc2626');
        } else {
          const { created = 0, updated = 0, failed = 0 } = reply;
          toast(
            `QuickResume: ${created} new, ${updated} updated` + (failed ? `, ${failed} failed` : ''),
          );
        }
      },
    );
  }

  // The results list can still be filling in (or repaginating in place) after
  // document_idle, so a single run at load can see zero rows even though the
  // page ends up full of them a moment later. Re-scan on DOM changes and only
  // send rows not already sent from this page, so browsing the list captures
  // stubs the same way clicking into Preview.aspx captures a full posting.
  const sentResultIds = new Set();
  let resultsScanTimer = null;

  function scanResultsPage() {
    const fresh = captureResultsPage().filter((row) => !sentResultIds.has(row.external_id));
    if (!fresh.length) return;
    fresh.forEach((row) => sentResultIds.add(row.external_id));
    sendPostings(fresh);
  }

  function scheduleResultsScan() {
    clearTimeout(resultsScanTimer);
    resultsScanTimer = setTimeout(scanResultsPage, 400);
  }

  function run() {
    if (/\/Preview\.aspx/i.test(location.pathname)) {
      sendPostings(capturePreviewPage());
      return;
    }
    scanResultsPage();
    new MutationObserver(scheduleResultsScan).observe(document.body, { childList: true, subtree: true });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', run, { once: true });
  } else {
    run();
  }
})();
