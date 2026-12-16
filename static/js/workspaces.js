const TOKENS_STORAGE_KEY = "codeshare_ws_tokens_v1";
const ACTIVE_WS_STORAGE_KEY = "codeshare_active_ws_v1";
const DEFAULT_WORKSPACE_ID = "public";
const DUPLICATE_NAME_MESSAGE = "Tên thư mục này đã tồn tại, vui lòng chọn tên khác.";

const GLOBE_SVG =
  '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="8" cy="8" r="6"/><path d="M2.5 8h11M8 2a9.5 9.5 0 0 1 0 12M8 2a9.5 9.5 0 0 0 0 12"/></svg>';

const LOCK_SVG =
  '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3.2" y="7" width="9.6" height="6.8" rx="1.8"/><path d="M5.4 7V5.2a2.6 2.6 0 0 1 5.2 0V7"/></svg>';

const GEAR_SVG =
  '<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="8" cy="8" r="2.2"/><path d="M8 2.2v1.3M8 12.5v1.3M2.2 8h1.3M12.5 8h1.3M3.9 3.9l.95.95M11.15 11.15l.95.95M12.1 3.9l-.95.95M4.85 11.15l-.95.95"/></svg>';

function normalizeNameKey(raw) {
  return String(raw || "")
    .trim()
    .split(/\s+/)
    .filter(Boolean)
    .join(" ")
    .toLocaleLowerCase("vi");
}

