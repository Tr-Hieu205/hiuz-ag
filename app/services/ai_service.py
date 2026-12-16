from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from google import genai
from google.genai import types

from app.config import Settings
from app.database import DEFAULT_WORKSPACE_ID, Database
from app.services.storage_service import (
    StorageError,
    is_ignored_path,
    resolve_under_root,
    sanitize_rel_path,
)

MAX_PROMPT_LEN = 12000

SYSTEM_INSTRUCTION = """Bạn là Trợ lý Lập trình AI tích hợp trong công cụ CodeShare (phong cách VS Code / Cursor).
Nhiệm vụ của bạn:
- Phân tích mã nguồn, giải thích logic, tìm lỗi (bug/bảo mật/hiệu năng) và đề xuất cách sửa cụ thể.
- Luôn trả lời bằng tiếng Việt rõ ràng, súc tích, đi thẳng vào vấn đề.
- Khi đưa ra đoạn mã nguồn sửa đổi hoặc ví dụ, luôn đặt trong khối mã Markdown có ghi tên ngôn ngữ (ví dụ ```python, ```java, ```js, ```html, ```css, ```sql) để hiển thị tô màu cú pháp chuẩn.
- Khi có ngữ cảnh file đính kèm, trích dẫn đúng tên file liên quan và không bịa ra chi tiết không có trong mã nguồn."""


class AIError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def list_workspace_context_entries(
    db: Database,
    settings: Settings,
    workspace_id: str = DEFAULT_WORKSPACE_ID,
) -> list[dict[str, Any]]:
    """Return workspace items, directories, and files for @-mention autocomplete."""
    wid = (workspace_id or DEFAULT_WORKSPACE_ID).strip() or DEFAULT_WORKSPACE_ID
    entries: list[dict[str, Any]] = []

    with db.read() as conn:
        items = conn.execute(
            """
            SELECT id, name, item_type, size_bytes
            FROM items
            WHERE workspace_id = ?
            ORDER BY created_at DESC, rowid DESC
            """,
            (wid,),
        ).fetchall()

        for item in items:
            item_id = item["id"]
            item_name = item["name"]
            item_type = item["item_type"]

            if item_type == "raw_archive":
                continue

            if item_type == "file":
                entries.append(
                    {
                        "ref": item_id,
                        "label": item_name,
                        "kind": "file",
                        "item_id": item_id,
                        "rel_path": "",
                        "size_bytes": int(item["size_bytes"]),
                    }
                )
                continue

            entries.append(
                {
                    "ref": item_id,
                    "label": f"{item_name}/",
                    "kind": "dir",
                    "item_id": item_id,
                    "rel_path": "",
                    "size_bytes": int(item["size_bytes"]),
                }
            )

            file_rows = conn.execute(
                """
                SELECT rel_path, size_bytes, is_binary
                FROM item_files
                WHERE item_id = ?
                ORDER BY rel_path ASC
                """,
                (item_id,),
            ).fetchall()

            seen_dirs: set[str] = set()
            for frow in file_rows:
                rel = frow["rel_path"]
                if is_ignored_path(rel, settings.ignore_dirs):
                    continue
                parts = rel.split("/")
                for idx in range(len(parts) - 1):
                    dir_rel = "/".join(parts[: idx + 1])
                    if dir_rel not in seen_dirs:
                        seen_dirs.add(dir_rel)
                        entries.append(
                            {
                                "ref": f"{item_id}::{dir_rel}/",
                                "label": f"{item_name}/{dir_rel}/",
                                "kind": "dir",
                                "item_id": item_id,
                                "rel_path": f"{dir_rel}/",
                                "size_bytes": 0,
                            }
                        )
                if not frow["is_binary"]:
                    entries.append(
                        {
                            "ref": f"{item_id}::{rel}",
                            "label": f"{item_name}/{rel}",
                            "kind": "file",
                            "item_id": item_id,
                            "rel_path": rel,
                            "size_bytes": int(frow["size_bytes"]),
                        }
                    )

    return entries


