"""--json on status, config-show, analytics, last-bets and session-bets: one document on stdout
in WolfBet's envelope, valid against its contract schema, and the Rich view unchanged.

The Rich snapshots in fixtures/cli_v1/snapshots were captured from the commands before they
were split into a data function and a renderer; set DUCKDICE_WRITE_SNAPSHOTS=1 to capture
again. config_show.txt then gained one row by hand, faucet, the only change to the Rich view.

Reference: wolfbet/tests/test_phase11g_json_outputs.py and goated's test of the same name.
"""

import hashlib
import io
import json
import os
import sqlite3

import pytest
from rich.console import Console

import duckdice as dd

_HERE = os.path.dirname(os.path.abspath(__file__))
_FIXTURES = os.path.join(_HERE, "fixtures", "cli_v1")
_SNAPSHOTS = os.path.join(_FIXTURES, "snapshots")
# The dashboard checkout to compare with; CASINO_DASHBOARD_DIR points at another one.
_CONTRACTS = os.path.join(
    os.environ.get("CASINO_DASHBOARD_DIR")
    or os.path.join(os.path.dirname(os.path.dirname(_HERE)), "casino-dashboard"),
    "contracts", "schemas")

API_KEY = "dd_live_0123456789abcdefSECRET9876"
PROXY = "http://proxyuser:proxypass@10.0.0.1:8080"
EVENTS_URL = "redis://duckdice-pub:redispass@127.0.0.1:6379/0"
SECRETS = ("0123456789abcdefSECRET", "proxypass", "proxyuser", "redispass")

_SESSIONS = [
    # id, start, end, cur, game, strategy, base, mult, bets, wins, losses, profit, wagered,
    # start_bal, end_bal, mws, mls, hi_bal, lo_bal, hi_win, big_loss, bpm, bps,
    # peak_bps, low_bps, peak_bpm, low_bpm, lane
    (1, "2026-11-10T10:00:00", "2026-11-10T10:30:00", "doge", "dice", "Martingale",
     0.0001, 2.0, 6, 3, 3, 0.0004, 0.0012, 1.0, 1.0004, 2, 3, 1.0006, 0.9997,
     0.0002, 0.0004, 12.0, 0.2, 5, 1, 300, 60, 1),
    (2, "2026-11-11T09:00:00", "2026-11-11T09:20:00", "doge", "dice", "Flat Bet",
     0.0002, 1.5, 3, 1, 2, -0.0002, 0.0006, 1.0004, 1.0002, 1, 2, 1.0005, 1.0001,
     0.0001, 0.0002, 9.0, 0.15, 3, 1, 180, 60, 2),
    (3, "2026-11-12T08:00:00", "2026-11-12T08:05:00", "doge", "dice", "Flat Bet",
     0.0001, 2.0, 0, 0, 0, 0.0, 0.0, 1.0002, 1.0002, 0, 0, 1.0002, 1.0002,
     0.0, 0.0, 0.0, 0.0, 0, 0, 0, 0, 3),
    (4, "2026-11-12T12:00:00", "2026-11-12T13:00:00", "doge", "dice", "Martingale",
     0.0001, 2.0, 10, 6, 4, 0.0009, 0.002, 1.0002, 1.0011, 3, 2, 1.0012, 1.0,
     0.0003, 0.0002, 10.0, 0.17, 4, 1, 240, 60, None),
]

_BETS = [
    # session_id, timestamp, amount, multiplier, rule, bet_value, result_value, state,
    # profit, balance_after
    (1, "2026-11-10T10:00:01", 0.0001, 2.0, "under", 49.5, 30.12, "win", 0.0001, 1.0001),
    (1, "2026-11-10T10:00:02", 0.0001, 2.0, "under", 49.5, 20.50, "win", 0.0001, 1.0002),
    (1, "2026-11-10T10:00:03", 0.0001, 2.0, "under", 49.5, 80.00, "loss", -0.0001, 1.0001),
    (1, "2026-11-10T10:00:04", 0.0002, 2.0, "under", 49.5, 70.00, "loss", -0.0002, 0.9999),
    (1, "2026-11-10T10:00:05", 0.0004, 2.0, "under", 49.5, 90.00, "loss", -0.0004, 0.9997),
    (1, "2026-11-10T10:00:06", 0.0008, 2.0, "under", 49.5, 10.00, "win", 0.0009, 1.0004),
    (2, "2026-11-11T09:00:01", 0.0002, 1.5, "over", 66.0, 20.20, "loss", -0.0002, 1.0002),
    (2, "2026-11-11T09:00:02", 0.0002, 1.5, "over", 66.0, 80.00, "win", 0.0001, 1.0003),
    (2, "2026-11-11T09:00:03", 0.0002, 1.5, "over", 66.0, 10.10, "loss", -0.0001, 1.0002),
]

