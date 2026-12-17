#!/usr/bin/env python3
import os
import base64
import io
import re
import time
import zipfile
import xml.etree.ElementTree as ET
import requests
from dotenv import load_dotenv
from telegram import Update, ReplyKeyboardMarkup, KeyboardButton
from telegram.constants import ChatAction
from telegram.error import BadRequest
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)
from telegram.ext.filters import Document
from collections import defaultdict, deque
from datetime import date
from logger import setup_logger


# переменные инициализируются позже
TELEGRAM_TOKEN = None
OPENAI_API_KEY = None
DEFAULT_MODEL = None
VISION_MODEL = None
SEARCH_MODEL = None
TRANSCRIBE_MODEL = None
client = None
current_model = None
# история хранится парами user/assistant → maxlen чётный (5 обменов)
user_histories = defaultdict(lambda: deque(maxlen=10))
user_modes = defaultdict(lambda: "chat")
logger = setup_logger()
WEB_BUTTON = "🌐 Веб-поиск"
CHAT_BUTTON = "💬 Обычный чат"

ADMINS = {1091992386, 1687504544}
LIMITED_USERS = {111111111, 222222222, 333333333}
CHAT_ID = -1001785925671
BOT_USERNAME = "DunaevAssistentBot"
main_keyboard = ReplyKeyboardMarkup(
    [[KeyboardButton(WEB_BUTTON), KeyboardButton(CHAT_BUTTON)]],
    resize_keyboard=True
)

TG_LIMIT = 4096             # лимит длины одного сообщения Telegram
STREAM_EDIT_INTERVAL = 1.5  # сек между правками сообщения при стриминге (лимиты Telegram на edit)

TG_DOWNLOAD_LIMIT = 20 * 1024 * 1024  # Bot API не отдаёт файлы больше 20 МБ
MAX_DOC_CHARS = 200_000               # обрезаем текст документа (~50k токенов)
MAX_DOCX_XML = 50 * 1024 * 1024       # защита от zip-бомб в .docx
TEXT_EXTS = {
    ".txt", ".md", ".csv", ".tsv", ".json", ".xml", ".html", ".htm", ".yaml", ".yml",
    ".ini", ".cfg", ".log", ".sql", ".py", ".js", ".ts", ".java", ".kt", ".go", ".rs",
    ".c", ".cpp", ".h", ".cs", ".sh", ".ps1", ".bat",
}
DOC_DEFAULT_PROMPT = "Кратко перескажи содержание этого документа."
LINK_DEFAULT_PROMPT = "Кратко перескажи, о чём эта страница."
_URL_RE = re.compile(r"https?://[^\s<>\"']+")

# --------------------
# Helpers
# --------------------
def init_env():
    global TELEGRAM_TOKEN, OPENAI_API_KEY, DEFAULT_MODEL, VISION_MODEL, SEARCH_MODEL, TRANSCRIBE_MODEL, client, current_model

    load_dotenv()
    TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
    OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
    DEFAULT_MODEL = os.getenv("OPENAI_MODEL", "gpt-6.1-terra")
    VISION_MODEL = os.getenv("VISION_MODEL", "gpt-6.1-terra")
    SEARCH_MODEL = os.getenv("SEARCH_MODEL", "gpt-6.1-terra")
    TRANSCRIBE_MODEL = os.getenv("TRANSCRIBE_MODEL", "gpt-transcribe")

    if not TELEGRAM_TOKEN or not OPENAI_API_KEY:
        raise RuntimeError("TELEGRAM_TOKEN или OPENAI_API_KEY не заданы в .env")

    from openai import AsyncOpenAI
    client = AsyncOpenAI(api_key=OPENAI_API_KEY)
    current_model = DEFAULT_MODEL

def format_exc(e: Exception) -> str:
    return f"{type(e).__name__}: {e}"

def is_admin(user_id: int) -> bool:
    return user_id in ADMINS

