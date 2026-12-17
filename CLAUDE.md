# telegram-gpt-bot

Telegram-бот на `python-telegram-bot` + OpenAI API. Личный ассистент автора: приватный чат с GPT
для админов и ограниченный доступ в одной групповой беседе.

## Архитектура

Весь бот — один файл: [gpt_bot.py](gpt_bot.py). Это единственный модуль, который реально
запускается (`python gpt_bot.py`) и который импортируют тесты. В нём в одном месте лежат:
конфиг/инициализация env, access control, хендлеры команд и сообщений, веб-поиск (OpenAI
`web_search` tool), стриминг ответов.

OpenAI-клиент — **`AsyncOpenAI`**, все вызовы модели через `await`. Не возвращать синхронный
`OpenAI`/`requests` в хендлеры: синхронный вызов блокирует event loop, и бот перестаёт отвечать
всем пользователям, пока модель думает.

`logger.py` — отдельный модуль с настройкой `RotatingFileHandler` (`bot.log`, 5×5MB), реально
используется (`from logger import setup_logger`).

Раньше в репозитории лежала параллельная модульная версия (`config.py`, `handlers.py`,
`search.py`, `utils.py`) — незавершённый рефакторинг на пакетную структуру с относительными
импортами (`from .config import ...`), но без `__init__.py` в корне. Она нигде не импортировалась
и была нерабочей (сломанные relative imports). Удалена — **не переносить сюда логику из старых
коммитов, gpt_bot.py — источник истины**.

## Запуск

```
pip install python-telegram-bot openai python-dotenv requests
python gpt_bot.py
```

Нет `requirements.txt` — зависимости ставятся вручную. Нужен `.env` в корне с минимум:
`TELEGRAM_TOKEN`, `OPENAI_API_KEY`. Опционально: `OPENAI_MODEL`, `VISION_MODEL`, `SEARCH_MODEL` (все default
`gpt-6.1-terra`), `TRANSCRIBE_MODEL` (default `gpt-transcribe`; `whisper-1` deprecated, отключение
26.02.2027). `gpt-3.5-turbo` отключён OpenAI 23.10.2026, `gpt-4o-mini`/`gpt-4.1-mini` — 14.01.2027.

## Тесты

```
python -m pytest -q
```

## Голосовые (`handle_voice`)

Голосовое скачивается в память и отдаётся в `TRANSCRIBE_MODEL` **как есть, в ogg** (`file=("voice.ogg", bytes)`) —
API транскрибации понимает ogg/opus. pydub/ffmpeg больше не нужны (раньше была конвертация ogg→wav через
pydub, которая к тому же ломалась на Python без `audioop`). Не возвращать конвертацию.

## Ответы: стриминг и длина

- `_stream_reply(message, messages, prefix="")` — ответ `current_model` со `stream=True`: первое
  сообщение отправляется с первыми токенами, дальше дописывается `edit_text` не чаще раза в
  `STREAM_EDIT_INTERVAL` (1.5 с — лимиты Telegram на правки, особенно в группах). Используется в
  обычном чате и голосовых.
- Лимит Telegram — 4096 символов. `_split_text` режет текст по переводу строки; для растущего
  текста уже отрезанные куски не меняются, поэтому стриминг просто дописывает следующее сообщение.
  Нестриминговые ответы (vision, веб-поиск) отправлять через `_send_long`, не голым `reply_text`.
- История (`user_histories`, только админы в приватке) хранится **парами** user/assistant через
  `_remember()`; `maxlen` должен быть чётным.
- Хендлеры сообщений зарегистрированы с `filters.UpdateType.MESSAGE` — без `edited_message`
  (у них `update.message is None`). `is_allowed` тоже возвращает `False` при `message is None`.

## Access control (`is_allowed`)

- Приватный чат + `user_id in ADMINS` → всегда разрешено.
- Групповой чат с `chat.id == CHAT_ID` и типом `group`/`supergroup` → разрешено только если в
  тексте есть упоминание `BOT_USERNAME`, либо сообщение — reply на сообщение бота.
- Всё остальное — запрещено.

Каждый хендлер, который что-то делает (`search_web`, `reset`, и т.д.), обязан сам вызвать
`is_allowed(update)` в начале и выйти, если `False` — это не middleware, а ручная проверка в
каждой функции. При добавлении нового хендлера не забыть эту проверку (в прошлом `search_cmd` и
`reset` были без неё — дыра в правах, уже пофикшена).

`ADMINS`, `LIMITED_USERS`, `CHAT_ID`, `BOT_USERNAME` — захардкожены константами в
[gpt_bot.py](gpt_bot.py), не в `.env`.

## Веб-поиск

`web_search_answer()` — OpenAI Responses API со встроенным tool `{"type": "web_search"}`: модель
сама ищет и отвечает со ссылками. Раньше был Google Custom Search API + суммаризация сниппетов —
убран (Google закрывает Custom Search JSON API). Модель — **отдельная `SEARCH_MODEL`**, а не
`current_model`, по той же причине, что `VISION_MODEL`: не каждая модель из `/model` поддерживает
`web_search`.

