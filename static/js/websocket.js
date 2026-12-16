const BACKOFF_MS = [500, 1000, 2000, 5000];
const PING_INTERVAL_MS = 25000;

export function createWebSocketClient({
  getIdentity,
  reclaimIdentity,
  getWorkspaceContext,
  onStatusChange,
  onReconnectSync,
  onWorkspaceRevoked,
  onMessage,
}) {
  let ws = null;
  let retryAttempt = 0;
  let reconnectTimer = null;
  let pingTimer = null;
  let intentionallyClosed = false;
  let hasConnectedOnce = false;
  let connectSeq = 0;

  function clearTimers() {
    if (reconnectTimer) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    if (pingTimer) {
      clearInterval(pingTimer);
      pingTimer = null;
    }
  }

  function startPing() {
    if (pingTimer) clearInterval(pingTimer);
    pingTimer = setInterval(() => {
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: "ping" }));
      }
    }, PING_INTERVAL_MS);
  }

  function scheduleReconnect() {
    if (intentionallyClosed) return;
    const delay = BACKOFF_MS[Math.min(retryAttempt, BACKOFF_MS.length - 1)];
    retryAttempt += 1;
    onStatusChange("disconnected", `Mất kết nối — thử lại sau ${(delay / 1000).toFixed(1)}s`);
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null;
      connect();
    }, delay);
  }

  function connect() {
    const identity = getIdentity();
    if (!identity || !identity.member_id || !identity.session_token) {
      return;
    }
    const wsCtx =
      typeof getWorkspaceContext === "function"
        ? getWorkspaceContext()
        : { workspaceId: "public", accessToken: "" };
    const wid = wsCtx.workspaceId || "public";
    const accessToken = wsCtx.accessToken || "";

    clearTimers();
    intentionallyClosed = false;
    const mySeq = ++connectSeq;

    if (ws) {
      const oldWs = ws;
      ws = null;
      try {
        oldWs.onopen = null;
        oldWs.onmessage = null;
        oldWs.onclose = null;
        oldWs.onerror = null;
        oldWs.close();
      } catch {
        // Ignore close error
      }
    }

    onStatusChange("connecting", "Đang kết nối");

    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const params = new URLSearchParams({
      token: identity.session_token,
      workspace_id: wid,
    });
    if (accessToken) {
      params.set("access_token", accessToken);
    }
    const url = `${proto}//${window.location.host}/ws/${encodeURIComponent(identity.member_id)}?${params.toString()}`;

    const socket = new WebSocket(url);
    ws = socket;

    socket.addEventListener("open", () => {
      if (mySeq !== connectSeq) return;
      const wasReconnect = hasConnectedOnce;
      hasConnectedOnce = true;
      retryAttempt = 0;
      onStatusChange("connected", "Đã kết nối");
      startPing();
      if (wasReconnect && typeof onReconnectSync === "function") {
        onReconnectSync();
      }
    });

    socket.addEventListener("message", (event) => {
      if (mySeq !== connectSeq) return;
      try {
        const frame = JSON.parse(event.data);
        if (frame && typeof frame === "object") {
          onMessage(frame);
        }
      } catch {
        // Ignore malformed server frame
      }
    });

    socket.addEventListener("close", async (event) => {
      if (mySeq !== connectSeq) return;
      clearTimers();
      ws = null;
      if (intentionallyClosed) {
        onStatusChange("disconnected", "Đã ngắt kết nối");
        return;
      }
      if (event.code === 4001) {
        onStatusChange("connecting", "Cấp lại mã thành viên...");
        try {
          await reclaimIdentity();
          retryAttempt = 0;
          connect();
        } catch {
          scheduleReconnect();
        }
        return;
      }
      if (event.code === 4403 || event.code === 4404) {
        if (typeof onWorkspaceRevoked === "function") {
          await onWorkspaceRevoked(wid, event.code);
        }
        return;
      }
      scheduleReconnect();
    });

    socket.addEventListener("error", () => {
      if (mySeq !== connectSeq) return;
      // Close event handles reconnect
    });
  }

  function reconnectForWorkspace() {
    hasConnectedOnce = false;
    retryAttempt = 0;
    connect();
  }

  function send(payload) {
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      return false;
    }
    ws.send(JSON.stringify(payload));
    return true;
  }

  function close() {
    intentionallyClosed = true;
    clearTimers();
    if (ws) {
      ws.close();
      ws = null;
    }
  }

  return { connect, reconnectForWorkspace, send, close };
}
