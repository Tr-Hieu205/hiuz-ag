# Kiến Trúc Hệ Thống & Kế Hoạch Triển Khai — `code-share`

Tài liệu phân tích kiến trúc tổng thể (Backend + Frontend + WebSocket), lưu trữ bền vững, cơ chế bảo mật, cấu trúc thư mục và hướng dẫn triển khai cho ứng dụng **CodeShare** — nền tảng chia sẻ mã nguồn, dự án lập trình và nhắn tin trực tiếp theo thời gian thực không cần đăng nhập tài khoản.

---

## 1. Mục tiêu & Nguyên tắc Thiết kế

1. **Zero-Login, Định danh tuần tự bền vững**: Khách truy cập được cấp mã tuần tự `001`, `002`, `003`... (`1000`+ không cắt chuỗi) ngay lần đầu mở trang, lưu song song ở `sessionStorage`/`localStorage` (client) và SQLite (server) để `F5` hoặc khởi động lại server vẫn giữ nguyên danh tính, lịch sử chat và danh sách dự án.
2. **Nhẹ, Tự chủ 100% (Zero External CDN)**: Backend dùng Python 3.12 + FastAPI + Uvicorn + SQLite (`stdlib sqlite3`); Frontend dùng Vanilla HTML/ES Modules/CSS + bộ tô màu cú pháp nội bộ (`static/js/highlighter.js`), không phụ thuộc CDN hay build-step Node.js.
3. **Giao diện Dark Mode cho Lập trình viên (`skill-hiuz.md`)**: Nền tối sâu `#09090b`, bề mặt panel `#0f0f17` / `#13131d`, viền mảnh `#232334`, điểm nhấn tím neon `#a855f7` / `#7c3aed` với hiệu ứng glow tinh tế, bố cục lưới 2 cột (Upload & Cây thư mục bên trái, Chat Real-time bên phải), loại bỏ hoàn toàn gradient/shadow thừa thãi.
4. **An toàn Mặc định**: Chống Path Traversal / Zip Slip, Zip Bomb (đếm byte giải nén theo luồng), xung đột tên file trên Windows, lỗi header Unicode khi tải file tiếng Việt, và XSS phía DOM.

---

## 2. Ngăn xếp Công nghệ (Tech Stack)

| Thành phần | Công nghệ lựa chọn | Lý do |
|---|---|---|
| **Web & API Server** | Python 3.12, `FastAPI`, `Uvicorn[standard]` | Hiệu năng cao, hỗ trợ async REST + WebSocket tích hợp sẵn, `lifespan` gọn nhẹ. |
| **Real-time Transport** | `websockets` (qua FastAPI WebSocket) | Kết nối 2 chiều độ trễ thấp, theo dõi trạng thái Online đa tab theo từng `member_id`. |
| **Upload & File IO** | `python-multipart`, `aiofiles`, `zipfile` (stdlib) | Hỗ trợ upload đa file/thư mục lớn (>1000 file), streaming ra đĩa tạm tránh tràn RAM. |
| **Database** | `sqlite3` (stdlib, `WAL` mode) | Không cần dịch vụ DB rời, giao dịch ACID với `BEGIN IMMEDIATE` & `threading.RLock`. |
| **Frontend** | HTML5 + CSS3 + Vanilla ES Modules | Không cần Node/npm build, hoạt động offline, kiểm soát DOM XSS tuyệt đối. |
| **Kiểm thử** | `pytest`, `httpx`, `playwright` (Chromium headless) | Kiểm thử đầy đủ unit/integration backend, WebSocket đa client và E2E trình duyệt. |

---

## 3. Kiến trúc Tổng thể (Backend + Frontend + WebSocket)

```text
+-----------------------------------------------------------------------+
|                         Browser (100% Local Assets)                   |
|  index.html + styles.css (skill-hiuz Dark UI)                         |
|  - identity.js : claim/reclaim ID (sessionStorage + localStorage)     |
|  - upload.js   : Drag&Drop, webkitdirectory, XHR progress, filter     |
|  - explorer.js : Project list, VS Code tree, Code Preview (local)     |
|  - chat.js     : Text + Code Snippet cards + Copy + System banners    |
|  - websocket.js: WS /ws/{member_id}?token=..., auto-reconnect & sync  |
+--------------------+----------------------------------+---------------+
                     | HTTP REST (/api/*)               | WebSocket (/ws)
                     v                                  v
+-----------------------------------------------------------------------+
|                        FastAPI + Uvicorn Server                       |
|  Routers:                                                             |
|   - routers/identity.py : POST /api/identity/claim, GET /online       |
|   - routers/chat.py     : GET /api/chat/history                       |
|   - routers/files.py    : upload, list, tree, preview, download,      |
|                           delete, cleanup settings & manual trigger   |
|  Services:                                                            |
|   - identity_service.py : BEGIN IMMEDIATE seq allocation & tokens     |
|   - storage_service.py  : sanitize path, zip guard, tree, zip export  |
|   - ws_manager.py       : multi-tab connection pool & broadcast       |
|  Lifespan:                                                            |
|   - Init SQLite WAL + storage dir + immediate expired cleanup         |
|   - Async background loop (300s interval) purge items past 24h TTL    |
+--------------------+----------------------------------+---------------+
                     |                                  |
                     v                                  v
        +------------------------+         +-------------------------+
        | SQLite (codeshare.db)  |         | Disk Storage            |
        | WAL + FK + busy 5000ms |         | data/storage/{id}/files |
        +------------------------+         +-------------------------+
```

