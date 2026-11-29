"""A deployment that is missing something says so at start-up, by name.

Cause: the hardening removed the built-in catalogue URL and estate hosts. A
`.env` written before it still started and still reported ready, and every
call then lost its search or its price, stock, offers and EMI without a word.
"""

from __future__ import annotations

import logging

import pytest
from fastapi.testclient import TestClient

from src.config import Config, load
from src.web.app import create_app
from src.web.services.preflight import (
    ESTATE_HOSTS,
    looks_like_placeholder,
    missing_estate_hosts,
    problems,
    voice_path,
)

# Every variable these tests might set or must not inherit from the machine
# running them.
_TOUCHED = (
    "API_ENV",
    "ESTATE_API_ENV",
    "ESTATE_BACKEND",
    "APP_MODE",
    "LIVE_VOICE",
    "VOICE_ROUTE_B",
    "VOICE_ROUTE_A",
    "VOICE_GEMINI_ONLY",
    "CASCADE",
    "XAI_API_KEY",
    "GROQ_API_KEY",
    "CATALOGUE_URL",
    "CATALOGUE_TOKEN",
    "TYPESENSE_API_HOST",
    "TYPESENSE_API_KEY",
    "WIDGET_DEMO_CATALOGUE",
    "PIM_ACCESS_TOKEN",
    "OFFERS_API_KEY",
    "CI_AUTH_TOKEN",
    *ESTATE_HOSTS,
    *("PROD_" + name for name in ESTATE_HOSTS),
)

SECRET = "sentinel-value-that-must-never-be-printed"


def settings_for(monkeypatch, **env: str) -> Config:
    for name in _TOUCHED:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return load("development")


# The owner's layout on 2026-11-27: production, credentials present, and not
# one host - which the hardening had stopped supplying.
OWNER = {
    "API_ENV": "production",
    "TYPESENSE_API_HOST": "https://catalogue.example/search",
    "TYPESENSE_API_KEY": SECRET,
    "PROD_PIM_ACCESS_TOKEN": SECRET,
    "PROD_OFFERS_API_KEY": SECRET,
    "PROD_CI_AUTH_TOKEN": SECRET,
}


def all_hosts(prefix: str) -> dict[str, str]:
    return {prefix + name: "https://service.example/base" for name in ESTATE_HOSTS}


# -- the example file's filler ------------------------------------------------


@pytest.mark.parametrize(
    "value",
    ["your-key-here", "your-xai-key-here", "YOUR_KEY_HERE", "<paste key>", "changeme"],
)
def test_the_example_files_filler_is_not_a_key(value):
    assert looks_like_placeholder(value)


@pytest.mark.parametrize(
    "value",
    ["", "test-key-not-real", "AIzaSyA1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q", "offline"],
)
def test_a_real_looking_key_or_nothing_is_not_a_placeholder(value):
    assert not looks_like_placeholder(value)


# -- estate hosts, spelled the way they are read -------------------------------


def test_the_owners_layout_reports_every_host_as_missing_with_its_prod_name(
    monkeypatch,
):
    settings = settings_for(monkeypatch, **OWNER)
    assert missing_estate_hosts(settings) == [
        "PROD_PIM_HOST",
        "PROD_OFFERS_HOST",
        "PROD_CI_HOST",
        "PROD_EMI_HOST",
        "PROD_REVIEWS_HOST",
    ]


def test_prod_prefixed_hosts_clear_the_report(monkeypatch):
    settings = settings_for(monkeypatch, **OWNER, **all_hosts("PROD_"))
    assert missing_estate_hosts(settings) == []


def test_an_unprefixed_host_is_not_a_fallback_under_production(monkeypatch):
    """The trap. With API_ENV set the unprefixed names belong to staging, so
    setting PIM_HOST on a production deploy does nothing, and the estate's own
    message ("set PIM_HOST") sends you to exactly that."""
    settings = settings_for(monkeypatch, **OWNER, **all_hosts(""))
    assert len(missing_estate_hosts(settings)) == len(ESTATE_HOSTS)


def test_staging_names_have_no_prefix(monkeypatch):
    settings = settings_for(monkeypatch, ESTATE_API_ENV="stage")
    assert missing_estate_hosts(settings) == list(ESTATE_HOSTS)


@pytest.mark.parametrize("backend", ["off", "worker"])
def test_only_the_in_process_backend_needs_hosts_here(monkeypatch, backend):
    settings = settings_for(monkeypatch, **OWNER, ESTATE_BACKEND=backend)
    assert missing_estate_hosts(settings) == []


# -- the sentences ------------------------------------------------------------


