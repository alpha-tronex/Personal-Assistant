"""FEATURES switch — default is WhatsApp bridge only; everything else 404s and never starts."""

from __future__ import annotations

import pytest

from app import config, main
from app.features import require_feature


@pytest.fixture
def whatsapp_only(settings, monkeypatch):
    monkeypatch.setattr(settings, "features", "whatsapp")
    return settings


def test_default_is_whatsapp_only(monkeypatch):
    monkeypatch.delenv("FEATURES", raising=False)
    s = config.Settings()
    assert s.feature_enabled("whatsapp")
    assert not s.feature_enabled("brief")
    assert not s.feature_enabled("projects")


@pytest.mark.parametrize("value", ["all", "ALL", "whatsapp, brief, projects"])
def test_everything_can_be_switched_back_on(settings, monkeypatch, value):
    monkeypatch.setattr(settings, "features", value)
    assert all(settings.feature_enabled(f) for f in config.FEATURE_NAMES)


def test_demo_keeps_its_sample_ui_but_never_whatsapp(settings, monkeypatch):
    monkeypatch.setattr(settings, "features", "whatsapp")
    monkeypatch.setattr(settings, "demo_mode", True)
    assert settings.feature_enabled("brief") and settings.feature_enabled("projects")
    monkeypatch.setattr(settings, "features", "")
    assert not settings.feature_enabled("whatsapp")


def test_unknown_feature_name_is_a_programming_error(settings):
    with pytest.raises(ValueError):
        settings.feature_enabled("gmail")
    with pytest.raises(ValueError):
        require_feature("gmail")


@pytest.mark.parametrize(
    "method,path",
    [
        ("post", "/run-now"),
        ("get", "/history"),
        ("get", "/reminders"),
        ("get", "/settings"),
        ("get", "/settings/flags"),
        ("get", "/channels"),
        ("get", "/projects"),
        ("get", "/reauth"),
    ],
)
def test_disabled_features_return_404(client, whatsapp_only, method, path):
    assert getattr(client, method)(path).status_code == 404


def test_whatsapp_and_health_still_work(client, whatsapp_only, monkeypatch):
    from app.routers import whatsapp as wa

    monkeypatch.setattr(wa, "send_telegram_message", lambda text: None)
    assert client.get("/healthz").status_code == 200
    r = client.post("/whatsapp/silence-alert", json={"silent_for_hours": 6})
    assert r.status_code == 202


def test_root_shows_a_plain_page_instead_of_the_settings_redirect(client, whatsapp_only):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 200 and "Only the WhatsApp bridge" in r.text


def test_background_jobs_start_only_the_telegram_poller(whatsapp_only, monkeypatch):
    started = []
    monkeypatch.setattr(main, "init_db", lambda: None)
    monkeypatch.setattr(main, "_seed_defaults", lambda: None)
    monkeypatch.setattr(main, "start_scheduler", lambda: started.append("scheduler"))
    monkeypatch.setattr(main, "start_poller", lambda: started.append("poller"))
    main.start_background_jobs()
    assert started == ["poller"]


def test_background_jobs_with_everything_on(settings, monkeypatch):
    started = []
    monkeypatch.setattr(main, "init_db", lambda: None)
    monkeypatch.setattr(main, "_seed_defaults", lambda: None)
    monkeypatch.setattr(main, "start_scheduler", lambda: started.append("scheduler"))
    monkeypatch.setattr(main, "start_poller", lambda: started.append("poller"))
    main.start_background_jobs()
    assert started == ["scheduler", "poller"]
