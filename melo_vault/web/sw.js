"use strict";

const shellCache = "melo-shell-v8";
const shellPaths = ["/", "/app.css", "/app.js", "/offline.js", "/lyrics.js", "/telemetry.js", "/manifest.webmanifest", "/icon.svg"];
const originalsPrefix = "/.melo-offline/";
const lyricsPrefix = "/.melo-lyrics/";
const lyricsLimit = 1024 ** 2;
const autoBudget = 1024 ** 3;
const trackLimit = 64 * 1024 ** 2;
const trackLimitError = "单首离线原件不能超过 64 MiB。";
const preloadLimit = 12 * 1024 ** 2;
const chunkSize = 1024 ** 2;
const bindings = new Map();
const connections = new Map();
const transfers = new Map();
const lyricRequests = new Map();
const lyricFills = new Map();
let database;
let syncInFlight;
let onlineIndex;
let fence = 0;
let bindingEpoch = 0;
let changes = Promise.resolve();

self.addEventListener("install", (event) => {
  event.waitUntil((async () => {
    const cache = await caches.open(shellCache);
    await cache.addAll(shellPaths.map((path) => new Request(path, { cache: "reload" })));
    await self.skipWaiting();
  })());
});

self.addEventListener("activate", (event) => {
  event.waitUntil((async () => {
    const keys = await caches.keys();
    await Promise.all(keys.filter((key) => key.startsWith("melo-shell-") && key !== shellCache)
      .map((key) => caches.delete(key)));
    await self.clients.claim();
  })());
});