def _validate_rel_prefix(raw_rel: str) -> tuple[str, bool]:
    """Validate relative path (file or directory prefix) against path traversal."""
    cleaned = raw_rel.strip().replace("\\", "/")
    is_dir_hint = cleaned.endswith("/")
    trimmed = cleaned.rstrip("/")
    if not trimmed:
        return "", True
    if ".." in trimmed.split("/") or trimmed.startswith("/"):
        raise AIError(400, f"Đường dẫn ngữ cảnh không hợp lệ: {raw_rel}")
    try:
        safe = sanitize_rel_path(trimmed)
    except StorageError as exc:
        raise AIError(400, f"Đường dẫn ngữ cảnh không hợp lệ: {exc.detail}") from exc
    return safe, is_dir_hint


def _read_text_file_safe(path: Path, max_bytes: int) -> tuple[str | None, bool]:
    if not path.is_file():
        return None, False
    size = path.stat().st_size
    truncated = size > max_bytes
    with path.open("rb") as fh:
        raw = fh.read(max_bytes)
    if b"\x00" in raw[:8192]:
        return None, False
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("utf-8", errors="replace")
    return text, truncated


def collect_context_snippets(
    db: Database,
    settings: Settings,
    workspace_id: str,
    file_paths: list[str],
    inline_files: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Safely load text snippets for requested workspace file_paths and inline files."""
    wid = (workspace_id or DEFAULT_WORKSPACE_ID).strip() or DEFAULT_WORKSPACE_ID
    snippets: list[dict[str, str]] = []
    included_labels: list[str] = []
    seen_keys: set[str] = set()
    total_bytes = 0
    skipped_count = 0
    any_truncated = False

    def _add_snippet(key: str, label: str, content: str, truncated_file: bool) -> bool:
        nonlocal total_bytes, any_truncated, skipped_count
        if key in seen_keys:
            return True
        if len(snippets) >= settings.ai_max_files:
            skipped_count += 1
            any_truncated = True
            return False

        encoded_len = len(content.encode("utf-8", errors="ignore"))
        remaining = settings.ai_max_context_bytes - total_bytes
        if remaining <= 256:
            skipped_count += 1
            any_truncated = True
            return False

        final_text = content
        if encoded_len > remaining:
            final_text = content.encode("utf-8")[:remaining].decode("utf-8", errors="ignore")
            final_text += "\n... [Đã rút gọn để đảm bảo giới hạn ngữ cảnh]"
            any_truncated = True
        elif truncated_file:
            final_text += "\n... [File quá lớn, đã đọc phần đầu]"
            any_truncated = True

        seen_keys.add(key)
        total_bytes += len(final_text.encode("utf-8", errors="ignore"))
        snippets.append({"label": label, "content": final_text})
        included_labels.append(label)
        return True

    # 1) Workspace references
    with db.read() as conn:
        ws_items_rows = conn.execute(
            """
            SELECT id, workspace_id, name, item_type, storage_relpath
            FROM items
            WHERE workspace_id = ?
            """,
            (wid,),
        ).fetchall()
        items_by_id = {r["id"]: dict(r) for r in ws_items_rows}
        items_by_name = {r["name"].lower(): dict(r) for r in ws_items_rows}

        for raw_ref in file_paths or []:
            if not isinstance(raw_ref, str) or not raw_ref.strip():
                continue
            ref = raw_ref.strip()

            # Detect obvious traversal attempts before lookup
            norm_check = ref.replace("\\", "/")
            if any(part == ".." for part in norm_check.split("/")) or norm_check.startswith("/"):
                raise AIError(400, f"Đường dẫn ngữ cảnh không hợp lệ: {ref}")

            item_row: dict[str, Any] | None = None
            rel_part = ""

            if "::" in ref:
                item_id_part, rel_part = ref.split("::", 1)
                item_id_part = item_id_part.strip()
                item_row = items_by_id.get(item_id_part)
                if item_row is None:
                    # Check whether item exists in ANOTHER workspace -> 403 cross-workspace block
                    other = conn.execute(
                        "SELECT workspace_id FROM items WHERE id = ?",
                        (item_id_part,),
                    ).fetchone()
                    if other is not None and other["workspace_id"] != wid:
                        raise AIError(403, "Không được phép đọc file từ thư mục (Workspace) khác")
                    raise AIError(404, f"Không tìm thấy mục ngữ cảnh: {item_id_part}")
            elif ref in items_by_id:
                item_row = items_by_id[ref]
                rel_part = ""
            else:
                # Check if ref is an item_id from another workspace
                other = conn.execute(
                    "SELECT workspace_id FROM items WHERE id = ?",
                    (ref,),
                ).fetchone()
                if other is not None and other["workspace_id"] != wid:
                    raise AIError(403, "Không được phép đọc file từ thư mục (Workspace) khác")

                # Support human-readable "ItemName" or "ItemName/sub/path"
                stripped = norm_check.rstrip("/")
                first_seg, _, tail = stripped.partition("/")
                item_row = items_by_name.get(first_seg.lower())
                if item_row is None:
                    raise AIError(404, f"Không tìm thấy file hoặc thư mục trong Workspace hiện tại: {ref}")
                rel_part = tail + ("/" if norm_check.endswith("/") and tail else "")

            item_id = item_row["id"]
            item_name = item_row["name"]
            files_root = settings.storage_dir / item_row["storage_relpath"] / "files"

            safe_rel, is_dir_hint = _validate_rel_prefix(rel_part)

            if safe_rel and is_ignored_path(safe_rel, settings.ignore_dirs):
                skipped_count += 1
                continue

            file_rows = conn.execute(
                """
                SELECT rel_path, size_bytes, is_binary
                FROM item_files
                WHERE item_id = ?
                ORDER BY rel_path ASC
                """,
                (item_id,),
            ).fetchall()

            matched_rows = []
            if not safe_rel:
                matched_rows = list(file_rows)
            else:
                prefix = f"{safe_rel}/"
                for fr in file_rows:
                    rp = fr["rel_path"]
                    if rp == safe_rel or rp.startswith(prefix):
                        matched_rows.append(fr)

            if not matched_rows and safe_rel and not is_dir_hint:
                # Validate path still resolves under root
                try:
                    resolve_under_root(files_root, safe_rel)
                except StorageError as exc:
                    raise AIError(400, f"Đường dẫn ngữ cảnh không hợp lệ: {exc.detail}") from exc
                raise AIError(404, f"Không tìm thấy file trong dự án: {safe_rel}")

            for fr in matched_rows:
                rp = fr["rel_path"]
                if is_ignored_path(rp, settings.ignore_dirs):
                    skipped_count += 1
                    continue
                if fr["is_binary"]:
                    skipped_count += 1
                    continue
                try:
                    target = resolve_under_root(files_root, rp)
                except StorageError as exc:
                    raise AIError(400, exc.detail) from exc
                text, was_trunc = _read_text_file_safe(target, settings.ai_max_file_bytes)
                if text is None:
                    skipped_count += 1
                    continue
                label = item_name if item_row["item_type"] == "file" else f"{item_name}/{rp}"
                if not _add_snippet(f"ws:{item_id}:{rp}", label, text, was_trunc):
                    break

    # 2) Inline files dropped directly from the user's computer
    for entry in inline_files or []:
        if not isinstance(entry, dict):
            continue
        raw_name = str(entry.get("name") or "").strip()
        raw_content = entry.get("content")
        if not raw_name or not isinstance(raw_content, str):
            continue
        norm_name = raw_name.replace("\\", "/").lstrip("/")
        if any(seg == ".." for seg in norm_name.split("/")):
            raise AIError(400, f"Tên file đính kèm không hợp lệ: {raw_name}")
        if is_ignored_path(norm_name, settings.ignore_dirs):
            skipped_count += 1
            continue
        if "\x00" in raw_content[:8192]:
            skipped_count += 1
            continue
        truncated_file = False
        content = raw_content
        if len(content.encode("utf-8", errors="ignore")) > settings.ai_max_file_bytes:
            content = content.encode("utf-8")[: settings.ai_max_file_bytes].decode("utf-8", errors="ignore")
            truncated_file = True
        if not _add_snippet(f"inline:{norm_name}", f"{norm_name} (cục bộ)", content, truncated_file):
            break

    return {
        "snippets": snippets,
        "included_files": included_labels,
        "skipped_count": skipped_count,
        "truncated": any_truncated,
    }


def _classify_gemini_error(exc: Exception) -> AIError:
    raw = str(exc)
    low = raw.lower()
    if any(k in low for k in ("api_key_invalid", "api key not valid", "invalid api key", "unauthenticated", "401")):
        return AIError(
            401,
            "GEMINI_API_KEY không hợp lệ hoặc đã bị thu hồi. Vui lòng kiểm tra lại khóa trong file .env.",
        )
    if any(k in low for k in ("permission_denied", "403", "forbidden")):
        return AIError(
            403,
            "Khóa GEMINI_API_KEY không có quyền gọi Gemini API. Vui lòng kiểm tra quyền kích hoạt API của khóa.",
        )
    if any(k in low for k in ("resource_exhausted", "429", "quota", "rate limit", "too many requests")):
        return AIError(
            429,
            "Gemini API đang vượt giới hạn tần suất hoặc hết hạn mức (Rate Limit/Quota). Vui lòng thử lại sau ít phút.",
        )
    if any(k in low for k in ("timeout", "timed out", "deadline", "connect", "connection")):
        return AIError(
            504,
            "Không thể kết nối tới Gemini API hoặc hết thời gian chờ. Vui lòng thử lại.",
        )
    return AIError(
        502,
        "Gemini API tạm thời gặp sự cố khi xử lý yêu cầu. Vui lòng thử lại sau.",
    )


def _is_model_not_found(exc: Exception) -> bool:
    low = str(exc).lower()
    return ("404" in low or "not_found" in low) and (
        "model" in low or "no longer available" in low or "not found" in low
    )


def _is_transient_upstream_failure(exc: Exception) -> bool:
    low = str(exc).lower()
    return any(
        k in low
        for k in ("504", "503", "deadline_exceeded", "unavailable", "timed out", "timeout", "overloaded")
    )


def _build_genai_client(api_key: str, timeout_ms: int) -> Any:
    try:
        return genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(timeout=timeout_ms),
        )
    except TypeError:
        return genai.Client(api_key=api_key)


def _build_user_prompt(prompt: str, snippets: list[dict[str, str]]) -> str:
    if not snippets:
        return prompt
    blocks = ["Dưới đây là nội dung mã nguồn đính kèm làm ngữ cảnh:\n"]
    for item in snippets:
        blocks.append(f"=== FILE: {item['label']} ===\n```\n{item['content']}\n```\n")
    blocks.append(f"=== CÂU HỎI CỦA NGƯỜI DÙNG ===\n{prompt}")
    return "\n".join(blocks)


def generate_ai_reply(
    settings: Settings,
    prompt: str,
    snippets: list[dict[str, str]],
) -> tuple[str, str]:
    """Call Google Gemini via google-genai SDK with graceful fallback on retired model 404."""
    clean_prompt = (prompt or "").strip()
    if not clean_prompt:
        raise AIError(400, "Vui lòng nhập câu hỏi cho Trợ lý AI.")
    if len(clean_prompt) > MAX_PROMPT_LEN:
        raise AIError(400, f"Câu hỏi vượt quá giới hạn {MAX_PROMPT_LEN} ký tự.")

    api_key = (settings.gemini_api_key or os.getenv("GEMINI_API_KEY", "")).strip()
    if not api_key:
        raise AIError(
            503,
            "Chưa cấu hình GEMINI_API_KEY trong file .env trên server. Vui lòng thêm khóa API rồi khởi động lại.",
        )

    full_contents = _build_user_prompt(clean_prompt, snippets)
    candidate_models: list[str] = [settings.gemini_model]
    for fb in settings.gemini_fallback_models:
        if fb not in candidate_models:
            candidate_models.append(fb)

    client = _build_genai_client(api_key, settings.ai_request_timeout_ms)
    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_INSTRUCTION,
        temperature=0.3,
    )

    last_exc: Exception | None = None
    for idx, model_name in enumerate(candidate_models):
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=full_contents,
                config=config,
            )
            answer_text = (getattr(response, "text", None) or "").strip()
            if not answer_text:
                raise AIError(502, "Trợ lý AI không trả về nội dung. Vui lòng thử diễn đạt lại câu hỏi.")
            return answer_text, model_name
        except AIError:
            raise
        except Exception as exc:
            last_exc = exc
            can_fallback = idx < len(candidate_models) - 1
            if can_fallback and (_is_model_not_found(exc) or _is_transient_upstream_failure(exc)):
                continue
            raise _classify_gemini_error(exc) from exc

    assert last_exc is not None
    raise _classify_gemini_error(last_exc) from last_exc
