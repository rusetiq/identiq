"use strict";
// Staff console chrome: sidebar, dock pop-up panels, full-size sheets and the attendance card.
// app.js owns the controls inside them; this file only shows, hides, animates and mirrors them.
document.addEventListener("DOMContentLoaded", () => {
  const byId = id => document.getElementById(id);
  const shell = byId("console"), dock = document.querySelector(".console-dock");
  const toggle = byId("rail-toggle"), links = byId("rail-links");
  const panels = [...document.querySelectorAll(".console-panel")];
  const sheets = [...document.querySelectorAll(".console-sheet")];
  const modeTabs = ["attendance", "verify", "enroll"].map(mode => byId(`${mode}-tab`));
  const modeNames = { attendance: "session", verify: "recognize", enroll: "enroll" };
  const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
  const easing = "cubic-bezier(.4, 0, .2, 1)";

  // Enter and exit animations. An element counts as closed as soon as its exit starts.
  const isOpen = element => !element.hidden && !element.dataset.leaving;
  function showAnimated(element, from, duration) {
    element.getAnimations().forEach(animation => animation.cancel());
    delete element.dataset.leaving;
    element.hidden = false;
    if (!reducedMotion.matches) element.animate([from, { opacity: 1, transform: "none" }], { duration, easing });
  }
  function hideAnimated(element, to, duration) {
    if (!isOpen(element)) return;
    if (reducedMotion.matches) { element.hidden = true; return; }
    element.dataset.leaving = "true";
    const animation = element.animate([{ opacity: 1, transform: "none" }, to], { duration, easing, fill: "forwards" });
    animation.onfinish = () => {
      if (!element.dataset.leaving) return;
      delete element.dataset.leaving;
      element.hidden = true;
      animation.cancel();
    };
  }

  // Sidebar: closing collapses the links; the camera card moves up and session controls grow (CSS).
  const cardToggle = byId("session-card-toggle");
  function setSidebar(open) {
    shell.classList.toggle("rail-closed", !open);
    toggle.setAttribute("aria-expanded", String(open));
    byId("rail-toggle-label").textContent = open ? "close sidebar" : "open sidebar";
    cardToggle.setAttribute("aria-expanded", String(!open));
    cardToggle.setAttribute("aria-label", open ? "Show all session controls" : "Show the sidebar menu");
  }
  toggle.addEventListener("click", () => setSidebar(shell.classList.contains("rail-closed")));
  cardToggle.addEventListener("click", () => setSidebar(shell.classList.contains("rail-closed")));

  // Session controls scroll when they outgrow the card; fade the edge that has more to show.
  const cardBody = byId("session-card-body");
  function updateCardFades() {
    cardBody.classList.toggle("fade-top", cardBody.scrollTop > 2);
    cardBody.classList.toggle("fade-bottom", cardBody.scrollTop + cardBody.clientHeight < cardBody.scrollHeight - 2);
  }
  // While the sidebar is open the card shows its main button; any spare height (taller screens)
  // is filled with the most useful extra controls that fit completely.
  const revealPriority = reveal => ["#end-session", ".session-heading", ".result", "#scan-face-results", "#camera-hint"]
    .findIndex(selector => reveal.querySelector(selector)) >>> 0;
  function fitReveals() {
    if (shell.classList.contains("rail-closed")) return;
    const reveals = [...cardBody.querySelectorAll(".reveal")].filter(reveal => reveal.offsetParent);
    const used = [...cardBody.children].reduce((sum, child) => sum + child.offsetHeight, 0)
      - reveals.reduce((sum, reveal) => sum + reveal.offsetHeight, 0);
    let free = cardBody.clientHeight - used;
    const measurements = reveals.sort((a, b) => revealPriority(a) - revealPriority(b))
      .map(reveal => [reveal, reveal.firstElementChild.scrollHeight]);
    for (const [reveal, need] of measurements) {
      const fits = need <= free;
      reveal.classList.toggle("fits", fits);
      if (fits) free -= need;
    }
  }
  let cardFrame = null;
  function updateCard() {
    if (cardFrame !== null) return;
    cardFrame = requestAnimationFrame(() => {
      cardFrame = null;
      fitReveals();
      updateCardFades();
    });
  }
  cardBody.addEventListener("scroll", updateCardFades, { passive: true });
  cardBody.addEventListener("transitionend", updateCardFades);
  new ResizeObserver(updateCard).observe(cardBody);
  new MutationObserver(updateCard).observe(cardBody, { subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ["hidden"] });

  // One highlight slides between the selected mode and an open students or admin sheet.
  const indicator = links.querySelector(".rail-indicator");
  function moveIndicator() {
    const target = links.querySelector('.rail-item[data-sheet][aria-expanded="true"]')
      || modeTabs.find(tab => tab.getAttribute("aria-selected") === "true");
    if (!target?.offsetHeight) return;
    indicator.style.setProperty("--ind-y", `${target.offsetTop}px`);
    indicator.style.setProperty("--ind-h", `${target.offsetHeight}px`);
    indicator.classList.add("is-placed");
  }

  // Pop-up panels open directly above the dock button that owns them.
  const triggers = id => document.querySelectorAll(`[data-panel="${id}"], [data-sheet="${id}"]`);
  function placePanel(panel, trigger) {
    const dockBox = dock.getBoundingClientRect(), button = trigger.getBoundingClientRect();
    const margin = 12, gap = Math.max(10, dockBox.height * .16), width = panel.offsetWidth;
    let left = button.left;
    if (left + width > innerWidth - margin) left = button.right - width;
    left = Math.min(Math.max(left, margin), Math.max(margin, innerWidth - width - margin));
    const origin = Math.min(Math.max(button.left + button.width / 2 - left, 24), width - 24);
    panel.style.setProperty("--panel-left", `${Math.round(left)}px`);
    panel.style.setProperty("--panel-bottom", `${Math.round(innerHeight - dockBox.top + gap)}px`);
    panel.style.setProperty("--panel-max", `${Math.round(dockBox.top - gap - 16)}px`);
    panel.style.setProperty("--panel-origin", `${Math.round(origin)}px 100%`);
  }
  function closePanels(except) {
    for (const panel of panels) if (panel !== except && isOpen(panel)) {
      hideAnimated(panel, { opacity: 0, transform: "translateY(10px) scale(.97)" }, 190);
      triggers(panel.id).forEach(button => button.setAttribute("aria-expanded", "false"));
    }
  }
  function openPanel(id) {
    const panel = byId(id), trigger = document.querySelector(`[data-panel="${id}"]`);
    closeSheets(); closePanels(panel);
    trigger.setAttribute("aria-expanded", "true");
    showAnimated(panel, { opacity: 0, transform: "translateY(16px) scale(.96)" }, 320);
    placePanel(panel, trigger);
  }
  function closeSheets(except) {
    for (const sheet of sheets) if (sheet !== except && isOpen(sheet)) {
      hideAnimated(sheet, { opacity: 0, transform: "translateY(14px) scale(.985)" }, 230);
      triggers(sheet.id).forEach(button => button.setAttribute("aria-expanded", "false"));
    }
    shell.classList.toggle("sheet-open", !!except);
    moveIndicator();
  }
  function openSheet(id) {
    const sheet = byId(id);
    closePanels(); closeSheets(sheet);
    triggers(id).forEach(button => button.setAttribute("aria-expanded", "true"));
    showAnimated(sheet, { opacity: 0, transform: "translateY(22px) scale(.985)" }, 380);
    sheet.scrollTop = 0;
    sheet.querySelector("[data-close-sheet]").focus({ preventScroll: true });
    moveIndicator();
  }

  document.querySelectorAll("[data-panel]").forEach(button => button.addEventListener("click", () => {
    if (isOpen(byId(button.dataset.panel))) closePanels();
    else openPanel(button.dataset.panel);
  }));
  document.querySelectorAll("[data-sheet]").forEach(button => button.addEventListener("click", () => {
    if (isOpen(byId(button.dataset.sheet))) closeSheets();
    else openSheet(button.dataset.sheet);
  }));
  document.querySelectorAll("[data-close-sheet]").forEach(button => button.addEventListener("click", () => closeSheets()));
  document.addEventListener("pointerdown", event => {
    if (event.target.closest(".console-panel, [data-panel], dialog")) return;
    closePanels();
  });
  document.addEventListener("keydown", event => {
    if (event.key !== "Escape" || document.querySelector("dialog[open]")) return;
    if (panels.some(isOpen)) closePanels();
    else if (sheets.some(isOpen)) closeSheets();
  });
  addEventListener("resize", () => {
    for (const panel of panels) if (isOpen(panel)) placePanel(panel, document.querySelector(`[data-panel="${panel.id}"]`));
    moveIndicator();
    updateCard();
  });

  // Recognize and enroll swap their controls into the same sidebar card. Enrolment needs the
  // whole form, so choosing it collapses the menu to give the card room.
  function currentMode() {
    const tab = modeTabs.find(tab => tab.getAttribute("aria-selected") === "true");
    return tab ? tab.id.replace("-tab", "") : "attendance";
  }
  function syncMode(changed) {
    const mode = currentMode();
    byId("session-panel-kind").textContent = modeNames[mode];
    document.querySelector(".dock-mode").disabled = mode !== "attendance";
    if (mode !== "attendance" && isOpen(byId("mode-panel"))) closePanels();
    if (changed && mode === "enroll") setSidebar(false);
    cardBody.scrollTop = 0;
    moveIndicator();
  }
  modeTabs.forEach(tab => tab.addEventListener("click", () => closeSheets()));
  new MutationObserver(() => syncMode(true)).observe(links, { subtree: true, attributes: true, attributeFilter: ["aria-selected"] });
  syncMode(false);
  requestAnimationFrame(() => requestAnimationFrame(() => indicator.classList.add("is-ready")));

  // The active session's name is mirrored into the dock.
  const session = byId("active-session"), sessionName = byId("dock-session");
  function updateSession() {
    sessionName.textContent = session.hidden ? "no session" : byId("active-session-name").textContent || "session";
  }
  const sessionObserver = new MutationObserver(updateSession);
  sessionObserver.observe(session, { attributes: true, attributeFilter: ["hidden"] });
  sessionObserver.observe(byId("active-session-name"), { childList: true, characterData: true, subtree: true });
  updateSession();

  // The attendance pop-up mirrors the roster sheet's history and counts.
  const history = byId("session-history"), railHistory = byId("summary-session-history");
  const counts = [["count-present", "summary-count-present"], ["count-pending", "summary-count-pending"], ["count-absent", "summary-count-absent"],
    ["count-on-campus", "summary-count-checked-in"], ["count-checked-out", "summary-count-checked-out"], ["count-location-unknown", "summary-count-unknown"]];
  let summaryReady = false;
  function setCount(element, value) {
    if (element.textContent === value) return;
    element.textContent = value;
    if (summaryReady && !reducedMotion.matches) {
      element.animate([{ transform: "scale(1)" }, { transform: "scale(1.16)", offset: .4 }, { transform: "scale(1)" }], { duration: 440, easing });
    }
  }
  function syncSummary() {
    const viewing = !byId("attendance-counts").hidden;
    for (const [source, target] of counts) setCount(byId(target), viewing ? byId(source).textContent : "–");

    if (document.activeElement !== railHistory) railHistory.value = history.value;
    summaryReady = true;
  }
  railHistory.addEventListener("change", () => {
    history.value = railHistory.value;
    history.dispatchEvent(new Event("change"));
  });
  history.addEventListener("change", syncSummary);
  const summaryObserver = new MutationObserver(syncSummary);
  for (const [source] of counts) {
    summaryObserver.observe(byId(source), { subtree: true, childList: true, characterData: true });
  }
  summaryObserver.observe(byId("attendance-counts"), { attributes: true, attributeFilter: ["hidden"] });
  function syncHistory() {
    railHistory.replaceChildren(...Array.from(history.options, option => new Option(option.text, option.value)));
    syncSummary();
  }
  new MutationObserver(syncHistory).observe(history, { subtree: true, childList: true, characterData: true, attributes: true });
  syncHistory();

  byId("exit-fullscreen").addEventListener("click", () => byId("camera-fullscreen").click());
});