function db() {
  database ??= new Promise((resolve, reject) => {
    const request = indexedDB.open("melo-originals", 1);
    request.onupgradeneeded = () => {
      for (const name of ["settings", "tracks", "originals", "clients"]) request.result.createObjectStore(name);
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  }).catch((error) => {
    database = undefined;
    throw error;
  });
  return database;
}

function result(request) {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

async function transaction(names, mode, operation) {
  const tx = (await db()).transaction(names, mode);
  const done = new Promise((resolve, reject) => {
    tx.oncomplete = resolve;
    tx.onabort = () => reject(tx.error ?? new Error("存储操作已取消。"));
  });
  const stores = Object.fromEntries(names.map((name) => [name, tx.objectStore(name)]));
  const work = Promise.resolve().then(() => operation(stores)).catch((error) => {
    try { tx.abort(); } catch {}
    throw error;
  });
  const [value] = await Promise.all([work, done]);
  return value;
}

const read = (store, key) => transaction([store], "readonly", (stores) => result(stores[store].get(key)));
const settings = () => read("settings", "active");
const identity = (item) => JSON.stringify([item.key, item.nav_id]);
const audioPath = (item) => "/api/audio?" + new URLSearchParams({ key: item.key, nav_id: item.nav_id });
const lyricsPath = (item) => "/api/lyrics?" + new URLSearchParams({ key: item.key, nav_id: item.nav_id });
const lyricsKey = (hash) => [hash, -1];
const originalRange = (hash) => IDBKeyRange.bound(lyricsKey(hash), [hash, Number.MAX_SAFE_INTEGER]);
const hexHash = /^[0-9a-f]{64}$/;
const allStores = ["settings", "tracks", "originals", "clients"];

function mutate(work) {
  const operation = changes.then(work);
  changes = operation.catch(() => {});
  return operation;
}

function resetBindings() {
  bindingEpoch++;
  bindings.clear();
  onlineIndex = undefined;
  for (const transfer of transfers.values()) transfer.abort?.();
  transfers.clear();
  for (const request of lyricRequests.values()) request.controller.abort();
  lyricRequests.clear();
  lyricFills.clear();
}

async function announceReset(except) {
  const clients = await self.clients.matchAll({ type: "window" });
  for (const client of clients) {
    if (client.id !== except) client.postMessage({ type: "melo-offline-reset" });
  }
}

function replaceProfile(next) {
  return transaction(allStores, "readwrite", (stores) => {
    for (const name of allStores) stores[name].clear();
    if (next) stores.settings.put(next, "active");
  });
}

function endSession(clientId, purge) {
  fence++;
  syncInFlight = undefined;
  resetBindings();
  return mutate(async () => {
    if (purge) {
      await replaceProfile(null);
    } else {
      await transaction(["settings", "clients"], "readwrite", async ({ settings, clients }) => {
        const profile = await result(settings.get("active"));
        clients.clear();
        if (profile) settings.put({ ...profile, locked: true, generation: crypto.randomUUID() }, "active");
      });
    }
    await announceReset(clientId);
  });
}

function parseIndex(data) {
  if (typeof data.scope !== "string" || !data.scope || !Array.isArray(data.items)) throw new Error("曲库索引无效。");
  const items = new Map();
  for (const item of data.items) {
    if (item?.playable !== true || typeof item.key !== "string" || !item.key
      || typeof item.nav_id !== "string" || !item.nav_id || !hexHash.test(item.sha256)
      || !Number.isSafeInteger(item.size) || item.size <= 0) continue;
    items.set(identity(item), {
      key: item.key, nav_id: item.nav_id, sha256: item.sha256, size: item.size,
      title: typeof item.title === "string" ? item.title : "",
      artists: Array.isArray(item.artists) ? item.artists.filter((name) => typeof name === "string") : [],
      album: typeof item.album === "string" ? item.album : "",
      duration: Number.isFinite(item.duration) ? item.duration : 0,
    });
  }
  return { scope: data.scope, items };
}

function getIndex() {
  if (!syncInFlight) {
    const requestedFence = fence;
    const operation = (async () => {
      const response = await fetch("/api/cache-index", { cache: "no-store", signal: AbortSignal.timeout(10_000) });
      if (!response.ok) {
        throw Object.assign(new Error("暂时无法读取离线曲库索引。"), { status: response.status });
      }
      return { ...parseIndex(await response.json()), requestedFence };
    })().finally(() => {
      if (syncInFlight === operation) syncInFlight = undefined;
    });
    syncInFlight = operation;
  }
  return syncInFlight;
}

function connect(clientId, implicit = false) {
  const pending = connections.get(clientId);
  if (pending?.fence === fence) {
    if (!implicit) pending.implicit = false;
    return pending.done;
  }
  const existing = bindings.get(clientId);
  if (!implicit && existing?.awaitingConnect) {
    existing.awaitingConnect = false;
    return Promise.resolve(existing);
  }

  const connection = { fence, implicit };
  connection.done = bindOnline(clientId).then((binding) => {
    binding.awaitingConnect = connection.implicit;
    return binding;
  }).finally(() => {
    if (connections.get(clientId) === connection) connections.delete(clientId);
  });
  connections.set(clientId, connection);
  return connection.done;
}

async function bindOnline(clientId) {
  const { scope, items, requestedFence } = await getIndex();
  return mutate(async () => {
    if (requestedFence !== fence) throw new Error("离线会话已切换。");
    const previous = await settings();
    let profile = previous;
    if (previous?.scope !== scope) {
      if (previous) resetBindings();
      profile = { scope, generation: crypto.randomUUID(), enabled: false };
      await replaceProfile(profile);
      if (previous) await announceReset(clientId);
    } else {
      if (profile.locked) {
        profile = { ...profile, locked: false };
        await transaction(["settings"], "readwrite", ({ settings }) => settings.put(profile, "active"));
      }
      if (items.size) await reconcileOriginals(profile, items);
    }
    onlineIndex = { generation: profile.generation, items };
    const live = await self.clients.matchAll({ type: "window" });
    const ids = new Set(live.map((client) => client.id));
    await transaction(["clients"], "readwrite", async ({ clients }) => {
      for (const id of await result(clients.getAllKeys())) {
        if (!ids.has(id)) {
          clients.delete(id);
          bindings.delete(id);
        }
      }
      clients.put({ generation: profile.generation, mode: "online" }, clientId);
    });
    const binding = {
      generation: profile.generation, mode: "online",
      get items() {
        return onlineIndex?.generation === this.generation ? onlineIndex.items : new Map();
      },
    };
    bindings.set(clientId, binding);
    return binding;
  });
}

async function openOffline(clientId) {
  const requestedFence = fence;
  let reachable = false;
  try {
    await fetch("/api/home", { cache: "no-store", signal: AbortSignal.timeout(4000) });
    reachable = true;
  } catch {}
  if (reachable) return null;
  return mutate(async () => {
    if (requestedFence !== fence) return null;
    const profile = await settings();
    if (!profile?.enabled || profile.locked) return null;
    const binding = { generation: profile.generation, mode: "offline" };
    const info = await inventory(binding);
    if (!info.tracks.length) return null;
    await transaction(["clients"], "readwrite", ({ clients }) => clients.put(binding, clientId));
    bindings.set(clientId, binding);
    return info;
  });
}

async function bindingFor(clientId, mode, allowNew = false) {
  if (!clientId) return null;
  const binding = bindings.get(clientId) ?? await read("clients", clientId);
  if (!binding && allowNew) return connect(clientId, true);
  if (binding?.mode !== mode) return null;
  const profile = await settings();
  if (profile?.generation !== binding.generation || profile.locked) return null;
  if (mode === "offline") return profile.enabled ? binding : null;
  return binding.items ? binding : connect(clientId, true);
}

async function reconcileOriginals(profile, items) {
  const currentByRecording = new Map();
  const currentByHash = new Map();
  for (const item of items.values()) {
    currentByRecording.set(item.nav_id, item);
    currentByHash.set(item.sha256, item);
  }
  await updateTracks(profile, async (stores) => {
    for (const entry of await result(stores.tracks.getAll())) {
      const current = currentByRecording.get(entry.nav_id);
      if (!current || current.sha256 === entry.sha256) continue;
      const alias = currentByHash.get(entry.sha256);
      if (alias) {
        forgetLyrics(entry.sha256);
        stores.originals.delete(lyricsKey(entry.sha256));
        stores.tracks.put({ ...entry, ...alias, cacheId: crypto.randomUUID() }, entry.sha256);
      }
      else removeOriginal(stores, entry.sha256);
    }
  });
}

function currentOriginal(binding, item) {
  const current = binding.items.get(identity(item));
  return current?.sha256 === item.sha256 && current.size === item.size;
}

async function inventory(binding) {
  return transaction(["settings", "tracks"], "readonly", async ({ settings, tracks }) => {
    const profile = await result(settings.get("active"));
    if (profile?.generation !== binding.generation) throw new Error("离线会话已切换。");
    const entries = await result(tracks.getAll());
    entries.sort((left, right) => right.used - left.used);
    return { enabled: profile.enabled, tracks: entries.map(({ cacheId, ...entry }) => entry) };
  });
}

function trim(stores, entries, budget) {
  const unpinned = entries.filter((entry) => !entry.pinned).sort((left, right) => left.used - right.used);
  let bytes = unpinned.reduce((sum, entry) => sum + entry.size, 0);
  for (const entry of unpinned) {
    if (bytes <= budget) break;
    removeOriginal(stores, entry.sha256);
    bytes -= entry.size;
  }
}

function removeOriginal(stores, hash) {
  forgetLyrics(hash);
  stores.tracks.delete(hash);
  stores.originals.delete(originalRange(hash));
}

function updateTracks(binding, operation) {
  return transaction(["settings", "tracks", "originals"], "readwrite", async (stores) => {
    const profile = await result(stores.settings.get("active"));
    if (profile?.generation !== binding.generation) throw new Error("离线会话已切换。");
    return operation(stores);
  });
}

function touch(binding, sha256, pin = false) {
  return updateTracks(binding, async ({ tracks }) => {
    const entry = await result(tracks.get(sha256));
    if (!entry) return false;
    tracks.put({ ...entry, pinned: entry.pinned || pin, used: Date.now() }, sha256);
    return true;
  });
}

async function verifyAndStore(binding, item, bytes, type, pinned) {
  if (bytes.byteLength !== item.size) throw new Error("原件长度与曲库索引不符。");
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
  const hash = Array.from(digest, (byte) => byte.toString(16).padStart(2, "0")).join("");
  if (hash !== item.sha256) throw new Error("原件校验失败，未保存。");
  return mutate(async () => {
    if (!currentOriginal(binding, item)) throw new Error("原件已更新，请重新选择下载。");
    return updateTracks(binding, async (stores) => {
      const entries = await result(stores.tracks.getAll());
      const existing = entries.find((entry) => entry.sha256 === hash);
      const sameRecording = existing && identity(existing) === identity(item);
      const entry = {
        ...item, type, pinned: pinned || !!existing?.pinned, used: Date.now(),
        cacheId: (sameRecording && existing.cacheId) || crypto.randomUUID(),
      };
      if (existing && !sameRecording) {
        forgetLyrics(hash);
        stores.originals.delete(lyricsKey(hash));
      }
      // WebKit cannot reliably persist worker-created Blobs. Byte chunks also keep seeks bounded.
      if (!existing) {
        for (let offset = 0; offset < bytes.byteLength; offset += chunkSize) {
          stores.originals.put(bytes.slice(offset, offset + chunkSize).buffer, [hash, offset / chunkSize]);
        }
      }
      stores.tracks.put(entry, hash);
      trim(stores, [...entries.filter((prior) => prior.sha256 !== hash), entry], autoBudget);
      return entry.cacheId;
    });
  });
}

function fullOriginal(response, item) {
  if (response.status !== 200 && response.status !== 206) return false;
  if (response.status === 206 &&
    response.headers.get("Content-Range") !== `bytes 0-${item.size - 1}/${item.size}`) return false;
  const length = response.headers.get("Content-Length");
  return !length || Number(length) === item.size;
}

function storeTransfer(binding, item, work, { abort, clientId, job, prefetch } = {}) {
  const key = `${binding.generation}/${item.sha256}`;
  const transfer = {
    abort, clientId, job, prefetch,
    done: work.finally(() => {
      if (transfers.get(key) === transfer) transfers.delete(key);
    }),
  };
  transfer.done.catch(() => {});
  transfers.set(key, transfer);
  return transfer;
}

function activeTransfer(binding, item) {
  return transfers.get(`${binding.generation}/${item.sha256}`);
}

const lyricRequestKey = (binding, item) => `${item.sha256}/${binding.generation}/${identity(item)}`;
const lyricHeaders = { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" };

function forgetLyrics(hash) {
  for (const pending of [lyricRequests, lyricFills]) {
    for (const key of pending.keys()) {
      if (key.startsWith(hash + "/")) pending.delete(key);
    }
  }
}

function lyricResponse({ body, response }) {
  if (response) return response.clone();
  return body ? new Response(body, { headers: lyricHeaders })
    : new Response(null, { status: 502, headers: lyricHeaders });
}

async function fetchLyrics(request, signal) {
  const response = await fetch(request, { cache: "no-store", signal });
  if (response.status !== 200) return { response };
  const reader = response.body?.getReader();
  if (!reader) return {};
  const decoder = new TextDecoder("utf-8", { fatal: true });
  const parts = [];
  let size = 0;
  try {
    if (Number(response.headers.get("Content-Length")) > lyricsLimit) return {};
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > lyricsLimit) return {};
      parts.push(decoder.decode(value, { stream: true }));
    }
    parts.push(decoder.decode());
    const body = parts.join("");
    const data = JSON.parse(body);
    if (typeof data?.recording === "string" && data.recording
      && ["word", "line", "plain", "none"].includes(data.kind) && Array.isArray(data.lines)) return { body };
    return {};
  } catch (error) {
    if (signal.aborted) throw error;
    return {};
  } finally {
    reader.cancel().catch(() => {});
  }
}

function requestLyrics(binding, item) {
  const key = lyricRequestKey(binding, item);
  let pending = lyricRequests.get(key);
  if (!pending) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 10_000);
    pending = { controller, done: fetchLyrics(lyricsPath(item), controller.signal).finally(() => {
      clearTimeout(timer);
      if (lyricRequests.get(key) === pending) lyricRequests.delete(key);
    }) };
    lyricRequests.set(key, pending);
  }
  return pending.done;
}

