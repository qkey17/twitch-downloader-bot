'use strict';

const $ = id => document.getElementById(id);
const telegram = window.Telegram?.WebApp;
const launch = new URLSearchParams(location.search).get('vod');
const state = {data: null, start: 0, end: 0, viewStart: 0, span: 0, gesture: null, pending: false, retry: null};
const clamp = (value, min, max) => Math.max(min, Math.min(max, value));
const clock = seconds => [Math.floor(seconds / 3600), Math.floor(seconds % 3600 / 60), seconds % 60]
  .map(part => String(part).padStart(2, '0')).join(':');
const mib = 1024 ** 2;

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
  return clamp(Math.round(time / grid.interval), 0, grid.count - 1);
}

// Only the latest position matters. One atlas load at a time and a small LRU.
const atlasCache = new Map();
let wantedFrame, previewTimer, loadingAtlas = false;

function preview() {
  const grid = state.data.storyboard;
  if (!grid) return;
  const frame = frameIndex(state.start, grid);
  if (frame === wantedFrame) return;
  wantedFrame = frame;
  clearTimeout(previewTimer);
  previewTimer = setTimeout(showFrame, 140);
}

function showFrame() {
  if (loadingAtlas) return;
  const grid = state.data.storyboard;
  const capacity = grid.cols * grid.rows;
  const atlas = Math.floor(wantedFrame / capacity);
  if (atlasCache.has(atlas)) {
    const image = atlasCache.get(atlas);
    atlasCache.delete(atlas);
    atlasCache.set(atlas, image);
    $('preview').querySelector('img')?.remove();
    $('previewStatus').hidden = Boolean(image);
    const cell = wantedFrame % capacity;
    if (!image || (Math.floor(cell / grid.cols) + 1) * grid.height > image.naturalHeight) {
      $('previewStatus').hidden = false;
      return;
    }
    image.style.width = grid.cols * 100 + '%';
    image.style.height = image.naturalHeight / grid.height * 100 + '%';
    image.style.left = -(cell % grid.cols) * 100 + '%';
    image.style.top = -Math.floor(cell / grid.cols) * 100 + '%';
    $('preview').append(image);
    return;
  }
  loadingAtlas = true;
  const image = new Image();
  image.alt = '';
  image.referrerPolicy = 'no-referrer';
  const timeout = setTimeout(() => finish(false), 5000);
  function finish(ok) {
    clearTimeout(timeout);
    image.onload = image.onerror = null;
    if (!ok) image.removeAttribute('src');
    atlasCache.set(atlas, ok ? image : null);
    if (atlasCache.size > 4) atlasCache.delete(atlasCache.keys().next().value);
    loadingAtlas = false;
    clearTimeout(previewTimer);
    previewTimer = setTimeout(showFrame, 140);
  }
  image.onload = () => finish(image.naturalWidth === grid.width * grid.cols &&
    image.naturalHeight >= grid.height && image.naturalHeight <= grid.height * grid.rows);
  image.onerror = () => finish(false);
  image.src = grid.images[atlas];
}

const overview = $('overview');
const detail = $('detail');
const viewport = $('viewport');
const selected = $('selection');
const handles = selected.querySelectorAll('.handle');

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
  preview();
  const {duration, maxDuration, maxBytes, qualities} = state.data;
  const length = state.end - state.start;
  $('duration').textContent = clock(length);
  const overviewWidth = overview.clientWidth;
  const boxWidth = clamp(state.span / duration * overviewWidth, 14, overviewWidth);
  viewport.style.width = boxWidth + 'px';
  viewport.style.left = clamp((state.viewStart + state.span / 2) / duration *
    overviewWidth - boxWidth / 2, 0, overviewWidth - boxWidth) + 'px';
  slider(viewport, state.start, 0, duration - length);
  const width = detail.clientWidth;
  const left = (state.start - state.viewStart) / state.span * width;
  const right = (state.end - state.viewStart) / state.span * width;
  selected.style.left = left + 'px';
  selected.style.width = Math.max(1, right - left) + 'px';
  selected.classList.toggle('narrow', right - left < 30);
  labelPosition($('startTime'), state.start, left, width);
  labelPosition($('endTime'), state.end, right, width, right - left < 76);
  slider(handles[0], state.start, Math.max(0, state.end - maxDuration), state.end - 1);
  slider(handles[1], state.end, state.start + 1, Math.min(duration, state.start + maxDuration));
  for (const chip of $('presets').children) {
    const active = Number(chip.dataset.seconds) === length;
    chip.classList.toggle('active', active);
    chip.setAttribute('aria-pressed', active);
  }
  const quality = qualities[Number($('quality').value)];
  const bytes = Math.floor(length * quality.bandwidth / 8);
  $('size').textContent = '≈ ' + Math.max(1, Math.round(bytes / mib)) + ' МиБ';
  $('submit').disabled = state.pending || (!state.retry && bytes > maxBytes);
  if (!state.pending && !state.retry) {
    $('submitStatus').textContent = bytes > maxBytes ? 'Уменьшите длительность или качество. Максимум — 500 МиБ.' : '';
  }
}

function editBoundary(mode, delta, basis, min, max) {
  if (mode === 'start') {
    state.start = clamp(basis.start + delta, Math.max(min, basis.end - state.data.maxDuration), basis.end - 1);
  } else {
    state.end = clamp(basis.end + delta, basis.start + 1, Math.min(max, basis.start + state.data.maxDuration));
  }
}

