import threading
import time
import unittest

from fubon_agent.order_gate import (
    PRIORITY_MAYDAY,
    PRIORITY_NORMAL,
    PriorityOrderGate,
    command_priority,
)


class TestPriorityOrderGate(unittest.TestCase):
    def test_command_priority(self):
        self.assertEqual(command_priority("MAYDAY"), PRIORITY_MAYDAY)
        self.assertEqual(command_priority("BUY"), PRIORITY_NORMAL)
        self.assertEqual(command_priority(""), PRIORITY_NORMAL)

    def _run(self, gate, order, name, account, priority, hold=None):
        def work():
            with gate.slot(account, priority):
                order.append(name)
                if hold:
                    hold.wait(5)

        t = threading.Thread(target=work)
        t.start()
        return t

    def _wait_waiting(self, gate, n):
        deadline = time.monotonic() + 3
        while gate.waiting_count() < n and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertGreaterEqual(gate.waiting_count(), n)

    def test_mayday_goes_before_other_accounts_waiting_commands(self):
        gate, order, hold = PriorityOrderGate(), [], threading.Event()
        first = self._run(gate, order, "running", "a", PRIORITY_NORMAL, hold)
        time.sleep(0.05)
        t1 = self._run(gate, order, "buy-b", "b", PRIORITY_NORMAL)
        self._wait_waiting(gate, 1)
        t2 = self._run(gate, order, "buy-c", "c", PRIORITY_NORMAL)
        self._wait_waiting(gate, 2)
        t3 = self._run(gate, order, "mayday-d", "d", PRIORITY_MAYDAY)
        self._wait_waiting(gate, 3)
        hold.set()
        for t in (first, t1, t2, t3):
            t.join(5)
        self.assertEqual(order, ["running", "mayday-d", "buy-b", "buy-c"])

    def test_same_account_keeps_arrival_order(self):
        gate, order, hold = PriorityOrderGate(), [], threading.Event()
        first = self._run(gate, order, "running", "x", PRIORITY_NORMAL, hold)
        time.sleep(0.05)
        t1 = self._run(gate, order, "buy-a", "a", PRIORITY_NORMAL)
        self._wait_waiting(gate, 1)
        t2 = self._run(gate, order, "mayday-a", "a", PRIORITY_MAYDAY)
        self._wait_waiting(gate, 2)
        hold.set()
        for t in (first, t1, t2):
            t.join(5)
        self.assertEqual(order, ["running", "buy-a", "mayday-a"])

    def test_one_at_a_time_and_released_on_error(self):
        gate = PriorityOrderGate()
        active, peak = [0], [0]
        lock = threading.Lock()

        def work(i):
            try:
                with gate.slot(str(i), PRIORITY_NORMAL):
                    with lock:
                        active[0] += 1
                        peak[0] = max(peak[0], active[0])
                    time.sleep(0.01)
                    with lock:
                        active[0] -= 1
                    if i == 0:
                        raise RuntimeError("boom")
            except RuntimeError:
                pass

        threads = [threading.Thread(target=work, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        self.assertEqual(peak[0], 1)
        self.assertEqual(gate.waiting_count(), 0)
        with gate.slot("again"):
            pass


if __name__ == "__main__":
    unittest.main()