function lyricTarget(binding, item) {
  return updateTracks(binding, async ({ tracks, originals }) => {
    const entry = await result(tracks.get(item.sha256));
    if (!entry || entry.nav_id !== item.nav_id) return null;
    if (!entry.cacheId) {
      entry.cacheId = crypto.randomUUID();
      tracks.put(entry, item.sha256);
    }
    const cached = await result(originals.get(lyricsKey(item.sha256)));
    return { cacheId: entry.cacheId, cached: !!cached };
  });
}

function saveLyrics(binding, item, cacheId, body) {
  return mutate(async () => {
    if (!currentOriginal(binding, item)) return;
    await updateTracks(binding, async ({ tracks, originals }) => {
      const entry = await result(tracks.get(item.sha256));
      if (entry?.cacheId === cacheId) originals.put(body, lyricsKey(item.sha256));
    });
  });
}

function backfillLyrics(event, binding, item) {
  const key = lyricRequestKey(binding, item);
  if (lyricFills.has(key)) return;
  const fill = (async () => {
    const target = await lyricTarget(binding, item);
    if (!target || target.cached || !currentOriginal(binding, item)) return;
    const { body } = await requestLyrics(binding, item);
    if (body) await saveLyrics(binding, item, target.cacheId, body);
  })().catch(() => {}).finally(() => {
    if (lyricFills.get(key) === fill) lyricFills.delete(key);
  });
  lyricFills.set(key, fill);
  event.waitUntil(fill);
}

