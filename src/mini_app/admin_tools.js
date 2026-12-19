'use strict';

const section = location.pathname.split('/').at(-1);
const telegram = window.Telegram?.WebApp;
const launch = new URLSearchParams(location.search).get('launch');
const title = document.getElementById('tool-title');
const content = document.getElementById('tool-content');
const status = document.getElementById('tool-status');
const form = document.getElementById('channel-search');
const input = document.getElementById('channel-name');
const messages = {
    expired: 'Сеанс завершён. Откройте экран заново через /admin.',
    invalid: 'Проверьте логин канала.',
    unknown: 'Канал не найден.',
    twitch: 'Twitch недоступен. Повторите попытку позже.',
    conflict: 'Список изменился. Проверьте актуальные данные.',
    busy: 'Нет ответа. Повторите попытку.',
    store: 'Данные временно недоступны.',
};

function el(tag, text = '', className = '') {
    const node = document.createElement(tag);
    node.className = className;
    node.textContent = text;
    return node;
}

function button(text, callback, className = '') {
    const node = el('button', text, className);
    node.type = 'button';
    node.addEventListener('click', callback);
    return node;
}

async function api(action, data = {}, signal, timing) {
    const response = await fetch('api', {
        method: 'POST', cache: 'no-store', headers: {'Content-Type':'application/json'}, signal,
        body: JSON.stringify({section, launch, initData:telegram.initData, action, ...data}),
    });
    if (timing) {
        timing.headers = performance.now();
        timing.status = response.status;
        const server = response.headers?.get('Server-Timing');
        timing.server = server?.match(/^resources;dur=([0-9]+(?:\.[0-9]+)?)$/)?.[1];
    }
    const result = await response.json();
    if (timing) timing.body = performance.now();
    if (!response.ok) throw new Error(result.error);
    return result;
}

let busy = false, expired = false, channels = [], next = null, selected = null;
let pollTimer = null, pollRequest = null, pageActive = true;
const REFRESH_MS = 2000;
const updateTime = new Intl.DateTimeFormat('ru', {
    hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
});

function channelName(channel) {
    return channel.login ? '@' + channel.login : 'Twitch ID ' + channel.id;
}

async function loadChannels(after = null) {
    const result = await api('list', after ? {after} : {});
    channels = after ? [...channels, ...result.channels] : result.channels;
    next = result.next;
}

function renderChannels() {
    const controls = [];
    if (selected && selected.operation === 'add') {
        const preview = el('section', '', 'card panel');
        preview.append(el('strong', channelName(selected)));
        if (selected.confirm) {
            preview.append(button('Защитить', changeChannel, 'primary'));
        } else {
            preview.append(el('p', 'Канал уже защищён', 'muted'));
        }
        controls.push(preview);
    }
    const list = el('section', '', 'card list');
    list.append(el('h2', 'Защищённые каналы'));
    if (!channels.length) list.append(el('p', 'Список пуст', 'muted'));
    for (const channel of channels) {
        const row = el('div', '', 'profile');
        row.append(el('strong', channelName(channel)));
        if (selected?.operation === 'remove' && selected.id === channel.id) {
            const confirm = el('div', '', 'panel confirmation');
            const actions = el('div', '', 'actions');
            actions.append(button('Отмена', () => { selected = null; renderChannels(); }),
                button('Исключить', changeChannel, 'danger'));
            confirm.append(el('p', 'Снять защиту с канала?'), actions);
            row.append(confirm);
        } else {
            const remove = button('Исключить', () => work(async () => {
                selected = null;
                const result = await api('remove', {id:channel.id});
                if (result.confirm) selected = {...result, operation:'remove'};
                else await loadChannels();
            }), 'danger');
            row.append(remove);
        }
        list.append(row);
    }
    if (next) list.append(button('Показать ещё', () => work(() => loadChannels(next))));
    controls.push(list);
    content.replaceChildren(...controls);
    for (const control of document.querySelectorAll('#channel-search input, #channel-search button, #tool-content button')) {
        control.disabled = busy;
    }
}

async function changeChannel() {
    await work(async () => {
        await api('confirm', {confirm:selected.confirm});
        const enabled = selected.operation === 'add';
        selected = null;
        channels = [];
        next = null;
        await loadChannels();
        status.textContent = enabled ? 'Канал защищён' : 'Канал исключён';
    });
}

async function work(task) {
    if (busy || expired) return;
    busy = true;
    status.textContent = '';
    renderChannels();
    try {
        await task();
    } catch (error) {
        if (error.message === 'conflict') {
            selected = null;
            try { await loadChannels(); } catch (_) { /* Keep the conflict notice. */ }
        }
        failed(error);
    } finally {
        busy = false;
        if (!expired) renderChannels();
    }
}

function failed(error) {
    status.textContent = messages[error.message] || messages.busy;
    if (error.message === 'expired') {
        expired = true;
        form.hidden = true;
        content.replaceChildren();
    }
}

