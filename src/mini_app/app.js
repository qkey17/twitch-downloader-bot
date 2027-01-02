'use strict';

const $ = id => document.getElementById(id);
const telegram = window.Telegram?.WebApp;
const launch = new URLSearchParams(location.search).get('vod');
const state = {data: null, full: true, start: 0, end: 0, viewStart: 0, span: 0, gesture: null, pending: false, retry: null};
const clamp = (value, min, max) => Math.max(min, Math.min(max, value));
const clock = seconds => [Math.floor(seconds / 3600), Math.floor(seconds % 3600 / 60), seconds % 60]
  .map(part => String(part).padStart(2, '0')).join(':');
const mib = 1024 ** 2;
const rangeLimit = () => state.data.maxDuration ?? state.data.duration;
const effectiveDuration = seconds => Math.min(seconds, state.data.duration);
const fullPresetLabel = live => live ? 'Весь доступный VOD' : 'Весь VOD';

function adaptView() {
  const length = state.end - state.start;
  state.span = Math.min(state.data.duration, Math.max(30, Math.ceil(length * 2.5)));
  state.viewStart = clamp(Math.round((state.start + state.end - state.span) / 2), 0,
    state.data.duration - state.span);
}

function moveInterval(start) {
  const length = state.end - state.start;
  state.start = clamp(Math.round(start), 0, state.data.duration - length);
  state.end = state.start + length;
}

function frameIndex(time, grid) {
  return clamp(Math.floor(time / grid.interval), 0, grid.count - 1);
}

const atlasCache = new Map();
const atlasRows = [];
const storyboardLifetime = new AbortController();
const PRELOAD_WORKERS = 3;
const DECODED_ATLASES = 3;
let wantedFrame, wantedPaint, paintedFrame, loadingAtlas = false, storyboardView;
window.addEventListener('pagehide', event => {
  if (!event.persisted) storyboardLifetime.abort();
});

function loadAtlas(grid, atlas, signal) {
  if (signal.aborted) return Promise.resolve(null);
  return new Promise(resolve => {
    const image = new Image();
    image.className = 'storyboard-frame';
    image.alt = '';
    image.referrerPolicy = 'no-referrer';
    const timeout = setTimeout(() => finish(false), 8000);
    function abort() { finish(false); }
    function finish(ok) {
      clearTimeout(timeout);
      signal.removeEventListener('abort', abort);
      image.onload = image.onerror = null;
      if (!ok) image.removeAttribute('src');
      resolve(ok ? image : null);
    }
    signal.addEventListener('abort', abort, {once: true});
    image.onload = () => finish(image.naturalWidth === grid.width * grid.cols &&
      image.naturalHeight >= grid.height && image.naturalHeight <= grid.height * grid.rows &&
      image.naturalHeight % grid.height === 0);
    image.onerror = abort;
    image.src = grid.images[atlas];
  });
}

async function preloadStoryboard(grid, budget = 90000) {
  const controller = new AbortController();
  const stop = () => controller.abort();
  const lifetime = storyboardView?.signal || storyboardLifetime.signal;
  if (lifetime.aborted || budget <= 0) return;
  lifetime.addEventListener('abort', stop, {once: true});
  const deadline = setTimeout(stop, budget);
  let next = 0;
  async function preload() {
    while (!controller.signal.aborted && next < grid.images.length) {
      const atlas = next++;
      // Use the same image request for preload and display, including its
      // cross-origin mode, to let the browser reuse its HTTP cache.
      const image = await loadAtlas(grid, atlas, controller.signal);
      if (image) {
        atlasRows[atlas] = image.naturalHeight / grid.height;
        if (!$('controls').hidden && wantedFrame != null) schedulePreview();
      }
    }
  }
  try {
    await Promise.all(Array.from({length: PRELOAD_WORKERS}, preload));
  } finally {
    clearTimeout(deadline);
    lifetime.removeEventListener('abort', stop);
  }
}

function availableFrame(frame, grid) {
  const capacity = grid.cols * grid.rows;
  for (let atlas = Math.floor(frame / capacity); atlas >= 0; atlas--) {
    if (atlasRows[atlas]) return Math.min(frame, atlas * capacity + atlasRows[atlas] * grid.cols - 1);
  }
  return null;
}

function preview() {
  const grid = state.data.storyboard;
  if (!grid || state.full) return;
  const frame = frameIndex(state.start, grid);
  if (frame === wantedFrame) return;
  wantedFrame = frame;
  schedulePreview();
}

function schedulePreview() {
  if (wantedPaint == null) wantedPaint = requestAnimationFrame(showFrame);
}