async function feedLyrics(event, url) {
  const request = event.request;
  const itemKey = identity({ key: url.searchParams.get("key"), nav_id: url.searchParams.get("nav_id") });
  const binding = bindings.get(event.clientId);
  const item = binding?.items?.get(itemKey);
  if (!item || url.search !== new URL(lyricsPath(item), url).search
    || request.credentials === "omit" || request.headers.has("Authorization")) {
    return lyricResponse(await fetchLyrics(request, request.signal));
  }

  const pending = requestLyrics(binding, item);
  const key = lyricRequestKey(binding, item);
  const transfer = activeTransfer(binding, item);
  if (!lyricFills.has(key)) {
    const target = lyricTarget(binding, item);
    const fill = Promise.all([target, pending]).then(async ([original, { body }]) => {
      if (!body) return;
      const cacheId = original?.cacheId ?? await transfer?.done;
      if (cacheId) await saveLyrics(binding, item, cacheId, body);
    }).catch(() => {}).finally(() => {
      if (lyricFills.get(key) === fill) lyricFills.delete(key);
    });
    if (transfer) lyricFills.set(key, fill);
    event.waitUntil(fill);
  }
  const lyrics = await pending;
  if (!currentOriginal(binding, item)) return new Response(null, { status: 409, headers: lyricHeaders });
  return lyricResponse(lyrics);
}

