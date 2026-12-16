import { highlightCode, normalizeLanguage } from "./highlighter.js";
import { copyTextWithFeedback } from "./explorer.js";
import { renderMarkdown } from "./markdown.js";

const IGNORE_DIRS = new Set([
  "node_modules",
  ".git",
  "target",
  "build",
  "dist",
  "__pycache__",
  ".venv",
]);

const MAX_LOCAL_FILE_BYTES = 60 * 1024;
const MAX_LOCAL_FILES_DROP = 20;

function formatTime(isoString) {
  if (!isoString) return "";
  const date = new Date(isoString);
  if (Number.isNaN(date.getTime())) return "";
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

function isIgnoredLocalPath(relPath) {
  const parts = String(relPath || "")
    .replace(/\\/g, "/")
    .split("/")
    .filter(Boolean);
  for (let i = 0; i < parts.length; i += 1) {
    if (IGNORE_DIRS.has(parts[i])) return true;
  }
  return false;
}

async function readEntryFilesRecursive(entry, prefix, bucket) {
  if (!entry || bucket.length >= MAX_LOCAL_FILES_DROP) return;
  if (entry.isFile) {
    const rel = prefix ? `${prefix}/${entry.name}` : entry.name;
    if (isIgnoredLocalPath(rel)) return;
    await new Promise((resolve) => {
      entry.file(
        (file) => {
          bucket.push({ file, relPath: rel });
          resolve();
        },
        () => resolve()
      );
    });
  } else if (entry.isDirectory) {
    if (IGNORE_DIRS.has(entry.name)) return;
    const nextPrefix = prefix ? `${prefix}/${entry.name}` : entry.name;
    const reader = entry.createReader();
    await new Promise((resolve) => {
      function readBatch() {
        reader.readEntries(
          async (entries) => {
            if (!entries || entries.length === 0) {
              resolve();
              return;
            }
            for (const child of entries) {
              if (bucket.length >= MAX_LOCAL_FILES_DROP) break;
              await readEntryFilesRecursive(child, nextPrefix, bucket);
            }
            readBatch();
          },
          () => resolve()
        );
      }
      readBatch();
    });
  }
}

async function readTextFromFile(file) {
  if (!file || file.size > MAX_LOCAL_FILE_BYTES * 3) return null;
  try {
    const slice = file.size > MAX_LOCAL_FILE_BYTES ? file.slice(0, MAX_LOCAL_FILE_BYTES) : file;
    const buf = await slice.arrayBuffer();
    const bytes = new Uint8Array(buf);
    const checkLen = Math.min(bytes.length, 4096);
    for (let i = 0; i < checkLen; i += 1) {
      if (bytes[i] === 0) return null; // binary
    }
    return new TextDecoder("utf-8").decode(bytes);
  } catch {
    return null;
  }
}

export function createChat({ getIdentity, getMemberDisplayName, getWorkspaceContext, sendFrame, onAccessDenied }) {
  const messagesEl = document.getElementById("chat-messages");
  const aiMessagesEl = document.getElementById("ai-messages");
  const viewTabChatBtn = document.getElementById("view-tab-chat");
  const viewTabAiBtn = document.getElementById("view-tab-ai");
  const chatUnreadBadgeEl = document.getElementById("chat-unread-badge");
  const rightPanelBadgeEl = document.getElementById("right-panel-badge");
  const btnAiNewChat = document.getElementById("btn-ai-new-chat");
  const formEl = document.getElementById("chat-form");
  const modeTextBtn = document.getElementById("chat-mode-text");
  const modeSnippetBtn = document.getElementById("chat-mode-snippet");
  const modeAiBtn = document.getElementById("chat-mode-ai");
  const snippetFieldsEl = document.getElementById("snippet-fields");
  const snippetLangEl = document.getElementById("snippet-lang");
  const snippetTitleEl = document.getElementById("snippet-title");
  const aiControlsBarEl = document.getElementById("ai-controls-bar");
  const aiVisRoomRadio = document.getElementById("ai-vis-room");
  const aiChipsEl = document.getElementById("ai-context-chips");
  const mentionMenuEl = document.getElementById("ai-mention-menu");
  const inputEl = document.getElementById("chat-input");
  const sendBtn = document.getElementById("chat-send-btn");

  const seenIds = new Set();
  let mode = "text"; // "text" | "snippet" | "ai"
  let aiSending = false;
  let unreadGroupCount = 0;

  // Separate per-workspace AI thread entries (stored in memory per room so switching rooms keeps threads clean)
  const aiHistoryByWorkspace = new Map();

  // Attached context items: { key, kind: "file"|"dir"|"local", ref?, name?, content?, label }
  let contextItems = [];
  let cachedWorkspaceEntries = null;
  let cachedWorkspaceId = null;

  // @-mention autocomplete state
  let mentionOpen = false;
  let mentionMatches = [];
  let mentionSelectedIdx = 0;
  let mentionTriggerStart = -1;

  function currentCtx() {
    if (typeof getWorkspaceContext === "function") {
      return getWorkspaceContext();
    }
    return { workspaceId: "public", accessToken: "" };
  }

  function authHeaders() {
    const { accessToken } = currentCtx();
    return accessToken ? { "X-Workspace-Token": accessToken } : {};
  }

  function updateUnreadBadge() {
    if (!chatUnreadBadgeEl) return;
    if (unreadGroupCount > 0 && mode === "ai") {
      chatUnreadBadgeEl.textContent = unreadGroupCount > 99 ? "99+" : String(unreadGroupCount);
      chatUnreadBadgeEl.classList.remove("hidden");
    } else {
      chatUnreadBadgeEl.classList.add("hidden");
    }
  }

  function renderAiEmptyState() {
    if (!aiMessagesEl) return;
    aiMessagesEl.innerHTML = "";
    const empty = document.createElement("div");
    empty.className = "empty-state ai-empty-state";
    const title = document.createElement("div");
    title.className = "ai-empty-title";
    title.textContent = "Không gian hỏi đáp Trợ lý AI (tách riêng với Thảo luận nhóm)";
    const desc = document.createElement("div");
    desc.className = "ai-empty-desc";
    desc.innerHTML =
      "Gõ <code>@</code> hoặc kéo thả file/thư mục từ Cây thư mục vào khung nhập bên dưới để hỏi, giải thích hoặc sửa lỗi mã nguồn.";
    empty.append(title, desc);
    aiMessagesEl.appendChild(empty);
  }

  function renderAiThreadForCurrentWorkspace() {
    if (!aiMessagesEl) return;
    const wid = currentCtx().workspaceId || "public";
    const entries = aiHistoryByWorkspace.get(wid) || [];
    if (entries.length === 0) {
      renderAiEmptyState();
      return;
    }
    aiMessagesEl.innerHTML = "";
    const frag = document.createDocumentFragment();
    for (const entry of entries) {
      frag.appendChild(buildAiThreadCard(entry));
    }
    aiMessagesEl.appendChild(frag);
    aiMessagesEl.scrollTop = aiMessagesEl.scrollHeight;
  }

  function setMode(nextMode) {
    mode = nextMode === "snippet" || nextMode === "ai" ? nextMode : "text";
    const isText = mode === "text";
    const isSnippet = mode === "snippet";
    const isAi = mode === "ai";

    modeTextBtn.classList.toggle("active", isText);
    modeTextBtn.setAttribute("aria-selected", isText ? "true" : "false");
    modeSnippetBtn.classList.toggle("active", isSnippet);
    modeSnippetBtn.setAttribute("aria-selected", isSnippet ? "true" : "false");
    if (modeAiBtn) {
      modeAiBtn.classList.toggle("active", isAi);
      modeAiBtn.setAttribute("aria-selected", isAi ? "true" : "false");
    }

    // Sync dedicated top panel view: Thảo luận nhóm (#chat-messages) vs Trợ lý AI (#ai-messages)
    if (viewTabChatBtn && viewTabAiBtn) {
      viewTabChatBtn.classList.toggle("active", !isAi);
      viewTabChatBtn.setAttribute("aria-selected", !isAi ? "true" : "false");
      viewTabAiBtn.classList.toggle("active", isAi);
      viewTabAiBtn.setAttribute("aria-selected", isAi ? "true" : "false");
    }
    if (rightPanelBadgeEl) {
      rightPanelBadgeEl.textContent = isAi ? "Gemini AI" : "Real-time WS";
    }
    if (btnAiNewChat) {
      btnAiNewChat.classList.toggle("hidden", !isAi);
    }
    messagesEl.classList.toggle("hidden", isAi);
    if (aiMessagesEl) {
      aiMessagesEl.classList.toggle("hidden", !isAi);
    }

    if (!isAi) {
      unreadGroupCount = 0;
      scrollToBottom();
    } else if (aiMessagesEl) {
      aiMessagesEl.scrollTop = aiMessagesEl.scrollHeight;
    }
    updateUnreadBadge();

    snippetFieldsEl.classList.toggle("hidden", !isSnippet);
    if (aiControlsBarEl) {
      aiControlsBarEl.classList.toggle("hidden", !isAi);
    }
    inputEl.classList.toggle("is-code-mode", isSnippet);

    if (isSnippet) {
      inputEl.placeholder = "Dán hoặc nhập đoạn mã nguồn... (Ctrl+Enter để gửi)";
      sendBtn.textContent = "Gửi";
      closeMentionMenu();
    } else if (isAi) {
      inputEl.placeholder = "Hỏi AI về mã nguồn... (gõ @ để chọn file/thư mục, Enter để gửi)";
      sendBtn.textContent = aiSending ? "Đang hỏi..." : "Hỏi AI";
      ensureContextEntriesLoaded();
    } else {
      inputEl.placeholder = "Nhập tin nhắn... (Enter để gửi, Shift+Enter xuống dòng, gõ @ai để hỏi nhanh)";
      sendBtn.textContent = "Gửi";
      closeMentionMenu();
    }
  }

  function removeEmptyState() {
    const empty = messagesEl.querySelector(".empty-state");
    if (empty) empty.remove();
  }

  function scrollToBottom() {
    messagesEl.scrollTop = messagesEl.scrollHeight;
  }

  function buildMessageNode(msg) {
    const isSystem = msg.msg_type === "system";
    const isAi = msg.msg_type === "ai";
    const card = document.createElement("div");
    card.className = isSystem
      ? "chat-msg chat-msg-system"
      : isAi
      ? "chat-msg chat-msg-ai"
      : "chat-msg";
    if (msg.id != null) {
      card.dataset.msgId = String(msg.id);
    }

    if (isSystem) {
      const header = document.createElement("div");
      header.className = "chat-msg-header";
      const label = document.createElement("span");
      label.className = "chat-sender";
      label.textContent = "Hệ thống";
      const time = document.createElement("span");
      time.className = "chat-time";
      time.textContent = formatTime(msg.created_at);
      header.append(label, time);

      const body = document.createElement("div");
      body.className = "chat-system-body";
      body.textContent = msg.content || "";

      card.append(header, body);
      return card;
    }

    if (isAi) {
      const header = document.createElement("div");
      header.className = "chat-msg-header";

      const senderGroup = document.createElement("div");
      senderGroup.className = "ai-msg-sender-group";

      const sender = document.createElement("span");
      sender.className = "chat-sender ai-sender-badge";
      sender.textContent = "Trợ lý AI";
      senderGroup.appendChild(sender);

      const scopeTag = document.createElement("span");
      scopeTag.className = "ai-scope-tag ai-scope-shared";
      scopeTag.textContent = "Chia sẻ phòng";
      senderGroup.appendChild(scopeTag);

      if (msg.language) {
        const modelTag = document.createElement("span");
        modelTag.className = "count-chip";
        modelTag.textContent = msg.language;
        senderGroup.appendChild(modelTag);
      }

      const time = document.createElement("span");
      time.className = "chat-time";
      time.textContent = formatTime(msg.created_at);
      header.append(senderGroup, time);
      card.appendChild(header);

      if (msg.title) {
        const promptLine = document.createElement("div");
        promptLine.className = "ai-prompt-echo";
        promptLine.textContent = msg.title;
        card.appendChild(promptLine);
      }

      card.appendChild(renderMarkdown(msg.content || ""));
      return card;
    }

    const header = document.createElement("div");
    header.className = "chat-msg-header";
    const sender = document.createElement("span");
    sender.className = "chat-sender";
    const resolvedName =
      (typeof msg.sender_name === "string" && msg.sender_name.trim()) ||
      (typeof getMemberDisplayName === "function" ? getMemberDisplayName(msg.sender_id) : "") ||
      "";
    sender.dataset.memberId = String(msg.sender_id || "");
    sender.textContent = resolvedName ? `[${resolvedName} · ${msg.sender_id}]:` : `[${msg.sender_id}]:`;
    const time = document.createElement("span");
    time.className = "chat-time";
    time.textContent = formatTime(msg.created_at);
    header.append(sender, time);
    card.appendChild(header);

    if (msg.msg_type === "snippet") {
      const lang = normalizeLanguage(msg.language || "plaintext");
      const snippetCard = document.createElement("div");
      snippetCard.className = "snippet-card";

      const sHeader = document.createElement("div");
      sHeader.className = "snippet-card-header";

      const sMeta = document.createElement("div");
      sMeta.className = "snippet-card-meta";

      const langBadge = document.createElement("span");
      langBadge.className = "type-badge";
      langBadge.textContent = lang;
      sMeta.appendChild(langBadge);

      if (msg.title) {
        const titleEl = document.createElement("span");
        titleEl.className = "snippet-title-text";
        titleEl.textContent = msg.title;
        titleEl.title = msg.title;
        sMeta.appendChild(titleEl);
      }

      const copyBtn = document.createElement("button");
      copyBtn.type = "button";
      copyBtn.className = "btn btn-secondary btn-sm copy-snippet-btn";
      copyBtn.textContent = "Copy";
      copyBtn.addEventListener("click", () => copyTextWithFeedback(msg.content || "", copyBtn, "Copy"));

      sHeader.append(sMeta, copyBtn);

      const pre = document.createElement("pre");
      pre.className = "snippet-pre";
      const codeEl = document.createElement("code");
      codeEl.innerHTML = highlightCode(msg.content || "", lang);
      pre.appendChild(codeEl);

      snippetCard.append(sHeader, pre);
      card.appendChild(snippetCard);
    } else {
      const body = document.createElement("div");
      body.className = "chat-text-body";
      body.textContent = msg.content || "";
      card.appendChild(body);
    }

    return card;
  }

  function buildAiThreadCard({ prompt, answer, model, includedFiles, errorText, loading, shared, createdAt }) {
    const card = document.createElement("div");
    card.className = errorText
      ? "chat-msg chat-msg-ai chat-msg-ai-error"
      : shared
      ? "chat-msg chat-msg-ai chat-msg-ai-shared"
      : "chat-msg chat-msg-ai chat-msg-ai-private";

    const header = document.createElement("div");
    header.className = "chat-msg-header";

    const senderGroup = document.createElement("div");
    senderGroup.className = "ai-msg-sender-group";

    const sender = document.createElement("span");
    sender.className = "chat-sender ai-sender-badge";
    sender.textContent = "Trợ lý AI";
    senderGroup.appendChild(sender);

    const scopeTag = document.createElement("span");
    scopeTag.className = shared ? "ai-scope-tag ai-scope-shared" : "ai-scope-tag ai-scope-private";
    scopeTag.textContent = shared ? "Đã chia sẻ phòng" : "Chỉ mình tôi";
    senderGroup.appendChild(scopeTag);

    if (model) {
      const modelTag = document.createElement("span");
      modelTag.className = "count-chip";
      modelTag.textContent = model;
      senderGroup.appendChild(modelTag);
    }

    const time = document.createElement("span");
    time.className = "chat-time";
    time.textContent = formatTime(createdAt || new Date().toISOString());
    header.append(senderGroup, time);
    card.appendChild(header);

    if (prompt) {
      const promptLine = document.createElement("div");
      promptLine.className = "ai-prompt-echo";
      promptLine.textContent = `Bạn hỏi: ${prompt}`;
      card.appendChild(promptLine);
    }

    if (Array.isArray(includedFiles) && includedFiles.length > 0) {
      const ctxRow = document.createElement("div");
      ctxRow.className = "ai-used-files";
      for (const fileLabel of includedFiles.slice(0, 8)) {
        const tag = document.createElement("span");
        tag.className = "ai-used-file-tag";
        tag.textContent = `@${fileLabel}`;
        ctxRow.appendChild(tag);
      }
      if (includedFiles.length > 8) {
        const more = document.createElement("span");
        more.className = "ai-used-file-tag";
        more.textContent = `+${includedFiles.length - 8} file`;
        ctxRow.appendChild(more);
      }
      card.appendChild(ctxRow);
    }

    if (loading) {
      const loadingEl = document.createElement("div");
      loadingEl.className = "ai-loading-state";
      loadingEl.textContent = "Đang đọc ngữ cảnh và phân tích bằng Gemini...";
      card.appendChild(loadingEl);
    } else if (errorText) {
      const errEl = document.createElement("div");
      errEl.className = "ai-error-body";
      errEl.textContent = errorText;
      card.appendChild(errEl);
    } else {
      card.appendChild(renderMarkdown(answer || ""));
    }

    return card;
  }

  function appendMessage(msg) {
    if (!msg) return;
    if (msg.id != null && seenIds.has(msg.id)) return;
    if (msg.id != null) seenIds.add(msg.id);

    removeEmptyState();
    messagesEl.appendChild(buildMessageNode(msg));
    if (mode === "ai") {
      unreadGroupCount += 1;
      updateUnreadBadge();
    } else {
      scrollToBottom();
    }
  }

  function setHistory(messages) {
    seenIds.clear();
    messagesEl.innerHTML = "";
    const list = Array.isArray(messages) ? messages : [];
    if (list.length === 0) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent = "Chưa có tin nhắn nào. Hãy gửi tin nhắn, đoạn code hoặc chuyển sang tab Hỏi AI.";
      messagesEl.appendChild(empty);
      return;
    }
    const frag = document.createDocumentFragment();
    for (const msg of list) {
      if (msg.id != null) {
        if (seenIds.has(msg.id)) continue;
        seenIds.add(msg.id);
      }
      frag.appendChild(buildMessageNode(msg));
    }
    messagesEl.appendChild(frag);
    scrollToBottom();
  }

  function clear() {
    contextItems = [];
    unreadGroupCount = 0;
    updateUnreadBadge();
    renderContextChips();
    invalidateAiContext();
    closeMentionMenu();
    setHistory([]);
    renderAiThreadForCurrentWorkspace();
  }

  function invalidateAiContext() {
    cachedWorkspaceEntries = null;
    cachedWorkspaceId = null;
  }

  async function ensureContextEntriesLoaded(force = false) {
    const ctx = currentCtx();
    const wid = ctx.workspaceId || "public";
    if (!force && cachedWorkspaceEntries !== null && cachedWorkspaceId === wid) {
      return cachedWorkspaceEntries;
    }
    try {
      const res = await fetch(
        `/api/ai/context?workspace_id=${encodeURIComponent(wid)}`,
        { headers: authHeaders() }
      );
      if (res.status === 403 && typeof onAccessDenied === "function") {
        onAccessDenied(wid);
        return [];
      }
      if (!res.ok) return [];
      const data = await res.json();
      cachedWorkspaceEntries = Array.isArray(data.entries) ? data.entries : [];
      cachedWorkspaceId = wid;
      return cachedWorkspaceEntries;
    } catch {
      return [];
    }
  }

  // Context Chips UI
  function renderContextChips() {
    if (!aiChipsEl) return;
    aiChipsEl.innerHTML = "";
    if (contextItems.length === 0) {
      aiChipsEl.classList.add("hidden");
      return;
    }
    aiChipsEl.classList.remove("hidden");

    for (const item of contextItems) {
      const chip = document.createElement("span");
      chip.className = `ai-chip ai-chip-${item.kind}`;
      chip.dataset.contextKey = item.key;

      const kindTag = document.createElement("span");
      kindTag.className = "ai-chip-kind";
      kindTag.textContent = item.kind === "dir" ? "DIR" : item.kind === "local" ? "LOCAL" : "FILE";

      const labelEl = document.createElement("span");
      labelEl.className = "ai-chip-label";
      labelEl.textContent = item.label;
      labelEl.title = item.label;

      const removeBtn = document.createElement("button");
      removeBtn.type = "button";
      removeBtn.className = "ai-chip-remove";
      removeBtn.setAttribute("aria-label", `Gỡ ${item.label}`);
      removeBtn.textContent = "×";
      removeBtn.addEventListener("click", () => {
        contextItems = contextItems.filter((c) => c.key !== item.key);
        renderContextChips();
      });

      chip.append(kindTag, labelEl, removeBtn);
      aiChipsEl.appendChild(chip);
    }
  }

  function addWorkspaceContextItem(entry) {
    if (!entry || !entry.ref) return;
    const key = `ws:${entry.ref}`;
    if (contextItems.some((c) => c.key === key)) return;
    contextItems.push({
      key,
      kind: entry.kind === "dir" ? "dir" : "file",
      ref: entry.ref,
      label: entry.label || entry.ref,
    });
    renderContextChips();
  }

  function addLocalContextItem(name, content) {
    const cleanName = String(name || "").trim();
    if (!cleanName || typeof content !== "string") return;
    const key = `local:${cleanName}`;
    if (contextItems.some((c) => c.key === key)) return;
    contextItems.push({
      key,
      kind: "local",
      name: cleanName,
      content,
      label: cleanName,
    });
    renderContextChips();
  }

  // @-mention Autocomplete Menu
  function closeMentionMenu() {
    mentionOpen = false;
    mentionMatches = [];
    mentionSelectedIdx = 0;
    mentionTriggerStart = -1;
    if (mentionMenuEl) {
      mentionMenuEl.classList.add("hidden");
      mentionMenuEl.innerHTML = "";
    }
  }

  function renderMentionMenu() {
    if (!mentionMenuEl) return;
    if (!mentionOpen) {
      mentionMenuEl.classList.add("hidden");
      return;
    }
    mentionMenuEl.innerHTML = "";
    if (mentionMatches.length === 0) {
      const empty = document.createElement("div");
      empty.className = "ai-mention-empty";
      empty.textContent = "Không có file/thư mục khớp trong Workspace hiện tại.";
      mentionMenuEl.appendChild(empty);
      mentionMenuEl.classList.remove("hidden");
      return;
    }

    mentionMatches.forEach((entry, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `ai-mention-item${idx === mentionSelectedIdx ? " is-selected" : ""}`;
      btn.setAttribute("role", "option");
      btn.setAttribute("aria-selected", idx === mentionSelectedIdx ? "true" : "false");

      const badge = document.createElement("span");
      badge.className = "ai-mention-kind";
      badge.textContent = entry.kind === "dir" ? "DIR" : "FILE";

      const label = document.createElement("span");
      label.className = "ai-mention-label";
      label.textContent = entry.label;

      btn.append(badge, label);
      btn.addEventListener("mousedown", (event) => {
        event.preventDefault(); // prevent blur before select
        selectMentionItem(entry);
      });
      mentionMenuEl.appendChild(btn);
    });

    mentionMenuEl.classList.remove("hidden");
  }

  function selectMentionItem(entry) {
    if (!entry) return;
    const cursorPos = inputEl.selectionStart ?? inputEl.value.length;
    if (mentionTriggerStart >= 0 && mentionTriggerStart <= cursorPos) {
      const before = inputEl.value.slice(0, mentionTriggerStart);
      const after = inputEl.value.slice(cursorPos);
      inputEl.value = `${before}${after}`.replace(/^\s+/, "");
      const nextCaret = before.length;
      inputEl.setSelectionRange(nextCaret, nextCaret);
    }
    addWorkspaceContextItem(entry);
    closeMentionMenu();
    inputEl.focus();
  }

  async function handleInputForMentions() {
    const val = inputEl.value;

    // Quick trigger: typing "@ai " in text mode switches cleanly into Hỏi AI mode
    if (mode === "text" && /^@ai\s+/i.test(val)) {
      inputEl.value = val.replace(/^@ai\s+/i, "");
      setMode("ai");
      return;
    }

    if (mode !== "ai") {
      closeMentionMenu();
      return;
    }

    const cursorPos = inputEl.selectionStart ?? val.length;
    const beforeCursor = val.slice(0, cursorPos);
    const match = /(?:^|\s)@([^\s@]*)$/.exec(beforeCursor);
    if (!match) {
      closeMentionMenu();
      return;
    }

    const query = match[1].toLowerCase();
    mentionTriggerStart = beforeCursor.lastIndexOf("@");
    const entries = await ensureContextEntriesLoaded();
    mentionMatches = entries
      .filter((e) => !query || e.label.toLowerCase().includes(query))
      .slice(0, 12);
    mentionSelectedIdx = 0;
    mentionOpen = true;
    renderMentionMenu();
  }

  async function refreshHistory() {
    try {
      const ctx = currentCtx();
      const res = await fetch(
        `/api/chat/history?limit=200&workspace_id=${encodeURIComponent(ctx.workspaceId || "public")}`,
        { headers: authHeaders() }
      );
      if (res.status === 403 && typeof onAccessDenied === "function") {
        onAccessDenied(ctx.workspaceId);
        return false;
      }
      if (!res.ok) return false;
      const data = await res.json();
      setHistory(data.messages || []);
      return true;
    } catch {
      return false;
    }
  }

  async function submitAiQuestion(rawPrompt) {
    if (aiSending) return;
    const prompt = rawPrompt.trim();
    if (!prompt) return;

    const ctx = currentCtx();
    const identity = getIdentity ? getIdentity() : { member_id: "001" };
    const shareToRoom = Boolean(aiVisRoomRadio && aiVisRoomRadio.checked);
    const filePaths = contextItems.filter((c) => c.ref).map((c) => c.ref);
    const inlineFiles = contextItems
      .filter((c) => c.kind === "local")
      .map((c) => ({ name: c.name, content: c.content }));

    closeMentionMenu();
    inputEl.value = "";
    aiSending = true;
    sendBtn.disabled = true;
    sendBtn.textContent = "Đang hỏi...";

    const wid = ctx.workspaceId || "public";
    const targetAiContainer = aiMessagesEl || messagesEl;
    const aiEmpty = targetAiContainer.querySelector(".empty-state");
    if (aiEmpty) aiEmpty.remove();

    const thinkingCard = buildAiThreadCard({
      prompt,
      loading: true,
      shared: shareToRoom,
    });
    targetAiContainer.appendChild(thinkingCard);
    targetAiContainer.scrollTop = targetAiContainer.scrollHeight;

    const controller = typeof AbortController === "function" ? new AbortController() : null;
    const timeoutId = controller ? setTimeout(() => controller.abort(), 45000) : null;

    try {
      const res = await fetch("/api/ai/ask", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          ...authHeaders(),
        },
        signal: controller ? controller.signal : undefined,
        body: JSON.stringify({
          workspace_id: wid,
          prompt,
          file_paths: filePaths,
          inline_files: inlineFiles,
          share_to_room: shareToRoom,
          sender_id: identity.member_id || "001",
        }),
      });
      const data = await res.json().catch(() => ({}));

      if (!res.ok) {
        if (res.status === 403 && ctx.workspace && ctx.workspace.is_private && typeof onAccessDenied === "function") {
          thinkingCard.remove();
          onAccessDenied(ctx.workspaceId);
          return;
        }
        const errEntry = {
          prompt,
          errorText: data.detail || `Lỗi gọi Trợ lý AI (${res.status}).`,
          shared: false,
          createdAt: new Date().toISOString(),
        };
        const errCard = buildAiThreadCard(errEntry);
        thinkingCard.replaceWith(errCard);
        targetAiContainer.scrollTop = targetAiContainer.scrollHeight;
        return;
      }

      const doneEntry = {
        prompt,
        answer: data.answer || "",
        model: data.model || "",
        includedFiles: data.included_files || [],
        shared: Boolean(data.shared),
        createdAt: new Date().toISOString(),
      };
      const list = aiHistoryByWorkspace.get(wid) || [];
      list.push(doneEntry);
      aiHistoryByWorkspace.set(wid, list);

      const answerCard = buildAiThreadCard(doneEntry);
      thinkingCard.replaceWith(answerCard);
      targetAiContainer.scrollTop = targetAiContainer.scrollHeight;

      if (data.shared && data.message) {
        appendMessage(data.message);
      }
    } catch (err) {
      const isTimeout = err && err.name === "AbortError";
      const errCard = buildAiThreadCard({
        prompt,
        errorText: isTimeout
          ? "Quá thời gian chờ phản hồi từ Gemini AI (45s). Vui lòng thử lại."
          : "Không thể kết nối tới server để hỏi Trợ lý AI. Vui lòng thử lại.",
      });
      thinkingCard.replaceWith(errCard);
      targetAiContainer.scrollTop = targetAiContainer.scrollHeight;
    } finally {
      if (timeoutId) clearTimeout(timeoutId);
      aiSending = false;
      sendBtn.disabled = false;
      sendBtn.textContent = mode === "ai" ? "Hỏi AI" : "Gửi";
    }
  }

  function submitCurrentInput() {
    const raw = inputEl.value;
    if (!raw || !raw.trim()) return;

    // Allow "@ai <question>" even if user hit Enter directly in text mode
    if (mode === "text" && /^@ai\s+\S/i.test(raw.trim())) {
      const q = raw.trim().replace(/^@ai\s+/i, "");
      setMode("ai");
      submitAiQuestion(q);
      return;
    }

    if (mode === "ai") {
      submitAiQuestion(raw);
      return;
    }

    let sent = false;
    if (mode === "snippet") {
      sent = sendFrame({
        type: "chat_snippet",
        language: snippetLangEl.value || "plaintext",
        title: snippetTitleEl.value.trim() || null,
        content: raw,
      });
    } else {
      sent = sendFrame({
        type: "chat_text",
        content: raw,
      });
    }

    if (sent) {
      inputEl.value = "";
      if (mode === "snippet") {
        snippetTitleEl.value = "";
      }
    }
  }

  // Drag & Drop files/folders from Web Explorer OR Local OS into Chat Composer
  let dragDepth = 0;
  formEl.addEventListener("dragenter", (event) => {
    event.preventDefault();
    dragDepth += 1;
    formEl.classList.add("is-ai-dragover");
  });

  formEl.addEventListener("dragover", (event) => {
    event.preventDefault();
    if (event.dataTransfer) {
      event.dataTransfer.dropEffect = "copy";
    }
    formEl.classList.add("is-ai-dragover");
  });

  formEl.addEventListener("dragleave", () => {
    dragDepth = Math.max(0, dragDepth - 1);
    if (dragDepth === 0) {
      formEl.classList.remove("is-ai-dragover");
    }
  });

  formEl.addEventListener("drop", async (event) => {
    event.preventDefault();
    dragDepth = 0;
    formEl.classList.remove("is-ai-dragover");
    const dt = event.dataTransfer;
    if (!dt) return;

    // 1) Dragged from CodeShare Explorer / File Tree
    const internalRaw = dt.getData("application/x-codeshare-context");
    if (internalRaw) {
      try {
        const parsed = JSON.parse(internalRaw);
        if (parsed && parsed.ref) {
          setMode("ai");
          addWorkspaceContextItem(parsed);
          inputEl.focus();
          return;
        }
      } catch {
        // Fall through
      }
    }

    // 2) Dragged from local computer (file or folder)
    const droppedEntries = [];
    if (dt.items && dt.items.length > 0) {
      const webkitEntries = [];
      for (const item of dt.items) {
        if (item.kind === "file" && typeof item.webkitGetAsEntry === "function") {
          const entry = item.webkitGetAsEntry();
          if (entry) webkitEntries.push(entry);
        }
      }
      if (webkitEntries.length > 0) {
        for (const entry of webkitEntries) {
          await readEntryFilesRecursive(entry, "", droppedEntries);
        }
      }
    }
    if (droppedEntries.length === 0 && dt.files && dt.files.length > 0) {
      for (const file of Array.from(dt.files).slice(0, MAX_LOCAL_FILES_DROP)) {
        droppedEntries.push({ file, relPath: file.name });
      }
    }

    if (droppedEntries.length > 0) {
      setMode("ai");
      for (const { file, relPath } of droppedEntries) {
        const text = await readTextFromFile(file);
        if (text !== null) {
          addLocalContextItem(relPath, text);
        }
      }
      inputEl.focus();
    }
  });

  modeTextBtn.addEventListener("click", () => setMode("text"));
  modeSnippetBtn.addEventListener("click", () => setMode("snippet"));
  if (modeAiBtn) {
    modeAiBtn.addEventListener("click", () => setMode("ai"));
  }
  if (viewTabChatBtn) {
    viewTabChatBtn.addEventListener("click", () => {
      if (mode === "ai") setMode("text");
    });
  }
  if (viewTabAiBtn) {
    viewTabAiBtn.addEventListener("click", () => setMode("ai"));
  }
  if (btnAiNewChat) {
    btnAiNewChat.addEventListener("click", () => {
      const wid = currentCtx().workspaceId || "public";
      aiHistoryByWorkspace.delete(wid);
      contextItems = [];
      renderContextChips();
      renderAiEmptyState();
      inputEl.focus();
    });
  }

  inputEl.addEventListener("input", () => {
    handleInputForMentions();
  });

  formEl.addEventListener("submit", (event) => {
    event.preventDefault();
    submitCurrentInput();
  });

  inputEl.addEventListener("keydown", (event) => {
    if (mentionOpen) {
      if (event.key === "ArrowDown") {
        event.preventDefault();
        if (mentionMatches.length > 0) {
          mentionSelectedIdx = (mentionSelectedIdx + 1) % mentionMatches.length;
          renderMentionMenu();
        }
        return;
      }
      if (event.key === "ArrowUp") {
        event.preventDefault();
        if (mentionMatches.length > 0) {
          mentionSelectedIdx =
            (mentionSelectedIdx - 1 + mentionMatches.length) % mentionMatches.length;
          renderMentionMenu();
        }
        return;
      }
      if (event.key === "Enter" || event.key === "Tab") {
        if (mentionMatches.length > 0) {
          event.preventDefault();
          selectMentionItem(mentionMatches[mentionSelectedIdx]);
          return;
        }
      }
      if (event.key === "Escape") {
        event.preventDefault();
        closeMentionMenu();
        return;
      }
    }

    if (mode === "text" || mode === "ai") {
      if (event.key === "Enter" && !event.shiftKey) {
        event.preventDefault();
        submitCurrentInput();
      }
    } else if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      submitCurrentInput();
    }
  });

  document.addEventListener("click", (event) => {
    if (mentionOpen && !formEl.contains(event.target)) {
      closeMentionMenu();
    }
  });

  setMode("text");

  function updateMemberNameInMessages(memberId, displayName) {
    if (!memberId) return;
    const cleanName = typeof displayName === "string" ? displayName.trim() : "";
    const label = cleanName ? `[${cleanName} · ${memberId}]:` : `[${memberId}]:`;
    const nodes = messagesEl.querySelectorAll(".chat-sender[data-member-id]");
    for (const node of nodes) {
      if (node.dataset.memberId === String(memberId)) {
        node.textContent = label;
      }
    }
  }

  return {
    appendMessage,
    setHistory,
    clear,
    refreshHistory,
    invalidateAiContext,
    updateMemberNameInMessages,
  };
}
