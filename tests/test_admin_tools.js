const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname,'../src/mini_app/admin_tools.js'),'utf8');

test('resource data update only while visible and stop after expiry', async () => {
    const events = {}, nodes = new Map(), timers = new Map();
    let count = 0, timerId = 0, fail = false;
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
        URLSearchParams, AbortController,
        setTimeout(fn,ms) {assert.ok(ms === 0 || ms === 15000); timers.set(++timerId,fn); return timerId;},
        clearTimeout(id) {timers.delete(id);},
        async fetch(_, request) {
            count++;
            assert.equal(JSON.parse(request.body).action,'metrics');
            return {ok:!fail, json:async () => fail ? {error:'expired'} :
                {disk:null,memory:null,video:null,disk_warning:0,disk_target:0,
                    video_memory:{processing:180,sending:220,overlap:300,speculation:350}}};
        }
    });
    const drain=() => new Promise(ok=>setImmediate(ok));
    assert.equal(count,0);
    document.hidden=false;
    events.visibilitychange();
    await drain();
    assert.equal(count,1);
    assert.equal(timers.size,1);
    assert.ok(nodes.get('tool-content').children[0].children.some(child=>child.textContent==='Данные недоступны'));
    document.hidden=true;
    events.visibilitychange();
    assert.equal(timers.size,0);
    assert.equal(count,1);
    fail=true;
    document.hidden=false;
    events.visibilitychange();
    await drain();
    assert.equal(count,2);
    assert.equal(timers.size,0);
    assert.match(nodes.get('tool-status').textContent,/Сеанс завершён/);
});