def is_allowed(update: Update) -> bool:
    message = update.message
    if message is None:
        # edited_message / channel_post и т.п. — не обрабатываем
        return False
    user_id = update.effective_user.id
    chat = update.effective_chat

    text = message.text or message.caption or ""
    logger.info(f"[{user_id}] - chat_id: {chat.id} - type: {chat.type} - Text: {text}")
    # Если пользователь — админ, всегда разрешаем
    if chat.type == "private" and user_id in ADMINS:
        return True

    if chat.id == CHAT_ID and chat.type in ("group", "supergroup"):
        # 1. Упоминание
        if BOT_USERNAME.lower() in text.lower():
            return True
        # 2. Ответ на сообщение бота
        replied = message.reply_to_message
        if replied and replied.from_user:
            username = replied.from_user.username or ""
            if username.lower() == BOT_USERNAME.lower():
                return True

    return False

def _remember(chat, user_id: int, user_text: str, answer_text: str):
    """Сохраняет обмен в историю — только для админов в приватке."""
    if chat.type == "private" and user_id in ADMINS:
        history = user_histories[user_id]
        history.append({"role": "user", "content": user_text})
        history.append({"role": "assistant", "content": answer_text})

def _build_messages(chat, user_id: int, user_text: str) -> list:
    messages = []
    if chat.type == "private" and user_id in ADMINS:
        messages.extend(user_histories[user_id])
    messages.append({"role": "user", "content": user_text})
    return messages

def _split_text(text: str, limit: int = TG_LIMIT) -> list:
    """Режет текст на куски ≤ limit, по возможности по переводу строки.
    Пока текст только растёт (стриминг), уже отрезанные куски не меняются."""
    parts = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    parts.append(text)
    return parts

async def _send_long(message, text: str):
    for part in _split_text(text or "(пустой ответ)"):
        await message.reply_text(part)

async def _typing(update: Update, context):
    """Индикатор «печатает…». Чисто косметика — ошибки игнорируем."""
    try:
        await context.bot.send_chat_action(update.effective_chat.id, ChatAction.TYPING)
    except Exception:
        pass

async def _stream_reply(message, messages: list, prefix: str = "") -> str:
    """Стримит ответ current_model в Telegram: первое сообщение отправляется с первым
    токеном и дальше дописывается правками; при превышении 4096 символов начинается
    следующее сообщение. Возвращает полный ответ (без prefix)."""
    stream = await client.chat.completions.create(
        model=current_model, messages=messages, stream=True
    )
    sent_msgs, sent_texts = [], []

    async def render(full: str):
        for i, part in enumerate(_split_text(full)):
            if not part.strip():
                continue
            if i < len(sent_msgs):
                if sent_texts[i] != part:
                    try:
                        await sent_msgs[i].edit_text(part)
                    except BadRequest as e:
                        if "not modified" not in str(e).lower():
                            raise
                    sent_texts[i] = part
            else:
                sent_msgs.append(await message.reply_text(part))
                sent_texts.append(part)

    answer = ""
    last_render = 0.0
    async for chunk in stream:
        if not chunk.choices:
            continue
        delta = chunk.choices[0].delta.content or ""
        if not delta:
            continue
        answer += delta
        now = time.monotonic()
        if now - last_render >= STREAM_EDIT_INTERVAL:
            await render(prefix + answer)
            last_render = now

    await render(prefix + (answer or "(пустой ответ)"))
    return answer

async def _search_responses(instructions: str, user_input: str) -> str:
    """Responses API со встроенным web_search tool OpenAI.
    Отдельная SEARCH_MODEL, а не current_model: не каждая модель поддерживает web_search."""
    resp = await client.responses.create(
        model=SEARCH_MODEL,
        tools=[{"type": "web_search"}],
        instructions=f"Текущая дата: {date.today().isoformat()}. " + instructions,
        input=user_input,
    )
    return resp.output_text

async def web_search_answer(query: str) -> str:
    return await _search_responses(
        "Найди в интернете актуальную информацию и ответь на языке вопроса. "
        "Предпочитай свежие и официальные/авторитетные источники, не выдумывай факты. "
        "Формат выбери сам: прямой ответ, 3–6 пунктов или краткая выжимка. "
        "В конце добавь раздел «Источники» с 2–4 самыми релевантными ссылками. "
        "Пиши простым текстом без Markdown-разметки.",
        query,
    )

def _find_urls(text: str) -> list:
    return [u.rstrip(".,;:!?)»") for u in _URL_RE.findall(text or "")]

