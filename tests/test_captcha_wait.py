"""QWEN_PROXY_ROTATE_CAPTCHA_WAIT: how long a request that another account can take waits at a captcha. Only the captcha's own clock
is moved, or the setting is a part of a second; the real transport and captcha code over fake Chromes, as test_moving_captcha.py."""

from __future__ import annotations

import asyncio
import time

import pytest

from account_fakes import ID_A
from qwen_proxy import captcha, notify, phone_alert, waits
from qwen_proxy.errors import CaptchaRequired
from qwen_proxy.front_window import FRONT
from qwen_proxy.server import shared
from qwen_proxy.settings import Settings, load_settings, set_settings
from test_account_groups import use
from test_accounts_server import sent, world  # noqa: F401  (fixture)
from test_b_browser import fast, quiet_captcha  # noqa: F401  (autouse fixture)
from test_b_captcha import FakePage
from test_code_wiring import code, fake  # noqa: F401  (fixtures)
from test_integration_chat import fresh_state  # noqa: F401  (autouse fixture)
from test_moving import BOTH, said, web
from test_moving_captcha import LIMITED, NEW, ask, asking, challenged, minutes, office, solve  # noqa: F401  (fixture)
from test_moving_start import until


@pytest.fixture
def alone(monkeypatch):
    """One captcha that nobody solves, and a clock that only the test moves. ``raised``: how often its window came forward."""
    alone.page, alone.gone, alone.alerts, alone.raised = FakePage(["puzzle"]), 0.0, [], []

    async def focus(page, **how) -> None:
        alone.raised.append(1)
        FRONT.came(page)

    notify.set_focus(True)
    monkeypatch.setattr(notify, "focus_chrome", focus)
    monkeypatch.setattr(captcha.CAPTCHA, "_clock", lambda: 1000.0 + alone.gone)
    monkeypatch.setattr(phone_alert, "schedule", lambda *about: alone.alerts.append(1))
    use(rotate=True, rotate_captcha="wait", rotate_captcha_wait=30)
    yield alone
    captcha.CAPTCHA.forget()


def waiting(leaves) -> asyncio.Task:
    async def wait() -> None:
        captcha.LEAVES.set(leaves)
        await captcha.wait_for_human(alone.page, timeout=180.0)

    return asyncio.create_task(wait())


async def still(*turns) -> None:
    await asyncio.sleep(0.6)                                                          # they look every 0.25 s
    assert not any(turn.done() for turn in turns)


def test_the_default_is_the_three_minutes_and_a_value_out_of_range_is_not_used(tmp_path):
    assert Settings().rotate_captcha_wait == 180 == waits.PERSON
    path = tmp_path / "hand.env"
    for raw, value in (("29", 180), ("181", 180), ("30", 30), ("90", 90)):
        path.write_text(f"QWEN_PROXY_ROTATE_CAPTCHA_WAIT='{raw}'\n", encoding="utf-8")
        assert load_settings(environ={}, cwd=tmp_path, config_path=path).rotate_captcha_wait == value


async def test_a_turn_another_account_can_take_leaves_after_the_time_set(alone):
    first = waiting(lambda posting: "wait")
    await until(lambda: captcha.CAPTCHA._keeper)
    alone.gone = 29.0
    second = waiting(lambda posting: "wait")
    await until(lambda: captcha.CAPTCHA._waiters == 3)
    await still(first, second)
    alone.gone = 30.0
    async with asyncio.timeout(30):
        for turn in (first, second):
            with pytest.raises(CaptchaRequired, match="does not wait longer"):
                await turn
    # The captcha is the person's for as long as it was before.
    assert captcha.CAPTCHA.pending and captcha.CAPTCHA.remaining() == 150.0 and not captcha.CAPTCHA.left_over


@pytest.mark.parametrize("mode", ["never", "wait"])
async def test_with_never_or_with_nobody_else_the_person_has_the_whole_time(alone, mode):
    use(rotate=True, rotate_captcha=mode, rotate_captcha_wait=30)
    asked = []
    turn = waiting(lambda posting: asked.append(1))
    await until(lambda: captcha.CAPTCHA.pending)
    alone.gone = 179.0
    await still(turn)
    assert asked == ([] if mode == "never" else [1])
    alone.page.script = [None]
    await turn


