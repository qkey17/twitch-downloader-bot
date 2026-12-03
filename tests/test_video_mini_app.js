const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../src/mini_app/app.js'), 'utf8');

function setup(width = 320, storyboard = null) {
  const elements = new Map();
  const pending = new Map();
  const images = [];
  let counter = 0;
  function element(id) {
    if (!elements.has(id)) elements.set(id, {
      children: [], dataset: {}, style: {}, value: '0', clientWidth: width, offsetWidth: 54,
      classList: {toggle() {}}, setAttribute() {},
      addEventListener(name, callback) { this[name] = callback; },
      getBoundingClientRect() { return {left: 0, width}; },
      append(child) { this.children.push(child); },
      querySelector() { return this.children.find(child => images.includes(child)); },
      setPointerCapture() {}, contains(child) { return this === child; },
    });
    return elements.get(id);
  }
  class Photo {
    constructor() { this.style = {}; images.push(this); }
    remove() { element('preview').children = element('preview').children.filter(child => child !== this); }
    removeAttribute() {}
  }
  const handles = ['start', 'end'].map(mode => Object.assign(element(mode), {dataset: {mode}}));
  element('selection').querySelectorAll = () => handles;
  const context = vm.createContext({
    window: {}, location: {search: ''}, URLSearchParams, Image: Photo,
    document: {getElementById: element},
    setTimeout(fn) { pending.set(++counter, fn); return counter; },
    clearTimeout(id) { pending.delete(id); },
  });
  const run = code => vm.runInContext(code, context);
  run(source);
  context.fixture = {duration: 36000, maxDuration: 600, maxBytes: 500 * 1024 ** 2,
    qualities: [{bandwidth: 8_000_000}, {bandwidth: 4_000_000}], storyboard};
  run('state.data = fixture; state.end = 300; adaptView(); render()');
  function event(track, type, time, target = track, pointerType = 'mouse') {
    element(track)[type]({type, clientX: time, pointerId: 1, pointerType, isPrimary: true,
      button: 0, target: element(target), preventDefault() {}});
  }
  function timer() {
    const [id, fn] = [...pending].at(-1);
    pending.delete(id);
    fn();
  }
  return {run, event, element, images, timer};
}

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

test('boundary and selection gestures use a frozen scale, end cleanly on cancellation', () => {
  const {run, event, element} = setup(320);
  event('detail', 'pointerdown', 50, 'start');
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
  run('state.end = state.start + 600; adaptView(); render()');
  assert.equal(element('submit').disabled, true);
  element('quality').value = '1';
  element('quality').change();
  assert.equal(element('submit').disabled, false);
});

test('nearest storyboard frame, bounded in-flight requests, broken atlas fallback', () => {
  const grid = {width: 80, height: 45, cols: 2, rows: 2, interval: 10, count: 8,
    images: ['https://cdn.cloudfront.net/a.jpg', 'https://cdn.cloudfront.net/b.jpg']};
  const {run, element, timer, images} = setup(390, grid);
  assert.equal(run('frameIndex(16, fixture.storyboard)'), 2);
  assert.equal(run('frameIndex(100, fixture.storyboard)'), 7);
  timer();
  run('state.start = 57; preview()');
  timer();
  assert.equal(images.length, 1);
  images[0].onerror();
  timer();
  assert.equal(images.length, 2);
  images[1].onerror();
  timer();
  assert.equal(element('previewStatus').hidden, false);
  run('state.start = 70; preview()');
  timer();
  assert.equal(images.length, 2);
});
