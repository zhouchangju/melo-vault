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
let state = blank();
let queueVersion = 0;
let renderedQueueVersion = -1;
let seq = 0;
let operations = Promise.resolve();
let pending = null;
let media = null;
let positionTarget = null;
let seekEditing = false;
let pollInFlight = false;
let reportPending = null;
let stateAvailable = false;
let pageHidden = false;
let home = { tracks: 0, playable: 0, mixes: [], items: [] };
let proposal = { title: "可以播放", items: [], warnings: [], scene: "" };
let view = "home";
let catalogLoading = false;
let selectionRequest = 0;
let selectionPending = null;
let savingMix = false;

function updateSaveButton() {
  byId("save-mix").disabled = savingMix || !!selectionPending;
}

byId("device-label").value = defaultLabel;
byId("device-label").addEventListener("change", (event) => {
  event.target.value = event.target.value.trim() || defaultLabel;
  if (owns()) report();
});

function notice(id, value = "") {
  const node = byId(id);
  if (node.textContent !== value) node.textContent = value;
  node.hidden = !value;
}

async function request(path, body, { keepalive = false, signIn = false } = {}) {
  const requestSession = session;
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), path === "/api/sync" ? 90_000 : 10_000);
  try {
    const result = await fetch(path, {
      method: body === undefined ? "GET" : "POST",
      credentials: "same-origin",
      cache: "no-store",
      headers: body === undefined ? {} : { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: controller.signal,
      keepalive,
    });
    const data = result.ok ? await result.json() : await result.json().catch(() => ({}));
    if (!result.ok) {
      if (result.status === 401 && !signIn && requestSession === session) {
        showLogin(signedIn ? "伴听会话已结束，请重新登录。" : "");
      }
      throw Object.assign(new Error(data.error || "操作未完成，请重试。"), {
        status: result.status, state: data.state,
      });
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

function setScreen(ready) {
  byId("account").hidden = !ready;
  byId("gate").hidden = ready;
  byId("checking").hidden = ready;
  byId("selection").hidden = !ready;
  byId("playback").hidden = !ready;
}

function showLogin(message = "") {
  const wasSignedIn = signedIn;
  signedIn = false;
  if (wasSignedIn) {
    ++session;
    device = "";
    stopLocal(true);
    state = blank();
    queueVersion++;
    seq = 0;
    operations = Promise.resolve();
    pending = null;
    reportPending = null;
    stateAvailable = false;
    home = { tracks: 0, playable: 0, mixes: [], items: [] };
    proposal = { title: "可以播放", items: [], warnings: [], scene: "" };
    view = "home";
    ++selectionRequest;
    selectionPending = null;
    catalogLoading = false;
    byId("request").value = "";
    byId("mix-name").value = "";
    savingMix = false;
    updateSaveButton();
    for (const id of ["library-status", "save-status", "player-status", "connection-status"]) notice(id);
    byId("queue-panel").open = false;
    fillSaved();
    renderResults();
    renderPlayer();
  }
  setScreen(false);
  byId("checking").hidden = true;
  byId("login-form").hidden = false;
  notice("login-status", message);
}

async function enter(data) {
  device = Array.from(crypto.getRandomValues(new Uint8Array(16)),
    (value) => value.toString(16).padStart(2, "0")).join("");
  signedIn = true;
  setScreen(true);
  byId("login-form").hidden = true;
  notice("login-status");
  receiveHome(data);
  renderPlayer();
  await poll();
}

async function connect() {
  try {
    await enter(await request("/api/home"));
  } catch (error) {
    if (error.status !== 401) showLogin(error.message);
  }
}

byId("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = byId("login");
  button.disabled = true;
  notice("login-status");
  try {
    const password = byId("password").value;
    byId("password").value = "";
    await request("/api/login", { password }, { signIn: true });
    await connect();
  } catch (error) {
    notice("login-status", error.message);
  } finally {
    button.disabled = false;
  }
});

byId("logout").addEventListener("click", async () => {
  const login = byId("login");
  login.disabled = true;
  const saved = saveOnExit();
  showLogin();
  try {
    await saved;
    await request("/api/logout", {});
  } catch (error) {
    notice("login-status", error.message);
  } finally {
    login.disabled = false;
  }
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
  svg.setAttribute("aria-hidden", "true");
  use.setAttribute("href", "#icon-" + name);
  svg.append(use);
  return svg;
}

function secondsText(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return "–:––";
  const total = Math.floor(seconds);
  return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, "0")}`;
}

function fillSaved() {
  const saved = byId("saved");
  const selected = saved.value;
  saved.replaceChildren(new Option("已存歌单", ""));
  for (const name of home.mixes) saved.add(new Option(name, name));
  if (home.mixes.includes(selected)) saved.value = selected;
  saved.disabled = home.mixes.length === 0;
  byId("open-saved").disabled = !saved.value;
}

function receiveHome(data) {
  home = data;
  fillSaved();
  byId("catalog-count").textContent = `${home.playable} 首可播 / ${home.tracks} 首收录`;
  if (view === "home") {
    proposal = { title: "可以播放", items: home.items, warnings: [], scene: "" };
    renderResults();
  }
}

function renderResults() {
  byId("result-title").textContent = proposal.title;
  const mode = proposal.spec?.playable_only ? "仅从可播曲目选出" : "选出";
  notice("result-count", view === "home" ? ""
    : `${mode} ${proposal.items.length} 首 · 可播 ${proposal.playable_count} 首`);
  const rerank = byId("rerank");
  rerank.hidden = !(proposal.can_rerank || proposal.query?.originalSpec);
  rerank.textContent = proposal.query?.originalSpec ? "查看原选歌结果" : "只从可播曲目重新选";
  byId("save-form").hidden = !proposal.spec;
  byId("warnings").replaceChildren(...proposal.warnings.map((warning) => element("li", "", warning)));
  byId("warnings").hidden = proposal.warnings.length === 0;
  notice("empty", proposal.items.length ? ""
    : view !== "home" ? "这次没有找到合适的曲目。可以换一句话试试。"
      : home.tracks ? "曲库已有记录。同步 Navidrome 音源后，这里会显示可播曲目。"
        : "还没有可播曲目。可以先同步曲库，或用一句话选歌。");
  byId("results").replaceChildren(...proposal.items.map(resultRow));
  renderResultControls();
}

function renderResultControls() {
  const playingKey = state.items[state.index]?.key;
  const playable = proposal.items.some((item) => item.playable);
  const blocked = !!pending || !stateAvailable;
  const start = byId("start");
  start.hidden = !!state.items.length || (!playable && !home.playable);
  start.disabled = blocked;
  byId("start-label").textContent = playable ? "播放可播曲目" : "查看可播曲目";
  byId("play-all").disabled = blocked || !playable;
  for (const row of byId("results").children) {
    if (row.dataset.key === playingKey) row.setAttribute("aria-current", "true");
    else row.removeAttribute("aria-current");
    const action = row.querySelector("button[data-play-key]");
    if (action) action.disabled = blocked;
  }
}

function resultRow(item, index) {
  const row = element("li", "result");
  row.dataset.key = item.key;
  const line = element("div", "track-row");
  const copy = element("div");
  copy.append(element("p", "track-title", item.title));
  const metadata = [...item.artists, item.album].filter(Boolean).join(" / ");
  if (metadata) copy.append(element("p", "track-meta", metadata));
  const action = element("div", "track-action");
  if (item.playable) {
    action.append(element("span", "track-time", secondsText(item.duration || NaN)));
    const play = button("", () => playProposal(index), "icon-button");
    play.dataset.playKey = item.key;
    play.setAttribute("aria-label", "播放 " + item.title);
    play.append(icon("play"));
    action.append(play);
  } else {
    copy.append(element("p", "track-meta", "暂无音源"));
    if (typeof item.qq_mid === "string" && /^[A-Za-z0-9]+$/.test(item.qq_mid)) {
      const link = element("a", "", "QQ 音乐 ↗");
      link.href = "https://i2.y.qq.com/a/song/" + encodeURIComponent(item.qq_mid);
      link.target = "_blank";
      link.rel = "noreferrer noopener";
      link.setAttribute("aria-label", `在 QQ 音乐中打开 ${item.title}（新标签页）`);
      action.append(link);
    }
  }
  line.append(copy, action);
  row.append(line, feedbackDetails(item, proposal.scene));
  return row;
}

function feedbackDetails(item, scene) {
  const details = element("details", "track-details");
  const reasons = item.reasons || [];
  details.append(element("summary", "", reasons.length ? "选歌理由与反馈" : "曲目反馈"));
  if (reasons.length) {
    const list = element("ul");
    list.append(...reasons.map((reason) => element("li", "", reason)));
    details.append(list);
  }
  const actions = element("div", "feedback-actions");
  const status = element("p", "feedback-status");
  status.setAttribute("role", "status");
  status.hidden = true;
  const choices = [
    ["like", "全局喜欢", ""],
    ["dislike", "全局不喜欢", ""],
    ["reset", "清除全局偏好", "", scene ? "reset-global" : "reset"],
  ];
  if (scene) choices.push(
    ["fit", "适合这个场景", scene],
    ["avoid", "不适合这个场景", scene],
    ["reset", "清除当前场景偏好", scene],
  );
  const snoozeDays = 14;
  choices.push(["snooze", `${scene ? "当前场景" : "全局"}暂时少听（${snoozeDays} 天）`, scene]);
  for (const [action, label, scope, selector = action] of choices) {
    const control = button(label, async () => {
      for (const choice of actions.children) choice.disabled = true;
      try {
        await request("/api/feedback", {
          key: item.key, action, scene: scope, ...(action === "snooze" ? { days: snoozeDays } : {}),
        });
        status.textContent = action === "reset" ? "已清除偏好" : "已记录";
      } catch (error) {
        status.textContent = error.message;
      } finally {
        status.hidden = false;
        for (const choice of actions.children) choice.disabled = false;
      }
    });
    control.dataset.action = selector;
    actions.append(control);
  }
  details.append(actions, status);
  return details;
}

async function selectMix({ body, title, nextView, originalSpec }, successMessage = "") {
  const number = ++selectionRequest;
  selectionPending = { body, title, nextView, originalSpec };
  updateSaveButton();
  try {
    notice("library-status");
    const data = await request("/api/mix", body);
    if (number !== selectionRequest || !signedIn) return;
    view = nextView;
    proposal = { title, ...data, query: {
      body: data.spec ? { spec: data.spec } : body,
      title, nextView, originalSpec,
    } };
    notice("save-status");
    renderResults();
    notice("library-status", successMessage);
  } catch (error) {
    if (number === selectionRequest && signedIn) notice("library-status", error.message);
  } finally {
    if (number === selectionRequest) {
      selectionPending = null;
      updateSaveButton();
    }
  }
}

byId("mix-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const phrase = byId("request").value.trim();
  if (!phrase) return;
  if (phrase === "换一批" && proposal.spec) {
    const seed = Array.from(crypto.getRandomValues(new Uint8Array(16)),
      (value) => value.toString(16).padStart(2, "0")).join("");
    selectMix({
      body: { spec: { ...proposal.spec, mode: "random", seed } },
      title: "为你选的歌", nextView: "request", originalSpec: proposal.query.originalSpec,
    });
    return;
  }
  selectMix({ body: { text: phrase }, title: "为你选的歌", nextView: "request" });
});
byId("saved").addEventListener("change", () => {
  byId("open-saved").disabled = !byId("saved").value;
});
byId("saved-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const name = byId("saved").value;
  if (name) selectMix({ body: { name }, title: name, nextView: "saved" });
});
byId("catalog").addEventListener("click", () => {
  selectMix({ body: { playable_only: true, limit: 100 }, title: "可以播放", nextView: "catalog" });
});
byId("rerank").addEventListener("click", () => {
  const { title, nextView, originalSpec } = proposal.query;
  const body = originalSpec ? { spec: originalSpec } : { spec: proposal.spec, playable_only: true };
  selectMix({ body, title, nextView, originalSpec: originalSpec ? undefined : proposal.spec });
});
byId("save-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = byId("mix-name");
  const name = input.value.trim();
  const selected = proposal;
  if (!name || !selected.spec || savingMix || selectionPending) return;
  const currentSession = session;
  savingMix = true;
  updateSaveButton();
  notice("save-status");
  try {
    const saved = await request("/api/mixes/save", { name, spec: selected.spec });
    if (currentSession !== session) return;
    home.mixes = saved.mixes;
    fillSaved();
    if (proposal === selected) {
      byId("saved").value = saved.name;
      byId("open-saved").disabled = false;
      input.value = "";
      notice("save-status", `已保存选歌规则「${saved.name}」`);
    }
  } catch (error) {
    if (currentSession === session && proposal === selected) notice("save-status", error.message);
  } finally {
    if (currentSession === session) {
      savingMix = false;
      updateSaveButton();
    }
  }
});
byId("sync").addEventListener("click", async () => {
  if (catalogLoading) return;
  catalogLoading = true;
  byId("sync").disabled = true;
  const currentSession = session;
  notice("library-status", "正在同步曲库…");
  try {
    const data = await request("/api/sync", {});
    if (currentSession !== session) return;
    receiveHome(data);
    const current = selectionPending || proposal.query;
    if (current) await selectMix(current, "曲库已同步，选歌结果已更新。");
    else notice("library-status", "曲库已同步。");
  } catch (error) {
    if (currentSession === session) notice("library-status", error.message);
  } finally {
    if (currentSession === session) catalogLoading = false;
    byId("sync").disabled = false;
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
  if (media?.key === track()?.key && audio.readyState >= 1) {
    return Math.max(0, Math.round(audio.currentTime * 1000));
  }
  return state.position_ms;
}

function isPlaying() {
  return owns() && !pageHidden && !audio.paused && !audio.ended && !audio.muted;
}

function renderTimeline() {
  const item = track();
  const duration = owns() && media?.key === item?.key && Number.isFinite(audio.duration)
    ? audio.duration : item?.duration || 0;
  const position = (owns() ? readPosition() : state.position_ms) / 1000;
  const seek = byId("seek");
  if (!seekEditing) {
    seek.max = Math.round(duration * 1000);
    seek.value = Math.round(position * 1000);
    seek.setAttribute("aria-valuetext", secondsText(position));
    byId("elapsed").textContent = secondsText(position);
  }
  byId("duration").textContent = secondsText(duration || NaN);
  seek.disabled = !owns() || !!pending || !duration;
}

function renderQueue() {
  if (renderedQueueVersion !== queueVersion) {
    byId("queue-list").replaceChildren(...state.items.map((item, index) => {
      const row = element("li");
      const title = item.artists.length ? `${item.title} / ${item.artists.join("、")}` : item.title;
      row.append(button(title, () => move(index)));
      return row;
    }));
    renderedQueueVersion = queueVersion;
  }
  byId("queue-panel").hidden = state.items.length === 0;
  byId("queue-size").textContent = `${state.items.length} 首`;
  for (const [index, row] of Array.from(byId("queue-list").children).entries()) {
    if (index === state.index) row.setAttribute("aria-current", "true");
    else row.removeAttribute("aria-current");
    row.firstElementChild.disabled = !owns() || !!pending;
  }
}

function renderPlayer() {
  const item = track();
  const playing = isPlaying();
  const local = owns();
  const busy = !!pending;
  byId("player").dataset.ready = signedIn;
  byId("player").dataset.queued = !!item;
  byId("now-title").textContent = item?.title || "开始听歌";
  const status = busy ? "正在切换…" : (local ? playing : state.playing) ? "正在播放" : "已暂停";
  notice("now-status", item ? status : "");
  byId("timeline").hidden = !item;
  byId("transport").hidden = !item || !local;
  byId("relay").hidden = !item;
  const artists = item?.artists.join("、") || "";
  notice("now-artists", artists);
  const key = item?.key || "";
  let tone = 0;
  for (const char of key) tone = (tone * 17 + char.codePointAt(0)) >>> 0;
  byId("cover").dataset.tone = tone % 4;
  const play = byId("play");
  const label = playing ? "暂停" : "播放";
  play.title = label;
  play.setAttribute("aria-label", label);
  play.querySelector("use").setAttribute("href", playing ? "#icon-pause" : "#icon-play");
  for (const id of ["play", "prev", "next", "repeat", "shuffle"]) {
    byId(id).disabled = busy || !local || !item;
  }
  byId("next").disabled ||= state.index === state.items.length - 1 && state.repeat !== "all";
  byId("repeat").textContent = repeats[state.repeat];
  byId("repeat").dataset.active = state.repeat !== "off";
  byId("shuffle").setAttribute("aria-pressed", state.shuffle);
  byId("claim").hidden = !item || local;
  byId("claim").disabled = busy || !stateAvailable;
  byId("owner").textContent = local ? "当前设备" : state.label || "可以接着听";
  renderTimeline();
  renderQueue();
  renderResultControls();
  renderMediaSession(item, local, playing);
}

function renderMediaSession(item, local, playing) {
  if (!("mediaSession" in navigator)) return;
  navigator.mediaSession.playbackState = local && item ? (playing ? "playing" : "paused") : "none";
  if (typeof MediaMetadata !== "function") return;
  const title = item?.title || "";
  const artist = item?.artists.join("、") || "";
  const current = navigator.mediaSession.metadata;
  if (!local || !item) {
    if (current) navigator.mediaSession.metadata = null;
  } else if (current?.title !== title || current.artist !== artist || current.album !== item.album) {
    navigator.mediaSession.metadata = new MediaMetadata({ title, artist, album: item.album || "" });
  }
}

function stopLocal(unload = false) {
  positionTarget = null;
  seekEditing = false;
  media?.cancel();
  media = null;
  audio.pause();
  audio.muted = false;
  if (unload && audio.hasAttribute("src")) {
    audio.removeAttribute("src");
    audio.load();
  }
}

function useSnapshot(snapshot, source) {
  if (!signedIn || snapshot.epoch < state.epoch) return false;
  if (source === "poll" && pending?.remote && snapshot.owner === device && snapshot.epoch > state.epoch) {
    return false;
  }
  stateAvailable = true;
  const changedOwner = snapshot.epoch !== state.epoch || snapshot.owner !== state.owner;
  if (source === "poll" && !changedOwner && owns()) return true;
  if (changedOwner || snapshot.items.length !== state.items.length
    || snapshot.items.some((item, index) => item.key !== state.items[index]?.key)) {
    queueVersion++;
  }
  if (changedOwner) {
    seq = 0;
    reportPending = null;
    if (source !== "grant") {
      const lost = owns();
      if (lost) {
        stopLocal(true);
        notice("player-status", "播放已切换到另一台设备。");
      }
    }
  }
  state = snapshot;
  if (source !== "grant") renderPlayer();
  if (source === "poll" && changedOwner && owns()) report();
  return true;
}

async function poll() {
  if (!signedIn || pollInFlight || pageHidden) return;
  const currentSession = session;
  pollInFlight = true;
  try {
    const snapshot = await request("/api/state");
    if (currentSession === session) {
      useSnapshot(snapshot, "poll");
      notice("connection-status");
      flushReport();
    }
  } catch (error) {
    if (currentSession === session && signedIn) notice("connection-status", error.message);
  } finally {
    pollInFlight = false;
    if (currentSession !== session && signedIn) poll();
  }
}

function serialize(operation) {
  const work = operations.then(operation);
  operations = work.catch(() => {});
  return work;
}

async function transport(action, epoch, fields, options) {
  const currentSession = session;
  const snapshot = await request("/api/transport", {
    action, device, label: byId("device-label").value.trim() || defaultLabel, epoch, ...fields,
  }, options);
  if (snapshot.reporting_warning && currentSession === session && state.epoch === epoch) {
    notice("player-status", snapshot.reporting_warning);
  }
  return snapshot;
}

function handleTransportError(error) {
  if (!signedIn) return;
  if (error.status === 409) {
    if (error.state) useSnapshot(error.state, "conflict");
    else poll();
    if (!owns()) notice("player-status", "播放已切换到另一台设备。");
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
      if (currentSession === session && epoch === state.epoch && owns()) {
        state = { ...state, items: snapshot.items };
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

function startPlayback(item) {
  positionTarget = null;
  media?.cancel();
  audio.muted = true;
  const source = "/api/audio?" + new URLSearchParams({ key: item.key, nav_id: item.nav_id });
  if (audio.getAttribute("src") !== source || audio.error) {
    audio.src = source;
  }
  let cancel = () => {};
  const token = { key: item.key, cancel: () => cancel(), phase: "arming", failed: false };
  media = token;
  // Keep the track muted until the seek finishes.
  token.started = new Promise((resolve) => {
    const timer = window.setTimeout(() => resolve(false), 10_000);
    const finish = (ok) => {
      window.clearTimeout(timer);
      resolve(ok);
    };
    audio.play().then(() => finish(true), () => finish(false));
  });
  token.waitFor = (events, ready, perform) => new Promise((resolve) => {
    const finish = (ok) => {
      window.clearTimeout(timer);
      for (const name of events) audio.removeEventListener(name, check);
      audio.removeEventListener("error", fail);
      cancel = () => {};
      resolve(ok);
    };
    const check = () => { if (ready()) finish(true); };
    const fail = () => finish(false);
    const timer = window.setTimeout(fail, 8000);
    cancel = fail;
    for (const name of events) audio.addEventListener(name, check);
    audio.addEventListener("error", fail);
    try {
      perform?.();
      check();
    } catch {
      fail();
    }
  });
  return token;
}

function setPosition(ms) {
  const duration = Number.isFinite(audio.duration) ? audio.duration : Infinity;
  const time = Math.min(duration, Math.max(0, ms / 1000));
  if (media) media.seekedToEnd = time === duration;
  audio.currentTime = time;
}

async function finishPlayback(token, position) {
  if (!token || media !== token || !owns() || pageHidden || token.key !== track()?.key) return false;
  positionTarget = { ms: position };
  let ready = !token.failed && await token.waitFor(["loadedmetadata"], () => audio.readyState >= 1);
  if (media !== token || !owns()) return false;
  if (ready) ready = await token.waitFor(["seeked"], () => !audio.seeking, () => setPosition(position));
  if (media !== token || !owns()) return false;
  positionTarget = null;
  if (!ready || token.failed || !await token.started || media !== token || !owns() || pageHidden) return false;
  token.phase = "active";
  audio.muted = false;
  return !audio.paused && !audio.ended;
}

function playFailure() {
  stopLocal();
  notice("player-status", "这首歌暂时播不出来。可以点播放重试，或切到下一首。");
}

async function localPlay(index, position = 0) {
  if (!owns() || pending || pageHidden || !state.items[index]) return;
  const epoch = state.epoch;
  const task = { remote: false };
  pending = task;
  state = { ...state, index, position_ms: position };
  const token = startPlayback(track());
  notice("player-status");
  renderPlayer();
  const ok = await finishPlayback(token, position);
  if (pending !== task) return;
  pending = null;
  if (owns() && epoch === state.epoch && !pageHidden) {
    if (!ok) playFailure();
    renderPlayer();
    report();
  } else {
    renderPlayer();
  }
}

async function remotePlay(action, fields) {
  if (!signedIn || !stateAvailable || pending || pageHidden) return;
  const currentSession = session;
  const epoch = state.epoch;
  const task = { remote: true };
  pending = task;
  if (owns()) state = { ...state, position_ms: readPosition(), playing: false };
  stopLocal(true);
  // WebKit grants playback permission to this element during the click.
  // It has no source until the grant identifies the track.
  audio.play().catch(() => {});
  notice("player-status");
  renderPlayer();
  try {
    const snapshot = await serialize(async () => {
      if (currentSession !== session || pageHidden || epoch !== state.epoch) return null;
      if (action !== "claim") return transport(action, epoch, fields);
      const fresh = await request("/api/state");
      if (currentSession !== session || pageHidden || !useSnapshot(fresh, "poll")) return null;
      return transport("claim", fresh.epoch, fields);
    });
    if (currentSession !== session) return;
    if (!snapshot || !useSnapshot(snapshot, "grant") || !owns()) {
      stopLocal();
      if (!pageHidden && !owns()) notice("player-status", "播放已切换到另一台设备。");
      return;
    }
    if (pageHidden) {
      stopLocal();
      saveOnExit();
    } else if (!await finishPlayback(startPlayback(track()), snapshot.position_ms)
      && owns() && state.epoch === snapshot.epoch && !pageHidden) {
      playFailure();
    }
  } catch (error) {
    if (currentSession === session) {
      stopLocal();
      handleTransportError(error);
    }
  } finally {
    if (pending === task) {
      pending = null;
      renderPlayer();
      report();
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

function playProposal(proposedIndex) {
  const playable = proposal.items.filter((item) => item.playable);
  if (!playable.length) return;
  const index = proposedIndex === undefined ? 0
    : proposal.items.slice(0, proposedIndex).filter((item) => item.playable).length;
  const item = playable[index];
  let order = playable;
  let start = index;
  if (state.shuffle) {
    order = proposedIndex === undefined ? shuffled(playable)
      : [item, ...shuffled(playable.filter((_, position) => position !== index))];
    start = 0;
  }
  remotePlay("load", {
    keys: order.map((candidate) => candidate.key), index: start, position_ms: 0,
    playing: false, repeat: state.repeat, shuffle: state.shuffle,
  });
}

function pause() {
  if (!owns() || pending) return;
  audio.pause();
  renderPlayer();
  report();
}

function move(index) {
  if (!owns() || pending) return;
  if (index < 0 && state.repeat === "all") index = state.items.length - 1;
  if (index >= state.items.length && state.repeat === "all") index = 0;
  if (state.items[index]) localPlay(index);
}

function previous() {
  if (!owns() || pending) return;
  if (readPosition() > 3000 || (state.index === 0 && state.repeat !== "all")) seekTo(0);
  else move(state.index - 1);
}

function seekTo(ms) {
  if (!owns() || pending || !Number.isFinite(ms)) return;
  state = { ...state, position_ms: Math.max(0, Math.round(ms)) };
  if (media?.key === track()?.key && audio.readyState >= 1) {
    try {
      setPosition(state.position_ms);
    } catch {
      notice("player-status", "暂时无法跳转，可以继续播放后再试。");
    }
  }
  seekEditing = false;
  renderPlayer();
  report();
}

byId("play-all").addEventListener("click", () => playProposal());
byId("start").addEventListener("click", () => {
  if (proposal.items.some((item) => item.playable)) playProposal();
  else byId("catalog").click();
});
byId("claim").addEventListener("click", () => remotePlay("claim", {}));
byId("play").addEventListener("click", () => {
  if (isPlaying()) pause();
  else localPlay(state.index, audio.ended ? 0 : readPosition());
});
byId("prev").addEventListener("click", previous);
byId("next").addEventListener("click", () => move(state.index + 1));
byId("repeat").addEventListener("click", () => {
  if (!owns() || pending) return;
  state = { ...state, repeat: { off: "all", all: "one", one: "off" }[state.repeat] };
  renderPlayer();
  report();
});
byId("shuffle").addEventListener("click", async () => {
  if (!owns() || pending) return;
  const shuffle = !state.shuffle;
  if (!shuffle || state.index >= state.items.length - 2) {
    state = { ...state, shuffle };
    renderPlayer();
    report();
    return;
  }
  const afterCurrent = state.index + 1;
  const order = [...state.items.slice(0, afterCurrent), ...shuffled(state.items.slice(afterCurrent))];
  const { epoch, index } = state;
  const alreadyEnded = audio.ended;
  const task = {};
  pending = task;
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
});
byId("seek").addEventListener("change", (event) => seekTo(Number(event.target.value)));
byId("seek").addEventListener("blur", () => {
  if (seekEditing) {
    seekEditing = false;
    renderTimeline();
  }
});

audio.addEventListener("timeupdate", () => { if (signedIn && !pending) renderTimeline(); });
audio.addEventListener("durationchange", () => { if (signedIn && !pending) renderTimeline(); });
audio.addEventListener("playing", () => {
  if (!pending && owns() && media?.phase === "active" && isPlaying()) {
    renderPlayer();
    report();
  }
});
audio.addEventListener("pause", () => {
  if (!pending && owns() && media?.phase === "active" && !audio.ended && !pageHidden) {
    renderPlayer();
    report();
  }
});
async function finishTrack() {
  if (!owns() || pending || pageHidden || media?.phase !== "active" || !audio.ended) return;
  if (media.seekedToEnd) {
    renderPlayer();
    report();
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
audio.addEventListener("ended", finishTrack);
audio.addEventListener("error", () => {
  if (!media || !audio.error) return;
  media.failed = true;
  if (!pending && owns()) {
    state = { ...state, position_ms: readPosition() };
    playFailure();
    renderPlayer();
    report();
  }
});

function saveOnExit() {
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
  audio.pause();
});
window.addEventListener("pageshow", () => {
  if (!pageHidden) return;
  pageHidden = false;
  renderPlayer();
  poll().then(report);
});
window.addEventListener("online", poll);
document.addEventListener("visibilitychange", () => { if (!document.hidden) poll(); });

if ("mediaSession" in navigator) {
  const handlers = {
    play: () => localPlay(state.index, audio.ended ? 0 : readPosition()),
    pause,
    previoustrack: previous,
    nexttrack: () => move(state.index + 1),
    seekto: ({ seekTime }) => seekTo(seekTime * 1000),
    seekbackward: ({ seekOffset = 10 }) => seekTo(readPosition() - seekOffset * 1000),
    seekforward: ({ seekOffset = 10 }) => seekTo(readPosition() + seekOffset * 1000),
  };
  for (const [action, handler] of Object.entries(handlers)) {
    try {
      navigator.mediaSession.setActionHandler(action, handler);
    } catch {
      // Some browsers support only a subset of media actions.
    }
  }
}

window.setInterval(poll, 1800);
window.setInterval(() => { if (isPlaying()) report(); }, 3000);
connect();