async def test_when_the_others_are_gone_by_then_it_stays_for_the_whole_time(alone, monkeypatch):
    answers = ["wait", None]
    turn = waiting(lambda posting: answers.pop(0))
    await until(lambda: captcha.CAPTCHA._keeper)
    alone.gone = 31.0
    await until(lambda: captcha.CAPTCHA._attending == 1)
    alone.gone = 179.0
    await still(turn)
    assert answers == [] and alone.alerts == [1]
    alone.page.script = [None]
    await turn
    assert captcha.CAPTCHA._attending == 0


async def test_the_default_leaves_as_it_always_did(alone):
    use(rotate=True, rotate_captcha="wait")
    asked = []
    turn = waiting(lambda posting: asked.append(1) or "wait")
    await until(lambda: captcha.CAPTCHA._keeper)
    alone.gone = 179.0
    await still(turn)
    alone.gone = 180.0
    with pytest.raises(CaptchaRequired, match="was not solved within 180 s"):
        await asyncio.wait_for(turn, 30)
    assert asked == [1]


async def test_the_time_is_that_of_the_request_over_all_its_captchas(alone):
    set_settings(Settings(rotate=True, rotate_captcha="wait", rotate_captcha_wait=1))

    async def request() -> float:
        waits.begin(True)
        with waits.person():
            await asyncio.sleep(0.6)
        assert 0 < waits.move_after() < 0.5 and waits.person_left(moves=False) > 170  # the person's own time is another one
        captcha.LEAVES.set(lambda posting: "wait")
        began = time.monotonic()
        with waits.person(), pytest.raises(CaptchaRequired):
            await captcha.wait_for_human(alone.page, timeout=180.0)
        assert waits.move_after() == 0.0
        return time.monotonic() - began

    assert await asyncio.wait_for(asyncio.create_task(request()), 30) < 1.0 + 5
    assert waits.move_after() == 1                                                     # outside a request


async def test_a_turn_behind_the_captcha_of_its_account_waits_as_long(alone):
    state = captcha.CAPTCHA
    state.begin(180.0)
    waiter = asyncio.create_task(state.until_solved(time.monotonic() + 180))
    alone.gone = 29.0
    await still(waiter)
    alone.gone = 30.0
    assert await asyncio.wait_for(waiter, 30) is False and state.pending
    state.end("solved")
    assert await state.until_solved(time.monotonic() + 180) is True


async def test_one_look_that_misses_the_captcha_solves_it_for_nobody_else(alone, monkeypatch):
    """The page is drawn anew just as one turn looks. That turn goes out, and the captcha is still there."""
    state, look, missed = captcha.CAPTCHA, captcha._ended, []
    first, second = waiting(lambda posting: "wait"), waiting(lambda posting: "wait")
    await until(lambda: state._keeper and state._waiters == 3)

    async def ended(page):
        if asyncio.current_task() is first and not missed:
            missed.append(1)
            return "solved"
        return await look(page)

    monkeypatch.setattr(captcha, "_ended", ended)
    await asyncio.wait_for(first, 30)
    assert state.pending and state.snapshot()["state"] == "waiting"
    behind = asyncio.create_task(state.until_solved(time.monotonic() + 180))
    await still(second, behind)
    alone.gone = 31.0
    assert await asyncio.wait_for(behind, 30) is False
    with pytest.raises(CaptchaRequired):
        await asyncio.wait_for(second, 30)
    assert await state.until_solved(time.monotonic() + 180) is False                  # one that comes new
    assert state.pending and state.kept and missed == [1]
    alone.page.script = [None]
    await until(lambda: not state.pending)


async def test_a_tab_that_does_not_answer_holds_no_turn_back(alone, monkeypatch):
    monkeypatch.setattr(captcha, "_LOOK_TIMEOUT", 0.05)
    turn = waiting(lambda posting: "wait")
    await until(lambda: captcha.CAPTCHA._keeper)
    monkeypatch.setattr(alone.page, "evaluate", lambda *args, **kwargs: asyncio.sleep(60))
    alone.gone = 31.0
    assert await asyncio.wait_for(captcha.CAPTCHA.until_solved(time.monotonic() + 180), 10) is False and captcha.CAPTCHA.pending
    turn.cancel()
    await asyncio.gather(turn, return_exceptions=True)