_STATE = {
    "pid": None, "session_id": 4, "uptime_sec": 3600, "run_uptime_sec": 7200,
    "currency": "doge", "strategy": "Martingale", "strategy_key": "2",
    "multiplier": 2.0, "rule": "under", "game": "dice",
    "loss_mult": 2.0, "base_bet": 0.0002, "current_bet": 0.0004, "highest_bet": 0.0008,
    "start_balance": 1.0002, "current_balance": 1.0011, "highest_balance": 1.0012,
    "lowest_balance": 1.0, "profit": 0.0009, "wagered": 0.002, "total_bets": 10, "wins": 6,
    "losses": 4, "current_streak": -2, "max_win_streak": 3, "max_loss_streak": 2,
    "highest_win": 0.0003, "biggest_loss": 0.0002, "bets_per_minute": 10.0,
    "bets_per_second": 0.17, "peak_bps": 4, "low_bps": 1, "peak_bpm": 240, "low_bpm": 60,
    "max_profit": 0.01, "max_loss": 0.005, "stop_on_balance": None,
    "profit_increment": 0.0001, "profit_threshold": 0.001, "profit_increment_scope": "run",
    "next_profit_milestone": 0.002, "run_profit_total": 0.0015, "run_first_session": 1,
    "run_bumps": 1, "api_p50_ms": 40.0, "api_p99_ms": 120.0, "api_peak_ms": 300.0,
    "events": {"enabled": True, "running": True, "connected": True, "sent": 120,
               "dropped": 1, "overflow": 0, "last_error": None},
    "status": "Betting", "updated_at": "2026-11-12T13:00:00", "rule_count": 0,
}

