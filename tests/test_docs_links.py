import io
import zipfile
import pytest
from types import SimpleNamespace
from unittest.mock import MagicMock

import gpt_bot
from gpt_bot import (
    ADMINS, BOT_USERNAME, UnsupportedDocument,
    _document_part, _docx_text, _find_urls, handle_document, handle_text,
)

ADMIN = list(ADMINS)[0]


class FakeMessage:
    def __init__(self, text=None, caption=None, document=None, reply_to_message=None):
        self.text = text
        self.caption = caption
        self.document = document
        self.reply_to_message = reply_to_message
        self.replies = []

    async def reply_text(self, text, **kwargs):
        self.replies.append(text)


def make_update(msg, user_id=ADMIN, chat_type="private", chat_id=None):
    return SimpleNamespace(
        message=msg,
        effective_user=SimpleNamespace(id=user_id, username="u"),
        effective_chat=SimpleNamespace(id=chat_id or user_id, type=chat_type),
    )


def make_doc(name, data, mime="", size=None):
    async def download():
        return bytearray(data)

    async def get_file():
        return SimpleNamespace(download_as_bytearray=download)

    return SimpleNamespace(file_name=name, mime_type=mime, file_size=size or len(data), get_file=get_file)


def make_docx(paragraphs):
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    xml = f'<?xml version="1.0"?><w:document xmlns:w="{ns}"><w:body>{body}</w:body></w:document>'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", xml)
    return buf.getvalue()


# --- извлечение содержимого ---

def test_docx_text():
    assert _docx_text(make_docx(["Привет", "мир"])) == "Привет\nмир"


def test_document_part_pdf_is_input_file():
    part = _document_part("report.PDF", "", b"%PDF-1.4")
    assert part["type"] == "input_file"
    assert part["filename"] == "report.PDF"
    assert part["file_data"].startswith("data:application/pdf;base64,")


def test_document_part_text_and_truncation(monkeypatch):
    monkeypatch.setattr(gpt_bot, "MAX_DOC_CHARS", 5)
    part = _document_part("a.txt", "text/plain", "абвгдеё".encode())
    assert part["type"] == "input_text"
    assert part["text"].endswith("абвгд\n\n[…документ обрезан…]")


def test_document_part_unsupported():
    with pytest.raises(UnsupportedDocument):
        _document_part("movie.mkv", "video/x-matroska", b"...")


def test_find_urls_strips_punctuation():
    assert _find_urls("глянь https://example.com/a?b=1, и (https://x.org).") == [
        "https://example.com/a?b=1", "https://x.org",
    ]


# --- хендлеры ---

@pytest.mark.asyncio
async def test_handle_document_docx_uses_caption(monkeypatch):
    seen = {}

    async def fake_ask(prompt, part):
        seen["prompt"], seen["part"] = prompt, part
        return "Сводка"

    monkeypatch.setattr(gpt_bot, "_ask_document", fake_ask)
    msg = FakeMessage(caption="о чём это?", document=make_doc("a.docx", make_docx(["текст"])))
    await handle_document(make_update(msg), MagicMock())

    assert msg.replies == ["Сводка"]
    assert seen["prompt"] == "о чём это?"
    assert "текст" in seen["part"]["text"]


@pytest.mark.asyncio
async def test_handle_document_unsupported_type(monkeypatch):
    msg = FakeMessage(document=make_doc("a.exe", b"MZ", mime="application/octet-stream"))
    await handle_document(make_update(msg), MagicMock())
    assert "Не могу прочитать a.exe" in msg.replies[0]


@pytest.mark.asyncio
async def test_handle_document_too_big_not_downloaded():
    async def boom():
        raise AssertionError("не должен скачивать")

    doc = SimpleNamespace(file_name="big.pdf", mime_type="application/pdf",
                          file_size=gpt_bot.TG_DOWNLOAD_LIMIT + 1, get_file=boom)
    msg = FakeMessage(document=doc)
    await handle_document(make_update(msg), MagicMock())
    assert "20 МБ" in msg.replies[0]


@pytest.mark.asyncio
async def test_handle_document_ignores_unauthorized():
    msg = FakeMessage(document=make_doc("a.txt", b"x"))
    await handle_document(make_update(msg, user_id=999999), MagicMock())
    assert msg.replies == []


@pytest.mark.asyncio
async def test_reply_to_document_asks_document(monkeypatch):
    async def fake_ask(prompt, part):
        assert prompt == "какой итог?"
        return "Итог"

    monkeypatch.setattr(gpt_bot, "_ask_document", fake_ask)
    replied = FakeMessage(document=make_doc("a.txt", b"data"))
    replied.photo = None
    replied.from_user = SimpleNamespace(username="someone")
    msg = FakeMessage(text="какой итог?", reply_to_message=replied)
    await handle_text(make_update(msg), MagicMock())
    assert msg.replies == ["Итог"]


@pytest.mark.asyncio
async def test_text_with_link_goes_to_link_answer(monkeypatch):
    async def fake_link(question, urls):
        assert urls == ["https://example.com/news"]
        assert question == "в чём суть?"
        return "Суть"

    monkeypatch.setattr(gpt_bot, "link_answer", fake_link)
    msg = FakeMessage(text="https://example.com/news в чём суть?")
    await handle_text(make_update(msg), MagicMock())
    assert msg.replies == ["Суть"]


@pytest.mark.asyncio
async def test_group_reply_to_someones_link(monkeypatch):
    async def fake_link(question, urls):
        assert urls == ["https://example.com"]
        assert question == "о чём это?"
        return "Об этом"

    monkeypatch.setattr(gpt_bot, "link_answer", fake_link)
    replied = FakeMessage(text="смотрите https://example.com")
    replied.photo = None
    replied.from_user = SimpleNamespace(username="someone")
    msg = FakeMessage(text=f"@{BOT_USERNAME} о чём это?", reply_to_message=replied)
    update = make_update(msg, user_id=999999, chat_type="supergroup", chat_id=gpt_bot.CHAT_ID)
    await handle_text(update, MagicMock())
    assert msg.replies == ["Об этом"]


@pytest.mark.asyncio
async def test_reply_to_bot_answer_with_sources_is_normal_chat(monkeypatch):
    """Reply «подробнее» на ответ бота с «Источниками» — продолжение диалога, не пересказ ссылок."""
    async def fail_link(*a):
        raise AssertionError("не должен идти в link_answer")

    async def fake_stream(message, messages, prefix=""):
        await message.reply_text("Подробно")
        return "Подробно"

    monkeypatch.setattr(gpt_bot, "link_answer", fail_link)
    monkeypatch.setattr(gpt_bot, "_stream_reply", fake_stream)
    replied = FakeMessage(text="Ответ.\nИсточники:\nhttps://example.com")
    replied.photo = None
    replied.from_user = SimpleNamespace(username=BOT_USERNAME)
    msg = FakeMessage(text="подробнее", reply_to_message=replied)
    await handle_text(make_update(msg), MagicMock())
    assert msg.replies == ["Подробно"]
