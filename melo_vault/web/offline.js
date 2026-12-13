"use strict";

let iphoneDecoderReady = Promise.resolve();

async function iphonePlaybackBlob(bytes, mime, duration, signal) {
  function checkAbort() {
    if (signal?.aborted) throw signal.reason ?? new DOMException("Aborted", "AbortError");
  }
  const original = () => new Blob([bytes], { type: mime || "" });
  checkAbort();
  const ios = /iPhone|iPad|iPod/.test(navigator.userAgent)
    || (/Macintosh/.test(navigator.userAgent) && navigator.maxTouchPoints > 1);
  if (!ios || !window.OfflineAudioContext || bytes.length > 16 * 1024 ** 2
      || !/^(audio\/(mpeg|mp3)|application\/octet-stream)$/i.test(mime?.split(";")[0].trim())
      || !Number.isFinite(duration) || duration <= 0 || duration > 600) return original();

  // Count Layer III frames before decoding. A small low-bitrate file can expand
  // well beyond the PCM budget even if the catalog duration looks reasonable.
  const pcmLimit = 112 * 1024 ** 2;
  const catalogRounding = 1;
  const mp3Padding = 0.25;
  const plausible = seconds => Math.abs(seconds - duration) <= Math.min(duration / 2, catalogRounding + mp3Padding);
  let start = 0;
  if (bytes[0] === 0x49 && bytes[1] === 0x44 && bytes[2] === 0x33) {
    if (bytes.length < 10 || bytes[3] < 2 || bytes[3] > 4) return original();
    for (let i = 6; i < 10; i++) {
      if (bytes[i] & 0x80) return original();
      start = start * 128 + bytes[i];
    }
    start += 10 + (bytes[3] === 4 && (bytes[5] & 0x10) ? 10 : 0);
  }
  if (start + 4 > bytes.length) return original();
  const version = (bytes[start + 1] >> 3) & 3;
  const rateIndex = (bytes[start + 2] >> 2) & 3;
  if (version === 1 || rateIndex === 3) return original();
  const divisor = { 3: 1, 2: 2, 0: 4 }[version]; // MPEG-1, MPEG-2, MPEG-2.5
  const rate = [44100, 48000, 32000][rateIndex] / divisor;
  const samples = version === 3 ? 1152 : 576;
  const bitrates = version === 3
    ? [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320]
    : [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160];
  let end = start;
  let frames = 0;
  while (end + 4 <= bytes.length) {
    const header = bytes[end + 2];
    const bitrate = bitrates[header >> 4];
    if (bytes[end] !== 0xff || (bytes[end + 1] & 0xfe) !== (0xe2 | version << 3)
        || ((header >> 2) & 3) !== rateIndex || !bitrate) break;
    const length = Math.floor(samples * bitrate * 1000 / (8 * rate)) + ((header >> 1) & 1);
    end = Math.min(end + length, bytes.length);
    frames++;
    if (frames * samples * 2 * 4 > pcmLimit) return original();
  }
  const frameDuration = frames * samples / rate;
  if (frames < 2 || !plausible(frameDuration)) return original();

  try {
    // Native decoding cannot be stopped. Let the caller leave immediately on abort.
    const decoded = await new Promise((resolve, reject) => {
      const abort = () => reject(signal.reason);
      const pending = iphoneDecoderReady.then(() => {
        checkAbort();
        return new OfflineAudioContext(2, 1, rate).decodeAudioData(bytes.slice(start, end).buffer);
      });
      iphoneDecoderReady = pending.then(() => {}, () => {});
      signal?.addEventListener("abort", abort, { once: true });
      pending.then(resolve, reject).finally(() => signal?.removeEventListener("abort", abort));
    });
    checkAbort();
    const channels = decoded.numberOfChannels;
    const size = decoded.length * channels * 4;
    if ((channels !== 1 && channels !== 2) || decoded.sampleRate !== rate
        || size > pcmLimit || !plausible(decoded.duration)
        || Math.abs(decoded.duration - frameDuration) > mp3Padding) return original();

    // IEEE float WAV keeps Web Audio's samples, including peaks above 0 dBFS.
    const header = new DataView(new ArrayBuffer(58));
    const tag = (offset, name) => {
      for (let i = 0; i < name.length; i++) header.setUint8(offset + i, name.charCodeAt(i));
    };
    tag(0, "RIFF");
    header.setUint32(4, size + header.byteLength - 8, true);
    tag(8, "WAVEfmt ");
    header.setUint32(16, 18, true);
    header.setUint16(20, 3, true);
    header.setUint16(22, channels, true);
    header.setUint32(24, rate, true);
    header.setUint32(28, rate * channels * 4, true);
    header.setUint16(32, channels * 4, true);
    header.setUint16(34, 32, true);
    tag(38, "fact");
    header.setUint32(42, 4, true);
    header.setUint32(46, decoded.length, true);
    tag(50, "data");
    header.setUint32(54, size, true);

    const parts = [header];
    const left = decoded.getChannelData(0);
    const right = channels === 2 && decoded.getChannelData(1);
    const blockFrames = 128 * 1024;
    const block = new Float32Array(blockFrames * channels);
    let lastYield = performance.now();
    for (let offset = 0; offset < decoded.length; offset += blockFrames) {
      const count = Math.min(blockFrames, decoded.length - offset);
      if (right) {
        for (let i = 0; i < count; i++) {
          block[2 * i] = left[offset + i];
          block[2 * i + 1] = right[offset + i];
        }
      } else {
        block.set(left.subarray(offset, offset + count));
      }
      parts.push(new Blob([block.subarray(0, count * channels)]));
      if (performance.now() - lastYield >= 8) {
        await new Promise(resolve => setTimeout(resolve, 0));
        checkAbort();
        lastYield = performance.now();
      }
    }
    return new Blob(parts, { type: "audio/wav" });
  } catch {
    checkAbort();
    return original();
  }
}

