<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Twitch VODs · Администрирование</title>
  <link rel="stylesheet" href="admin.css">
  <script src="https://telegram.org/js/telegram-web-app.js" defer></script>
  <script src="admin_tools.js" defer></script>
</head>
<body>
  <main>
    <h1 id="tool-title"></h1>
    <form id="channel-search" class="card" hidden>
      <label for="channel-name">Логин Twitch-канала</label>
      <div class="search">
        <input id="channel-name" placeholder="Логин или @логин" required maxlength="26" autocomplete="off" autocapitalize="off">
        <button class="primary">Найти</button>
      </div>
    </form>
    <div id="tool-content" class="panel"></div>
    <p id="resource-updated" class="muted" hidden></p>
    <details id="resource-diagnostics" hidden>
      <summary>Диагностика обновлений</summary>
      <p class="muted">Последние 10 запросов. Время этапов указано в мс.</p>
      <ol id="resource-samples" class="muted"></ol>
    </details>
    <p id="tool-status" class="muted" role="status">Загрузка…</p>
  </main>
</body>
</html>
