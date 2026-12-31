"""Text-only manual verification alerts. No browser, listener or ntfy service."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace

import aiohttp
import pytest

from fakes import FakeBackend
from qwen_proxy import captcha, identity, phone_alert, settings_store
from qwen_proxy.errors import QwenBlocked
from qwen_proxy.ntfy_config import clean_device, validate_device
from qwen_proxy.server.app import create_app
from qwen_proxy.settings import Settings, load_settings, set_settings
from test_b_captcha import FakePage

TOPIC = "https://notify.example.org/SECRETunpredictabletopic"


class Publisher:
    def __init__(self):
        self.sessions = []
        self.posts = []
        self.result = 200
        self.started = asyncio.Event()
        self.cancelled = False

    @asynccontextmanager
    async def session(self, **options):
        self.sessions.append(options)
        yield self

    @asynccontextmanager
    async def post(self, url, **kwargs):
        self.posts.append((url, kwargs))
        self.started.set()
        if isinstance(self.result, Exception):
            raise self.result
        if self.result is None:
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        yield SimpleNamespace(status=self.result)


@pytest.fixture(autouse=True)
async def publisher(monkeypatch):
    fake = Publisher()
    monkeypatch.setattr(aiohttp, "ClientSession", fake.session)
    monkeypatch.setattr(captcha, "CAPTCHA", captcha.CaptchaState())
    monkeypatch.setattr(captcha, "_POLL", 0.001)
    yield fake
    captcha.CAPTCHA.unblock()
    await phone_alert.close()


@pytest.fixture
def settings():
    settings = Settings(ntfy_url=TOPIC, captcha_sound=False, captcha_focus=False,
                        public_url="https://SECRET.example.org", api_key="SECRETkey")
    set_settings(settings)
    return settings


@pytest.fixture
def computer(monkeypatch):
    """``computer(name)``: what the system says this computer is called."""
    monkeypatch.setattr(phone_alert, "computer_name", identity.system_name)
    return lambda name: monkeypatch.setattr(identity.socket, "gethostname", lambda: name)


async def alerts(settings, publisher) -> list[tuple[str, str]]:
    """Title and text of a captcha, a login and a test alert, each sent the way it is in use."""
    set_settings(settings)
    before = len(publisher.posts)
    await captcha.wait_for_human(FakePage(["puzzle", None]))
    account = SimpleNamespace(id="browser-0123456789ab", label="SECRETlabel")
    assert await phone_alert.schedule(settings, account, login=True)
    assert (await phone_alert.send_test(settings))[0]
    assert "SECRET" not in str([post for _, post in publisher.posts])
    return [(post["headers"]["Title"], post["data"]) for _, post in publisher.posts[before:]]


UNNAMED = [("CAPTCHA needed", "Please complete verification in Chrome."), ("Login needed", "Please log in to Qwen in Chrome."),
           ("CAPTCHA test", "Test notification. No action needed.")]


def named(device: str) -> list[tuple[str, str]]:
    return [(f"CAPTCHA needed - {device}", f"Solve it on {device}, in Chrome."),
            (f"Login needed - {device}", f"Log in to Qwen on {device}, in Chrome."),
            (f"CAPTCHA test - {device}", f"Test notification from {device}. No action needed.")]


async def test_without_a_label_every_alert_names_this_computer(settings, publisher, computer):
    computer("FLOW-Z13.fritz.box")
    assert await alerts(settings, publisher) == named("FLOW-Z13")


async def test_a_label_wins_over_the_computers_name(settings, publisher, computer):
    computer("Private")
    settings.ntfy_device = "Flow Z13"
    assert await alerts(settings, publisher) == named("Flow Z13")


@pytest.mark.parametrize("label", ["", "Private@label"])
@pytest.mark.parametrize("source", ["env", ".env", "config", "flag"])
async def test_a_label_set_to_nothing_or_refused_never_gives_the_computers_name(publisher, computer, tmp_path, source, label):
    computer("Private")
    key, line = "QWEN_PROXY_NTFY_DEVICE", f"NEURA_NTFY_DEVICE='{label}'\n"
    (tmp_path / (".env" if source == ".env" else "config.env")).write_text(line if source in (".env", "config") else "", encoding="utf-8")
    settings = load_settings({key: label} if source == "flag" else {}, environ={key: label} if source == "env" else {},
                             cwd=tmp_path, config_path=tmp_path / "config.env")
    settings.ntfy_url, settings.captcha_sound, settings.captcha_focus = TOPIC, False, False
    assert await alerts(settings, publisher) == UNNAMED


async def test_config_set_turns_the_name_off_and_unset_brings_it_back(publisher, computer):
    computer("Desk")
    more = {"QWEN_PROXY_NTFY_URL": TOPIC, "QWEN_PROXY_CAPTCHA_SOUND": "0", "QWEN_PROXY_CAPTCHA_FOCUS": "0"}
    settings_store.set_value("NEURA_NTFY_DEVICE", "")
    assert await alerts(load_settings(more), publisher) == UNNAMED
    assert settings_store.unset_value("NEURA_NTFY_DEVICE")
    assert await alerts(load_settings(more), publisher) == named("Desk")


@pytest.mark.parametrize("name, label", [
    ("Jos\u00e9\u2019s MacBook Pro", "Joses MacBook Pro"), ("B\u00fcro/3\r\nClick: x", "Buro3Click x"), ("-_desk_-", "desk"),
    ("x" * 63, "x" * 32), ("x" * 31 + "-y", "x" * 31),
    ("", ""), ("---", ""), ("\u96fb\u8166", ""), ("\u96fb\u8166-1", ""), ("192", ""), ("ip-10-0-0-5", ""), ("\udcff", ""),
])
async def test_the_computers_name_is_cleaned_to_what_a_label_may_be(settings, publisher, computer, name, label):
    assert clean_device(name) == validate_device(label) == label
    computer(name)
    assert await alerts(settings, publisher) == (named(label) if label else UNNAMED)


@pytest.mark.parametrize("name", [
    "host-192.168.1.20", "desk.192-168-1-20.lan", "192.168.1.20", "PC 10 0 0 5", "pc\uff11\uff10-0-0-5", "192/168/1/20-desk",
    "ip-0a000005", "IP0A000005", "ip-0a-00-00-05", "0xC0A80114",
    "2001-db8--1", "2001:db8::1", "fe80--1.ipv6-literal.net", "host-2001-db8-0-0-0-0-0-1", "2001-db8-a-b-c-d-e-f", "2001-db8--", "20010db8000000000000000000000001",
    "MAC-00-1A-2B-3C-4D-5E", "mac001a2b3c4d5e", "desk-001a.2b3c.4d5e", "001A2B-3C4D5E", "00:1a:2b:3c:4d:5e", "x" * 40 + "-10-0-0-5",
])
async def test_a_name_that_carries_an_address_is_no_name(settings, publisher, computer, name):
    computer(name)
    assert await alerts(settings, publisher) == UNNAMED


@pytest.mark.parametrize("name", [
    "FLOW-Z13", "DESKTOP-1A2B3C4", "LAPTOP-1A2B3C4D", "WIN-4F2A9C1BDQ7", "MacBook-Pro-2", "mac-mini-3", "MacBook-Air--2", "PC-20261231",
    "ubuntu-22-04-1", "iMac-2019-12-25", "Lab_7_3", "cafe",
])
async def test_an_ordinary_name_with_numbers_stays(settings, publisher, computer, name):
    computer(name + ".fritz.box")
    assert await alerts(settings, publisher) == named(name)


async def test_a_label_the_user_typed_is_sent_as_it_is(settings, publisher, computer):
    computer("Private")
    settings.ntfy_device = "ip-10-0-0-5"
    assert await alerts(settings, publisher) == named("ip-10-0-0-5")


async def test_a_computer_that_cannot_tell_its_name_still_alerts(settings, publisher, computer, monkeypatch):
    def unknown():
        raise OSError("SECRET")

    computer("")
    monkeypatch.setattr(identity.socket, "gethostname", unknown)
    assert await alerts(settings, publisher) == UNNAMED


async def test_only_first_handoff_per_episode(settings, publisher, monkeypatch):
    monkeypatch.setattr(FakePage, "target_id", "tab", raising=False)      # the same one for every page object

    async def waiter():
        await captcha.wait_for_human(FakePage(["puzzle", "puzzle", None]))

    await asyncio.gather(waiter(), waiter())
    assert captcha.CAPTCHA.count == 1 and len(publisher.posts) == 1
    await waiter()
    assert captcha.CAPTCHA.count == 2 and len(publisher.posts) == 2
    assert publisher.posts == [(TOPIC, {"headers": {"Title": "CAPTCHA needed"},
                                        "data": "Please complete verification in Chrome.",
                                        "allow_redirects": False})] * 2
    options = publisher.sessions[0]
    assert 0 < options["timeout"].total <= 5
    assert options["trust_env"] is False and isinstance(options["cookie_jar"], aiohttp.DummyCookieJar)
    assert options.get("auth") is None and options.get("proxy") is None
    assert options.get("headers") is None and options.get("cookies") is None
    assert "User-Agent" in options["skip_auto_headers"]


async def test_no_alert_for_a_block(settings, publisher):
    with pytest.raises(QwenBlocked):
        await captcha.wait_for_human(FakePage(["block"]))
    assert captcha.CAPTCHA.blocked
    captcha.CAPTCHA.unblock()
    settings.block_backoff = 0
    await captcha.wait_for_human(FakePage(["block", None]))
    await asyncio.sleep(0)
    assert not publisher.sessions


@pytest.mark.parametrize("topic", ["", "http://notify.example.org/SECRETtopic", TOPIC + "?SECRET=1"])
async def test_disabled_or_invalid_never_posts(settings, publisher, topic, caplog):
    settings.ntfy_url = topic
    assert not await phone_alert.send(settings, test=True)
    await captcha.wait_for_human(FakePage(["puzzle", None]))
    await asyncio.sleep(0)
    assert not publisher.sessions and "SECRET" not in caplog.text


@pytest.mark.parametrize("target, tunnel, port, ui, expected", [
    ("verify", "10.77.0.5/24", 42813, True, "http://10.77.0.5:42813/ui#verify"),
    ("verify", "10.77.0.5/24", 0, True, None),
    ("verify", "10.77.0.5/24", None, True, None),
    ("verify", "10.77.0.5/24", 8090, False, None),
    ("verify", "", 8090, True, None),
    ("verify", "203.0.113.5/24", 8090, True, None),
    ("jump", "", 0, False, "https://app.jumpdesktop.com/"),
    ("jump", "10.77.0.5/24", 8090, True, "https://app.jumpdesktop.com/"),
    ("none", "10.77.0.5/24", 8090, True, None),
    ("https://SECRET.invalid", "10.77.0.5/24", 8090, True, None),
])
async def test_explicit_test_and_click_allowlist(settings, publisher, target, tunnel, port, ui, expected):
    settings.ntfy_target = target
    settings.wireguard, settings.port, settings.ui = tunnel, port, ui
    assert await phone_alert.send(settings, test=True)
    [(url, request)] = publisher.posts
    assert url == TOPIC and "SECRET" not in str(request)
    assert "test" in request["headers"]["Title"].lower() and "test" in request["data"].lower()
    assert request["headers"].get("Click") == expected
    assert ("Click" in request["headers"]) == bool(expected)


@pytest.mark.parametrize("target, click", [("verify", "http://10.77.0.5:8090/ui#verify/browser-0123456789ab"),
                                           ("jump", "https://app.jumpdesktop.com/"), ("none", None)])
@pytest.mark.parametrize("login", [False, True])
async def test_an_alert_for_an_added_account_names_it_by_its_id_only(settings, publisher, target, click, login):
    settings.ntfy_target, settings.wireguard = target, "10.77.0.5/24"
    account = SimpleNamespace(id="browser-0123456789ab", label="SECRETlabel")
    phone_alert.schedule(settings, account, login=login)
    await asyncio.sleep(0)
    [(url, request)] = publisher.posts
    assert url == TOPIC and request["headers"].get("Click") == click and "SECRET" not in str(request)
    assert request["headers"]["Title"] == ("Login needed" if login else "CAPTCHA needed")
    assert request["data"] == ("Please log in to Qwen in Chrome." if login else "Please complete verification in Chrome.")


@pytest.mark.parametrize("result", [302, 429, 503, OSError(TOPIC), asyncio.TimeoutError(TOPIC)])
async def test_failure_is_private_and_never_retried(settings, publisher, result, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    publisher.result = result
    assert not await phone_alert.send(settings)
    assert len(publisher.posts) == 1
    await captcha.wait_for_human(FakePage(["puzzle", None]))
    await asyncio.sleep(0)
    assert captcha.CAPTCHA.last_outcome == "solved" and len(publisher.posts) == 2
    assert "SECRET" not in caplog.text + str(capsys.readouterr())


async def test_scheduling_error_does_not_fail_waiter(settings, publisher, monkeypatch, caplog):
    def unavailable(work):
        raise RuntimeError(TOPIC)

    with monkeypatch.context() as patch:
        patch.setattr(asyncio, "create_task", unavailable)
        await captcha.wait_for_human(FakePage(["puzzle", None]))
    assert captcha.CAPTCHA.last_outcome == "solved" and not publisher.sessions
    assert "SECRET" not in caplog.text


async def test_stalled_post_does_not_hold_waiter_and_is_cancelled_on_shutdown(settings, publisher):
    settings.port = 0
    settings.ui = False
    publisher.result = None
    app = create_app(backend_factory=FakeBackend)
    async with app.router.lifespan_context(app):
        await asyncio.wait_for(captcha.wait_for_human(FakePage(["puzzle", None])), 1)
        await asyncio.wait_for(publisher.started.wait(), 1)
        assert not publisher.cancelled and not captcha.CAPTCHA.pending
        assert len(phone_alert._tasks) == 1
        # A new episode is independent even if the previous POST hasn't finished.
        waiter = asyncio.create_task(captcha.wait_for_human(FakePage(["puzzle"])))
        publisher.started.clear()
        try:
            await asyncio.wait_for(publisher.started.wait(), 1)
        finally:
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
        assert not publisher.cancelled and len(phone_alert._tasks) == 2
    assert publisher.cancelled and not phone_alert._tasks