async function download(event, binding, key, pin, clientId, job, hash, cancelled) {
  const item = binding.items.get(key);
  if (pin && item?.sha256 !== hash) throw new Error("原件已更新，请重新选择下载。");
  if (!item || cancelled() || (!pin && item.size > preloadLimit)) return;
  if (item.size > trackLimit) throw new Error(trackLimitError);
  if (await touch(binding, item.sha256, pin)) {
    backfillLyrics(event, binding, item);
    return;
  }
  const pending = activeTransfer(binding, item);
  if (pending) {
    if (!pin) return;
    await pending.done.catch(() => {});
    if (await touch(binding, item.sha256, pin)) {
      backfillLyrics(event, binding, item);
      return;
    }
    const replacement = activeTransfer(binding, item);
    if (replacement) {
      await replacement.done;
      if (await touch(binding, item.sha256, pin)) {
        backfillLyrics(event, binding, item);
        return;
      }
    }
  }
  if (cancelled()) return;
  if (!currentOriginal(binding, item)) throw new Error("原件已更新，请重新选择下载。");
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), pin ? 180_000 : 75_000);
  const work = (async () => {
    const response = await fetch(audioPath(item), { cache: "no-store", signal: controller.signal });
    try {
      if (!response.body || !fullOriginal(response, item)) throw new Error("没有收到完整原件。");
      const bytes = new Uint8Array(item.size);
      let offset = 0;
      const reader = response.body.getReader();
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        if (value.byteLength > bytes.length - offset) throw new Error("原件长度与曲库索引不符。");
        bytes.set(value, offset);
        offset += value.byteLength;
      }
      if (controller.signal.aborted) throw new Error("下载已取消。");
      return await verifyAndStore(binding, item, bytes.subarray(0, offset), response.headers.get("Content-Type") || "", pin);
    } finally {
      controller.abort();
    }
  })().finally(() => clearTimeout(timeout));
  await storeTransfer(binding, item, work, {
    abort: () => controller.abort(), clientId, job, prefetch: !pin,
  }).done;
  backfillLyrics(event, binding, item);
}

