const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../src/mini_app/app.js'), 'utf8');

function setup(width = 320, storyboard = null, telegram = null) {
  const elements = new Map();
  const pending = new Map();
  const images = [];
  const frames = [];
  let counter = 0;
  function element(id) {
    if (!elements.has(id)) elements.set(id, {
      children: [], dataset: {}, style: {}, value: '0', clientWidth: width, offsetWidth: 54,
      classList: {toggle() {}}, setAttribute() {}, getAttribute(name) { return this[name]; },
      addEventListener(name, callback) { this[name] = callback; },
      getBoundingClientRect() { return {left: 0, width}; },
      append(child) { this.children.push(child); },
      querySelector() { return this.children.find(child => images.includes(child)); },
      setPointerCapture() {}, contains(child) { return this === child; },
    });
    return elements.get(id);
  }
  element('preview').querySelector = () => element('frameViewport').querySelector();
  class Photo {
    constructor() { this.style = {}; images.push(this); }
    remove() { element('frameViewport').children = element('frameViewport').children.filter(child => child !== this); }
    removeAttribute() {}
  }
  const handles = ['start', 'end'].map(mode => Object.assign(element(mode), {dataset: {mode}}));
  element('selection').querySelectorAll = () => handles;
  const context = vm.createContext({
    window: {addEventListener() {}, Telegram: {WebApp: telegram}}, AbortController, requestAnimationFrame(fn) { frames.push(fn); return frames.length; }, location: {search: ''}, URLSearchParams, Image: Photo,
    document: {getElementById: element},
    setTimeout(fn) { pending.set(++counter, fn); return counter; },
    clearTimeout(id) { pending.delete(id); },
  });
  if (telegram) context.location.search = '?vod=fixture';
  const run = code => vm.runInContext(code, context);
  run(source);
  context.fixture = {duration: 36000, maxPackets: 200000, maxBytes: 1968 * 1024 ** 2,
    qualities: [{bandwidth: 8_000_000}, {bandwidth: 4_000_000}], storyboard};
  run('state.data = fixture; state.full = false; state.end = 300; adaptView(); render()');
  function event(track, type, time, target = track, pointerType = 'mouse') {
    element(track)[type]({type, clientX: time, pointerId: 1, pointerType, isPrimary: true,
      button: 0, target: element(target), currentTarget: element(track), preventDefault() {}});
  }
  return {run, event, element, images, paint: () => frames.shift()?.()};
}

test('own video offers an explicit return to chat', async () => {
  let closes = 0;
  const {run, element} = setup(320, null, {close() { closes++; }});
  await run("telegram.initData = 'fixture'; globalThis.crypto = {getRandomValues: a => a}; request = async () => ({error:'Мой VOD',ownVideo:true}); init()");
  assert.equal(element('status').textContent, 'Мой VOD');
  assert.equal(element('closeVideo').hidden, false);
  assert.equal(closes, 0);
  element('closeVideo').click();
  assert.equal(closes, 1);
});

test('successful wait subscription closes Mini App; errors and already-open slot stay visible', async () => {
  let closes = 0;
  const {run, element} = setup(320, null, {close() { closes++; }});
  element('notify').hidden = false;
  run("request = async () => ({error: 'Сбой подписки'})");
  await element('notify').click();
  assert.equal(closes, 0);
  assert.equal(element('notify').hidden, false);
  assert.equal(element('notify').disabled, false);
  assert.equal(element('status').textContent, 'Сбой подписки');
  run("request = async () => { throw new Error('network'); }");
  await element('notify').click();
  assert.equal(closes, 0);
  assert.match(element('status').textContent, /Не удалось сохранить уведомление/);
  run("request = async () => ({accepted: true, subscribed: false, message: 'Слот свободен'})");
  await element('notify').click();
  assert.equal(closes, 0);
  assert.equal(element('status').textContent, 'Слот свободен');
  element('notify').hidden = false;
  run("request = async () => ({accepted: true, subscribed: true, message: 'Подписка сохранена'})");
  await element('notify').click();
  assert.equal(closes, 1);
  assert.equal(element('notify').hidden, true);
});

