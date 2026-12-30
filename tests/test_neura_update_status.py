"""A failed update check leaves the last comparison cached, not a current doctor verdict."""

from __future__ import annotations

import asyncio
import ssl

import pytest

from fakes import FakeTransport
from qwen_proxy import cli, client
from qwen_proxy.settings import Settings
from qwen_proxy.updates import CERTIFICATE_ERROR, UPDATES, Installed
from test_dashboard_api import fresh_state, serve  # noqa: F401 (autouse fixture)


@pytest.fixture(params=[0, 3])
def cached(request, monkeypatch):
    behind = request.param
    mine = Installed("1", "a" * 40, "git", "https://github.com/get2work/neura.git")

    async def fetch(url):
        if url.endswith("/commits/main"):
            return 200, {"sha": "b" * 40 if behind else mine.commit}
        return 200, {"ahead_by": behind, "behind_by": 0}

    monkeypatch.setattr(UPDATES, "_find", lambda: mine)
    monkeypatch.setattr(UPDATES, "_fetch", fetch)
    status = asyncio.run(UPDATES.check(Settings()))
    assert status["behind"] == behind and not status["error"]
    return status


@pytest.fixture(params=[ssl.SSLCertVerificationError, OSError])
def failed(cached, request, monkeypatch):
    async def fail(url):
        raise request.param("UNTRUSTED detail")

    monkeypatch.setattr(UPDATES, "_fetch", fail)
    status = asyncio.run(UPDATES.check(Settings(), force=True))
    assert status["error"]
    for key in ("behind", "ahead", "latest", "command"):
        assert status[key] == cached[key]
    return CERTIFICATE_ERROR if request.param is ssl.SSLCertVerificationError else "failed"


def doctor_output(monkeypatch, capsys):
    monkeypatch.setattr(client, "make_transport", lambda settings: FakeTransport(logged_in=False))
    cli.main(["doctor"])
    return capsys.readouterr().out


def update_row():
    with serve() as http:
        rows = http.get("/ui/api/status").json()["doctor"]
    [row] = [r for r in rows if r["id"] == "update"]
    return row


def test_doctor_does_not_recommend_an_update_after_a_failed_check(failed, monkeypatch, capsys):
    out = doctor_output(monkeypatch, capsys)
    assert f"??  update check: {failed}" in out
    assert "says how to update" not in out and "UNTRUSTED" not in out


def test_dashboard_does_not_offer_a_fix_after_a_failed_check(failed):
    row = update_row()
    assert row["state"] == "unknown" and row["fix"] is None
    assert row["detail"] == f"update check: {failed}"


def test_successful_check_still_reports_the_comparison(cached, monkeypatch, capsys):
    out = doctor_output(monkeypatch, capsys)
    row = update_row()
    if cached["behind"]:
        assert "3 commits behind" in out and "says how to update" in out
        assert row["state"] == "warn" and row["fix"] == cached["command"]
    else:
        assert "ok  up to date with main" in out
        assert row["state"] == "ok" and row["fix"] is None