function audioSpan(response) {
  const rawLength = response.headers.get("Content-Length");
  const length = rawLength !== null && /^\d+$/.test(rawLength) ? Number(rawLength) : NaN;
  if (rawLength !== null && !Number.isSafeInteger(length)) return null;
  if (response.status === 200 && rawLength !== null) {
    return { start: 0, end: length - 1, total: length };
  }
  const range = response.status === 206 && /^bytes (\d+)-(\d+)\/(\d+)$/.exec(response.headers.get("Content-Range"));
  if (!range) return null;
  const [start, end, total] = range.slice(1).map(Number);
  if (![start, end, total].every(Number.isSafeInteger) || start > end || end >= total
    || (rawLength !== null && length !== end - start + 1)) return null;
  return { start, end, total };
}

function streamAudio(event, response, span, cache) {
  const request = event.request;
  const resumeController = new AbortController();
  let reader = response.body.getReader();
  let offset = span?.start ?? 0;
  let delivered = 0;
  let resumes = 0;
  const pieces = cache ? [] : null;
  let finish;
  let settle;
  const done = new Promise((resolve, reject) => { finish = resolve; settle = reject; });
  let abort;
  function stop(reason) {
    resumeController.abort();
    request.signal.removeEventListener("abort", abort);
    if (pieces) pieces.length = 0;
    return reader.cancel(reason).catch(() => {});
  }
  const stream = new ReadableStream({
    start(controller) {
      abort = () => {
        const error = new Error("音频传输已取消。");
        stop(error);
        controller.error(error);
        finish();
      };
      if (request.signal.aborted) abort();
      else request.signal.addEventListener("abort", abort, { once: true });
    },
    async pull(controller) {
      try {
        while (!resumeController.signal.aborted) {
          let part;
          try {
            part = await reader.read();
          } catch (error) {
            if (!span || offset > span.end) throw error;
          }
          if (resumeController.signal.aborted) return;
          if (part && !part.done) {
            const value = part.value;
            offset += value.byteLength;
            delivered += value.byteLength;
            if (span && offset > span.end + 1) throw new Error("音频长度与响应范围不符。");
            if (cache && delivered <= cache.item.size) pieces.push(value);
            else if (pieces) pieces.length = 0;
            controller.enqueue(value);
            return;
          }
          if (!span || offset > span.end) break;
          if (delivered === 0 || resumes >= 3) throw new Error("音频传输中断。");
          resumes++;
          await reader.cancel().catch(() => {});
          if (resumeController.signal.aborted) return;
          const next = await fetch(request.url, {
            cache: "no-store", credentials: "same-origin",
            headers: { Range: `bytes=${offset}-${span.end}` },
            signal: resumeController.signal,
          });
          if (next.status !== 206 || !next.body
            || next.headers.get("Content-Range") !== `bytes ${offset}-${span.end}/${span.total}`) {
            next.body?.cancel().catch(() => {});
            throw new Error("音频续传范围不符。");
          }
          reader = next.body.getReader();
        }
        if (resumeController.signal.aborted) return;
        request.signal.removeEventListener("abort", abort);
        controller.close();
        if (cache && delivered === cache.item.size) {
          const { binding, item } = cache;
          new Blob(pieces).arrayBuffer().then((bytes) => verifyAndStore(
            binding, item, new Uint8Array(bytes), response.headers.get("Content-Type") || "", false,
          )).then((cacheId) => {
            backfillLyrics(event, binding, item);
            finish(cacheId);
          }, settle);
        } else finish();
      } catch (error) {
        if (resumeController.signal.aborted) return;
        stop(error);
        controller.error(error);
        if (cache) settle(error);
      }
    },
    cancel(reason) {
      finish();
      return stop(reason);
    },
  });
  if (cache) {
    const transfer = storeTransfer(cache.binding, cache.item, done, { abort });
    event.waitUntil(transfer.done.catch(() => {}));
  }
  return new Response(stream, response);
}

function originalBody(binding, hash, start, end) {
  let offset = start;
  return new ReadableStream({
    async pull(controller) {
      const number = Math.floor(offset / chunkSize);
      const bytes = await transaction(["settings", "originals"], "readonly", async ({ settings, originals }) => {
        const profile = await result(settings.get("active"));
        if (profile?.generation !== binding.generation || (binding.mode === "offline" && !profile.enabled)) return null;
        return result(originals.get([hash, number]));
      });
      if (!bytes) throw new Error("原件已移除。");
      const skip = offset % chunkSize;
      const length = Math.min(end - offset + 1, bytes.byteLength - skip);
      controller.enqueue(new Uint8Array(bytes, skip, length));
      offset += length;
      if (offset > end) controller.close();
    },
  });
}