test('continuous overview drag, tap and both VOD endpoints', () => {
  const {run, event} = setup(360);
  event('overview', 'pointerdown', 3, 'viewport');
  event('overview', 'pointermove', 153);
  assert.equal(run('state.start'), 15000);
  assert.equal(run('state.end - state.start'), 300);
  event('overview', 'pointerup', 153);
  run('chooseDuration(30)');
  assert.equal(run('state.start'), 15000);
  assert.equal(run('state.end'), 15030);
  run('chooseDuration(300)');
  event('overview', 'pointerdown', 360, 'overview', 'touch');
  event('overview', 'pointerup', 360);
  assert.equal(run('state.end'), 36000);
  run('chooseDuration(600)');
  assert.equal(run('state.start'), 35400);
  event('overview', 'pointerdown', 0);
  event('overview', 'pointerup', 0);
  assert.equal(run('state.start'), 0);
});

test('LIVE whole-available preset honors the same Premium bound', () => {
  const {run} = setup(320);
  assert.equal(run("fullPresetLabel(true)"), 'Весь доступный VOD');
  assert.equal(run("fullPresetLabel(false)"), 'Весь VOD');
  run('state.data = {...fixture, live: true, duration: 600, maxDuration: 300}; chooseFull()');
  assert.equal(run('state.end'), 300);
  run('state.data.maxDuration = 600; chooseFull()');
  assert.equal(run('state.end'), 600);
});

test('boundary and selection gestures use a frozen scale, end cleanly on cancellation', () => {
  const {run, event, element} = setup(320);
  event('detail', 'pointerdown', 50, 'start');
  event('detail', 'lostpointercapture', 50, 'start', 'touch');
  assert.equal(run('state.gesture.mode'), 'start');
  event('detail', 'pointermove', 80);
  assert.equal(run('state.span'), 750);
  assert.equal(run('state.start'), 70);
  event('detail', 'pointerup', 80);
  assert.equal(run('state.span'), 575);
  event('detail', 'pointerdown', 80, 'end');
  event('detail', 'pointermove', 150);
  event('detail', 'pointercancel', 150);
  assert.equal(run('state.gesture'), null);
  const duration = run('state.end - state.start');
  event('detail', 'pointerdown', 100, 'selection');
  event('detail', 'pointermove', 110);
  event('detail', 'lostpointercapture', 110);
  assert.equal(run('state.gesture'), null);
  assert.equal(run('state.end - state.start'), duration);
  run('state.end = state.start + 6000; adaptView(); render()');
  const size = element('size').textContent;
  assert.equal(element('submit').disabled, false);
  assert.equal(element('qualityPanel').hidden, false);
  element('quality').value = '1';
  element('quality').change();
  assert.notEqual(element('size').textContent, size);
  assert.equal(element('submit').disabled, false);
});

test('shows estimated size and speed, and adds a part count for multiple files', () => {
  const {run, element} = setup();
  assert.equal(element('size').textContent, '≈ 286 МиБ · ≈ 1,5 МиБ/с');
  run('chooseDuration(36000)');
  assert.match(element('size').textContent, /^≈ .+ ГиБ · ≈ 1,5 МиБ\/с · ≈ [2-9][0-9]* част[^·]*$/);
  run('chooseDuration(30)');
  assert.equal(element('size').textContent, '≈ 29 МиБ · ≈ 1,5 МиБ/с');
});

test('single track without bitrate or sprites keeps only speed and selection', () => {
  const {run, element} = setup();
  run("state.data = {...state.data, canStoryboard: false, qualities: [{id: 0, bandwidth: 0, fps: 0}]}; render()");
  assert.equal(element('size').textContent, '≈ 1,5 МиБ/с');
  assert.equal(element('qualityPanel').hidden, true);
  assert.equal(element('preview').hidden, true);
  assert.doesNotMatch(source, /recordingLabel|vodvod/i);
  run('chooseDuration(120)');
  assert.equal(run('state.end - state.start'), 120);
  assert.equal(element('submit').disabled, false);
  run('chooseFull()');
  assert.equal(element('preview').hidden, true);
  run('chooseDuration(120)');
  assert.equal(element('preview').hidden, true);
});

test('Twitch keeps a fixed preview slot while waiting, on failure and after a late atlas', async () => {
  const {run, element, images, paint} = setup();
  run('request = () => new Promise(resolve => { state.reply = resolve; })');
  const first = run('loadStoryboard()');
  assert.equal(element('preview').hidden, false);
  assert.equal(element('previewStatus').hidden, false);
  run('state.reply({storyboard: null})');
  await first;
  assert.equal(element('preview').hidden, false);
  const retry = run('loadStoryboard()');
  run("state.reply({storyboard: {width: 80, height: 60, cols: 1, rows: 1, interval: 10, count: 1, images: ['fixture']}})");
  await Promise.resolve();
  assert.equal(element('preview').hidden, false);
  assert.ok(Math.abs(parseFloat(element('frameViewport').style.width) - 75) < 0.001);
  assert.deepEqual(element('preview').style, {});
  images[0].onerror();
  await retry;
  paint();
  assert.equal(element('preview').hidden, false);
  assert.equal(element('previewStatus').hidden, false);
});

