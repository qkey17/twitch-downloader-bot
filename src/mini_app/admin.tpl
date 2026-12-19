<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Twitch VODs · Premium</title>
  <link rel="stylesheet" href="admin.css">
  <script src="https://telegram.org/js/telegram-web-app.js" defer></script>
  <script src="admin.js" defer></script>
</head>
<body>
  <main>
    <h1>Premium</h1>
    <div id="session-status" aria-live="polite">
      <p class="notice">⏳ Загрузка</p>
    </div>
    <section id="search-panel" class="card panel" aria-labelledby="search-title" hidden>
      <h2 id="search-title">Поиск пользователя</h2>
      <form id="search-form">
        <label for="identity">Имя пользователя или Telegram ID</label>
        <div class="search">
          <input id="identity" placeholder="@username или Telegram ID" autocomplete="off"
                 autocapitalize="off" spellcheck="false" maxlength="40" required>
          <button id="search-button" class="primary" type="submit">Найти</button>
        </div>
      </form>
      <div id="search-result" class="panel" aria-live="polite" tabindex="-1"></div>
    </section>
    <section id="list-panel" class="card panel" aria-labelledby="list-title" hidden>
      <h2 id="list-title">Активные Premium-пользователи</h2>
      <div id="premium-list" class="list" tabindex="-1"></div>
      <div id="list-status" class="panel" aria-live="polite"></div>
    </section>
  </main>
</body>
</html>