async def test_the_keeper_can_confirm_the_same_solution_between_looks(alone):
    state, page, reads = captcha.CAPTCHA, alone.page, []
    first = asyncio.Event()

    async def see(expression, **kwargs):
        if asyncio.current_task() is state._keeper:
            await first.wait()
        else:
            reads.append(1)
            first.set()
            await until(lambda: not state.pending)
        return None

    page.evaluate = see
    state.begin()
    state.keep(page, "puzzle")
    state.end("left")
    alone.gone = 31.0
    assert await state.until_solved(time.monotonic() + 180)
    assert len(reads) == 2 and state.last_outcome == "solved"


@pytest.mark.parametrize("change", ["reload", "closed", "page", "keeper", "challenge", "blocked", "loading", "unknown", "unreadable", "cancel"])
async def test_the_last_look_must_still_be_of_the_same_captcha(alone, change):
    state, page, reads = captcha.CAPTCHA, alone.page, []
    started = asyncio.Event()

    async def see(expression, **kwargs):
        assert expression == captcha._VISIBLE_JS
        if asyncio.current_task() is state._keeper:
            await asyncio.Event().wait()
        assert kwargs["gesture"] is False
        reads.append(1)
        if len(reads) == 1:
            return None
        if change == "reload":
            state.reloading(page, 123)
        elif change == "closed":
            page.closed = True
        elif change == "page":
            state._kept_on = FakePage([None])
        elif change == "keeper":
            state.forget()
        elif change == "challenge":
            state.begin()
            state.end("left")
        elif change == "blocked":
            state.block(60, "300")
        elif change in ("loading", "unknown"):
            return change
        elif change == "unreadable":
            raise OSError
        else:
            started.set()
            await asyncio.Event().wait()
        return None

    page.evaluate = see
    state.begin()
    state.keep(page, "puzzle")
    state.end("left")
    alone.gone = 31.0
    turn = asyncio.create_task(state.until_solved(time.monotonic() + 180))
    if change == "cancel":
        await asyncio.wait_for(started.wait(), 5)
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn
    else:
        assert not await turn
    assert len(reads) == 2


# -- a turn of another computer: its LEAVES has ``seconds`` -----------------------------------------------


class Asked:
    """As server/node_peer.py sets it, for what the main asked."""

    def __init__(self, how: str | None, seconds: float) -> None:
        self.how, self.seconds, self.asked = how, seconds, []

    def __call__(self, posting: bool) -> str | None:
        self.asked.append(posting)
        return self.how


@pytest.mark.parametrize("own", [{"rotate": True}, {"rotate": False}, {"rotate": True, "rotate_captcha": "now"}])
async def test_the_mains_rule_counts_here_and_the_captcha_stays_with_the_person(alone, own, monkeypatch):
    monkeypatch.setattr(captcha, "_KEEP_POLL", 0.01)
    use(**own)                                                                         # the time set here is 180 s
    turn = waiting(Asked("wait", 45))
    await until(lambda: captcha.CAPTCHA._keeper)
    alone.gone = 44.0
    await still(turn)
    alone.gone = 45.0
    with pytest.raises(CaptchaRequired, match="does not wait longer"):
        await asyncio.wait_for(turn, 30)
    state = captcha.CAPTCHA
    assert state.pending and state.kept and state.snapshot()["state"] == "waiting" and alone.alerts == [1]
    assert alone.raised == [1]
    alone.page.script = [None]                                                        # the person solves it after all
    await until(lambda: not state.pending)
    assert state.last_outcome == "solved" and alone.alerts == [1]


async def test_the_main_may_ask_to_leave_at_once_and_the_person_is_told_all_the_same(alone):
    use(rotate=True)
    with pytest.raises(CaptchaRequired, match="waits for you"):
        await asyncio.wait_for(waiting(Asked("now", 0)), 30)
    assert captcha.CAPTCHA.kept and alone.alerts == [1]
    await until(lambda: alone.raised == [1])


@pytest.mark.parametrize("how", ["wait", "now"])
async def test_a_turn_that_qwen_may_have_does_not_leave_for_the_main(alone, how):
    use(rotate=True)
    asked = Asked(how, 30)

    async def wait() -> None:
        captcha.LEAVES.set(asked)
        await captcha.wait_for_human(alone.page, timeout=180.0, taken=True)

    turn = asyncio.create_task(wait())
    await until(lambda: captcha.CAPTCHA._attending == 1)
    alone.gone = 179.0
    await still(turn)
    assert asked.asked == [] and alone.alerts == [1]
    alone.page.script = [None]
    await turn