async def link_answer(question: str, urls: list) -> str:
    """Пересказ/ответ по ссылкам. Страницу открывает сама модель через web_search —
    бот ничего не скачивает с чужих URL (нет SSRF на внутреннюю сеть сервера)."""
    links = "\n".join(urls)
    return await _search_responses(
        "Пользователь прислал ссылку(и). Открой их и ответь на вопрос по их содержанию "
        "на языке вопроса. Если страницу открыть не удалось — честно скажи об этом, "
        "не пересказывай по догадке из адреса. Пиши простым текстом без Markdown-разметки.",
        f"Ссылки:\n{links}\n\nВопрос: {question or LINK_DEFAULT_PROMPT}",
    )

# --------------------
# Handlers
# --------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    user_id = update.effective_user.id
    base = "Привет! Я Telegram-ассистент с поддержкой текста и голосовых сообщений.\n\n"
    common_cmds = (
        "Команды:\n/start — приветствие\n/help — помощь\n/web <текст> — поиск в интернете\n\n"
        "Ещё умею: картинки, PDF/DOCX/текстовые файлы (подпись — вопрос к файлу), "
        "ссылки (перескажу страницу) и голосовые."
    )
    if is_admin(user_id):
        extra = "\n/model <name> — сменить модель\n/quota — показать остаток бюджета OpenAI API"
        text = base + common_cmds + extra
    else:
        text = base + common_cmds

    await update.message.reply_text(text, reply_markup=main_keyboard)

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    user_id = update.effective_user.id
    base = "Доступные команды:\n/start — приветствие\n/help — помощь\n/web <текст> — поиск в интернете"
    if is_admin(user_id):
        extra = "\n/model <name> — сменить модель\n/quota — показать остаток бюджета OpenAI API"
        await update.message.reply_text(base + extra)
    else:
        await update.message.reply_text(base)