### 3.1 Kiến trúc Backend (`app/`)
- **`app/config.py`**: Định nghĩa dataclass bất biến `Settings` và hàm `get_settings()` đọc biến môi trường (`CODESHARE_DATA_DIR`, `CODESHARE_CLEANUP_TTL_SECONDS`, `CODESHARE_CLEANUP_INTERVAL_SECONDS`, `CODESHARE_AUTO_CLEANUP`). Hỗ trợ `create_app(settings)` cho phép cô lập thư mục dữ liệu khi chạy test.
- **`app/database.py`**: Quản lý kết nối SQLite với `PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON; PRAGMA busy_timeout=5000;`, bảo vệ các giao dịch đồng bộ bằng `threading.RLock` (không bao giờ giữ lock qua `await`), chuẩn hóa mọi mốc thời gian sang chuỗi UTC `%Y-%m-%dT%H:%M:%SZ`.
- **`app/services/identity_service.py`**: Cấp phát tuần tự `member_seq` nguyên tử bằng `BEGIN IMMEDIATE`, định dạng `001`..`999`, `1000`+, tạo `session_token` (`secrets.token_hex(16)`), xác thực token theo thời gian hằng (`secrets.compare_digest`).
- **`app/services/storage_service.py`**: Xử lý 3 chế độ upload (`file`, `archive`, `folder`), giải nén `.zip` với bộ đếm byte thực tế, lưu nguyên bản `.rar`/`.7z`, bộ lọc thông minh (`node_modules`, `.git`, `target`, `build`, `dist`, `__pycache__`, `.venv`), dựng cây thư mục giống VS Code, xem trước file code (giới hạn `512 KB`), đóng gói `.zip` ra file tạm (`NamedTemporaryFile`) khi tải cả dự án, và dọn dẹp theo TTL 24 giờ.
- **`app/services/ws_manager.py`**: Theo dõi `connections: dict[str, set[WebSocket]]` hỗ trợ một thành viên mở nhiều tab; chỉ xóa khỏi danh sách Online khi tab cuối cùng đóng.

### 3.2 Giao thức WebSocket (`/ws/{member_id}?token={session_token}`)
- **Xác thực bắt tay**: Kiểm tra `(member_id, token)` trong bảng `members`; sai hoặc hết hiệu lực -> đóng ngay với mã `4001`. Phía client khi nhận `4001` tự xóa thông tin cũ và gọi lại `POST /api/identity/claim` để tránh vòng lặp lỗi.
- **Khung dữ liệu Client -> Server**:
  - `{"type": "chat_text", "content": "..."}` (tối đa `20.000` ký tự)
  - `{"type": "chat_snippet", "language": "python", "title": "main.py", "content": "..."}` (tối đa `50.000` ký tự)
  - `{"type": "ping"}` -> nhận `{"type": "pong"}`
- **Khung dữ liệu Server -> Client**:
  - `presence`: `{"type": "presence", "online_members": ["001", "002"], "count": 2}` (sắp xếp theo giá trị số tăng dần)
  - `chat_message`: `{"type": "chat_message", "message": {id, sender_id, msg_type, content, language, title, created_at}}`
  - `item_added`: `{"type": "item_added", "item": ItemSummary}` (phát cùng lúc với `chat_message` hệ thống `Hệ thống: 001 đã tải lên ... (<size>)`)
  - `item_deleted`: `{"type": "item_deleted", "item_id": "..."}`
  - `cleanup_completed`: `{"type": "cleanup_completed", "deleted_ids": [...]}`
  - `cleanup_settings`: `{"type": "cleanup_settings", "enabled": true|false}`
  - `error`: `{"type": "error", "detail": "..."}` (chỉ gửi riêng cho client gửi sai định dạng, không ngắt kết nối)