Режим переключается кнопками (`🌐 Веб-поиск` / `💬 Обычный чат`) только в приватных чатах, либо
явной командой `/web <текст>` или `/search <текст>` (обе → `search_web`).

## Распознавание картинок (`handle_photo`)

Фото (`filters.PHOTO`) и изображения, присланные как файл (`Document.IMAGE`), обрабатываются
`handle_photo` — остальные документы и видео по-прежнему уходят в `handle_unsupported`
(`Document.ALL & ~Document.IMAGE | filters.VIDEO`). Картинка скачивается через `get_file()` →
`download_as_bytearray()`, кодируется в base64 и отправляется в `chat.completions.create` как
`image_url` с data-URL (`data:image/jpeg;base64,...`), caption пользователя — как текст вопроса
(дефолт: "Что на этой картинке?").

Используется **отдельная константа `VISION_MODEL`** (env, default `gpt-6.1-terra`), а не
`current_model` — потому что `current_model` меняется командой `/model` на произвольную модель,
и не каждая такая модель поддерживает vision. Если бы `handle_photo` брал `current_model`, фича
могла бы сломаться после `/model <модель без vision>`. Не заменять `VISION_MODEL` на `current_model`
в `handle_photo`.

Общая vision-логика вынесена в хелперы `_extract_image_source(msg)` (фото или картинка-документ
у сообщения → объект с `.get_file()`, иначе `None`), `_download_image_b64(image_source)` и
`_ask_vision(prompt_text, image_b64)`. Используются и в `handle_photo`, и в `handle_text`.

### Reply текстом на сообщение с картинкой (в группе — единственная память бота)

В групповых чатах у бота нет истории диалога вообще — единственный способ дать боту контекст
предыдущего сообщения — ответить (reply) на него. `handle_text` проверяет `message.reply_to_message`
через `_extract_image_source`: если реплай идёт на сообщение с картинкой (**от бота или от любого
другого пользователя** — не только от бота), запрос уходит в vision (`_ask_vision`) с текстом
реплая как вопросом, а не в обычный текстовый чат. Раньше этой проверки не было: `handle_text`
подхватывал контекст реплая, только если `reply_to_message.from_user.username == BOT_USERNAME` и
только `.text` (никогда `.photo`) — поэтому reply текстом на чужое фото-сообщение в группе (например
"объясни шутку на фото") молча уходил в обычный GPT-чат без картинки, и модель отвечала что-то вроде
"пришли фото", хотя фото уже было отправлено раньше в чат. Если снова трогать этот блок — не терять
проверку `_extract_image_source(replied)`, иначе баг вернётся.

## Документы (`handle_document`)

`Document.ALL & ~Document.IMAGE` → `handle_document`; видео по-прежнему в `handle_unsupported`.
Caption — вопрос к файлу (дефолт `DOC_DEFAULT_PROMPT`). Reply текстом на сообщение с документом
тоже уходит в документ (`_extract_document(replied)` в `handle_text`, сразу после проверки картинки).

- PDF отдаётся модели как есть: `input_file` с data-URL в Responses API (модель видит и текст, и
  страницы как картинки). Поэтому модель — `VISION_MODEL`, не `current_model`.
- DOCX — текст из `word/document.xml` через `zipfile` + `ElementTree` (без python-docx), с лимитом
  размера распакованного XML (`MAX_DOCX_XML`, защита от zip-бомб).
- Текстовые файлы (`TEXT_EXTS` или `text/*`) — decode utf-8. Текст обрезается до `MAX_DOC_CHARS`.
- Остальное → `UnsupportedDocument` с понятным сообщением. Файлы > 20 МБ отсекаются до скачивания
  (лимит Bot API).

## Ссылки (`link_answer`)

URL в тексте сообщения (или в сообщении, на которое ответили) → `link_answer`: Responses API с
`web_search`, модель сама открывает страницу. **Бот сам ничего с чужих URL не скачивает** — это
намеренно: иначе любой участник группы мог бы заставить сервер ходить на внутренние адреса (SSRF).
Ссылки из reply берутся только если reply **не на сообщение бота**: у ответов веб-поиска есть
«Источники», и reply «подробнее» на них должен продолжать обычный диалог.

Порядок веток в `handle_text`: кнопки режима → веб-режим → reply на картинку → reply на документ →
ссылки → обычный чат.

## Известные проблемы / долги

- `quota()` дёргает `https://api.openai.com/dashboard/billing/credit_grants` — этот endpoint
  давно депрекейтнут OpenAI, скорее всего не работает и требует замены на актуальный billing API.
- Нет `requirements.txt` и `.env.example`.
- `LIMITED_USERS` объявлен, но нигде не используется в логике.
