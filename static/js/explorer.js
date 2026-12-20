import { detectLanguageFromPath, highlightLines } from "./highlighter.js";
import { formatBytes } from "./upload.js";

export async function copyTextWithFeedback(text, button, defaultLabel = "Copy") {
  let ok = false;
  try {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      await navigator.clipboard.writeText(text);
      ok = true;
    }
  } catch {
    ok = false;
  }

  if (!ok) {
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.left = "-9999px";
      document.body.appendChild(ta);
      ta.select();
      ok = document.execCommand("copy");
      document.body.removeChild(ta);
    } catch {
      ok = false;
    }
  }

  if (button) {
    button.textContent = ok ? "Đã copy" : "Copy lỗi";
    button.dataset.copied = ok ? "true" : "false";
    setTimeout(() => {
      button.textContent = defaultLabel;
      delete button.dataset.copied;
    }, 1500);
  }
  return ok;
}

function formatTimestamp(isoString) {
  if (!isoString) return "";
  const date = new Date(isoString);
  if (Number.isNaN(date.getTime())) return String(isoString);
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())} ${pad(date.getDate())}/${pad(date.getMonth() + 1)}`;
}

function itemTypeLabel(itemType, originalExt) {
  switch (itemType) {
    case "zip_project":
      return "ZIP";
    case "raw_archive":
      return (originalExt || "ARCHIVE").replace(/^\./, "").toUpperCase();
    case "folder":
      return "FOLDER";
    default:
      return "FILE";
  }
}

function parseDownloadFilename(contentDisposition, fallbackName) {
  if (contentDisposition) {
    const utf8Match = /filename\*=UTF-8''([^;\s]+)/i.exec(contentDisposition);
    if (utf8Match && utf8Match[1]) {
      try {
        return decodeURIComponent(utf8Match[1]);
      } catch {
        // Fallback below
      }
    }
    const asciiMatch = /filename="([^"]+)"/i.exec(contentDisposition);
    if (asciiMatch && asciiMatch[1]) {
      return asciiMatch[1];
    }
  }
  return fallbackName || "download";
}

export function createExplorer({ getWorkspaceContext, onAccessDenied } = {}) {
  const itemsListEl = document.getElementById("items-list");
  const itemsCountEl = document.getElementById("items-count");
  const fileTreeEl = document.getElementById("file-tree");
  const treeActiveNameEl = document.getElementById("tree-active-name");
  const codePreviewEl = document.getElementById("code-preview");
  const btnRefresh = document.getElementById("btn-refresh-items");

  let items = [];
  let activeItemId = null;
  let activeFilePath = null;

  function currentCtx() {
    if (typeof getWorkspaceContext === "function") {
      return getWorkspaceContext();
    }
    return { workspaceId: "public", accessToken: "" };
  }

  function authHeaders() {
    const { accessToken } = currentCtx();
    return accessToken ? { "X-Workspace-Token": accessToken } : {};
  }

  function attachAuthorizedDownload(anchorEl, url, fallbackName) {
    anchorEl.addEventListener("click", async (event) => {
      const { accessToken } = currentCtx();
      if (!accessToken) {
        return; // Public workspace uses native direct browser download
      }
      event.preventDefault();
      try {
        const res = await fetch(url, { headers: { "X-Workspace-Token": accessToken } });
        if (res.status === 403 && typeof onAccessDenied === "function") {
          onAccessDenied(currentCtx().workspaceId);
          return;
        }
        if (!res.ok) return;
        const blob = await res.blob();
        const filename = parseDownloadFilename(res.headers.get("content-disposition"), fallbackName);
        const blobUrl = URL.createObjectURL(blob);
        const tempLink = document.createElement("a");
        tempLink.href = blobUrl;
        tempLink.download = filename;
        document.body.appendChild(tempLink);
        tempLink.click();
        tempLink.remove();
        setTimeout(() => URL.revokeObjectURL(blobUrl), 10000);
      } catch {
        // Ignore transient download failure
      }
    });
  }

  function renderEmptyPreview(message) {
    codePreviewEl.innerHTML = "";
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = message;
    codePreviewEl.appendChild(empty);
  }

  function renderEmptyTree(message) {
    fileTreeEl.innerHTML = "";
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = message;
    fileTreeEl.appendChild(empty);
  }

  function renderItems() {
    itemsCountEl.textContent = `${items.length} mục`;
    itemsListEl.innerHTML = "";

    if (items.length === 0) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent = "Chưa có file hoặc dự án nào được tải lên.";
      itemsListEl.appendChild(empty);
      return;
    }

    for (const item of items) {
      const card = document.createElement("div");
      card.className = "item-card";
      card.dataset.itemId = item.id;
      if (item.id === activeItemId) {
        card.classList.add("is-active");
      }
      if (item.item_type !== "raw_archive") {
        card.draggable = true;
        card.addEventListener("dragstart", (event) => {
          if (!event.dataTransfer) return;
          const isDir = item.item_type === "folder" || item.item_type === "zip_project";
          const payload = {
            ref: item.id,
            label: isDir ? `${item.name}/` : item.name,
            kind: isDir ? "dir" : "file",
            item_id: item.id,
            rel_path: "",
          };
          event.dataTransfer.setData("application/x-codeshare-context", JSON.stringify(payload));
          event.dataTransfer.setData("text/plain", payload.label);
          event.dataTransfer.effectAllowed = "copy";
        });
      }

      const info = document.createElement("div");
      info.className = "item-info";

      const titleRow = document.createElement("div");
      titleRow.className = "item-title-row";

      const nameEl = document.createElement("span");
      nameEl.className = "item-name";
      nameEl.textContent = item.name;
      nameEl.title = item.name;

      const badge = document.createElement("span");
      badge.className = "type-badge";
      badge.textContent = itemTypeLabel(item.item_type, item.original_ext);

      titleRow.append(nameEl, badge);

      const meta = document.createElement("div");
      meta.className = "item-meta";

      const sizeSpan = document.createElement("span");
      sizeSpan.textContent = item.size_display || formatBytes(item.size_bytes);

      const countSpan = document.createElement("span");
      countSpan.textContent = `${item.file_count} file`;

      const uploaderSpan = document.createElement("span");
      uploaderSpan.textContent = `ID: ${item.uploader_id}`;

      const timeSpan = document.createElement("span");
      timeSpan.textContent = formatTimestamp(item.created_at);

      meta.append(sizeSpan, countSpan, uploaderSpan, timeSpan);
      info.append(titleRow, meta);

      const actions = document.createElement("div");
      actions.className = "item-actions";

      const openBtn = document.createElement("button");
      openBtn.type = "button";
      openBtn.className = "btn btn-secondary btn-sm btn-open-item";
      openBtn.textContent = "Mở";
      openBtn.addEventListener("click", () => openItem(item.id));

      const downloadLink = document.createElement("a");
      downloadLink.className = "btn btn-secondary btn-sm btn-download-item";
      const isBundle = item.item_type === "folder" || item.item_type === "zip_project";
      const downloadUrl = isBundle
        ? `/api/items/${encodeURIComponent(item.id)}/download?format=zip`
        : `/api/items/${encodeURIComponent(item.id)}/download`;
      downloadLink.href = downloadUrl;
      downloadLink.textContent = isBundle ? "Tải .zip" : "Tải xuống";
      attachAuthorizedDownload(
        downloadLink,
        downloadUrl,
        isBundle && !item.name.toLowerCase().endsWith(".zip") ? `${item.name}.zip` : item.name
      );

      const deleteBtn = document.createElement("button");
      deleteBtn.type = "button";
      deleteBtn.className = "btn btn-danger-ghost btn-sm btn-delete-item";
      deleteBtn.textContent = "Xóa";
      let armTimer = null;
      deleteBtn.addEventListener("click", () => {
        if (!deleteBtn.classList.contains("is-armed")) {
          deleteBtn.classList.add("is-armed");
          deleteBtn.textContent = "Chắc chắn?";
          if (armTimer) clearTimeout(armTimer);
          armTimer = setTimeout(() => {
            deleteBtn.classList.remove("is-armed");
            deleteBtn.textContent = "Xóa";
            armTimer = null;
          }, 4000);
          return;
        }
        if (armTimer) {
          clearTimeout(armTimer);
          armTimer = null;
        }
        deleteBtn.disabled = true;
        deleteItem(item.id);
      });

      actions.append(openBtn, downloadLink, deleteBtn);
      card.append(info, actions);
      itemsListEl.appendChild(card);
    }
  }

  function findFirstTextFile(nodes) {
    for (const node of nodes || []) {
      if (node.type === "file" && !node.is_binary) {
        return node;
      }
      if (node.type === "dir" && node.children) {
        const found = findFirstTextFile(node.children);
        if (found) return found;
      }
    }
    return null;
  }

  function findFirstAnyFile(nodes) {
    for (const node of nodes || []) {
      if (node.type === "file") return node;
      if (node.type === "dir" && node.children) {
        const found = findFirstAnyFile(node.children);
        if (found) return found;
      }
    }
    return null;
  }

  function buildTreeNodes(nodes, depth, itemId, itemName = "") {
    const fragment = document.createDocumentFragment();
    for (const node of nodes || []) {
      if (node.type === "dir") {
        const wrapper = document.createElement("div");
        wrapper.className = "tree-dir-group";

        const row = document.createElement("button");
        row.type = "button";
        row.className = "tree-node-row tree-dir";
        row.style.paddingLeft = `${6 + depth * 14}px`;
        row.draggable = true;
        row.addEventListener("dragstart", (event) => {
          if (!event.dataTransfer) return;
          const dirRefPath = `${node.path.replace(/\/+$/, "")}/`;
          const payload = {
            ref: `${itemId}::${dirRefPath}`,
            label: itemName ? `${itemName}/${dirRefPath}` : dirRefPath,
            kind: "dir",
            item_id: itemId,
            rel_path: dirRefPath,
          };
          event.dataTransfer.setData("application/x-codeshare-context", JSON.stringify(payload));
          event.dataTransfer.setData("text/plain", payload.label);
          event.dataTransfer.effectAllowed = "copy";
        });

        const caret = document.createElement("span");
        caret.className = "tree-caret";
        caret.textContent = "▾";

        const icon = document.createElement("span");
        icon.className = "tree-icon";
        icon.textContent = "DIR";

        const label = document.createElement("span");
        label.className = "tree-label";
        label.textContent = node.name;
        label.title = node.path;

        row.append(caret, icon, label);

        const childrenWrap = document.createElement("div");
        childrenWrap.className = "tree-children";
        childrenWrap.appendChild(buildTreeNodes(node.children, depth + 1, itemId, itemName));

        row.addEventListener("click", () => {
          const collapsed = childrenWrap.classList.toggle("is-collapsed");
          caret.textContent = collapsed ? "▸" : "▾";
        });

        wrapper.append(row, childrenWrap);
        fragment.appendChild(wrapper);
      } else {
        const row = document.createElement("button");
        row.type = "button";
        row.className = "tree-node-row tree-file";
        row.dataset.path = node.path;
        row.style.paddingLeft = `${6 + depth * 14}px`;
        if (activeItemId === itemId && activeFilePath === node.path) {
          row.classList.add("is-selected");
        }
        if (!node.is_binary) {
          row.draggable = true;
          row.addEventListener("dragstart", (event) => {
            if (!event.dataTransfer) return;
            const payload = {
              ref: `${itemId}::${node.path}`,
              label: itemName ? `${itemName}/${node.path}` : node.path,
              kind: "file",
              item_id: itemId,
              rel_path: node.path,
            };
            event.dataTransfer.setData("application/x-codeshare-context", JSON.stringify(payload));
            event.dataTransfer.setData("text/plain", payload.label);
            event.dataTransfer.effectAllowed = "copy";
          });
        }

        const caret = document.createElement("span");
        caret.className = "tree-caret";
        caret.textContent = "";

        const icon = document.createElement("span");
        icon.className = "tree-icon";
        icon.textContent = node.is_binary ? "BIN" : "•";

        const label = document.createElement("span");
        label.className = "tree-label";
        label.textContent = node.name;
        label.title = node.path;

        const size = document.createElement("span");
        size.className = "tree-size";
        size.textContent = node.size_display || formatBytes(node.size_bytes);

        row.append(caret, icon, label, size);
        row.addEventListener("click", () => previewFile(itemId, node.path));
        fragment.appendChild(row);
      }
    }
    return fragment;
  }

  async function openItem(itemId) {
    activeItemId = itemId;
    activeFilePath = null;
    renderItems();
    renderEmptyTree("Đang tải cây thư mục...");
    renderEmptyPreview("Đang tải nội dung...");

    try {
      const res = await fetch(`/api/items/${encodeURIComponent(itemId)}/tree`, {
        headers: authHeaders(),
      });
      if (res.status === 403 && typeof onAccessDenied === "function") {
        onAccessDenied(currentCtx().workspaceId);
        return;
      }
      if (!res.ok) {
        renderEmptyTree(`Không thể tải cây thư mục (${res.status}).`);
        renderEmptyPreview("Không thể mở mục này.");
        return;
      }
      const data = await res.json();
      const item = data.item;
      treeActiveNameEl.textContent = item ? item.name : itemId;

      fileTreeEl.innerHTML = "";
      if (!data.tree || data.tree.length === 0) {
        renderEmptyTree("Thư mục trống.");
        renderEmptyPreview("Không có file để xem trước.");
        return;
      }

      fileTreeEl.appendChild(buildTreeNodes(data.tree, 0, itemId, item ? item.name : ""));

      const firstFile = findFirstTextFile(data.tree) || findFirstAnyFile(data.tree);
      if (firstFile) {
        await previewFile(itemId, firstFile.path);
      } else {
        renderEmptyPreview("Chọn một file trong cây thư mục để xem trước.");
      }
    } catch {
      renderEmptyTree("Lỗi kết nối khi tải cây thư mục.");
      renderEmptyPreview("Lỗi kết nối khi xem trước.");
    }
  }

  async function previewFile(itemId, relPath) {
    activeItemId = itemId;
    activeFilePath = relPath;

    for (const row of fileTreeEl.querySelectorAll(".tree-file")) {
      row.classList.toggle("is-selected", row.dataset.path === relPath);
    }

    try {
      const url = `/api/items/${encodeURIComponent(itemId)}/preview?path=${encodeURIComponent(relPath)}`;
      const res = await fetch(url, { headers: authHeaders() });
      if (res.status === 403 && typeof onAccessDenied === "function") {
        onAccessDenied(currentCtx().workspaceId);
        return;
      }
      if (!res.ok) {
        renderEmptyPreview(`Không thể xem trước file (${res.status}).`);
        return;
      }
      const data = await res.json();
      renderPreviewContent(itemId, data);
    } catch {
      renderEmptyPreview("Lỗi kết nối khi tải nội dung file.");
    }
  }

  function renderPreviewContent(itemId, data) {
    codePreviewEl.innerHTML = "";

    const toolbar = document.createElement("div");
    toolbar.className = "preview-toolbar";

    const meta = document.createElement("div");
    meta.className = "preview-file-meta";

    const nameEl = document.createElement("span");
    nameEl.className = "preview-filename";
    nameEl.textContent = data.path || data.name || "";
    nameEl.title = data.path || data.name || "";

    const lang = data.language || detectLanguageFromPath(data.path || data.name);
    const langBadge = document.createElement("span");
    langBadge.className = "type-badge";
    langBadge.textContent = lang;

    const sizeBadge = document.createElement("span");
    sizeBadge.className = "count-chip";
    sizeBadge.textContent = formatBytes(data.size_bytes);

    meta.append(nameEl, langBadge, sizeBadge);

    const actions = document.createElement("div");
    actions.className = "preview-actions";

    if (!data.is_binary) {
      const copyBtn = document.createElement("button");
      copyBtn.type = "button";
      copyBtn.className = "btn btn-secondary btn-sm btn-copy-preview";
      copyBtn.textContent = "Copy";
      copyBtn.addEventListener("click", () => copyTextWithFeedback(data.content || "", copyBtn, "Copy"));
      actions.appendChild(copyBtn);
    }

    const dlBtn = document.createElement("a");
    dlBtn.className = "btn btn-secondary btn-sm btn-download-file";
    const fileDownloadUrl = `/api/items/${encodeURIComponent(itemId)}/download?path=${encodeURIComponent(data.path)}`;
    dlBtn.href = fileDownloadUrl;
    dlBtn.textContent = "Tải file";
    attachAuthorizedDownload(dlBtn, fileDownloadUrl, data.name || "file");
    actions.appendChild(dlBtn);

    toolbar.append(meta, actions);
    codePreviewEl.appendChild(toolbar);

    if (data.is_binary) {
      renderEmptyPreview(
        `File nhị phân hoặc tệp nén nguyên bản (${data.name}) — không hỗ trợ xem trước dạng văn bản. Bấm "Tải file" để tải về.`
      );
      codePreviewEl.prepend(toolbar);
      return;
    }

    if (data.truncated) {
      const notice = document.createElement("div");
      notice.className = "preview-notice";
      notice.textContent = "File lớn hơn 512 KB, chỉ hiển thị phần đầu. Hãy tải file về để xem đầy đủ.";
      codePreviewEl.appendChild(notice);
    }

    const scroll = document.createElement("div");
    scroll.className = "code-scroll";

    const linesHtml = highlightLines(data.content || "", lang);
    const rowsHtml = linesHtml
      .map(
        (lineHtml, idx) =>
          `<tr><td class="code-line-num">${idx + 1}</td><td class="code-line-text">${lineHtml || "&nbsp;"}</td></tr>`
      )
      .join("");

    const table = document.createElement("table");
    table.className = "code-table";
    const tbody = document.createElement("tbody");
    // Safe: highlightLines escapes every character via escapeHtml before wrapping spans
    tbody.innerHTML = rowsHtml;
    table.appendChild(tbody);
    scroll.appendChild(table);
    codePreviewEl.appendChild(scroll);
  }

  async function deleteItem(itemId) {
    try {
      const res = await fetch(`/api/items/${encodeURIComponent(itemId)}`, {
        method: "DELETE",
        headers: authHeaders(),
      });
      if (res.status === 403 && typeof onAccessDenied === "function") {
        onAccessDenied(currentCtx().workspaceId);
        return;
      }
      if (res.ok || res.status === 404) {
        removeItem(itemId);
      }
    } catch {
      // Ignore network error silently or wait for next refresh
    }
  }

  function reset() {
    items = [];
    activeItemId = null;
    activeFilePath = null;
    treeActiveNameEl.textContent = "Chưa chọn dự án";
    renderItems();
    renderEmptyTree('Chọn "Mở" trên file hoặc dự án .zip/thư mục để duyệt cây thư mục.');
    renderEmptyPreview("Chọn một file mã nguồn để xem trước với tô màu cú pháp.");
  }

  async function refresh() {
    try {
      const { workspaceId } = currentCtx();
      const res = await fetch(`/api/items?workspace_id=${encodeURIComponent(workspaceId)}`, {
        headers: authHeaders(),
      });
      if (res.status === 403 && typeof onAccessDenied === "function") {
        onAccessDenied(workspaceId);
        return false;
      }
      if (!res.ok) return false;
      const data = await res.json();
      items = Array.isArray(data.items) ? data.items : [];
      if (activeItemId && !items.some((it) => it.id === activeItemId)) {
        activeItemId = null;
        activeFilePath = null;
        treeActiveNameEl.textContent = "Chưa chọn dự án";
        renderEmptyTree('Chọn "Mở" trên file hoặc dự án .zip/thư mục để duyệt cây thư mục.');
        renderEmptyPreview("Chọn một file mã nguồn để xem trước với tô màu cú pháp.");
      }
      renderItems();
      return true;
    } catch {
      return false;
    }
  }

  function addOrUpdateItem(item) {
    if (!item || !item.id) return;
    const idx = items.findIndex((it) => it.id === item.id);
    if (idx >= 0) {
      items[idx] = item;
    } else {
      items.unshift(item);
    }
    renderItems();
  }

  function removeItem(itemId) {
    items = items.filter((it) => it.id !== itemId);
    if (activeItemId === itemId) {
      activeItemId = null;
      activeFilePath = null;
      treeActiveNameEl.textContent = "Chưa chọn dự án";
      renderEmptyTree('Chọn "Mở" trên file hoặc dự án .zip/thư mục để duyệt cây thư mục.');
      renderEmptyPreview("Chọn một file mã nguồn để xem trước với tô màu cú pháp.");
    }
    renderItems();
  }

  function removeItems(deletedIds) {
    const idSet = new Set(deletedIds || []);
    if (idSet.size === 0) return;
    items = items.filter((it) => !idSet.has(it.id));
    if (activeItemId && idSet.has(activeItemId)) {
      activeItemId = null;
      activeFilePath = null;
      treeActiveNameEl.textContent = "Chưa chọn dự án";
      renderEmptyTree('Chọn "Mở" trên file hoặc dự án .zip/thư mục để duyệt cây thư mục.');
      renderEmptyPreview("Chọn một file mã nguồn để xem trước với tô màu cú pháp.");
    }
    renderItems();
  }

  btnRefresh.addEventListener("click", refresh);

  return {
    refresh,
    reset,
    addOrUpdateItem,
    removeItem,
    removeItems,
    openItem,
  };
}
