"use strict";

const byId = (id) => document.getElementById(id);
const audio = byId("audio");
const defaultLabel = /iPhone|iPod/.test(navigator.userAgent) ? "这台 iPhone"
  : /iPad/.test(navigator.userAgent) ? "这台 iPad"
    : /Android/.test(navigator.userAgent) ? "这台 Android"
      : /Mac/.test(navigator.userAgent) ? "这台 Mac" : "这台设备";
const repeats = { off: "不循环", all: "列表循环", one: "单曲循环" };
const blank = () => ({
  epoch: 0, owner: "", label: "", index: 0, position_ms: 0, playing: false,
  items: [], repeat: "off", shuffle: false,
});

let signedIn = false;
let session = 0;
let device = "";
let deviceLabel = defaultLabel;
let state = blank();
let queueVersion = 0;
let renderedQueueVersion = -1;
let seq = 0;
let operations = Promise.resolve();
let pending = null;
let media = null;
let positionTarget = null;
let seekEditing = false;
let pollingSession = null;
let reportPending = null;
let stateAvailable = false;
let pageHidden = false;
const blankHome = () => ({ tracks: 0, playable: 0, mixes: [], items: [] });
const pageSize = 100;
const homeProposal = (items, offset = 0) => ({ title: "可以播放", items, offset, warnings: [], scene: "" });
const panes = { library: "catalog", saved: "saved", queue: "queue-panel", mine: "mine" };
const busyWork = new Set();
const preferenceStates = new Map();
const feedbackWrites = new Set();
const trackMetadata = new Map();
const blankMine = () => ({ view: "liked_tracks", snapshot: null, collections: null, folder: null, selected: null });
let mine = blankMine();
let mineRows = [];
let queueRows = [];
let nowDetails = null;
let insightRequest = 0;
let collectionRequest = 0;
let collectionListRequest = null;
let personalWrite = false;
const telemetry = window.meloTelemetry;
const telemetryScopeKey = "melo-telemetry-scope";
let telemetryScope = "";
try { telemetryScope = localStorage.getItem(telemetryScopeKey) || ""; } catch {}
let queueOrigin = { source: "queue", scene: "" };
let preferenceContext = null;
let home = blankHome();
let catalogProposal = homeProposal([]);
let proposal = catalogProposal;
let libraryProposal = proposal;
let pane = "library";
let navigation = 0;
let catalogLoading = false;
let selectionRequest = 0;
let failedSearchRequest = null;
let selectionPending = null;
let waitingProposal = null;
let savingMix = false;
let heartError = "";

function setBusy(task, active) {
  if (active) busyWork.add(task);
  else busyWork.delete(task);
  const busy = String(busyWork.size > 0);
  if (document.body.dataset.busy !== busy) document.body.dataset.busy = busy;
}

function updateSaveButton() {
  byId("save-mix").disabled = savingMix || !!selectionPending;
  byId("generate").setAttribute("aria-busy", Boolean(selectionPending));
}

function renderDeviceLabel() {
  byId("device-name").textContent = deviceLabel;
  byId("device-trigger").setAttribute("aria-label", `当前设备：${deviceLabel}，打开设备与账号设置`);
}

byId("device-label").value = defaultLabel;
renderDeviceLabel();
byId("device-label").addEventListener("change", (event) => {
  deviceLabel = event.target.value.trim() || defaultLabel;
  event.target.value = deviceLabel;
  renderDeviceLabel();
  if (owns()) report();
});

const noticeTimers = new Map();
const animatedNotices = new Set(["library-status", "player-status", "connection-status"]);

function notice(id, value = "", timeout = 0) {
  const node = byId(id);
  if (node.textContent === value) return;
  clearTimeout(noticeTimers.get(id));
  noticeTimers.delete(id);
  node.textContent = value;
  node.hidden = !value;
  if (timeout) node.dataset.toast = "true";
  else delete node.dataset.toast;
  if (animatedNotices.has(id)) {
    if (value) animateElement(node, [{ opacity: .4 }, { opacity: 1 }], 160);
    else finishAnimation(node);
  }
  if (timeout && value) noticeTimers.set(id, setTimeout(() => notice(id), timeout));
}

async function request(path, body, { keepalive = false, signIn = false, queue = null, scope = "" } = {}) {
  const requestSession = session;
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), path === "/api/sync" ? 90_000 : 10_000);
  const headers = body === undefined ? {} : { "Content-Type": "application/json" };
  if (queue !== null) headers["X-Melo-Queue"] = queue;
  if (scope) headers["X-Melo-Telemetry-Scope"] = scope;
  try {
    const result = await fetch(path, {
      method: body === undefined ? "GET" : "POST",
      credentials: "same-origin",
      cache: "no-store",
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: controller.signal,
      keepalive,
    });
    const data = result.ok ? await result.json() : await result.json().catch(() => ({}));
    if (!result.ok || (path === "/api/telemetry" && result.status !== 200)) {
      if (result.status === 401 && !signIn && requestSession === session) {
        showLogin(signedIn ? "伴听会话已结束，请重新登录。" : "");
      }
      throw Object.assign(new Error(data.error || "操作未完成，请重试。"), {
        status: result.status, state: data.state,
      });
    }
    if (path === "/api/home" && requestSession === session) {
      telemetryScope = result.headers.get("X-Melo-Telemetry-Scope") || "";
      try { localStorage.setItem(telemetryScopeKey, telemetryScope); } catch {}
    }
    return data;
  } catch (error) {
    if (error instanceof TypeError || error.name === "AbortError") {
      throw Object.assign(new Error("暂时连不上伴听服务，请重试。"), { retryable: true });
    }
    throw error;
  } finally {
    window.clearTimeout(timeout);
  }
}

function setScreen(screen) {
  const local = screen === "offline";
  const ready = screen === "ready" || local;
  if (!ready && document.body.dataset.screen === "ready") {
    for (const node of animations.keys()) finishAnimation(node);
    renderDiscLabel(null);
  }
  document.body.dataset.screen = ready ? "ready" : screen;
  document.body.dataset.offline = String(local);
  byId("account").hidden = !ready;
  byId("gate").hidden = ready;
  byId("checking").hidden = screen !== "checking";
  byId("login-form").hidden = screen !== "login";
  byId("selection").hidden = !ready || local;
  byId("playback").hidden = !ready;
  byId("offline-library").hidden = !local;
  byId("sync").hidden = local;
  byId("device-label").disabled = local;
}

function showLogin(message = "", offlineAction = "expire") {
  if (offlineAction !== "keep") {
    offline?.lock(offlineAction).catch(() => {
      if (!signedIn) notice("login-status", "离线音乐未能锁定，请清除此站点的数据。");
    });
  }
  const wasSignedIn = signedIn;
  signedIn = false;
  flushTelemetry();
  if (wasSignedIn) {
    ++session;
    device = "";
    deviceLabel = defaultLabel;
    byId("device-label").value = deviceLabel;
    renderDeviceLabel();
    stopLocal(true);
    state = blank();
    queueVersion++;
    seq = 0;
    operations = Promise.resolve();
    pending = null;
    reportPending = null;
    stateAvailable = false;
    home = blankHome();
    proposal = libraryProposal = catalogProposal = homeProposal([]);
    preferenceStates.clear();
    trackMetadata.clear();
    mine = blankMine();
    nowDetails = null;
    byId("now-details").replaceChildren();
    byId("now-details").hidden = true;
    byId("collection-tools").replaceChildren();
    byId("collection-list").replaceChildren();
    renderMine();
    renderCollections();
    collectionListRequest = null;
    personalWrite = false;
    offerProposal(null);
    feedbackWrites.clear();
    preferenceContext = null;
    busyWork.clear();
    setBusy(null, false);
    ++selectionRequest;
    selectionPending = null;
    catalogLoading = false;
    byId("sync").removeAttribute("aria-busy");
    byId("sync").disabled = false;
    heartError = "";
    byId("request").value = "";
    byId("mix-name").value = "";
    savingMix = false;
    updateSaveButton();
    for (const id of ["library-status", "save-status", "player-status", "connection-status", "copy-status"]) notice(id);
    closePanel("device-trigger", "device-panel");
    closePanel("save-toggle", "save-form");
    byId("login-help").open = false;
    byId("password").value = "";
    setPasswordVisible(false);
    renderHome();
    renderResults();
    paneScroll.clear();
    setPane("library");
  }
  if (!wasSignedIn) renderMediaSession(null, false, false);
  setScreen("login");
  notice("login-status", message);
}

async function enter(data) {
  const cover = byId("cover");
  const first = reducedMotion.matches ? null : {
    rect: cover.getBoundingClientRect(), width: cover.offsetWidth,
    transform: getComputedStyle(cover).transform,
  };
  device = Array.from(crypto.getRandomValues(new Uint8Array(16)),
    (value) => value.toString(16).padStart(2, "0")).join("");
  signedIn = true;
  flushTelemetry();
  setScreen("ready");
  offline?.start();
  notice("login-status");
  receiveHome(data);
  if (first?.width) {
    const last = cover.getBoundingClientRect();
    const x = first.rect.left + first.rect.width / 2 - (last.left + last.width / 2);
    const y = first.rect.top + first.rect.height / 2 - (last.top + last.height / 2);
    animateElement(cover, [
      { translate: `${x}px ${y}px`, scale: first.width / cover.offsetWidth, transform: first.transform },
      { translate: "0px 0px", scale: 1, transform: getComputedStyle(cover).transform },
    ], 320);
  }
  await poll();
}

let connecting = false;
let nextReconnect = 0;
const pendingLogout = "melo-pending-logout";

function logoutPending() {
  try { return localStorage.getItem(pendingLogout) === "1"; }
  catch { return false; }
}

async function revokeSession() {
  try {
    await request("/api/logout", {}, { signIn: true });
  } catch (error) {
    if (error.status !== 401) throw error;
  }
  if (logoutPending()) localStorage.removeItem(pendingLogout);
}

async function connect() {
  if (connecting) return;
  const currentSession = session;
  connecting = true;
  try {
    if (logoutPending()) {
      showLogin("请重新登录。", "lock");
      await revokeSession();
      return;
    }
    const data = await request("/api/home");
    if (currentSession === session) await enter(data);
  } catch (error) {
    if (currentSession !== session) return;
    if (logoutPending()) {
      showLogin("已在本机退出，联网后会结束服务器会话。", "lock");
      return;
    }
    if (error.retryable && await useOffline()) return;
    if (error.status !== 401) showLogin(error.message, "lock");
  } finally {
    connecting = false;
  }
}

let nextOfflineAttempt = 0;

async function useOffline() {
  if (!offline) return false;
  if (offline.local) return true;
  if (isPlaying() && !audio.error && audio.readyState >= 3) return false;
  if (Date.now() < nextOfflineAttempt) return false;
  nextOfflineAttempt = Date.now() + 15_000;
  if (!await offline.openLocal()) return false;
  showLogin("", "keep");
  nextReconnect = Date.now() + 15_000;
  setScreen("offline");
  renderOfflinePlayer();
  return true;
}

byId("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = byId("login");
  if (button.disabled) return;
  button.disabled = true;
  const work = {};
  setBusy(work, true);
  notice("login-status");
  try {
    if (logoutPending()) await revokeSession();
    const password = byId("password").value;
    byId("password").value = "";
    setPasswordVisible(false);
    await request("/api/login", { password }, { signIn: true });
    await connect();
  } catch (error) {
    notice("login-status", error.status === 401 ? "口令不正确，请重试。" : error.message);
    byId("password").focus({ preventScroll: true });
  } finally {
    button.disabled = false;
    setBusy(work, false);
  }
});

byId("logout").addEventListener("click", async () => {
  if (!signedIn && !offline?.local) return;
  const online = signedIn;
  const login = byId("login");
  login.disabled = true;
  const saved = saveOnExit();
  if (!online) ++session;
  let marked = false;
  try {
    localStorage.setItem(pendingLogout, "1");
    marked = true;
  } catch {}
  const cleared = offline?.lock("clear");
  showLogin("", "keep");
  try {
    const [cleanup, revoke] = await Promise.allSettled([cleared, Promise.resolve(saved).then(revokeSession)]);
    if (cleanup.status === "rejected") {
      notice("login-status", "离线音乐未能清除，请清除此站点的数据。");
    } else if (revoke.status === "rejected") {
      notice("login-status", marked ? "已在本机退出，联网后会结束服务器会话。" : "退出未完成，请清除此站点的数据。");
    }
  } finally {
    login.disabled = false;
  }
});

const passwordToggle = byId("password-toggle");

function setPasswordVisible(visible) {
  byId("password").type = visible ? "text" : "password";
  if (passwordToggle) {
    passwordToggle.setAttribute("aria-label", visible ? "隐藏口令" : "显示口令");
    passwordToggle.setAttribute("aria-pressed", visible);
    passwordToggle.querySelector("use")?.setAttribute("href", visible ? "#icon-eye-off" : "#icon-eye");
  }
}

passwordToggle?.addEventListener("click", () => setPasswordVisible(byId("password").type === "password"));

byId("copy-command").addEventListener("click", async () => {
  const node = byId("login-command");
  const command = node.matches("code") ? node : node.querySelector("code");
  const value = command.textContent.trim();
  const currentSession = session;
  let copied = false;
  try {
    if (navigator.clipboard) {
      await navigator.clipboard.writeText(value);
      copied = true;
    }
  } catch {}
  if (currentSession !== session || signedIn || !byId("login-help").open) return;
  if (!copied) {
    const range = document.createRange();
    range.selectNodeContents(command);
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
    try { copied = document.execCommand("copy"); } catch {}
    if (copied) selection.removeAllRanges();
  }
  notice("copy-status", copied ? "已复制命令" : "已选中命令，请手动复制");
});

