import {
  claimIdentity,
  clearIdentity,
  formatMemberLabel,
  renameIdentity,
} from "./identity.js?v=20261217a";
import { createWebSocketClient } from "./websocket.js?v=20261217a";
import { initUpload, syncSmartFilterCheckbox } from "./upload.js?v=20261217a";
import { createExplorer } from "./explorer.js?v=20261217a";
import { createChat } from "./chat.js?v=20261217a";
import { createWorkspacesController } from "./workspaces.js?v=20261217a";
import { initLiquidGlass } from "./liquid-glass.js?v=20261217a";
import { initThemeToggle } from "./theme.js?v=20261217a";

async function bootstrap() {
  const memberBadgeEl = document.getElementById("member-badge");
  const onlineMembersEl = document.getElementById("online-members");
  const cleanupToggleEl = document.getElementById("cleanup-toggle");
  const cleanupBadgeEl = document.getElementById("cleanup-badge");
  const wsStatusEl = document.getElementById("ws-status");
  const wsLabelEl = wsStatusEl.querySelector(".ws-label");

  let identity = await claimIdentity();
  let wsClient = null;
  let explorer = null;
  let chat = null;
  let workspacesCtrl = null;
  let handlingRevocation = false;
  let lastOnlineMembers = [];
  const memberNames = new Map();
  if (identity.display_name) {
    memberNames.set(identity.member_id, identity.display_name);
  }

  function getMemberDisplayName(memberId) {
    if (!memberId) return null;
    return memberNames.get(String(memberId)) || null;
  }

  function setMemberDisplayName(memberId, displayName) {
    if (!memberId) return;
    const key = String(memberId);
    const clean = typeof displayName === "string" ? displayName.trim() : "";
    if (clean) {
      memberNames.set(key, clean);
    } else {
      memberNames.delete(key);
    }
    if (key === identity.member_id) {
      identity.display_name = clean || null;
      updateMemberBadge();
    }
    renderOnlineMembers(lastOnlineMembers);
    if (chat) {
      chat.updateMemberNameInMessages(key, clean || null);
    }
  }

  function updateMemberBadge() {
    memberBadgeEl.textContent = formatMemberLabel(
      identity.member_id,
      identity.display_name
    );
    memberBadgeEl.title = "Bấm để đổi tên hiển thị";
  }

  function renderOnlineMembers(members) {
    onlineMembersEl.innerHTML = "";
    const list = Array.isArray(members) ? members : [];
    lastOnlineMembers = list;
    if (list.length === 0) {
      const empty = document.createElement("span");
      empty.className = "meta-label";
      empty.textContent = "0 online";
      onlineMembersEl.appendChild(empty);
      return;
    }
    for (const id of list) {
      const pill = document.createElement("span");
      pill.className = `online-pill${id === identity.member_id ? " is-self" : ""}`;
      const label = formatMemberLabel(id, getMemberDisplayName(id));
      pill.textContent = id === identity.member_id ? `${label} (bạn)` : label;
      onlineMembersEl.appendChild(pill);
    }
  }

  function renderCleanupSetting(enabled) {
    cleanupToggleEl.checked = Boolean(enabled);
    cleanupBadgeEl.textContent = enabled ? "24h ON" : "24h OFF";
    cleanupBadgeEl.className = `status-pill ${enabled ? "status-pill-on" : "status-pill-off"}`;
  }

  function updateWsStatus(state, label) {
    wsStatusEl.className = `ws-status ws-${state}`;
    wsLabelEl.textContent = label;
  }

  async function refreshMemberNames(memberIds) {
    const missing = (Array.isArray(memberIds) ? memberIds : []).filter(
      (id) => id && !memberNames.has(String(id))
    );
    if (missing.length === 0) return;
    try {
      const res = await fetch(
        `/api/identity/names?ids=${encodeURIComponent(missing.join(","))}`
      );
      if (!res.ok) return;
      const data = await res.json();
      if (data.member_names && typeof data.member_names === "object") {
        let changed = false;
        for (const [mid, dname] of Object.entries(data.member_names)) {
          if (typeof dname === "string" && dname.trim()) {
            memberNames.set(mid, dname.trim());
            changed = true;
          }
        }
        if (changed) {
          renderOnlineMembers(lastOnlineMembers);
        }
      }
    } catch {
      // Ignore transient failure
    }
  }

  async function refreshOnlineForActiveWorkspace() {
    try {
      const ctx = workspacesCtrl.getWorkspaceContext();
      const headers = ctx.accessToken ? { "X-Workspace-Token": ctx.accessToken } : {};
      const res = await fetch(
        `/api/identity/online?workspace_id=${encodeURIComponent(ctx.workspaceId)}`,
        { headers }
      );
      if (res.ok) {
        const data = await res.json();
        const online = data.online_members || [];
        renderOnlineMembers(online);
        refreshMemberNames(online);
      }
    } catch {
      // Ignore transient failure
    }
  }

  async function handleAccessRevoked(workspaceId) {
    if (handlingRevocation) return;
    handlingRevocation = true;
    try {
      await workspacesCtrl.handleWorkspaceRevoked(workspaceId);
    } finally {
      handlingRevocation = false;
    }
  }

  async function loadWorkspaceData() {
    await Promise.all([
      explorer.refresh(),
      chat.refreshHistory(),
      refreshOnlineForActiveWorkspace(),
    ]);
  }

  async function loadCleanupSetting() {
    try {
      const res = await fetch("/api/settings/cleanup");
      if (res.ok) {
        const data = await res.json();
        renderCleanupSetting(Boolean(data.enabled));
      }
    } catch {
      // Ignore transient failure
    }
  }

  workspacesCtrl = createWorkspacesController({
    getIdentity: () => identity,
    onWorkspaceChange: async () => {
      explorer.reset();
      chat.clear();
      renderOnlineMembers([]);
      await loadWorkspaceData();
      if (wsClient) {
        wsClient.reconnectForWorkspace();
      }
    },
  });

  explorer = createExplorer({
    getWorkspaceContext: () => workspacesCtrl.getWorkspaceContext(),
    onAccessDenied: (wid) => handleAccessRevoked(wid),
  });

  wsClient = createWebSocketClient({
    getIdentity: () => identity,
    reclaimIdentity: async () => {
      clearIdentity();
      identity = await claimIdentity();
      updateMemberBadge();
      return identity;
    },
    getWorkspaceContext: () => workspacesCtrl.getWorkspaceContext(),
    onStatusChange: updateWsStatus,
    onReconnectSync: async () => {
      await workspacesCtrl.refreshWorkspaces();
      await loadWorkspaceData();
    },
    onWorkspaceRevoked: async (wid, code) => {
      if (code === 4404) {
        await workspacesCtrl.handleWorkspaceDeleted(wid);
      } else {
        await handleAccessRevoked(wid);
      }
    },
    onMessage: (frame) => {
      switch (frame.type) {
        case "presence":
          renderOnlineMembers(frame.online_members);
          refreshMemberNames(frame.online_members);
          break;
        case "member_renamed":
          if (frame.member_id) {
            setMemberDisplayName(frame.member_id, frame.display_name || null);
          }
          break;
        case "chat_message":
          if (frame.message) {
            if (frame.message.sender_id && frame.message.sender_name) {
              memberNames.set(frame.message.sender_id, frame.message.sender_name);
            }
            const activeWid = workspacesCtrl.getWorkspaceContext().workspaceId;
            if (!frame.message.workspace_id || frame.message.workspace_id === activeWid) {
              chat.appendMessage(frame.message);
            }
          }
          break;
        case "item_added":
          if (frame.item) {
            const activeWid = workspacesCtrl.getWorkspaceContext().workspaceId;
            if (!frame.item.workspace_id || frame.item.workspace_id === activeWid) {
              explorer.addOrUpdateItem(frame.item);
              chat.invalidateAiContext();
            }
          }
          break;
        case "item_deleted":
          if (frame.item_id) {
            explorer.removeItem(frame.item_id);
            chat.invalidateAiContext();
          }
          break;
        case "cleanup_completed":
          if (Array.isArray(frame.deleted_ids)) {
            explorer.removeItems(frame.deleted_ids);
            chat.invalidateAiContext();
          }
          break;
        case "cleanup_settings":
          renderCleanupSetting(Boolean(frame.enabled));
          break;
        case "workspace_created":
        case "workspace_updated":
          if (frame.workspace) {
            workspacesCtrl.upsertWorkspace(frame.workspace);
          }
          break;
        case "workspace_deleted":
          if (frame.workspace_id) {
            workspacesCtrl.handleWorkspaceDeleted(frame.workspace_id);
          }
          break;
        case "workspace_revoked":
          if (frame.workspace_id) {
            handleAccessRevoked(frame.workspace_id);
          }
          break;
        default:
          break;
      }
    },
  });

  chat = createChat({
    getIdentity: () => identity,
    getMemberDisplayName,
    getWorkspaceContext: () => workspacesCtrl.getWorkspaceContext(),
    sendFrame: (payload) => wsClient.send(payload),
    onAccessDenied: (wid) => handleAccessRevoked(wid),
  });

  // Rename Member Display Name Modal
  const btnRenameMember = document.getElementById("btn-rename-member");
  const modalRenameMember = document.getElementById("modal-rename-member");
  const formRenameMember = document.getElementById("form-rename-member");
  const renameMemberInput = document.getElementById("rename-member-input");
  const renameMemberError = document.getElementById("rename-member-error");
  const renameMemberIdPreview = document.getElementById("rename-member-id-preview");
  const btnClearMemberName = document.getElementById("btn-clear-member-name");
  const btnSaveMemberName = document.getElementById("btn-save-member-name");

  function openRenameModal() {
    if (!modalRenameMember) return;
    if (renameMemberIdPreview) {
      renameMemberIdPreview.textContent = identity.member_id || "";
    }
    if (renameMemberInput) {
      renameMemberInput.value = identity.display_name || "";
      renameMemberInput.classList.remove("input-invalid");
    }
    if (renameMemberError) {
      renameMemberError.textContent = "";
      renameMemberError.classList.add("hidden");
    }
    if (!modalRenameMember.open) {
      modalRenameMember.showModal();
    }
    if (renameMemberInput) {
      renameMemberInput.focus();
      renameMemberInput.select();
    }
  }

  function closeRenameModal() {
    if (modalRenameMember && modalRenameMember.open) {
      modalRenameMember.close();
    }
  }

  async function submitRename(nextName) {
    if (renameMemberError) {
      renameMemberError.textContent = "";
      renameMemberError.classList.add("hidden");
    }
    if (renameMemberInput) {
      renameMemberInput.classList.remove("input-invalid");
    }
    if (btnSaveMemberName) btnSaveMemberName.disabled = true;
    if (btnClearMemberName) btnClearMemberName.disabled = true;
    try {
      const updated = await renameIdentity(
        identity.member_id,
        identity.session_token,
        nextName
      );
      setMemberDisplayName(updated.member_id, updated.display_name || null);
      closeRenameModal();
    } catch (err) {
      if (renameMemberError) {
        renameMemberError.textContent =
          err && err.message ? err.message : "Không thể đổi tên hiển thị.";
        renameMemberError.classList.remove("hidden");
      }
      if (renameMemberInput) {
        renameMemberInput.classList.add("input-invalid");
        renameMemberInput.focus();
      }
    } finally {
      if (btnSaveMemberName) btnSaveMemberName.disabled = false;
      if (btnClearMemberName) btnClearMemberName.disabled = false;
    }
  }

  if (btnRenameMember) {
    btnRenameMember.addEventListener("click", openRenameModal);
  }
  memberBadgeEl.classList.add("is-clickable");
  memberBadgeEl.addEventListener("click", openRenameModal);

  if (modalRenameMember) {
    modalRenameMember
      .querySelectorAll('[data-close-modal="modal-rename-member"]')
      .forEach((btn) => btn.addEventListener("click", closeRenameModal));
    modalRenameMember.addEventListener("click", (event) => {
      if (event.target === modalRenameMember) {
        closeRenameModal();
      }
    });
  }

  if (formRenameMember) {
    formRenameMember.addEventListener("submit", (event) => {
      event.preventDefault();
      submitRename(renameMemberInput ? renameMemberInput.value : "");
    });
  }

  if (btnClearMemberName) {
    btnClearMemberName.addEventListener("click", () => {
      submitRename("");
    });
  }

  initUpload({
    getIdentity: () => identity,
    getWorkspaceContext: () => workspacesCtrl.getWorkspaceContext(),
    onUploadSuccess: (uploadedItems) => {
      for (const item of uploadedItems) {
        explorer.addOrUpdateItem(item);
      }
      chat.invalidateAiContext();
      workspacesCtrl.refreshWorkspaces();
    },
  });

  cleanupToggleEl.addEventListener("change", async () => {
    const desired = Boolean(cleanupToggleEl.checked);
    renderCleanupSetting(desired);
    try {
      const res = await fetch("/api/settings/cleanup", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: desired }),
      });
      if (res.ok) {
        const data = await res.json();
        renderCleanupSetting(Boolean(data.enabled));
      } else {
        renderCleanupSetting(!desired);
      }
    } catch {
      renderCleanupSetting(!desired);
    }
  });

  updateMemberBadge();
  await workspacesCtrl.refreshWorkspaces();
  await Promise.all([loadCleanupSetting(), loadWorkspaceData()]);
  wsClient.connect();
}

initThemeToggle();
syncSmartFilterCheckbox();
initLiquidGlass();

bootstrap().catch(() => {
  const wsStatusEl = document.getElementById("ws-status");
  if (wsStatusEl) {
    wsStatusEl.className = "ws-status ws-disconnected";
    const lbl = wsStatusEl.querySelector(".ws-label");
    if (lbl) lbl.textContent = "Lỗi khởi tạo";
  }
});
