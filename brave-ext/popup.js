const DEFAULT_MODEL = 'meta-llama/llama-3.2-3b-instruct:free';

const apiKeyInput = document.getElementById('apiKey');
const modelInput = document.getElementById('model');
const pickBtn = document.getElementById('pickBtn');
const statusEl = document.getElementById('status');

function showStatus(msg, type = '') {
  statusEl.textContent = msg;
  statusEl.className = 'status' + (type ? ' ' + type : '');
  if (type === 'saved') setTimeout(() => { statusEl.textContent = ''; statusEl.className = 'status'; }, 2000);
}

// Load saved settings
chrome.storage.sync.get({ apiKey: '', model: DEFAULT_MODEL }, ({ apiKey, model }) => {
  apiKeyInput.value = apiKey;
  modelInput.value = model || DEFAULT_MODEL;
});

// Auto-save on blur
function saveSettings() {
  const apiKey = apiKeyInput.value.trim();
  const model = modelInput.value.trim() || DEFAULT_MODEL;
  chrome.storage.sync.set({ apiKey, model }, () => {
    showStatus('Settings saved', 'saved');
  });
}

apiKeyInput.addEventListener('blur', saveSettings);
modelInput.addEventListener('blur', saveSettings);

// Pick element button
pickBtn.addEventListener('click', async () => {
  const apiKey = apiKeyInput.value.trim();
  if (!apiKey) {
    showStatus('Enter your OpenRouter API key first.', 'error');
    return;
  }

  // Save before triggering so background has latest settings
  await new Promise((resolve) => {
    chrome.storage.sync.set(
      { apiKey, model: modelInput.value.trim() || DEFAULT_MODEL },
      resolve
    );
  });

  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab?.id) {
    showStatus('No active tab found.', 'error');
    return;
  }

  try {
    await chrome.tabs.sendMessage(tab.id, { action: 'startPicking' });
    window.close();
  } catch (_) {
    // Tab was open before extension loaded — inject the content script now
    try {
      await chrome.scripting.executeScript({ target: { tabId: tab.id }, files: ['content.js'] });
      await chrome.tabs.sendMessage(tab.id, { action: 'startPicking' });
      window.close();
    } catch (err) {
      showStatus('Cannot run on this page (try a normal http/https tab).', 'error');
    }
  }
});
