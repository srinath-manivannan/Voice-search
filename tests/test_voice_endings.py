"""A voice call that ends on the server says so, and the socket closes.

The page used to be left on "End Call" with the microphone open. Returning
from a WebSocket handler does not close the socket, so a budget stop, a model
that fell over and an agent that said goodbye all looked, from the browser,
like a quiet line. Every test below is the same question asked of a different
way a call can end: does the page get told, and does the socket close?
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from src.config import load
from src.voice.budget import BudgetExceeded
from src.voice.cascade import CascadeSession
from src.voice.gemini_live import GeminiLiveSession
from src.voice.gemini_stt import GeminiEar
from src.voice.grok_stt import GrokEar
from src.voice.session import ConversationResult
from src.voice.trace import CallTrace
from src.voice.whisper import GroqWhisper
from src.web.app import create_app
from src.web.services.voice_call import (
    DROPPED,
    FINISHED,
    NOT_SET_UP,
    UNEXPECTED,
    WENT_WRONG,
    CallDropped,
    CallUnavailable,
    Ending,
    VoiceCall,
)
from tests.test_cascade import RATE, FakeBrain, FakeEar, FakeMouth


def _settings(monkeypatch, **env: str):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    monkeypatch.setenv("APP_MODE", "full")
    monkeypatch.setenv("LIVE_VOICE", "1")
    monkeypatch.setenv("VOICE_ROUTE_B", "1")
    monkeypatch.setenv("VOICE_ROUTE_A", "0")
    for name in ("XAI_API_KEY", "GROQ_API_KEY", "VOICE_GEMINI_ONLY", "CASCADE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return load("development")


@pytest.fixture(autouse=True)
def _quiet_call(monkeypatch, tmp_path):
    """No recording to play, and no trace files written into the repository."""
    monkeypatch.setattr(
        "src.web.services.voice_call.load_recording", lambda *_a, **_k: None
    )
    monkeypatch.setattr("src.web.services.voice_call.TRACES", tmp_path)


def _call(settings, socket: Any = None) -> VoiceCall:
    socket = socket or SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    return VoiceCall(socket, settings, None)  # type: ignore[arg-type]


# -- the socket is closed, over a real /ws -----------------------------------


def _until_closed(ws, seconds: float = 10.0) -> tuple[list[dict], dict]:
    """Everything the server sent, up to and including its close frame.

    On a thread with a deadline, so a server that never closes fails this
    test instead of hanging the suite - which is exactly the bug.
    """
    found: dict[str, Any] = {}

    def drain() -> None:
        texts: list[dict] = []
        while True:
            message = ws.receive()
            if message["type"] == "websocket.close":
                found["close"] = message
                break
            if message.get("text"):
                texts.append(json.loads(message["text"]))
        found["texts"] = texts

    thread = threading.Thread(target=drain, daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), "the server never closed the socket"
    return found["texts"], found["close"]


def _factory(model: type[CascadeSession] = CascadeSession, speak: bool = True):
    mouth = FakeMouth()
    if speak:

        async def say(text: str) -> None:
            mouth.said.append(text)
            mouth.speak_back(b"\x01\x00" * 40)

        mouth.say = say  # type: ignore[method-assign]

    def make(_tools, _listener):
        return model(
            FakeEar("a phone under twenty thousand"),
            FakeBrain("Two options are on screen."),
            mouth,
            rate=RATE,
            ear_timeout_s=1.0,
        )

    return make


def test_a_model_that_goes_quiet_ends_the_call_and_closes_the_socket(monkeypatch):
    """The Live API closing its socket mid-call used to end the call like a
    goodbye: no error, no count, and a page still saying "listening"."""

    class Gone(CascadeSession):
        async def _gone(self):
            return
            yield  # pragma: no cover - makes this an async generator

        def events(self):
            return self._gone()

    app = create_app(_settings(monkeypatch))
    app.state.cascade_factory = _factory(Gone)

    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        texts, close = _until_closed(ws)

    assert close["code"] == WENT_WRONG
    assert close["reason"] == DROPPED
    errors = [t for t in texts if t.get("type") == "error"]
    assert errors and errors[0]["message"] == DROPPED


def test_a_budget_stop_says_so_and_closes_the_socket_as_finished(monkeypatch):
    app = create_app(_settings(monkeypatch, MAX_SESSION_TURNS="1"))
    app.state.cascade_factory = _factory()

    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        texts, close = _until_closed(ws)

    ended = [t for t in texts if t.get("type") == "ended"]
    assert ended, "the page was never told the call was stopped"
    assert close["code"] == FINISHED
    # The reason on the close frame is the same sentence, for a page that
    # missed the message.
    assert close["reason"] == ended[0]["message"]
    assert not [t for t in texts if t.get("type") == "error"]


def test_a_call_that_cannot_open_says_voice_is_unavailable(monkeypatch):
    """No transcriber and no key: refused in words, not "ended unexpectedly"."""
    settings = dataclasses.replace(_settings(monkeypatch), gemini_api_key="")
    app = create_app(settings)

    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        texts, close = _until_closed(ws)

    assert close["code"] == WENT_WRONG
    assert close["reason"] == NOT_SET_UP
    assert any(t.get("type") == "error" and t["message"] == NOT_SET_UP for t in texts)


def test_any_other_failure_keeps_the_old_sentence(monkeypatch):
    class Falls(CascadeSession):
        async def end_of_speech(self):
            raise RuntimeError("boom")

        async def greet(self, text):
            raise RuntimeError("boom")

    app = create_app(_settings(monkeypatch))
    app.state.cascade_factory = _factory(Falls)

    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        _, close = _until_closed(ws)

    assert close["code"] == WENT_WRONG
    assert close["reason"] == UNEXPECTED


def test_a_refusal_for_too_many_calls_carries_its_reason(monkeypatch):
    """Closed before the handshake, the browser sees no code and no reason."""
    app = create_app(_settings(monkeypatch, MAX_CALLS_PER_MINUTE="1"))
    app.state.cascade_factory = _factory(speak=False)

    with TestClient(app) as client:
        with client.websocket_connect("/ws") as first:
            first.close()
        with client.websocket_connect("/ws") as second:
            message = second.receive()

    assert message["type"] == "websocket.close"
    assert message["code"] == 1008
    assert "Too many calls" in message["reason"]


# -- what ended the conversation, read off the finished task -----------------


class _Mic:
    """A socket that is silent until told the caller hung up."""

    def __init__(self) -> None:
        self.hung_up = asyncio.Event()
        self.app = SimpleNamespace(state=SimpleNamespace())

    async def receive(self) -> dict:
        await self.hung_up.wait()
        return {"type": "websocket.disconnect"}

    async def send_json(self, _data: Any) -> None:
        return None


class _Talking:
    def __init__(self, run) -> None:
        self._run = run
        self.trace = CallTrace()
        self.result = ConversationResult()

    async def run(self):
        return await self._run()


async def _ended_by(
    settings, run, *, goodbye: bool = False, hang_up_first: bool = False
):
    socket = _Mic()
    call = _call(settings, socket)
    call._talking = _Talking(run)  # type: ignore[assignment]
    call._said_goodbye = goodbye
    if hang_up_first:
        socket.hung_up.set()
    return await call._pump_until_either_ends()


@pytest.fixture
def settings(monkeypatch):
    return _settings(monkeypatch)


async def test_a_conversation_that_stops_without_a_goodbye_is_a_dropped_line(settings):
    async def returns():
        return None

    failure = await _ended_by(settings, returns)
    assert isinstance(failure, CallDropped)


async def test_a_goodbye_is_not_a_failure(settings):
    async def returns():
        return None

    assert await _ended_by(settings, returns, goodbye=True) is None


async def test_what_the_conversation_raised_is_handed_back_not_dropped(settings):
    boom = RuntimeError("boom")

    async def raises():
        raise boom

    assert await _ended_by(settings, raises) is boom


async def test_a_budget_stop_is_not_reported_as_a_failure(settings):
    async def stopped():
        raise BudgetExceeded("turn ceiling", "enough")

    assert await _ended_by(settings, stopped) is None


async def test_the_caller_hanging_up_is_not_a_failure(settings):
    async def forever():
        await asyncio.Event().wait()

    assert await _ended_by(settings, forever, hang_up_first=True) is None


def test_a_close_reason_can_never_be_too_long_for_a_close_frame():
    """123 bytes is the most a close frame can hold; one more and the frame,
    reason and code together, is refused."""
    ending = Ending(WENT_WRONG, "நன்றி " * 40)
    assert len(ending.reason.encode("utf-8")) <= 123
    ending.reason.encode("utf-8").decode("utf-8")  # still whole characters


# -- which ear a Route B call hears with -------------------------------------


def test_route_b_with_only_the_gemini_key_hears_through_gemini(monkeypatch):
    """The page's hint is LIVE_VOICE=1 and VOICE_ROUTE_B=1. Followed exactly,
    on a machine with no xAI or Groq key, that used to crash every call."""
    assert isinstance(_call(_settings(monkeypatch))._ear(), GeminiEar)


def test_an_xai_or_groq_key_still_wins_over_gemini(monkeypatch):
    xai = _settings(monkeypatch, XAI_API_KEY="x")
    assert isinstance(_call(xai)._ear(), GrokEar)
    groq = _settings(monkeypatch, GROQ_API_KEY="g")
    assert isinstance(_call(groq)._ear(), GroqWhisper)


def test_without_route_b_no_ear_is_invented(monkeypatch):
    settings = _settings(monkeypatch, VOICE_ROUTE_B="0")
    assert _call(settings)._ear() is None


def test_route_b_with_nothing_to_hear_with_says_what_is_missing(monkeypatch):
    settings = dataclasses.replace(_settings(monkeypatch), gemini_api_key="")
    call = _call(settings)
    with pytest.raises(CallUnavailable) as refused:
        call._model(SimpleNamespace())  # type: ignore[arg-type]
    # For the log, so the fix is in the sentence. The page gets NOT_SET_UP.
    assert "GEMINI_API_KEY" in str(refused.value)
    assert "XAI_API_KEY" in str(refused.value)


def test_the_native_voice_is_still_what_runs_without_route_b(monkeypatch):
    settings = _settings(monkeypatch, VOICE_ROUTE_B="0")
    model = _call(settings)._model(SimpleNamespace())  # type: ignore[arg-type]
    assert not isinstance(model, CascadeSession)
    assert type(model).__name__ == "RotatingLiveSession"
    assert GeminiLiveSession  # the class the native path is built from


# -- the page ----------------------------------------------------------------

APP_JS = (Path(__file__).resolve().parents[1] / "src/web/static/app.js").read_text()


def test_the_page_reads_what_the_server_says_when_it_ends_a_call():
    for message in ("'ended'", "'trace_saved'", "'error'"):
        assert f"case {message}" in APP_JS


def test_hanging_up_is_not_reported_as_the_call_failing():
    """stop() closes the socket itself. Left attached, onclose then ran for
    every hang-up and wrote "the call ended before it started"."""
    stop = APP_JS.split("function stop()")[1].split("\n}\n")[0]
    assert "state.socket.onclose = null" in stop
    assert "state.socket.close()" in stop


def test_a_server_close_always_releases_the_microphone():
    """The microphone is opened before the socket. A call refused at the door
    used to leave it, and its light, on."""
    onclose = APP_JS.split("state.socket.onclose =")[1].split("state.socket.onerror")[0]
    assert "stop();" in onclose
    assert "if (state.running)" not in onclose
