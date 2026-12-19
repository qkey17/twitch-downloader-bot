const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const assets = path.join(__dirname, '../src/mini_app');
const source = fs.readFileSync(path.join(assets, 'admin.js'), 'utf8');
const html = fs.readFileSync(path.join(assets, 'admin.tpl'), 'utf8');

function setup(reply) {
    function element() {
        const events = {};
        return {
            children: [], textContent: '', value: '',
            replaceChildren(...children) { this.children = children; },
            append(...children) { this.children.push(...children); },
            addEventListener(name, callback) { events[name] = callback; },
            setAttribute() {}, focus() {},
            trigger(name) { assert.ok(!this.disabled); return events[name]({preventDefault() {}}); },
        };
    }
    const nodes = new Map([...html.matchAll(/ id="([^"]+)"/g)].map(([, id]) => [id, element()]));
    const requests = [];
    const context = vm.createContext({
        document: {createElement:element, getElementById: id => nodes.get(id)},
        window: {Telegram:{WebApp:{initData:'signed', ready() {}, expand() {}}}},
        location: {search:'?launch=one'}, URLSearchParams,
        async fetch(_, options) {
            const request = JSON.parse(options.body);
            assert.equal(request.launch, 'one');
            assert.equal(request.initData, 'signed');
            requests.push(request);
            const result = reply(request);
            return {ok: !result.error, json: async () => result};
        },
    });
    vm.runInContext(source, context);
    const renderDone = () => new Promise(resolve => setImmediate(resolve));
    const contents = item => [item, ...item.children.flatMap(contents)];
    const click = (id, caption) => {
        const button = contents(nodes.get(id)).find(node => node.textContent === caption);
        assert.ok(button, caption);
        button.trigger('click');
        return renderDone();
    };
    async function search(query) {
        nodes.get('identity').value = query;
        nodes.get('search-form').trigger('submit');
        await renderDone();
    }
    const text = id => contents(nodes.get(id)).map(node => node.textContent).join(' ');
    return {requests, search, click, text, nodes, renderDone};
}

test('one screen searches and confirms grant/revoke, refreshes the active list and supports cancellation', async () => {
    const user = {id:'901', username:'example', premium:false};
    const ui = setup(request => {
        switch (request.action) {
        case 'list': return {users:user.premium ? [{...user}] : [], next:null};
        case 'lookup': return {user:{...user}, confirm:'preview', operation:user.premium ? 'revoke' : 'grant'};
        case 'confirm':
            assert.equal(request.confirm, 'preview');
            user.premium = !user.premium;
            return {user:{...user}, status:user.premium ? 'granted' : 'revoked'};
        }
    });

    await ui.renderDone();
    assert.equal(ui.nodes.get('search-panel').hidden, false);
    assert.equal(ui.nodes.get('list-panel').hidden, false);
    assert.match(ui.text('list-status'), /Список Premium пуст/);

    await ui.search('@example');
    assert.match(ui.text('search-result'), /Premium не подключён/);
    await ui.click('search-result', 'Предоставить Premium');
    assert.match(ui.text('search-result'), /Предоставить Premium\?/);
    await ui.click('search-result', 'Отмена');
    assert.equal(ui.requests.filter(request => request.action === 'confirm').length, 0);

    await ui.click('search-result', 'Предоставить Premium');
    await ui.click('search-result', 'Предоставить Premium');
    assert.match(ui.text('search-result'), /Premium предоставлен/);
    assert.match(ui.text('premium-list'), /901/);

    await ui.click('premium-list', 'Отозвать Premium');
    assert.equal(ui.requests.at(-1).query, '901');
    assert.equal(ui.nodes.get('identity').value, '@example');
    assert.match(ui.text('premium-list'), /Отозвать Premium\?/);
    await ui.click('premium-list', 'Отмена');
    assert.equal(ui.requests.filter(request => request.action === 'confirm').length, 1);

    await ui.click('premium-list', 'Отозвать Premium');
    await ui.click('premium-list', 'Отозвать Premium');
    assert.match(ui.text('list-status'), /Premium отозван/);
    assert.match(ui.text('search-result'), /Premium не подключён/);
    assert.doesNotMatch(ui.text('search-result'), /Premium активен|Premium предоставлен/);
    assert.match(ui.text('list-status'), /Список Premium пуст/);

    await ui.search('@example');
    await ui.click('search-result', 'Предоставить Premium');
    await ui.click('search-result', 'Предоставить Premium');
    assert.match(ui.text('search-result'), /Premium активен/);
    assert.match(ui.text('premium-list'), /901/);
    assert.doesNotMatch(ui.text('list-status'), /Premium отозван/);
});

test('list pagination is retained after a search error and a stale session hides controls', async () => {
    const ui = setup(request => {
        if (request.action === 'lookup') return {error:request.query === 'expired' ? 'expired' : 'ambiguous'};
        const user = request.after ? {id:'902', premium:true} : {id:'901', premium:true};
        return {users:[user], next:request.after ? null : '901'};
    });
    await ui.renderDone();
    await ui.search('unknown');
    assert.match(ui.text('search-result'), /однозначно/);
    await ui.click('list-status', 'Показать ещё');
    assert.match(ui.text('premium-list'), /901.*902/);
    await ui.search('expired');
    assert.equal(ui.nodes.get('search-panel').hidden, true);
    assert.equal(ui.nodes.get('list-panel').hidden, true);
    assert.match(ui.text('session-status'), /Сеанс устарел/);
});

test('a stale active row cannot offer to grant Premium from the revoke shortcut', async () => {
    let loaded = false;
    const user = {id:'901', premium:true};
    const ui = setup(request => {
        if (request.action === 'lookup') return {user:{...user, premium:false}, operation:'grant', confirm:'wrong-direction'};
        assert.equal(request.action, 'list');
        const users = loaded ? [] : [user];
        loaded = true;
        return {users, next:null};
    });
    await ui.renderDone();
    await ui.click('premium-list', 'Отозвать Premium');
    assert.match(ui.text('list-status'), /Статус Premium изменился/);
    assert.doesNotMatch(ui.text('premium-list'), /Предоставить Premium|Отозвать Premium/);
    assert.equal(ui.requests.some(request => request.action === 'confirm'), false);
});
