"""Regression tests for the throttle, duel, timer, daily, clip and
custom-command fixes."""

import logging
from types import SimpleNamespace

from twitchio.ext import commands

from conftest import run
from test_bot_wiring import _bot, _chatter, _component, _shutdown
from test_components import _Chat
from pyxeetb.components.economy import EconomyComponent
from pyxeetb.components.games import GamesComponent
from pyxeetb.components.stream_info import StreamInfoComponent
from pyxeetb.db import TimerRow
from pyxeetb.timers import TimerScheduler


def test_reenabled_timer_waits_a_full_interval():
    sched = TimerScheduler()
    on = TimerRow("promo", "hi", 5, min_messages=0, enabled=True)
    off = TimerRow("promo", "hi", 5, min_messages=0, enabled=False)
    assert sched.due([on], now=0.0, total_messages=0) == []  # baseline
    assert sched.due([off], now=60.0, total_messages=10) == []  # switched off
    # Switched back on long after its interval: the first tick only sets a new baseline.
    assert sched.due([on], now=10_000.0, total_messages=50) == []
    assert sched.due([on], now=10_000.0 + 5 * 60, total_messages=50) == [on]


def test_pending_duel_cannot_be_accepted_once_duels_are_off(tmp_path, make_db):
    async def go():
        bot = await _bot(tmp_path, make_db)
        try:
            await bot.settings.update(duels_enabled=True)
            await bot.db.credit("1", "Alice", 100, "alice")
            await bot.db.credit("2", "Bob", 100, "bob")
            chat = _Chat(_component(bot, GamesComponent))
            assert "challenges you" in await chat.call("duel_cmd", chat.ctx("1", "Alice"), "bob", "50")
            await bot.settings.update(duels_enabled=False)
            assert "turned off" in await chat.call("accept_cmd", chat.ctx("2", "Bob"))
            assert bot.duels.pending_for("2") is None  # the challenge is gone, not just paused
            assert (await bot.db.get_stats("1"))["points"] == 100
            assert (await bot.db.get_stats("2"))["points"] == 100
        finally:
            await _shutdown(bot)

    run(go())


def test_daily_records_the_login_so_give_can_find_a_new_chatter(tmp_path, make_db):
    async def go():
        bot = await _bot(tmp_path, make_db)
        try:
            chat = _Chat(_component(bot, EconomyComponent))
            assert "claimed" in await chat.call("daily_cmd", chat.ctx("7", "Beyoncé"))  # login "beyoncé"
            assert await bot.db.find_by_name("beyoncé") == ("7", "Beyoncé")
        finally:
            await _shutdown(bot)

    run(go())


def test_failed_clip_does_not_burn_the_cooldown():
    attempts = []

    class Broadcaster:
        id = "200"

        async def create_clip(self, **kwargs):
            attempts.append(kwargs)
            raise RuntimeError("stream offline")

    said = []

    async def reply(ctx, text):
        said.append(text)

    component = StreamInfoComponent(reply, stream=None, broadcaster=Broadcaster, bot_id="100")  # type: ignore[arg-type]
    ctx = SimpleNamespace(chatter=_chatter("1", "Alice"))

    async def go():
        await component.clip_cmd.callback(component, ctx)
        await component.clip_cmd.callback(component, ctx)  # retried at once, not "try again in 10s"

    run(go())
    assert len(attempts) == 2
    assert all("is the stream live" in text for text in said)


def test_failing_custom_command_is_logged_not_swallowed(tmp_path, make_db, caplog):
    async def go():
        bot = await _bot(tmp_path, make_db)
        try:
            async def broken(ctx, name):
                raise RuntimeError("database is locked")

            bot._try_custom_command = broken  # type: ignore[method-assign]
            ctx = SimpleNamespace(content="!deaths", chatter=_chatter("200", "Owner", broadcaster=True))
            payload = SimpleNamespace(exception=commands.CommandNotFound("deaths"), context=ctx)
            with caplog.at_level(logging.ERROR, logger="pyxeetb.chatbot"):
                await bot.event_command_error(payload)  # type: ignore[arg-type]
        finally:
            await _shutdown(bot)

    run(go())
    assert any("deaths" in r.getMessage() and r.exc_info for r in caplog.records)
