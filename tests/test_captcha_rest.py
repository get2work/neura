"""A turn that waits behind a captcha that was there before it, with QWEN_PROXY_ROTATE_CAPTCHA_WAIT under 3 minutes, when nobody else
can take it any more (server/moving._person): the real transport and captcha code over fake Chromes, as test_moving_captcha.py."""

from __future__ import annotations

import asyncio
import time

import pytest

from account_fakes import ID_A, ID_B
from qwen_proxy.errors import QuotaExhausted
from qwen_proxy.server import shared
from test_account_groups import use
from test_accounts_server import world  # noqa: F401  (fixture)
from test_b_browser import fast, quiet_captcha  # noqa: F401  (autouse fixture)
from test_captcha_wait import still
from test_integration_chat import fresh_state  # noqa: F401  (autouse fixture)
from test_moving import BOTH, error, said, web
from test_moving_captcha import asking, challenged, minutes, office, solve  # noqa: F401  (fixture)
from test_moving_start import until


@BOTH
@pytest.mark.parametrize("ends", ["solved", "no time left", "another account"])
async def test_the_person_has_the_rest_of_the_time_once_nobody_else_can_take_the_turn(office, ends, stream, monkeypatch):  # noqa: F811
    minutes(monkeypatch, 180.0)
    use(rotate=True, rotate_captcha="wait", rotate_captcha_wait=40)
    challenged(office.a)
    state, gone = web(ID_A).captcha, 0.0
    monkeypatch.setattr(state, "_clock", lambda: time.time() + gone)
    first = asking(office, "1", stream=stream)
    await until(lambda: state._keeper)
    behind = asking(office, "2", stream=stream)
    await until(lambda: shared.health()["captchas"][0]["waiting"] == 1)
    if ends != "another account":
        web(ID_B).usage.note_chat_limit(QuotaExhausted("limit", recovers_at=time.time() + 3600))
    gone = 181.0 if ends == "no time left" else 41.0
    if ends == "another account":
        assert [said(r) for r in await asyncio.wait_for(asyncio.gather(first, behind), 60)] == ["same answer"] * 2
        assert len(office.b.sent) == 2 and state.pending
        return
    if ends == "solved":
        await still(first, behind)
        solve(office.a)
        assert [said(r) for r in await asyncio.wait_for(asyncio.gather(first, behind), 60)] == ["same answer"] * 2
        assert len(office.a.sent) == 2
    else:
        for reply in await asyncio.wait_for(asyncio.gather(first, behind), 60):
            assert error(reply)["code"] in ("captcha_required", "quota_exhausted")
        assert office.a.sent == []
    assert office.b.sent == []
