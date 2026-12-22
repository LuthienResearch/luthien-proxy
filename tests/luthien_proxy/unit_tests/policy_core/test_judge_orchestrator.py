"""Unit tests for JudgeOrchestrator.cancel_pending."""

from __future__ import annotations

import asyncio

import pytest

from luthien_proxy.policy_core.judge_orchestrator import JudgeOrchestrator


async def _returns(value: str) -> str:
    return value


async def _waits_forever(cancelled: list[bool]) -> str:
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        cancelled.append(True)
        raise
    return "unreachable"


class TestCancelPending:
    """`cancel_pending` stops judges nobody will collect."""

    @pytest.mark.asyncio
    async def test_cancels_running_tasks(self):
        """Every still-running submitted coroutine receives CancelledError."""
        cancelled: list[bool] = []
        orchestrator: JudgeOrchestrator[str, str] = JudgeOrchestrator()
        orchestrator.submit("a", _waits_forever(cancelled))
        orchestrator.submit("b", _waits_forever(cancelled))
        await asyncio.sleep(0)

        orchestrator.cancel_pending()
        await asyncio.sleep(0)

        assert cancelled == [True, True]

    @pytest.mark.asyncio
    async def test_cancels_tasks_that_have_not_started(self):
        """A coroutine cancelled before its first step never runs."""
        started: list[bool] = []

        async def _records_start() -> str:
            started.append(True)
            return "ran"

        orchestrator: JudgeOrchestrator[str, str] = JudgeOrchestrator()
        orchestrator.submit("a", _records_start())

        orchestrator.cancel_pending()
        await asyncio.sleep(0)

        assert started == []

    @pytest.mark.asyncio
    async def test_finished_task_keeps_its_result(self):
        """Already-finished judges are left untouched."""
        orchestrator: JudgeOrchestrator[str, str] = JudgeOrchestrator()
        orchestrator.submit("a", _returns("pass"))
        await asyncio.sleep(0)

        orchestrator.cancel_pending()
        results = await orchestrator.collect()

        assert results == [("a", "pass")]

    def test_no_submissions_is_a_no_op(self):
        """Nothing submitted: nothing to cancel, no error."""
        JudgeOrchestrator().cancel_pending()
