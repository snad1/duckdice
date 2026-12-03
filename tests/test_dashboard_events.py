"""Dashboard events from the duckdice CLI: bets, state and lifecycle on duckdice:* streams.

The publisher talks to a fake Redis client and the bot to the fake casino, so
nothing leaves the process. Covers the bet event against the stored row, the
state snapshot, lifecycle moments, the events_enabled / events_url config
keys, the --status row, --events-check, and the contract fixtures.

Run: APP_ENV=testing .venv-test/bin/python -m pytest duckdice/tests/test_dashboard_events.py -q
"""

import hashlib
import io
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
import types

import pytest
from rich.console import Console

import duckdice as go
from shared.core.events import EventPublisher

_HERE = os.path.dirname(os.path.abspath(__file__))
_FIXTURES = os.path.join(_HERE, "fixtures", "events_v1")
_PASSWORD = "pw-" + "only-in-tests"
_URL = f"redis://publisher:{_PASSWORD}@10.0.0.5:6379/0?ssl_cert_reqs=none"
BETS = 30
_SAVED_BET = {"amount": 0.01, "multiplier": 2.0, "bet_value": 49.5,
              "result_value": 4231.0, "state": "win"}


class _FakePipe:
    def __init__(self, client):
        self._client = client
        self._ops = []

    def xadd(self, stream, fields, maxlen=None, approximate=False):
        self._ops.append((stream, fields["data"]))

    def execute(self):
        if self._client.fail:
            raise ConnectionError("redis down")
        self._client.entries.extend(self._ops)


class _FakeRedis:
    def __init__(self, fail=False):
        self.fail = fail
        self.entries = []

    def pipeline(self, transaction=True):
        return _FakePipe(self)


class _Recorder:
    """Stands in for the publisher: records what the bot emits."""

    def __init__(self):
        self.calls = []

    def reserve(self):
        return True

    def emit_bet(self, fields, uid=None):
        self.calls.append(("bet", fields))

    def emit_state(self, snapshot, uid=None):
        self.calls.append(("state", snapshot))

    def emit_lifecycle(self, kind, data, uid=None):
        self.calls.append((kind, data))

    def stats(self):
        return {}

    def stop(self, timeout=None):
        pass

    def kinds(self):
        return [k for k, _ in self.calls]


def _wait(cond, timeout=5.0):
    # time.sleep is stubbed by the suite's conftest; Event.wait is not.
    pause = threading.Event()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        pause.wait(0.01)
    return False


def _publisher(client, lane=1):
    return EventPublisher("redis://unused", stream_prefix="duckdice",
                          bet_fields=go.BET_EVENT_FIELDS, lane=lane, client=client)


@pytest.fixture
def events_reset(monkeypatch):
    monkeypatch.setattr(go, "_event_publisher", None)
    monkeypatch.setattr(go, "_events_next_state", 0.0)
    monkeypatch.setattr(go, "_events_last_paused", False)
    monkeypatch.delenv("DUCKDICE_EVENTS_URL", raising=False)
    yield
    go._stop_events()


