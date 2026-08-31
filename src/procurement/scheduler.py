"""Unattended poll loop: check the mailbox, decide, notify, repeat."""

from __future__ import annotations

import logging
import signal
import threading
import time
from typing import Optional

from .agent import ProcurementAgent
from .inbox import InboxError
from .telegram import TelegramError

log = logging.getLogger(__name__)


class Scheduler:
    """Runs :meth:`ProcurementAgent.poll_once` on an interval until stopped.

    A failed cycle backs off exponentially up to ``max_backoff_seconds`` so a
    mailbox outage does not turn into a hot retry loop.
    """

    def __init__(
        self,
        agent: ProcurementAgent,
        interval_seconds: int = 300,
        max_backoff_seconds: int = 3600,
    ):
        self.agent = agent
        self.interval = max(interval_seconds, 10)
        self.max_backoff = max_backoff_seconds
        self._stop = threading.Event()

    def stop(self, *_: object) -> None:
        log.info("Stop requested - finishing the current cycle")
        self._stop.set()

    def install_signal_handlers(self) -> None:
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, self.stop)
            except (ValueError, OSError):
                pass  # not on the main thread

    def run(self, max_cycles: Optional[int] = None) -> int:
        """Poll until stopped, or for ``max_cycles`` iterations. Returns cycles run."""
        cycles = 0
        failures = 0
        log.info("Poll loop started - every %ss", self.interval)

        while not self._stop.is_set():
            try:
                report = self.agent.poll_once()
                failures = 0
                log.info(
                    "Cycle: examined=%d quotes=%d unmatched=%d errors=%d notified=%s",
                    report.examined,
                    report.quotes_recorded,
                    len(report.unmatched),
                    len(report.errors),
                    ",".join(report.notified) or "-",
                )
            except (InboxError, TelegramError) as exc:
                failures += 1
                log.error("Cycle failed (%d in a row): %s", failures, exc)
            except Exception:  # noqa: BLE001 - the loop must survive anything
                failures += 1
                log.exception("Unexpected error in poll cycle (%d in a row)", failures)

            cycles += 1
            if max_cycles is not None and cycles >= max_cycles:
                break

            delay = self.interval
            if failures:
                delay = min(self.interval * (2**failures), self.max_backoff)
                log.info("Backing off %ss after %d failure(s)", delay, failures)
            self._stop.wait(delay)

        log.info("Poll loop stopped after %d cycle(s)", cycles)
        return cycles
