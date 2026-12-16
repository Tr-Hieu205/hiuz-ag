# Workspace / Folder Management (Public & Password-Locked) Implementation Plan

> **For agentic workers:** Execute task-by-task, verifying backward compatibility with all 27 existing tests plus new workspace/security/E2E tests.

**Goal:** Add header-level Workspace/Folder management (`Public` and `Password-Locked`) to `CodeShare` with full data & WebSocket isolation, `scrypt` password hashing, HMAC-SHA256 unlock tokens with `access_version` revocation, Liquid Glass dropdown & `<dialog>` modals, and `smart-filter-toggle` checked by default.

**Architecture:**
- **Database (`app/database.py`)**: Add `workspaces` table (auto-seeding default `id='public'`, `name='Thư mục chung'`, `is_private=0`, `is_default=1`) and idempotent `ALTER TABLE` migration adding `workspace_id TEXT NOT NULL DEFAULT 'public'` + indexes on `items` and `chat_messages`. Store an HMAC signing secret in `app_settings` (`workspace_hmac_secret`).
- **Workspace Auth & Service (`app/services/workspace_service.py`)**:
  - Password hashing via `hashlib.scrypt` + 16-byte random salt (`scrypt$<salt_hex>$<dk_hex>`); constant-time verification via `hmac.compare_digest`.
  - Unlock token: `<payload_b64>.<sig_b64>` signed with HMAC-SHA256 over `{"wid": workspace_id, "v": access_version, "iat": unix_ts}`; verified against current DB `access_version` so password changes invalidate all older tokens immediately.
  - CRUD: `list_workspaces`, `get_workspace`, `create_workspace`, `unlock_workspace`, `update_workspace` (rename / change mode / change password -> bumps `access_version`), `delete_workspace` (blocks default `'public'`, removes all item files on disk + DB items + chat messages + workspace row), and `require_workspace_access` (checks `X-Workspace-Token` header or explicit token for private workspaces, returns 404/403 cleanly).
- **Room-Scoped WebSocket (`app/services/ws_manager.py`, `app/routers/chat.py`, `app/routers/identity.py`)**:
  - Track connections as `rooms[workspace_id][member_id] -> set[WebSocket]`.
  - Keep `presence` frame payload exact (`{"type": "presence", "online_members": [...], "count": N}`) scoped per room.
  - Add `broadcast_room(workspace_id, payload)`, `broadcast_all(payload)` (for public workspace metadata changes only), and `revoke_room(workspace_id, reason_payload, close_code=4403, exclude_token=None)` to eject clients when a workspace's password changes or the workspace is deleted.
  - Authenticate `/ws/{member_id}?token=...&workspace_id=public&access_token=...` before `accept()`: member token failure -> `4001`; missing/invalid workspace or access token -> `4403`.
- **Workspace-Scoped Storage & Routers (`app/services/storage_service.py`, `app/routers/files.py`, `app/routers/workspaces.py`, `app/main.py`)**:
  - `GET /api/items`, `POST /api/items/upload`, `GET /api/items/{id}`, `GET /api/items/{id}/tree`, `GET /api/items/{id}/preview`, `GET /api/items/{id}/download`, `DELETE /api/items/{id}`, `GET /api/chat/history`, `GET /api/identity/online`: all respect `workspace_id` (default `'public'`) and enforce `require_workspace_access` on the item's actual `workspace_id` (preventing cross-workspace IDOR).
  - System upload message includes `"vào thư mục này"` while retaining uploader ID, item name, and size display.
  - Cleanup groups deleted item IDs by `workspace_id` and broadcasts `cleanup_completed` only to each affected room.
- **Liquid Glass Frontend (`static/index.html`, `static/css/styles.css`, `static/js/workspaces.js`, `static/js/main.js`, `static/js/websocket.js`, `static/js/upload.js`, `static/js/explorer.js`, `static/js/chat.js`)**:
  - Header workspace switcher pill next to `</> CodeShare` with Liquid Glass dropdown menu showing SVG status icon (globe/lock), name, file count, creator ID, inline manage button for non-default workspaces, and prominent `+ Tạo thư mục mới` action.
  - Native `<dialog>` Liquid Glass modals: Create Workspace (Public / Locked toggle + password show/hide), Unlock Workspace (password prompt with inline error), Manage Workspace (rename, switch Public/Locked or update password, delete with confirmation).
  - Unlock tokens persisted per workspace in `sessionStorage` (`codeshare_ws_tokens_v1`) + active workspace ID (`codeshare_active_ws_v1`).
  - Authenticated file/zip downloads for private workspaces via `fetch(..., { headers: { "X-Workspace-Token": token } })` -> Blob download (zero token in URL).
  - `smart-filter-toggle` remains `checked` by default on page load.

**Files to Create / Modify:**
- Create: `app/services/workspace_service.py`, `app/routers/workspaces.py`, `static/js/workspaces.js`, `tests/test_workspaces.py`
- Modify: `app/database.py`, `app/services/ws_manager.py`, `app/services/storage_service.py`, `app/routers/chat.py`, `app/routers/files.py`, `app/routers/identity.py`, `app/main.py`, `static/index.html`, `static/css/styles.css`, `static/js/websocket.js`, `static/js/upload.js`, `static/js/explorer.js`, `static/js/chat.js`, `static/js/main.js`, `tests/test_e2e_ui.py`

**Verification:**
1. `python -m compileall -q app run.py`
2. `python -m pytest -v tests` (all 27 existing tests + all new workspace API/security/WS/E2E tests pass)
3. Live visual verification on `http://localhost:8000` (after restarting local server) across dropdown, create modal, lock modal, manage modal, and default checked `smart-filter-toggle`.