@pytest.fixture
def bot(cli_state, fake_casino, events_reset):
    """Flat dice bot on the fake casino: win, win, loss, repeated."""
    fake_casino.queue(*(["win", "win", "loss"] * (BETS // 3)))
    cli_state(max_bets=BETS, db_write_mode="sync")
    return go


@pytest.fixture
def rec(cli_state, events_reset, monkeypatch):
    cli_state()
    r = _Recorder()
    monkeypatch.setattr(go, "_event_publisher", r)
    return r


@pytest.fixture
def cfg(cli_state, events_reset, monkeypatch):
    """Captured console and a publisher factory that records each URL it was built for."""
    cli_state()
    go.state.events_enabled, go.state.events_url = False, None
    out = io.StringIO()
    monkeypatch.setattr(go, "console", Console(file=out, width=200, color_system=None))
    built = []

    def factory(url, **kw):
        client = _FakeRedis()
        built.append((url, client))
        return EventPublisher(url, client=client, **kw)
    monkeypatch.setattr(go, "EventPublisher", factory)
    return types.SimpleNamespace(out=out, built=built)


def _write_config(**data):
    with open(go.CONFIG_PATH, "w") as f:
        json.dump(data, f)


def _rows():
    conn = sqlite3.connect(go.DB_PATH)
    try:
        return conn.execute(
            "SELECT session_id, amount, multiplier, rule, bet_value, result_value, "
            "state, profit, balance_after FROM bets ORDER BY id").fetchall()
    finally:
        conn.close()


# -- bet events --------------------------------------------------------

def test_flag_off_starts_nothing_and_bets_as_usual(bot, run_cli):
    bot._start_events()
    run_cli()
    assert bot.state.total_bets == BETS and len(_rows()) == BETS
    assert bot._event_publisher is None
    assert not any(t.name == "EventPublisher" for t in threading.enumerate())


def test_one_bet_event_per_bet_matching_the_stored_row(bot, run_cli):
    client = _FakeRedis()
    pub = _publisher(client, lane=3)
    assert pub.start()
    bot._event_publisher = pub
    run_cli()
    pub.stop()

    rows = _rows()
    bets = [json.loads(d) for s, d in client.entries if s == "duckdice:bets"]
    assert len(rows) == len(bets) == BETS
    assert [e["seq"] for e in bets] == sorted(e["seq"] for e in bets)
    assert all(e["svc"] == "duckdice" and e["lane"] == 3 for e in bets)
    for i, (event, row) in enumerate(zip(bets, rows), 1):
        p = event["payload"]
        assert list(p) == list(go.BET_EVENT_FIELDS)
        assert tuple(p[k] for k in go.BET_EVENT_FIELDS[:9]) == row
        assert p["faucet"] is False
        assert p["total_bets"] == i
    last = bets[-1]["payload"]
    assert last["session_profit"] == pytest.approx(bot.state.profit)
    assert last["api_ms"] == pytest.approx(bot.state._last_api_ms)
    assert {r[6] for r in rows} == {"win", "loss"}


def test_a_faucet_bet_says_so(bot, run_cli, fake_casino):
    fake_casino.faucet_balance = 10.0
    client = _FakeRedis()
    pub = _publisher(client)
    assert pub.start()
    bot._event_publisher = pub
    bot.state.faucet = True
    run_cli()
    pub.stop()
    bets = [json.loads(d)["payload"] for s, d in client.entries if s == "duckdice:bets"]
    assert len(bets) == BETS and all(p["faucet"] is True for p in bets)


def test_redis_failing_never_changes_betting(bot, run_cli):
    pub = _publisher(_FakeRedis(fail=True))
    assert pub.start()
    bot._event_publisher = pub
    run_cli()
    assert bot.state.total_bets == BETS and len(_rows()) == BETS
    assert _wait(lambda: pub.stats()["dropped"] + pub.stats()["overflow"] >= BETS)
    assert pub.stats()["sent"] == 0
    pub.stop(timeout=0.5)


def test_async_write_mode_also_emits(bot, run_cli):
    bot.state.db_write_mode = "async"
    bot._start_bet_writer()
    client = _FakeRedis()
    pub = _publisher(client)
    assert pub.start()
    bot._event_publisher = pub
    run_cli()
    bot._stop_bet_writer(timeout=5.0)
    pub.stop()
    assert sum(1 for s, _ in client.entries if s == "duckdice:bets") == BETS
    assert len(_rows()) == BETS


def test_a_failing_emit_never_stops_the_save_path(cli_state, events_reset, monkeypatch):
    cli_state()
    pub = _publisher(_FakeRedis())
    assert pub.start()

    def broken(fields, uid=None):
        raise TypeError("cannot encode")

    monkeypatch.setattr(pub, "emit_bet", broken)
    go._event_publisher = pub
    go._db_save_bet_dispatch(_SAVED_BET, 0.01, 10.01)
    go._stop_events()
    assert len(_rows()) == 1


def test_start_events_needs_flag_and_url(cfg, monkeypatch, caplog):
    go._start_events()
    assert cfg.built == [] and go._event_publisher is None

    go.state.events_enabled = True
    with caplog.at_level(logging.WARNING, logger=go.logger.name):
        go._start_events()
    assert cfg.built == [] and "no events_url" in caplog.text

    monkeypatch.setattr(go, "EventPublisher", EventPublisher)
    go.state.events_url = _URL
    monkeypatch.setitem(sys.modules, "redis", None)
    with caplog.at_level(logging.INFO, logger=go.logger.name):
        go._start_events()
    assert go._event_publisher is None
    assert _PASSWORD not in caplog.text


def test_stop_events_flushes_and_clears(cli_state, events_reset):
    cli_state()
    client = _FakeRedis()
    pub = _publisher(client)
    pub.start()
    go._event_publisher = pub
    go._db_save_bet_dispatch(_SAVED_BET, 0.01, 10.01)
    go._stop_events()
    assert go._event_publisher is None and len(client.entries) == 1


# -- state and lifecycle -----------------------------------------------

_VOLATILE = {"updated_at", "uptime_sec", "run_uptime_sec"}


def test_state_file_is_the_snapshot(rec):
    written = go._save_state_file()
    with open(go.STATE_PATH) as f:
        on_disk = json.load(f)
    strip = lambda d: {k: v for k, v in d.items() if k not in _VOLATILE}  # noqa: E731
    assert strip(on_disk) == strip(written) == strip(json.loads(json.dumps(go._state_snapshot())))


def test_the_state_says_whether_faucet_mode_is_on(rec, monkeypatch):
    """The dashboard shows a faucet badge and refuses Add lane from this field."""
    monkeypatch.setattr(go.state, "faucet", False)
    assert go._state_snapshot()["faucet"] is False
    monkeypatch.setattr(go.state, "faucet", True)
    assert go._save_state_file()["faucet"] is True


def test_state_goes_out_every_two_seconds_without_secrets(rec, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(go.time, "monotonic", lambda: clock[0])
    marker = "leak-check-" + "marker"
    go.state.api_key = marker
    go.state.proxy = f"http://user:{_PASSWORD}@1.2.3.4:8080"
    go._events_tick()
    go._events_tick()
    clock[0] += 2.0
    go._events_tick()

    states = [d for k, d in rec.calls if k == "state"]
    assert len(states) == 2
    assert set(states[0]) == set(go._state_snapshot())
    text = json.dumps(states[0])
    assert marker not in text and _PASSWORD not in text
    assert "api_key" not in states[0]


def test_pause_and_resume_are_sent_once_per_change(rec):
    go.state.paused = True
    go._events_tick()
    go._events_tick()
    go.state.paused = False
    go._events_tick()
    assert [k for k in rec.kinds() if k in ("pause", "resume")] == ["pause", "resume"]


def test_reload_sends_applied_fields_with_proxy_masked(rec):
    go.state.max_bets = None
    _write_config(proxy=f"http://user:{_PASSWORD}@1.2.3.4:8080", max_bets=50)
    go._sig_reload(None, None)
    reloads = [d for k, d in rec.calls if k == "reload"]
    assert len(reloads) == 1
    applied = reloads[0]["applied"]
    assert applied["max_bets"] == [None, 50] and "proxy" in applied
    assert _PASSWORD not in json.dumps(reloads[0])


def test_recurring_restart_closes_cycles_and_opens(cli_state, fake_casino, run_cli,
                                                   events_reset, monkeypatch):
    fake_casino.queue("win", "win", "loss")
    cli_state(max_bets=2, recurring=True, recurring_delay=0)
    r = _Recorder()
    monkeypatch.setattr(go, "_event_publisher", r)
    first = go.state.session_id
    run_cli()

    life = [(k, d) for k, d in r.calls if k not in ("bet", "state")]
    assert [k for k, _ in life[:3]] == ["session_close", "cycle", "session_open"]
    close, cycle, opened = (d for _, d in life[:3])
    assert close["session_id"] == first and close["total_bets"] == 2
    assert cycle["from_session_id"] == first and cycle["delay_s"] == 0
    assert cycle["reason"].startswith("Max bets")
    assert opened["session_id"] != first and opened["game"] == "dice"


def test_start_events_announces_start_and_current_session(cfg):
    go.state.events_enabled, go.state.events_url, go.state.lane = True, "redis://unused", 2
    go._start_events()
    client = cfg.built[-1][1]
    go._stop_events()

    events = [json.loads(d) for _, d in client.entries]
    assert [e["payload"]["kind"] for e in events] == ["start", "session_open"]
    start = events[0]["payload"]["data"]
    assert start["version"] == go.VERSION and start["lane"] == 2
    assert start["game"] == "dice" and start["multiplier"] == 2.0 and start["rule"] == "over"
    assert events[1]["payload"]["data"]["session_id"] == go.state.session_id
    assert all(e["lane"] == 2 and e["svc"] == "duckdice" for e in events)


@pytest.mark.parametrize("insufficient, expected", [
    (True, ["error", "session_close", "stop"]),
    (False, ["session_close", "stop"]),
])
def test_session_end_events(rec, insufficient, expected):
    go.state._insufficient_balance = insufficient
    go.state.status = "STOPPED: Insufficient balance" if insufficient else "STOPPED: Max bets"
    go._emit_session_end()
    assert rec.kinds() == expected
    assert rec.calls[-1][1] == {"reason": go.state.status}


def test_everything_is_a_no_op_without_a_publisher(rec, monkeypatch):
    monkeypatch.setattr(go, "_event_publisher", None)
    go.state.paused = True
    go._events_tick()
    go._emit_session_end()
    go._db_start_session()
    go._sig_reload(None, None)
    assert rec.calls == []


# -- config keys ---------------------------------------------------------

def test_keys_are_registered_everywhere():
    for key in ("events_enabled", "events_url"):
        assert key in go._CONFIG_KEYS
        assert key in go._TWEAK_PARAMS
        assert key in go._LANE_FORBIDDEN_KEYS
        assert key in go._LIVE_RELOAD_KEYS
        assert any(f == key for f, _ in go._CONFIG_SHOW_FIELDS)
        assert key not in go._PRESET_KEYS


@pytest.mark.parametrize("value, expected", [("on", True), ("true", True), ("1", True),
                                             ("off", False), ("false", False), ("0", False)])
def test_events_enabled_accepts_on_off(cfg, value, expected):
    go._apply_mutation({"events_enabled": value})
    assert go.state.events_enabled is expected


def test_events_enabled_rejects_other_values(cfg):
    with pytest.raises(ValueError, match="on or off"):
        go._apply_mutation({"events_enabled": "maybe"})


@pytest.mark.parametrize("url", ["redis://127.0.0.1:6379/0", "rediss://cache.example:6380",
                                 "unix:///run/redis/redis.sock", _URL])
def test_events_url_accepts_redis_schemes(cfg, url):
    msgs = go._apply_mutation({"events_url": url})
    assert go.state.events_url == url
    assert _PASSWORD not in " ".join(msgs)


@pytest.mark.parametrize("url", ["http://10.0.0.5:6379", "redis://", "redis://:pw@:99999",
                                 f"ftp://u:{_PASSWORD}@h"])
def test_events_url_rejects_other_urls_without_echoing_them(cfg, url):
    with pytest.raises(ValueError) as exc:
        go._apply_mutation({"events_url": url})
    assert _PASSWORD not in str(exc.value)
    assert "redis://host" in str(exc.value)


def test_events_url_off_clears_it(cfg):
    go.state.events_url = _URL
    go._apply_mutation({"events_url": "off"})
    assert go.state.events_url is None


def test_redacted_url_hides_credentials_and_query():
    assert go._redact_url(_URL) == "redis://10.0.0.5:6379"
    assert go._redact_url("unix:///run/redis.sock") == "unix:///run/redis.sock"
    assert go._redact_url(None) == "off"
    assert go._fmt_config_value("events_url", None) == "[dim]off[/]"
    assert _PASSWORD not in go._fmt_config_value("events_url", _URL)


def test_config_round_trip_and_a_saved_url_beats_the_env(cfg, monkeypatch):
    go.state.events_enabled, go.state.events_url = True, _URL
    go.save_config()
    go.state.events_enabled, go.state.events_url = False, None
    assert go.load_config()
    assert go.state.events_enabled is True and go.state.events_url == _URL

    monkeypatch.setenv("DUCKDICE_EVENTS_URL", "redis://override:6379")
    assert go.load_config()
    assert go.state.events_url == _URL

    go.state.events_url = None
    go.save_config()
    assert go.load_config()
    assert go.state.events_url == "redis://override:6379"


def test_config_set_bad_url_exits_2_and_keeps_the_file(cfg):
    _write_config(currency="doge", events_enabled=False, events_url=None)
    before = open(go.CONFIG_PATH).read()
    with pytest.raises(SystemExit) as stop:
        go.cmd_config_set(["events_url=http://10.0.0.5:6379"])
    assert stop.value.code == 2
    assert open(go.CONFIG_PATH).read() == before
    assert "Mutation failed" in cfg.out.getvalue()


def test_config_show_redacts_events_url(cfg):
    _write_config(currency="doge", events_enabled=True, events_url=_URL)
    go.cmd_config_show()
    shown = cfg.out.getvalue()
    assert "redis://10.0.0.5:6379" in shown and _PASSWORD not in shown


def test_reload_turns_events_on_switches_url_and_turns_them_off(cfg):
    _write_config(events_enabled=True, events_url=_URL)
    go._sig_reload(None, None)
    first = go._event_publisher
    assert first is not None and cfg.built[-1][0] == _URL

    _write_config(events_enabled=True, events_url="redis://10.0.0.6:6379")
    go._sig_reload(None, None)
    assert go._event_publisher is not first
    assert cfg.built[-1][0] == "redis://10.0.0.6:6379"

    _write_config(events_enabled=False, events_url="redis://10.0.0.6:6379")
    go._sig_reload(None, None)
    assert go._event_publisher is None


def test_reload_event_shows_the_events_url_redacted(cfg):
    _write_config(events_enabled=True, events_url=_URL)
    go._sig_reload(None, None)
    client = cfg.built[-1][1]
    go._stop_events()

    events = [json.loads(d) for _, d in client.entries]
    reloads = [e["payload"]["data"] for e in events
               if e["type"] == "lifecycle" and e["payload"]["kind"] == "reload"]
    assert reloads == [{"applied": {"events_enabled": [False, True],
                                    "events_url": ["off", "redis://10.0.0.5:6379"]}}]
    assert all(_PASSWORD not in json.dumps(e) for e in events)


# -- status and events check ---------------------------------------------

def test_status_shows_events_row(cfg):
    go._save_state_file()
    go.cmd_status()
    assert re.search(r"Events\s+off", cfg.out.getvalue())

    cfg.out.truncate(0)
    cfg.out.seek(0)
    go.state.events_enabled, go.state.events_url = True, _URL
    go._start_events()
    go._save_state_file()
    go.cmd_status()
    text = cfg.out.getvalue()
    assert re.search(r"Events\s+on\s+· sent \d+\s+· dropped \d+\s+· connected", text)
    assert _PASSWORD not in text and "10.0.0.5" not in text


def test_snapshot_events_dict(cfg):
    assert go._state_snapshot()["events"] == {"enabled": False, "running": False}
    go.state.events_enabled, go.state.events_url = True, _URL
    go._start_events()
    ev = go._state_snapshot()["events"]
    assert ev["enabled"] and ev["running"]
    assert set(ev) >= {"queued", "sent", "dropped", "overflow", "connected", "last_error"}


def _fake_redis_module(ping):
    mod = types.ModuleType("redis")

    class Redis:
        @staticmethod
        def from_url(url, socket_connect_timeout=None, socket_timeout=None):
            assert socket_connect_timeout == 1 and socket_timeout == 1
            return types.SimpleNamespace(ping=ping)
    mod.Redis = Redis
    return mod


def test_events_check_off(cfg):
    _write_config(events_enabled=False)
    go.cmd_events_check()
    assert "Events: off" in cfg.out.getvalue()


def test_events_check_ok(cfg, monkeypatch):
    monkeypatch.setitem(sys.modules, "redis", _fake_redis_module(lambda: True))
    _write_config(events_enabled=True, events_url=_URL)
    go.cmd_events_check()
    text = cfg.out.getvalue()
    assert "Redis OK (redis://10.0.0.5:6379)" in text and _PASSWORD not in text


def test_events_check_unreachable(cfg, monkeypatch):
    def ping():
        raise ConnectionRefusedError(f"cannot reach {_URL}")
    monkeypatch.setitem(sys.modules, "redis", _fake_redis_module(ping))
    _write_config(events_enabled=True, events_url=_URL)
    go.cmd_events_check()
    text = cfg.out.getvalue()
    assert "Redis unreachable at redis://10.0.0.5:6379 (ConnectionRefusedError)" in text
    assert _PASSWORD not in text


def test_events_check_without_redis_package(cfg, monkeypatch):
    monkeypatch.setitem(sys.modules, "redis", None)
    _write_config(events_enabled=True, events_url=_URL)
    go.cmd_events_check()
    assert "redis package not installed" in cfg.out.getvalue()


def test_events_check_flag_runs_the_check(cfg, monkeypatch):
    _write_config(events_enabled=False)
    monkeypatch.setattr(sys, "argv", ["duckdice.py", "--events-check"])
    go.main()
    assert "Events: off" in cfg.out.getvalue()


# -- contract fixtures ---------------------------------------------------

@pytest.mark.parametrize("name, item", [
    ("bet", ("bet", 17, 1794945626123,
             (168, 0.01, 2.0, "under", 49.5, 4231.0, "win", 0.01, 12.345, 0.02, 4, 1, 38.4,
              True))),
    ("state", ("state", 18, 1794945626200, {
        "pid": 4242, "session_id": 168, "running": True, "paused": False,
        "currency": "doge", "game": "dice", "strategy": "Flat Bet", "total_bets": 4,
        "profit": 0.02, "current_balance": 12.345, "bets_per_second": 6.2})),
    ("lifecycle", ("lifecycle", 19, 1794945626300, ("session_close", {
        "session_id": 168, "total_bets": 4, "profit": 0.02,
        "reason": "Profit target reached"}))),
])
def test_encoder_matches_contract_fixtures(name, item):
    pub = _publisher(None, lane=2)
    pub.pid = 4242
    stream, text = pub.encode(item)
    with open(os.path.join(_FIXTURES, f"{name}.json")) as f:
        assert json.loads(text) == json.load(f)
    assert stream == f"duckdice:{'bets' if name == 'bet' else name}"


def test_fixture_copies_match_contract_checksums():
    with open(os.path.join(_FIXTURES, "SHA256SUMS")) as f:
        sums = dict(reversed(line.split()) for line in f if line.strip())
    assert set(sums) == {"bet.json", "state.json", "lifecycle.json"}
    for name, digest in sums.items():
        with open(os.path.join(_FIXTURES, name), "rb") as f:
            assert hashlib.sha256(f.read()).hexdigest() == digest, name


# The dashboard checkout to compare with; CASINO_DASHBOARD_DIR points at another one.
_CONTRACTS = os.path.join(
    os.environ.get("CASINO_DASHBOARD_DIR")
    or os.path.join(os.path.dirname(os.path.dirname(_HERE)), "casino-dashboard"),
    "contracts")


def test_fixtures_are_the_dashboard_contract():
    import jsonschema
    with open(os.path.join(_CONTRACTS, "schemas", "duckdice-events-v1.json")) as f:
        validator = jsonschema.Draft202012Validator(json.load(f))
    for name in ("bet.json", "state.json", "lifecycle.json", "SHA256SUMS"):
        with open(os.path.join(_FIXTURES, name), "rb") as mine, \
                open(os.path.join(_CONTRACTS, "fixtures", "duckdice", name), "rb") as theirs:
            assert mine.read() == theirs.read(), name
    for name in ("bet.json", "state.json", "lifecycle.json"):
        with open(os.path.join(_FIXTURES, name)) as f:
            validator.validate(json.load(f))
    with open(os.path.join(_FIXTURES, "bet.json")) as f:
        bet = json.load(f)
    for change in ({"faucet": None}, {"faucet": "yes"}, {"rule": "sideways"}, {"extra": 1}):
        broken = json.loads(json.dumps(bet))
        broken["payload"].update(change)
        if change == {"faucet": None}:
            del broken["payload"]["faucet"]
        assert not validator.is_valid(broken), change
