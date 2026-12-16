const KEY_MEMBER_ID = "codeshare_member_id";
const KEY_SESSION_TOKEN = "codeshare_session_token";
const KEY_DISPLAY_NAME = "codeshare_display_name";

export function getStoredIdentity() {
  const memberId =
    sessionStorage.getItem(KEY_MEMBER_ID) ||
    localStorage.getItem(KEY_MEMBER_ID) ||
    null;
  const sessionToken =
    sessionStorage.getItem(KEY_SESSION_TOKEN) ||
    localStorage.getItem(KEY_SESSION_TOKEN) ||
    null;
  const displayName =
    sessionStorage.getItem(KEY_DISPLAY_NAME) ||
    localStorage.getItem(KEY_DISPLAY_NAME) ||
    null;
  return { memberId, sessionToken, displayName };
}

export function saveIdentity(memberId, sessionToken, displayName = null) {
  sessionStorage.setItem(KEY_MEMBER_ID, memberId);
  sessionStorage.setItem(KEY_SESSION_TOKEN, sessionToken);
  localStorage.setItem(KEY_MEMBER_ID, memberId);
  localStorage.setItem(KEY_SESSION_TOKEN, sessionToken);
  saveStoredDisplayName(displayName);
}

export function saveStoredDisplayName(displayName) {
  const clean = typeof displayName === "string" ? displayName.trim() : "";
  if (clean) {
    sessionStorage.setItem(KEY_DISPLAY_NAME, clean);
    localStorage.setItem(KEY_DISPLAY_NAME, clean);
  } else {
    sessionStorage.removeItem(KEY_DISPLAY_NAME);
    localStorage.removeItem(KEY_DISPLAY_NAME);
  }
}

export function clearIdentity() {
  sessionStorage.removeItem(KEY_MEMBER_ID);
  sessionStorage.removeItem(KEY_SESSION_TOKEN);
  sessionStorage.removeItem(KEY_DISPLAY_NAME);
  localStorage.removeItem(KEY_MEMBER_ID);
  localStorage.removeItem(KEY_SESSION_TOKEN);
  localStorage.removeItem(KEY_DISPLAY_NAME);
}

export function formatMemberLabel(memberId, displayName) {
  const id = memberId || "";
  const name = typeof displayName === "string" ? displayName.trim() : "";
  return name ? `${name} (${id})` : id;
}

export async function claimIdentity() {
  const { memberId, sessionToken } = getStoredIdentity();
  const payload = {};
  if (memberId && sessionToken) {
    payload.member_id = memberId;
    payload.session_token = sessionToken;
  }

  const res = await fetch("/api/identity/claim", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    throw new Error(`Không thể cấp phát mã thành viên (${res.status})`);
  }

  const data = await res.json();
  saveIdentity(data.member_id, data.session_token, data.display_name || null);
  return data;
}

export async function renameIdentity(memberId, sessionToken, displayName) {
  const res = await fetch("/api/identity/name", {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      member_id: memberId,
      session_token: sessionToken,
      display_name: displayName,
    }),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(data.detail || `Không thể đổi tên hiển thị (${res.status})`);
  }
  saveStoredDisplayName(data.display_name || null);
  return data;
}
