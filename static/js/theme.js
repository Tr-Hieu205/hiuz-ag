const THEME_STORAGE_KEY = "codeshare_theme_v1";

const SUN_SVG =
  '<svg class="theme-svg theme-svg-sun" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="8" cy="8" r="3.1"/><path d="M8 1.5v1.5M8 13v1.5M1.5 8H3M13 8h1.5M3.4 3.4l1.05 1.05M11.55 11.55l1.05 1.05M12.6 3.4l-1.05 1.05M4.45 11.55l-1.05 1.05"/></svg>';

const MOON_SVG =
  '<svg class="theme-svg theme-svg-moon" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M13.3 9.7A5.6 5.6 0 0 1 6.3 2.7a5.6 5.6 0 1 0 7 7Z"/></svg>';

function readStoredTheme() {
  try {
    const val = localStorage.getItem(THEME_STORAGE_KEY);
    if (val === "light" || val === "dark") return val;
  } catch {
    // Ignore storage access errors
  }
  return "dark";
}

function writeStoredTheme(theme) {
  try {
    localStorage.setItem(THEME_STORAGE_KEY, theme);
  } catch {
    // Ignore storage quota errors
  }
}

function applyThemeToDocument(theme) {
  const normalized = theme === "light" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", normalized);
  const meta = document.querySelector('meta[name="color-scheme"]');
  if (meta) {
    meta.setAttribute("content", normalized);
  }
  return normalized;
}

export function initThemeToggle() {
  const btn = document.getElementById("theme-toggle-btn");
  const iconEl = document.getElementById("theme-toggle-icon");
  const labelEl = document.getElementById("theme-toggle-label");

  let currentTheme = applyThemeToDocument(readStoredTheme());
  let fallbackTimer = null;

  function renderButton(animateIcon = false) {
    if (!btn) return;
    const isLight = currentTheme === "light";
    if (iconEl) {
      iconEl.innerHTML = isLight ? SUN_SVG : MOON_SVG;
      iconEl.classList.toggle("is-sun", isLight);
      iconEl.classList.toggle("is-moon", !isLight);
      if (animateIcon) {
        iconEl.classList.remove("is-spinning");
        void iconEl.offsetWidth;
        iconEl.classList.add("is-spinning");
      }
    }
    if (labelEl) {
      labelEl.textContent = isLight ? "Sáng" : "Tối";
    }
    btn.setAttribute("aria-pressed", isLight ? "true" : "false");
    btn.setAttribute(
      "aria-label",
      isLight
        ? "Đang ở chế độ Sáng — bấm để chuyển sang chế độ Tối"
        : "Đang ở chế độ Tối — bấm để chuyển sang chế độ Sáng"
    );
    btn.title = isLight ? "Chuyển sang chế độ Tối" : "Chuyển sang chế độ Sáng";
  }

  function runThemeTransition(nextTheme, originEvent) {
    const normalizedNext = nextTheme === "light" ? "light" : "dark";
    currentTheme = normalizedNext;
    writeStoredTheme(normalizedNext);

    const reducedMotion = window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches;
    const commitDom = () => {
      applyThemeToDocument(normalizedNext);
      renderButton(true);
    };

    if (reducedMotion || typeof document.startViewTransition !== "function") {
      document.documentElement.classList.add("theme-fading");
      commitDom();
      clearTimeout(fallbackTimer);
      fallbackTimer = setTimeout(() => {
        document.documentElement.classList.remove("theme-fading");
      }, 320);
      return;
    }

    let x = window.innerWidth / 2;
    let y = 28;
    if (btn) {
      const rect = btn.getBoundingClientRect();
      x = rect.left + rect.width / 2;
      y = rect.top + rect.height / 2;
    } else if (originEvent && typeof originEvent.clientX === "number") {
      x = originEvent.clientX;
      y = originEvent.clientY;
    }

    const endRadius = Math.hypot(
      Math.max(x, window.innerWidth - x),
      Math.max(y, window.innerHeight - y)
    );

    const root = document.documentElement;
    root.classList.add("is-theme-rippling");

    try {
      const transition = document.startViewTransition(() => {
        commitDom();
      });

      transition.ready
        .then(() => {
          root.animate(
            {
              clipPath: [
                `circle(0px at ${x}px ${y}px)`,
                `circle(${endRadius}px at ${x}px ${y}px)`,
              ],
            },
            {
              duration: 460,
              easing: "cubic-bezier(0.22, 1, 0.36, 1)",
              pseudoElement: "::view-transition-new(root)",
            }
          );
        })
        .catch(() => {
          // Ignore animation cancel on rapid clicks
        });

      transition.finished.finally(() => {
        root.classList.remove("is-theme-rippling");
      });
    } catch {
      root.classList.remove("is-theme-rippling");
      commitDom();
    }
  }

  renderButton(false);

  if (btn) {
    btn.addEventListener("click", (event) => {
      const next = currentTheme === "light" ? "dark" : "light";
      runThemeTransition(next, event);
    });
  }

  window.addEventListener("storage", (event) => {
    if (event.key === THEME_STORAGE_KEY) {
      currentTheme = applyThemeToDocument(readStoredTheme());
      renderButton(false);
    }
  });
}
