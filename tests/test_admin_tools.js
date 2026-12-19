const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname,'../src/mini_app/admin_tools.js'),'utf8');

test('resource data update only while visible and stop after expiry', async () => {
    const events = {}, nodes = new Map(), timers = new Map();
    let count = 0, timerId = 0, fail = false, video = null, hold = null;
    let now = 0;
    let monotonic = 0;
    function element() {
        return {style:{}, children:[], append(...children) {this.children.push(...children);},
            replaceChildren(...children) {this.children = children;}, setAttribute() {}, addEventListener() {}};
    }
    const document = {hidden:true, createElement:element,
        getElementById(id) { if (!nodes.has(id)) nodes.set(id,element()); return nodes.get(id); },
        addEventListener(name, fn) {events[name] = fn;}};
    vm.runInNewContext(source, {
        location:{pathname:'/admin/resources',search:'?launch=fixture'}, document,
        window:{Telegram:{WebApp:{initData:'signed',ready(){},expand(){}}},addEventListener(){}},
        URLSearchParams, AbortController, performance:{now:()=>monotonic},
        Date: class extends Date { constructor() { super(now); } },
        setTimeout(fn,ms) {assert.ok(ms === 0 || ms === 2000); timers.set(++timerId,fn); return timerId;},
        clearTimeout(id) {timers.delete(id);},
        async fetch(_, request) {
            count++;
            assert.equal(request.cache, 'no-store');
            if (hold) await hold;
            assert.equal(JSON.parse(request.body).action,'metrics');
            monotonic += 50;
            return {ok:!fail, status:fail ? 403 : 200,
                headers:{get:()=>fail ? null : 'resources;dur=7.5'}, json:async () => fail ? {error:'expired'} :
                {disk:null,memory:null,video,disk_warning:0,disk_target:0,
                    video_memory:{processing:180,sending:220,overlap:300,speculation:350}}};
        }
    });
    const drain=() => new Promise(ok=>setImmediate(ok));
    assert.equal(count,0);
    document.hidden=false;
    events.visibilitychange();
    await drain();
    assert.equal(count,1);
    const updated = nodes.get('resource-updated');
    const firstUpdate = updated.textContent;
    assert.match(firstUpdate, /^Обновлено в \d{2}:\d{2}:00$/);
    assert.equal(timers.size,1);
    assert.ok(nodes.get('tool-content').children[0].children.some(child=>child.textContent==='Данные недоступны'));
    video = [
        {kind:'shared',available:23 * 1024 ** 3,minimum:19 * 1024 ** 3},
        {kind:'api',available:3 * 1024 ** 3,minimum:4 * 1024 ** 3}
    ];
    const [timer, tick] = timers.entries().next().value;
    timers.delete(timer);
    let release;
    hold = new Promise(resolve => { release = resolve; });
    monotonic = 2300;
    tick();
    events.visibilitychange();
    assert.equal(count,2);
    assert.equal(timers.size,0);
    assert.equal(updated.textContent,firstUpdate);
    now = 2000;
    release();
    hold = null;
    await drain();
    assert.match(updated.textContent, /^Обновлено в \d{2}:\d{2}:02$/);
    const lastUpdate = updated.textContent;
    const diagnostics = nodes.get('resource-samples').children;
    assert.equal(diagnostics.length,2);
    assert.match(diagnostics[1].textContent, /HTTP 200 · таймер: 250 · HTTP до заголовков: 50 · API: 7.5/);
    const labels = nodes.get('tool-content').children[2].children.map(child => child.textContent);
    assert.ok(labels.includes('Общий диск · свободно 23 ГиБ · базовый минимум 19 ГиБ'));
    assert.ok(labels.includes('Local Bot API · свободно 3 ГиБ · базовый минимум 4 ГиБ · ниже минимума'));
    assert.ok(labels.includes('При запуске бот учитывает текущие резервы.'));

    document.hidden=true;
    events.visibilitychange();
    assert.equal(timers.size,0);
    assert.equal(count,2);
    fail=true;
    now = 4000;
    document.hidden=false;
    events.visibilitychange();
    await drain();
    assert.equal(count,3);
    assert.equal(updated.textContent,lastUpdate);
    assert.match(nodes.get('resource-samples').children.at(-1).textContent, /HTTP 403/);
    assert.equal(timers.size,0);
    assert.match(nodes.get('tool-status').textContent,/Сеанс завершён/);
});
