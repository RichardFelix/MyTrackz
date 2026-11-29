// Pull-to-refresh for the home page on touch screens. The installed PWA runs in
// standalone mode, where browsers offer no native pull-to-refresh, so the
// gesture is drawn here: pull down from the very top of the page, past the
// threshold, and let go to reload home. The visible [data-home-refresh]
// button does the same in one tap (WCAG 2.5.1: no gesture-only actions).
//
// The touchmove listener has to be non-passive to stop the page bouncing
// while the indicator follows the finger, and a non-passive listener makes
// the browser wait on this script before it scrolls. So it is only attached
// while the page sits at the very top, the one place a pull can start;
// everywhere else scrolling stays fully on the compositor.
(() => {
  const script = document.currentScript;
  const homeUrl = script?.dataset.homeUrl || window.location.pathname;

  const THRESHOLD = 72; // indicator travel (px) needed to trigger a refresh
  const MAX_PULL = 110; // indicator stops following the finger here
  const RESISTANCE = 0.5; // indicator moves half as far as the finger
  const START_SLOP = 8; // finger travel before the gesture picks a direction

  let indicator;
  let icon;
  let startX = 0;
  let startY = 0;
  let tracking = false;
  let pulling = false;
  let distance = 0;
  let refreshing = false;

  const buildIndicator = () => {
    indicator = document.createElement("div");
    indicator.setAttribute("aria-hidden", "true");
    indicator.className = "pull-refresh-indicator";
    indicator.innerHTML = `
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25"
           stroke-linecap="round" stroke-linejoin="round" class="h-5 w-5">
        <path d="M21 12a9 9 0 1 1-2.64-6.36"/>
        <path d="M21 3v6h-6"/>
      </svg>`;
    icon = indicator.firstElementChild;
    document.body.appendChild(indicator);
  };

  const render = () => {
    const progress = Math.min(distance / THRESHOLD, 1);
    indicator.style.translate = `-50% ${distance}px`;
    indicator.style.opacity = String(progress);
    icon.style.rotate = `${progress * 270}deg`;
    indicator.classList.toggle("is-armed", distance >= THRESHOLD);
  };

  const reset = () => {
    indicator.classList.add("is-settling");
    distance = 0;
    render();
    window.setTimeout(() => indicator.classList.remove("is-settling"), 200);
  };

  // A touch inside a scrolled-down box (a modal body, a long dropdown) is
  // scrolling that box, not asking for a refresh.
  const insideScrolledBox = (target) => {
    for (let el = target; el && el !== document.body; el = el.parentElement) {
      if (el.scrollTop > 0) return true;
    }
    return false;
  };

  const blocked = (target) => (
    refreshing
    || window.scrollY > 0
    || document.querySelector("dialog[open]")
    || target.closest("dialog, [role='dialog'], [data-no-pull-refresh], input, textarea, select")
    || insideScrolledBox(target)
  );

  const onTouchStart = (event) => {
    if (event.touches.length !== 1 || blocked(event.target)) return;
    tracking = true;
    pulling = false;
    startX = event.touches[0].clientX;
    startY = event.touches[0].clientY;
  };

  const onTouchMove = (event) => {
    if (!tracking) return;
    const deltaX = event.touches[0].clientX - startX;
    const deltaY = event.touches[0].clientY - startY;

    if (!pulling) {
      if (Math.abs(deltaX) < START_SLOP && Math.abs(deltaY) < START_SLOP) return;
      // Sideways swipes belong to the cards; upward moves are ordinary scrolling.
      if (deltaY <= 0 || Math.abs(deltaX) > Math.abs(deltaY) || window.scrollY > 0) {
        tracking = false;
        return;
      }
      pulling = true;
    }

    if (event.cancelable) event.preventDefault();
    distance = Math.max(0, Math.min(MAX_PULL, (deltaY - START_SLOP) * RESISTANCE));
    render();
  };

  const onTouchEnd = () => {
    if (!tracking) return;
    tracking = false;
    if (!pulling) return;
    pulling = false;

    if (distance < THRESHOLD) {
      reset();
      return;
    }

    refreshing = true;
    indicator.classList.add("is-settling");
    distance = THRESHOLD;
    render();
    refresh();
  };

  // Preferences changed by query strings (sort, aired only) are already
  // saved, so the bare home URL shows the same page, freshly loaded.
  const refresh = () => {
    refreshing = true;
    indicator.classList.add("is-refreshing");
    document.querySelectorAll("[data-home-refresh]").forEach((button) => {
      button.setAttribute("aria-busy", "true");
      button.classList.add("is-refreshing");
    });
    window.location.replace(homeUrl);
  };

  let moveListening = false;
  const syncMoveListener = () => {
    const atTop = window.scrollY <= 0;
    if (atTop === moveListening || (!atTop && pulling)) return;
    moveListening = atTop;
    if (atTop) {
      document.addEventListener("touchmove", onTouchMove, { passive: false });
    } else {
      document.removeEventListener("touchmove", onTouchMove, { passive: false });
    }
  };

  const onTouchCancel = () => {
    if (!tracking) return;
    tracking = false;
    if (pulling) {
      pulling = false;
      reset();
    }
  };

  const init = () => {
    buildIndicator();
    document.addEventListener("touchstart", onTouchStart, { passive: true });
    syncMoveListener();
    window.addEventListener("scroll", syncMoveListener, { passive: true });
    document.addEventListener("touchend", onTouchEnd, { passive: true });
    document.addEventListener("touchcancel", onTouchCancel, { passive: true });
    document.addEventListener("click", (event) => {
      const button = event.target.closest("[data-home-refresh]");
      if (!button || refreshing) return;
      event.preventDefault();
      refresh();
    });
  };

  // A page restored from the back/forward cache keeps its old state.
  window.addEventListener("pageshow", (event) => {
    if (!event.persisted || !indicator) return;
    refreshing = false;
    indicator.classList.remove("is-refreshing");
    document.querySelectorAll("[data-home-refresh]").forEach((button) => {
      button.removeAttribute("aria-busy");
      button.classList.remove("is-refreshing");
    });
    distance = 0;
    render();
  });

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