- **Reconnect & Đồng bộ**: Client tự kết nối lại với backoff có giới hạn (`500ms -> 1s -> 2s -> 5s`) và đồng bộ lại `GET /api/chat/history` + `GET /api/items`.

### 3.3 Thiết kế Lược đồ SQLite (`data/codeshare.db`)
1. **`counters`**: `(name TEXT PRIMARY KEY, value INTEGER NOT NULL)` — khởi tạo `('member_seq', 0)`.
2. **`app_settings`**: `(key TEXT PRIMARY KEY, value TEXT NOT NULL)` — khởi tạo `('auto_cleanup_enabled', '1'|'0')`.
3. **`members`**: `(member_id TEXT PRIMARY KEY, session_token TEXT NOT NULL, created_at TEXT NOT NULL, last_seen_at TEXT NOT NULL)`.
4. **`chat_messages`**: `(id INTEGER PRIMARY KEY AUTOINCREMENT, sender_id TEXT NOT NULL, msg_type TEXT CHECK(msg_type IN ('text','snippet','system')), content TEXT NOT NULL, language TEXT, title TEXT, created_at TEXT NOT NULL)`.
5. **`items`**: `(id TEXT PRIMARY KEY, name TEXT NOT NULL, item_type TEXT CHECK(item_type IN ('file','zip_project','raw_archive','folder')), original_ext TEXT, uploader_id TEXT NOT NULL, size_bytes INTEGER NOT NULL, file_count INTEGER NOT NULL, filtered_count INTEGER NOT NULL DEFAULT 0, smart_filter_used INTEGER NOT NULL DEFAULT 1, storage_relpath TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL)`.
6. **`item_files`**: `(id INTEGER PRIMARY KEY AUTOINCREMENT, item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE, rel_path TEXT NOT NULL, size_bytes INTEGER NOT NULL, is_binary INTEGER NOT NULL DEFAULT 0, UNIQUE(item_id, rel_path))`.

### 3.4 Kiến trúc Frontend (`static/`)
- **Hệ thống token màu (`static/css/styles.css`)**: `--bg-canvas: #09090b`, `--bg-panel: #0f0f17`, `--bg-elevated: #13131d`, `--border: #232334`, `--accent: #a855f7` / `#7c3aed`, transition `cubic-bezier(0.4, 0, 0.2, 1)`.
- **Bố cục Desktop (`1440x900`)**: Lưới 12 cột (`7` cột trái cho Upload + Danh sách/Cây thư mục/Xem code; `5` cột phải cho Chat Real-time), đặt `min-width: 0` và `overflow-x: auto` để đảm bảo không tràn ngang trên desktop và co giãn hợp lý trên màn hình nhỏ.
- **Bộ tô màu cú pháp nội bộ (`static/js/highlighter.js`)**: Hỗ trợ `.java`, `.py`, `.cs`, `.js`, `.ts`, `.jsx`, `.tsx`, `.html`, `.css`, `.cpp`, `.c`, `.h`, `.sql`, `.json`, `.xml`, `.md`, `.sh`, `.yaml`, luôn escape ký tự HTML trước khi gắn `<span>` token.

---

## 4. Cơ chế Bảo mật & Toàn vẹn Dữ liệu