const sizeFormat = new Intl.NumberFormat('ru', {maximumFractionDigits:2});
function size(bytes) {
    const unit = bytes >= 1024 ** 3 ? 'ГиБ' : 'МиБ';
    return sizeFormat.format(bytes / (unit === 'ГиБ' ? 1024 ** 3 : 1024 ** 2)) + ' ' + unit;
}
function percent(value, total) {
    return sizeFormat.format(total > 0 ? 100 * value / total : 0) + '%';
}
function metrics(name, data, labels) {
    const card = el('section', '', 'card panel');
    card.append(el('h2', name));
    if (!data) {
        card.append(el('p', 'Данные недоступны', 'muted'));
        return card;
    }
    const counts = el('dl', '', 'resource-values');
    for (const [key, label] of labels) {
        counts.append(el('dt', label), el('dd', size(data[key]) + ' · ' + percent(data[key], data.total)));
    }
    const meter = el('progress');
    meter.max = data.total;
    meter.value = data.used;
    meter.setAttribute('aria-label', name + ': занято');
    card.append(meter, counts);
    return card;
}

function renderResources(report) {
    const disk = metrics('Диск TCD', report.disk, [['total','Всего'],['used','Занято'],['available','Свободно']]);
    const ram = metrics('Оперативная память', report.memory,
        [['total','Всего'],['used','Занято'],['available','Доступно'],['free','Полностью свободно (MemFree)']]);
    disk.append(el('p', 'Предупреждение ниже ' + size(report.disk_warning) + ' · цель ' + size(report.disk_target), 'muted'));
    if (report.disk && report.disk.available < report.disk_warning) {
        disk.append(el('p', '⚠️ Мало свободного места', 'notice warning'));
    }
    const video = el('section', '', 'card panel');
    video.append(el('h2', 'Видеозагрузки'));
    if (report.video === null) video.append(el('p', 'Данные о дисках видеозагрузки недоступны', 'muted'));
    for (const item of report.video || []) {
        const name = {shared:'Общий диск',spool:'Видеоспул',api:'Local Bot API'}[item.kind];
        video.append(el('p', name + ' · свободно ' + size(item.available) + ' · базовый минимум ' + size(item.minimum)
            + (item.available < item.minimum ? ' · ниже минимума' : '')));
    }
    if (report.video?.length) video.append(el('p', 'При запуске бот учитывает текущие резервы.', 'muted'));
    const m = report.video_memory;
    video.append(el('p', 'Минимум доступной ОЗУ · обработка ' + m.processing + ' МиБ, отправка '
        + m.sending + ' МиБ, параллельная подготовка ' + m.overlap + '–' + m.speculation + ' МиБ', 'muted'));
    content.replaceChildren(disk, ram, video);
}

const samples = [];
function recordPoll(sample) {
    const ms = (end, start) => end === undefined || start === undefined ? '—' : Math.round(end - start);
    const launched = sample.due === undefined ? 'вход на экран' : ms(sample.start, sample.due);
    const text = updateTime.format(sample.wall) + ' · ' + sample.outcome
        + ' · таймер: ' + launched + ' · HTTP до заголовков: ' + ms(sample.headers, sample.start)
        + ' · API: ' + (sample.server ?? '—') + ' · чтение ответа: ' + ms(sample.body, sample.headers)
        + ' · отрисовка DOM: ' + ms(sample.rendered, sample.body)
        + ' · всего: ' + ms(performance.now(), sample.start);
    samples.push(text);
    if (samples.length > 10) samples.shift();
    document.getElementById('resource-samples').replaceChildren(...samples.map(text => el('li', text)));
}

async function poll(due) {
    if (!pageActive || document.hidden || expired || pollRequest) return;
    const request = new AbortController();
    pollRequest = request;
    const sample = {due, start:performance.now(), wall:new Date(), outcome:'прерван'};
    try {
        const result = await api('metrics', {}, request.signal, sample);
        if (!request.signal.aborted && !document.hidden) {
            renderResources(result);
            const updated = document.getElementById('resource-updated');
            updated.textContent = 'Обновлено в ' + updateTime.format(new Date());
            updated.hidden = false;
            status.textContent = '';
            sample.rendered = performance.now();
            sample.outcome = 'HTTP ' + sample.status;
        }
    } catch (error) {
        if (!request.signal.aborted) {
            sample.outcome = sample.status && sample.status !== 200 ? 'HTTP ' + sample.status : 'ошибка';
            content.replaceChildren();
            failed(error);
        }
    } finally {
        recordPoll(sample);
        pollRequest = null;
        if (pageActive && !expired && !document.hidden) {
            const delay = request.signal.aborted ? 0 : REFRESH_MS;
            const due = performance.now() + delay;
            pollTimer = setTimeout(() => poll(due), delay);
        }
    }
}

function visibility() {
    clearTimeout(pollTimer);
    if (document.hidden) pollRequest?.abort();
    else poll();
}

telegram?.ready();
telegram?.expand();
title.textContent = section === 'immunity' ? 'Иммунитет' : 'Ресурсы';
if (!launch || !telegram?.initData) failed(new Error('expired'));
else if (section === 'immunity') {
    form.hidden = false;
    form.addEventListener('submit', event => {
        event.preventDefault();
        work(async () => {
            selected = null;
            selected = {...await api('lookup', {query:input.value}), operation:'add'};
        });
    });
    work(loadChannels);
} else {
    document.getElementById('resource-diagnostics').hidden = false;
    document.addEventListener('visibilitychange', visibility);
    window.addEventListener('pagehide', () => { pageActive = false; clearTimeout(pollTimer); pollRequest?.abort(); });
    window.addEventListener('pageshow', () => { pageActive = true; visibility(); });
    poll();
}