test('preloads every atlas with three workers, chooses past frames, and never paints an outdated load', async () => {
  const grid = {width: 80, height: 45, cols: 2, rows: 2, interval: 10, count: 24,
    images: Array.from({length: 6}, (_, i) => 'https://cdn.cloudfront.net/' + i + '.jpg')};
  const {run, element, images, paint, event} = setup(360, grid);
  const preload = run('preloadStoryboard(fixture.storyboard)');
  const loaded = image => {
    image.naturalWidth = 160;
    image.naturalHeight = 90;
    image.onload();
  };
  assert.equal(images.length, 3);
  for (let i = 0; i < 6; i++) {
    if (i === 2) images[i].onerror();
    else loaded(images[i]);
    await Promise.resolve();
  }
  await preload;
  assert.equal(images.length, 6);
  assert.equal(run('atlasCache.size'), 0);
  assert.equal(run('frameIndex(0, fixture.storyboard)'), 0);
  assert.equal(run('frameIndex(19, fixture.storyboard)'), 1);
  assert.equal(run('frameIndex(40, fixture.storyboard)'), 4);
  assert.equal(run('frameIndex(36000, fixture.storyboard)'), 23);
  assert.equal(run('availableFrame(11, fixture.storyboard)'), 7);

  paint();
  assert.equal(images.length, 7);
  // Cross atlas boundaries while the first atlas is still coming back.
  event('detail', 'pointerdown', 0, 'start');
  event('detail', 'pointermove', 48);
  paint();
  assert.equal(images.length, 7);
  loaded(images[6]);
  await Promise.resolve();
  paint();
  assert.equal(element('preview').querySelector(), undefined);
  assert.equal(images.length, 8);
  loaded(images[7]);
  await Promise.resolve();
  paint();
  assert.equal(element('preview').hidden, false);
  assert.equal(run('paintedFrame'), 7); // Atlas 2 failed; its predecessor ends at 70s.
  event('detail', 'pointermove', 0);
  paint();
  assert.equal(run('paintedFrame'), 0);
  assert.equal(images.length, 8);
  event('detail', 'pointerup', 0);

  for (const start of [120, 160, 200]) {
    run('state.start = ' + start + '; preview()');
    paint();
    loaded(images.at(-1));
    await Promise.resolve();
    paint();
  }
  assert.equal(run('atlasCache.size'), 3);
});

test('all atlas failures and page close leave no decoded images or stalled controls', async () => {
  const grid = {width: 80, height: 45, cols: 2, rows: 2, interval: 10, count: 4, images: ['a.jpg']};
  const {run, element, images, paint} = setup(320, grid);
  const loading = run('preloadStoryboard(fixture.storyboard)');
  images[0].onerror();
  await loading;
  paint();
  assert.equal(element('preview').querySelector(), undefined);
  assert.equal(element('submit').disabled, false);
  const pending = run('preloadStoryboard(fixture.storyboard)');
  run('storyboardLifetime.abort()');
  await pending;
  assert.equal(images.at(-1).onload, null);
});

test('whole VOD stays fixed, a preset starts at zero, coarse edges expand beyond ten minutes', () => {
  const {run, event, element} = setup(360);
  run('chooseFull()');
  assert.equal(run('state.end'), 36000);
  assert.equal(element('cover').hidden, true);
  assert.equal(element('preview').hidden, false);
  assert.equal(element('previewStatus').hidden, true);
  event('overview', 'pointerdown', 10, 'viewport');
  event('overview', 'pointermove', 90);
  assert.equal(run('state.start'), 0);
  run('chooseDuration(300)');
  assert.equal(run('state.start'), 0);
  assert.equal(run('state.end'), 300);
  element('coarseEnd').dataset.mode = 'end';
  event('overview', 'pointerdown', 20, 'coarseEnd');
  event('overview', 'pointerup', 140);
  assert.equal(run('state.end'), 12300);
  assert.match(element('size').textContent, /част/);
  run('chooseFull()');
  assert.equal(run('state.end'), 36000);
});

