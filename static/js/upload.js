const IGNORE_DIRS = new Set([
  "node_modules",
  ".git",
  "target",
  "build",
  "dist",
  "__pycache__",
  ".venv",
]);

const ARCHIVE_RE = /\.(zip|rar|7z)$/i;
const SMART_FILTER_STORAGE_KEY = "codeshare_smart_filter_v1";

function readSmartFilterPref() {
  try {
    const raw = localStorage.getItem(SMART_FILTER_STORAGE_KEY);
    if (raw === null) return true;
    return raw !== "false";
  } catch {
    return true;
  }
}

export function syncSmartFilterCheckbox() {
  const smartFilterToggle = document.getElementById("smart-filter-toggle");
  if (smartFilterToggle) {
    smartFilterToggle.checked = readSmartFilterPref();
  }
}

function writeSmartFilterPref(enabled) {
  try {
    localStorage.setItem(SMART_FILTER_STORAGE_KEY, enabled ? "true" : "false");
  } catch {
    // Ignore storage quota / privacy mode errors
  }
}

export function formatBytes(bytes) {
  const n = Number(bytes) || 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(2)} KB`;
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(2)} MB`;
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

export function isIgnoredPath(relPath) {
  const parts = String(relPath || "")
    .replace(/\\/g, "/")
    .split("/")
    .filter(Boolean);
  if (parts.length <= 1) return false;
  return parts.slice(0, -1).some((seg) => IGNORE_DIRS.has(seg));
}

function readAllEntries(dirReader) {
  return new Promise((resolve, reject) => {
    const all = [];
    const readBatch = () => {
      dirReader.readEntries(
        (batch) => {
          if (!batch || batch.length === 0) {
            resolve(all);
            return;
          }
          all.push(...batch);
          readBatch();
        },
        (err) => reject(err)
      );
    };
    readBatch();
  });
}

function getFileFromEntry(fileEntry) {
  return new Promise((resolve, reject) => {
    fileEntry.file(resolve, reject);
  });
}

async function collectEntryFiles(entry, prefix, smartFilter, out) {
  if (entry.isFile) {
    const file = await getFileFromEntry(entry);
    const relPath = prefix ? `${prefix}/${entry.name}` : entry.name;
    if (!smartFilter || !isIgnoredPath(relPath)) {
      out.push({ file, relPath });
    }
    return;
  }

  if (entry.isDirectory) {
    if (smartFilter && IGNORE_DIRS.has(entry.name)) {
      return;
    }
    const nextPrefix = prefix ? `${prefix}/${entry.name}` : entry.name;
    const reader = entry.createReader();
    const entries = await readAllEntries(reader);
    for (const child of entries) {
      await collectEntryFiles(child, nextPrefix, smartFilter, out);
    }
  }
}

