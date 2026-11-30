const OPENROUTER_URL = 'https://openrouter.ai/api/v1/chat/completions';
const DEFAULT_QUICKRESUME_BASE_URL = 'http://localhost:8000';

// The LLM only labels the posting (title + company). The description text is
// taken verbatim from the page by the content script, so it is never sent to
// the model for rewriting and never comes back as output tokens.
const SYSTEM_PROMPT = `Identify the job title and hiring company from the job posting excerpt.
Return ONLY a JSON object: {"title": string, "company": string}.
No markdown, no extra text. Use "" for company only if it cannot be determined.
If no explicit title is present, derive it from the page title (drop site-name suffixes like " - Indeed").`;

// Excerpt size sent to the model; titles and companies sit at the top of a posting.
const LLM_EXCERPT_CHARS = 1500;
const MAX_CONTENT_CHARS = 60000;

async function getSettings() {
  return new Promise((resolve) => {
    chrome.storage.sync.get({
      apiKey: '',
      model: 'meta-llama/llama-3.2-3b-instruct:free',
      quickresumeUrl: DEFAULT_QUICKRESUME_BASE_URL,
      quickresumeApiKey: '',
    }, resolve);
  });
}

async function labelWithLlm(excerpt, url, pageTitle, apiKey, model) {
  let response;
  try {
    response = await fetch(OPENROUTER_URL, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${apiKey}`,
        'Content-Type': 'application/json',
        'HTTP-Referer': 'https://quickresume.local',
        'X-Title': 'QuickResume JD Clipper',
      },
      body: JSON.stringify({
        model,
        max_tokens: 100,
        temperature: 0,
        messages: [
          { role: 'system', content: SYSTEM_PROMPT },
          { role: 'user', content: `URL: ${url}\nPage title: ${pageTitle || ''}\n\nExcerpt:\n${excerpt}` },
        ],
      }),
    });
  } catch (networkErr) {
    throw new Error(`[OpenRouter] Network error — cannot reach openrouter.ai. Check your internet connection. (${networkErr.message})`);
  }

  if (response.status === 401) {
    throw new Error('[OpenRouter] 401 Unauthorized — API key is invalid or expired. Update it in the popup.');
  }
  if (response.status === 402) {
    throw new Error('[OpenRouter] 402 Payment Required — your OpenRouter credits are exhausted.');
  }
  if (response.status === 429) {
    throw new Error('[OpenRouter] 429 Rate limited — too many requests. Wait a moment and try again.');
  }
  if (!response.ok) {
    let detail = '';
    try {
      const err = await response.json();
      detail = err?.error?.message || err?.error || '';
    } catch (_) {}
    throw new Error(`[OpenRouter] ${response.status} error${detail ? ': ' + detail : ''}`);
  }

  let data;
  try {
    data = await response.json();
  } catch (_) {
    throw new Error('[OpenRouter] Received a non-JSON response from the API.');
  }

  const raw = (data.choices?.[0]?.message?.content || '').trim();
  const cleaned = raw.replace(/^```(?:json)?\s*/i, '').replace(/\s*```$/, '').trim();
  try {
    const parsed = JSON.parse(cleaned);
    return { title: String(parsed.title || '').trim(), company: String(parsed.company || '').trim() };
  } catch (_) {
    // A labelling miss is not worth failing the clip over; fall back to the page title.
    return { title: '', company: '' };
  }
}

// Deterministic first: schema.org JobPosting JSON-LD (read by the content
// script) already carries title, company and description on most job boards,
// so those clips need no LLM call at all. The model is asked only for
// whichever of title/company is still missing, from a short excerpt.
async function extractJobDetails({ text, jobPosting, url, pageTitle }, apiKey, model) {
  let content = (text || '').trim();
  if (!content && jobPosting?.description) content = stripHtmlTags(jobPosting.description);
  content = content.slice(0, MAX_CONTENT_CHARS);

  let title = (jobPosting?.title || '').trim();
  let company = (jobPosting?.company || '').trim();

  if ((!title || !company) && apiKey) {
    const labels = await labelWithLlm(content.slice(0, LLM_EXCERPT_CHARS), url, pageTitle, apiKey, model);
    title = title || labels.title;
    company = company || labels.company;
  }

  return {
    title: title || (pageTitle || '').trim(),
    company,
    content,
    url,
  };
}

function stripHtmlTags(html) {
  return html
    .replace(/<(script|style)[^>]*>[\s\S]*?<\/\1>/gi, ' ')
    .replace(/<[^>]+>/g, ' ')
    .replace(/&nbsp;/g, ' ')
    .replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&amp;/g, '&')
    .replace(/[ \t]+/g, ' ')
    .replace(/\n\s*\n+/g, '\n')
    .trim();
}

async function pushJobDescription(jobData, quickresumeUrl, quickresumeApiKey) {
  const base = (quickresumeUrl || DEFAULT_QUICKRESUME_BASE_URL).replace(/\/$/, '');
  const pushUrl = `${base}/api/job-descriptions/push/`;

  let response;
  try {
    response = await fetch(pushUrl, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-API-Key': quickresumeApiKey || '',
      },
      body: JSON.stringify(jobData),
    });
  } catch (networkErr) {
    throw new Error(`[QuickResume] Cannot reach ${base} — is the server running and the URL correct in the extension settings? (${networkErr.message})`);
  }

  if (response.status === 401) {
    throw new Error('[QuickResume] 401 Unauthorized — set the correct QuickResume API key in the extension popup.');
  }
  if (response.status === 400) {
    let detail = '';
    try { detail = (await response.json())?.error || ''; } catch (_) {}
    throw new Error(`[QuickResume] 400 Bad request${detail ? ': ' + detail : ' — the extracted data was incomplete.'}`);
  }
  if (response.status === 404) {
    throw new Error('[QuickResume] 404 — /api/job-descriptions/push/ not found. Check the URL in the extension settings.');
  }
  if (response.status === 500) {
    throw new Error('[QuickResume] 500 Server error — check your Django logs for a traceback.');
  }
  if (!response.ok) {
    throw new Error(`[QuickResume] Unexpected ${response.status} response from the server.`);
  }

  return response.json();
}

chrome.runtime.onMessage.addListener((msg, sender) => {
  if (msg.action !== 'elementPicked') return;

  (async () => {
    const tabId = sender.tab?.id;
    if (!tabId) return;

    try {
      const { apiKey, model, quickresumeUrl, quickresumeApiKey } = await getSettings();

      const jobData = await extractJobDetails(msg, apiKey, model);
      await pushJobDescription(jobData, quickresumeUrl, quickresumeApiKey);

      chrome.tabs.sendMessage(tabId, { action: 'showToast', success: true });
    } catch (err) {
      chrome.tabs.sendMessage(tabId, {
        action: 'showToast',
        success: false,
        message: err.message,
      });
    }
  })();
});

// --- Ontario Public Service board capture -------------------------------
// gojobs.js parses the OPS board deterministically in the page and sends the
// structured rows here. No LLM call: unlike the general clipper, these
// postings arrive already in their final shape.
async function pushGovJobPostings(postings, quickresumeUrl, quickresumeApiKey) {
  const base = (quickresumeUrl || DEFAULT_QUICKRESUME_BASE_URL).replace(/\/$/, '');
  const captureUrl = `${base}/govjobs/api/capture/`;

  let response;
  try {
    response = await fetch(captureUrl, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-API-Key': quickresumeApiKey || '',
      },
      body: JSON.stringify({ source: 'gojobs_on', postings }),
    });
  } catch (networkErr) {
    throw new Error(`Cannot reach ${base} (${networkErr.message})`);
  }

  if (response.status === 401) throw new Error('401 — set your QuickResume API key in the extension popup.');
  if (response.status === 404) throw new Error('404 — /govjobs/api/capture/ not found. Is the govjobs app installed?');
  if (!response.ok) throw new Error(`Unexpected ${response.status} from the server.`);
  return response.json();
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg.action !== 'gojobsCaptured') return;

  (async () => {
    try {
      const { quickresumeUrl, quickresumeApiKey } = await getSettings();
      sendResponse(await pushGovJobPostings(msg.postings, quickresumeUrl, quickresumeApiKey));
    } catch (err) {
      sendResponse({ error: err.message });
    }
  })();

  return true; // keep the message channel open for the async reply
});