function serveOriginal(binding, entry, request) {
  const { sha256, size, type } = entry;
  const headers = new Headers({
    "Accept-Ranges": "bytes", "Content-Type": type || "application/octet-stream",
    "Cache-Control": "no-store",
  });
  const range = request.headers.get("Range");
  if (range && request.method === "GET") {
    const match = /^bytes=(\d*)-(\d*)$/i.exec(range);
    let start = Number(match?.[1] || 0);
    let end = match?.[2] ? Math.min(Number(match[2]), size - 1) : size - 1;
    if (match && !match[1] && match[2]) {
      const suffix = Number(match[2]);
      start = suffix > 0 ? Math.max(0, size - suffix) : size;
      end = size - 1;
    }
    if (!match || (!match[1] && !match[2]) || start > end || start >= size) {
      headers.set("Content-Range", `bytes */${size}`);
      return new Response(null, { status: 416, headers });
    }
    headers.set("Content-Range", `bytes ${start}-${end}/${size}`);
    headers.set("Content-Length", String(end - start + 1));
    return new Response(originalBody(binding, sha256, start, end), { status: 206, headers });
  }
  headers.set("Content-Length", String(size));
  return new Response(request.method === "HEAD" ? null : originalBody(binding, sha256, 0, size - 1), { headers });
}

async function cachedOriginal(binding, sha256) {
  return transaction(["settings", "tracks"], "readwrite", async (stores) => {
    const profile = await result(stores.settings.get("active"));
    if (profile?.generation !== binding.generation || (binding.mode === "offline" && !profile.enabled)) return null;
    const entry = await result(stores.tracks.get(sha256));
    if (!entry) return null;
    stores.tracks.put({ ...entry, used: Date.now() }, sha256);
    return entry;
  });
}

async function feedAudio(event, url) {
  const request = event.request;
  let binding;
  let item;
  try {
    binding = await bindingFor(event.clientId, "online", true);
    const key = identity({ key: url.searchParams.get("key"), nav_id: url.searchParams.get("nav_id") });
    item = binding?.items.get(key);
    if (item) {
      let entry = await cachedOriginal(binding, item.sha256);
      const transfer = activeTransfer(binding, item);
      if (!entry && transfer?.prefetch) {
        const timer = setTimeout(() => transfer.abort(), 1800);
        try {
          await transfer.done.catch(() => {});
        } finally {
          clearTimeout(timer);
        }
        item = binding.items.get(key);
        entry = item && await cachedOriginal(binding, item.sha256);
      }
      if (entry && currentOriginal(binding, item)) {
        if (request.method === "GET") backfillLyrics(event, binding, item);
        return serveOriginal(binding, entry, request);
      }
    }
  } catch {}
  const response = await fetch(request);
  if (request.method !== "GET" || request.credentials === "omit" || !response.body) return response;
  const span = audioSpan(response);
  const shouldCache = item && item.size <= trackLimit && fullOriginal(response, item)
    && currentOriginal(binding, item) && !activeTransfer(binding, item);
  if (!span && !shouldCache) return response;
  return streamAudio(event, response, span, shouldCache ? { binding, item } : null);
}

async function localAudio(event, hash) {
  try {
    const binding = hexHash.test(hash) && await bindingFor(event.clientId, "offline");
    const entry = binding && await cachedOriginal(binding, hash);
    if (entry) return serveOriginal(binding, entry, event.request);
  } catch {}
  return new Response(null, { status: 404 });
}

async function localLyrics(event, hash) {
  const before = bindingEpoch;
  if (event.request.method === "GET" && hexHash.test(hash) && event.clientId) {
    try {
      const body = await transaction(allStores, "readonly", async (stores) => {
        const profile = await result(stores.settings.get("active"));
        const binding = await result(stores.clients.get(event.clientId));
        if (!profile?.enabled || profile.locked || binding?.mode !== "offline"
          || binding.generation !== profile.generation || !await result(stores.tracks.get(hash))) return null;
        return result(stores.originals.get(lyricsKey(hash)));
      });
      if (before === bindingEpoch && body) return new Response(body, { headers: lyricHeaders });
    } catch {}
  }
  return new Response(null, { status: 404, headers: { "Cache-Control": "no-store" } });
}

