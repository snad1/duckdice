"""Always-run guard for the bet hot path: emitting never waits on Redis, and events off never loads redis.

Run: APP_ENV=testing .venv-test/bin/python -m pytest duckdice/tests/test_dashboard_bench_guard.py -q
"""

import gc
import os
import subprocess
import sys
import threading
import time

import duckdice as go
from shared.core.events import EventPublisher

_DD_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_BET = (1, 0.01, 2.0, "under", 49.5, 4231.0, "win", 0.01, 10.01, 0.01, 1, 1, 30.0, False)


class _StuckRedis:
    def __init__(self):
        self.release = threading.Event()
        self.blocked = threading.Event()

    def pipeline(self, transaction=True):
        return self

    def xadd(self, *args, **kwargs):
        pass

    def execute(self):
        self.blocked.set()
        self.release.wait(10)


def _stuck_publisher():
    client = _StuckRedis()
    pub = EventPublisher("redis://unused", stream_prefix="duckdice",
                         bet_fields=go.BET_EVENT_FIELDS, client=client)
    pub.start()
    pub.emit_bet(_BET)
    assert client.blocked.wait(2)
    return pub, client


def test_emit_stays_under_budget_while_the_sender_is_stuck():
    pub, client = _stuck_publisher()
    try:
        t0 = time.perf_counter()
        for _ in range(100_000):
            pub.emit_bet(_BET)
        elapsed_ms = (time.perf_counter() - t0) * 1000
    finally:
        client.release.set()
        pub.stop(timeout=2)
    assert elapsed_ms < 100, f"100k emits took {elapsed_ms:.0f} ms"


def test_queued_bets_leave_nothing_for_the_garbage_collector():
    pub, client = _stuck_publisher()
    try:
        gc.collect()
        gc.disable()
        try:
            before = gc.get_count()[0]
            for _ in range(10_000):
                pub.emit_bet(_BET)
            grown = gc.get_count()[0] - before
        finally:
            gc.enable()
    finally:
        client.release.set()
        pub.stop(timeout=2)
    assert grown < 100, f"{grown} GC-tracked objects left alive by 10k queued bets"


def test_events_off_never_loads_redis(tmp_path):
    env = dict(os.environ, APP_ENV="testing", HOME=str(tmp_path))
    env.pop("DUCKDICE_EVENTS_URL", None)
    code = (
        "import sys, threading; sys.path.insert(0, sys.argv[1]);"
        "import duckdice as go;"
        "go._start_events(); go._events_tick(); go._emit_session_end(); go._stop_events();"
        "assert go._event_publisher is None, 'publisher started';"
        "assert 'redis' not in sys.modules, 'redis imported';"
        "assert not any(t.name == 'EventPublisher' for t in threading.enumerate()), 'thread'"
    )
    result = subprocess.run([sys.executable, "-c", code, _DD_DIR],
                            capture_output=True, text=True, timeout=60, env=env)
    assert result.returncode == 0, result.stderr[-500:]