async def set_model(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    user_id = update.effective_user.id
    if not is_admin(user_id):
        await update.message.reply_text("🚫 У вас нет прав на смену модели.")
        return

    global current_model
    if not context.args:
        await update.message.reply_text(
            f"Текущая модель: {current_model}\n"
            "Использование: /model gpt-6.3-astra или /model gpt-6-luna"
        )
        return
    new_model = context.args[0].strip()
    current_model = new_model
    await update.message.reply_text(f"✅ Модель установлена: {current_model}")

async def quota(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    user_id = update.effective_user.id
    if not is_admin(user_id):
        await update.message.reply_text("🚫 У вас нет прав на смену модели.")
        return
    """Показывает остаток средств по API. Может не работать для некоторых аккаунтов."""
    try:
        headers = {"Authorization": f"Bearer {OPENAI_API_KEY}"}
        r = requests.get(
            "https://api.openai.com/dashboard/billing/credit_grants",
            headers=headers,
            timeout=10,
        )
        if r.status_code != 200:
            await update.message.reply_text(
                f"Не удалось получить квоту (HTTP {r.status_code}): {r.text}"
            )
            return
        data = r.json()
        total = data.get("total_granted", 0.0)
        used = data.get("total_used", 0.0)
        remaining = data.get("total_available", 0.0)
        await update.message.reply_text(
            f"💰 Баланс OpenAI API:\n"
            f"— Выдано: ${total:.2f}\n"
            f"— Использовано: ${used:.2f}\n"
            f"— Остаток: ${remaining:.2f}"
        )
    except Exception as e:
        await update.message.reply_text(f"Ошибка при получении квоты: {format_exc(e)}")

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return

    message = update.message
    chat = update.effective_chat
    user = update.effective_user
    user_id = user.id

    raw_text = message.text or ""
    user_input = raw_text.replace(f"@{BOT_USERNAME}", "").strip()

    logger.info(f"[{user.id}] @{user.username or 'no_username'} - TEXT: {user_input}")

    # --- Переключение режима через кнопки (только в приватке) ---
    if chat.type == "private":
        if user_input == WEB_BUTTON:
            user_modes[user_id] = "web"
            await message.reply_text(
                "✅ Режим: 🌐 веб-поиск.\nПросто напиши запрос, я сначала схожу в интернет.",
                reply_markup=main_keyboard,
            )
            return

        if user_input == CHAT_BUTTON:
            user_modes[user_id] = "chat"
            await message.reply_text(
                "✅ Режим: 💬 обычный чат.\nОтветы только от модели без интернета.",
                reply_markup=main_keyboard,
            )
            return

    # --- Если включён веб-режим → сразу идём в интернет ---
    if chat.type == "private" and user_modes[user_id] == "web":
        await do_web_search(user_input, update, context)
        return

    # --- Reply на сообщение с картинкой (от бота или от любого пользователя) → vision, а не обычный чат ---
    replied = message.reply_to_message
    replied_image = _extract_image_source(replied) if replied else None
    if replied_image is not None:
        prompt_text = user_input or "Что на этой картинке?"
        logger.info(f"[{user.id}] @{user.username or 'no_username'} - REPLY TO PHOTO: {prompt_text!r}")
        try:
            await _typing(update, context)
            image_b64 = await _download_image_b64(replied_image)
            answer_text = await _ask_vision(prompt_text, image_b64)

            logger.info(f"[BOT -> {user.id}] Ответ (REPLY PHOTO): {answer_text}")
            await _send_long(message, answer_text)
            _remember(chat, user_id, prompt_text, answer_text)

        except Exception as e:
            logger.exception("handle_text reply-to-photo error")
            await message.reply_text(f"❌ Ошибка при обработке изображения: {format_exc(e)}")
        return

    # --- Reply на сообщение с документом → вопрос по документу ---
    replied_doc = _extract_document(replied)
    if replied_doc is not None:
        await _answer_document(update, context, replied_doc, user_input or DOC_DEFAULT_PROMPT)
        return

    # --- Ссылки в сообщении (или в сообщении, на которое ответили) → пересказ/ответ по странице ---
    urls = _find_urls(user_input)
    question = _URL_RE.sub("", user_input).strip()
    # Ссылки из reply берём только с чужих сообщений: у ответов бота есть «Источники»,
    # и reply «подробнее» на них должен продолжать диалог, а не пересказывать источники.
    replied_from_bot = bool(
        replied is not None and replied.from_user
        and (replied.from_user.username or "").lower() == BOT_USERNAME.lower()
    )
    if not urls and replied is not None and not replied_from_bot:
        urls = _find_urls(replied.text or replied.caption or "")
        question = user_input
    if urls:
        logger.info(f"[{user.id}] @{user.username or 'no_username'} - LINKS: {urls} Q: {question!r}")
        try:
            await _typing(update, context)
            answer_text = await link_answer(question, urls)
            logger.info(f"[BOT -> {user.id}] Ответ (LINK): {answer_text}")
            await _send_long(message, answer_text)
            _remember(chat, user_id, user_input, answer_text)
        except Exception as e:
            logger.exception("handle_text link error")
            await message.reply_text(f"❌ Ошибка при обработке ссылки: {format_exc(e)}")
        return

    # --- Обычный GPT-ответ ---
    messages = []

    # 1) ГРУППЫ: если это reply на сообщение бота — добавим предыдущий ответ как контекст
    if chat.type in ("group", "supergroup") and message.reply_to_message:
        reply_msg = message.reply_to_message
        if reply_msg.from_user and reply_msg.from_user.username == BOT_USERNAME:
            prev_text = reply_msg.text or ""
            if prev_text:
                # это сообщение бота → роль assistant
                messages.append({"role": "assistant", "content": prev_text})

    # 2) ПРИВАТНЫЕ ЧАТЫ: индивидуальный контекст ТОЛЬКО для админов
    messages.extend(_build_messages(chat, user_id, user_input))

    try:
        await _typing(update, context)
        answer_text = await _stream_reply(message, messages)
        logger.info(f"[BOT -> {user.id}] Ответ: {answer_text}")
        _remember(chat, user_id, user_input, answer_text)

    except Exception as e:
        logger.exception("handle_text error")
        await message.reply_text(f"❌ Ошибка: {format_exc(e)}")


async def do_web_search(user_input: str, update: Update, context):
    message = update.message
    chat = update.effective_chat
    user = update.effective_user

    logger.info(f"[{user.id}] @{user.username or 'no_username'} - WEB TEXT: {user_input}")

    try:
        await _typing(update, context)
        answer_text = await web_search_answer(user_input)

        logger.info(f"[BOT -> {user.id}] Ответ (WEB): {answer_text}")
        await _send_long(message, answer_text)
        _remember(chat, user.id, user_input, answer_text)

    except Exception as e:
        logger.exception("do_web_search error")
        await message.reply_text(f"❌ Ошибка веб-поиска: {format_exc(e)}")

async def search_web(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/web <запрос> и /search <запрос> — разовый поиск в интернете."""
    if not is_allowed(update):
        return

    query = " ".join(context.args or []).strip()
    if not query:
        await update.message.reply_text("⚠️ Укажи запрос после команды: /web <текст>")
        return

    await do_web_search(query, update, context)


async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return

    message = update.message
    user = update.effective_user
    chat = update.effective_chat
    user_id = user.id

    logger.info(f"[{user.id}] @{user.username or 'no_username'} - VOICE: получено голосовое сообщение")
    try:
        await _typing(update, context)

        # 1. Скачиваем голосовое в память. API транскрибации сам понимает ogg/opus —
        #    конвертация через pydub/ffmpeg не нужна.
        voice_file = await message.voice.get_file()
        ogg_bytes = bytes(await voice_file.download_as_bytearray())

        # 2. Распознаём речь
        transcript = await client.audio.transcriptions.create(
            model=TRANSCRIBE_MODEL,
            file=("voice.ogg", ogg_bytes),
        )
        text = transcript.text.strip()
        logger.info(f"[{user.id}] - VOICE TEXT: {text}")

        # 3. Отвечаем GPT (стримингом)
        answer_text = await _stream_reply(
            message,
            _build_messages(chat, user_id, text),
            prefix=f"🗣️ Ты сказал: {text}\n\n🤖 ",
        )
        logger.info(f"[BOT -> {user.id}] Ответ: {answer_text}")
        _remember(chat, user_id, text, answer_text)

    except Exception as e:
        logger.exception("handle_voice error")
        await message.reply_text(f"❌ Ошибка при обработке голосового: {format_exc(e)}")

def _extract_image_source(msg):
    """Фото или картинка-документ у сообщения msg, с которых можно вызвать get_file(). Иначе None."""
    if msg is None:
        return None
    if msg.photo:
        return msg.photo[-1]
    if msg.document and (msg.document.mime_type or "").startswith("image/"):
        return msg.document
    return None

async def _download_image_b64(image_source) -> str:
    tg_file = await image_source.get_file()
    file_bytes = await tg_file.download_as_bytearray()
    return base64.b64encode(bytes(file_bytes)).decode("utf-8")

async def _ask_vision(prompt_text: str, image_b64: str) -> str:
    messages = [{
        "role": "user",
        "content": [
            {"type": "text", "text": prompt_text},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}},
        ],
    }]
    resp = await client.chat.completions.create(model=VISION_MODEL, messages=messages)
    return resp.choices[0].message.content

async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return

    message = update.message
    chat = update.effective_chat
    user = update.effective_user

    caption = (message.caption or "").strip()
    prompt_text = caption or "Что на этой картинке?"

    logger.info(f"[{user.id}] @{user.username or 'no_username'} - PHOTO: caption={caption!r}")

    try:
        await _typing(update, context)
        image_b64 = await _download_image_b64(_extract_image_source(message))
        answer_text = await _ask_vision(prompt_text, image_b64)

        logger.info(f"[BOT -> {user.id}] Ответ (PHOTO): {answer_text}")
        await _send_long(message, answer_text)
        _remember(chat, user.id, prompt_text, answer_text)

    except Exception as e:
        logger.exception("handle_photo error")
        await message.reply_text(f"❌ Ошибка при обработке изображения: {format_exc(e)}")

class UnsupportedDocument(Exception):
    pass

def _extract_document(msg):
    """Документ (не картинка) у сообщения msg, иначе None."""
    if msg is None or not getattr(msg, "document", None):
        return None
    if (msg.document.mime_type or "").startswith("image/"):
        return None
    return msg.document

def _docx_text(data: bytes) -> str:
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        if z.getinfo("word/document.xml").file_size > MAX_DOCX_XML:
            raise UnsupportedDocument("документ слишком большой")
        root = ET.fromstring(z.read("word/document.xml"))
    return "\n".join("".join(t.text or "" for t in p.iter(ns + "t")) for p in root.iter(ns + "p"))

def _document_part(filename: str, mime: str, data: bytes) -> dict:
    """Байты файла → часть input для Responses API. PDF отдаём модели как есть
    (она видит и текст, и картинки страниц), остальное — как извлечённый текст."""
    ext = os.path.splitext(filename.lower())[1]
    if ext == ".pdf" or mime == "application/pdf":
        b64 = base64.b64encode(data).decode("ascii")
        return {"type": "input_file", "filename": filename, "file_data": f"data:application/pdf;base64,{b64}"}
    if ext == ".docx":
        text = _docx_text(data)
    elif ext in TEXT_EXTS or mime.startswith("text/"):
        text = data.decode("utf-8", errors="replace")
    else:
        raise UnsupportedDocument("поддерживаются PDF, DOCX и текстовые файлы")
    if len(text) > MAX_DOC_CHARS:
        text = text[:MAX_DOC_CHARS] + "\n\n[…документ обрезан…]"
    return {"type": "input_text", "text": f"Содержимое файла {filename}:\n\n{text}"}

async def _ask_document(prompt_text: str, part: dict) -> str:
    """Тот же VISION_MODEL, что и для картинок: PDF модель читает в т.ч. как изображения страниц."""
    resp = await client.responses.create(
        model=VISION_MODEL,
        input=[{"role": "user", "content": [part, {"type": "input_text", "text": prompt_text}]}],
    )
    return resp.output_text

async def _answer_document(update: Update, context, doc, prompt_text: str):
    message = update.message
    user = update.effective_user
    filename = doc.file_name or "file"
    logger.info(f"[{user.id}] @{user.username or 'no_username'} - DOCUMENT {filename!r}: {prompt_text!r}")

    if doc.file_size and doc.file_size > TG_DOWNLOAD_LIMIT:
        await message.reply_text("❌ Файл больше 20 МБ — Telegram не даёт ботам скачивать такие.")
        return
    try:
        await _typing(update, context)
        tg_file = await doc.get_file()
        data = bytes(await tg_file.download_as_bytearray())
        part = _document_part(filename, doc.mime_type or "", data)
        answer_text = await _ask_document(prompt_text, part)

        logger.info(f"[BOT -> {user.id}] Ответ (DOCUMENT): {answer_text}")
        await _send_long(message, answer_text)
        _remember(update.effective_chat, user.id, f"{prompt_text} [файл {filename}]", answer_text)

    except UnsupportedDocument as e:
        await message.reply_text(f"❌ Не могу прочитать {filename}: {e}.")
    except Exception as e:
        logger.exception("document error")
        await message.reply_text(f"❌ Ошибка при обработке документа: {format_exc(e)}")

async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    caption = (update.message.caption or "").replace(f"@{BOT_USERNAME}", "").strip()
    await _answer_document(update, context, update.message.document, caption or DOC_DEFAULT_PROMPT)

async def handle_unsupported(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    user = update.effective_user
    kind = type(update.message.effective_attachment)
    caption = update.message.caption or "(без подписи)"

    logger.info(f"[{user.id}] @{user.username or 'no_username'} - UNSUPPORTED: {kind} - Caption: {caption}")
    await update.message.reply_text("❌ Извините, я пока не умею обрабатывать такие файлы и вложения.")


async def reset(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update):
        return
    user_id = update.effective_user.id
    if update.effective_chat.type == "private":
        user_histories.pop(user_id, None)
        await update.message.reply_text("🧹 Контекст очищен.")

async def error_handler(update, context):
    logger.error("Unhandled error", exc_info=context.error)

# --------------------
# Main
# --------------------
def main():
    init_env()
    app = ApplicationBuilder().token(TELEGRAM_TOKEN).build()

    # Команды
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("model", set_model))
    app.add_handler(CommandHandler("quota", quota))
    app.add_handler(CommandHandler("reset", reset))
    app.add_handler(CommandHandler(["web", "search"], search_web))

    # Сообщения. UpdateType.MESSAGE — только новые сообщения, без edited_message
    # (у отредактированных update.message == None).
    new_msg = filters.UpdateType.MESSAGE
    app.add_handler(MessageHandler(new_msg & filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_handler(MessageHandler(new_msg & filters.VOICE, handle_voice))
    app.add_handler(MessageHandler(new_msg & (filters.PHOTO | Document.IMAGE), handle_photo))
    app.add_handler(MessageHandler(new_msg & Document.ALL & ~Document.IMAGE, handle_document))
    app.add_handler(MessageHandler(new_msg & filters.VIDEO, handle_unsupported))

    app.add_error_handler(error_handler)

    logger.info(f"GPT-бот запущен! Текущая модель: {current_model}")
    app.run_polling()

if __name__ == "__main__":
    main()