self.addEventListener("fetch", (event) => {
  const request = event.request;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith(lyricsPrefix)) {
    event.respondWith(localLyrics(event, url.pathname.slice(lyricsPrefix.length)));
    return;
  }
  if (!["GET", "HEAD"].includes(request.method)) return;
  if (url.pathname === "/api/audio") {
    event.respondWith(feedAudio(event, url));
  } else if (url.pathname === "/api/lyrics" && request.method === "GET") {
    event.respondWith(feedLyrics(event, url));
  } else if (url.pathname.startsWith(originalsPrefix)) {
    event.respondWith(localAudio(event, url.pathname.slice(originalsPrefix.length)));
  } else if (shellPaths.includes(url.pathname) && request.method === "GET") {
    event.respondWith(fetch(request).catch(async () => {
      const cache = await caches.open(shellCache);
      return await cache.match(url.pathname) || Response.error();
    }));
  }
});

async function handle(event, clientId, data, cancelled) {
  if (data.action === "clear" || data.action === "expire") return endSession(clientId, data.action === "clear");
  if (data.action === "connect") return inventory(await connect(clientId));
  if (data.action === "refresh") {
    const before = fence;
    await Promise.allSettled([connections.get(clientId)?.done, syncInFlight]);
    if (before !== fence) throw new Error("离线会话已切换。");
    return inventory(await bindOnline(clientId));
  }
  if (data.action === "open-offline") return openOffline(clientId);
  if (data.action === "cancel") {
    for (const transfer of transfers.values()) {
      if (transfer.clientId === clientId && transfer.job === data.job) transfer.abort?.();
    }
    return;
  }
  const binding = await bindingFor(clientId, "online") || await bindingFor(clientId, "offline");
  if (!binding) throw new Error("离线曲库暂不可用。");
  if (data.action === "list") return inventory(binding);
  if (data.action === "enable") {
    return transaction(["settings"], "readwrite", async ({ settings }) => {
      const profile = await result(settings.get("active"));
      if (profile?.generation !== binding.generation) throw new Error("离线会话已切换。");
      settings.put({ ...profile, enabled: data.enabled === true }, "active");
    });
  }
  if (data.action === "remove" || data.action === "trim") {
    return updateTracks(binding, async (stores) => {
      if (data.action === "trim") {
        trim(stores, await result(stores.tracks.getAll()), 0);
      } else if (hexHash.test(data.hash)) {
        removeOriginal(stores, data.hash);
      }
    });
  }
  if (binding.mode !== "online") throw new Error("联网后可下载歌曲。");
  if (data.action === "plan") {
    const items = data.target === "library" ? binding.items : new Map(
      (data.keys || []).map((key) => [key, binding.items.get(key)]).filter(([, item]) => item),
    );
    const seen = new Set();
    const plan = [];
    for (const [key, item] of items) {
      if (seen.has(item.sha256)) continue;
      seen.add(item.sha256);
      plan.push({ key, hash: item.sha256, size: item.size });
    }
    if (plan.length === 1 && plan[0].size > trackLimit) throw new Error(trackLimitError);
    return plan;
  }
  if (data.action === "pin" || data.action === "preload") {
    await download(event, binding, data.key, data.action === "pin", clientId, data.job, data.hash, cancelled);
    return;
  }
  throw new Error("未知离线操作。");
}

const cancelledJobs = new Map();
self.addEventListener("message", (event) => {
  const clientId = event.source?.id;
  const port = event.ports[0];
  if (!clientId || !port || event.data?.type !== "melo-offline") return;
  const data = event.data;
  const job = `${clientId}/${data.job}`;
  if (data.action === "cancel") {
    const previous = cancelledJobs.get(job);
    if (previous) clearTimeout(previous);
    cancelledJobs.set(job, setTimeout(() => cancelledJobs.delete(job), 200_000));
  }
  event.waitUntil(handle(event, clientId, data, () => cancelledJobs.has(job)).then(
    (value) => port.postMessage({ value }),
    (error) => port.postMessage({ error: error.name === "QuotaExceededError" ? "设备存储空间不足。" : error.message }),
  ).finally(() => port.close()));
});
