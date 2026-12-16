import { claimIdentity, clearIdentity } from "./identity.js";
import { createWebSocketClient } from "./websocket.js";
import { initUpload, syncSmartFilterCheckbox } from "./upload.js";
import { createExplorer } from "./explorer.js";
import { createChat } from "./chat.js";
import { createWorkspacesController } from "./workspaces.js";
import { initLiquidGlass } from "./liquid-glass.js";
import { initThemeToggle } from "./theme.js";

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

  function updateMemberBadge() {
    memberBadgeEl.textContent = identity.member_id;
  }

  function renderOnlineMembers(members) {
    onlineMembersEl.innerHTML = "";
    const list = Array.isArray(members) ? members : [];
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
      pill.textContent = id === identity.member_id ? `${id} (bạn)` : id;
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
        renderOnlineMembers(data.online_members || []);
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
          break;
        case "chat_message":
          if (frame.message) {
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
    getWorkspaceContext: () => workspacesCtrl.getWorkspaceContext(),
    sendFrame: (payload) => wsClient.send(payload),
    onAccessDenied: (wid) => handleAccessRevoked(wid),
  });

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
