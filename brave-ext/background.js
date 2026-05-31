const OPENROUTER_URL = 'https://openrouter.ai/api/v1/chat/completions';
const QUICKRESUME_URL = 'http://localhost:8888/api/job-descriptions/push/';

const SYSTEM_PROMPT = `You are a job posting parser. Extract the job information from the HTML provided.

Return ONLY a valid JSON object with exactly these four keys:
- "title": the job title (string, e.g. "Senior Software Engineer")
- "company": the company name (string, e.g. "Acme Corp")
- "content": the full job description as clean plain text with no HTML tags (string)
- "url": the page URL provided by the user (string)

Rules:
- Never wrap the JSON in markdown code fences or add any extra text.
- If you cannot determine title or company, use an empty string.
- Strip all HTML tags from content but preserve line breaks as newlines.
- Keep content complete — do not summarise or truncate it.`;

async function getSettings() {
  return new Promise((resolve) => {
    chrome.storage.sync.get({ apiKey: '', model: 'meta-llama/llama-3.2-3b-instruct:free' }, resolve);
  });
}

async function extractJobDetails(html, url, apiKey, model) {
  const truncatedHtml = html.length > 20000 ? html.slice(0, 20000) + '…' : html;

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
        messages: [
          { role: 'system', content: SYSTEM_PROMPT },
          { role: 'user', content: `URL: ${url}\n\nHTML:\n${truncatedHtml}` },
        ],
        temperature: 0,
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
  if (!raw) {
    const finishReason = data.choices?.[0]?.finish_reason;
    throw new Error(`[OpenRouter] Model returned an empty response (finish_reason: ${finishReason || 'unknown'}). Try a different model.`);
  }

  // Strip markdown code fences if model wraps response anyway
  const cleaned = raw
    .replace(/^```(?:json)?\s*/i, '')
    .replace(/\s*```$/, '')
    .trim();

  let parsed;
  try {
    parsed = JSON.parse(cleaned);
  } catch (_) {
    const preview = cleaned.slice(0, 120).replace(/\n/g, ' ');
    throw new Error(`[OpenRouter] Model returned invalid JSON. Raw output: "${preview}…". Try google/gemini-flash-1.5-8b.`);
  }

  parsed.url = url;
  return parsed;
}

async function pushJobDescription(jobData) {
  let response;
  try {
    response = await fetch(QUICKRESUME_URL, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(jobData),
    });
  } catch (networkErr) {
    throw new Error(`[QuickResume] Cannot reach localhost:8000 — is the Django server running? (${networkErr.message})`);
  }

  if (response.status === 400) {
    let detail = '';
    try { detail = (await response.json())?.error || ''; } catch (_) {}
    throw new Error(`[QuickResume] 400 Bad request${detail ? ': ' + detail : ' — the extracted data was incomplete.'}`);
  }
  if (response.status === 404) {
    throw new Error('[QuickResume] 404 — /api/job-descriptions/push/ not found. Check Django urls.py.');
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
      const { apiKey, model } = await getSettings();

      if (!apiKey) {
        chrome.tabs.sendMessage(tabId, {
          action: 'showToast',
          success: false,
          message: '[Config] No OpenRouter API key set — open the extension popup to configure it.',
        });
        return;
      }

      const jobData = await extractJobDetails(msg.html, msg.url, apiKey, model);
      await pushJobDescription(jobData);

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