@pytest.mark.parametrize("mode", ["never", "wait"])
async def test_a_turn_of_this_computer_beside_it_keeps_its_own_rule(alone, mode):
    """The main's turn left, and its captcha is only kept: a request here with ``never`` still has the person's whole time."""
    use(rotate=True, rotate_captcha=mode, rotate_captcha_wait=90)
    mine = waiting(lambda posting: "wait")
    await until(lambda: captcha.CAPTCHA.pending)
    theirs = waiting(Asked("wait", 30))
    await until(lambda: captcha.CAPTCHA._keeper and captcha.CAPTCHA._waiters == 3)
    alone.gone = 31.0
    with pytest.raises(CaptchaRequired):
        await asyncio.wait_for(theirs, 30)
    alone.gone = 89.0
    await still(mine)
    alone.gone = 91.0
    if mode == "never":
        await still(mine)
        alone.page.script = [None]
        await mine
    else:
        with pytest.raises(CaptchaRequired):
            await asyncio.wait_for(mine, 30)
    assert alone.alerts == [1]


async def test_behind_a_captcha_that_was_there_the_mains_seconds_count_too(alone):
    """The time set here is 30 s."""
    state = captcha.CAPTCHA
    state.begin(180.0)

    async def behind() -> bool:
        captcha.LEAVES.set(Asked("wait", 90))
        return await state.until_solved(time.monotonic() + 180)

    waiter = asyncio.create_task(behind())
    alone.gone = 89.0
    await still(waiter)
    alone.gone = 90.0
    assert await asyncio.wait_for(waiter, 30) is False
    state.end("cancelled")


async def test_the_seconds_of_the_main_are_for_all_captchas_of_the_turn(alone):
    waits.begin(True)
    with waits.person():
        await asyncio.sleep(0.3)
    assert 0.0 < waits.move_after(1) < 0.75 and waits.move_after(0.2) == 0.0 and 29 < waits.move_after() < 29.75


# -- through the server ------------------------------------------------------------------------------------


@BOTH
async def test_requests_move_after_the_time_set(office, stream, monkeypatch):  # noqa: F811
    minutes(monkeypatch, 180.0)
    use(rotate=True, rotate_captcha="wait", rotate_captcha_wait=40)
    challenged(office.a)
    state, gone = web(ID_A).captcha, 0.0
    monkeypatch.setattr(state, "_clock", lambda: time.time() + gone)
    turns = [asking(office, "1", stream=stream)]
    await until(lambda: state._keeper)
    turns.append(asking(office, "2", stream=stream))
    await until(lambda: shared.health()["captchas"][0]["waiting"] == 1)
    gone = 30.0
    await still(*turns)
    gone = 41.0
    async with asyncio.timeout(60):
        assert [said(r) for r in await asyncio.gather(*turns)] == ["same answer"] * 2
        assert said(await ask(office, "3", stream=stream)) == "same answer"            # a later one does not wait at all
    assert sent(office) == (0, 0, 3) and state.pending and office.alerts == [1]
    solve(office.a)
    await until(lambda: not state.pending)


@BOTH
@pytest.mark.parametrize("mode", ["never", "wait"])
async def test_requests_that_nobody_else_can_take_wait_on(office, stream, mode, monkeypatch):  # noqa: F811
    minutes(monkeypatch, 180.0)
    use(rotate=True, rotate_captcha=mode, rotate_captcha_wait=40)
    if mode == "wait":
        office.b.routes[NEW] = LIMITED
        office.a.routes[NEW], real = LIMITED, office.a.routes[NEW]
        await ask(office)
        web(ID_A).usage.clear()
        office.a.routes[NEW] = real
    challenged(office.a)
    state, gone = web(ID_A).captcha, 0.0
    monkeypatch.setattr(state, "_clock", lambda: time.time() + gone)
    turn = asking(office, "1", stream=stream)
    await until(lambda: state.pending)
    gone = 170.0
    await still(turn)
    solve(office.a)
    assert said(await asyncio.wait_for(turn, 60)) == "same answer" and office.b.sent == []