function showFrame() {
  wantedPaint = null;
  const grid = state.data.storyboard;
  if (state.full || !grid) return;
  const frame = availableFrame(wantedFrame, grid);
  if (frame === paintedFrame) return;
  const capacity = grid.cols * grid.rows;
  const atlas = frame === null ? -1 : Math.floor(frame / capacity);
  const image = atlasCache.get(atlas);
  const previous = $('preview').querySelector('img.storyboard-frame');
  if (previous !== image) previous?.remove();
  paintedFrame = null;
  $('previewStatus').hidden = Boolean(image);
  if (image) {
    atlasCache.delete(atlas);
    atlasCache.set(atlas, image);
    const cell = frame % capacity;
    image.style.width = grid.cols * 100 + '%';
    image.style.height = atlasRows[atlas] * 100 + '%';
    image.style.left = -(cell % grid.cols) * 100 + '%';
    image.style.top = -Math.floor(cell / grid.cols) * 100 + '%';
    if (previous !== image) $('frameViewport').append(image);
    paintedFrame = frame;
  } else if (atlas >= 0 && !loadingAtlas) {
    // The HTTP cache can evict or revalidate a resource. Resolve only one
    // miss at a time, then paint the current position, never the old one.
    loadingAtlas = true;
    const signal = storyboardView?.signal || storyboardLifetime.signal;
    loadAtlas(grid, atlas, signal).then(loaded => {
      loadingAtlas = false;
      if (signal.aborted || state.full) return;
      if (loaded) {
        atlasRows[atlas] = loaded.naturalHeight / grid.height;
        atlasCache.set(atlas, loaded);
        if (atlasCache.size > DECODED_ATLASES) atlasCache.delete(atlasCache.keys().next().value);
      } else {
        delete atlasRows[atlas];
      }
      schedulePreview();
    });
  }
}

const overview = $('overview');
const detail = $('detail');
const viewport = $('viewport');
const selected = $('selection');
const handles = selected.querySelectorAll('.handle');
const coarse = [$('coarseStart'), $('coarseEnd')];

function labelPosition(label, value, pixel, width, lower = false) {
  label.textContent = clock(value);
  label.style.left = clamp(pixel - label.offsetWidth / 2, -12, width - label.offsetWidth + 12) + 'px';
  label.style.top = lower ? '43px' : '';
}

function slider(element, value, min, max, description = clock(value)) {
  element.setAttribute('aria-valuemin', min);
  element.setAttribute('aria-valuemax', max);
  element.setAttribute('aria-valuenow', value);
  element.setAttribute('aria-valuetext', description);
}

