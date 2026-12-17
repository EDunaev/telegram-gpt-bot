import pytest
from types import SimpleNamespace
from unittest.mock import MagicMock

import gpt_bot
from gpt_bot import _split_text, _stream_reply, is_allowed, ADMINS, TG_LIMIT


class SentMessage:
    def __init__(self, text):
        self.text = text
        self.edits = []

    async def edit_text(self, text, **kwargs):
        self.text = text
        self.edits.append(text)


class FakeMessage:
    def __init__(self):
        self.sent = []

    async def reply_text(self, text, **kwargs):
        m = SentMessage(text)
        self.sent.append(m)
        return m


def _chunk(text):
    return SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=text))])


class FakeStream:
    def __init__(self, pieces):
        self._pieces = pieces

    def __aiter__(self):
        async def gen():
            for p in self._pieces:
                yield _chunk(p)
        return gen()


class FakeCompletions:
    def __init__(self, pieces):
        self.pieces = pieces
        self.kwargs = None

    async def create(self, **kwargs):
        self.kwargs = kwargs
        return FakeStream(self.pieces)


def _fake_client(monkeypatch, pieces):
    completions = FakeCompletions(pieces)
    monkeypatch.setattr(gpt_bot, "client", SimpleNamespace(chat=SimpleNamespace(completions=completions)))
    monkeypatch.setattr(gpt_bot, "current_model", "test-model")
    return completions


def test_split_text_short():
    assert _split_text("привет") == ["привет"]


def test_split_text_long_prefers_newline():
    text = "a" * 3000 + "\n" + "b" * 3000
    parts = _split_text(text)
    assert parts == ["a" * 3000, "b" * 3000]
    assert all(len(p) <= TG_LIMIT for p in parts)


def test_split_text_without_newlines():
    parts = _split_text("x" * 10000)
    assert [len(p) for p in parts] == [4096, 4096, 1808]


def test_split_text_is_stable_while_growing():
    base = "a" * 3000 + "\n" + "b" * 3000
    assert _split_text(base)[0] == _split_text(base + "c" * 500)[0]


@pytest.mark.asyncio
async def test_stream_reply_collects_answer(monkeypatch):
    completions = _fake_client(monkeypatch, ["При", "вет", "!"])
    msg = FakeMessage()
    answer = await _stream_reply(msg, [{"role": "user", "content": "hi"}])
    assert answer == "Привет!"
    assert completions.kwargs["stream"] is True
    assert completions.kwargs["model"] == "test-model"
    assert len(msg.sent) == 1
    assert msg.sent[0].text == "Привет!"


@pytest.mark.asyncio
async def test_stream_reply_splits_long_answer(monkeypatch):
    monkeypatch.setattr(gpt_bot, "STREAM_EDIT_INTERVAL", 0)
    _fake_client(monkeypatch, ["a" * 3000, "\n", "b" * 3000])
    msg = FakeMessage()
    answer = await _stream_reply(msg, [], prefix="🤖 ")
    assert len(answer) == 6001
    assert [m.text for m in msg.sent] == ["🤖 " + "a" * 3000, "b" * 3000]
    assert all(len(m.text) <= TG_LIMIT for m in msg.sent)


@pytest.mark.asyncio
async def test_stream_reply_empty_answer(monkeypatch):
    _fake_client(monkeypatch, [])
    msg = FakeMessage()
    assert await _stream_reply(msg, []) == ""
    assert msg.sent[0].text == "(пустой ответ)"


def test_is_allowed_edited_message_does_not_crash():
    update = SimpleNamespace(
        message=None,
        effective_user=SimpleNamespace(id=list(ADMINS)[0]),
        effective_chat=SimpleNamespace(id=1, type="private"),
    )
    assert not is_allowed(update)


@pytest.mark.asyncio
async def test_handle_voice_sends_ogg_and_saves_full_history(monkeypatch):
    admin = list(ADMINS)[0]
    _fake_client(monkeypatch, ["Ответ"])

    async def fake_transcribe(**kwargs):
        assert kwargs["file"] == ("voice.ogg", b"OGG")
        return SimpleNamespace(text=" вопрос ")

    gpt_bot.client.audio = SimpleNamespace(transcriptions=SimpleNamespace(create=fake_transcribe))
    gpt_bot.user_histories.pop(admin, None)

    async def download():
        return bytearray(b"OGG")

    async def get_file():
        return SimpleNamespace(download_as_bytearray=download)

    msg = FakeMessage()
    msg.text = None
    msg.caption = None
    msg.reply_to_message = None
    msg.voice = SimpleNamespace(get_file=get_file)
    update = SimpleNamespace(
        message=msg,
        effective_user=SimpleNamespace(id=admin, username="u"),
        effective_chat=SimpleNamespace(id=admin, type="private"),
    )

    await gpt_bot.handle_voice(update, MagicMock())

    assert msg.sent[0].text == "🗣️ Ты сказал: вопрос\n\n🤖 Ответ"
    assert list(gpt_bot.user_histories[admin]) == [
        {"role": "user", "content": "вопрос"},
        {"role": "assistant", "content": "Ответ"},
    ]
