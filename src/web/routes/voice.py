"""WS /ws - one browser voice call.

Accept, rate-limit, hand to the service, and close the socket when the call
is over. Everything the call DOES is in `src/web/services/voice_call.py`.
"""

from __future__ import annotations

import contextlib
import logging

from fastapi import FastAPI, WebSocket

from src.config import Config
from src.web.ratelimit import RateLimiter
from src.web.services.voice_call import VoiceCall

log = logging.getLogger(__name__)

# 1008 is "policy violation", which is what a refused call is. Closing with a
# reason means the page can say why instead of showing a dead line.
POLICY_VIOLATION = 1008


def install(app: FastAPI, settings: Config) -> None:
    limiter = RateLimiter(max_per_minute=settings.max_calls_per_minute)

    @app.websocket("/ws")
    async def conversation(websocket: WebSocket) -> None:
        if not settings.live_voice_enabled:
            # Switched off with LIVE_VOICE=0: the paid Live model is then not
            # reachable at all, and the tab runs the free Guided voice.
            await websocket.close(code=POLICY_VIOLATION, reason="live voice is off")
            return
        client = websocket.client.host if websocket.client else "unknown"
        allowed = limiter.allow(client)
        ledger = websocket.app.state.ledger
        # Accepted before either refusal below, so the page can show why. A
        # close before the handshake reaches a browser as a failed connection
        # with no code and no reason, and the page could only say "the call
        # ended before it started".
        await websocket.accept()
        if not allowed:
            log.warning(
                "call refused: %s is over %d a minute",
                client,
                settings.max_calls_per_minute,
            )
            await websocket.close(
                code=POLICY_VIOLATION,
                reason="Too many calls in a minute - please wait and try again",
            )
            return
        if not ledger.allows():
            # The day's paid ceiling is spent, and the free Guided call is
            # still there.
            await websocket.close(
                code=POLICY_VIOLATION,
                reason="Voice calls are paused for today - please use Guided",
            )
            return
        call = VoiceCall(websocket, settings, websocket.app.state.reporter)
        try:
            await call.run()
        finally:
            ledger.add(call.spent_inr)
            # Returning from this function does not close the socket: the
            # server keeps it open until the browser goes. So a call the
            # agent ended, a budget that stopped it and a model that fell
            # over all left the page on "End Call" with the microphone still
            # streaming. Close it, with the reason the page will show.
            # Suppressed because the browser may have closed it first.
            with contextlib.suppress(Exception):
                await websocket.close(code=call.ending.code, reason=call.ending.reason)