1. **Chống Path Traversal & Zip Slip (`sanitize_rel_path`)**: Chuẩn hóa `\` -> `/` trước khi kiểm tra; từ chối chuỗi rỗng, `\x00`, `/` đầu dòng, `:`, ký tự điều khiển `< 32`, segment `.` hoặc `..`, dấu cách/chấm cuối segment, và tên thiết bị dự phòng Windows (`CON`, `PRN`, `AUX`, `NUL`, `COM1`–`COM9`, `LPT1`–`LPT9`). Xác minh cuối bằng `target.resolve().is_relative_to(files_root.resolve())`.
2. **Chống Xung đột Đường dẫn Windows**: Theo dõi tập đường dẫn `lower()` và tiền tố thư mục để từ chối trùng lặp chỉ khác hoa/thường (`src/Main.py` vs `src/main.py`) hoặc đụng độ file/thư mục (`a` vs `a/b`).
3. **Chống Zip Bomb & Symlink**: Bỏ qua entry symlink trong `.zip`; giải nén từng chunk `64 KB` và đếm số byte thực tế (`<= max_extract_bytes = 512 MB`, `<= max_extract_files = 5000`), tuyệt đối không tin metadata `ZipInfo.file_size`. Khi lỗi, đóng handle, xóa sạch thư mục tạm và trả `HTTP 400`.
4. **Giới hạn Multipart Starlette**: Gọi `request.form(max_files=settings.max_extract_files, max_fields=settings.max_extract_files + 50, max_part_size=settings.max_upload_bytes)` trong khối `try/finally: await form.close()` để hỗ trợ upload nguyên thư mục nhiều hơn 1.000 file mà không vướng giới hạn mặc định của Starlette.
5. **Tải file tên tiếng Việt / Unicode an toàn**: Mọi header tải xuống tuân thủ RFC 5987/6266: `Content-Disposition: attachment; filename="<ascii_fallback>"; filename*=UTF-8''<percent_encoded_utf8>` để Uvicorn không gặp `UnicodeEncodeError`.
6. **Phòng chống DOM XSS**: Mọi chuỗi từ người dùng (nội dung chat, tiêu đề snippet, tên file, đường dẫn, nội dung file code/HTML khi preview) bắt buộc chèn qua `textContent` hoặc qua hàm escape HTML nghiêm ngặt.

---

## 5. Cấu trúc Thư mục & Kế hoạch Triển khai

```text
code-share/
├── ARCHITECTURE.md
├── requirements.txt
├── run.py
├── app/
│   ├── __init__.py
│   ├── config.py
│   ├── database.py
│   ├── main.py
│   ├── routers/
│   │   ├── __init__.py
│   │   ├── chat.py
│   │   ├── files.py
│   │   └── identity.py
│   └── services/
│       ├── __init__.py
│       ├── identity_service.py
│       ├── storage_service.py
│       └── ws_manager.py
├── static/
│   ├── index.html
│   ├── css/styles.css
│   └── js/
│       ├── chat.js
│       ├── explorer.js
│       ├── highlighter.js
│       ├── identity.js
│       ├── main.js
│       ├── upload.js
│       └── websocket.js
└── tests/
    ├── conftest.py
    ├── test_e2e_ui.py
    ├── test_identity_and_persistence.py
    ├── test_upload_extract_security.py
    └── test_websocket_chat.py
```

### Lộ trình theo Milestone
- **M1 — Kiến trúc, Cấu hình, CSDL & Định danh**: `ARCHITECTURE.md`, `requirements.txt`, `app/config.py`, `app/database.py`, `app/services/identity_service.py`.
- **M2 — Lưu trữ, WebSocket Manager, Routers & App Entry**: `storage_service.py`, `ws_manager.py`, các router `identity.py`/`chat.py`/`files.py`, `app/main.py` và `run.py`.
- **M3 — Giao diện Dark Mode (`skill-hiuz.md`)**: Hoàn thiện `index.html`, `styles.css` và các module ES6 tại `static/js/`.
- **M4 — Kiểm thử Tự động & E2E**: Bộ test `pytest` cho persistence, bảo mật upload/extract, WebSocket đa client và Playwright headless Chromium.

---

## 6. Hướng dẫn Chạy Cục bộ & Deploy Nhanh

### 6.1 Cài đặt & Chạy cục bộ (Local / LAN)
```powershell
cd "d:\Tr_Hiuz\Tiện ích\code-share"
python -m pip install -r requirements.txt
python run.py
# Hoặc chạy trực tiếp bằng Uvicorn:
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```
Mở trình duyệt tại `http://localhost:8000` (hoặc `http://<LAN-IP>:8000` cho thành viên cùng mạng nội bộ).

### 6.2 Biến môi trường Tùy biến
- `CODESHARE_DATA_DIR`: Thư mục lưu DB và file upload (mặc định `code-share/data`).
- `CODESHARE_AUTO_CLEANUP`: `"true"` hoặc `"false"` (mặc định `"true"`).
- `CODESHARE_CLEANUP_TTL_SECONDS`: Thời gian giữ file tính bằng giây (mặc định `86400` = 24 giờ).
- `CODESHARE_CLEANUP_INTERVAL_SECONDS`: Chu kỳ quét dọn nền (mặc định `300` = 5 phút).

### 6.3 Deploy Nhanh (VPS / Tunnel)
1. **Cloudflare Tunnel (chia sẻ tức thì qua HTTPS/WSS)**:
   ```powershell
   cloudflared tunnel --url http://localhost:8000
   ```
2. **Linux VPS sau Nginx Reverse Proxy** (nhớ bật `Upgrade`/`Connection` cho WebSocket và `client_max_body_size 520M;` cho upload):
   ```nginx
   location / {
       proxy_pass http://127.0.0.1:8000;
       proxy_http_version 1.1;
       proxy_set_header Upgrade $http_upgrade;
       proxy_set_header Connection "upgrade";
       proxy_set_header Host $host;
       client_max_body_size 520M;
   }
   ```

### 6.4 Chạy Bộ Kiểm thử
```powershell
cd "d:\Tr_Hiuz\Tiện ích\code-share"
python -m pytest -v tests
```
