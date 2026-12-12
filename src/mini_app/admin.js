'use strict';

const app = document.getElementById('app');
const telegram = window.Telegram?.WebApp;
const launch = new URLSearchParams(location.search).get('launch');
const labels = {grant: 'Предоставить Premium', revoke: 'Отозвать Premium', list: 'Список пользователей'};
const messages = {
    invalid: ['⚠️ Проверьте ввод', 'Введите имя пользователя или числовой Telegram ID.', 'warning'],
    unknown: ['⚠️ Пользователь не найден', 'Попросите пользователя открыть бот в личке и нажать /start.', 'warning'],
    ambiguous: ['⚠️ Имя не удалось однозначно подтвердить', 'Выполните поиск по Telegram ID.', 'warning'],
    rename: ['⚠️ Имя пользователя изменилось', 'Найдите пользователя заново.', 'warning'],
    profile: ['❌ Не удалось проверить профиль Telegram', 'Повторите поиск позже или используйте подтверждённый Telegram ID.', 'error'],
    conflict: ['⚠️ Статус Premium изменился', 'Проверьте актуальный статус перед подтверждением.', 'warning'],
    expired: ['⚠️ Сеанс устарел', 'Откройте панель заново через /admin.', 'warning'],
    busy: ['⏳ Не удалось получить ответ', 'Повторите попытку через несколько секунд.', 'warning'],
    store: ['❌ Не удалось обновить Premium', 'Повторите попытку позже.', 'error'],
    batch: ['Premium отозван. Не удалось подтвердить остановку массовой обработки', '', 'warning'],
    owner: ['ℹ️ Права владельца задаются в конфигурации'],
    already: ['ℹ️ Premium уже предоставлен'],
    absent: ['ℹ️ У пользователя нет Premium'],
    empty: ['ℹ️ Список Premium пуст'],
    granted: ['✅ Premium предоставлен', '', 'success'],
    revoked: ['✅ Premium отозван', '', 'success'],
};
let mode, selected, error, query = '', busy = false;
let screen = 'search';
let users = [], next = null;

function el(tag, text = '', classes = '') {
    const node = document.createElement(tag);
    node.className = classes;
    node.textContent = text;
    return node;
}

function button(label, action, primary = false) {
    const node = el('button', label, primary ? 'primary' : '');
    node.type = 'button';
    node.disabled = busy;
    node.addEventListener('click', action);
    return node;
}

function notice(code) {
    const [title, detail, tone = ''] = messages[code] || messages.busy;
    const node = el('div', '', 'notice ' + tone);
    node.append(el('strong', title));
    if (detail) node.append(el('p', detail, 'muted'));
    return node;
}

function profile(user, classes = 'card profile') {
    const node = el('div', '', classes);
    node.append(el('strong', user.username ? '@' + user.username : 'Telegram ID'),
        el('span', user.premium ? 'Premium активен' : 'Premium не подключён', 'pill'),
        el('code', user.id));
    if (user.lastUsername) node.append(el('p', 'Имя не подтверждено: @' + user.lastUsername, 'muted'));
    if (user.unavailable) node.append(el('p', 'Профиль Telegram недоступен', 'muted'));
    return node;
}

function form() {
    const node = el('form', '', 'card');
    const label = el('label', 'Имя пользователя или Telegram ID');
    label.htmlFor = 'identity';
    const input = el('input');
    input.id = 'identity';
    input.value = query;
    input.placeholder = '@username или Telegram ID';
    input.autocomplete = 'off';
    input.maxLength = 40;
    const submit = el('button', 'Найти', 'primary');
    submit.disabled = busy;
    const row = el('div', '', 'search');
    row.append(input, submit);
    node.append(label, row);
    node.addEventListener('submit', event => {
        event.preventDefault();
        if (!busy) {
            query = input.value;
            perform(async () => {
                selected = null;
                selected = await api('lookup', {query});
            });
        }
    });
    return node;
}

function navigate(to) {
    screen = to;
    error = null;
    render();
}

function render() {
    app.replaceChildren(el('h1', (labels[mode] || 'Администрирование') + (screen === 'confirm' ? '?' : '')));
    if (error === 'expired' || !mode && error) {
        app.append(notice(error), button('Закрыть', () => telegram?.close()));
        return;
    }
    if (mode === 'list') {
        if (users.length) {
            const list = el('div', '', 'card list');
            list.append(...users.map(user => profile(user, 'profile')));
            app.append(list);
        } else if (!busy && !error) app.append(notice('empty'));
        if (next !== null) app.append(button('Показать ещё', () => perform(loadList)));
        app.append(button('Закрыть', () => telegram?.close()));
    } else if (screen === 'confirm' && selected) {
        app.append(profile(selected.user));
        if (mode === 'revoke') app.append(el('p', 'Если идёт массовая обработка, бот штатно её остановит. Готовые результаты сохранятся.', 'muted'));
        app.append(button(labels[mode], () => perform(commit), true), button('Назад', () => navigate('search')));
    } else if (screen === 'final' && selected) {
        app.append(profile(selected.user), notice(selected.status), button('Найти другого пользователя', () => {
            query = '';
            selected = null;
            navigate('search');
        }), button('Закрыть', () => telegram?.close()));
    } else if (mode) {
        app.append(form());
        if (selected) {
            app.append(profile(selected.user));
            if (selected.status) app.append(notice(selected.status));
            if (selected.confirm) app.append(button('Продолжить', () => navigate('confirm'), true));
        }
    }
    if (busy) app.append(el('p', '⏳ Загрузка', 'muted'));
    if (error) app.append(notice(error));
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

async function loadList() {
    const result = await api('list', next === null ? {} : {after: next});
    users.push(...result.users);
    next = result.next;
}

async function commit() {
    selected = await api('confirm', {confirm: selected.confirm});
    screen = 'final';
}

async function perform(action) {
    busy = true;
    error = null;
    render();
    try {
        await action();
    } catch (exception) {
        error = Object.hasOwn(messages, exception.message) ? exception.message : 'busy';
        if (['profile', 'rename', 'conflict'].includes(error) && screen === 'confirm') {
            selected = null;
            screen = 'search';
        }
    } finally {
        busy = false;
        render();
    }
}

telegram?.ready();
telegram?.expand();
if (telegram?.initData && launch) {
    perform(async () => {
        ({mode} = await api('open'));
        if (mode === 'list') await loadList();
    });
} else {
    error = 'expired';
    render();
}
