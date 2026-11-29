"""
Priority gate that serializes Fubon order-path commands.

Why not per-account locks: every agent/account on one Cloud Run service shares
ONE ``FubonSDK`` session and ONE singleton ``OrderAgent`` whose per-command
state (``trace_id``, ``agent_id``, ``account_id`` / ``current_account``) is
overwritten by each command. Running two accounts in parallel would interleave
that state and call the SDK concurrently, which is not safe.

So commands still run one at a time, but the *next* command is chosen by:
1. Only the oldest waiting command of each account is eligible, so legs of the
   same account keep their arrival order (a MAYDAY never overtakes an earlier
   command of the same account).
2. Among eligible commands, MAYDAY (stop-loss / close-all) goes first; ties
   are broken by arrival order.

A running command is never preempted (a MAYDAY retrying until expire_at keeps
the slot until it finishes or expires).

Mirrors etensword-agent ``etensword/order_gate.py`` (PR #10).
"""

import itertools
import threading
from collections.abc import Iterator
from contextlib import contextmanager

PRIORITY_MAYDAY = 0
PRIORITY_NORMAL = 1


class PriorityOrderGate:
    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._busy = False
        self._seq = itertools.count()
        # ticket = (priority, seq, account_key)
        self._waiting: list[tuple[int, int, str]] = []

    def _next_ticket_locked(self) -> tuple[int, int, str] | None:
        oldest_by_account: dict[str, tuple[int, int, str]] = {}
        for ticket in self._waiting:  # _waiting is kept in arrival (seq) order
            oldest_by_account.setdefault(ticket[2], ticket)
        if not oldest_by_account:
            return None
        return min(oldest_by_account.values())

    def waiting_count(self) -> int:
        with self._cond:
            return len(self._waiting)

    @contextmanager
    def slot(self, account_key: str, priority: int = PRIORITY_NORMAL) -> Iterator[None]:
        with self._cond:
            ticket = (priority, next(self._seq), account_key or "")
            self._waiting.append(ticket)
            try:
                while self._busy or self._next_ticket_locked() != ticket:
                    self._cond.wait()
            except BaseException:
                self._waiting.remove(ticket)
                self._cond.notify_all()
                raise
            self._waiting.remove(ticket)
            self._busy = True
        try:
            yield
        finally:
            with self._cond:
                self._busy = False
                self._cond.notify_all()


def command_priority(command: str) -> int:
    return PRIORITY_MAYDAY if command == "MAYDAY" else PRIORITY_NORMAL
