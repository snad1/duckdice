"""A briefly locked database delays a session start; a crash stops the lane with its reason;
only lane 1 purges; the WAL is cut back after a checkpoint."""

import os
import sqlite3

import pytest

import duckdice as bot


@pytest.fixture
def lane(monkeypatch):
    monkeypatch.setattr(bot, "_emit_lifecycle", lambda *a, **k: None)
    bot.init_db()
    bot.state.lane = 3
    return bot.DB_PATH


def test_a_locked_database_is_waited_out_and_the_session_starts(lane, monkeypatch):
    real = bot._insert_session_row
    calls = []

    def locked_twice():
        calls.append(bot.state.status)
        if len(calls) <= 2:
            raise sqlite3.OperationalError("database is locked")
        return real()

    monkeypatch.setattr(bot, "_insert_session_row", locked_twice)
    sid = bot._db_start_session()
    assert len(calls) == 3
    assert calls[-1] == bot.DB_LOCKED_STATUS
    with sqlite3.connect(lane) as conn:
        assert conn.execute("SELECT lane FROM sessions WHERE id = ?", (sid,)).fetchone() == (3,)


def test_a_database_locked_too_long_raises(lane, monkeypatch):
    def always_locked():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(bot, "_insert_session_row", always_locked)
    with pytest.raises(sqlite3.OperationalError):
        bot._db_start_session()


def test_other_database_errors_are_not_retried(lane, monkeypatch):
    calls = []

    def broken():
        calls.append(1)
        raise sqlite3.OperationalError("no such table: sessions")

    monkeypatch.setattr(bot, "_insert_session_row", broken)
    with pytest.raises(sqlite3.OperationalError):
        bot._db_start_session()
    assert calls == [1]


def test_a_crash_in_the_loop_stops_the_lane_with_the_reason(lane, monkeypatch):
    def crash():
        raise sqlite3.OperationalError("database is locked")

    saved = []
    monkeypatch.setattr(bot, "betting_loop", crash)
    monkeypatch.setattr(bot, "_db_save_session", lambda: saved.append("session"))
    monkeypatch.setattr(bot, "_save_state_file", lambda: saved.append("live"))
    bot.state.running = True
    bot._guarded_betting_loop()
    assert bot.state.running is False
    assert bot.state.status == "STOPPED: internal error: OperationalError: database is locked"
    assert bot.state.last_error == "internal error: OperationalError: database is locked"
    assert saved == ["session", "live"]


def test_only_lane_one_purges_bets(lane, monkeypatch):
    purged = []
    monkeypatch.setattr(bot, "purge_live_bets", lambda *a, **k: purged.append(a) or 0)
    bot.state.running = True
    bot._retention_worker()
    assert purged == []


def test_lane_one_purges_in_batches_without_vacuum(lane, monkeypatch):
    calls = []

    def purge(path, **kwargs):
        calls.append((path, kwargs))
        bot.state.running = False
        return 0

    monkeypatch.setattr(bot, "purge_live_bets", purge)
    bot.state.lane, bot.state.purge_days, bot.state.running = 1, 1, True
    bot._retention_worker()
    assert calls == [(lane, {"bet_age_days": 1})]


def test_connections_cap_the_wal(lane):
    conn = bot._db_conn()
    try:
        assert conn.execute("PRAGMA journal_size_limit").fetchone()[0] == bot._WAL_SIZE_LIMIT_BYTES
    finally:
        conn.close()


def test_wal_is_cut_back_to_the_limit_after_a_checkpoint(lane, monkeypatch):
    monkeypatch.setattr(bot, "_WAL_SIZE_LIMIT_BYTES", 256 * 1024)
    conn = bot._db_conn()
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS ballast (data BLOB)")
        conn.executemany("INSERT INTO ballast VALUES (?)", [(b"x" * 4096,)] * 1000)
        conn.commit()
        assert os.path.getsize(lane + "-wal") > 1024 * 1024
        conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
        conn.execute("INSERT INTO ballast VALUES (x'00')")
        conn.commit()
        assert os.path.getsize(lane + "-wal") <= 256 * 1024
    finally:
        conn.close()