def test_the_log_names_what_is_missing_and_never_a_value(monkeypatch):
    settings = settings_for(monkeypatch, **OWNER, GEMINI_API_KEY="your-key-here")
    said = " ".join(problems(settings))
    assert "GEMINI_API_KEY is still the example value" in said
    assert "PROD_PIM_HOST" in said and "PROD_REVIEWS_HOST" in said
    assert SECRET not in said
    assert "catalogue.example" not in said


def test_a_filled_in_deployment_has_nothing_to_report(monkeypatch):
    settings = settings_for(monkeypatch, **OWNER, **all_hosts("PROD_"))
    assert problems(settings) == []


def test_no_catalogue_is_reported_unless_the_demo_one_is_standing_in(monkeypatch):
    bare = settings_for(monkeypatch)
    assert any("No product catalogue" in line for line in problems(bare))
    demo = settings_for(monkeypatch, WIDGET_DEMO_CATALOGUE="1")
    assert not any("No product catalogue" in line for line in problems(demo))


def test_route_b_hearing_through_gemini_is_said_unless_it_was_asked_for(monkeypatch):
    unplanned = settings_for(monkeypatch, LIVE_VOICE="1", VOICE_ROUTE_B="1")
    assert any("Gemini transcribes" in line for line in problems(unplanned))
    chosen = settings_for(
        monkeypatch, LIVE_VOICE="1", VOICE_ROUTE_B="1", VOICE_GEMINI_ONLY="1"
    )
    assert not any("Gemini transcribes" in line for line in problems(chosen))
    keyed = settings_for(
        monkeypatch, LIVE_VOICE="1", VOICE_ROUTE_B="1", XAI_API_KEY="x"
    )
    assert not any("Gemini transcribes" in line for line in problems(keyed))


# -- which call the tab will place ---------------------------------------------


def test_voice_is_off_until_it_is_turned_on(monkeypatch):
    """The example file said the opposite, so a copy of it had no voice."""
    assert voice_path(settings_for(monkeypatch)) == "off"
    assert voice_path(settings_for(monkeypatch, LIVE_VOICE="1")) == "native"
    both = settings_for(monkeypatch, LIVE_VOICE="1", VOICE_ROUTE_B="1")
    assert voice_path(both) == "cascade"
    assert (
        voice_path(settings_for(monkeypatch, LIVE_VOICE="1", CASCADE="1")) == "cascade"
    )


def test_a_widget_process_has_no_voice_whatever_the_flag_says(monkeypatch):
    settings = settings_for(monkeypatch, APP_MODE="widget", LIVE_VOICE="1")
    assert voice_path(settings) == "off"


# -- start-up and /readyz -------------------------------------------------------


def test_start_up_logs_each_problem_once_as_a_warning(monkeypatch, caplog):
    settings = settings_for(monkeypatch, **OWNER)
    with caplog.at_level(logging.INFO, logger="src.web.app"):
        create_app(settings)
    config_lines = [r for r in caplog.records if r.getMessage().startswith("config:")]
    assert config_lines and all(r.levelno == logging.WARNING for r in config_lines)
    assert any("PROD_PIM_HOST" in r.getMessage() for r in config_lines)
    assert any(r.getMessage() == "voice: off" for r in caplog.records)
    assert SECRET not in caplog.text


def test_readyz_does_not_call_an_unfilled_example_ready(monkeypatch):
    settings = settings_for(monkeypatch, GEMINI_API_KEY="your-key-here")
    with TestClient(create_app(settings)) as client:
        body = client.get("/readyz").json()
    assert body["checks"]["model_key"] is False
    assert body["ready"] is False


def test_readyz_reports_the_voice_path_and_hosts_without_naming_them(monkeypatch):
    settings = settings_for(monkeypatch, **OWNER, LIVE_VOICE="1", VOICE_ROUTE_B="1")
    with TestClient(create_app(settings)) as client:
        body = client.get("/readyz").json()
    assert body["voice"] == "cascade"
    assert body["estate_hosts"] is False
    # The names are for the log. A public health check says only that some
    # are absent.
    assert "_HOST" not in str(body)
    assert SECRET not in str(body)
    # `checks` is pinned by test_http_surface; these sit beside it.
    assert set(body["checks"]) == {"model_key", "catalogue", "estate"}


def test_hosts_that_are_set_make_readyz_say_so(monkeypatch):
    settings = settings_for(monkeypatch, **OWNER, **all_hosts("PROD_"))
    with TestClient(create_app(settings)) as client:
        assert client.get("/readyz").json()["estate_hosts"] is True
