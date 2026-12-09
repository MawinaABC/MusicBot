# 🎧 Telegram MusicBot

Telegram-бот для поиска и скачивания музыки с выбором качества (**128 / 192 / 320 kbps**), кэшированием в SQLite, **inline-режимом** и полной готовностью к бесплатному деплою на **Render** с автоматическим пробуждением каждые 10 минут.

## Возможности

- **Гибкий поиск:** понимает запросы по названию (`Кукушка`), по автору (`Кино`) или сразу в связке (`Кукушка Кино`).
- **Выбор качества MP3:** `⚡ 128 kbps`, `🎵 192 kbps`, `🔥 320 kbps` перед скачиванием + настройка качества по умолчанию через `/quality`.
- **Бесплатные источники без API-ключей (5 провайдеров):** **Hitmo**, **Muzofond**, **YouTube Music**, **SoundCloud** и облачный **Audius** (без DRM и блокировок датацентровых IP), с авто-пропуском временно недоступных источников (HTTP 403 circuit-breaker), кнопкой переключения источника и строгим фильтром совпадения названия/автора/длительности.
- **Максимальная скорость на Render Free (`0.1 vCPU`):** прямая доставка через `URLInputFile`, отказ от холостого перекодирования (нативные `.m4a` из SoundCloud/YouTube и `.mp3` с ID3-тегами через `mutagen` в памяти без `ffmpeg`), многопоточная загрузка HLS-фрагментов (`concurrent_fragment_downloads=8`), потоковый даунсэмплинг в RAM (`pipe:0 -> pipe:1`), фоновая предзагрузка при открытии карточки трека, единый HTTP-пул и кросс-провайдерный кэш `file_id`.
- **Мгновенный кэш (`file_id`):** уже скачанные треки в нужном битрейте сохраняются в SQLite и при повторном запросе отправляются мгновенно.
- **Inline-режим:** можно искать и отправлять треки прямо в любом чате через `@имя_бота запрос`.
- **Готов к Render:** `Dockerfile`, `render.yaml`, автоматическое переключение `polling` (локально) / `webhook` (на Render), health-check `/health` и **3 уровня пробуждения каждые 10 минут**.

---

## 1. Создание бота в Telegram

1. Откройте [@BotFather](https://t.me/BotFather) и отправьте `/newbot`.
2. Скопируйте выданный `BOT_TOKEN`.
3. Для работы поиска в любом чате включите inline-режим: отправьте `@BotFather` команду `/setinline`, выберите вашего бота и задайте подсказку, например `Название или автор...`.

---

## 2. Локальный запуск (Windows / Linux / macOS)

```bash
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# Linux/macOS:
# source .venv/bin/activate

pip install -r requirements.txt
cp .env.example .env
```

Укажите `BOT_TOKEN=...` в файле `.env` и запустите:

```bash
python bot.py
```

`ffmpeg` для локальной работы устанавливается автоматически через `static-ffmpeg` — ставить его вручную не требуется.

---

## 3. Деплой на Render (в 1 клик через Blueprint)

В репозитории уже настроены `render.yaml` и `Dockerfile`:

1. Зайдите на [Render Dashboard](https://dashboard.render.com/) -> **New +** -> **Blueprint**.
2. Подключите репозиторий `MawinaABC/MusicBot`.
3. Render автоматически прочитает `render.yaml`, создаст бесплатный Web Service (Docker) и попросит заполнить только `BOT_TOKEN`.
4. Нажмите **Apply** — бот соберётся, запустится в режиме `webhook` и сам зарегистрирует вебхук в Telegram.

> **Если YouTube ограничит IP Render:** экспортируйте `cookies.txt` из браузера, закодируйте в base64 (`[Convert]::ToBase64String([IO.File]::ReadAllBytes("cookies.txt"))` в PowerShell) и вставьте строку в переменную `YTDLP_COOKIES_B64` в настройках Render. При ошибках скачивания с YouTube бот также автоматически пробует найти и скачать трек через SoundCloud.

---

## 4. Автоматическое пробуждение каждые 10 минут (Render Free)

На бесплатном тарифе Render усыпляет сервис через 15 минут без входящих HTTP-запросов. Чтобы бот не засыпал и ничего не приходилось делать вручную, в проект встроены сразу **3 варианта**:

1. **Автоматический GitHub Actions (работает в облаке 24/7 бесплатно без настроек):**
   - В репозитории уже есть workflow [`.github/workflows/keep_alive.yml`](.github/workflows/keep_alive.yml), который каждые 10 минут (`*/10 * * * *`) отправляет быстрый `curl`-запрос на `https://music-telegram-bot.onrender.com/health`.
   - Если Render выдаст вашему сервису домен с другим именем или суффиксом, укажите точный URL в GitHub: **Settings -> Secrets and variables -> Actions -> Variables -> `RENDER_APP_URL`** (или `RENDER_URL`).
   - *Учитывайте лимит Render Free:* на аккаунт даётся **750 бесплатных часов в месяц** (~1 сервис 24/7). Если на том же аккаунте уже крутятся другие сервисы 24/7, лимит расходуется суммарно.
2. **Встроенный self-pinger внутри бота (`src/keep_alive.py`):**
   - При `KEEP_ALIVE_ENABLED=true` (включено в `render.yaml`) бот сам раз в 600 секунд пингует свой `RENDER_EXTERNAL_URL/health`.
3. **Автономная программа `keep_alive_pinger.py` (для запуска на любом ПК/сервере):**
   - Работает на чистом Python 3 (только стандартная библиотека, без `pip install`):
   ```bash
   python keep_alive_pinger.py --url https://music-telegram-bot.onrender.com --interval 600
   ```
   - Для разовой проверки:
   ```bash
   python keep_alive_pinger.py --once --url https://music-telegram-bot.onrender.com
   ```

---

## Проверка и тесты

```bash
pip install -r requirements-dev.txt
pytest -v
```
