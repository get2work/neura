"""This computer's label in ntfy alerts and opt-in verification status. No browser or ntfy server."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from qwen_proxy import captcha, phone_alert, settings_store
from qwen_proxy.errors import ConfigError
from qwen_proxy.settings import Settings, check_settings, config_file_path, get_settings, load_settings, set_settings
from test_b_captcha import FakePage
from test_dashboard_api import fresh_state  # noqa: F401
from test_phone_alert import TOPIC, publisher  # noqa: F401
from test_setup_api import ALERTS, SETTINGS, page, refused  # noqa: F401

DEVICE = "QWEN_PROXY_NTFY_DEVICE"
SHARE = "QWEN_PROXY_SHARE_VERIFICATION"


def test_only_explicit_settings_and_neura_aliases(monkeypatch):
    monkeypatch.setenv("COMPUTERNAME", "Private")
    monkeypatch.setenv("HOSTNAME", "Private")
    for settings in (Settings(), load_settings()):
        assert settings.ntfy_device == "" and settings.share_verification is False
    label = "A-1_. " + "x" * 26
    settings_store.set_value("NEURA_NTFY_DEVICE", label)
    settings_store.set_value("NEURA_SHARE_VERIFICATION", "on")
    assert settings_store.stored_values() == {DEVICE: label, SHARE: "1"}
    assert load_settings().ntfy_device == label and load_settings().share_verification is True
    for value in ("Z", ""):
        env = {DEVICE: "Old", SHARE: "yes", "NEURA_NTFY_DEVICE": value, "NEURA_SHARE_VERIFICATION": "off"}
        current = load_settings(environ=env, config_path=config_file_path())
        assert current.ntfy_device == value and current.share_verification is False
    monkeypatch.setenv("NEURA_NTFY_DEVICE", "")
    monkeypatch.setenv("NEURA_SHARE_VERIFICATION", "")
    assert load_settings().ntfy_device == "" and load_settings().share_verification is False


@pytest.mark.parametrize("bad", ["x" * 33, " ", "\tnote", "note\n", "x\r\nClick: here", "a\x00", "a\x7f", "á", "K", "a@b", "a/b"])
async def test_invalid_label_never_reaches_the_header(bad, publisher):
    with pytest.raises(ConfigError):
        settings_store.set_value(DEVICE, bad)
    assert load_settings(environ={DEVICE: bad}).ntfy_device == ""
    settings = Settings(ntfy_url=TOPIC, ntfy_device=bad)
    assert await phone_alert.send(settings)
    assert publisher.posts[0][1]["headers"] == {"Title": "CAPTCHA needed"}
    [warning] = check_settings(settings)
    assert DEVICE in warning and settings.ntfy_device == ""


async def test_manual_handoff_and_scheduled_login_use_only_this_computers_label(publisher):
    settings = Settings(ntfy_url=TOPIC, ntfy_device="Flow Z13", captcha_sound=False, captcha_focus=False,
                        login_email="Private@example.org")
    set_settings(settings)
    await captcha.wait_for_human(FakePage(["puzzle", None]))
    account = SimpleNamespace(id="browser-0123456789ab", label="Private")
    assert await phone_alert.schedule(settings, account, login=True)
    assert [post["headers"] for _, post in publisher.posts] == [
        {"Title": "CAPTCHA needed - Flow Z13"}, {"Title": "Login needed - Flow Z13"}]
    assert [post["data"] for _, post in publisher.posts] == [
        "Solve it on Flow Z13, in Chrome.", "Log in to Qwen on Flow Z13, in Chrome."]
    assert "Private" not in str(publisher.posts)


def test_live_updates_confirm_before_sharing_and_reset_independently(page, publisher):
    here = page(Settings(ntfy_url=TOPIC))
    group = next(g for g in here.get(SETTINGS)["groups"] if g["name"] == "Captchas")
    rows = {row["key"]: row for row in group["settings"]}
    assert rows[DEVICE]["input"] == "text" and rows[SHARE]["input"] == "toggle"
    for key, value, mention in ((DEVICE, "Flow Z13", "ntfy server"), (SHARE, "true", "Every paired hub")):
        question = refused(here.save(key, value), 409, "needs_confirmation")
        assert mention in question and value not in question and key not in settings_store.stored_values()
        answer = here.save(key, value, confirm=True).json()
        assert answer["applied"] and not answer["restart"]
    alerts = here.get(ALERTS)
    assert alerts["device"] == "Flow Z13" and alerts["share_verification"] is True
    assert alerts["overridden"] == {}
    assert get_settings().share_verification is True and load_settings().share_verification is True
    assert here.post(ALERTS + "/test").json()["ok"]
    assert publisher.posts[0][1]["headers"] == {"Title": "CAPTCHA test - Flow Z13"}
    assert here.save(DEVICE, None).json()["applied"]
    assert here.post(ALERTS + "/test").json()["ok"]
    assert publisher.posts[1][1]["headers"] == {"Title": "CAPTCHA test"}
    assert here.post(ALERTS + "/off").json()["share_verification"] is True
    assert here.save(SHARE, "false").json()["applied"]
    assert here.get(ALERTS)["share_verification"] is False and not get_settings().ntfy_device


def test_the_page_shows_the_name_that_alerts_use_and_can_turn_it_off(page, publisher, monkeypatch):
    monkeypatch.setattr(phone_alert, "computer_name", lambda: "Desk-7")
    here = page(Settings(ntfy_url=TOPIC))
    for save, device in ((None, "Desk-7"), ("Flow Z13", "Flow Z13"), ("", ""), (None, "Desk-7")):
        assert here.save(DEVICE, save, confirm=True).json()["applied"]
        assert here.get(ALERTS)["device"] == device and here.post(ALERTS + "/test").json()["ok"]
        assert publisher.posts[-1][1]["headers"] == {"Title": f"CAPTCHA test - {device}" if device else "CAPTCHA test"}
    assert page(Settings(ntfy_url=TOPIC), "stranger").get(ALERTS)["device"] is None


def test_alert_controls_report_only_the_overridden_fields(page, monkeypatch):
    monkeypatch.setenv("NEURA_NTFY_DEVICE", "Desk")
    here = page(load_settings())
    assert here.get(ALERTS)["overridden"] == {"device": "in the environment"}
    assert here.save(SHARE, "true", confirm=True).json()["applied"]
    assert here.post(ALERTS + "/topic").json()["overridden"] == {"device": "in the environment"}
    assert here.post(ALERTS + "/off").json()["overridden"] == {"device": "in the environment"}


def test_alert_controls_distinguish_sources_and_never_queue_an_overridden_opt_in(page):
    Path(".env").write_text(f"{DEVICE}=Desk\n", encoding="utf-8")
    here = page(load_settings({SHARE: "false"}))
    assert here.get(ALERTS)["overridden"] == {"device": "in a .env file", "share_verification": "on the command line"}
    for key, value in ((DEVICE, "Office"), (SHARE, "true")):
        refused(here.save(key, value, confirm=True), 409, "overridden")
    assert not config_file_path().exists()


def test_untrusted_caller_sees_neither_running_nor_saved_values(page):
    settings_store.set_values({DEVICE: "Private-Saved", SHARE: "off"})
    here = page(load_settings({DEVICE: "Private-Running", SHARE: "on"}), "stranger")
    alerts, rows = here.get(ALERTS), here.rows()
    assert alerts["device"] is alerts["share_verification"] is None and not alerts.get("overridden")
    for key in (DEVICE, SHARE):
        assert rows[key]["locked_why"] == "not_allowed" and rows[key]["value"] is rows[key]["pending"] is None
        refused(here.save(key, None, confirm=True), 403, "not_allowed")
    assert "Private-" not in str([alerts, rows, here.get("/ui/api/logs")])


def test_bad_values_are_not_echoed_and_overrides_are_respected(page, monkeypatch, caplog):
    path = config_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{DEVICE}='Private@example'\n{SHARE}='Private123'\n", encoding="utf-8")
    assert "Private" not in str(settings_store.list_lines())
    settings = load_settings()
    assert settings.ntfy_device == "" and settings.share_verification is False
    monkeypatch.setenv("NEURA_NTFY_DEVICE", "Laptop")
    monkeypatch.setenv("NEURA_SHARE_VERIFICATION", "false")
    here = page(load_settings())
    rows = here.rows()
    before = path.read_bytes()
    for key, bad, good in ((DEVICE, "Private\r\nHeader: x", "Office"), (SHARE, "Private", "yes")):
        message = refused(here.save(key, bad, confirm=True), 400, "invalid_request")
        assert "Private" not in message and rows[key]["overridden"]
        assert "in the environment" in refused(here.save(key, good, confirm=True), 409, "overridden")
    assert path.read_bytes() == before
    assert "Private" not in str(rows) + caplog.text
    alerts = here.get(ALERTS)
    assert alerts["device"] == "Laptop" and alerts["share_verification"] is False
    assert alerts["overridden"] == {"device": "in the environment", "share_verification": "in the environment"}
