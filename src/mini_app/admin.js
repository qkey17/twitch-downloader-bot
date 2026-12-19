'use strict';

const telegram = window.Telegram?.WebApp;
const launch = new URLSearchParams(location.search).get('launch');
const sessionStatus = document.getElementById('session-status');
const searchPanel = document.getElementById('search-panel');
const form = document.getElementById('search-form');
const input = document.getElementById('identity');
const searchButton = document.getElementById('search-button');
const searchResult = document.getElementById('search-result');
const listPanel = document.getElementById('list-panel');
const list = document.getElementById('premium-list');
const listStatus = document.getElementById('list-status');
const labels = {grant: 'Предоставить Premium', revoke: 'Отозвать Premium'};
const messages = {
    invalid: ['⚠️ Проверьте ввод', 'Введите имя пользователя или числовой Telegram ID.', 'warning'],
    unknown: ['⚠️ Пользователь не найден', 'Попросите пользователя открыть бот в личке и нажать /start.', 'warning'],
    ambiguous: ['⚠️ Имя не удалось однозначно подтвердить', 'Выполните поиск по Telegram ID.', 'warning'],
    rename: ['⚠️ Имя пользователя изменилось', 'Найдите пользователя заново.', 'warning'],
    profile: ['❌ Не удалось проверить профиль Telegram', 'Повторите поиск позже или используйте подтверждённый Telegram ID.', 'error'],
    conflict: ['⚠️ Статус Premium изменился', 'Найдите пользователя заново перед подтверждением.', 'warning'],
    expired: ['⚠️ Сеанс устарел', 'Откройте панель заново через /admin.', 'warning'],
    busy: ['⏳ Не удалось получить ответ', 'Повторите попытку через несколько секунд.', 'warning'],
    store: ['❌ Данные Premium недоступны', 'Повторите попытку позже.', 'error'],
    batch: ['Premium отозван. Не удалось подтвердить остановку массовой обработки', '', 'warning'],
    owner: ['ℹ️ Права владельца задаются в конфигурации'],
    empty: ['ℹ️ Список Premium пуст'],
    granted: ['✅ Premium предоставлен', '', 'success'],
    revoked: ['✅ Premium отозван', '', 'success'],
};
let selected = null, confirming = false, searchError = null;
let users = [], next = null, listError = null, listReady = false;
let pending = null, expired = false;

function el(tag, text = '', classes = '') {
    const node = document.createElement(tag);
    node.className = classes;
    node.textContent = text;
    return node;
}

function button(label, action, classes = '') {
    const node = el('button', label, classes);
    node.type = 'button';
    node.disabled = pending !== null;
    node.addEventListener('click', action);
    return node;
}

function notice(code) {
    const [title, detail, tone = ''] = messages[code];
    const node = el('div', '', 'notice ' + tone);
    node.append(el('strong', title));
    if (detail) node.append(el('p', detail, 'muted'));
    return node;
}

function profile(user) {
    const node = el('div', '', 'profile');
    node.append(el('strong', user.username ? '@' + user.username : 'Telegram ID'),
        el('span', user.premium ? 'Premium активен' : 'Premium не подключён', 'pill'),
        el('code', user.id));
    if (user.lastUsername) node.append(el('p', 'Имя не подтверждено: @' + user.lastUsername, 'muted'));
    if (user.unavailable) node.append(el('p', 'Профиль Telegram недоступен', 'muted'));
    return node;
}

function showConfirmation(value) {
    confirming = value;
    renderSearch();
    searchResult.focus();
}

function renderSearch() {
    searchResult.replaceChildren();
    input.disabled = searchButton.disabled = pending !== null;
    if (selected) {
        searchResult.append(profile(selected.user));
        if (selected.status) searchResult.append(notice(selected.status));
        if (confirming) {
            const label = labels[selected.operation];
            const controls = el('div', '', 'actions');
            controls.append(button('Отмена', () => showConfirmation(false)),
                button(label, commit, selected.operation === 'revoke' ? 'danger' : 'primary'));
            searchResult.append(el('h3', label + '?'));
            if (selected.operation === 'revoke') {
                searchResult.append(el('p', 'Если идёт массовая обработка, бот штатно её остановит. Готовые результаты сохранятся.', 'muted'));
            }
            searchResult.append(controls);
        } else if (selected.confirm) {
            searchResult.append(button(labels[selected.operation], () => showConfirmation(true),
                selected.operation === 'revoke' ? 'danger' : 'primary'));
        }
    }
    if (pending === 'search') searchResult.append(el('p', '⏳ Загрузка', 'muted'));
    if (searchError) searchResult.append(notice(searchError));
}

function renderList() {
    list.replaceChildren(...users.map(user => {
        const row = profile(user);
        const manage = button('Управлять', () => lookup(user.id));
        manage.setAttribute('aria-label', 'Управлять Premium для Telegram ID ' + user.id);
        row.append(manage);
        return row;
    }));
    listStatus.replaceChildren();
    if (pending === 'list' || pending === 'refresh') {
        listStatus.append(el('p', '⏳ Загрузка', 'muted'));
    } else if (listError) {
        listStatus.append(notice(listError), button('Повторить', loadPage));
    } else if (listReady && !users.length) {
        listStatus.append(notice('empty'));
    } else if (next !== null) {
        listStatus.append(button('Показать ещё', loadPage));
    }
}

function render() {
    sessionStatus.replaceChildren();
    searchPanel.hidden = listPanel.hidden = expired;
    if (expired) {
        sessionStatus.append(notice('expired'), button('Закрыть', () => telegram?.close()));
        return;
    }
    renderSearch();
    renderList();
}

async function api(action, data = {}) {
    const response = await fetch('api', {
        method: 'POST', cache: 'no-store', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({launch, initData: telegram.initData, action, ...data}),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || 'busy');
    return result;
}

async function perform(area, work) {
    if (pending !== null || expired) return;
    pending = area;
    render();
    try {
        await work();
    } catch (exception) {
        const error = Object.hasOwn(messages, exception.message) ? exception.message : 'busy';
        if (error === 'expired') {
            expired = true;
        } else if (pending !== 'search') {
            listError = error;
        } else {
            searchError = error;
            if (confirming && ['profile', 'rename', 'conflict'].includes(error)) {
                selected = null;
                confirming = false;
            }
        }
    } finally {
        pending = null;
        render();
    }
}

async function lookup(query) {
    if (pending !== null || expired) return;
    input.value = query;
    selected = searchError = null;
    confirming = false;
    await perform('search', async () => {
        selected = await api('lookup', {query});
    });
    if (!expired) searchResult.focus();
}

async function readPage() {
    const result = await api('list', next === null ? {} : {after: next});
    users.push(...result.users);
    next = result.next;
    listReady = true;
}

function loadPage() {
    listError = null;
    return perform('list', readPage);
}

async function commit() {
    searchError = null;
    await perform('search', async () => {
        selected = await api('confirm', {confirm: selected.confirm});
        confirming = false;
        users = [];
        next = listError = null;
        listReady = false;
        pending = 'refresh';
        render();
        await readPage();
    });
    if (!expired) searchResult.focus();
}

form.addEventListener('submit', event => {
    event.preventDefault();
    lookup(input.value);
});
input.addEventListener('input', () => {
    selected = searchError = null;
    confirming = false;
    renderSearch();
});

telegram?.ready();
telegram?.expand();
if (telegram?.initData && launch) {
    loadPage();
} else {
    expired = true;
    render();
}