function render() {
  if (!state.data) return;
  const full = state.start === 0 && state.end === state.data.duration;
  if (state.full !== full) {
    state.full = full;
    if (full) {
      storyboardView?.abort();
      $('preview').querySelector('img.storyboard-frame')?.remove();
      wantedFrame = paintedFrame = undefined;
    } else if (state.data.canStoryboard !== false) loadStoryboard();
  }
  preview();
  const {duration, maxBytes, maxPackets, qualities} = state.data;
  const cover = $('cover');
  cover.hidden = !state.full || !state.data.cover || cover.dataset.failed === '1';
  if (state.full && state.data.cover && !cover.getAttribute('src')) cover.src = state.data.cover;
  $('qualityPanel').hidden = qualities.length < 2;
  // Reserve the Twitch viewport before the first asynchronous atlas request.
  $('preview').hidden = state.data.canStoryboard === false && cover.hidden;
  $('preview').classList.toggle('vod-cover', state.full);
  $('previewStatus').hidden = state.full || Boolean($('preview').querySelector('img.storyboard-frame'));
  detail.hidden = state.full;
  overview.classList.toggle('static', state.full);
  viewport.tabIndex = state.full ? -1 : 0;
  viewport.setAttribute('aria-disabled', state.full);
  $('rangeTitle').textContent = state.full ? 'Весь VOD' : 'Выбранный фрагмент';
  const length = state.end - state.start;
  $('duration').textContent = clock(length);
  const overviewWidth = overview.clientWidth;
  // Reserve separate hit areas for both edges and the draggable center.
  const boxWidth = state.full ? overviewWidth : clamp(length / duration * overviewWidth, 84, overviewWidth);
  const boxLeft = clamp((state.start + length / 2) / duration * overviewWidth - boxWidth / 2,
    0, overviewWidth - boxWidth);
  viewport.style.width = boxWidth + 'px';
  viewport.style.left = boxLeft + 'px';
  slider(viewport, state.start, 0, duration - length);
  const width = detail.clientWidth;
  const left = (state.start - state.viewStart) / state.span * width;
  const right = (state.end - state.viewStart) / state.span * width;
  selected.style.left = left + 'px';
  selected.style.width = Math.max(1, right - left) + 'px';
  selected.classList.toggle('narrow', right - left < 30);
  labelPosition($('startTime'), state.start, left, width);
  labelPosition($('endTime'), state.end, right, width, right - left < 76);
  for (let i = 0; i < 2; i++) {
    const target = i ? state.end : state.start;
    const min = i ? state.start + 1 : Math.max(0, state.end - rangeLimit());
    const max = i ? Math.min(duration, state.start + rangeLimit()) : state.end - 1;
    slider(handles[i], target, min, max);
    coarse[i].hidden = state.full;
    const markerLeft = i ? boxLeft + boxWidth - coarse[i].offsetWidth : boxLeft;
    coarse[i].style.left = markerLeft + 'px';
    slider(coarse[i], target, min, max);
  }
  for (const chip of $('presets').children) {
    const active = chip.dataset.seconds === 'full' ? state.full : !state.full && Number(chip.dataset.seconds) === length;
    chip.classList.toggle('active', active);
    chip.setAttribute('aria-pressed', active);
  }
  const quality = qualities[Number($('quality').value)];
  const bytes = Math.floor(length * quality.bandwidth / 8);
  const packets = length * ((quality.fps || 60) + 48000 / 1024);
  const parts = Math.max(1, Math.ceil(bytes / maxBytes), Math.ceil(packets / maxPackets));
  const count = parts % 100 >= 11 && parts % 100 <= 14 ? 'частей' :
    parts % 10 === 1 ? 'часть' : parts % 10 >= 2 && parts % 10 <= 4 ? 'части' : 'частей';
  const amount = bytes >= 1024 * mib ? (bytes / (1024 * mib)).toFixed(1) + ' ГиБ' :
    Math.max(1, Math.round(bytes / mib)) + ' МиБ';
  $('size').textContent = quality.bandwidth > 0
    ? '≈ ' + amount + ' · ≈ 1,5 МиБ/с' + (parts > 1 ? ' · ≈ ' + parts + ' ' + count : '')
    : '≈ 1,5 МиБ/с';
  $('submit').disabled = state.pending;
  if (!state.pending && !state.retry) $('submitStatus').textContent = '';
}

function editBoundary(mode, delta, basis, min, max) {
  if (mode === 'start') {
    state.start = clamp(basis.start + delta, Math.max(min, basis.end - rangeLimit()), basis.end - 1);
  } else {
    state.end = clamp(basis.end + delta, basis.start + 1, Math.min(max, basis.start + rangeLimit()));
  }
}

function begin(event, mode, track) {
  if (state.full || state.pending || state.retry || state.gesture || event.button !== 0 || !event.isPrimary) return;
  const rect = track.getBoundingClientRect();
  if (!mode || !rect.width) return;
  if (mode === 'overview' && !viewport.contains(event.target)) {
    moveInterval((event.clientX - rect.left) / rect.width * state.data.duration - (state.end - state.start) / 2);
    adaptView();
    render();
  }
  event.preventDefault();
  track.setPointerCapture(event.pointerId);
  state.gesture = {id: event.pointerId, track, mode, x: event.clientX, start: state.start,
    end: state.end, viewStart: state.viewStart, span: state.span, width: rect.width};
}

function update(event) {
  const g = state.gesture;
  if (!g || event.pointerId !== g.id) return;
  const total = state.data.duration;
  const delta = Math.round((event.clientX - g.x) * (g.mode === 'overview' || g.mode.startsWith('global-') ? total : g.span) / g.width);
  const length = g.end - g.start;
  const viewEnd = g.viewStart + g.span;
  if (g.mode === 'overview') {
    state.start = clamp(g.start + delta, 0, total - length);
    state.end = state.start + length;
    state.viewStart = clamp(g.viewStart + state.start - g.start, 0, total - g.span);
  } else if (g.mode.startsWith('global-')) {
    editBoundary(g.mode.slice(7), delta, g, 0, total);
    adaptView();
  } else if (g.mode === 'move') {
    state.start = clamp(g.start + delta, g.viewStart, viewEnd - length);
    state.end = state.start + length;
  } else {
    editBoundary(g.mode, delta, g, g.viewStart, viewEnd);
  }
  render();
}