function element(tag, className, value) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (value !== undefined) node.textContent = value;
  return node;
}

function button(label, onClick, className = "quiet") {
  const node = element("button", className, label);
  node.type = "button";
  node.addEventListener("click", onClick);
  return node;
}

function icon(name) {
  const namespace = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(namespace, "svg");
  const use = document.createElementNS(namespace, "use");
  svg.setAttribute("class", "icon");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("focusable", "false");
  use.setAttribute("href", "#icon-" + name);
  svg.append(use);
  return svg;
}

function secondsText(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return "–:––";
  const total = Math.floor(seconds);
  return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, "0")}`;
}

const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
byId("player").dataset.localMac = ["127.0.0.1", "localhost", "[::1]"].includes(location.hostname)
  && /Macintosh/.test(navigator.userAgent) && !/iPhone|iPad|iPod|Android|Mobile/i.test(navigator.userAgent)
  && navigator.maxTouchPoints === 0;
const animations = new Map();

function finishAnimation(node) {
  const current = animations.get(node);
  if (!current) return;
  animations.delete(node);
  current.animation.cancel();
  current.settle?.();
}

function animateElement(node, frames, duration, settle) {
  finishAnimation(node);
  if (reducedMotion.matches || !node.animate) {
    settle?.();
    return;
  }
  const animation = node.animate(frames, { duration, easing: "cubic-bezier(.2,.7,.25,1)" });
  animations.set(node, { animation, settle });
  animation.onfinish = () => {
    if (animations.get(node)?.animation === animation) finishAnimation(node);
  };
}

function animatedPose(node) {
  if (!animations.has(node)) return null;
  const style = getComputedStyle(node);
  return { opacity: style.opacity, transform: style.transform };
}

reducedMotion.addEventListener("change", () => {
  if (reducedMotion.matches) for (const node of animations.keys()) finishAnimation(node);
});

function setPanel(triggerId, panelId, open, focus) {
  const trigger = byId(triggerId);
  const panel = byId(panelId);
  const start = animatedPose(panel);
  finishAnimation(panel);
  trigger.setAttribute("aria-expanded", open);
  panel.inert = !open;
  if (open) {
    panel.hidden = false;
    focus?.focus();
  }
  if (panel.hidden || reducedMotion.matches || !signedIn) {
    panel.hidden = !open;
    return;
  }
  const collapsed = { opacity: 0, transform: "scale(.98)" };
  const expanded = { opacity: 1, transform: "scale(1)" };
  animateElement(panel, open ? [start || collapsed, expanded] : [start || expanded, collapsed], open ? 180 : 140, () => {
    panel.hidden = !open;
  });
}

function closePanel(triggerId, panelId, restoreFocus = false) {
  const trigger = byId(triggerId);
  if (trigger.getAttribute("aria-expanded") !== "true") return;
  if (restoreFocus) trigger.focus();
  setPanel(triggerId, panelId, false);
}

function togglePanel(triggerId, panelId, focusId) {
  if (byId(triggerId).getAttribute("aria-expanded") === "true") closePanel(triggerId, panelId, true);
  else setPanel(triggerId, panelId, true, byId(focusId));
}

byId("device-trigger").addEventListener("click", () =>
  togglePanel("device-trigger", "device-panel", offline?.local ? "offline-trigger" : "device-label"));
byId("save-toggle").addEventListener("click", () => togglePanel("save-toggle", "save-form", "mix-name"));

document.addEventListener("click", (event) => {
  const target = event.target;
  for (const [trigger, panel] of [["device-trigger", "device-panel"], ["save-toggle", "save-form"]]) {
    if (!byId(trigger).contains(target) && !byId(panel).contains(target)) {
      closePanel(trigger, panel, byId(panel).contains(document.activeElement));
    }
  }
  for (const details of document.querySelectorAll("#login-help[open], #results .track-details[open]")) {
    if (!details.contains(target)) {
      const restore = details.contains(document.activeElement);
      details.open = false;
      if (restore) details.querySelector("summary").focus();
    }
  }
});

document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape" || byId("offline-sheet").open || byId("lyrics-sheet").open) return;
  for (const [trigger, panel] of [["device-trigger", "device-panel"], ["save-toggle", "save-form"]]) {
    if (byId(trigger).getAttribute("aria-expanded") === "true") {
      closePanel(trigger, panel, true);
      event.preventDefault();
      return;
    }
  }
  const details = document.querySelector("#login-help[open], #results .track-details[open]");
  if (details) {
    details.open = false;
    details.querySelector("summary").focus();
    event.preventDefault();
  }
});

const ambient = document.querySelector(".ambient");
let settleScroll;
byId("selection").addEventListener("scroll", () => {
  if (reducedMotion.matches) return;
  if (!settleScroll) ambient.dataset.scrolling = "true";
  clearTimeout(settleScroll);
  settleScroll = setTimeout(() => {
    settleScroll = null;
    delete ambient.dataset.scrolling;
  }, 140);
}, { capture: true, passive: true });

const paneOrder = Object.keys(panes);
const paneScroll = new Map();
let outgoingPane = null;

function setPane(next) {
  const previous = pane;
  const changed = previous !== next;
  const leaving = byId(previous + "-view");
  const entering = byId(next + "-view");
  const animate = changed && signedIn && !reducedMotion.matches && !!entering.animate;
  const leavingPose = animate ? animatedPose(leaving) : null;
  const enteringPose = animate ? animatedPose(entering) : null;
  if (outgoingPane) finishAnimation(outgoingPane);
  if (changed) {
    finishAnimation(leaving);
    closePanel("save-toggle", "save-form");
    if (signedIn) paneScroll.set(previous, { inner: leaving.scrollTop, page: window.scrollY });
  }
  if (animate) {
    Object.assign(leaving.style, {
      top: `${leaving.offsetTop}px`, left: `${leaving.offsetLeft}px`,
      width: `${leaving.offsetWidth}px`, height: `${leaving.offsetHeight}px`,
      position: "absolute", margin: "0", pointerEvents: "none",
    });
    leaving.scrollTop = paneScroll.get(previous).inner;
  }
  pane = next;
  byId("sections").dataset.pane = pane;
  byId("play-all").hidden = pane !== "library" && pane !== "mine";
  resultControls = null;
  renderPages();
  for (const [name, id] of Object.entries(panes)) {
    const active = name === pane;
    const view = byId(name + "-view");
    byId(id).setAttribute("aria-pressed", active);
    view.hidden = !active && !(animate && view === leaving);
    view.inert = !active;
  }
  if (changed) {
    const scroll = paneScroll.get(next);
    entering.scrollTop = scroll?.inner || 0;
    if (signedIn && window.scrollY !== (scroll?.page || 0)) {
      window.scrollTo({ top: scroll?.page || 0, behavior: "instant" });
    }
  }
  if (animate) {
    const direction = Math.sign(paneOrder.indexOf(next) - paneOrder.indexOf(previous));
    const offset = (sign, opacity) => ({ opacity, transform: `translateX(${sign * 12}px)` });
    const visible = offset(0, 1);
    outgoingPane = leaving;
    animateElement(leaving, [leavingPose || visible, offset(-direction, 0)], 170, () => {
      leaving.hidden = true;
      for (const property of ["position", "top", "left", "width", "height", "margin", "pointer-events"]) {
        leaving.style.removeProperty(property);
      }
      outgoingPane = null;
    });
    animateElement(entering, [enteringPose || offset(direction, 0), visible], 210);
  }
}

function changePane(next) {
  ++navigation;
  setPane(next);
  if (next === "mine") {
    renderCollections();
    refreshInsights();
  }
  renderResultControls();
  loadPreferences();
}

function showProposal(next) {
  closePanel("save-toggle", "save-form");
  proposal = next;
  notice("save-status");
  renderResults();
}

function offerProposal(next) {
  waitingProposal = next;
  const trigger = byId("catalog");
  trigger.textContent = next ? "看结果" : "曲库";
  trigger.title = next ? "选歌完成，点此查看" : "曲库";
  trigger.toggleAttribute("data-results-ready", !!next);
}

function supersedeSelection() {
  ++selectionRequest;
  if (selectionPending) setBusy(selectionPending, false);
  selectionPending = null;
  updateSaveButton();
  notice("library-status");
  offerProposal(null);
}

function openProposal(next) {
  if (next === waitingProposal) supersedeSelection();
  if (next.query.nextView !== "saved") libraryProposal = next;
  showProposal(next);
  if (pane !== "library") setPane("library");
  else animateElement(byId("library-view"), [
    { opacity: .55, transform: "translateY(5px)" }, { opacity: 1, transform: "none" },
  ], 190);
  byId("library-view").scrollTop = 0;
  const head = byId("proposal-head");
  const { top, bottom } = head.getBoundingClientRect();
  if (top < 0 || bottom > window.innerHeight) {
    head.scrollIntoView({ block: "start", behavior: "instant" });
  }
}

function restoreLibrary(next) {
  supersedeSelection();
  libraryProposal = next;
  showProposal(next);
  changePane("library");
}

function restoreCatalog() {
  restoreLibrary(proposal.query?.nextView === "saved" ? libraryProposal : catalogProposal);
}

for (const [name, id] of Object.entries(panes)) {
  byId(id).addEventListener("click", () => {
    if (name === "library" && waitingProposal) openProposal(waitingProposal);
    else if (name === "library" && pane === "library" && proposal.query?.nextView === "saved") restoreCatalog();
    else changePane(name);
  });
}
for (const id of ["queue-home", "saved-home"]) {
  byId(id)?.addEventListener("click", () => changePane("library"));
}
byId("restore-catalog").addEventListener("click", restoreCatalog);

let savedNames = [];

function fillSaved() {
  byId("saved-empty").hidden = home.mixes.length !== 0;
  if (home.mixes.length === savedNames.length && home.mixes.every((name, index) => name === savedNames[index])) return;
  savedNames = [...home.mixes];
  byId("saved-list").replaceChildren(...savedNames.map((name) => {
    const row = element("li");
    const entry = button("", () => selectMix({ body: { name }, title: name, nextView: "saved" }), "saved-entry");
    entry.dataset.name = name;
    entry.append(icon("notes"), element("span", "", name), icon("chevron"));
    row.append(entry);
    return row;
  }));
}

function renderHome() {
  fillSaved();
  byId("catalog-count").textContent = `${home.playable} 首可播 / ${home.tracks} 首收录`;
}

function receiveHome(data, page = { items: data.items, offset: 0 }) {
  home = data;
  renderHome();
  replaceCatalog(page);
}

function replaceCatalog({ items, offset }) {
  const moved = !proposal.query && proposal.offset !== offset;
  catalogProposal = homeProposal(items, offset);
  if (!libraryProposal.query) libraryProposal = catalogProposal;
  if (!proposal.query) proposal = catalogProposal;
  renderResults();
  if (moved) {
    byId("library-view").scrollTop = 0;
    if (pane !== "library") paneScroll.delete("library");
  }
}

function renderPages() {
  const pages = byId("pages");
  const show = signedIn && pane === "library" && !proposal.query && home.playable > pageSize;
  pages.hidden = !show;
  const playAll = byId("play-all");
  const label = show ? "播放本页" : "播放全部";
  if (playAll.getAttribute("aria-label") !== label) {
    playAll.lastChild.textContent = label;
    playAll.setAttribute("aria-label", label);
  }
  if (!show) return;
  const { offset, items } = catalogProposal;
  const busy = catalogLoading || selectionPending?.offset !== undefined;
  pages.setAttribute("aria-busy", busy);
  const count = byId("page-count");
  const range = `${offset + 1}–${offset + items.length} / ${home.playable}`;
  if (count.textContent !== range) count.textContent = range;
  byId("page-prev").disabled = busy || offset === 0;
  byId("page-next").disabled = busy || offset + items.length >= home.playable;
}

async function requestCatalogPage(offset) {
  const body = { playable_only: true, limit: pageSize, offset };
  const page = await request("/api/mix", body);
  return offset > 0 && offset >= page.total ? request("/api/mix", { ...body, offset: 0 }) : page;
}

async function changeCatalogPage(direction) {
  const offset = catalogProposal.offset + direction * pageSize;
  if (!signedIn || pane !== "library" || proposal.query || catalogLoading
      || selectionPending?.offset !== undefined || offset < 0 || offset >= home.playable) return;
  supersedeSelection();
  const number = selectionRequest;
  const currentSession = session;
  const activeNavigation = navigation;
  const trigger = byId(direction < 0 ? "page-prev" : "page-next");
  const restoreFocus = document.activeElement === trigger;
  const work = { offset };
  selectionPending = work;
  setBusy(work, true);
  renderPages();
  try {
    const page = await requestCatalogPage(offset);
    if (currentSession !== session || number !== selectionRequest || navigation !== activeNavigation) return;
    home.tracks = page.tracks;
    home.playable = page.total;
    if (page.offset === 0) home.items = page.items;
    renderHome();
    replaceCatalog(page);
  } catch (error) {
    if (currentSession === session && number === selectionRequest && navigation === activeNavigation) {
      notice("library-status", error.message);
    }
  } finally {
    setBusy(work, false);
    if (currentSession === session && number === selectionRequest) {
      selectionPending = null;
      renderPages();
      const focusLost = document.activeElement === document.body
        || (document.activeElement === trigger && trigger.disabled);
      if (restoreFocus && navigation === activeNavigation && focusLost) {
        const fallback = byId(direction < 0 ? "page-next" : "page-prev");
        const focus = byId("pages").hidden ? byId("catalog") : trigger.disabled ? fallback : trigger;
        focus.focus({ preventScroll: true });
      }
    }
  }
}

byId("page-prev").addEventListener("click", () => changeCatalogPage(-1));
byId("page-next").addEventListener("click", () => changeCatalogPage(1));

let resultRows = [];
let resultControls = null;

function renderResults() {
  const preview = !!proposal.query;
  renderPages();
  const back = byId("restore-catalog");
  back.textContent = proposal.query?.nextView === "saved" && libraryProposal.query ? "返回上次选歌" : "返回曲库";
  byId("proposal-head").hidden = !preview;
  byId("result-title").textContent = proposal.title;
  const count = proposal.items.length;
  const summary = proposal.kind === "search"
    ? `找到 ${proposal.total} 首${count < proposal.total ? ` · 显示前 ${count} 首` : ""}`
    : `${proposal.spec?.playable_only ? "仅从可播曲目选出" : "选出"} ${count} 首`;
  notice("result-count", preview ? `${summary} · 可播 ${proposal.playable_count} 首` : "");
  const rerank = byId("rerank");
  rerank.hidden = !(proposal.can_rerank || proposal.query?.originalSpec);
  const original = proposal.query?.originalSpec;
  rerank.textContent = original ? "原结果" : "只选可播";
  rerank.setAttribute("aria-label", original ? "查看原选歌结果" : "只从可播曲目重新选");
  byId("reroll").hidden = !proposal.spec;
  byId("save-toggle").hidden = !proposal.spec;
  const warnings = proposal.warnings
    .filter((warning) => !/^\d+ 首当前没有可用音源$/.test(warning))
    .map((warning) => warning === "本次候选没有该场景的适配证据，排序参考已有个人偏好"
      ? "这批歌缺少场景线索，先按平时的偏好排序。" : warning);
  byId("warnings").replaceChildren(...warnings.map((warning) => element("li", "", warning)));
  byId("warnings").hidden = warnings.length === 0;
  notice("empty", proposal.items.length ? ""
    : preview ? "这次没有找到合适的曲目。可以换一句话试试。"
      : home.tracks ? "曲库已有记录。同步 Navidrome 音源后，这里会显示可播曲目。"
        : "还没有可播曲目。可以先同步曲库，或用一句话选歌。");

  const previous = new Map(resultRows.map((entry) => [entry.signature, entry]));
  const rows = byId("results");
  resultRows = proposal.items.map((item, index) => {
    const signature = JSON.stringify([item.key, item.title, item.artists, item.album, item.duration,
      item.playable, item.nav_id, item.qq_mid, item.reasons, proposal.scene]);
    const entry = previous.get(signature) || resultRow(item, proposal.scene, signature);
    previous.delete(signature);
    entry.index = index;
    return entry;
  });
  for (const { row } of previous.values()) row.remove();
  for (const { row, index } of resultRows) {
    if (rows.children[index] !== row) rows.insertBefore(row, rows.children[index] || null);
  }
  resultControls = null;
  renderFeedback();
  renderPersonalMetadata();
  renderPlayer();
}

function recordingId(item) {
  return item?.nav_id ? "recording:" + item.nav_id : item?.key;
}

function renderResultControls() {
  const current = recordingId(track());
  const playing = isPlaying() || media?.phase === "recovering";
  const blocked = !!pending || !stateAvailable;
  const controls = JSON.stringify([current, playing, blocked]);
  if (resultControls === controls) return;
  resultControls = controls;
  byId("play-all").disabled = blocked || !(pane === "mine" ? mineItems() : proposal.items).some((item) => item.playable);
  for (const { row, item, play } of [...resultRows, ...mineRows]) {
    const active = recordingId(item) === current;
    if (active) row.setAttribute("aria-current", "true");
    else row.removeAttribute("aria-current");
    row.dataset.playing = active && playing;
    if (play) {
      play.disabled = blocked;
      play.setAttribute("aria-label", `${active && playing ? "暂停" : "播放"} ${item.title}`);
    }
  }
}

const artThemes = [
  ["sunset", /晚霞|日落|夕阳|夕陽|黄昏|落日|余晖|\b(?:sunsets?|dusk|sundown|twilight)\b/iu],
  ["night", /夜|星|月亮|月光|明月|新月|弯月|\b(?:nights?|midnight|starlight|stars?|starry|moons?|moonlight)\b/iu],
  ["sea", /海|潮汐|浪花|\b(?:sea|seas|ocean|oceans|waves?|tide|tides|shore)\b/iu],
  ["forest", /森林|树林|樹林|松林|竹林|山林|\b(?:forests?|woods|woodland|pines?|trees?)\b/iu],
  ["dawn", /日出|清晨|晨曦|黎明|破晓|\b(?:dawn|sunrise|morning|daybreak)\b/iu],
  ["blue", /蓝天|藍天|蔚蓝|蔚藍|湖畔|湖光|\b(?:blue|azure|lakes?|lakeside)\b/iu],
  ["river", /江南|河流|江水|河畔|\b(?:rivers?|canals?)\b/iu],
  ["letter", /情书|情書|\bletters?\b/iu],
  ["bloom", /花开|花開|樱花|櫻花|玫瑰|恋人|戀人|\b(?:flowers?|blossoms?|roses?|bloom|love)\b/iu],
  ["dunes", /沙漠|沙丘|大漠|\b(?:dunes?|deserts?)\b/iu],
];
const fallbackArt = ["dawn", "bloom", "river", "letter", "dunes", "forest"];
const graphemes = typeof Intl.Segmenter === "function" ? new Intl.Segmenter(undefined, { granularity: "grapheme" }) : null;

function labelSeed(item) {
  return JSON.stringify([item.title, item.artists, item.album]);
}

function discLabel(item, seed) {
  let hash = 2166136261;
  for (const char of seed) hash = Math.imul(hash ^ char.codePointAt(0), 16777619);
  hash >>>= 0;
  const title = item.title.normalize("NFKC").trim();
  const theme = artThemes.find(([, pattern]) => pattern.test(title))?.[0] || fallbackArt[hash % fallbackArt.length];
  return {
    title: item.title, artists: item.artists.join("、"), theme,
    x: 45 + (hash >>> 16) % 28, y: 22 + (hash >>> 24) % 20,
  };
}

function paintArt(art, label) {
  if (!label) {
    delete art.dataset.art;
    art.style.removeProperty("--art-x");
    art.style.removeProperty("--art-y");
    art.querySelector("use").setAttribute("href", "#cover-neutral");
    return;
  }

  art.dataset.art = label.theme;
  art.style.setProperty("--art-x", label.x + "%");
  art.style.setProperty("--art-y", label.y + "%");
  const namespace = "http://www.w3.org/2000/svg";
  let use = art.querySelector("use");
  if (!use) {
    const svg = document.createElementNS(namespace, "svg");
    svg.setAttribute("viewBox", "0 0 120 120");
    svg.setAttribute("focusable", "false");
    use = document.createElementNS(namespace, "use");
    svg.append(use);
    art.append(svg);
  }
  use.setAttribute("href", "#cover-" + label.theme);
}

function engrave(path, value) {
  const arc = byId(path.getAttribute("href").slice(1));
  const maxLength = arc.getTotalLength() * .9;
  const parts = [];
  for (const part of graphemes ? graphemes.segment(value.trim()) : value.trim()) {
    parts.push(part.segment ?? part);
    if (parts.length === 33) break;
  }
  let truncated = parts.length > 32;
  if (truncated) parts.pop();
  while (parts.length) {
    path.textContent = parts.join("") + (truncated ? "…" : "");
    if (path.getComputedTextLength() <= maxLength) return;
    parts.pop();
    truncated = true;
  }
  path.textContent = "";
}

function songContent(song, item) {
  const art = element("span", "art");
  paintArt(art, discLabel(item, labelSeed(item)));
  art.setAttribute("aria-hidden", "true");
  const copy = element("span", "track-copy");
  const title = element("span", "track-title", item.title);
  title.title = item.title;
  const metadata = item.artists.join("、");
  const artists = element("span", "track-meta", metadata);
  artists.title = [metadata, item.album].filter(Boolean).join(" / ");
  const pills = element("span", "track-pills");
  pills.hidden = true;
  copy.append(title, artists, pills);
  song.append(art, copy);
  return pills;
}

function resultRow(item, scene, signature, playRow = playProposal) {
  const row = element("li", "result");
  row.dataset.key = item.key;
  const entry = { row, item, signature, controls: [] };
  const line = element("div", "track-row");
  let song;
  if (item.playable) {
    song = entry.play = button("", () => {
      if (!pending && recordingId(track()) === recordingId(item)) togglePlayback();
      else playRow(entry.index);
    }, "song");
    song.dataset.playKey = item.key;
    song.setAttribute("aria-label", "播放 " + item.title);
  } else {
    song = element("div", "song");
  }
  entry.pills = songContent(song, item);
  const time = element("span", "track-time", item.playable ? secondsText(item.duration || NaN) : "暂无音源");
  if (!item.playable && typeof item.qq_mid === "string" && /^[A-Za-z0-9]+$/.test(item.qq_mid)) {
    const link = element("a", "qq-link", "QQ 音乐 ↗");
    link.href = "https://i2.y.qq.com/a/song/" + encodeURIComponent(item.qq_mid);
    link.target = "_blank";
    link.rel = "noreferrer noopener";
    link.setAttribute("aria-label", `在 QQ 音乐中打开 ${item.title}（新标签页）`);
    time.append(" ", link);
  }
  line.append(song, time, feedbackDetails(entry, scene));
  row.append(line);
  return entry;
}

const snoozeDays = 14;

function feedbackDetails(entry, scene) {
  const { item } = entry;
  const details = element("details", "track-details");
  const summary = element("summary");
  const reasons = item.reasons || [];
  summary.setAttribute("aria-label", reasons.length ? "选歌理由与反馈" : "曲目反馈");
  summary.append(icon("more"));
  const info = element("div", "track-info");
  info.append(element("p", "track-full-title", item.title));
  const metadata = [...item.artists, item.album].filter(Boolean).join(" / ");
  if (metadata) info.append(element("p", "", metadata));
  if (reasons.length) {
    const list = element("ul");
    list.append(...reasons.map((reason) => element("li", "", reason)));
    info.append(list);
  }
  const actions = element("div", "feedback-actions");
  const status = element("p", "feedback-status");
  status.setAttribute("role", "status");
  status.hidden = true;
  const choices = [
    ["like", "全局喜欢", ""],
    ["dislike", "全局不喜欢", ""],
  ];
  if (scene) choices.push(["fit", "适合这个场景", scene], ["avoid", "不适合这个场景", scene]);
  choices.push(
    ["snooze", `${scene ? "当前场景" : "全局"}暂时少听（${snoozeDays} 天）`, scene],
    ["reset", "清除全局偏好", "", scene ? "reset-global" : "reset"],
  );
  if (scene) choices.push(["reset", "清除当前场景偏好", scene]);
  for (const [action, label, scope, selector = action] of choices) {
    const control = button(label, () => writeFeedback(item, action, scope, status));
    control.dataset.action = selector;
    entry.controls.push({ control, action, scope });
    actions.append(control);
  }
  info.append(actions, status);
  details.append(summary, info);
  details.addEventListener("toggle", () => {
    if (!details.open || entry.personal) return;
    info.append(...personalDetails(entry));
    renderPersonalMetadata();
  });
  return details;
}

function preferenceEntry(key) {
  if (!preferenceStates.has(key)) preferenceStates.set(key, { scopes: new Map(), version: 0 });
  return preferenceStates.get(key);
}

function applyPreferences(item, scene, states) {
  const { key } = item;
  const entry = preferenceEntry(recordingId(item));
  const values = states && Object.hasOwn(states, key) ? states[key] : null;
  const scopes = [["", values?.global]];
  if (scene) scopes.push([scene, values?.scene]);
  for (const [scope, actions] of scopes) {
    if (Array.isArray(actions)) entry.scopes.set(scope, actions);
    else entry.scopes.delete(scope);
  }
}

function renderFeedback(changedId) {
  for (const entry of [...resultRows, ...mineRows, ...(nowDetails ? [nowDetails] : [])]) {
    const id = recordingId(entry.item);
    if (changedId && id !== changedId) continue;
    const scopes = preferenceStates.get(id)?.scopes;
    for (const { control, action, scope } of entry.controls) {
      const actions = scopes?.get(scope);
      control.disabled = !actions || feedbackWrites.has(id);
      if (action !== "reset") control.setAttribute("aria-pressed", actions?.includes(action) || false);
    }
  }
  renderHeart();
}

function renderHeart() {
  const item = displayTrack();
  const heart = byId("heart");
  const id = recordingId(item);
  const actions = preferenceStates.get(id)?.scopes.get("");
  heart.setAttribute("aria-pressed", actions?.includes("like") || false);
  heart.disabled = !signedIn || !actions || feedbackWrites.has(id);
}

function loadPreferences() {
  if (!signedIn) return;
  const scene = pane === "library" ? proposal.scene : "";
  const items = pane === "mine" ? mineItems() : pane === "queue" ? state.items : proposal.items;
  const player = displayTrack();
  const extra = player && !items.some(item => recordingId(item) === recordingId(player)) ? player : null;
  const extraId = recordingId(extra);
  if (preferenceContext?.items === items && preferenceContext.scene === scene && preferenceContext.extraId === extraId) return;
  const context = { items, scene, extraId };
  preferenceContext = context;
  const currentSession = session;
  const targets = [...new Map([...items, ...(extra ? [extra] : [])].map(item => [item.key, item])).values()];
  for (let offset = 0; offset < targets.length; offset += pageSize) {
    const batch = targets.slice(offset, offset + pageSize);
    const versions = batch.map(item => preferenceEntry(recordingId(item)).version);
    const keys = batch.map(item => item.key);
    request("/api/preferences", { keys, scene }).then(({ states }) => {
      if (currentSession !== session || preferenceContext !== context) return;
      for (const [index, item] of batch.entries()) {
        const id = recordingId(item);
        if (!feedbackWrites.has(id) && preferenceEntry(id).version === versions[index]) {
          applyPreferences(item, scene, states);
        }
      }
      renderFeedback();
    }).catch((error) => {
      if (currentSession === session && preferenceContext === context && error.retryable) preferenceContext = null;
    });
    request("/api/track-meta", { keys }).then(({ meta }) => {
      if (currentSession !== session || preferenceContext !== context) return;
      for (const item of batch) {
        if (Object.hasOwn(meta, item.key)) trackMetadata.set(recordingId(item), meta[item.key]);
      }
      renderPersonalMetadata();
    }).catch(() => {});
  }
}

async function writeFeedback(item, action, scene, status) {
  const { key } = item;
  const id = recordingId(item);
  const entry = preferenceStates.get(id);
  const actions = entry?.scopes.get(scene);
  if (!signedIn || !actions || feedbackWrites.has(id)) return;
  const currentSession = session;
  const selected = proposal;
  const enabled = action !== "reset" ? !actions.includes(action) : undefined;
  if (!status && heartError && byId("player-status").textContent === heartError) notice("player-status");
  feedbackWrites.add(id);
  entry.version++;
  renderFeedback(id);
  let message;
  let failed = false;
  try {
    const result = await request("/api/feedback", {
      key, action, scene,
      ...(action === "reset" ? {} : { enabled }),
      ...(action === "snooze" ? { days: snoozeDays } : {}),
    });
    if (currentSession !== session) return;
    if (result.ok !== true) throw new Error("未能保存偏好，请重试。");
    const { states } = await request("/api/preferences", { keys: [key], scene });
    if (currentSession !== session) return;
    applyPreferences(item, scene, states);
    const active = entry.scopes.get(scene);
    if (!active || (action === "reset" ? active.length !== 0 : active.includes(action) !== enabled)) {
      throw new Error("未能确认偏好，请重试。");
    }
    message = action === "reset" ? "已清除偏好" : enabled ? "已记录" : "已取消";
    if (!scene && ["like", "dislike", "reset"].includes(action)) refreshPersonal();
  } catch (error) {
    if (currentSession !== session) return;
    entry.scopes.delete(scene);
    preferenceContext = null;
    message = error.message;
    failed = true;
  } finally {
    if (currentSession === session) {
      entry.version++;
      feedbackWrites.delete(id);
      renderFeedback(id);
      if (proposal.scene !== scene && !entry.scopes.has(proposal.scene)) preferenceContext = null;
      loadPreferences();
    }
  }
  if (status?.isConnected && (proposal === selected || proposal.scene === selected.scene)) {
    status.textContent = message;
    status.hidden = false;
  } else if (!status && failed && recordingId(displayTrack()) === id) {
    heartError = message;
    notice("player-status", message);
  }
}

byId("heart").addEventListener("click", () => {
  const item = displayTrack();
  if (item) writeFeedback(item, "like", "");
});

const emptyMineItems = [];
const mineSources = { liked_tracks: "favorites", recent_tracks: "recent", top_tracks: "recent", collections: "collection" };
const presetTags = ["写代码", "通勤", "放松", "运动", "睡前", "纯音乐"];
const timeLabels = { morning: "上午", afternoon: "下午", evening: "傍晚", late_night: "夜晚" };

function mineItems() {
  return (mine.view === "collections" ? mine.folder?.items : mine.snapshot?.[mine.view]) || emptyMineItems;
}

function playMine(index) {
  playProposal(index, mineItems(), { source: mineSources[mine.view], scene: "" });
}

function namedInput(label, maximum, { required = false, value = "" } = {}) {
  const input = element("input");
  input.maxLength = maximum;
  input.placeholder = label;
  input.setAttribute("aria-label", label);
  input.required = required;
  input.value = value;
  return input;
}

function personalForm(label, inputs, apply) {
  const form = element("form", "personal-form");
  const submit = element("button", "quiet", label);
  submit.type = "submit";
  form.append(...inputs, submit);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    submit.disabled = true;
    try { await apply(); } finally { submit.disabled = false; }
  });
  return form;
}

function collectionForm(label, status, apply, value = "") {
  const input = namedInput("收藏夹名称", 200, { required: true, value });
  return personalForm(label, [input], async () => {
    const name = input.value.trim();
    if (name && await apply(name, status)) input.value = "";
  });
}

function detailStatus(node, text) {
  node.textContent = text;
  node.hidden = !text;
}

function personalGroup(label, onOpen) {
  const group = element("div", "personal-group");
  const content = element("div");
  const trigger = button(label, () => {
    content.hidden = !content.hidden;
    trigger.setAttribute("aria-expanded", !content.hidden);
    if (!content.hidden) onOpen?.();
  });
  trigger.setAttribute("aria-expanded", "false");
  content.hidden = true;
  group.append(trigger, content);
  return { group, content, trigger };
}

function personalDetails(entry) {
  const { item } = entry;
  const tagChips = element("div", "personal-actions");
  const memberChips = element("div", "personal-actions");
  const status = element("p", "feedback-status");
  status.setAttribute("role", "status");
  status.hidden = true;
  const tags = personalGroup("标签与备注");
  const folders = personalGroup("收藏夹", () => loadCollections(status));
  const addTag = (labels, note = "") => changePersonal("/api/annotations", { key: item.key, tags: labels, note }, status);
  const presets = element("div", "personal-actions");
  for (const tag of presetTags) presets.append(button(tag, () => addTag([tag])));
  const tagInput = namedInput("自定义标签", 80);
  const noteInput = namedInput("备注", 1000);
  const annotationForm = personalForm("保存", [tagInput, noteInput], async () => {
    const tag = tagInput.value.trim();
    const note = noteInput.value.trim();
    if (!tag && !note) return;
    if (await addTag(tag ? [tag] : [], note)) tagInput.value = noteInput.value = "";
  });
  tags.content.append(tagChips, presets, annotationForm);
  const create = personalGroup("+ 新建收藏夹");
  create.content.append(collectionForm("创建并加入", status, async (name) => {
    const folder = await changePersonal("/api/collections", { action: "create", name }, status);
    if (!folder) return false;
    const added = await changePersonal("/api/collections", {
      action: "add", collection_id: folder.collection_id, key: item.key,
    }, status);
    if (added && !create.content.hidden) create.trigger.click();
    return added;
  }));
  folders.content.append(memberChips, create.group);
  entry.personal = { tagChips, memberChips, status };
  return [tags.group, folders.group, status];
}

function renderPersonalMetadata() {
  for (const entry of [...resultRows, ...mineRows, ...queueRows, ...(nowDetails ? [nowDetails] : [])]) {
    const meta = trackMetadata.get(recordingId(entry.item));
    const playCount = meta?.play_count ?? entry.item.play_count ?? 0;
    const annotations = meta?.annotations || [];
    if (entry.pills && (entry.pillMeta !== meta || entry.pillCount !== playCount)) {
      const tags = [...new Set(annotations.map(row => row.tag).filter(Boolean))].slice(0, 3);
      const labels = playCount ? [`${playCount} 次`, ...tags] : tags;
      entry.pills.replaceChildren(...labels.map(label => element("span", "track-pill", label)));
      entry.pills.hidden = !labels.length;
      entry.pillMeta = meta;
      entry.pillCount = playCount;
    }
    if (!entry.personal || (entry.drawerMeta === meta && entry.drawerCollections === mine.collections)) continue;
    const { key } = entry.item;
    const { tagChips, memberChips, status } = entry.personal;
    tagChips.replaceChildren(...annotations.map((annotation) => {
      const label = [annotation.tag, annotation.note].filter(Boolean).join(" · ");
      const remove = button(label + " ×", () => changePersonal("/api/annotations", {
        key, annotation_id: annotation.annotation_id, enabled: false,
      }, status));
      remove.setAttribute("aria-label", "移除标注 " + label);
      return remove;
    }));
    const memberships = new Set(meta?.collections.map(folder => folder.collection_id));
    memberChips.replaceChildren(...(mine.collections ?? meta?.collections ?? []).map((folder) => {
      const added = memberships.has(folder.collection_id);
      const toggle = button(folder.name, () => changePersonal("/api/collections", {
        action: added ? "remove" : "add", key, collection_id: folder.collection_id,
      }, status));
      toggle.setAttribute("aria-pressed", added);
      toggle.disabled = !meta;
      return toggle;
    }));
    entry.drawerMeta = meta;
    entry.drawerCollections = mine.collections;
  }
}

function renderNowDetails(item) {
  const holder = byId("now-details");
  holder.hidden = !item || !signedIn;
  if (holder.hidden || nowDetails?.item.key === item.key) return;
  nowDetails = { item, controls: [] };
  const details = feedbackDetails(nowDetails, "");
  details.className = "";
  const summary = details.firstElementChild;
  summary.replaceChildren(element("span", "", "曲目标注与收藏"));
  summary.removeAttribute("aria-label");
  holder.replaceChildren(details);
  renderFeedback();
  renderPersonalMetadata();
}

function renderMine() {
  const profile = mine.snapshot?.summary;
  byId("mine-stats").hidden = !profile;
  if (profile) {
    const minutes = Math.floor(profile.total_listened_ms / 60000);
    byId("mine-plays").textContent = profile.total_plays;
    byId("mine-likes").textContent = profile.liked_count;
    byId("mine-time").textContent = minutes >= 60 ? `${Math.floor(minutes / 60)} 小时 ${minutes % 60} 分`
      : minutes ? `${minutes} 分钟` : `${Math.floor(profile.total_listened_ms / 1000)} 秒`;
    const busiest = Object.entries(profile.time_buckets).sort((a, b) => b[1] - a[1])[0];
    byId("mine-hour").textContent = timeLabels[busiest?.[0]] || "—";
  }
  for (const tab of byId("mine-tabs").children) tab.setAttribute("aria-pressed", tab.dataset.view === mine.view);
  renderMineTracks();
}

function renderMineTracks() {
  const list = byId("mine-tracks");
  const previous = new Map(mineRows.map(entry => [entry.signature, entry]));
  const collectionId = mine.view === "collections" ? mine.selected : null;
  mineRows = mineItems().map((item, index) => {
    const signature = JSON.stringify([collectionId, item.key, item.nav_id, item.title, item.artists,
      item.album, item.duration, item.playable, item.note]);
    let entry = previous.get(signature);
    if (!entry) {
      entry = resultRow(item, "", signature, playMine);
      if (collectionId) {
        if (item.note) entry.row.append(element("p", "collection-note muted", item.note));
        const remove = button("移出收藏夹", () => changePersonal("/api/collections", {
          action: "remove", collection_id: collectionId, key: item.key,
        }, byId("mine-status")), "quiet collection-remove");
        remove.setAttribute("aria-label", "移出收藏夹 " + item.title);
        entry.row.append(remove);
      }
    }
    entry.item = item;
    entry.index = index;
    previous.delete(signature);
    return entry;
  });
  for (const entry of previous.values()) entry.row.remove();
  for (const { row, index } of mineRows) {
    if (list.children[index] !== row) list.insertBefore(row, list.children[index] || null);
  }
  list.hidden = !mineRows.length;
  resultControls = null;
  renderResultControls();
  renderFeedback();
  renderPersonalMetadata();
}

function renderCollections() {
  const tools = byId("collection-tools");
  const list = byId("collection-list");
  const show = mine.view === "collections";
  tools.hidden = !show;
  list.hidden = !show || !!mine.selected || !mine.collections?.length;
  if (!show) return;
  const status = byId("mine-status");
  const folder = mine.folder?.collection;
  if (folder) {
    const head = element("div", "collection-head");
    const back = button("返回收藏夹", () => selectCollection(null));
    const rename = element("details");
    rename.append(element("summary", "quiet", "重命名"),
      collectionForm("保存名称", status, (name) => changePersonal("/api/collections", {
        action: "rename", collection_id: folder.collection_id, name,
      }, status), folder.name));
    const deletion = element("details");
    deletion.append(element("summary", "quiet", "删除"),
      button("确认删除收藏夹", () => changePersonal("/api/collections", {
        action: "delete", collection_id: folder.collection_id,
      }, status)));
    head.append(back, element("h2", "", folder.name), rename, deletion);
    tools.replaceChildren(head);
    if (folder.description) tools.append(element("p", "muted", folder.description));
  } else if (mine.selected) {
    tools.replaceChildren(button("返回收藏夹", () => selectCollection(null)));
  } else if (!tools.firstElementChild?.matches(".personal-form")) {
    tools.replaceChildren(collectionForm("新建收藏夹", status,
      (name) => changePersonal("/api/collections", { action: "create", name }, status)));
  }
  list.replaceChildren(...(mine.collections || []).map((collection) => {
    const row = element("li");
    const open = button("", () => selectCollection(collection.collection_id), "saved-entry");
    open.append(element("span", "", collection.name),
      element("span", "collection-count", `${collection.track_count} 首`), icon("chevron"));
    row.append(open);
    return row;
  }));
}

function mineEmpty() {
  const messages = {
    liked_tracks: "还没有喜欢的曲目。",
    recent_tracks: "还没有收听记录。",
    top_tracks: "还没有播放统计。",
    collections: mine.selected ? "这个收藏夹还没有曲目。" : "还没有收藏夹。",
  };
  const hasContent = mine.view === "collections" && !mine.selected ? mine.collections?.length : mineItems().length;
  notice("mine-status", hasContent ? "" : messages[mine.view]);
}

async function refreshInsights() {
  if (!signedIn) return;
  const current = mine;
  const version = ++insightRequest;
  if (!mine.snapshot) notice("mine-status", "正在读取收听记录…");
  try {
    const data = await request("/api/insights");
    if (mine !== current || version !== insightRequest) return;
    mine.snapshot = data;
    mine.collections = data.collections;
    renderMine();
    if (mine.view === "collections" && !mine.selected) renderCollections();
    if (mine.view !== "collections" || !mine.selected) mineEmpty();
    if (pane === "mine") loadPreferences();
  } catch (error) {
    if (mine === current && version === insightRequest && pane === "mine") notice("mine-status", error.message);
  }
}

async function loadCollections(status) {
  if (!signedIn || mine.collections) return;
  const current = mine;
  collectionListRequest ??= request("/api/collections").finally(() => {
    if (mine === current) collectionListRequest = null;
  });
  try {
    const { collections } = await collectionListRequest;
    if (mine === current && !mine.collections) {
      mine.collections = collections;
      renderPersonalMetadata();
    }
  } catch (error) {
    if (mine === current) detailStatus(status, error.message);
  }
}

async function selectCollection(collectionId) {
  const version = ++collectionRequest;
  const current = mine;
  if (collectionId !== mine.selected) mine.folder = null;
  mine.selected = collectionId;
  renderCollections();
  renderMineTracks();
  if (!collectionId) return mineEmpty();
  if (!mine.folder) notice("mine-status", "正在打开收藏夹…");
  try {
    const folder = await request("/api/collections/tracks", { collection_id: collectionId });
    if (mine !== current || version !== collectionRequest) return;
    mine.folder = folder;
    renderCollections();
    renderMineTracks();
    mineEmpty();
    loadPreferences();
  } catch (error) {
    if (mine === current && version === collectionRequest) notice("mine-status", error.message);
  }
}

function refreshPersonal() {
  preferenceContext = null;
  loadPreferences();
  if (pane === "mine") refreshInsights();
}

async function changePersonal(path, body, status) {
  if (!signedIn || personalWrite) return false;
  personalWrite = true;
  const current = mine;
  try {
    const result = await request(path, body);
    if (mine !== current) return false;
    if (result.collections) {
      ++insightRequest;
      mine.collections = result.collections;
      renderPersonalMetadata();
      if (mine.view === "collections") {
        if (body.action === "delete" && mine.selected === body.collection_id) await selectCollection(null);
        else if (mine.selected && mine.selected === body.collection_id) await selectCollection(mine.selected);
        else renderCollections();
      }
    }
    refreshPersonal();
    if (status !== byId("mine-status") || !result.collections) detailStatus(status, "已保存");
    return result;
  } catch (error) {
    if (mine === current) detailStatus(status, error.message);
    return false;
  } finally {
    if (mine === current) personalWrite = false;
  }
}

byId("mine-tabs").addEventListener("click", (event) => {
  const view = event.target.closest("button")?.dataset.view;
  if (!view || view === mine.view) return;
  mine.view = view;
  renderMine();
  renderCollections();
  if (view === "collections" && mine.selected) selectCollection(mine.selected);
  else if (mine.snapshot) mineEmpty();
  else refreshInsights();
  loadPreferences();
});

async function selectMix({ body, title, nextView, originalSpec }, successMessage = "", reveal = true) {
  const number = ++selectionRequest;
  const currentSession = session;
  const view = byId(pane + "-view");
  const initialTop = view.scrollTop;
  const initialPage = window.scrollY;
  const initialFocus = document.activeElement;
  const phrase = byId("request").value;
  const activeNavigation = navigation;
  const work = { body, title, nextView, originalSpec };
  setBusy(work, true);
  if (selectionPending) setBusy(selectionPending, false);
  selectionPending = work;
  if (reveal) {
    offerProposal(null);
    closePanel("save-toggle", "save-form");
  }
  updateSaveButton();
  renderPages();
  try {
    notice("library-status");
    const data = await request("/api/mix", body);
    if (currentSession !== session || number !== selectionRequest) return;
    const next = { title: data.kind === "search" ? "搜索结果" : title, ...data, query: {
      body: data.spec ? { spec: data.spec } : body,
      title, nextView, originalSpec,
    } };
    if (!reveal) {
      if (nextView !== "saved") libraryProposal = next;
      proposal = next;
      renderResults();
    } else if (navigation !== activeNavigation || Math.abs(view.scrollTop - initialTop) > 3
        || Math.abs(window.scrollY - initialPage) > 3 || byId("request").value !== phrase
        || (document.activeElement !== initialFocus && document.activeElement !== document.body)) {
      offerProposal(next);
      notice("library-status", "选歌完成，点「看结果」打开。", 2400);
      return;
    } else {
      openProposal(next);
    }
    notice("library-status", successMessage, 2400);
  } catch (error) {
    if (currentSession === session && number === selectionRequest) {
      if (nextView === "request") failedSearchRequest = number;
      notice("library-status", error.message);
    }
  } finally {
    setBusy(work, false);
    if (currentSession === session && number === selectionRequest) {
      selectionPending = null;
      updateSaveButton();
    }
  }
}

function reroll() {
  const seed = Array.from(crypto.getRandomValues(new Uint8Array(16)),
    (value) => value.toString(16).padStart(2, "0")).join("");
  selectMix({
    body: { spec: { ...proposal.spec, mode: "random", seed } },
    title: "为你选的歌", nextView: "request", originalSpec: proposal.query.originalSpec,
  });
}

function resetSearch() {
  byId("request").value = "";
  restoreLibrary(catalogProposal);
}

function onSearchInput(event) {
  if (pane !== "library" || event.isComposing || event.target.value.trim()) return;
  const selection = selectionPending || waitingProposal?.query || proposal.query;
  if (selection?.nextView === "request" || failedSearchRequest === selectionRequest) resetSearch();
}

byId("request").addEventListener("input", onSearchInput);
byId("request").addEventListener("compositionend", onSearchInput);
byId("mix-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const phrase = byId("request").value.trim();
  if (!phrase) return resetSearch();
  if (phrase === "换一批" && proposal.spec) reroll();
  else selectMix({ body: { text: phrase }, title: "为你选的歌", nextView: "request" });
});
byId("reroll").addEventListener("click", reroll);
byId("rerank").addEventListener("click", () => {
  const { title, nextView, originalSpec } = proposal.query;
  const body = originalSpec ? { spec: originalSpec } : { spec: proposal.spec, playable_only: true };
  selectMix({ body, title, nextView, originalSpec: originalSpec ? undefined : proposal.spec });
});

let savedVersion = 0;
byId("save-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = byId("mix-name");
  const name = input.value.trim();
  const selected = proposal;
  if (!name || !selected.spec || savingMix || selectionPending) return;
  const currentSession = session;
  const work = {};
  savingMix = true;
  setBusy(work, true);
  updateSaveButton();
  notice("save-status");
  try {
    const saved = await request("/api/mixes/save", { name, spec: selected.spec });
    if (currentSession !== session) return;
    savedVersion++;
    home.mixes = saved.mixes;
    fillSaved();
    if (proposal === selected && !selectionPending) {
      if (input.value.trim() === name) {
        input.value = "";
        closePanel("save-toggle", "save-form", pane === "library" && byId("save-form").contains(document.activeElement));
      }
      notice("save-status", `已保存选歌规则「${saved.name}」`);
    }
  } catch (error) {
    if (currentSession === session && proposal === selected && !selectionPending) notice("save-status", error.message);
  } finally {
    setBusy(work, false);
    if (currentSession === session) {
      savingMix = false;
      updateSaveButton();
    }
  }
});

byId("sync").addEventListener("click", async () => {
  if (!signedIn || catalogLoading) return;
  catalogLoading = true;
  if (selectionPending?.offset !== undefined) supersedeSelection();
  renderPages();
  byId("sync").disabled = true;
  byId("sync").setAttribute("aria-busy", "true");
  const currentSession = session;
  const revision = selectionRequest;
  const namesVersion = savedVersion;
  const work = {};
  setBusy(work, true);
  notice("library-status");
  try {
    const data = await request("/api/sync", {});
    if (currentSession !== session) return;
    flushTelemetry();
    refreshPersonal();
    await offline?.start("refresh");
    if (currentSession !== session) return;
    const lastOffset = Math.max(0, Math.ceil(data.playable / pageSize) - 1) * pageSize;
    const offset = Math.min(catalogProposal.offset, lastOffset);
    let page;
    try {
      if (offset) page = await requestCatalogPage(offset);
    } finally {
      if (currentSession === session) {
        if (page) {
          data.tracks = page.tracks;
          data.playable = page.total;
          if (page.offset === 0) data.items = page.items;
        }
        receiveHome(namesVersion === savedVersion ? data : { ...data, mixes: home.mixes }, page);
      }
    }
    if (currentSession !== session) return;
    if (revision !== selectionRequest || selectionPending) return;
    if (proposal.query) await selectMix(proposal.query, "曲库已同步，选歌结果已更新。", false);
    else notice("library-status", "曲库已同步。", 2400);
  } catch (error) {
    if (currentSession === session && revision === selectionRequest) notice("library-status", error.message);
  } finally {
    setBusy(work, false);
    if (currentSession === session) {
      catalogLoading = false;
      renderPages();
      byId("sync").disabled = false;
      byId("sync").removeAttribute("aria-busy");
    }
  }
});

function owns() {
  return signedIn && state.owner === device;
}

function track() {
  return state.items[state.index];
}

function readPosition() {
  if (positionTarget) return positionTarget.ms;
  if (media?.key === track()?.key && audio.readyState >= 1 && Number.isFinite(audio.currentTime)
      && media?.phase !== "retry") {
    return Math.max(0, Math.round(audio.currentTime * 1000));
  }
  return state.position_ms;
}

function isPlaying() {
  return owns() && !pageHidden && media?.phase !== "recovering" && !audio.paused && !audio.ended && !audio.muted;
}

function renderTimeline() {
  const item = displayTrack();
  const duration = owns() && media?.key === item?.key && Number.isFinite(audio.duration)
    ? audio.duration : item?.duration || 0;
  const position = (owns() ? readPosition() : state.position_ms) / 1000;
  const seek = byId("seek");
  if (!seekEditing) {
    seek.max = Math.round(duration * 1000);
    seek.value = Math.round(position * 1000);
    seek.setAttribute("aria-valuetext", secondsText(position));
    byId("elapsed").textContent = secondsText(position);
    setProgress(seek);
  }
  byId("duration").textContent = secondsText(duration || NaN);
  seek.disabled = !owns() || !!pending || !duration;
}

function setProgress(seek) {
  const progress = Number(seek.max) ? Number(seek.value) / Number(seek.max) * 100 : 0;
  seek.style.setProperty("--progress", progress + "%");
}

let queueControls = null;

function renderQueue() {
  if (renderedQueueVersion !== queueVersion) {
    queueRows = state.items.map((item, index) => {
      const row = element("li");
      const song = button("", () => {
        if (index === state.index) togglePlayback();
        else move(index, "select_other", { source: "queue", scene: "" });
      }, "song");
      song.setAttribute("aria-label", "播放 " + item.title);
      const pills = songContent(song, item);
      row.append(song);
      return { row, item, pills };
    });
    byId("queue-list").replaceChildren(...queueRows.map(entry => entry.row));
    renderPersonalMetadata();
    renderedQueueVersion = queueVersion;
    byId("queue-size").textContent = `${state.items.length} 首`;
    byId("queue-empty").hidden = state.items.length !== 0;
    byId("queue-list").hidden = state.items.length === 0;
    queueControls = null;
  }
  const blocked = !owns() || !!pending;
  const playing = isPlaying() || media?.phase === "recovering";
  const controls = JSON.stringify([state.index, playing, blocked]);
  if (queueControls === controls) return;
  queueControls = controls;
  for (const [index, row] of Array.from(byId("queue-list").children).entries()) {
    const active = index === state.index;
    if (active) row.setAttribute("aria-current", "true");
    else row.removeAttribute("aria-current");
    row.dataset.playing = active && playing;
    const song = row.firstElementChild;
    song.disabled = blocked;
    const title = state.items[index].title;
    song.setAttribute("aria-label", `${active && playing ? "暂停" : "播放"} ${title}`);
  }
}

function previewTrack() {
  return proposal.items.find((item) => item.playable) || home.items.find((item) => item.playable);
}

function displayTrack() {
  return track() || previewTrack();
}

let renderedLabel = null;

function renderDiscLabel(item) {
  const seed = item ? labelSeed(item) : null;
  if (seed === renderedLabel) return false;
  const previous = renderedLabel;
  renderedLabel = seed;
  const art = byId("disc-art");
  const title = byId("disc-title");
  const artist = byId("disc-artist");
  byId("cover").dataset.labeled = Boolean(item);
  if (!item) {
    finishAnimation(art);
    paintArt(art, null);
    title.textContent = "";
    artist.textContent = "";
    return false;
  }
  const label = discLabel(item, seed);
  paintArt(art, label);
  engrave(title, label.title);
  engrave(artist, label.artists);
  if (previous) animateElement(art, [{ opacity: .45 }, { opacity: 1 }], 220);
  return Boolean(previous);
}

function renderDiscSpin() {
  const flowing = offline?.local
    ? !audio.paused && !audio.ended && audio.readyState >= 3
    : isPlaying() && media?.phase === "active" && media.key === track()?.key && media.flowing;
  const spinning = String(!!flowing && !audio.seeking && !audio.error);
  const player = byId("player");
  if (player.dataset.spinning !== spinning) player.dataset.spinning = spinning;
  const sheet = byId("lyrics-sheet");
  if (sheet.dataset.spinning !== spinning) sheet.dataset.spinning = spinning;
}

function renderPlayer() {
  if (offline?.local) return renderOfflinePlayer();
  byId("repeat").hidden = false;
  byId("shuffle").hidden = false;
  const item = track();
  const display = displayTrack();
  const playing = isPlaying();
  const local = owns();
  const busy = !!pending;
  const remote = !!item && !local;
  const player = byId("player");
  const busyChanged = player.dataset.pending !== undefined && player.dataset.pending !== String(busy);
  player.dataset.ready = signedIn;
  player.dataset.queued = !!item;
  player.dataset.local = local;
  player.dataset.playing = playing;
  player.dataset.pending = busy;
  renderDiscSpin();

  const title = byId("now-title");
  const artists = byId("now-artists");
  const name = display?.title || "开始听歌";
  const artistNames = display?.artists.join("、") || "";
  if (title.textContent !== name) title.textContent = name;
  title.title = name;
  artists.title = artistNames;
  notice("now-artists", artistNames);
  if (renderDiscLabel(signedIn ? display : null)) {
    animateElement(title.parentElement, [
      { opacity: .35, transform: "translateY(4px)" }, { opacity: 1, transform: "none" },
    ], 190);
  }
  const preparing = media?.phase === "recovering";
  const status = preparing ? "正在准备播放…" : busy ? "正在切换…" : (local ? playing : state.playing) ? "正在播放" : "已暂停";
  notice("now-status", item ? status : display ? "可播放" : "");
  byId("timeline").hidden = !display;
  byId("transport").hidden = remote || !display;
  byId("heart").hidden = !display;
  byId("relay").hidden = !remote;
  const play = byId("play");
  const label = preparing ? "取消准备" : playing ? "暂停" : "播放";
  if (play.getAttribute("aria-label") !== label) {
    play.title = label;
    play.setAttribute("aria-label", label);
  }
  const playIcon = playing || preparing ? "#icon-pause" : "#icon-play";
  const playUse = play.querySelector("use");
  const iconChanged = playUse.getAttribute("href") !== playIcon;
  if (iconChanged) playUse.setAttribute("href", playIcon);
  if (signedIn && !remote && (iconChanged || busyChanged)) {
    animateElement(playUse.ownerSVGElement, [
      { opacity: .4, transform: "scale(.86)" }, { opacity: 1, transform: "none" },
    ], 160);
  }
  play.disabled = busy || !stateAvailable || !display || (!!item && !local);
  for (const id of ["prev", "next", "repeat", "shuffle"]) {
    byId(id).disabled = busy || !local || !item;
  }
  byId("shuffle").disabled ||= preparing;
  byId("next").disabled ||= state.index === state.items.length - 1 && state.repeat !== "all";
  const repeat = byId("repeat");
  repeat.title = repeats[state.repeat];
  repeat.setAttribute("aria-label", repeats[state.repeat]);
  repeat.dataset.mode = state.repeat;
  repeat.querySelector("use").setAttribute("href", state.repeat === "one" ? "#icon-repeat-one" : "#icon-repeat");
  byId("shuffle").setAttribute("aria-pressed", state.shuffle);
  byId("claim").hidden = !remote;
  byId("claim").disabled = busy || !stateAvailable;
  const owner = byId("owner");
  const ownerText = remote ? `${state.playing ? "正在播放" : "上次暂停"} · ${state.label || "另一台设备"}` : "";
  if (owner.textContent !== ownerText) owner.textContent = ownerText;
  renderTimeline();
  renderQueue();
  renderResultControls();
  renderHeart();
  renderNowDetails(item);
  loadPreferences();
  renderMediaSession(item, local, playing);
}

function renderOfflinePlayer() {
  const item = offline.local.item;
  const preparing = media?.phase === "recovering";
  const playing = !!item && !preparing && !audio.paused && !audio.ended;
  const player = byId("player");
  const index = offline.tracks.findIndex((entry) => entry.sha256 === item?.sha256);
  player.dataset.ready = true;
  player.dataset.queued = !!item;
  player.dataset.local = true;
  player.dataset.playing = playing;
  player.dataset.pending = false;
  renderDiscSpin();
  renderDiscLabel(item);
  byId("now-title").textContent = item?.title || "选择本机歌曲";
  byId("now-title").title = item?.title || "";
  notice("now-artists", item?.artists.join("、"));
  notice("now-status", preparing ? "正在准备播放…" : playing ? "正在离线播放" : "");
  for (const id of ["heart", "relay", "shuffle", "repeat"]) byId(id).hidden = true;
  byId("now-details").hidden = true;
  byId("transport").hidden = false;
  byId("timeline").hidden = !item;
  const play = byId("play");
  play.disabled = !offline.tracks.length;
  play.title = preparing ? "取消准备" : playing ? "暂停" : "播放";
  play.setAttribute("aria-label", play.title);
  play.querySelector("use").setAttribute("href", playing || preparing ? "#icon-pause" : "#icon-play");
  byId("prev").disabled = index <= 0;
  byId("next").disabled = index < 0 || index >= offline.tracks.length - 1;
  renderOfflineTimeline();
  renderMediaSession(item, true, playing);
}

function renderOfflineTimeline() {
  const seek = byId("seek");
  const duration = Number.isFinite(audio.duration) ? audio.duration : 0;
  seek.disabled = !duration;
  if (!seekEditing) {
    seek.max = Math.round(duration * 1000);
    seek.value = Math.round(audio.currentTime * 1000);
    seek.setAttribute("aria-valuetext", secondsText(audio.currentTime));
    byId("elapsed").textContent = secondsText(audio.currentTime);
    setProgress(seek);
  }
  byId("duration").textContent = secondsText(duration || NaN);
}

function renderMediaSession(item, local, playing) {
  if (!local || !item) lyrics?.close();
  if (!("mediaSession" in navigator)) return;
  navigator.mediaSession.playbackState = local && item ? (playing ? "playing" : "paused") : "none";
  if (typeof MediaMetadata !== "function") return;
  const carLine = playing && lyrics?.carLine();
  const title = carLine ? carLine.title : item?.title || "";
  const artist = carLine ? (carLine.includeSong ? item.title : "") : item?.artists.join("、") || "";
  const album = carLine ? "" : item?.album || "";
  const current = navigator.mediaSession.metadata;
  if (!local || !item) {
    if (current) navigator.mediaSession.metadata = null;
  } else if (current?.title !== title || current.artist !== artist || current.album !== album) {
    navigator.mediaSession.metadata = new MediaMetadata({ title, artist, album });
  }
}

function flushTelemetry() {
  const currentSession = session;
  const scope = telemetryScope;
  return telemetry?.flush({
    signedIn: signedIn && !!scope,
    scope,
    requestFn: (path, body) => {
      if (!signedIn || currentSession !== session || scope !== telemetryScope) throw new Error();
      return request(path, body, { scope, keepalive: pageHidden || document.hidden });
    },
    onRecorded: () => { if (currentSession === session && !pageHidden) refreshPersonal(); },
  });
}

function startListening() {
  if (!media?.listening) return;
  telemetry?.start(media.listening);
  telemetry?.setPlaying(!audio.paused && !audio.muted && !audio.seeking && !audio.ended && audio.readyState >= 3);
}

function stopLocal(unload = false, reason = "pause_exit") {
  telemetry?.finish(reason);
  positionTarget = null;
  seekEditing = false;
  media?.cancel();
  if (media?.blobURL) URL.revokeObjectURL(media.blobURL);
  media = null;
  audio.pause();
  audio.muted = false;
  lyrics?.setTrack(null);
  renderDiscSpin();
  if (unload && audio.hasAttribute("src")) {
    audio.removeAttribute("src");
    audio.load();
  }
}

function useSnapshot(snapshot, source, previous = state) {
  if (!signedIn || snapshot.epoch < state.epoch) return false;
  if (source === "poll" && pending?.remote && snapshot.owner === device && snapshot.epoch > state.epoch) {
    return false;
  }
  stateAvailable = true;
  const changedOwner = snapshot.epoch !== state.epoch || snapshot.owner !== state.owner;
  if (source === "poll" && !changedOwner && (owns() || previous !== state)) return true;
  const changedQueue = snapshot.queue_revision && state.queue_revision
    ? snapshot.queue_revision !== state.queue_revision
    : snapshot.items.length !== state.items.length || snapshot.items.some((item, index) => {
      const priorItem = state.items[index];
      return item.key !== priorItem.key || labelSeed(item) !== labelSeed(priorItem);
    });
  if (changedQueue) queueVersion++;
  if (changedOwner) {
    seq = 0;
    reportPending = null;
    if (source !== "grant") {
      const lost = owns();
      if (lost) {
        stopLocal(true);
        notice("player-status", "播放已切换到另一台设备。", 3000);
      }
    }
  }
  state = snapshot;
  if (source !== "grant") renderPlayer();
  if (source === "poll" && changedOwner && owns()) report();
  return true;
}

async function requestPlayback(path, body, options) {
  const currentSession = session;
  const { queue_revision: revision, items } = state;
  const snapshot = await request(path, body, { ...options, queue: revision || "full" });
  if (currentSession !== session) return null;
  if (Array.isArray(snapshot.items)) return snapshot;
  if (revision && snapshot.queue_revision === revision) return { ...snapshot, items };
  const full = await request("/api/state", undefined, { queue: "full" });
  if (currentSession !== session) return null;
  if (!Array.isArray(full.items)) throw new Error("无法读取完整播放队列，请重试。");
  if (snapshot.reporting_warning) full.reporting_warning = snapshot.reporting_warning;
  return full;
}

async function poll() {
  if (!signedIn && !pageHidden && navigator.onLine && !byId("login").disabled
      && Date.now() >= nextReconnect && logoutPending()) {
    nextReconnect = Date.now() + 15_000;
    await connect();
    return;
  }
  if (offline?.local && !pageHidden && navigator.onLine && Date.now() >= nextReconnect) {
    if (media?.phase === "recovering" || media?.phase === "retry" || (!audio.paused && !audio.ended)) return;
    nextReconnect = Date.now() + 15_000;
    await connect();
    return;
  }
  if (!signedIn || pollingSession === session || pageHidden) return;
  const currentSession = session;
  const previous = state;
  pollingSession = currentSession;
  try {
    const snapshot = await requestPlayback("/api/state");
    if (currentSession === session && snapshot) {
      useSnapshot(snapshot, "poll", previous);
      if (!byId("connection-status").hidden) flushTelemetry();
      notice("connection-status");
      flushReport();
      loadPreferences();
    }
  } catch (error) {
    if (currentSession === session && signedIn) {
      if (!error.retryable || !await useOffline()) notice("connection-status", error.message);
    }
  } finally {
    if (pollingSession === currentSession) pollingSession = null;
  }
}

function serialize(operation) {
  const work = operations.then(operation);
  operations = work.catch(() => {});
  return work;
}

async function transport(action, epoch, fields, options) {
  const currentSession = session;
  const snapshot = await requestPlayback("/api/transport", {
    action, device, label: deviceLabel, epoch, ...fields,
  }, options);
  if (snapshot?.reporting_warning && currentSession === session && state.epoch === epoch) {
    notice("player-status", snapshot.reporting_warning);
  }
  return snapshot;
}

function handleTransportError(error) {
  if (!signedIn) return;
  if (error.status === 409) {
    if (error.state) useSnapshot(error.state, "conflict");
    else poll();
    if (!owns()) notice("player-status", "播放已切换到另一台设备。", 3000);
    return;
  }
  notice("player-status", error.message);
}

function playbackFields(playing = isPlaying()) {
  return {
    index: state.index, position_ms: readPosition(), playing,
    repeat: state.repeat, shuffle: state.shuffle,
  };
}

function report() {
  if (!owns() || pending || pageHidden) return;
  const fields = playbackFields();
  if (reportPending) reportPending.fields = fields;
  else reportPending = { epoch: state.epoch, session, fields, work: null };
  flushReport();
}

function flushReport() {
  const update = reportPending;
  if (!update || update.work || !owns() || pending || pageHidden) return;
  const { epoch, session: currentSession } = update;
  update.work = serialize(async () => {
    if (reportPending !== update || !owns() || epoch !== state.epoch
      || currentSession !== session || pageHidden) return;
    const fields = update.fields;
    let retry = false;
    try {
      const snapshot = await transport("update", epoch, { ...fields, seq: ++seq });
      if (snapshot && currentSession === session && epoch === state.epoch && owns()) {
        if (snapshot.epoch > epoch) useSnapshot(snapshot, "poll");
        else if (snapshot.epoch === epoch && snapshot.items !== state.items) {
          if (snapshot.queue_revision !== state.queue_revision) queueVersion++;
          state = { ...state, items: snapshot.items, queue_revision: snapshot.queue_revision };
        }
      }
    } catch (error) {
      if (reportPending !== update || pageHidden) return;
      retry = error.retryable === true;
      if (retry) notice("connection-status", error.message);
      else handleTransportError(error);
    } finally {
      update.work = null;
      if (reportPending === update) {
        if (update.fields !== fields) flushReport();
        else if (!retry) reportPending = null;
      }
    }
  });
}

function prepareMedia(item, { networkRetried = false } = {}) {
  positionTarget = null;
  const source = offline?.local ? "/.melo-offline/" + item.sha256
    : "/api/audio?" + new URLSearchParams({ key: item.key, nav_id: item.nav_id });
  const sameSource = media?.source === source && !audio.error
    && audio.getAttribute("src") === (media.blobURL || source);
  const resume = sameSource && media.phase !== "retry";
  const flowing = sameSource && !audio.paused && !audio.ended && !!media?.flowing;
  networkRetried ||= sameSource && media.networkRetried;
  if (sameSource) media.cancel();
  else {
    if (media) stopLocal(false, "select_other");
    audio.src = source;
  }
  media = {
    key: item.key, source, blobURL: media?.blobURL, resume, flowing, networkRetried,
    phase: "arming", cancel: () => {},
    listening: {
      trackKey: item.key, navId: item.nav_id, durationMs: item.duration * 1000,
      ...queueOrigin, scene: offline?.local ? "" : queueOrigin.scene,
      device: deviceLabel, offline: !!offline?.local || !navigator.onLine, scope: telemetryScope,
    },
  };
  telemetry?.start(media.listening);
  const lyricsURL = offline?.local ? "/.melo-lyrics/" + item.sha256 : source.replace("/api/audio?", "/api/lyrics?");
  lyrics?.setTrack(item, lyricsURL);
  renderMediaSession(item, true, false);
  return media;
}

function setPosition(ms) {
  const duration = Number.isFinite(audio.duration) ? audio.duration : Infinity;
  const time = Math.min(duration, Math.max(0, ms / 1000));
  if (media) {
    media.seekedToEnd = media.phase === "active" && duration > 0 && time === duration;
    if (media.phase === "retry" && offline?.local) media.position = Math.round(time * 1000);
  }
  audio.currentTime = time;
  return time * 1000;
}

function manualPosition(ms) {
  const from = audio.currentTime * 1000;
  telemetry?.noteSeek(from, setPosition(ms));
}

async function startPlayback(token, position) {
  positionTarget = { ms: position };
  token.lastMs = position;
  let needSeek = position > 0 || (token.resume && audio.currentTime > 0);
  if (audio.readyState >= 1 && !audio.seeking && Math.round(audio.currentTime * 1000) === position) {
    needSeek = false;
  }
  audio.muted = needSeek;
  token.started = new Promise((resolve) => {
    let settled = false;
    let played = false;
    const finish = (ok) => {
      if (settled) return;
      settled = true;
      window.clearTimeout(timer);
      audio.removeEventListener("loadedmetadata", check);
      audio.removeEventListener("seeked", check);
      audio.removeEventListener("ended", check);
      audio.removeEventListener("error", fail);
      resolve(ok);
    };
    const fail = () => finish(false);
    const check = (event) => {
      if (settled) return;
      if (audio.ended && (audio.readyState >= 1 || event?.type === "ended")) return finish(true);
      if (audio.readyState < 1) return;
      if (needSeek) {
        needSeek = false;
        try { setPosition(position); } catch { return fail(); }
      }
      if (played && !audio.seeking) finish(!audio.paused);
    };
    const timer = window.setTimeout(fail, 10_000);
    token.cancel = fail;
    audio.addEventListener("loadedmetadata", check);
    audio.addEventListener("seeked", check);
    audio.addEventListener("ended", check);
    audio.addEventListener("error", fail);
    audio.play().then(() => {
      played = true;
      check();
    }, (error) => {
      if (settled) return;
      if (audio.ended && audio.readyState >= 1) return finish(true);
      finish(error.name === "NotAllowedError" ? "blocked" : false);
    });
    check();
  });
  const started = await token.started;
  if (media !== token || pageHidden) return false;
  positionTarget = null;
  if (started === "blocked" && token.blobURL) {
    audio.pause();
    audio.muted = false;
    token.phase = "retry";
    notice("player-status", "原件已就绪，点播放继续。");
    return "blocked";
  }
  if (started !== true) return false;
  token.phase = "active";
  audio.muted = false;
  startListening();
  lyrics?.refresh();
  return true;
}

function playFailure(message = "这首歌暂时播不出来。可以点播放重试，或切到下一首。") {
  stopLocal(true, "error");
  notice("player-status", message);
}

async function localPlay(index, position = 0, options) {
  if (!owns() || pending || pageHidden || !state.items[index]) return;
  const epoch = state.epoch;
  const task = { remote: false };
  pending = task;
  state = { ...state, index, position_ms: position };
  const token = prepareMedia(track(), options);
  notice("player-status");
  renderPlayer();
  const ok = await startPlayback(token, position);
  if (pending !== task) return;
  pending = null;
  if (owns() && epoch === state.epoch && !pageHidden) {
    if (!ok || (options?.networkRetried && ok !== true)) playFailure();
    else if (ok === true && audio.ended) return finishTrack();
    renderPlayer();
    report();
  } else {
    renderPlayer();
  }
}

async function remotePlay(action, fields, origin = { source: "queue", scene: "" }) {
  if (!signedIn || !stateAvailable || pending || pageHidden) return;
  const currentSession = session;
  const epoch = state.epoch;
  const task = { remote: true };
  pending = task;
  setBusy(task, true);
  if (owns()) state = { ...state, position_ms: readPosition(), playing: false };
  stopLocal(true, action === "load" ? "select_other" : "pause_exit");
  // WebKit grants playback permission to this element during the click.
  // It has no source until the grant identifies the track.
  audio.play().catch(() => {});
  notice("player-status");
  renderPlayer();
  try {
    const snapshot = await serialize(async () => {
      if (currentSession !== session || pageHidden || epoch !== state.epoch) return null;
      if (action !== "claim") return transport(action, epoch, fields);
      const previous = state;
      const fresh = await requestPlayback("/api/state");
      if (currentSession !== session || pageHidden || !fresh || !useSnapshot(fresh, "poll", previous)) return null;
      return transport("claim", fresh.epoch, fields);
    });
    if (currentSession !== session) return;
    if (!snapshot || !useSnapshot(snapshot, "grant") || !owns()) {
      stopLocal();
      if (!pageHidden && !owns()) notice("player-status", "播放已切换到另一台设备。", 3000);
      return;
    }
    if (action === "claim") preferenceContext = null;
    queueOrigin = origin;
    if (pageHidden) {
      stopLocal();
      saveOnExit();
    } else if (await startPlayback(prepareMedia(track()), snapshot.position_ms) !== true
      && owns() && state.epoch === snapshot.epoch && !pageHidden) {
      playFailure();
    }
  } catch (error) {
    if (currentSession === session) {
      stopLocal();
      handleTransportError(error);
    }
  } finally {
    setBusy(task, false);
    if (pending === task) {
      pending = null;
      renderPlayer();
      if (audio.ended && media?.phase === "active") finishTrack();
      else report();
    }
  }
}

function shuffled(items) {
  const order = [...items];
  const random = crypto.getRandomValues(new Uint32Array(order.length));
  for (let index = order.length - 1; index > 0; index--) {
    const other = Math.floor(random[index] / 2 ** 32 * (index + 1));
    [order[index], order[other]] = [order[other], order[index]];
  }
  return order;
}

function boundedQueue(items, selectedIndex, limit = 500) {
  const playable = items.filter((item) => item.playable);
  const index = selectedIndex === undefined ? 0
    : items.slice(0, selectedIndex).filter((item) => item.playable).length;
  const start = Math.min(index, Math.max(0, playable.length - limit));
  return { playable: playable.slice(start, start + limit), index: index - start };
}

function playProposal(proposedIndex, items = proposal.items, origin = {
  source: proposal.kind === "search" ? "search" : proposal.query?.nextView === "saved" ? "saved"
    : proposal.spec ? "mix" : "catalog",
  scene: proposal.scene,
}) {
  const { playable, index } = boundedQueue(items, proposedIndex);
  const item = playable[index];
  if (!item) return;
  let order = playable;
  let start = index;
  if (state.shuffle) {
    order = proposedIndex === undefined ? shuffled(playable)
      : [item, ...shuffled(playable.filter((_, position) => position !== index))];
    start = 0;
  }
  remotePlay("load", {
    keys: order.map((candidate) => candidate.key), index: start, position_ms: 0,
    ...(state.shuffle ? { source_order: playable.map((candidate) => candidate.key) } : {}),
    playing: false, repeat: state.repeat, shuffle: state.shuffle,
  }, origin);
}

function pause() {
  if (!offline?.local && (!owns() || pending)) return;
  if (media?.phase === "recovering") {
    stopLocal(true);
    notice("player-status", "已取消准备，点播放重试。");
  }
  audio.pause();
  telemetry?.setPlaying(false);
  renderPlayer();
  report();
}

function move(index, reason = "select_other", origin = queueOrigin) {
  if (!owns() || pending) return;
  if (index < 0 && state.repeat === "all") index = state.items.length - 1;
  if (index >= state.items.length && state.repeat === "all") index = 0;
  if (state.items[index]) {
    telemetry?.finish(reason);
    queueOrigin = origin;
    localPlay(index);
  }
}

function previous() {
  if (!owns() || pending) return;
  if (readPosition() > 3000 || (state.index === 0 && state.repeat !== "all")) seekTo(0);
  else move(state.index - 1, "skip_prev");
}

function moveOffline(delta, reason) {
  const index = offline.tracks.findIndex((item) => item.sha256 === offline.local.item?.sha256);
  if (!offline.tracks[index + delta]) return;
  telemetry?.finish(reason);
  offline.move(delta);
}

function nextTrack() {
  if (offline?.local) moveOffline(1, "skip_next");
  else move(state.index + 1, "skip_next");
}

function previousTrack() {
  if (offline?.local) moveOffline(-1, "skip_prev");
  else previous();
}

function seekTo(ms) {
  if (!owns() || pending || !Number.isFinite(ms)) return;
  state = { ...state, position_ms: Math.max(0, Math.round(ms)) };
  if (media && media.key === track()?.key) media.lastMs = state.position_ms;
  if (media?.key === track()?.key && audio.readyState >= 1) {
    try {
      manualPosition(state.position_ms);
    } catch {
      notice("player-status", "暂时无法跳转，可以继续播放后再试。");
    }
  }
  seekEditing = false;
  renderPlayer();
  report();
}

function togglePlayback() {
  if (media?.phase === "recovering") return pause();
  if (media?.phase === "retry") return playOriginal(media);
  if (offline?.local) return offline.toggle();
  if (pending || !stateAvailable) return;
  if (!track()) {
    const index = proposal.items.findIndex((item) => item.playable);
    if (index >= 0) playProposal(index);
    else playProposal(0, home.items);
  } else if (!owns()) {
    remotePlay("claim", {});
  } else if (isPlaying()) {
    pause();
  } else {
    localPlay(state.index, audio.ended ? 0 : readPosition());
  }
}

byId("play-all").addEventListener("click", () => pane === "mine" ? playMine() : playProposal());
byId("claim").addEventListener("click", () => remotePlay("claim", {}));
byId("play").addEventListener("click", togglePlayback);
byId("prev").addEventListener("click", previousTrack);
byId("next").addEventListener("click", nextTrack);
byId("repeat").addEventListener("click", () => {
  if (!owns() || pending) return;
  state = { ...state, repeat: { off: "all", all: "one", one: "off" }[state.repeat] };
  renderPlayer();
  report();
});
byId("shuffle").addEventListener("click", async () => {
  if (!owns() || pending) return;
  const shuffle = !state.shuffle;
  const afterCurrent = state.index + 1;
  const order = shuffle
    ? [...state.items.slice(0, afterCurrent), ...shuffled(state.items.slice(afterCurrent))]
    : state.items;
  const { epoch, index } = state;
  const alreadyEnded = audio.ended;
  const task = {};
  pending = task;
  setBusy(task, true);
  notice("player-status");
  renderPlayer();
  try {
    const snapshot = await serialize(() => {
      if (pending !== task || !owns() || state.epoch !== epoch || pageHidden) return null;
      return transport("reorder", epoch, { index, keys: order.map((item) => item.key), shuffle, seq: ++seq });
    });
    if (snapshot && pending === task) useSnapshot(snapshot, "reorder");
  } catch (error) {
    if (pending === task) handleTransportError(error);
  } finally {
    setBusy(task, false);
    if (pending === task) {
      pending = null;
      renderPlayer();
      if (!alreadyEnded && audio.ended) finishTrack();
      else report();
    }
  }
});

byId("seek").addEventListener("input", (event) => {
  seekEditing = true;
  const time = secondsText(Number(event.target.value) / 1000);
  event.target.setAttribute("aria-valuetext", time);
  byId("elapsed").textContent = time;
  setProgress(event.target);
});
byId("seek").addEventListener("change", (event) => {
  const ms = Number(event.target.value);
  if (offline?.local) {
    seekEditing = false;
    manualPosition(ms);
    renderOfflineTimeline();
  } else seekTo(ms);
});
byId("seek").addEventListener("blur", () => {
  if (seekEditing) {
    seekEditing = false;
    if (offline?.local) renderOfflineTimeline();
    else renderTimeline();
  }
});

for (const name of ["timeupdate", "durationchange"]) {
  audio.addEventListener(name, () => {
    if (offline?.local) {
      if (media?.phase === "active" && !audio.paused && !audio.ended && !audio.seeking) {
        media.lastMs = Math.round(audio.currentTime * 1000);
      }
      renderOfflineTimeline();
    } else if (signedIn && !pending) {
      if (owns() && media?.phase === "active" && isPlaying() && !audio.seeking && audio.readyState >= 1) {
        media.lastMs = readPosition();
        if (media.networkRetried) {
          media.networkRetrySince ??= media.lastMs;
          if (media.lastMs - media.networkRetrySince >= 5000) media.networkRetried = false;
        }
      }
      renderTimeline();
    }
  });
}
audio.addEventListener("waiting", () => {
  telemetry?.setPlaying(false);
  if (media) {
    media.flowing = false;
    media.networkRetrySince = null;
  }
  renderDiscSpin();
});
audio.addEventListener("seeking", () => {
  telemetry?.setPlaying(false);
  if (media) media.networkRetrySince = null;
  renderDiscSpin();
});
audio.addEventListener("seeked", () => {
  if (!audio.paused && media?.phase === "active") startListening();
  renderDiscSpin();
});
audio.addEventListener("volumechange", renderDiscSpin);
audio.addEventListener("playing", () => {
  if (offline?.local) {
    if (media?.phase === "recovering" || media?.phase === "retry") return;
    if (media && !audio.paused && !audio.ended) media.phase = "active";
    startListening();
    notice("player-status");
    renderOfflinePlayer();
    return;
  }
  if (owns()) offline?.preload(state.items[state.index + 1]);
  if (owns()) startListening();
  if (media) media.flowing = true;
  renderDiscSpin();
  if (!pending && owns() && media?.phase === "active" && isPlaying()) {
    renderPlayer();
    report();
  }
});
audio.addEventListener("pause", () => {
  if (audio.paused) telemetry?.setPlaying(false);
  if (offline?.local) return renderOfflinePlayer();
  if (media && audio.paused) {
    media.flowing = false;
    media.networkRetrySince = null;
  }
  renderDiscSpin();
  if (!pending && owns() && media?.phase === "active" && !audio.ended && !pageHidden) {
    renderPlayer();
    report();
  }
});

const minimumUnverifiedMs = 250;

function credibleEnd(item) {
  const { currentTime, duration } = audio;
  if (!Number.isFinite(currentTime) || !Number.isFinite(duration) || currentTime <= 0 || duration <= 0) return false;
  const expected = item.duration || 0;
  if (!expected && duration * 1000 < minimumUnverifiedMs) return false;
  const tolerance = Math.min(expected / 2, Math.max(1, expected * 0.1));
  return Math.abs(duration - currentTime) <= Math.min(1, duration * 0.1) && duration >= expected - tolerance;
}

async function verifiedOriginal(item, source, signal, progress) {
  async function download(url) {
    const response = await fetch(url, { cache: "no-store", credentials: "same-origin", signal });
    signal.throwIfAborted();
    if (response.status === 401) {
      showLogin("伴听会话已结束，请重新登录。");
      throw new Error();
    }
    progress(0);
    return response;
  }
  if (!offline?.local) {
    const response = await download("/api/cache-index");
    if (!response.ok) throw new Error();
    const index = await response.json();
    item = index.items.find(entry => entry.key === item.key && entry.nav_id === item.nav_id && entry.playable);
  }
  if (!Number.isSafeInteger(item?.size) || item.size <= 0 || item.size > 64 * 1024 ** 2
      || !/^[0-9a-f]{64}$/.test(item.sha256)) throw new Error();
  const response = await download(source);
  const length = response.headers.get("Content-Length");
  if (response.status !== 200 || !response.body || (length && Number(length) !== item.size)) throw new Error();
  const reader = response.body.getReader();
  const bytes = new Uint8Array(item.size);
  let offset = 0;
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    if (offset + value.byteLength > item.size) throw new Error();
    bytes.set(value, offset);
    offset += value.byteLength;
    if (value.byteLength) progress(Math.floor(offset * 100 / item.size));
  }
  if (offset !== item.size) throw new Error();
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
  if (Array.from(digest, b => b.toString(16).padStart(2, "0")).join("") !== item.sha256) throw new Error();
  signal.throwIfAborted();
  const mime = response.headers.get("Content-Type") || "";
  const blob = typeof iphonePlaybackBlob === "function"
    ? await iphonePlaybackBlob(bytes, mime, item.duration, signal)
    : new Blob([bytes], { type: mime });
  signal.throwIfAborted();
  return blob;
}

async function playOriginal(token, fromControls = false) {
  if (media !== token || pending || pageHidden || (document.hidden && !fromControls)) return;
  const item = offline?.local ? offline.local.item : track();
  if ((!offline?.local && !owns()) || item?.key !== token.key) return;
  token.phase = "recovering";
  const position = offline?.local ? token.position : state.position_ms;
  const started = startPlayback(token, position);
  notice("player-status", "原件已校验，正在播放…");
  renderPlayer();
  const result = await started;
  if (media !== token) return;
  if (!result) {
    playFailure("这台设备无法播放已校验的原件。请切到下一首，或换一台设备播放。");
  } else if (result === true) {
    notice("player-status");
    if (audio.ended) return finishTrack();
  }
  renderPlayer();
  report();
}

async function recoverTrack(item, token) {
  const current = Number.isFinite(audio.currentTime) ? Math.round(audio.currentTime * 1000) : 0;
  const elapsed = Math.max(current, token.lastMs || 0);
  token.position = elapsed >= minimumUnverifiedMs ? elapsed : 0;
  if (!offline?.local && token.position > state.position_ms) {
    state = { ...state, position_ms: token.position };
  }
  if (token.blobURL) {
    playFailure("原件播放仍提前结束。请切到下一首，或换一台设备播放。");
    renderPlayer();
    report();
    return;
  }
  token.phase = "recovering";
  token.resume = false;
  if (document.hidden) return pause();
  const controller = new AbortController();
  token.cancel = () => controller.abort();
  let timeout;
  const progress = (percent) => {
    controller.signal.throwIfAborted();
    clearTimeout(timeout);
    timeout = setTimeout(() => {
      if (media !== token) return;
      playFailure("准备原件超时。请检查网络后点播放重试，或切到下一首。");
      renderPlayer();
    }, 15_000);
    const message = percent === 100 ? "正在准备兼容播放…" : `正在校验音频 ${percent}% · 完成后自动续播`;
    const status = byId("player-status");
    if (status.hidden || percent === 100) notice("player-status", message);
    else if (status.textContent !== message) status.textContent = message;
  };
  audio.pause();
  audio.removeAttribute("src");
  audio.load();
  progress(0);
  renderPlayer();
  report();
  try {
    const blob = await verifiedOriginal(item, token.source, controller.signal, progress);
    if (media !== token) return;
    controller.signal.throwIfAborted();
    token.blobURL = URL.createObjectURL(blob);
    audio.src = token.blobURL;
  } catch {
    if (media === token) {
      playFailure();
      renderPlayer();
    }
    return;
  } finally {
    clearTimeout(timeout);
    controller.abort();
  }
  return playOriginal(token);
}

async function finishTrack() {
  const local = offline?.local;
  const item = local ? local.item : track();
  const awaitingOfflinePlay = local && media?.phase === "arming";
  if ((!local && (!owns() || pending)) || pageHidden || (!awaitingOfflinePlay && media?.phase !== "active")
      || !item || media.key !== item.key || !audio.ended) return;
  media.phase = "ended";
  if (media.seekedToEnd) {
    renderPlayer();
    report();
    return;
  }
  if (!credibleEnd(item)) return recoverTrack(item, media);
  if (!local && state.repeat === "one") telemetry?.noteRepeat();
  telemetry?.finish("completed");
  if (local) {
    if (!byId("next").disabled) offline.move(1);
    else renderOfflinePlayer();
    return;
  }
  const epoch = state.epoch;
  const task = { remote: false, ending: null };
  const fields = {
    ...playbackFields(false), ended: true, position_ms: Math.round(audio.duration * 1000),
  };
  reportPending = null;
  pending = task;
  renderPlayer();
  task.ending = serialize(async () => {
    if (pending !== task || !owns() || state.epoch !== epoch) return;
    await transport("update", epoch, { ...fields, seq: ++seq }, { keepalive: true });
  }).catch((error) => {
    if (pending === task && state.epoch === epoch && !pageHidden) handleTransportError(error);
  });
  await task.ending;
  if (pending !== task) return;
  pending = null;
  renderPlayer();
  if (!owns() || state.epoch !== epoch || pageHidden) return;
  if (state.repeat === "one") localPlay(state.index);
  else if (state.index < state.items.length - 1 || state.repeat === "all") move(state.index + 1);
}
audio.addEventListener("ended", () => {
  telemetry?.setPlaying(false);
  renderDiscSpin();
  finishTrack();
});
audio.addEventListener("error", () => {
  if (media?.phase === "recovering") return;
  if (media && audio.error) telemetry?.finish("error");
  if (offline?.local) {
    if (audio.error && media?.blobURL) playFailure();
    else if (audio.error) notice("player-status", "这台设备无法播放此原件。");
    renderOfflinePlayer();
    return;
  }
  renderDiscSpin();
  if (!media || !audio.error) return;
  if (!pending && owns()) {
    const sameTrack = media.key === track()?.key;
    const position = sameTrack && audio.readyState >= 1 && Number.isFinite(audio.currentTime)
      ? Math.max(0, Math.round(audio.currentTime * 1000))
      : media.lastMs ?? state.position_ms;
    state = { ...state, position_ms: position };
    if (sameTrack && media.phase === "active" && !media.blobURL
      && audio.error.code === MediaError.MEDIA_ERR_NETWORK && !media.networkRetried && !pageHidden) {
      localPlay(state.index, position, { networkRetried: true });
      return;
    }
    playFailure();
    renderPlayer();
    report();
  }
});

function saveOnExit() {
  telemetry?.finish("pause_exit");
  if (!owns()) return;
  if (pending?.ending) return pending.ending;
  const fields = playbackFields(false);
  audio.pause();
  return transport("update", state.epoch, { ...fields, seq: ++seq }, { keepalive: true }).catch(() => {});
}

window.addEventListener("pagehide", () => {
  pageHidden = true;
  reportPending = null;
  saveOnExit();
  if (media?.phase === "recovering") pause();
  audio.pause();
  renderDiscSpin();
  lyrics?.refresh();
});
window.addEventListener("pageshow", () => {
  if (!pageHidden) return;
  pageHidden = false;
  renderPlayer();
  poll().then(report);
});
window.addEventListener("online", () => {
  if (logoutPending()) {
    if (!signedIn) connect();
    return;
  }
  nextReconnect = 0;
  nextOfflineAttempt = 0;
  flushTelemetry();
  poll();
});
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) poll();
  else {
    if (media?.phase === "recovering") pause();
    if (audio.paused) telemetry?.finish("pause_exit");
  }
});

if ("mediaSession" in navigator) {
  const handlers = {
    play: () => {
      if (media?.phase === "recovering") return;
      if (media?.phase === "retry") return playOriginal(media, true);
      if (offline?.local) return audio.paused && offline.toggle();
      localPlay(state.index, audio.ended ? 0 : readPosition());
    },
    pause,
    previoustrack: previousTrack,
    nexttrack: nextTrack,
    seekto: ({ seekTime }) => offline?.local ? manualPosition(seekTime * 1000) : seekTo(seekTime * 1000),
    seekbackward: ({ seekOffset = 10 }) => offline?.local
      ? manualPosition((audio.currentTime - seekOffset) * 1000) : seekTo(readPosition() - seekOffset * 1000),
    seekforward: ({ seekOffset = 10 }) => offline?.local
      ? manualPosition((audio.currentTime + seekOffset) * 1000) : seekTo(readPosition() + seekOffset * 1000),
  };
  for (const [action, handler] of Object.entries(handlers)) {
    try {
      navigator.mediaSession.setActionHandler(action, handler);
    } catch {
      // Some browsers support only a subset of media actions.
    }
  }
}

const lyrics = typeof createMeloLyrics === "function" ? createMeloLyrics({
  audio,
  seek: (ms) => offline?.local ? manualPosition(ms) : seekTo(ms),
  isReady: () => media?.phase === "active" && audio.readyState >= 1,
  onCarLine: () => {
    const local = offline?.local;
    const item = local ? local.item : track();
    renderMediaSession(item, !!local || owns(), !!item && (local ? !audio.paused && !audio.ended : isPlaying()));
  },
}) : null;

const offline = typeof createMeloOffline === "function" ? createMeloOffline({
  audio,
  prepareMedia,
  stopAudio: () => stopLocal(true),
  getTargets: () => ({
    song: track() || previewTrack(),
    mix: proposal.spec ? proposal.items.filter((item) => item.playable) : [],
  }),
  refreshPlayer: renderOfflinePlayer,
  returnToLogin: () => {
    if (!signedIn) ++session;
    showLogin("", "lock");
  },
}) : null;

for (const id of ["lyrics-open-line", "lyrics-open-disc"]) {
  byId(id).addEventListener("click", () => {
    if (byId("lyrics-sheet").open) telemetry?.noteLyricsOpened();
  });
}

setPane("library");
flushTelemetry();
window.setInterval(poll, 1800);
window.setInterval(() => { if (isPlaying()) report(); }, 3000);
connect();
