"use strict";

function createMeloLyrics({ audio, seek, isReady, onCarLine }) {
  const byId = (id) => document.getElementById(id);
  const sheet = byId("lyrics-sheet");
  const scroll = byId("lyrics-scroll");
  const list = byId("lyrics-lines");
  const status = byId("lyrics-status");
  const follow = byId("lyrics-follow");
  const compact = byId("lyrics-open-line");
  const disc = byId("lyrics-open-disc");
  const preview = byId("lyrics-preview-text");
  const closeButton = byId("lyrics-close");
  const cover = byId("cover");
  const header = byId("lyrics-header");
  const controls = byId("lyrics-controls");
  const timeline = byId("timeline");
  const transport = byId("transport");
  const motion = matchMedia("(prefers-reduced-motion: reduce)");
  const settings = byId("lyrics-settings");
  const words = byId("lyrics-words");
  const translation = byId("lyrics-translation");
  const car = byId("lyrics-car");
  const carStyle = byId("lyrics-car-style");
  const offset = byId("lyrics-offset");
  const resetOffset = byId("lyrics-reset-offset");
  const preferenceKey = "melo-lyrics-preferences";
  const messages = { idle: "暂无歌词", loading: "正在读取歌词…", none: "暂无歌词", error: "歌词暂时无法读取" };

  let source = null;
  let state = { phase: "idle" };
  let active = -1;
  let anchor = 0;
  let opener = null;
  let followTimer = 0;
  let frame = 0;
  let lastCarLine = null;
  let calibration = 0;
  let rows = [];

  function read(key) {
    try { return JSON.parse(localStorage.getItem(key)); }
    catch { return null; }
  }

  function write(key, value) {
    try {
      if (value === null) localStorage.removeItem(key);
      else localStorage.setItem(key, JSON.stringify(value));
    } catch {}
  }

  const prefs = read(preferenceKey) || {};
  words.checked = prefs.words !== false;
  translation.value = ["auto", "show", "off"].includes(prefs.translation) ? prefs.translation : "auto";
  car.checked = prefs.car === true;
  carStyle.value = prefs.carStyle === "line" ? "line" : "song";
  settings.hidden = false;
  byId("lyrics-car-format").hidden = !car.checked;

  const validTime = (value) => Number.isSafeInteger(value) && value >= 0;
  const limitOffset = (value) => Number.isFinite(value) ? Math.max(-10000, Math.min(10000, Math.round(value))) : 0;

  function parse(data) {
    if (typeof data?.recording !== "string" || !data.recording
      || !["word", "line", "plain", "none"].includes(data.kind) || !Array.isArray(data.lines)) throw new Error();
    if (data.kind === "none" || !data.lines.length) return { phase: "none" };
    const timed = data.kind === "word" || data.kind === "line";
    let previousStart = -1;
    let furthestEnd = 0;
    const lines = data.lines.map((line, index) => {
      if (typeof line?.text !== "string" || (timed && line.start !== null && (!validTime(line.start) || line.start < previousStart))) {
        throw new Error();
      }
      const start = timed ? line.start ?? Infinity : null;
      const next = data.lines[index + 1]?.start;
      const end = validTime(line.end) && line.end >= start ? line.end : (next ?? Infinity);
      previousStart = start;
      furthestEnd = Math.max(furthestEnd, end);
      return {
        start, end, furthestEnd, text: line.text, translation: typeof line.translation === "string" ? line.translation : "",
        words: data.kind === "word" && Array.isArray(line.words) ? line.words : [],
      };
    });
    return { phase: "ready", timed, recording: data.recording, lines };
  }

  function offsetKey() {
    return state.recording ? "melo-lyrics-offset:" + state.recording : null;
  }

  function setTrack(item, url = null) {
    if ((source?.url || null) === url) return;
    source?.controller.abort();
    calibration = 0;
    if (!url) {
      source = null;
      state = { phase: "idle" };
      render();
      return;
    }
    byId("lyrics-song").textContent = item.title;
    byId("lyrics-artist").textContent = item.artists.join("、");
    const token = { url, controller: new AbortController() };
    source = token;
    state = { phase: "loading" };
    render();
    load(token);
  }

  async function load(token) {
    const timeout = setTimeout(() => token.controller.abort(), 10_000);
    try {
      const response = await fetch(token.url, {
        credentials: "same-origin", cache: "no-store", signal: token.controller.signal,
      });
      let data = { phase: "none" };
      if (!(response.status === 404 && token.url.startsWith("/.melo-lyrics/"))) {
        if (!response.ok) throw new Error();
        data = parse(await response.json());
      }
      if (source !== token) return;
      state = data;
      calibration = limitOffset(read(offsetKey()));
    } catch {
      if (source !== token) return;
      state = { phase: "error" };
    } finally {
      clearTimeout(timeout);
    }
    render();
  }

  function makeWords(line, label) {
    const fragment = document.createDocumentFragment();
    const result = [];
    let consumed = 0;
    for (const [index, word] of line.words.entries()) {
      if (!validTime(word?.start) || typeof word.text !== "string" || !word.text) return [];
      const at = line.text.indexOf(word.text, consumed);
      if (at < 0) return [];
      const next = line.words[index + 1]?.start;
      const boundary = validTime(word.end) && word.end >= word.start ? word.end : next ?? line.end;
      const end = Number.isFinite(boundary) ? Math.max(word.start, Math.min(boundary, line.end)) : word.start;
      const span = document.createElement("span");
      span.className = "lyric-word";
      span.textContent = word.text;
      fragment.append(line.text.slice(consumed, at), span);
      consumed = at + word.text.length;
      result.push({ span, start: word.start, end });
    }
    if (result.length) {
      fragment.append(line.text.slice(consumed));
      label.replaceChildren(fragment);
    }
    return result;
  }

  function render() {
    stopFollowingPause();
    active = -1;
    anchor = 0;
    const ready = state.phase === "ready";
    compact.hidden = disc.hidden = !source;
    status.hidden = ready;
    status.textContent = messages[state.phase] || "";
    scroll.hidden = !ready;
    scroll.dataset.timed = String(!!state.timed);
    offset.disabled = !state.timed;
    offset.value = calibration;
    resetOffset.disabled = !calibration;
    rows = ready ? state.lines.map((line) => {
      const row = document.createElement("li");
      const clickable = state.timed && validTime(line.start);
      const content = document.createElement(clickable ? "button" : "div");
      content.className = "lyric-line";
      if (clickable) {
        content.type = "button";
        content.addEventListener("click", () => {
          stopFollowingPause();
          seek(Math.max(0, line.start + calibration));
          tick(true, true);
        });
      }
      const label = document.createElement("span");
      label.className = "lyric-text";
      label.textContent = line.text;
      const timedWords = words.checked ? makeWords(line, label) : [];
      content.append(label);
      if (line.translation && translation.value !== "off"
        && (translation.value === "show" || line.translation.trim() !== line.text.trim())) {
        const subtitle = document.createElement("span");
        subtitle.className = "lyric-translation";
        subtitle.textContent = line.translation;
        content.append(subtitle);
      }
      row.append(content);
      return { row, content, words: timedWords };
    }) : [];
    list.replaceChildren(...rows.map(({ row }) => row));
    scroll.scrollTop = 0;
    tick(true, true);
    updateClock();
  }

  function precedingLine(time) {
    const lines = state.lines;
    let left = 0;
    let right = lines.length;
    while (left < right) {
      const mid = (left + right) >>> 1;
      if (lines[mid].start <= time) left = mid + 1;
      else right = mid;
    }
    return left - 1;
  }

  function lineAt(time, preceding) {
    for (let index = preceding; index >= 0 && time < state.lines[index].furthestEnd; index--) {
      if (time < state.lines[index].end) return index;
    }
    return -1;
  }

  function center(index, instant = false) {
    if (!sheet.open || !state.timed || followTimer || index < 0) return;
    const row = rows[index].row.getBoundingClientRect();
    const viewport = scroll.getBoundingClientRect();
    scroll.scrollTo({
      top: scroll.scrollTop + row.top - viewport.top + (row.height - viewport.height) / 2,
      behavior: instant || motion.matches ? "instant" : "smooth",
    });
  }

  function paintWords(row, time) {
    for (const { span, start, end } of row.words) {
      const progress = Math.max(0, Math.min(1, (time - start) / Math.max(1, end - start)));
      span.style.setProperty("--word-progress", (progress * 100).toFixed(2) + "%");
      const lift = end - start >= 420 && !motion.matches ? Math.sin(Math.PI * progress) * -2 : 0;
      span.style.setProperty("--word-lift", lift.toFixed(2) + "px");
    }
  }

  function tick(forceCenter = false, instant = false) {
    const time = audio.currentTime * 1000 - calibration;
    const readable = !!source && isReady() && !audio.error && !audio.ended;
    const preceding = readable && state.timed ? precedingLine(time) : -1;
    const next = lineAt(time, preceding);
    const nextAnchor = next >= 0 ? next : Math.max(preceding, 0);
    const line = state.lines?.[next]?.text;
    const compactText = line || messages[state.phase] || "查看歌词";
    if (preview.textContent !== compactText) preview.textContent = compactText;
    if (next !== active) {
      rows[active]?.content.removeAttribute("aria-current");
      rows[next]?.content.setAttribute("aria-current", "true");
      active = next;
    }
    if (sheet.open && active >= 0) paintWords(rows[active], time);
    if ((readable && nextAnchor !== anchor) || forceCenter) {
      anchor = nextAnchor;
      center(anchor, instant);
    }
    const carLine = car.checked && readable && !audio.paused && !audio.muted && line
      ? { title: line, includeSong: carStyle.value === "song" } : null;
    if (lastCarLine?.title !== carLine?.title || lastCarLine?.includeSong !== carLine?.includeSong) {
      lastCarLine = carLine;
      onCarLine();
    }
  }

  function animate() {
    frame = 0;
    tick();
    updateClock();
  }

  function updateClock() {
    const running = sheet.open && state.timed && !document.hidden && !audio.paused && !audio.ended && !audio.error;
    if (running && !frame) frame = requestAnimationFrame(animate);
    if (!running && frame) {
      cancelAnimationFrame(frame);
      frame = 0;
    }
  }

  function refresh() {
    tick();
    updateClock();
  }

  function stopFollowingPause() {
    clearTimeout(followTimer);
    followTimer = 0;
    follow.hidden = true;
  }

  function resumeFollowing() {
    stopFollowingPause();
    center(anchor);
  }

  function pauseFollowing() {
    if (!state.timed) return;
    if (!followTimer) scroll.scrollTo({ top: scroll.scrollTop, behavior: "instant" });
    clearTimeout(followTimer);
    follow.hidden = false;
    followTimer = setTimeout(resumeFollowing, 4500);
  }

  function open(event) {
    if (!source || sheet.open) return;
    opener = event.currentTarget;
    header.prepend(cover);
    controls.append(timeline, transport, byId("player-status"));
    sheet.showModal();
    tick(true, true);
    updateClock();
  }

  function close() {
    if (!sheet.open) return;
    sheet.close();
    stopFollowingPause();
    byId("playback").before(cover);
    byId("relay").before(timeline, transport);
    byId("relay").after(byId("player-status"));
    if (document.body.dataset.screen === "ready" && opener && !opener.hidden) opener.focus({ preventScroll: true });
    opener = null;
    updateClock();
  }

  for (const button of [compact, disc]) button.addEventListener("click", open);
  closeButton.addEventListener("click", close);
  sheet.addEventListener("cancel", (event) => {
    event.preventDefault();
    close();
  });
  for (const event of ["wheel", "touchmove"]) scroll.addEventListener(event, pauseFollowing, { passive: true });
  scroll.addEventListener("pointerdown", (event) => {
    if (event.target === scroll) pauseFollowing();
  });
  scroll.addEventListener("keydown", (event) => {
    if (!state.timed || event.altKey || event.ctrlKey || event.metaKey || event.defaultPrevented) return;
    const page = scroll.clientHeight * 0.9;
    const distance = {
      ArrowUp: -48, ArrowDown: 48, PageUp: -page, PageDown: page,
      Home: -scroll.scrollHeight, End: scroll.scrollHeight,
      " ": event.target === scroll ? (event.shiftKey ? -page : page) : 0,
    }[event.key];
    if (!distance) return;
    event.preventDefault();
    pauseFollowing();
    scroll.scrollBy({ top: distance, behavior: motion.matches ? "instant" : "smooth" });
  });
  follow.addEventListener("click", () => {
    scroll.focus({ preventScroll: true });
    resumeFollowing();
  });
  new ResizeObserver(() => center(anchor, true)).observe(scroll);

  for (const control of [words, translation, car, carStyle]) control.addEventListener("change", () => {
    write(preferenceKey, { words: words.checked, translation: translation.value, car: car.checked, carStyle: carStyle.value });
    byId("lyrics-car-format").hidden = !car.checked;
    if (control === translation || control === words) render();
    else refresh();
  });

  function saveOffset(value) {
    const key = offsetKey();
    if (!key) return;
    calibration = limitOffset(value);
    write(key, calibration || null);
    offset.value = calibration;
    resetOffset.disabled = !calibration;
    tick(true);
  }
  offset.addEventListener("change", () => saveOffset(offset.valueAsNumber));
  resetOffset.addEventListener("click", () => saveOffset(0));
  for (const event of ["timeupdate", "loadedmetadata", "seeking", "seeked", "play", "playing", "pause", "ended", "error", "emptied", "volumechange"]) {
    audio.addEventListener(event, refresh);
  }
  document.addEventListener("visibilitychange", refresh);

  return { setTrack, close, refresh, carLine: () => lastCarLine };
}