function begin(event, mode, track) {
  if (state.pending || state.retry || state.gesture || event.button !== 0 || !event.isPrimary) return;
  const rect = track.getBoundingClientRect();
  if (!mode || !rect.width) return;
  if (mode === 'overview' && !viewport.contains(event.target)) {
    moveInterval((event.clientX - rect.left) / rect.width * state.data.duration - (state.end - state.start) / 2);
    adaptView();
    render();
  }
  event.preventDefault();
  track.setPointerCapture(event.pointerId);
  state.gesture = {id: event.pointerId, mode, x: event.clientX, start: state.start,
    end: state.end, viewStart: state.viewStart, span: state.span, width: rect.width};
}

function update(event) {
  const g = state.gesture;
  if (!g || event.pointerId !== g.id) return;
  const total = state.data.duration;
  const delta = Math.round((event.clientX - g.x) * (g.mode === 'overview' ? total : g.span) / g.width);
  const length = g.end - g.start;
  const viewEnd = g.viewStart + g.span;
  if (g.mode === 'overview') {
    state.start = clamp(g.start + delta, 0, total - length);
    state.end = state.start + length;
    state.viewStart = clamp(g.viewStart + state.start - g.start, 0, total - g.span);
  } else if (g.mode === 'move') {
    state.start = clamp(g.start + delta, g.viewStart, viewEnd - length);
    state.end = state.start + length;
  } else {
    editBoundary(g.mode, delta, g, g.viewStart, viewEnd);
  }
  render();
}

function finish(event) {
  if (event.pointerId !== state.gesture?.id) return;
  if (event.type === 'pointerup') update(event);
  state.gesture = null;
  adaptView();
  render();
}

overview.addEventListener('pointerdown', event => begin(event, 'overview', overview));
detail.addEventListener('pointerdown', event => {
  const mode = event.target.dataset.mode || (event.target === selected ? 'move' : null);
  begin(event, mode, detail);
});
for (const track of [overview, detail]) {
  track.addEventListener('pointermove', update);
  for (const event of ['pointerup', 'pointercancel', 'lostpointercapture']) track.addEventListener(event, finish);
}

for (const control of [viewport, ...handles]) {
  control.addEventListener('keydown', event => {
    if (state.gesture || state.pending || state.retry || !['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
    event.preventDefault();
    const overviewStep = Math.ceil(state.data.duration / overview.clientWidth);
    const step = (control === viewport ? overviewStep : event.shiftKey ? 10 : 1) *
      (event.key === 'ArrowLeft' ? -1 : 1);
    if (control === viewport) moveInterval(state.start + step);
    else editBoundary(control.dataset.mode, step, {...state}, 0, state.data.duration);
    adaptView();
    render();
  });
}

function lockInputs(locked) {
  $('quality').disabled = locked;
  for (const chip of $('presets').children) chip.disabled = locked || Number(chip.dataset.seconds) > state.data.duration;
}

function chooseDuration(seconds) {
  if (state.gesture || state.pending || state.retry || seconds > state.data.duration) return;
  state.start = Math.min(state.start, state.data.duration - seconds);
  state.end = state.start + seconds;
  adaptView();
  render();
}

async function request(path, extra) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 29000);
  try {
    const response = await fetch('api/' + path, {method: 'POST', cache: 'no-store',
      headers: {'Content-Type': 'application/json'}, signal: controller.signal,
      body: JSON.stringify({initData: telegram.initData, launch, ...extra})});
    const data = await response.json();
    if (!response.ok) return {error: data.error, definitive: response.status < 500 || Boolean(data.error)};
    return data;
  } finally {
    clearTimeout(timeout);
  }
}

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
  if (!telegram?.initData || !launch || typeof telegram.close !== 'function') {
    $('status').textContent = 'Откройте «Скачать фрагмент» из карточки VOD в актуальной версии Telegram.';
    return;
  }
  telegram.ready?.();
  telegram.expand?.();
  for (const [method, version, color] of [
    ['setHeaderColor', '6.9', '#18181b'],
    ['setBackgroundColor', '6.1', '#0e0e10'],
    ['setBottomBarColor', '7.10', '#0e0e10'],
  ]) {
    if (telegram.isVersionAtLeast?.(version)) telegram[method]?.(color);
  }
  try {
    const data = await request('data');
    if (data.error) {
      $('status').textContent = data.error;
      return;
    }
    state.data = data;
    state.end = Math.min(300, data.duration);
    $('total').textContent = clock(data.duration);
    if (data.storyboard) $('preview').style.aspectRatio = data.storyboard.width + '/' + data.storyboard.height;
    for (const quality of data.qualities) $('quality').add(new Option(quality.label, quality.id));
    for (const seconds of [30, 60, 180, 300, 600]) {
      const chip = document.createElement('button');
      chip.className = 'chip';
      chip.dataset.seconds = seconds;
      chip.textContent = seconds === 30 ? '30 с' : seconds / 60 + ' мин';
      chip.addEventListener('click', () => chooseDuration(seconds));
      $('presets').append(chip);
    }
    lockInputs(false);
    $('status').hidden = true;
    $('controls').hidden = false;
    adaptView();
    render();
    window.addEventListener('resize', render);
  } catch {
    $('status').textContent = 'Не удалось загрузить данные. Откройте приложение снова из карточки VOD.';
  }
}

init();