function createMeloOffline({ audio, prepareMedia, stopAudio, getTargets, refreshPlayer, returnToLogin }) {
  if (!window.isSecureContext || !navigator.serviceWorker || !window.indexedDB) return null;

  const $ = (id) => document.getElementById(id);
  const sheet = $("offline-sheet");
  const identity = (item) => JSON.stringify([item.key, item.nav_id]);
  const empty = () => ({ enabled: false, tracks: [] });
  let inventory = empty();
  let online = false;
  let local = null;
  let generation = 0;
  let registration;
  let opening;
  let job;
  let resume;
  let confirmation;
  let managementLimit = 40;
  let playbackLimit = 40;
  let preloadTimer;
  let preloadKey;

  function register() {
    registration ??= navigator.serviceWorker.register("/sw.js").catch((error) => {
      registration = undefined;
      throw error;
    });
    return registration;
  }

  async function send(action, fields = {}, timeout = 15_000) {
    const registered = await register();
    if (!navigator.serviceWorker.controller && registered.installing) {
      await new Promise((resolve) => {
        const timer = setTimeout(done, 5000);
        function done() {
          clearTimeout(timer);
          navigator.serviceWorker.removeEventListener("controllerchange", done);
          resolve();
        }
        navigator.serviceWorker.addEventListener("controllerchange", done, { once: true });
        if (navigator.serviceWorker.controller) done();
      });
    }
    const worker = navigator.serviceWorker.controller ?? registered.active;
    if (!worker) throw new Error("离线功能暂不可用。");
    return new Promise((resolve, reject) => {
      const channel = new MessageChannel();
      const finish = (error, value) => {
        clearTimeout(timer);
        channel.port1.close();
        if (error) reject(error);
        else resolve(value);
      };
      const timer = setTimeout(() => finish(new Error("离线操作超时，可重试。")), timeout);
      channel.port1.onmessage = ({ data }) => finish(data.error ? new Error(data.error) : null, data.value);
      try {
        worker.postMessage({ type: "melo-offline", action, ...fields }, [channel.port2]);
      } catch (error) {
        channel.port2.close();
        finish(error);
      }
    });
  }

  function formatBytes(bytes) {
    const mib = bytes / 1024 ** 2;
    if (mib >= 1024) return `${(mib / 1024).toFixed(1)} GiB`;
    return `${mib < 10 ? mib.toFixed(1) : Math.round(mib)} MiB`;
  }

  function status(text) {
    $("offline-status").textContent = text;
  }

  function listRow(item, action, label) {
    const row = document.createElement("li");
    const name = document.createElement("span");
    name.textContent = [item.title, item.artists.join("、")].filter(Boolean).join(" · ");
    name.title = name.textContent;
    const button = document.createElement("button");
    button.type = "button";
    button.className = "quiet";
    button.dataset[action] = item.sha256;
    button.textContent = label;
    button.setAttribute("aria-label", `${label} ${item.title}`);
    row.append(name, button);
    return row;
  }

  function renderSheet() {
    $("offline-trigger").hidden = !online && !local;
    if (!sheet.open) return;
    const { song, mix } = getTargets();
    const pinned = inventory.tracks.filter((item) => item.pinned);
    const bytes = inventory.tracks.reduce((total, item) => total + item.size, 0);
    $("offline-enabled").checked = inventory.enabled;
    $("offline-summary").textContent = `${inventory.tracks.length} 首原件 · ${pinned.length} 首已保留 · ${formatBytes(bytes)}`;
    $("offline-song").disabled = !online || !!job || !song;
    $("offline-mix").disabled = !online || !!job || !mix.length;
    $("offline-all").disabled = !online || !!job;
    $("offline-choices").hidden = !online;
    $("offline-trim").disabled = !!job || pinned.length === inventory.tracks.length;
    $("offline-cancel").hidden = !job;
    $("offline-resume").hidden = !online || !!job || !resume;
    $("offline-confirm").hidden = !confirmation;
    $("offline-confirm-text").textContent = confirmation?.text || "";
    $("offline-progress").hidden = !job;
    if (job) {
      $("offline-progress").max = job.plan.length;
      $("offline-progress").value = job.done;
    }
    $("offline-storage-more").hidden = inventory.tracks.length <= managementLimit;
    $("offline-download-list").replaceChildren(...inventory.tracks.slice(0, managementLimit).map((item) => {
      const row = listRow(item, "removeOriginal", "移除");
      row.querySelector("button").disabled = !!job;
      if (item.pinned) row.querySelector("span").textContent += " · 已保留";
      return row;
    }));
  }

  function renderLocalList() {
    if (!local) return;
    $("offline-playlist-more").hidden = inventory.tracks.length <= playbackLimit;
    $("offline-playlist").replaceChildren(...inventory.tracks.slice(0, playbackLimit).map((item) => {
      const row = listRow(item, "playOriginal", "播放");
      if (item.sha256 === local.item?.sha256) row.setAttribute("aria-current", "true");
      return row;
    }));
    $("offline-empty").hidden = !!inventory.tracks.length;
  }

  async function reload() {
    const snapshot = generation;
    const data = await send("list");
    if (snapshot !== generation) return;
    inventory = data;
    if (local?.item && !inventory.tracks.some((item) => item.sha256 === local.item.sha256)) {
      stopAudio();
      local.item = null;
      refreshPlayer();
    }
    renderLocalList();
    renderSheet();
  }

  async function start(action = "connect") {
    const snapshot = ++generation;
    closeLocal();
    try {
      const data = await send(action);
      if (snapshot !== generation) return;
      inventory = data;
      online = true;
    } catch {
      if (snapshot !== generation) return;
      online = false;
    }
    renderSheet();
  }

  function closeLocal() {
    if (!local) return;
    local = null;
    stopAudio();
    $("offline-playlist").replaceChildren();
    if (sheet.open) sheet.close();
  }

  function lock(action) {
    ++generation;
    online = false;
    inventory = empty();
    resume = null;
    confirmation = null;
    clearTimeout(preloadTimer);
    preloadKey = null;
    cancelJob();
    closeLocal();
    $("offline-download-list").replaceChildren();
    status("");
    if (sheet.open) sheet.close();
    renderSheet();
    if (action === "lock" || (!navigator.serviceWorker.controller && !registration)) return Promise.resolve();
    return send(action);
  }

  async function openLocal() {
    if (local) return true;
    if (opening) return opening;
    const snapshot = generation;
    const work = (async () => {
      try {
        const data = await send("open-offline");
        if (snapshot !== generation || !data?.tracks.length) return false;
        if (job) cancelJob();
        clearTimeout(preloadTimer);
        online = false;
        confirmation = null;
        inventory = data;
        local = { item: null };
        playbackLimit = 40;
        renderLocalList();
        renderSheet();
        return true;
      } catch {
        return false;
      }
    })().finally(() => { opening = undefined; });
    opening = work;
    return work;
  }

  function choose(item) {
    if (!local || !item) return;
    local.item = item;
    const token = prepareMedia(item);
    audio.muted = false;
    if (token.resume) audio.currentTime = 0;
    audio.play().catch(() => {});
    renderLocalList();
    refreshPlayer();
  }

  function move(delta) {
    if (!local) return;
    const index = inventory.tracks.findIndex((item) => item.sha256 === local.item?.sha256);
    choose(inventory.tracks[index + delta]);
  }

  function toggle() {
    if (!local) return;
    if (!local.item) choose(inventory.tracks[0]);
    else if (audio.ended || !audio.hasAttribute("src")) choose(local.item);
    else if (audio.paused) audio.play().catch(() => {});
    else audio.pause();
  }

  function cancelJob() {
    if (!job) return;
    const canceled = job;
    job = null;
    send("cancel", { job: canceled.token }).catch(() => {});
  }

  async function run(plan) {
    if (job || !online) return;
    resume = plan;
    const task = { token: crypto.randomUUID(), plan, done: 0 };
    job = task;
    let failures = 0;
    const ready = new Set(inventory.tracks.filter((item) => item.pinned).map((item) => item.sha256));
    renderSheet();
    for (const item of plan) {
      if (job !== task) return;
      if (!ready.has(item.hash)) {
        try {
          await send("pin", { key: item.key, hash: item.hash, job: task.token }, 190_000);
        } catch (error) {
          if (job !== task) return;
          failures++;
          if (error.message === "设备存储空间不足。" || !navigator.onLine) break;
        }
      }
      if (job !== task) return;
      task.done++;
      $("offline-progress").value = task.done;
      status(`正在检查并保留原件 ${task.done} / ${plan.length}`);
    }
    if (job !== task) return;
    job = null;
    if (!failures) resume = null;
    await reload().catch(() => renderSheet());
    status(failures ? "部分原件未能保存，可继续下载。" : "已保留所选原件。");
  }

  async function plan(target) {
    const snapshot = generation;
    if (!online || job) return;
    confirmation = null;
    const { song, mix } = getTargets();
    const keys = (target === "song" ? [song] : mix).filter(Boolean).map(identity);
    const items = await send("plan", { target, keys });
    if (snapshot !== generation || job) return;
    if (!items.length) {
      status("当前没有可下载的原件。");
      renderSheet();
      return;
    }
    if (target !== "library") {
      await run(items);
      return;
    }
    const existing = new Set(inventory.tracks.map((item) => item.sha256));
    const remaining = items.filter((item) => !existing.has(item.hash)).reduce((total, item) => total + item.size, 0);
    confirmation = {
      items,
      text: `保留全部 ${items.length} 首原件，预计下载 ${formatBytes(remaining)}。`,
    };
    renderSheet();
  }

  function preload(item) {
    clearTimeout(preloadTimer);
    if (!online || !item || job || !navigator.onLine) return;
    const network = navigator.connection;
    if (!network || network.saveData || !["wifi", "ethernet"].includes(network.type)) return;
    const key = identity(item);
    if (key === preloadKey) return;
    preloadTimer = setTimeout(() => {
      if (audio.paused || !online || job || network.saveData || !["wifi", "ethernet"].includes(network.type)) return;
      preloadKey = key;
      send("preload", { key }).catch(() => { preloadKey = null; });
    }, 15_000);
  }

  $("offline-trigger").addEventListener("click", () => {
    if (!online && !local) return;
    managementLimit = 40;
    status("");
    sheet.showModal();
    renderSheet();
    reload().catch((error) => status(error.message));
  });
  $("offline-close").addEventListener("click", () => sheet.close());
  sheet.addEventListener("close", () => {
    confirmation = null;
    if (!$("offline-trigger").hidden) $("offline-trigger").focus();
  });
  $("offline-enabled").addEventListener("change", async ({ target }) => {
    try {
      await send("enable", { enabled: target.checked });
      if (!target.checked && local) returnToLogin();
      else await reload();
    } catch (error) {
      target.checked = inventory.enabled;
      status(error.message);
    }
  });
  for (const target of ["song", "mix", "all"]) {
    $(`offline-${target}`).addEventListener("click", () => {
      plan(target === "all" ? "library" : target).catch((error) => status(error.message));
    });
  }
  $("offline-confirm-all").addEventListener("click", () => {
    const items = confirmation?.items;
    confirmation = null;
    if (items) run(items);
  });
  $("offline-cancel").addEventListener("click", () => {
    cancelJob();
    renderSheet();
    status("下载已取消，已验证的原件会保留。");
    reload().catch(() => {});
  });
  $("offline-resume").addEventListener("click", async () => {
    if (!resume || job) return;
    const remaining = resume;
    try {
      await reload();
      if (resume === remaining) await run(remaining);
    } catch (error) {
      status(error.message);
    }
  });
  $("offline-trim").addEventListener("click", async () => {
    try {
      await send("trim");
      await reload();
      status("已清理自动缓存。");
    } catch (error) {
      status(error.message);
    }
  });
  $("offline-download-list").addEventListener("click", async (event) => {
    const hash = event.target.closest("[data-remove-original]")?.dataset.removeOriginal;
    if (!hash || job) return;
    try {
      await send("remove", { hash });
      await reload();
    } catch (error) {
      status(error.message);
    }
  });
  $("offline-storage-more").addEventListener("click", () => {
    managementLimit += 40;
    renderSheet();
  });
  $("offline-playlist-more").addEventListener("click", () => {
    playbackLimit += 40;
    renderLocalList();
  });
  $("offline-playlist").addEventListener("click", (event) => {
    const hash = event.target.closest("[data-play-original]")?.dataset.playOriginal;
    if (hash) choose(inventory.tracks.find((item) => item.sha256 === hash));
  });
  navigator.serviceWorker.addEventListener("message", ({ data }) => {
    if (data?.type === "melo-offline-reset") returnToLogin();
  });

  return {
    start, lock, openLocal, move, toggle, preload,
    get local() { return local; },
    get tracks() { return inventory.tracks; },
  };
}
