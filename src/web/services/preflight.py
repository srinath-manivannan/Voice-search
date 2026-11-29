"""What a deployment is missing, said at start-up instead of on the first call.

The hardening that removed the built-in catalogue URL and estate hosts was
right to: a deploy should name its own services. What it left behind was a
failure with no sound. A `.env` written before it still starts, still reports
`ready`, and then every call quietly loses its search or its price, stock,
offers and EMI - and from the caller's chair that is "the voice is not
working".

So this says what is absent, once, in the log, in words that name the
variable to set. Names only, never values: a line here must be safe to paste
into a ticket.

Nothing in here stops the process. Whether a deployment may run without one
of these is its owner's call, not this file's.
"""

from __future__ import annotations

import re
from typing import Literal

from src.config import Config

# The five services the per-item estate reads a base URL for. Order is the
# order the agent uses them: price, offers, stock, EMI, reviews.
ESTATE_HOSTS = ("PIM_HOST", "OFFERS_HOST", "CI_HOST", "EMI_HOST", "REVIEWS_HOST")

# What the example file ships with. A non-empty string passes every "is a key
# set" check, so a copy of `.env.example` that was never filled in looked
# ready and was refused by the model on the first call.
_PLACEHOLDER = re.compile(
    r"^(your[-_ ].*|.*[-_ ]here|<.*>|changeme|x{3,})$", re.IGNORECASE
)

VoicePath = Literal["off", "native", "cascade"]


def looks_like_placeholder(value: str) -> bool:
    """The example's own filler, as opposed to nothing or a real credential."""
    return bool(_PLACEHOLDER.match((value or "").strip()))


def voice_path(settings: Config) -> VoicePath:
    """Which call the Voice Call tab will place with these settings."""
    if settings.app_mode == "widget" or not settings.live_voice_enabled:
        return "off"
    if settings.voice_route_b_enabled or settings.cascade_enabled:
        return "cascade"
    return "native"


def missing_estate_hosts(settings: Config) -> list[str]:
    """The estate host variables that are empty, spelled the way they are read.

    Under production they are read with a `PROD_` prefix, and an unprefixed
    one is not a fallback: with `API_ENV` set, unprefixed hosts belong to
    staging and are ignored. The estate's own message says "set PIM_HOST",
    which on a production deploy is the wrong variable, so the right name is
    said here.

    Only the in-process backend reads them. A deployed Worker holds its own,
    and `off` asks for none.
    """
    if (settings.estate_backend or "").strip().lower() != "inprocess":
        return []
    prefix = "PROD_" if settings.estate_api_env == "production" else ""
    return [
        prefix + name for name in ESTATE_HOSTS if not settings.estate_secrets.get(name)
    ]


def problems(settings: Config) -> list[str]:
    """One plain sentence per thing that is missing or will not work."""
    found: list[str] = []
    if looks_like_placeholder(settings.gemini_api_key):
        found.append(
            "GEMINI_API_KEY is still the example value, so every Gemini call "
            "(voice, chat and transcription) will be refused."
        )
    if not settings.catalogue_configured and not settings.widget_demo_catalogue:
        found.append(
            "No product catalogue is configured. Set CATALOGUE_URL and "
            "CATALOGUE_TOKEN (or TYPESENSE_API_HOST and TYPESENSE_API_KEY): "
            "without it the agent cannot search and Guided is off."
        )
    if hosts := missing_estate_hosts(settings):
        found.append(
            f"{', '.join(hosts)} not set: price in force, offers, stock, EMI "
            "and reviews will be reported as not checkable. There is no "
            "built-in host to fall back on."
        )
    if (
        voice_path(settings) == "cascade"
        and not settings.voice_gemini_only
        and not settings.xai_api_key
        and not settings.groq_api_key
    ):
        found.append(
            "VOICE_ROUTE_B is on with no XAI_API_KEY or GROQ_API_KEY, so "
            "Gemini transcribes the caller. Set VOICE_GEMINI_ONLY=1 to say "
            "that is intended."
        )
    return found
