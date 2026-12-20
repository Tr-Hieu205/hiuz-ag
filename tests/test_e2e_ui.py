from __future__ import annotations

import io
import zipfile
from pathlib import Path

from playwright.sync_api import ConsoleMessage, Page, Response, sync_playwright

from tests.conftest import build_zip_bytes


def _attach_error_collectors(
    page: Page,
    console_errors: list[str],
    page_errors: list[str],
    http_5xx: list[str],
    external_requests: list[str],
    base_url: str,
) -> None:
    def on_console(msg: ConsoleMessage) -> None:
        if msg.type == "error":
            console_errors.append(msg.text)

    def on_page_error(exc: Exception) -> None:
        page_errors.append(str(exc))

    def on_response(resp: Response) -> None:
        if resp.status >= 500:
            http_5xx.append(f"{resp.status} {resp.url}")

    def on_request(req) -> None:
        url = req.url
        if not (url.startswith(base_url) or url.startswith("data:") or url.startswith("blob:")):
            external_requests.append(url)

    page.on("console", on_console)
    page.on("pageerror", on_page_error)
    page.on("response", on_response)
    page.on("request", on_request)


def test_e2e_multi_client_chat_uploads_preview_download_cleanup_delete(
    live_server: str,
    tmp_path: Path,
) -> None:
    console_errors: list[str] = []
    page_errors: list[str] = []
    http_5xx: list[str] = []
    external_requests: list[str] = []

    fixtures_dir = tmp_path / "e2e_fixtures"
    fixtures_dir.mkdir(parents=True, exist_ok=True)

    loose_py = fixtures_dir / "greet.py"
    loose_py.write_text("def hello():\n    return 'world'\n", encoding="utf-8")

    zip_path = fixtures_dir / "demo_project.zip"
    zip_path.write_bytes(
        build_zip_bytes(
            {
                "src/Main.java": "public class Main {\n  public static void main(String[] args) {}\n}\n",
                "src/app.py": "def compute(x):\n    return x * 2\n",
                "node_modules/ignored/index.js": "console.log('skip me');\n",
            }
        )
    )

    zip_unfiltered_path = fixtures_dir / "unfiltered_project.zip"
    zip_unfiltered_path.write_bytes(
        build_zip_bytes(
            {
                "src/keep.py": "KEEP = 1\n",
                "node_modules/kept/index.js": "export const kept = true;\n",
            }
        )
    )

    raw_7z_bytes = b"7z\xbc\xaf\x27\x1c\x00\x04test-payload-bytes"
    raw_7z_path = fixtures_dir / "bundle.7z"
    raw_7z_path.write_bytes(raw_7z_bytes)

    folder_root = fixtures_dir / "MyFolderProj"
    (folder_root / "nested").mkdir(parents=True)
    (folder_root / "node_modules" / "dep").mkdir(parents=True)
    (folder_root / "README.md").write_text("# MyFolderProj\n", encoding="utf-8")
    (folder_root / "nested" / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (folder_root / "node_modules" / "dep" / "skip.js").write_text("ignored\n", encoding="utf-8")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            ctx1 = browser.new_context(
                viewport={"width": 1440, "height": 900},
                accept_downloads=True,
                permissions=["clipboard-read", "clipboard-write"],
            )
            ctx2 = browser.new_context(
                viewport={"width": 1440, "height": 900},
                accept_downloads=True,
                permissions=["clipboard-read", "clipboard-write"],
            )

            page1 = ctx1.new_page()
            page2 = ctx2.new_page()
            _attach_error_collectors(page1, console_errors, page_errors, http_5xx, external_requests, live_server)
            _attach_error_collectors(page2, console_errors, page_errors, http_5xx, external_requests, live_server)

            # Open Context 1 -> 001
            page1.goto(live_server, wait_until="networkidle")
            page1.locator("#member-badge").wait_for(state="visible")
            page1.wait_for_function(
                "() => document.getElementById('member-badge')?.textContent?.trim() === '001'"
            )

            # Open Context 2 -> 002
            page2.goto(live_server, wait_until="networkidle")
            page2.wait_for_function(
                "() => document.getElementById('member-badge')?.textContent?.trim() === '002'"
            )

            # Both 001 and 002 show in #online-members on both pages
            for pg in (page1, page2):
                pg.wait_for_function(
                    """() => {
                        const txt = document.getElementById('online-members')?.textContent || '';
                        return txt.includes('001') && txt.includes('002');
                    }"""
                )
                no_overflow = pg.evaluate(
                    "() => document.documentElement.scrollWidth <= window.innerWidth"
                )
                assert no_overflow is True

            # Reload (F5) Context 1 -> remains 001
            page1.reload(wait_until="networkidle")
            page1.wait_for_function(
                "() => document.getElementById('member-badge')?.textContent?.trim() === '001'"
            )
            page1.wait_for_function(
                "() => document.getElementById('ws-status')?.classList.contains('ws-connected')"
            )
            page2.wait_for_function(
                """() => {
                    const txt = document.getElementById('online-members')?.textContent || '';
                    return txt.includes('001') && txt.includes('002');
                }"""
            )

            # Send text message from 001
            page1.locator("#chat-input").fill("Xin chào 002 từ Playwright!")
            page1.locator("#chat-send-btn").click()

            page2.locator("#chat-messages", has_text="[001]:").wait_for()
            assert "Xin chào 002 từ Playwright!" in page2.locator("#chat-messages").inner_text()

            # Send code snippet from 001
            page1.locator("#chat-mode-snippet").click()
            page1.locator("#snippet-lang").select_option("python")
            page1.locator("#snippet-title").fill("snippet_demo.py")
            snippet_code = "def square(n):\n    return n * n"
            page1.locator("#chat-input").fill(snippet_code)
            page1.locator("#chat-send-btn").click()

            copy_btn = page2.locator("#chat-messages .snippet-card .copy-snippet-btn").last
            copy_btn.wait_for(state="visible")
            assert page2.locator("#chat-messages .snippet-card code span").count() > 0
            copy_btn.click()
            page2.wait_for_function(
                """() => {
                    const btns = document.querySelectorAll('#chat-messages .copy-snippet-btn');
                    const last = btns[btns.length - 1];
                    return last && last.dataset.copied === 'true';
                }"""
            )
            copied_clip = page2.evaluate("() => navigator.clipboard.readText()")
            assert copied_clip.replace("\r\n", "\n") == snippet_code

            # 1) Loose file upload via #input-files
            page1.locator("#input-files").set_input_files(str(loose_py))
            page2.locator("#items-list .item-card", has_text="greet.py").wait_for()
            page2.locator("#chat-messages .chat-msg-system", has_text="greet.py").wait_for()

            loose_card = page2.locator("#items-list .item-card", has_text="greet.py")
            loose_card_text = loose_card.inner_text()
            assert "ID: 001" in loose_card_text
            assert "B" in loose_card_text or "KB" in loose_card_text

            # Single-file download works
            with page2.expect_download() as dl_info_single:
                loose_card.locator(".btn-download-item").click()
            dl_single = dl_info_single.value
            single_dl_path = tmp_path / "dl_greet.py"
            dl_single.save_as(str(single_dl_path))
            assert single_dl_path.read_bytes() == loose_py.read_bytes()

            # 2) .zip upload with smart filter ON -> tree expansion & syntax-highlighted preview
            assert page1.locator("#smart-filter-toggle").is_checked() is True
            page1.locator("#input-archive").set_input_files(str(zip_path))
            zip_card = page1.locator("#items-list .item-card", has_text="demo_project.zip")
            zip_card.wait_for()
            page2.locator("#items-list .item-card", has_text="demo_project.zip").wait_for()

            zip_card.locator(".btn-open-item").click()
            page1.locator("#file-tree .tree-dir", has_text="src").wait_for()
            assert page1.locator("#file-tree .tree-dir", has_text="node_modules").count() == 0

            page1.locator("#file-tree .tree-file", has_text="Main.java").click()
            page1.locator("#code-preview .preview-filename", has_text="Main.java").wait_for()
            page1.locator("#code-preview .code-table").wait_for()
            assert "public class Main" in page1.locator("#code-preview").inner_text()
            assert page1.locator("#code-preview .code-table span").count() > 0

            # Toggle #smart-filter-toggle OFF and upload unfiltered_project.zip
            page1.locator("#smart-filter-toggle").uncheck()
            assert page1.locator("#smart-filter-toggle").is_checked() is False
            page1.locator("#input-archive").set_input_files(str(zip_unfiltered_path))
            unfiltered_card = page1.locator("#items-list .item-card", has_text="unfiltered_project.zip")
            unfiltered_card.wait_for()
            unfiltered_card.locator(".btn-open-item").click()
            page1.locator("#file-tree .tree-dir", has_text="node_modules").wait_for()
            page1.locator("#smart-filter-toggle").check()

            # 3) .7z raw upload
            page1.locator("#input-archive").set_input_files(str(raw_7z_path))
            raw_card = page2.locator("#items-list .item-card", has_text="bundle.7z")
            raw_card.wait_for()
            assert "7Z" in raw_card.inner_text()
            with page2.expect_download() as dl_info_7z:
                raw_card.locator(".btn-download-item").click()
            dl_7z_path = tmp_path / "dl_bundle.7z"
            dl_info_7z.value.save_as(str(dl_7z_path))
            assert dl_7z_path.read_bytes() == raw_7z_bytes

            # 4) Folder upload via #input-folder
            page1.locator("#input-folder").set_input_files(str(folder_root))
            folder_card = page2.locator("#items-list .item-card", has_text="MyFolderProj")
            folder_card.wait_for()
            page2.locator("#chat-messages .chat-msg-system", has_text="MyFolderProj").wait_for()

            # 1-click .zip folder download
            with page2.expect_download() as dl_info_folder:
                folder_card.locator(".btn-download-item").click()
            dl_zip_path = tmp_path / "dl_folder.zip"
            dl_info_folder.value.save_as(str(dl_zip_path))
            with zipfile.ZipFile(dl_zip_path, "r") as zf:
                names = set(zf.namelist())
                assert "MyFolderProj/README.md" in names
                assert "MyFolderProj/nested/calc.py" in names
                assert not any("node_modules" in n for n in names)

            # 5) Cleanup toggle syncs via WebSocket
            assert page1.locator("#cleanup-badge").inner_text().strip() == "24h ON"
            page1.locator("label.cleanup-control").click()
            page2.wait_for_function(
                "() => document.getElementById('cleanup-badge')?.textContent?.trim() === '24h OFF'"
            )
            assert page2.locator("#cleanup-toggle").is_checked() is False
            page1.locator("label.cleanup-control").click()
            page2.wait_for_function(
                "() => document.getElementById('cleanup-badge')?.textContent?.trim() === '24h ON'"
            )

            # 6) Delete item by 002 requires 2-step arm ("Xóa" -> "Chắc chắn?") and removes item on both clients
            del_btn = folder_card.locator(".btn-delete-item")
            del_btn.click()
            assert "Chắc chắn?" in del_btn.inner_text()
            del_btn.click()
            page2.wait_for_function(
                "() => !document.getElementById('items-list')?.textContent?.includes('MyFolderProj')"
            )
            page1.wait_for_function(
                "() => !document.getElementById('items-list')?.textContent?.includes('MyFolderProj')"
            )

            # Final horizontal overflow re-check after content populated
            for pg in (page1, page2):
                assert pg.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth") is True

            assert console_errors == [], f"Console errors observed: {console_errors}"
            assert page_errors == [], f"Page errors observed: {page_errors}"
            assert http_5xx == [], f"HTTP 5xx observed: {http_5xx}"
            assert external_requests == [], f"Unexpected external requests: {external_requests}"
        finally:
            browser.close()