test('presets, full selection and manual multi-hour bounds stay consistent', () => {
  const {run, element} = setup(360);
  const presets = element('presets');
  for (const seconds of [120, 300]) {
    presets.children.push({dataset: {seconds: String(seconds)}, classList: {toggle(name, value) { this.active = value; }}, setAttribute(name, value) { this[name] = value; }});
  }
  presets.children.push({dataset: {seconds: 'full'}, classList: {toggle(name, value) { this.active = value; }}, setAttribute(name, value) { this[name] = value; }});
  run('chooseFull()');
  assert.equal(presets.children[2]['aria-pressed'], true);
  assert.equal(element('detail').hidden, true);
  for (const [index, seconds] of [120, 300].entries()) {
    run('chooseDuration(' + seconds + ')');
    assert.equal(run('state.end - state.start'), seconds);
    assert.equal(presets.children[index]['aria-pressed'], true);
  }
  run('state.start = 1000; state.end = 8200; adaptView(); render()');
  assert.equal(run('state.full'), false);
  assert.ok(presets.children.every(chip => !chip['aria-pressed']));
  assert.match(element('size').textContent, /част/);
  run('chooseDuration(120)');
  assert.equal(run('state.start'), 1000);
  run('chooseFull()');
  assert.equal(run('state.start'), 0);
  assert.equal(run('state.end'), 36000);
  assert.equal(presets.children[2]['aria-pressed'], true);
});

test('short ranges leave a draggable center between the two overview handles', () => {
  const {run, element} = setup(320);
  const start = element('coarseStart');
  const end = element('coarseEnd');
  start.offsetWidth = end.offsetWidth = 28;
  const viewport = element('viewport');
  for (const from of [0, 15000, 35970]) {
    run('state.start = ' + from + '; state.end = state.start + 30; adaptView(); render()');
    const left = parseFloat(start.style.left);
    const right = parseFloat(end.style.left) + end.offsetWidth;
    assert.equal(left, parseFloat(viewport.style.left));
    assert.equal(right - left, parseFloat(viewport.style.width));
    assert.ok(right - left - start.offsetWidth - end.offsetWidth >= 28);
    assert.ok(left >= 0 && right <= 320);
  }
});

test('caps both handles at 300 seconds and clips oversized presets on short VODs', () => {
  const {run, element} = setup();
  run('fixture.maxDuration = 300; chooseDuration(600)');
  assert.equal(run('state.end - state.start'), 300);
  run('moveInterval(35000); editBoundary("end", 8000, {...state}, 0, 36000)');
  assert.equal(run('state.end - state.start'), 300);
  run('editBoundary("start", -8000, {...state}, 0, 36000); chooseFull()');
  assert.equal(run('state.end - state.start'), 300);
  for (const duration of [17, 300, 301]) {
    run('fixture.duration = ' + duration + '; fixture.maxDuration = Math.min(300, fixture.duration); state.start = 0; state.end = 1; chooseDuration(600)');
    assert.equal(run('state.end - state.start'), duration <= 300 ? duration : 1);
  }
});

test('presets above VOD length are enabled when the clipped result is allowed', () => {
  const {run, element} = setup();
  const controls = ['30', '300', '600', 'full'].map(seconds => ({dataset:{seconds}}));
  element('presets').children = controls;
  run('fixture.duration = 17; fixture.maxDuration = 17; lockInputs(false)');
  assert.deepEqual(controls.map(chip => chip.disabled), [false,false,false,false]);
  run('fixture.duration = 301; fixture.maxDuration = 300; lockInputs(false)');
  assert.deepEqual(controls.map(chip => chip.disabled), [false,false,true,true]);
});


test('full VOD uses its cover independently from fragment frames', () => {
  const {run, element} = setup();
  run("fixture.cover = 'https://static-cdn.jtvnw.net/cf_vods/sample.jpg'; chooseFull()");
  assert.equal(element('cover').hidden, false);
  assert.match(element('cover').src, /sample.jpg/);
  run('chooseDuration(120)');
  assert.equal(element('cover').hidden, true);
  assert.equal(element('preview').hidden, false);
  assert.equal(element('previewStatus').hidden, false);
  run('chooseFull()');
  assert.equal(element('cover').hidden, false);
  element('cover').error();
  assert.equal(element('cover').hidden, true);
});