_CONFIG = {
    "api_key": API_KEY, "currency": "doge", "game": "dice", "rule": "under",
    "multiplier": 2.0, "strategy": "Martingale", "strategy_key": "2", "base_bet": 0.0001,
    "loss_mult": 2.0, "max_profit": 0.01, "max_loss": 0.005, "recurring": True,
    "recurring_delay": 60, "streak_delay_loss": [3, 5], "proxy": PROXY, "events_enabled": True,
    "events_url": EVENTS_URL, "faucet": False,
    "lanes": {"count": 3, "split": "bet",
              "overrides": {"2": {"multiplier": 3.0}, "3": {"max_loss": 0.002}}},
}


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Fixture DB, lane state files and config, a fresh BotState and a fixed-width console."""
    dd.init_db()
    conn = sqlite3.connect(dd.DB_PATH)
    conn.executemany(
        "INSERT INTO sessions (id, started_at, ended_at, currency, game, strategy, base_bet, "
        "multiplier, total_bets, wins, losses, profit, wagered, start_balance, end_balance, "
        "max_win_streak, max_loss_streak, highest_balance, lowest_balance, highest_win, "
        "biggest_loss, bets_per_minute, bets_per_second, peak_bps, low_bps, peak_bpm, "
        "low_bpm, lane) VALUES (" + ",".join("?" * 28) + ")", _SESSIONS)
    conn.executemany(
        "INSERT INTO bets (session_id, timestamp, amount, multiplier, rule, bet_value, "
        "result_value, state, profit, balance_after) VALUES (?,?,?,?,?,?,?,?,?,?)", _BETS)
    conn.commit()
    conn.close()

    base_state = str(tmp_path / "live.json")
    monkeypatch.setattr(dd, "_BASE_STATE_PATH", base_state)
    monkeypatch.setattr(dd, "STATE_PATH", base_state)
    with open(base_state, "w") as f:
        json.dump(_STATE, f)
    with open(dd.CONFIG_PATH, "w") as f:
        json.dump(_CONFIG, f)
    os.chmod(dd.CONFIG_PATH, 0o600)
    monkeypatch.delenv("DUCKDICE_EVENTS_URL", raising=False)
    monkeypatch.delenv("DUCKDICE_API_KEY", raising=False)
    buf = io.StringIO()
    monkeypatch.setattr(dd, "console", Console(file=buf, width=160, color_system=None,
                                               force_terminal=False, legacy_windows=False))
    return {"buf": buf, "tmp": str(tmp_path)}


_RICH_CASES = {
    "status":           lambda: dd.cmd_status(),
    "config_show":      lambda: dd.cmd_config_show(),
    "analytics":        lambda: dd.cmd_analytics(),
    "analytics_window": lambda: dd.cmd_analytics(since="2026-11-11 00:00", lane=1),
    "last_bets":        lambda: dd.cmd_last_bets(5),
    "session_bets":     lambda: dd.cmd_session_bets(1),
}


def _rich_text(env, case: str) -> str:
    _RICH_CASES[case]()
    # The window label's ellipsis comes from casino-shared; the snapshot keeps it as ASCII.
    text = env["buf"].getvalue().replace("\u2026", "...")
    return text.replace(env["tmp"], "<tmp>").replace(f"v{dd.VERSION}", "v<version>")


@pytest.mark.parametrize("case", sorted(_RICH_CASES))
def test_rich_output_unchanged(env, case):
    path = os.path.join(_SNAPSHOTS, f"{case}.txt")
    text = _rich_text(env, case)
    if os.environ.get("DUCKDICE_WRITE_SNAPSHOTS") == "1":
        os.makedirs(_SNAPSHOTS, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    with open(path, encoding="utf-8") as f:
        assert text == f.read()


# -- --json: one document per command, valid against its contract schema --
def _schema(name: str) -> dict:
    with open(os.path.join(_FIXTURES, f"duckdice-cli-{name}-v1.json")) as f:
        return json.load(f)


def _validate(doc: dict, name: str) -> None:
    import jsonschema
    jsonschema.Draft202012Validator(_schema(name)).validate(doc)


_JSON_CASES = {
    "status":           ("status", lambda: dd.cmd_status(as_json=True)),
    "config_show":      ("config-show", lambda: dd.cmd_config_show(as_json=True)),
    "analytics":        ("analytics", lambda: dd.cmd_analytics(as_json=True)),
    "analytics_window": ("analytics", lambda: dd.cmd_analytics(since="2026-11-11 00:00", lane=1,
                                                               as_json=True)),
    "last_bets":        ("last-bets", lambda: dd.cmd_last_bets(5, as_json=True)),
    "session_bets":     ("session-bets", lambda: dd.cmd_session_bets(1, as_json=True)),
}


def _json_doc(capsys, case: str) -> dict:
    schema, run = _JSON_CASES[case]
    run()
    out = capsys.readouterr().out
    assert out.count("\n") == 1, out
    doc = json.loads(out)
    _validate(doc, schema)
    return doc


@pytest.mark.parametrize("case", sorted(_JSON_CASES))
def test_each_document_is_one_line_valid_and_leaks_no_secret(env, capsys, case):
    doc = _json_doc(capsys, case)
    assert doc["v"] == 1 and "error" not in doc
    text = json.dumps(doc)
    assert not any(secret in text for secret in SECRETS), case
    assert env["buf"].getvalue() == "", "the Rich console stays silent under --json"


def test_status_document_is_the_state_file_and_whether_it_runs(env, capsys):
    doc = _json_doc(capsys, "status")
    assert doc["running"] is False
    assert (doc["state"]["session_id"], doc["state"]["profit"]) == (4, 0.0009)


def test_config_document_masks_every_credential(env, capsys):
    doc = _json_doc(capsys, "config_show")
    assert doc["api_key"] == {"set": True, "masked": "dd_live_...9876"}
    assert doc["config"]["proxy"] == "http://10.0.0.1:8080"
    assert doc["config"]["events_url"] == "redis://127.0.0.1:6379"
    assert (doc["lanes"], doc["lane_split"]) == (3, "bet")
    assert doc["lane_overrides"] == {"2": {"multiplier": 3.0}, "3": {"max_loss": 0.002}}
    assert doc["config_file"]["mode"] == "0o600"


def test_faucet_is_a_service_wide_setting_never_a_lane_override(env, capsys):
    with open(dd.CONFIG_PATH, "w") as f:
        json.dump({**_CONFIG, "faucet": True,
                   "lanes": {"count": 1, "overrides": {"2": {"faucet": False,
                                                             "multiplier": 3.0}}}}, f)
    doc = _json_doc(capsys, "config_show")
    assert doc["config"]["faucet"] is True
    assert doc["lane_overrides"] == {"2": {"multiplier": 3.0}}


def test_analytics_document_has_the_window_totals_and_groups(env, capsys):
    whole = _json_doc(capsys, "analytics")
    assert (whole["lifetime"]["sessions_total"], whole["lifetime"]["bets_total"]) == (4, 19)
    assert [r["game"] for r in whole["by_game"]] == ["Dice"]
    assert [r["lane"] for r in whole["by_lane"]] == ["Lane 1", "Lane 2", "Lane 3"]
    window = _json_doc(capsys, "analytics_window")
    assert window["window"] == {"since": "2026-11-11T00:00", "until": None, "lane": 1}
    assert window["lifetime"]["sessions_total"] == 1


def test_bet_documents_carry_wolfbets_rows(env, capsys):
    last = _json_doc(capsys, "last_bets")["bets"]
    assert [b["id"] for b in last] == [9, 8, 7, 6, 5]
    assert set(last[0]) == {"id", "session_id", "timestamp", "amount", "result_value", "state",
                            "profit", "balance_after"}
    one = _json_doc(capsys, "session_bets")
    assert (one["session"]["id"], one["uptime_sec"]) == (1, 1800)
    assert one["streaks"] == {"win": {"1": 1, "2": 1}, "loss": {"3": 1}}
    assert len(one["bets"]) == 6


# -- empty and failed reads: WolfBet's codes and exit codes --
def _error(capsys) -> dict:
    doc = json.loads(capsys.readouterr().out)
    assert set(doc) == {"v", "error"} and set(doc["error"]) == {"code", "message"}
    return doc["error"]


def test_no_state_file_is_simply_not_running(capsys):
    dd.cmd_status(as_json=True)
    doc = json.loads(capsys.readouterr().out)
    _validate(doc, "status")
    assert doc == {"v": 1, "running": False, "state": None}


def test_an_unreadable_state_file_exits_1(capsys):
    with open(dd.STATE_PATH, "w") as f:
        f.write("{not json")
    with pytest.raises(SystemExit) as e:
        dd.cmd_status(as_json=True)
    assert e.value.code == 1
    assert _error(capsys)["code"] == "state_unreadable"


def test_no_config_exits_1(capsys):
    with pytest.raises(SystemExit) as e:
        dd.cmd_config_show(as_json=True)
    assert e.value.code == 1
    assert _error(capsys)["code"] == "no_config"


@pytest.mark.parametrize("run", [
    lambda: dd.cmd_analytics(as_json=True),
    lambda: dd.cmd_last_bets(5, as_json=True),
    lambda: dd.cmd_session_bets(1, as_json=True),
])
def test_no_database_says_so_and_creates_none(capsys, run):
    run()
    assert _error(capsys)["code"] == "no_database"
    assert not os.path.exists(dd.DB_PATH)


def test_an_unknown_session_and_a_bad_window_have_their_codes(env, capsys):
    dd.cmd_session_bets(99, as_json=True)
    assert _error(capsys) == {"code": "session_not_found", "message": "Session #99 not found."}
    dd.cmd_analytics(since="not a date", as_json=True)
    assert _error(capsys)["code"] == "invalid_window"


def test_an_empty_database_is_an_empty_document_not_an_error(capsys):
    dd.init_db()
    dd.cmd_last_bets(5, as_json=True)
    assert json.loads(capsys.readouterr().out) == {"v": 1, "bets": []}


# -- the contract copies are the dashboard's files, byte for byte --
def test_schema_copies_match_their_checksums_and_the_contracts():
    with open(os.path.join(_FIXTURES, "SHA256SUMS")) as f:
        sums = dict(line.split()[::-1] for line in f if line.strip())
    assert sorted(sums) == sorted(n for n in os.listdir(_FIXTURES) if n.endswith(".json"))
    for name, digest in sums.items():
        with open(os.path.join(_FIXTURES, name), "rb") as f:
            data = f.read()
        assert hashlib.sha256(data).hexdigest() == digest, name
        with open(os.path.join(_CONTRACTS, name), "rb") as f:
            assert f.read() == data, f"{name} differs from the dashboard contract"