function finish(event) {
  // Capture can be transferred from a child or lost while the button is
  // still down. In those cases the window listeners keep the drag alive.
  if (event.type === 'lostpointercapture' && (event.target !== state.gesture?.track || event.buttons)) return;
  if (event.pointerId !== state.gesture?.id) return;
  if (event.type === 'pointerup') update(event);
  state.gesture = null;
  adaptView();
  render();
}

overview.addEventListener('pointerdown', event => begin(event,
  event.target.dataset.mode ? 'global-' + event.target.dataset.mode : 'overview', overview));
detail.addEventListener('pointerdown', event => {
  const mode = event.target.dataset.mode || (event.target === selected ? 'move' : null);
  begin(event, mode, detail);
});
for (const track of [overview, detail]) {
  track.addEventListener('pointermove', update);
  for (const event of ['pointerup', 'pointercancel', 'lostpointercapture']) track.addEventListener(event, finish);
}
for (const name of ['pointermove', 'pointerup', 'pointercancel']) {
  window.addEventListener(name, event => {
    const track = state.gesture?.track;
    if (!track || track.contains(event.target)) return;
    if (event.type === 'pointermove' && (event.pointerType !== 'mouse' || event.buttons)) update(event);
    else finish(event);
  });
}
window.addEventListener('blur', () => {
  if (state.gesture) finish({pointerId: state.gesture.id, type: 'pointercancel'});
});

