function positionGlassLens(switcher, animateTravel = false) {
  const lens = switcher.querySelector(".glass-lens");
  const activeBtn = switcher.querySelector(".mode-btn.active");
  if (!lens || !activeBtn) return;

  const x = activeBtn.offsetLeft;
  const width = activeBtn.offsetWidth;
  if (width <= 0) return;

  const prevX = Number(lens.dataset.lensX);
  const moved = animateTravel && Number.isFinite(prevX) && Math.abs(prevX - x) > 2;

  lens.dataset.lensX = String(x);
  lens.style.width = `${width}px`;
  lens.style.setProperty("--lens-x", `${x}px`);
  lens.style.transform = `translate3d(${x}px, 0, 0)`;
  lens.classList.add("is-ready");

  if (moved) {
    lens.classList.remove("is-traveling");
    void lens.offsetWidth;
    lens.classList.add("is-traveling");
    clearTimeout(lens._travelTimer);
    lens._travelTimer = setTimeout(() => {
      lens.classList.remove("is-traveling");
    }, 320);
  }
}

function initGlassTabs() {
  const switchers = document.querySelectorAll(".mode-switch");
  for (const switcher of switchers) {
    const syncInitial = () => positionGlassLens(switcher, false);
    const syncTravel = () => positionGlassLens(switcher, true);
    requestAnimationFrame(syncInitial);

    const observer = new MutationObserver(syncTravel);
    for (const btn of switcher.querySelectorAll(".mode-btn")) {
      observer.observe(btn, {
        attributes: true,
        attributeFilter: ["class"],
      });
    }

    if (typeof ResizeObserver === "function") {
      const resizeObs = new ResizeObserver(syncInitial);
      resizeObs.observe(switcher);
    } else {
      window.addEventListener("resize", syncInitial, { passive: true });
    }
  }
}

function initLiquidControlsPhysics() {
  const reducedMotion = window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches;
  if (reducedMotion) return;

  let rafId = 0;
  let activeSpecular = null;
  let activePull = null;
  let lastEvent = null;

  function clearPull(el) {
    if (!el) return;
    el.style.removeProperty("--pull-x");
    el.style.removeProperty("--pull-y");
    el.classList.remove("is-gel-active");
  }

  function applyFrame() {
    rafId = 0;
    if (!lastEvent) return;

    if (activeSpecular) {
      const rect = activeSpecular.getBoundingClientRect();
      if (rect.width > 0 && rect.height > 0) {
        const x = lastEvent.clientX - rect.left;
        const y = lastEvent.clientY - rect.top;
        activeSpecular.style.setProperty("--gx", `${x.toFixed(1)}px`);
        activeSpecular.style.setProperty("--gy", `${y.toFixed(1)}px`);
      }
    }

    if (activePull && !activePull.disabled) {
      const rect = activePull.getBoundingClientRect();
      if (rect.width > 0 && rect.height > 0) {
        const nx = ((lastEvent.clientX - rect.left) / rect.width - 0.5) * 2;
        const ny = ((lastEvent.clientY - rect.top) / rect.height - 0.5) * 2;
        const px = Math.max(-2.4, Math.min(2.4, nx * 2.2));
        const py = Math.max(-1.6, Math.min(1.6, ny * 1.4));
        activePull.style.setProperty("--pull-x", `${px.toFixed(2)}px`);
        activePull.style.setProperty("--pull-y", `${py.toFixed(2)}px`);
        activePull.classList.add("is-gel-active");
      }
    }
  }

  document.addEventListener(
    "pointermove",
    (event) => {
      const specularEl = event.target?.closest?.(
        "[data-glass-specular], .btn, .workspace-trigger, .theme-toggle-btn, .item-card"
      );
      const pullEl = event.target?.closest?.(".btn, .workspace-trigger, .theme-toggle-btn");

      if (activeSpecular && activeSpecular !== specularEl) {
        activeSpecular.classList.remove("is-specular-active");
      }
      if (activePull && activePull !== pullEl) {
        clearPull(activePull);
      }

      activeSpecular = specularEl || null;
      activePull = pullEl || null;
      lastEvent = event;

      if (activeSpecular) {
        activeSpecular.classList.add("is-specular-active");
      }
      if ((activeSpecular || activePull) && !rafId) {
        rafId = requestAnimationFrame(applyFrame);
      }
    },
    { passive: true }
  );

  document.addEventListener(
    "pointerleave",
    () => {
      if (activeSpecular) {
        activeSpecular.classList.remove("is-specular-active");
        activeSpecular = null;
      }
      if (activePull) {
        clearPull(activePull);
        activePull = null;
      }
    },
    { passive: true }
  );
}

export function initLiquidGlass() {
  initGlassTabs();
  initLiquidControlsPhysics();
}
