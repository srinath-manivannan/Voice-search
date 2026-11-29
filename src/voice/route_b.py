"""Route B inside the cascade: deterministic lines, then a bounded model.

Route C answers from the words already in the utterance and does not call a
model - where it has an answer. Where it has none, and a paid route is on,
the same text goes to the flash-lite session the cascade already uses.
Spoken lines are remembered by a hash of the text so an identical sentence
is replayed instead of synthesised again.

Native live audio stays on Route A, and only when this route is off.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from typing import Any

from src.guided.speech_cache import cache_key
from src.voice.events import AudioOut, TurnComplete, TurnInterrupted
from src.voice.router import choose
from src.voice.usage import TurnUsage

log = logging.getLogger(__name__)


# Said when nothing paid may answer and Route C has no answer of its own.
# English, and the same whatever was asked, which is why it is the last
# resort and not the reply to a shopper who has just named a budget.
NO_PAID_ROUTE = (
    "Share a budget and the one thing that matters most, "
    "and I will shortlist products, offers and store availability."
)


def deterministic_reply(text: str) -> str | None:
    """What Route C can say without a model, or None when that is nothing.

    No model, no catalogue call, no retailer name. Today the only utterance
    it can answer is an empty one. A budget, a brand, "is it in stock" and
    "the first one" all need the shortlist or the catalogue, and this route
    holds neither, so it says so by returning None rather than by answering
    with a sentence that ignores the question.
    """
    if not (text or "").strip():
        return "Tell me what you are looking for."
    return None


class RoutedBrain:
    """Pick Route C or the bounded text model for one utterance.

    Route C is tried first and answers only what it actually can. The rest
    goes to the bounded model whenever a paid route is on - including the
    turns the router calls deterministic, because "deterministic" there
    means "should not need a model", not "this file can answer it".

    The first version answered every such turn with `NO_PAID_ROUTE`. On a
    Route B call that was nearly all of them: "a Samsung phone under 20000",
    "is it in stock", "EMI for the first one" and every sentence in Tamil
    script got the same English line, with no search behind it, and only
    "which is better" and "compare" ever reached the model.
    """

    def __init__(self, inner: Any, *, route_b: bool, route_a: bool) -> None:
        self._inner = inner
        self._route_b = route_b
        self._route_a = route_a

    @property
    def usage(self) -> Any:
        return self._inner.usage

    def remember(self, context: str) -> None:
        self._inner.remember(context)

    async def send(self, text: str) -> AsyncIterator[str]:
        route = choose(text, route_b=self._route_b, route_a=self._route_a)
        if route == "C":
            line = deterministic_reply(text)
            if line is None and not (self._route_b or self._route_a):
                line = NO_PAID_ROUTE
            if line is not None:
                yield line
                return
        async for delta in self._inner.send(text):
            yield delta


class HashCachedMouth:
    """Replay a line whose text hash was spoken earlier in this call.

    The first time, audio is streamed from the inner mouth and stored.
    The next identical line is the stored PCM, with no new synthesis.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self._pcm: dict[str, list[bytes]] = {}
        self._key = ""
        self._buf: list[bytes] = []
        self._out: asyncio.Queue[Any] = asyncio.Queue()
        self._pump: asyncio.Task[None] | None = None

    async def __aenter__(self) -> HashCachedMouth:
        await self._inner.__aenter__()
        self._pump = asyncio.create_task(self._forward(), name="route-b-mouth")
        return self

    async def __aexit__(self, *exc: Any) -> None:
        if self._pump is not None:
            self._pump.cancel()
        await self._inner.__aexit__(*exc)

    async def say(self, text: str) -> None:
        key = cache_key("route-b", text)
        saved = self._pcm.get(key)
        if saved is not None:
            for pcm in saved:
                await self._out.put(AudioOut(turn_id=0, pcm=pcm))
            await self._out.put(
                TurnComplete(turn_id=0, usage=TurnUsage(), first_audio_ms=0.0)
            )
            return
        self._key = key
        self._buf = []
        await self._inner.say(text)

    async def send_audio(self, pcm: bytes) -> None:
        await self._inner.send_audio(pcm)

    async def events(self) -> AsyncIterator[Any]:
        while True:
            yield await self._out.get()

    async def _forward(self) -> None:
        try:
            async for event in self._inner.events():
                if self._key and isinstance(event, AudioOut) and event.pcm:
                    self._buf.append(event.pcm)
                if self._key and isinstance(event, (TurnComplete, TurnInterrupted)):
                    if self._buf:
                        self._pcm[self._key] = list(self._buf)
                    self._buf = []
                    self._key = ""
                await self._out.put(event)
        except asyncio.CancelledError:
            raise
        except Exception as failed:  # noqa: BLE001
            log.info("route B mouth stopped: %s", type(failed).__name__)
