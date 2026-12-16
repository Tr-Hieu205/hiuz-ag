const KEY_MEMBER_ID = "codeshare_member_id";
const KEY_SESSION_TOKEN = "codeshare_session_token";

export function getStoredIdentity() {
  const memberId =
    sessionStorage.getItem(KEY_MEMBER_ID) ||
    localStorage.getItem(KEY_MEMBER_ID) ||
    null;
  const sessionToken =
    sessionStorage.getItem(KEY_SESSION_TOKEN) ||
    localStorage.getItem(KEY_SESSION_TOKEN) ||
    null;
  return { memberId, sessionToken };
}

export function saveIdentity(memberId, sessionToken) {
  sessionStorage.setItem(KEY_MEMBER_ID, memberId);
  sessionStorage.setItem(KEY_SESSION_TOKEN, sessionToken);
  localStorage.setItem(KEY_MEMBER_ID, memberId);
  localStorage.setItem(KEY_SESSION_TOKEN, sessionToken);
}

export function clearIdentity() {
  sessionStorage.removeItem(KEY_MEMBER_ID);
  sessionStorage.removeItem(KEY_SESSION_TOKEN);
  localStorage.removeItem(KEY_MEMBER_ID);
  localStorage.removeItem(KEY_SESSION_TOKEN);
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
  saveIdentity(data.member_id, data.session_token);
  return data;
}
