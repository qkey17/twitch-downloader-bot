<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Видео VOD</title>
<link rel="stylesheet" href="app.css">
<script defer src="https://telegram.org/js/telegram-web-app.js?65"></script>
<script defer src="app.js"></script>
</head>
<body>
  <main class="app">
    <h1>Видео VOD</h1>
    <div id="viewerLoading" class="is-loading" role="status" aria-label="Загрузка"></div>
    <p id="status" class="status" role="status"></p>
    <button class="chip" id="notify" hidden>Сообщить, когда освободится</button>
    <button class="chip" id="closeVideo" hidden>Закрыть и вернуться в чат</button>
    <div id="controls" hidden>
      <section class="card">
        <div class="preview" id="preview"><img id="cover" hidden alt="Превью VOD" referrerpolicy="no-referrer"><div id="frameViewport"></div><span id="previewStatus">Кадр недоступен</span></div>
        <div class="track overview" id="overview">
          <div class="viewport" id="viewport" tabindex="0" role="slider" aria-label="Положение фрагмента"></div>
          <button class="overview-edge" id="coarseStart" data-mode="start" role="slider" aria-label="Начало на шкале записи"></button>
          <button class="overview-edge" id="coarseEnd" data-mode="end" role="slider" aria-label="Конец на шкале записи"></button>
        </div>
        <div class="ticks"><span>00:00:00</span><span id="total"></span></div>
      </section>
      <section class="card">
        <div class="heading"><h2 id="rangeTitle">Весь VOD</h2><span class="label" id="duration"></span></div>
        <div class="track detail" id="detail">
          <div class="selection" id="selection">
            <button class="handle start" data-mode="start" role="slider" aria-label="Начало фрагмента"></button>
            <button class="handle end" data-mode="end" role="slider" aria-label="Конец фрагмента"></button>
          </div>
          <span class="time" id="startTime"></span>
          <span class="time" id="endTime"></span>
        </div>
        <div class="chips" id="presets"></div>
      </section>
      <section class="card quality" id="qualityPanel" hidden>
        <label for="quality">Качество</label>
        <select id="quality"></select>
      </section>
      <p class="status" id="submitStatus" aria-live="polite"></p>
      <button class="action" id="submit">Скачать видео<small id="size"></small></button>
    </div>
  </main>
</body>
</html>
