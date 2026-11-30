(function () {
  const form = document.getElementById('chat-form');
  const input = document.getElementById('chat-input');
  const sendBtn = document.getElementById('chat-send');
  const messagesEl = document.getElementById('chat-messages');
  const recsEl = document.getElementById('recommendations-list');
  if (!form) return;

  const csrfToken = form.querySelector('[name=csrfmiddlewaretoken]').value;

  function clearEmptyState() {
    const empty = messagesEl.querySelector('.empty-state');
    if (empty) empty.remove();
  }

  function appendBubble(role, text) {
    clearEmptyState();
    const bubble = document.createElement('div');
    bubble.className = 'chat-bubble role-' + role;
    bubble.textContent = text;
    messagesEl.appendChild(bubble);
    messagesEl.scrollTop = messagesEl.scrollHeight;
    return bubble;
  }

  function prependRecommendations(recs) {
    if (!recs || !recs.length) return;
    const emptyNote = recsEl.querySelector('p');
    if (emptyNote) emptyNote.remove();
    recs.forEach((rec) => {
      const card = document.createElement('div');
      card.className = 'rec-card';
      const link = rec.url
        ? '<div style="margin-top:8px;"><a href="' + rec.url + '" target="_blank" rel="noopener">View posting &rarr;</a></div>'
        : '';
      card.innerHTML =
        '<div class="rec-title"></div>' +
        '<div class="rec-company"></div>' +
        '<div class="rec-rationale"></div>' + link;
      card.querySelector('.rec-title').textContent = rec.title;
      card.querySelector('.rec-company').textContent = rec.company;
      card.querySelector('.rec-rationale').textContent = rec.rationale;
      recsEl.prepend(card);
    });
  }

  input.addEventListener('keydown', function (e) {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      form.requestSubmit();
    }
  });

  form.addEventListener('submit', function (e) {
    e.preventDefault();
    const text = input.value.trim();
    if (!text) return;

    appendBubble('user', text);
    input.value = '';
    input.disabled = true;
    sendBtn.disabled = true;
    const pending = appendBubble('assistant role-pending', 'Thinking...');

    function handleEvent(evt) {
      if (evt.type === 'status') {
        pending.classList.add('role-pending');
        pending.textContent = evt.text;
      } else if (evt.type === 'token') {
        pending.classList.remove('role-pending');
        pending.textContent += evt.text;
        messagesEl.scrollTop = messagesEl.scrollHeight;
      } else if (evt.type === 'result') {
        pending.classList.remove('role-pending');
        pending.textContent = evt.reply;
        prependRecommendations(evt.recommendations);
        if (evt.title) {
          const titleEl = document.querySelector('.topbar-title');
          if (titleEl) titleEl.textContent = evt.title;
        }
      } else if (evt.type === 'error') {
        pending.classList.remove('role-pending');
        pending.textContent = 'Error: ' + evt.text;
      }
    }

    fetch(window.ADVISOR_SEND_URL, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': csrfToken,
      },
      body: JSON.stringify({ message: text }),
    })
      .then((res) => {
        if (!res.ok || !res.body) {
          throw new Error('Request failed (' + res.status + ')');
        }
        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';

        function pump() {
          return reader.read().then(({ done, value }) => {
            if (value) buffer += decoder.decode(value, { stream: true });
            let newlineIndex;
            while ((newlineIndex = buffer.indexOf('\n')) !== -1) {
              const line = buffer.slice(0, newlineIndex).trim();
              buffer = buffer.slice(newlineIndex + 1);
              if (line) handleEvent(JSON.parse(line));
            }
            if (!done) return pump();
          });
        }
        return pump();
      })
      .catch(() => {
        pending.classList.remove('role-pending');
        pending.textContent = 'Error: could not reach the server.';
      })
      .finally(() => {
        input.disabled = false;
        sendBtn.disabled = false;
        input.focus();
      });
  });
})();
