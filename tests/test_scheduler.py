"""The unattended poll loop."""

from __future__ import annotations

import pytest

from procurement.agent import PollReport
from procurement.inbox import InboxError
from procurement.scheduler import Scheduler


class StubAgent:
    def __init__(self, results):
        self.results = list(results)
        self.calls = 0

    def poll_once(self, **kwargs):
        self.calls += 1
        result = self.results.pop(0) if self.results else PollReport()
        if isinstance(result, Exception):
            raise result
        return result


def scheduler_for(agent, **kwargs):
    scheduler = Scheduler(agent, interval_seconds=10, **kwargs)
    scheduler._stop.wait = lambda delay: None  # do not actually sleep
    return scheduler


def test_runs_the_requested_number_of_cycles():
    agent = StubAgent([PollReport(), PollReport(), PollReport()])
    assert scheduler_for(agent).run(max_cycles=3) == 3
    assert agent.calls == 3


def test_the_loop_survives_a_mailbox_outage():
    agent = StubAgent([InboxError("imap down"), PollReport()])
    assert scheduler_for(agent).run(max_cycles=2) == 2
    assert agent.calls == 2


def test_the_loop_survives_an_unexpected_error():
    agent = StubAgent([RuntimeError("boom"), PollReport()])
    assert scheduler_for(agent).run(max_cycles=2) == 2


def test_backoff_grows_with_consecutive_failures_and_is_capped():
    agent = StubAgent([InboxError("x")] * 10)
    scheduler = Scheduler(agent, interval_seconds=10, max_backoff_seconds=100)
    delays: list[float] = []
    scheduler._stop.wait = lambda delay: delays.append(delay)

    scheduler.run(max_cycles=6)

    assert delays[0] == 20  # 10 * 2^1
    assert delays[1] == 40
    assert max(delays) <= 100
    assert delays == sorted(delays)


def test_backoff_resets_after_a_good_cycle():
    agent = StubAgent([InboxError("x"), PollReport(), PollReport()])
    scheduler = Scheduler(agent, interval_seconds=10)
    delays: list[float] = []
    scheduler._stop.wait = lambda delay: delays.append(delay)

    scheduler.run(max_cycles=3)
    assert delays == [20, 10]


def test_stop_ends_the_loop():
    agent = StubAgent([PollReport()] * 5)
    scheduler = scheduler_for(agent)
    scheduler.stop()

    assert scheduler.run() == 0
    assert agent.calls == 0


def test_the_interval_has_a_floor():
    assert Scheduler(StubAgent([]), interval_seconds=1).interval == 10