function readTokensMap() {
  try {
    const raw = sessionStorage.getItem(TOKENS_STORAGE_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch {
    return {};
  }
}

function writeTokensMap(map) {
  try {
    sessionStorage.setItem(TOKENS_STORAGE_KEY, JSON.stringify(map));
  } catch {
    // Ignore storage quota errors
  }
}

function readStoredActiveId() {
  try {
    return sessionStorage.getItem(ACTIVE_WS_STORAGE_KEY) || DEFAULT_WORKSPACE_ID;
  } catch {
    return DEFAULT_WORKSPACE_ID;
  }
}

function writeStoredActiveId(id) {
  try {
    sessionStorage.setItem(ACTIVE_WS_STORAGE_KEY, id || DEFAULT_WORKSPACE_ID);
  } catch {
    // Ignore storage errors
  }
}

export function createWorkspacesController({ getIdentity, onWorkspaceChange }) {
  const switcherEl = document.getElementById("workspace-switcher");
  const switcherBtn = document.getElementById("workspace-switcher-btn");
  const headerManageBtn = document.getElementById("btn-header-manage-workspace");
  const currentIconEl = document.getElementById("workspace-current-icon");
  const currentLabelEl = document.getElementById("workspace-current-label");
  const dropdownEl = document.getElementById("workspace-dropdown-menu");
  const totalCountEl = document.getElementById("workspace-total-count");
  const listEl = document.getElementById("workspace-list");
  const openCreateBtn = document.getElementById("btn-open-create-workspace");

  // Create modal
  const createDialog = document.getElementById("modal-create-workspace");
  const createForm = document.getElementById("form-create-workspace");
  const createNameInput = document.getElementById("create-ws-name");
  const createNameErrorEl = document.getElementById("create-ws-name-error");
  const createPublicRadio = document.getElementById("create-ws-public");
  const createPrivateRadio = document.getElementById("create-ws-private");
  const createPwWrap = document.getElementById("create-ws-password-wrap");
  const createPwInput = document.getElementById("create-ws-password");
  const createErrorEl = document.getElementById("create-ws-error");
  const createSubmitBtn = document.getElementById("btn-submit-create-workspace");

  // Unlock modal
  const unlockDialog = document.getElementById("modal-unlock-workspace");
  const unlockForm = document.getElementById("form-unlock-workspace");
  const unlockNameEl = document.getElementById("unlock-ws-name");
  const unlockPwInput = document.getElementById("unlock-ws-password");
  const unlockErrorEl = document.getElementById("unlock-ws-error");
  const unlockSubmitBtn = document.getElementById("btn-submit-unlock-workspace");

  // Manage modal
  const manageDialog = document.getElementById("modal-manage-workspace");
  const manageForm = document.getElementById("form-manage-workspace");
  const manageNameInput = document.getElementById("manage-ws-name");
  const manageNameErrorEl = document.getElementById("manage-ws-name-error");
  const managePublicRadio = document.getElementById("manage-ws-public");
  const managePrivateRadio = document.getElementById("manage-ws-private");
  const managePwWrap = document.getElementById("manage-ws-password-wrap");
  const managePwInput = document.getElementById("manage-ws-password");
  const manageErrorEl = document.getElementById("manage-ws-error");
  const manageSubmitBtn = document.getElementById("btn-submit-manage-workspace");
  const deleteWsBtn = document.getElementById("btn-delete-workspace");

  // Confirm delete modal (Xóa / Không)
  const confirmDeleteDialog = document.getElementById("modal-confirm-delete-workspace");
  const confirmDeleteNameEl = document.getElementById("confirm-delete-ws-name");
  const confirmDeleteErrorEl = document.getElementById("confirm-delete-ws-error");
  const cancelDeleteWsBtn = document.getElementById("btn-cancel-delete-workspace");
  const confirmDeleteWsBtn = document.getElementById("btn-confirm-delete-workspace");

  let workspaces = [];
  let tokensMap = readTokensMap();
  let activeWorkspaceId = readStoredActiveId();
  let dropdownOpen = false;
  let pendingUnlockTarget = null;
  let pendingUnlockCallback = null;
  let managingWorkspace = null;
  let pendingDeleteWorkspace = null;
  let selfUpdatingWorkspaceId = null;

  function showError(el, message) {
    if (!el) return;
    if (!message) {
      el.textContent = "";
      el.classList.add("hidden");
      return;
    }
    el.textContent = message;
    el.classList.remove("hidden");
  }

  function setNameFieldError(inputEl, errorEl, message) {
    if (!inputEl || !errorEl) return;
    if (!message) {
      inputEl.classList.remove("is-invalid");
      inputEl.removeAttribute("aria-invalid");
      errorEl.textContent = "";
      errorEl.classList.add("hidden");
      return;
    }
    inputEl.classList.add("is-invalid");
    inputEl.setAttribute("aria-invalid", "true");
    errorEl.textContent = message;
    errorEl.classList.remove("hidden");
  }

  function isDuplicateName(rawName, excludeId = null) {
    const key = normalizeNameKey(rawName);
    if (!key) return false;
    return workspaces.some((ws) => {
      if (excludeId && ws.id === excludeId) return false;
      return normalizeNameKey(ws.name) === key;
    });
  }

  function getWorkspaceById(id) {
    return workspaces.find((w) => w.id === id) || null;
  }

  function getActiveWorkspace() {
    return (
      getWorkspaceById(activeWorkspaceId) ||
      getWorkspaceById(DEFAULT_WORKSPACE_ID) || {
        id: DEFAULT_WORKSPACE_ID,
        name: "Thư mục chung",
        is_private: false,
        is_default: true,
        item_count: 0,
        created_by: "SYSTEM",
      }
    );
  }

  function getAccessToken(wid = activeWorkspaceId) {
    return tokensMap[wid] || "";
  }

  function setAccessToken(wid, token) {
    if (!wid) return;
    if (token) {
      tokensMap[wid] = token;
    } else {
      delete tokensMap[wid];
    }
    writeTokensMap(tokensMap);
  }

  function clearAccessToken(wid) {
    if (!wid) return;
    delete tokensMap[wid];
    writeTokensMap(tokensMap);
  }

  function canManageWorkspaceNow(ws) {
    if (!ws || ws.is_default || ws.id === DEFAULT_WORKSPACE_ID) return false;
    if (ws.is_private) {
      return Boolean(getAccessToken(ws.id));
    }
    return true;
  }

  function getWorkspaceContext() {
    const ws = getActiveWorkspace();
    return {
      workspaceId: ws.id,
      workspace: ws,
      accessToken: ws.is_private ? getAccessToken(ws.id) : "",
    };
  }

  function getAuthHeaders(wid = activeWorkspaceId) {
    const token = getAccessToken(wid);
    return token ? { "X-Workspace-Token": token } : {};
  }

  function setDropdownOpen(open) {
    dropdownOpen = Boolean(open);
    dropdownEl.classList.toggle("hidden", !dropdownOpen);
    switcherBtn.setAttribute("aria-expanded", dropdownOpen ? "true" : "false");
    switcherEl.classList.toggle("is-open", dropdownOpen);
  }

  function renderHeaderButton() {
    const ws = getActiveWorkspace();
    currentIconEl.innerHTML = ws.is_private ? LOCK_SVG : GLOBE_SVG;
    currentIconEl.className = `ws-icon ${ws.is_private ? "ws-icon-locked" : "ws-icon-public"}`;
    const suffix = ws.is_private ? "Khóa mật khẩu" : "Công khai";
    currentLabelEl.textContent = `${ws.name} (${suffix})`;
    switcherBtn.title = `${ws.name} — ${suffix}`;

    if (headerManageBtn) {
      const showManage = canManageWorkspaceNow(ws);
      headerManageBtn.classList.toggle("hidden", !showManage);
    }
  }

  function renderWorkspaceList() {
    totalCountEl.textContent = String(workspaces.length);
    listEl.innerHTML = "";

    for (const ws of workspaces) {
      const row = document.createElement("div");
      row.className = `workspace-item${ws.id === activeWorkspaceId ? " is-active" : ""}`;
      row.dataset.workspaceId = ws.id;

      const selectBtn = document.createElement("button");
      selectBtn.type = "button";
      selectBtn.className = "workspace-item-main";
      selectBtn.setAttribute("role", "menuitem");

      const iconWrap = document.createElement("span");
      iconWrap.className = `ws-icon ${ws.is_private ? "ws-icon-locked" : "ws-icon-public"}`;
      iconWrap.innerHTML = ws.is_private ? LOCK_SVG : GLOBE_SVG;

      const textWrap = document.createElement("span");
      textWrap.className = "workspace-item-text";

      const titleRow = document.createElement("span");
      titleRow.className = "workspace-item-title-row";

      const nameEl = document.createElement("span");
      nameEl.className = "workspace-item-name";
      nameEl.textContent = ws.name;
      titleRow.appendChild(nameEl);

      if (ws.is_private && getAccessToken(ws.id)) {
        const unlockedTag = document.createElement("span");
        unlockedTag.className = "ws-unlocked-tag";
        unlockedTag.textContent = "Đã mở";
        titleRow.appendChild(unlockedTag);
      }

      const metaEl = document.createElement("span");
      metaEl.className = "workspace-item-meta";
      const creatorLabel = ws.is_default ? "Mặc định" : `Tạo bởi ${ws.created_by}`;
      metaEl.textContent = `${ws.item_count} mục · ${creatorLabel}`;

      textWrap.append(titleRow, metaEl);
      selectBtn.append(iconWrap, textWrap);
      selectBtn.addEventListener("click", () => handleSelectWorkspace(ws));

      row.appendChild(selectBtn);

      if (!ws.is_default) {
        const manageBtn = document.createElement("button");
        manageBtn.type = "button";
        manageBtn.className = "btn btn-ghost btn-sm ws-manage-btn";
        manageBtn.title = "Quản lý thư mục";
        manageBtn.setAttribute("aria-label", `Quản lý ${ws.name}`);
        manageBtn.innerHTML = GEAR_SVG;
        manageBtn.addEventListener("click", (event) => {
          event.stopPropagation();
          setDropdownOpen(false);
          if (ws.is_private && !getAccessToken(ws.id)) {
            openUnlockModal(ws, () => openManageModal(ws));
          } else {
            openManageModal(ws);
          }
        });
        row.appendChild(manageBtn);
      }

      listEl.appendChild(row);
    }
  }

  async function switchToWorkspace(workspaceId, { forceNotify = true } = {}) {
    const target = getWorkspaceById(workspaceId) || getWorkspaceById(DEFAULT_WORKSPACE_ID);
    const nextId = target ? target.id : DEFAULT_WORKSPACE_ID;
    const changed = nextId !== activeWorkspaceId;
    activeWorkspaceId = nextId;
    writeStoredActiveId(activeWorkspaceId);
    renderHeaderButton();
    renderWorkspaceList();
    setDropdownOpen(false);
    if ((changed || forceNotify) && typeof onWorkspaceChange === "function") {
      await onWorkspaceChange(getWorkspaceContext());
    }
  }

  function handleSelectWorkspace(ws) {
    if (!ws) return;
    if (ws.id === activeWorkspaceId) {
      setDropdownOpen(false);
      return;
    }
    if (ws.is_private && !getAccessToken(ws.id)) {
      setDropdownOpen(false);
      openUnlockModal(ws, () => switchToWorkspace(ws.id));
      return;
    }
    switchToWorkspace(ws.id);
  }

  function openUnlockModal(ws, onSuccess) {
    pendingUnlockTarget = ws;
    pendingUnlockCallback = onSuccess || null;
    unlockNameEl.textContent = ws.name;
    unlockPwInput.value = "";
    unlockPwInput.type = "password";
    resetPwToggleButton(unlockDialog);
    showError(unlockErrorEl, "");
    if (!unlockDialog.open) {
      unlockDialog.showModal();
    }
    requestAnimationFrame(() => unlockPwInput.focus());
  }

  function openCreateModal() {
    setDropdownOpen(false);
    createNameInput.value = "";
    setNameFieldError(createNameInput, createNameErrorEl, "");
    createPublicRadio.checked = true;
    createPrivateRadio.checked = false;
    createPwInput.value = "";
    createPwInput.type = "password";
    createPwWrap.classList.add("hidden");
    resetPwToggleButton(createDialog);
    showError(createErrorEl, "");
    if (!createDialog.open) {
      createDialog.showModal();
    }
    requestAnimationFrame(() => createNameInput.focus());
  }

  function openManageModal(ws) {
    if (!ws || ws.is_default) return;
    managingWorkspace = ws;

    manageNameInput.value = ws.name;
    setNameFieldError(manageNameInput, manageNameErrorEl, "");
    managePublicRadio.checked = !ws.is_private;
    managePrivateRadio.checked = Boolean(ws.is_private);
    managePwInput.value = "";
    managePwInput.type = "password";
    managePwInput.placeholder = ws.is_private
      ? "Để trống nếu giữ mật khẩu cũ..."
      : "Nhập mật khẩu mới để khóa thư mục...";
    managePwWrap.classList.toggle("hidden", !ws.is_private);
    resetPwToggleButton(manageDialog);
    showError(manageErrorEl, "");

    if (!manageDialog.open) {
      manageDialog.showModal();
    }
    requestAnimationFrame(() => manageNameInput.focus());
  }

  function resetPwToggleButton(container) {
    for (const btn of container.querySelectorAll(".pw-toggle-btn")) {
      btn.textContent = "Hiện";
      btn.setAttribute("aria-label", "Hiện mật khẩu");
    }
  }

  async function refreshWorkspaces() {
    try {
      const res = await fetch("/api/workspaces");
      if (!res.ok) return workspaces;
      const data = await res.json();
      workspaces = Array.isArray(data.workspaces) ? data.workspaces : [];
      if (!getWorkspaceById(activeWorkspaceId)) {
        activeWorkspaceId = DEFAULT_WORKSPACE_ID;
        writeStoredActiveId(DEFAULT_WORKSPACE_ID);
      } else {
        const activeWs = getWorkspaceById(activeWorkspaceId);
        if (activeWs && activeWs.is_private && !getAccessToken(activeWs.id)) {
          activeWorkspaceId = DEFAULT_WORKSPACE_ID;
          writeStoredActiveId(DEFAULT_WORKSPACE_ID);
        }
      }
      renderHeaderButton();
      renderWorkspaceList();
    } catch {
      // Ignore transient refresh failure
    }
    return workspaces;
  }

  function upsertWorkspace(ws) {
    if (!ws || !ws.id) return;
    const idx = workspaces.findIndex((item) => item.id === ws.id);
    if (idx >= 0) {
      workspaces[idx] = ws;
    } else {
      workspaces.push(ws);
    }
    renderHeaderButton();
    renderWorkspaceList();
  }

  async function handleWorkspaceDeleted(workspaceId) {
    clearAccessToken(workspaceId);
    workspaces = workspaces.filter((item) => item.id !== workspaceId);
    if (managingWorkspace && managingWorkspace.id === workspaceId && manageDialog.open) {
      manageDialog.close();
    }
    if (pendingDeleteWorkspace && pendingDeleteWorkspace.id === workspaceId && confirmDeleteDialog.open) {
      pendingDeleteWorkspace = null;
      confirmDeleteDialog.close();
    }
    if (activeWorkspaceId === workspaceId) {
      await switchToWorkspace(DEFAULT_WORKSPACE_ID, { forceNotify: true });
    } else {
      renderHeaderButton();
      renderWorkspaceList();
    }
  }

  async function handleWorkspaceRevoked(workspaceId) {
    if (selfUpdatingWorkspaceId && selfUpdatingWorkspaceId === workspaceId) {
      return;
    }
    const wasActive = activeWorkspaceId === workspaceId;
    clearAccessToken(workspaceId);
    await refreshWorkspaces();
    const ws = getWorkspaceById(workspaceId);
    if (wasActive) {
      await switchToWorkspace(DEFAULT_WORKSPACE_ID, { forceNotify: true });
      if (ws && ws.is_private) {
        openUnlockModal(ws, () => switchToWorkspace(ws.id));
        showError(unlockErrorEl, "Mật khẩu thư mục vừa thay đổi. Vui lòng nhập mật khẩu mới.");
      }
    }
  }

  // Event bindings
  switcherBtn.addEventListener("click", (event) => {
    event.stopPropagation();
    setDropdownOpen(!dropdownOpen);
  });

  if (headerManageBtn) {
    headerManageBtn.addEventListener("click", () => {
      const ws = getActiveWorkspace();
      if (!ws || ws.is_default) return;
      setDropdownOpen(false);
      if (ws.is_private && !getAccessToken(ws.id)) {
        openUnlockModal(ws, () => openManageModal(ws));
      } else {
        openManageModal(ws);
      }
    });
  }

  document.addEventListener("click", (event) => {
    if (dropdownOpen && !switcherEl.contains(event.target)) {
      setDropdownOpen(false);
    }
  });

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && dropdownOpen) {
      setDropdownOpen(false);
      switcherBtn.focus();
    }
  });

  openCreateBtn.addEventListener("click", openCreateModal);

  for (const closeBtn of document.querySelectorAll("[data-close-modal]")) {
    closeBtn.addEventListener("click", () => {
      const dialogId = closeBtn.getAttribute("data-close-modal");
      const dlg = document.getElementById(dialogId);
      if (dlg && dlg.open) dlg.close();
    });
  }

  for (const dialog of [createDialog, unlockDialog, manageDialog, confirmDeleteDialog]) {
    dialog.addEventListener("click", (event) => {
      if (event.target === dialog) {
        dialog.close();
      }
    });
  }

  for (const toggleBtn of document.querySelectorAll(".pw-toggle-btn")) {
    toggleBtn.addEventListener("click", () => {
      const targetId = toggleBtn.getAttribute("data-toggle-pw");
      const input = document.getElementById(targetId);
      if (!input) return;
      const reveal = input.type === "password";
      input.type = reveal ? "text" : "password";
      toggleBtn.textContent = reveal ? "Ẩn" : "Hiện";
      toggleBtn.setAttribute("aria-label", reveal ? "Ẩn mật khẩu" : "Hiện mật khẩu");
      input.focus();
    });
  }

  // Early live duplicate-name check while typing
  createNameInput.addEventListener("input", () => {
    if (isDuplicateName(createNameInput.value)) {
      setNameFieldError(createNameInput, createNameErrorEl, DUPLICATE_NAME_MESSAGE);
    } else {
      setNameFieldError(createNameInput, createNameErrorEl, "");
    }
  });

  manageNameInput.addEventListener("input", () => {
    const excludeId = managingWorkspace ? managingWorkspace.id : null;
    if (isDuplicateName(manageNameInput.value, excludeId)) {
      setNameFieldError(manageNameInput, manageNameErrorEl, DUPLICATE_NAME_MESSAGE);
    } else {
      setNameFieldError(manageNameInput, manageNameErrorEl, "");
    }
  });

  function syncCreateModeUI() {
    const isPrivate = createPrivateRadio.checked;
    createPwWrap.classList.toggle("hidden", !isPrivate);
    if (isPrivate) {
      requestAnimationFrame(() => createPwInput.focus());
    }
  }
  createPublicRadio.addEventListener("change", syncCreateModeUI);
  createPrivateRadio.addEventListener("change", syncCreateModeUI);

  function syncManageModeUI() {
    const isPrivate = managePrivateRadio.checked;
    managePwWrap.classList.toggle("hidden", !isPrivate);
    if (isPrivate) {
      requestAnimationFrame(() => managePwInput.focus());
    }
  }
  managePublicRadio.addEventListener("change", syncManageModeUI);
  managePrivateRadio.addEventListener("change", syncManageModeUI);

  // Create form submit
  createForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    showError(createErrorEl, "");
    setNameFieldError(createNameInput, createNameErrorEl, "");
    const name = createNameInput.value.trim();
    const isPrivate = createPrivateRadio.checked;
    const password = createPwInput.value;

    if (!name) {
      setNameFieldError(createNameInput, createNameErrorEl, "Vui lòng nhập tên thư mục.");
      createNameInput.focus();
      return;
    }
    if (isDuplicateName(name)) {
      setNameFieldError(createNameInput, createNameErrorEl, DUPLICATE_NAME_MESSAGE);
      createNameInput.focus();
      return;
    }
    if (isPrivate && !password.trim()) {
      showError(createErrorEl, "Vui lòng nhập mật khẩu cho thư mục khóa.");
      createPwInput.focus();
      return;
    }

    const identity = getIdentity();
    createSubmitBtn.disabled = true;
    try {
      const res = await fetch("/api/workspaces", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          name,
          is_private: isPrivate,
          password: isPrivate ? password : null,
          created_by: identity.member_id || "SYSTEM",
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        if (res.status === 409) {
          setNameFieldError(createNameInput, createNameErrorEl, data.detail || DUPLICATE_NAME_MESSAGE);
          createNameInput.focus();
        } else {
          showError(createErrorEl, data.detail || `Lỗi tạo thư mục (${res.status}).`);
        }
        return;
      }
      const created = data.workspace;
      if (data.unlock_token) {
        setAccessToken(created.id, data.unlock_token);
      }
      upsertWorkspace(created);
      createDialog.close();
      await switchToWorkspace(created.id, { forceNotify: true });
    } catch {
      showError(createErrorEl, "Lỗi kết nối tới máy chủ.");
    } finally {
      createSubmitBtn.disabled = false;
    }
  });

  // Unlock form submit
  unlockForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    showError(unlockErrorEl, "");
    if (!pendingUnlockTarget) return;
    const password = unlockPwInput.value;
    if (!password) {
      showError(unlockErrorEl, "Vui lòng nhập mật khẩu.");
      unlockPwInput.focus();
      return;
    }

    unlockSubmitBtn.disabled = true;
    try {
      const res = await fetch(`/api/workspaces/${encodeURIComponent(pendingUnlockTarget.id)}/unlock`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        showError(unlockErrorEl, data.detail || "Mật khẩu không đúng.");
        unlockPwInput.select();
        return;
      }
      if (data.unlock_token) {
        setAccessToken(pendingUnlockTarget.id, data.unlock_token);
      }
      if (data.workspace) {
        upsertWorkspace(data.workspace);
      }
      const cb = pendingUnlockCallback;
      pendingUnlockTarget = null;
      pendingUnlockCallback = null;
      unlockDialog.close();
      if (typeof cb === "function") {
        await cb();
      }
    } catch {
      showError(unlockErrorEl, "Lỗi kết nối khi mở khóa thư mục.");
    } finally {
      unlockSubmitBtn.disabled = false;
    }
  });

  // Manage form submit
  manageForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    showError(manageErrorEl, "");
    setNameFieldError(manageNameInput, manageNameErrorEl, "");
    if (!managingWorkspace) return;

    const name = manageNameInput.value.trim();
    const isPrivate = managePrivateRadio.checked;
    const password = managePwInput.value;

    if (!name) {
      setNameFieldError(manageNameInput, manageNameErrorEl, "Tên thư mục không được để trống.");
      manageNameInput.focus();
      return;
    }
    if (isDuplicateName(name, managingWorkspace.id)) {
      setNameFieldError(manageNameInput, manageNameErrorEl, DUPLICATE_NAME_MESSAGE);
      manageNameInput.focus();
      return;
    }
    if (isPrivate && !managingWorkspace.is_private && !password.trim()) {
      showError(manageErrorEl, "Vui lòng nhập mật khẩu khi chuyển sang chế độ khóa.");
      managePwInput.focus();
      return;
    }

    const targetId = managingWorkspace.id;
    selfUpdatingWorkspaceId = targetId;
    manageSubmitBtn.disabled = true;
    try {
      const res = await fetch(`/api/workspaces/${encodeURIComponent(targetId)}`, {
        method: "PATCH",
        headers: {
          "Content-Type": "application/json",
          ...getAuthHeaders(targetId),
        },
        body: JSON.stringify({
          name,
          is_private: isPrivate,
          password: isPrivate && password !== "" ? password : null,
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        if (res.status === 409) {
          setNameFieldError(manageNameInput, manageNameErrorEl, data.detail || DUPLICATE_NAME_MESSAGE);
          manageNameInput.focus();
        } else {
          if (res.status === 403) {
            clearAccessToken(targetId);
          }
          showError(manageErrorEl, data.detail || `Không thể cập nhật (${res.status}).`);
        }
        return;
      }
      const updated = data.workspace;
      if (updated.is_private && data.unlock_token) {
        setAccessToken(updated.id, data.unlock_token);
      } else if (!updated.is_private) {
        clearAccessToken(updated.id);
      }
      upsertWorkspace(updated);
      manageDialog.close();
      if (activeWorkspaceId === updated.id) {
        await switchToWorkspace(updated.id, { forceNotify: true });
      }
    } catch {
      showError(manageErrorEl, "Lỗi kết nối khi cập nhật thư mục.");
    } finally {
      manageSubmitBtn.disabled = false;
      setTimeout(() => {
        if (selfUpdatingWorkspaceId === targetId) {
          selfUpdatingWorkspaceId = null;
        }
      }, 300);
    }
  });

  // Open explicit Xóa / Không confirmation modal
  deleteWsBtn.addEventListener("click", () => {
    if (!managingWorkspace) return;
    pendingDeleteWorkspace = managingWorkspace;
    confirmDeleteNameEl.textContent = managingWorkspace.name;
    showError(confirmDeleteErrorEl, "");
    if (!confirmDeleteDialog.open) {
      confirmDeleteDialog.showModal();
    }
    requestAnimationFrame(() => cancelDeleteWsBtn.focus());
  });

  cancelDeleteWsBtn.addEventListener("click", () => {
    pendingDeleteWorkspace = null;
    if (confirmDeleteDialog.open) {
      confirmDeleteDialog.close();
    }
  });

  confirmDeleteWsBtn.addEventListener("click", async () => {
    if (!pendingDeleteWorkspace) return;
    const deletedId = pendingDeleteWorkspace.id;
    confirmDeleteWsBtn.disabled = true;
    cancelDeleteWsBtn.disabled = true;
    showError(confirmDeleteErrorEl, "");
    try {
      const res = await fetch(`/api/workspaces/${encodeURIComponent(deletedId)}`, {
        method: "DELETE",
        headers: getAuthHeaders(deletedId),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        showError(confirmDeleteErrorEl, data.detail || `Không thể xóa thư mục (${res.status}).`);
        return;
      }
      pendingDeleteWorkspace = null;
      managingWorkspace = null;
      if (confirmDeleteDialog.open) confirmDeleteDialog.close();
      if (manageDialog.open) manageDialog.close();
      await handleWorkspaceDeleted(deletedId);
    } catch {
      showError(confirmDeleteErrorEl, "Lỗi kết nối khi xóa thư mục.");
    } finally {
      confirmDeleteWsBtn.disabled = false;
      cancelDeleteWsBtn.disabled = false;
    }
  });

  return {
    refreshWorkspaces,
    getWorkspaceContext,
    getAuthHeaders,
    getActiveWorkspace,
    upsertWorkspace,
    handleWorkspaceDeleted,
    handleWorkspaceRevoked,
    switchToWorkspace,
    clearAccessToken,
    openUnlockModal,
  };
}
