"use strict";

window.meloTelemetry = (() => {
  const limit = 500;
  const batchSize = 50;
  const maxBatchBytes = 48 * 1024;
  const encoder = new TextEncoder();
  const memory = new Map();
  let database;
  let active;
  let credentials;
  let inFlight;

  function openDatabase() {
    database ??= new Promise((resolve, reject) => {
      const request = indexedDB.open("melo-telemetry", 1);
      request.onupgradeneeded = () => request.result.createObjectStore("events", { keyPath: "event_id" });
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error);
      request.onblocked = () => reject(new Error("播放记录数据库暂不可用"));
    });
    return database;
  }

  async function withEvents(mode, update) {
    const db = await openDatabase();
    return new Promise((resolve, reject) => {
      const transaction = db.transaction("events", mode);
      const result = update(transaction.objectStore("events"));
      transaction.oncomplete = () => resolve(result?.result);
      transaction.onabort = () => reject(transaction.error);
    });
  }

  function oldestFirst(a, b) {
    return a.queued_at - b.queued_at || a.event_id.localeCompare(b.event_id);
  }

  function entryBytes(entry) {
    return encoder.encode(JSON.stringify(entry.event)).length + 1;
  }

  async function enqueue(entry) {
    if (16 + entryBytes(entry) > maxBatchBytes) return;
    try {
      await withEvents("readwrite", (store) => {
        store.put(entry);
        const request = store.getAll();
        request.onsuccess = () => {
          const entries = request.result;
          if (entries.length <= limit) return;
          entries.sort(oldestFirst);
          for (const { event_id } of entries.slice(0, entries.length - limit)) store.delete(event_id);
        };
      });
    } catch {
      memory.set(entry.event_id, entry);
      if (memory.size > limit) memory.delete(memory.keys().next().value);
    }
  }

  async function queued(scope) {
    const rows = await withEvents("readonly", (store) => store.getAll()).catch(() => []);
    const entries = new Map(rows.map((entry) => [entry.event_id, entry]));
    for (const [id, entry] of memory) entries.set(id, entry);
    const ordered = [...entries.values()].filter((entry) => entry.scope === scope).sort(oldestFirst);
    const oversized = [];
    const batch = [];
    let bytes = 16;
    for (const entry of ordered) {
      const size = entryBytes(entry);
      if (16 + size > maxBatchBytes) {
        oversized.push(entry);
        continue;
      }
      if (batch.length >= batchSize) break;
      if (batch.length && bytes + size > maxBatchBytes) break;
      batch.push(entry);
      bytes += size;
    }
    if (oversized.length) await removeBatch(oversized);
    return batch;
  }

  function eventId() {
    return crypto.randomUUID?.() || Array.from(crypto.getRandomValues(new Uint8Array(16)),
      (value) => value.toString(16).padStart(2, "0")).join("");
  }

  function start({ trackKey, navId, durationMs, source, scene, device, offline, scope = "" }) {
    if (!trackKey || active?.event.track_key === trackKey) return;
    if (active) finish("select_other");
    const now = new Date();
    active = {
      scope, since: null, listened: 0, played: false,
      event: {
        event_id: eventId(), track_key: trackKey, nav_id: navId || null,
        started_at: now.toISOString(),
        duration_ms: Number.isFinite(durationMs) && durationMs > 0 ? Math.round(durationMs) : null,
        source: offline ? "offline" : source || "queue", scene: scene || "", device: device || "",
        offline: Boolean(offline), repeat_count: 0, seek_back_count: 0, lyrics_opened: false,
        local_hour: now.getHours(), local_weekday: (now.getDay() + 6) % 7,
      },
    };
  }

  function setPlaying(playing) {
    if (!active) return;
    if (playing) {
      active.played = true;
      active.since ??= performance.now();
    } else if (active.since !== null) {
      active.listened += performance.now() - active.since;
      active.since = null;
    }
  }

  async function finish(endReason) {
    if (!active) return;
    setPlaying(false);
    const { event, listened, scope, played } = active;
    active = null;
    const listened_ms = Math.floor(listened);
    const keep = listened_ms >= 1000 || endReason === "completed" || endReason === "skip_next"
      || (endReason === "select_other" && played);
    if (!keep) return;
    const now = new Date();
    event.ended_at = new Date(Math.max(now.getTime(), Date.parse(event.started_at))).toISOString();
    event.listened_ms = listened_ms;
    event.end_reason = endReason;
    await enqueue({ event_id: event.event_id, event, scope, queued_at: now.getTime() });
    if (credentials?.signedIn) await flush(credentials);
  }

  async function removeBatch(batch) {
    const persisted = batch.filter((entry) => !memory.has(entry.event_id));
    if (persisted.length) {
      await withEvents("readwrite", (store) => {
        for (const entry of persisted) store.delete(entry.event_id);
      });
    }
    for (const entry of batch) memory.delete(entry.event_id);
  }

  async function drain(options) {
    let uploaded = 0;
    const pending = [];
    while (credentials === options && navigator.onLine) {
      const batch = pending.pop() ?? await queued(options.scope);
      if (!batch.length || credentials !== options) break;
      let result;
      try {
        result = await options.requestFn("/api/telemetry", { events: batch.map((entry) => entry.event) });
      } catch (error) {
        if (![400, 413, 422].includes(error?.status)) break;
        if (batch.length === 1) await removeBatch(batch);
        else {
          const middle = Math.floor(batch.length / 2);
          pending.push(batch.slice(middle), batch.slice(0, middle));
        }
        continue;
      }
      if (result.recorded + result.duplicate + result.skipped !== batch.length) break;
      await removeBatch(batch);
      uploaded += result.recorded;
      if (result.recorded) options.onRecorded?.();
    }
    return uploaded;
  }

  async function flushQueued() {
    let uploaded = 0;
    let options;
    do {
      options = credentials;
      if (!options.signedIn || !navigator.onLine) break;
      uploaded += await drain(options).catch(() => 0);
    } while (credentials !== options);
    return uploaded;
  }

  function flush(options) {
    openDatabase().catch(() => {});
    credentials = options;
    if (!options.signedIn || !navigator.onLine) return Promise.resolve(0);
    inFlight ??= flushQueued().finally(() => { inFlight = null; });
    return inFlight;
  }

  return {
    start, setPlaying, finish, flush,
    noteRepeat() { if (active) active.event.repeat_count++; },
    noteSeek(fromMs, toMs) { if (active && fromMs - toMs >= 5000) active.event.seek_back_count++; },
    noteLyricsOpened() { if (active) active.event.lyrics_opened = true; },
  };
})();