for (const control of [viewport, ...handles, ...coarse]) {
  control.addEventListener('keydown', event => {
    if (state.full || state.gesture || state.pending || state.retry || !['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
    event.preventDefault();
    const overviewStep = Math.ceil(state.data.duration / overview.clientWidth);
    const step = ((control === viewport || coarse.includes(control)) ? overviewStep : event.shiftKey ? 10 : 1) *
      (event.key === 'ArrowLeft' ? -1 : 1);
    if (control === viewport) moveInterval(state.start + step);
    else editBoundary(control.dataset.mode, step, {...state}, 0, state.data.duration);
    adaptView();
    render();
  });
}

function presetLength(chip) {
  return chip.dataset.seconds === 'full' ? state.data.duration : effectiveDuration(Number(chip.dataset.seconds));
}

function addPresetMark(chip) {
  if (presetLength(chip) > rangeLimit()) {
    const mark = document.createElement('small');
    mark.className = 'premium-mark';
    mark.textContent = 'Premium';
    chip.append(mark);
  }
}

function lockInputs(locked) {
  $('quality').disabled = locked;
  for (const chip of $('presets').children) chip.disabled = locked || presetLength(chip) > rangeLimit();
}

function chooseDuration(seconds) {
  if (state.gesture || state.pending || state.retry) return;
  seconds = effectiveDuration(seconds);
  if (seconds > rangeLimit()) return;
  const wasFull = state.full;
  state.start = wasFull ? 0 : Math.min(state.start, state.data.duration - seconds);
  state.end = state.start + seconds;
  adaptView();
  render();
}

function chooseFull() {
  if (!state.data || state.pending || state.retry || state.gesture || state.data.duration > rangeLimit()) return;
  state.start = 0;
  state.end = state.data.duration;
  adaptView();
  render();
}
async function loadStoryboard() {
  const view = new AbortController();
  storyboardView = view;
  const end = () => view.abort();
  storyboardLifetime.signal.addEventListener('abort', end, {once: true});
  try {
    if (!state.data.storyboard) {
      const reply = await request('storyboard', {session: state.data.session}, view.signal);
      if (view.signal.aborted || !reply.storyboard) return;
      state.data.storyboard = reply.storyboard;
    }
    const grid = state.data.storyboard;
    const aspect = grid.width / grid.height;
    const frame = $('frameViewport');
    frame.style.width = Math.min(100, 100 * aspect * 9 / 16) + '%';
    frame.style.height = Math.min(100, 100 * 16 / (9 * aspect)) + '%';
    wantedFrame = null;
    preview();
    await preloadStoryboard(grid, Math.max(0, (state.data.expiresIn - 5) * 1000));
  } catch {
    // The timeline works without the optional preview.
  } finally {
    storyboardLifetime.signal.removeEventListener('abort', end);
  }
}

async function request(path, extra, signal) {
  const controller = new AbortController();
  const abort = () => controller.abort();
  signal?.addEventListener('abort', abort, {once: true});
  const timeout = setTimeout(abort, 29000);
  try {
    const response = await fetch('api/' + path, {method: 'POST', cache: 'no-store',
      headers: {'Content-Type': 'application/json'}, signal: controller.signal,
      body: JSON.stringify({initData: telegram.initData, launch, ...extra})});
    const data = await response.json();
    if (!response.ok) return {error: data.error, canNotify: data.canNotify, ownVideo: data.ownVideo, definitive: response.status < 500 || Boolean(data.error)};
    return data;
  } finally {
    clearTimeout(timeout);
    signal?.removeEventListener('abort', abort);
  }
}

$('cover').addEventListener('error', () => {
  $('cover').dataset.failed = '1';
  render();
});
$('notify').addEventListener('click', async () => {
  $('notify').disabled = true;
  try {
    const result = await request('notify');
    if (result.accepted === true) {
      $('notify').hidden = true;
      $('status').textContent = result.message;
      if (result.subscribed === true) telegram.close();
    } else {
      $('status').textContent = result.error || 'Не удалось сохранить уведомление. Попробуйте ещё раз.';
    }
  } catch {
    $('status').textContent = 'Не удалось сохранить уведомление. Попробуйте ещё раз.';
  } finally {
    $('notify').disabled = false;
  }
});

$('quality').addEventListener('change', render);
$('submit').addEventListener('click', async () => {
  if (state.pending || state.gesture) return;
  const parameters = state.retry || {session: state.data.session, start: state.start, end: state.end,
    quality: Number($('quality').value)};
  state.pending = true;
  lockInputs(true);
  render();
  $('submitStatus').textContent = 'Проверяем параметры…';
  let message;
  try {
    const result = await request('submit', parameters);
    if (result.accepted === true) {
      $('submitStatus').textContent = 'Задача принята. Прогресс появится в чате.';
      telegram.close();
      return;
    }
    if (result.error && result.definitive) {
      state.retry = null;
      message = result.error;
    }
  } catch {
    // A lost HTTP response is not proof that the job was rejected.
  }
  if (!message) {
    state.retry = parameters;
    message = 'Ответ не получен. Нажмите кнопку ещё раз, чтобы проверить принятие задачи.';
  }
  state.pending = false;
  lockInputs(Boolean(state.retry));
  render();
  $('submitStatus').textContent = message;
});

async function init() {
  const loader = $('viewerLoading');
  if (!telegram?.initData || !launch || typeof telegram.close !== 'function') {
    loader.hidden = true;
    $('status').textContent = 'Откройте «Скачать видео» из карточки VOD в актуальной версии Telegram.';
    return;
  }
  telegram.ready?.();
  telegram.expand?.();
  if (telegram.isVersionAtLeast?.('7.7')) telegram.disableVerticalSwipes?.();
  for (const [method, version, color] of [
    ['setHeaderColor', '6.9', '#18181b'],
    ['setBackgroundColor', '6.1', '#0e0e10'],
    ['setBottomBarColor', '7.10', '#0e0e10'],
  ]) {
    if (telegram.isVersionAtLeast?.(version)) telegram[method]?.(color);
  }
  try {
    const opening = Array.from(crypto.getRandomValues(new Uint8Array(16)),
      byte => byte.toString(16).padStart(2, '0')).join('');
    const data = await request('data', {opening});
    if (data.error) {
      $('status').textContent = data.error;
      if (data.canNotify) $('notify').hidden = false;
      if (data.ownVideo && typeof telegram.close === 'function') {
        $('closeVideo').hidden = false;
        $('closeVideo').addEventListener('click', () => telegram.close());
      }
      return;
    }
    state.data = data;
    state.end = rangeLimit();
    if (data.live) $('presets').classList.add('live');
    $('total').textContent = clock(data.duration);
    for (const quality of data.qualities) $('quality').add(new Option(quality.label, quality.id));
    for (const seconds of [120, 300]) {
      const chip = document.createElement('button');
      chip.className = 'chip';
      chip.dataset.seconds = seconds;
      chip.textContent = seconds / 60 + ' мин';
      chip.addEventListener('click', () => chooseDuration(seconds));
      addPresetMark(chip);
      $('presets').append(chip);
    }
    const full = document.createElement('button');
    full.className = 'chip';
    full.dataset.seconds = 'full';
    full.textContent = fullPresetLabel(data.live);
    full.addEventListener('click', chooseFull);
    addPresetMark(full);
    $('presets').append(full);
    lockInputs(false);
    $('status').hidden = true;
    $('controls').hidden = false;
    adaptView();
    render();
    window.addEventListener('resize', render);
  } catch {
    $('status').textContent = 'Не удалось загрузить данные. Откройте приложение снова из карточки VOD.';
  } finally {
    loader.hidden = true;
  }
}

init();
