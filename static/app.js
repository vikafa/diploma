"use strict";

(() => {
  const byId = (id) => document.getElementById(id);
  const form = byId("message-form");
  const input = byId("question");
  const send = byId("send-button");
  const conversation = byId("conversation");
  const messages = byId("messages");
  const welcome = byId("welcome");
  const activity = byId("activity");
  const formError = byId("form-error");
  let sending = false;
  let fetching = false;
  let ready = false;
  let profile = null;
  let processing = false;
  let lastSignature = "";
  let pending = [];
  let timer;
  let healthTimer;

  function refreshInput() {
    byId("character-count").textContent = `${input.value.length} / 2000`;
    send.disabled = sending || processing || !ready || !profile || !input.value.trim() || input.value.length > 2000;
    input.style.height = "auto";
    input.style.height = `${Math.min(input.scrollHeight, 150)}px`;
  }

  function showError(text) {
    formError.textContent = text;
    formError.hidden = !text;
  }

  async function request(path, options = {}) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 20000);
    try {
      const headers = { ...options.headers };
      const response = await fetch(path, { credentials: "same-origin", ...options, headers, signal: controller.signal });
      if (!response.ok) {
        const error = new Error("request_failed");
        error.status = response.status;
        throw error;
      }
      return await response.json();
    } finally { clearTimeout(timeout); }
  }

  function serviceNotice(text) {
    byId("service-notice-text").textContent = text;
    byId("service-notice").hidden = !text;
  }

  async function checkHealth() {
    try {
      const health = await request("/api/health");
      const db = health.database === true || ["ok", "ready", "connected"].includes(health.database);
      ready = db && Boolean(health.yandex_configured);
      const connection = byId("connection");
      connection.className = `connection ${ready ? "ready" : "unavailable"}`;
      byId("connection-label").textContent = ready ? "На связи" : "Настройка подключения";
      if (!ready) {
        serviceNotice("Помощник ещё не подключён. История и ответы будут доступны после завершения настройки сервиса.");
      } else if (!health.knowledge_count) {
        serviceNotice("База знаний пока не заполнена. Если ответ не найден, для обработки вопроса потребуется сотрудник поддержки.");
      } else if (!health.telegram_configured) {
        serviceNotice("Ответы по документации доступны. Передача новых вопросов сотруднику пока не подключена.");
      } else { serviceNotice(""); }
    } catch (_) {
      ready = false;
      byId("connection").className = "connection unavailable";
      byId("connection-label").textContent = "Нет соединения";
      serviceNotice("Не удалось связаться с помощником. Проверьте соединение и попробуйте ещё раз. Текст вашего вопроса останется в поле ввода.");
    }
    refreshInput();
  }

  function safeSourceUrl(raw) {
    if (typeof raw !== "string" || !raw.trim()) return null;
    try {
      if (raw.startsWith("/api/knowledge/") && !raw.includes("\\")) {
        const url = new URL(raw, location.origin);
        return url.origin === location.origin ? url.href : null;
      }
      const url = new URL(raw);
      return ["https:", "http:"].includes(url.protocol) ? url.href : null;
    } catch (_) { return null; }
  }

  function statusText(status) {
    return ({ processing: "Подготавливаю ответ…", waiting: "Вопрос передан сотруднику. Ответ появится здесь после проверки.", draft: "Сотрудник проверяет подготовленное разъяснение.", pending: "Вопрос передан сотруднику. Ответ появится здесь после проверки.", waiting_staff: "Вопрос передан сотруднику. Ответ появится здесь после проверки.", escalate: "Для ответа требуется уточнение у сотрудника поддержки.", pending_review: "Сотрудник проверяет подготовленное разъяснение.", error: "Не удалось подготовить ответ. Попробуйте отправить вопрос позднее." })[status] || "";
  }

  function renderMessage(message) {
    const user = message.role === "user";
    const article = document.createElement("article");
    article.className = `message ${user ? "user" : "assistant"}`;
    if (/^[a-z_]+$/.test(message.status || "")) article.classList.add(`status-${message.status}`);
    article.dataset.messageId = String(message.id ?? "");
    const avatar = document.createElement("div");
    avatar.className = "avatar";
    avatar.setAttribute("aria-hidden", "true");
    avatar.textContent = user ? "Вы" : "Кит";
    const body = document.createElement("div");
    body.className = "message-body";
    const meta = document.createElement("div");
    meta.className = "message-meta";
    const label = document.createElement("span");
    label.textContent = user ? "Вы" : "Кит · СтройкAI";
    meta.append(label);
    if (message.created_at) {
      const date = new Date(message.created_at);
      if (!Number.isNaN(date.valueOf())) {
        const time = document.createElement("time");
        time.dateTime = date.toISOString();
        time.textContent = date.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" });
        meta.append(time);
      }
    }
    const text = document.createElement("div");
    text.className = "message-text";
    text.textContent = typeof message.text === "string" && message.text.trim() ? message.text : statusText(message.status);
    if (!user && Array.isArray(message.blocks) && message.blocks.length) {
      text.textContent = '';
      for (const block of message.blocks) {
        const paragraph = document.createElement('div');
        paragraph.className = 'instruction-block';
        paragraph.textContent = typeof block.text === 'string' ? block.text : '';
        text.append(paragraph);
        for (const item of (Array.isArray(block.images) ? block.images : [])) {
          if (!/^\/static\/knowledge-images\/[a-f0-9]{24}\.(png|jpg|webp)$/.test(item.url || '')) continue;
          const figure = document.createElement('figure');
          figure.className = 'instruction-image';
          const link = document.createElement('a');
          link.href = item.url; link.target = '_blank'; link.rel = 'noopener noreferrer';
          const img = document.createElement('img');
          img.src = item.url; img.alt = item.caption || 'Скриншот из инструкции СтройкAI';
          img.loading = 'lazy';
          img.addEventListener('error', () => { img.hidden = true; caption.textContent = 'Изображение недоступно. Откройте источник ответа ниже.'; });
          link.append(img);
          const caption = document.createElement('figcaption');
          caption.textContent = 'Скриншот из справки СтройкAI · нажмите, чтобы увеличить';
          figure.append(link, caption); text.append(figure);
        }
      }
    }
    body.append(meta, text);
    const sources = Array.isArray(message.sources) ? message.sources : [];
    const valid = sources.map((source) => ({ ...source, safeUrl: safeSourceUrl(source.url) })).filter((source) => source.safeUrl);
    if (valid.length && !user) {
      const list = document.createElement("div");
      list.className = "sources";
      const heading = document.createElement("span");
      heading.className = "source-label";
      heading.textContent = "Источники ответа";
      list.append(heading);
      const used = new Set();
      valid.forEach((source) => {
        if (used.has(source.safeUrl)) return;
        used.add(source.safeUrl);
        const link = document.createElement("a");
        link.className = "source-link";
        link.href = source.safeUrl;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        link.textContent = `${source.title || "Открыть источник"} ↗`;
        list.append(link);
      });
      body.append(list);
    }
    if (!user && message.actions_active && Array.isArray(message.actions) && message.actions.length) {
      const actions = document.createElement('div');
      actions.className = 'chat-actions';
      for (const action of message.actions) {
        const button = document.createElement('button');
        button.type = 'button'; button.textContent = action.label;
        button.addEventListener('click', () => submitText(action.text, message.id));
        actions.append(button);
      }
      body.append(actions);
    }
    if (!user && message.feedback_enabled && message.case_id && message.status === 'done') {
      const card = document.createElement('div');
      card.className = 'feedback-card';
      const label = document.createElement('p'); label.textContent = 'Удалось решить вопрос?';
      const buttons = document.createElement('div'); buttons.className = 'chat-actions';
      const note = document.createElement('p'); note.className = 'feedback-note'; note.setAttribute('aria-live','polite');
      if (message.feedback) note.textContent = message.feedback === 'yes' ? 'Спасибо! Оценка «Вопрос решён» сохранена.' :
        'Спасибо за оценку. Опишите, что осталось непонятным, или попросите подключить специалиста.';
      for (const [value, title] of [['yes','Да'],['no','Нет'],['partial','Решён не полностью']]) {
        const button = document.createElement('button'); button.type = 'button'; button.textContent = title;
        button.setAttribute('aria-pressed', String(message.feedback === value));
        if (message.feedback === value) button.classList.add('selected');
        button.addEventListener('click', async () => {
          if (button.disabled) return;
          [...buttons.children].forEach(b => { b.disabled = true; });
          try {
            await request(`/api/messages/${encodeURIComponent(message.id)}/feedback`, {
              method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({value})});
            await loadHistory();
          } catch (_) { note.textContent = 'Не удалось сохранить оценку. Попробуйте ещё раз.'; }
          finally { [...buttons.children].forEach(b => { b.disabled = false; }); }
        });
        buttons.append(button);
      }
      card.append(label,buttons,note); body.append(card);
    }
    article.append(avatar, body);
    return article;
  }

  function renderHistory(data) {
    const items = (Array.isArray(data.messages) ? data.messages : []).filter((message) => ["user", "assistant"].includes(message.role));
    pending = Array.isArray(data.pending) ? data.pending : [];
    const signature = JSON.stringify(items);
    const wasNearBottom = conversation.scrollHeight - conversation.scrollTop - conversation.clientHeight < 110;
    if (signature !== lastSignature) {
      const previous = new Map([...messages.children].map((node) => [node.dataset.messageId, node]));
      const nextIds = new Set();
      for (const item of items) {
        const id = String(item.id ?? "");
        nextIds.add(id);
        const fingerprint = JSON.stringify(item);
        const existing = previous.get(id);
        if (existing && existing.dataset.fingerprint === fingerprint) continue;
        const node = renderMessage(item);
        node.dataset.fingerprint = fingerprint;
        if (existing) existing.replaceWith(node); else messages.append(node);
      }
      for (const [id, node] of previous) if (!nextIds.has(id)) node.remove();
      lastSignature = signature;
      welcome.hidden = items.length > 0;
      if (wasNearBottom || sending) conversation.scrollTop = conversation.scrollHeight;
    }
    processing = items.some((message) => message.status === "processing");
    activity.hidden = !sending && !processing;
    conversation.setAttribute("aria-busy", String(sending || processing));
    refreshInput();
  }

  async function loadHistory() {
    if (fetching || document.hidden) return;
    fetching = true;
    try {
      const data = await request("/api/messages");
      renderHistory(data);
    } catch (_) {
      // Keep the last successful history and the user's unsent text on screen.
    } finally { fetching = false; }
  }

  function schedulePoll() {
    clearTimeout(timer);
    timer = setTimeout(async () => {
      await loadHistory();
      schedulePoll();
    }, sending || processing || pending.length ? 3000 : 5000);
  }

  async function submitText(text, originMid = null) {
    if (sending || processing || !ready || !profile || !text) return;
    if (text.length > 2000) { showError("Сократите вопрос до 2000 символов."); return; }
    sending = true;
    refreshInput();
    showError("");
    activity.hidden = false;
    conversation.setAttribute("aria-busy", "true");
    try {
      await request("/api/messages", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ text, origin_mid:originMid }) });
      if (!originMid && input.value.trim() === text) input.value = "";
      await loadHistory();
      conversation.scrollTop = conversation.scrollHeight;
    } catch (error) {
      const messages = {
        409: "Сначала заполните данные для знакомства. Обновите страницу, если форма не открылась.",
        422: "Проверьте вопрос: он не должен быть пустым или длиннее 2000 символов.",
        429: originMid ? 'Шаг уже изменился или запрос ещё обрабатывается. Используйте кнопки последнего сообщения.' : "Слишком много запросов. Подождите немного и повторите отправку.",
        503: "Помощник временно недоступен. Ваш вопрос сохранён в поле ввода.",
      };
      showError(messages[error.status] || "Не удалось подтвердить отправку. Проверьте историю перед повторной отправкой — вопрос мог уже поступить в обработку.");
      await loadHistory();
      void checkHealth();
    } finally {
      sending = false;
      refreshInput();
      await loadHistory();
      activity.hidden = !processing;
      schedulePoll();
      input.focus({ preventScroll: true });
    }
  }
  form.addEventListener('submit', event => { event.preventDefault(); void submitText(input.value.trim()); });

  input.addEventListener("input", refreshInput);
  function showProfile() {
    for (const key of ['name','company','position']) byId(`profile-${key}`).value = profile?.[key] || '';
    byId('profile-panel').hidden = false;
    byId('profile-cancel').hidden = !profile;
    byId('profile-name').focus();
  }
  function profileSummary() {
    byId('profile-summary').hidden = !profile;
    byId('profile-label').textContent = profile ? `${profile.name} · ${profile.company} · ${profile.position}` : '';
    refreshInput();
  }
  async function loadProfile() {
    try {
      const data = await request('/api/profile');
      profile = data.name ? data : null;
      profileSummary();
      if (!profile) showProfile();
    } catch (_) { showError('Не удалось загрузить данные профиля. Обновите страницу.'); }
  }
  byId('profile-edit').addEventListener('click',showProfile);
  byId('profile-cancel').addEventListener('click',() => { byId('profile-panel').hidden = true; });
  byId('profile-form').addEventListener('submit',async event => {
    event.preventDefault();
    const button=event.submitter;
    button.disabled=true;
    const data=Object.fromEntries(['name','company','position'].map(key => [key,byId(`profile-${key}`).value.trim()]));
    try {
      profile=await request('/api/profile',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
      byId('profile-panel').hidden=true;
      byId('profile-error').hidden=true;
      profileSummary();
      await loadHistory();
      input.focus();
    } catch (_) {
      byId('profile-error').textContent='Не удалось сохранить данные. Заполните все поля и повторите попытку.';
      byId('profile-error').hidden=false;
    } finally { button.disabled=false; }
  });
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing && matchMedia("(min-width: 751px)").matches) {
      event.preventDefault();
      if (!send.disabled) form.requestSubmit();
    }
  });
  document.querySelectorAll(".suggestion").forEach((button) => button.addEventListener("click", () => {
    input.value = button.dataset.question || "";
    refreshInput();
    input.focus();
  }));
  byId("retry-connection").addEventListener("click", async () => { await checkHealth(); await loadHistory(); });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) { void checkHealth(); void loadHistory(); schedulePoll(); }
  });
  window.addEventListener("online", () => { void checkHealth(); void loadHistory(); });
  window.addEventListener("pagehide", () => { clearTimeout(timer); clearInterval(healthTimer); });
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) {
      void checkHealth(); void loadHistory(); schedulePoll();
      clearInterval(healthTimer);
      healthTimer = setInterval(() => { if (!document.hidden) void checkHealth(); }, 30000);
    }
  });
  refreshInput();
  void checkHealth();
  // Establish the session cookie before the profile request to avoid two new sessions.
  void loadHistory().then(loadProfile);
  schedulePoll();
  healthTimer = setInterval(() => { if (!document.hidden) void checkHealth(); }, 30000);
})();