export function initUpload({ getIdentity, getWorkspaceContext, onUploadSuccess }) {
  const dropzone = document.getElementById("dropzone");
  const btnFiles = document.getElementById("btn-upload-files");
  const btnArchive = document.getElementById("btn-upload-archive");
  const btnFolder = document.getElementById("btn-upload-folder");
  const inputFiles = document.getElementById("input-files");
  const inputArchive = document.getElementById("input-archive");
  const inputFolder = document.getElementById("input-folder");
  const smartFilterToggle = document.getElementById("smart-filter-toggle");
  const progressWrap = document.getElementById("upload-progress-wrap");
  const progressBar = document.getElementById("upload-progress-bar");
  const progressText = document.getElementById("upload-progress-text");
  const uploadStatus = document.getElementById("upload-status");

  if (smartFilterToggle) {
    smartFilterToggle.checked = readSmartFilterPref();
    smartFilterToggle.addEventListener("change", () => {
      writeSmartFilterPref(Boolean(smartFilterToggle.checked));
    });
    window.addEventListener("storage", (event) => {
      if (event.key === SMART_FILTER_STORAGE_KEY) {
        smartFilterToggle.checked = readSmartFilterPref();
      }
    });
  }

  let activeUpload = false;

  function setStatus(message, tone = "") {
    uploadStatus.textContent = message || "";
    uploadStatus.className = "upload-status";
    if (tone === "error") uploadStatus.classList.add("is-error");
    if (tone === "success") uploadStatus.classList.add("is-success");
  }

  function setProgress(visible, percent = 0, label = "") {
    if (!visible) {
      progressWrap.classList.add("hidden");
      progressBar.style.width = "0%";
      progressText.textContent = "0%";
      return;
    }
    progressWrap.classList.remove("hidden");
    progressBar.style.width = `${Math.max(0, Math.min(100, percent))}%`;
    progressText.textContent = label || `${percent}%`;
  }

  function sendUpload({ mode, entries, projectName }) {
    if (activeUpload) {
      setStatus("Đang tải lên một mục khác, vui lòng chờ...", "error");
      return;
    }
    const { member_id } = getIdentity();
    if (!member_id) {
      setStatus("Chưa có mã thành viên để tải lên.", "error");
      return;
    }
    if (!entries || entries.length === 0) {
      setStatus("Không có file hợp lệ để tải lên.", "error");
      return;
    }

    const wsCtx =
      typeof getWorkspaceContext === "function"
        ? getWorkspaceContext()
        : { workspaceId: "public", accessToken: "" };
    const smartFilter = Boolean(smartFilterToggle.checked);
    const formData = new FormData();
    formData.append("uploader_id", member_id);
    formData.append("upload_mode", mode);
    formData.append("workspace_id", wsCtx.workspaceId || "public");
    formData.append("smart_filter", smartFilter ? "true" : "false");

    if (projectName) {
      formData.append("project_name", projectName);
    }

    if (mode === "folder") {
      const relPaths = entries.map((item) => item.relPath);
      formData.append("relative_paths", JSON.stringify(relPaths));
    }

    let totalKnownBytes = 0;
    for (const item of entries) {
      totalKnownBytes += item.file.size || 0;
      formData.append("files", item.file, item.file.name || "file");
    }

    const displayLabel =
      projectName ||
      (entries.length === 1 ? entries[0].file.name : `${entries.length} files`);

    activeUpload = true;
    setStatus("");
    setProgress(true, 0, `0% (0 B / ${formatBytes(totalKnownBytes)}) — ${displayLabel}`);

    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/api/items/upload", true);
    if (wsCtx.accessToken) {
      xhr.setRequestHeader("X-Workspace-Token", wsCtx.accessToken);
    }

    xhr.upload.onprogress = (event) => {
      const total = event.lengthComputable && event.total > 0 ? event.total : totalKnownBytes;
      const loaded = event.loaded || 0;
      const pct = total > 0 ? Math.min(100, Math.round((loaded / total) * 100)) : 0;
      setProgress(
        true,
        pct,
        `${pct}% (${formatBytes(loaded)} / ${formatBytes(total)}) — ${displayLabel}`
      );
    };

    xhr.onload = () => {
      activeUpload = false;
      if (xhr.status >= 200 && xhr.status < 300) {
        let data = {};
        try {
          data = JSON.parse(xhr.responseText || "{}");
        } catch {
          data = {};
        }
        setProgress(true, 100, `100% — Hoàn tất ${displayLabel}`);
        setStatus(`Đã tải lên ${displayLabel}`, "success");
        if (onUploadSuccess && Array.isArray(data.items)) {
          onUploadSuccess(data.items);
        }
        setTimeout(() => {
          if (!activeUpload) setProgress(false);
        }, 1200);
      } else {
        let detail = `Lỗi tải lên (${xhr.status})`;
        try {
          const errJson = JSON.parse(xhr.responseText || "{}");
          if (errJson.detail) detail = String(errJson.detail);
        } catch {
          // Keep default status detail
        }
        setProgress(false);
        setStatus(detail, "error");
      }
    };

    xhr.onerror = () => {
      activeUpload = false;
      setProgress(false);
      setStatus("Lỗi kết nối mạng khi tải lên.", "error");
    };

    xhr.send(formData);
  }

  function handleLooseFiles(fileList) {
    const files = Array.from(fileList || []);
    if (files.length === 0) return;
    const entries = files.map((file) => ({ file, relPath: file.name }));
    sendUpload({ mode: "file", entries });
  }

  function handleArchiveFile(fileList) {
    const files = Array.from(fileList || []);
    if (files.length === 0) return;
    if (files.length > 1) {
      setStatus("Chế độ File nén chỉ nhận 1 file .zip, .rar hoặc .7z mỗi lần.", "error");
      return;
    }
    const file = files[0];
    if (!ARCHIVE_RE.test(file.name)) {
      setStatus("Định dạng không hỗ trợ. Chỉ chấp nhận .zip, .rar hoặc .7z.", "error");
      return;
    }
    sendUpload({ mode: "archive", entries: [{ file, relPath: file.name }] });
  }

  function handleFolderFiles(fileList) {
    const files = Array.from(fileList || []);
    if (files.length === 0) return;
    const smartFilter = Boolean(smartFilterToggle.checked);

    let derivedProject = "";
    const entries = [];
    for (const file of files) {
      const rawRel = (file.webkitRelativePath || file.name || "").replace(/\\/g, "/").replace(/^\/+/, "");
      if (!rawRel) continue;
      if (!derivedProject && rawRel.includes("/")) {
        derivedProject = rawRel.split("/")[0];
      }
      if (smartFilter && isIgnoredPath(rawRel)) {
        continue;
      }
      entries.push({ file, relPath: rawRel });
    }

    if (entries.length === 0) {
      setStatus("Không còn file hợp lệ nào sau khi áp dụng bộ lọc thông minh.", "error");
      return;
    }

    sendUpload({
      mode: "folder",
      entries,
      projectName: derivedProject || "folder",
    });
  }

  btnFiles.addEventListener("click", () => inputFiles.click());
  btnArchive.addEventListener("click", () => inputArchive.click());
  btnFolder.addEventListener("click", () => inputFolder.click());

  inputFiles.addEventListener("change", () => {
    handleLooseFiles(inputFiles.files);
    inputFiles.value = "";
  });

  inputArchive.addEventListener("change", () => {
    handleArchiveFile(inputArchive.files);
    inputArchive.value = "";
  });

  inputFolder.addEventListener("change", () => {
    handleFolderFiles(inputFolder.files);
    inputFolder.value = "";
  });

  dropzone.addEventListener("dragover", (event) => {
    event.preventDefault();
    dropzone.classList.add("is-dragover");
  });

  dropzone.addEventListener("dragleave", (event) => {
    if (!dropzone.contains(event.relatedTarget)) {
      dropzone.classList.remove("is-dragover");
    }
  });

  dropzone.addEventListener("drop", async (event) => {
    event.preventDefault();
    dropzone.classList.remove("is-dragover");

    const dt = event.dataTransfer;
    if (!dt) return;

    const smartFilter = Boolean(smartFilterToggle.checked);
    const items = dt.items ? Array.from(dt.items) : [];
    const entriesList = items
      .map((item) => (typeof item.webkitGetAsEntry === "function" ? item.webkitGetAsEntry() : null))
      .filter(Boolean);

    if (entriesList.length > 0) {
      const hasDirectory = entriesList.some((entry) => entry.isDirectory);
      if (hasDirectory) {
        const collected = [];
        try {
          for (const entry of entriesList) {
            await collectEntryFiles(entry, "", smartFilter, collected);
          }
        } catch {
          setStatus("Không thể đọc cấu trúc thư mục kéo thả.", "error");
          return;
        }
        if (collected.length === 0) {
          setStatus("Không còn file hợp lệ nào sau khi áp dụng bộ lọc thông minh.", "error");
          return;
        }
        const firstDir = entriesList.find((e) => e.isDirectory);
        sendUpload({
          mode: "folder",
          entries: collected,
          projectName: firstDir ? firstDir.name : "folder",
        });
        return;
      }

      if (entriesList.length === 1 && entriesList[0].isFile && ARCHIVE_RE.test(entriesList[0].name)) {
        const file = await getFileFromEntry(entriesList[0]);
        sendUpload({ mode: "archive", entries: [{ file, relPath: file.name }] });
        return;
      }
    }

    const droppedFiles = Array.from(dt.files || []);
    if (droppedFiles.length === 0) return;
    if (droppedFiles.length === 1 && ARCHIVE_RE.test(droppedFiles[0].name)) {
      handleArchiveFile(droppedFiles);
    } else {
      handleLooseFiles(droppedFiles);
    }
  });
}
