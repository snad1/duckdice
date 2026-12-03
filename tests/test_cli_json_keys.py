"""Vault keys as JSON: --key-list, --key-put, --key-rotate and --key-delete in WolfBet's documents
for the dashboard's Keys page, the Rich output unchanged, no secret ever printed.

The Rich snapshots in fixtures/cli_v1/snapshots/key_*.txt were captured from cmd_key before it
learned JSON; set DUCKDICE_WRITE_SNAPSHOTS=1 to capture again.

Reference: wolfbet/wolfbet.py cmd_key, goated's test of the same name and
casino-dashboard/backend/app/api/keys.py KeyOut.
"""

import io
import json
import os
import sys

import pytest
from rich.console import Console

import duckdice as dd

_HERE = os.path.dirname(os.path.abspath(__file__))
_SNAPSHOTS = os.path.join(_HERE, "fixtures", "cli_v1", "snapshots")

MAIN = "duckdice-main-key-0123456789abcdef"
FRIEND = "duckdice-friend-key-fedcba9876543210"
NEWER = "duckdice-friend-key-rotated-55554444"
SECRETS = (MAIN, FRIEND, NEWER)


@pytest.fixture
def env(monkeypatch):
    """A config whose lane 2 bets with vault key friend-a, the main key in the vault."""
    config = {"currency": "doge", "game": "dice", "rule": "under", "base_bet": 0.0001,
              "multiplier": 2.0, "key_ref": "default",
              "lanes": {"split": "none", "next_id": 3,
                        "items": {"1": {"name": "Lane 1", "enabled": True, "overrides": {}},
                                  "2": {"name": "Lane 2", "enabled": True,
                                        "overrides": {"key_ref": "friend-a"}}}}}
    with open(dd.CONFIG_PATH, "w") as f:
        json.dump(config, f)
    os.chmod(dd.CONFIG_PATH, 0o600)
    dd.Vault(dd.VAULT_SERVICE).put("default", MAIN, "Main")
    buf = io.StringIO()
    monkeypatch.setattr(dd, "console", Console(file=buf, width=160, color_system=None,
                                               force_terminal=False, legacy_windows=False))
    return {"buf": buf, "monkeypatch": monkeypatch}


def _stdin(env, text: str) -> None:
    env["monkeypatch"].setattr(sys, "stdin", io.StringIO(text + "\n"))


def _put_friend(env, **kw) -> int:
    _stdin(env, FRIEND)
    return dd.cmd_key("put", "friend-a", "Friend A", **kw)


_RICH_CASES = {
    "key_list":        lambda env: (_put_friend(env), dd.cmd_key("list"))[1],
    "key_put":         lambda env: _put_friend(env),
    "key_rotate":      lambda env: (_put_friend(env), _stdin(env, NEWER),
                                    dd.cmd_key("rotate", "friend-a"))[2],
    "key_delete_used": lambda env: (_put_friend(env), dd.cmd_key("delete", "friend-a"))[1],
    "key_put_exists":  lambda env: (_put_friend(env), _stdin(env, FRIEND),
                                    dd.cmd_key("put", "friend-a", "Again"))[2],
    "key_unknown":     lambda env: dd.cmd_key("rotate", "nobody"),
    "key_bad_id":      lambda env: dd.cmd_key("put", "Bad Id!"),
    "key_bad_secret":  lambda env: (_stdin(env, "short"), dd.cmd_key("put", "friend-b"))[1],
    "key_tg_wrong_id": lambda env: (_stdin(env, FRIEND), dd.cmd_key("put", "tg", None,
                                                                    "telegram"))[1],
}


@pytest.mark.parametrize("case", sorted(_RICH_CASES))
def test_rich_output_unchanged(env, case):
    code = _RICH_CASES[case](env)
    text = env["buf"].getvalue() + f"[exit {code}]\n"
    path = os.path.join(_SNAPSHOTS, f"{case}.txt")
    if os.environ.get("DUCKDICE_WRITE_SNAPSHOTS") == "1":
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    with open(path, encoding="utf-8") as f:
        assert text == f.read()
    assert not any(secret in text for secret in SECRETS)


# -- --json: WolfBet's documents for the dashboard --
_ROW_KEYS = {"id", "label", "kind", "last4", "owner_user_id", "created_at", "rotated_at",
             "used_by_lanes"}


def _doc(capsys) -> dict:
    out = capsys.readouterr().out
    assert out.count("\n") == 1, out
    assert not any(secret in out for secret in SECRETS)
    doc = json.loads(out)
    assert doc["v"] == 1
    return doc


def test_the_list_names_each_key_its_owner_and_the_lanes_using_it(env, capsys):
    assert _put_friend(env, owner=42, as_json=True) == 0
    capsys.readouterr()
    assert dd.cmd_key("list", as_json=True) == 0
    rows = {row["id"]: row for row in _doc(capsys)["keys"]}
    assert all(set(row) == _ROW_KEYS for row in rows.values())
    assert rows["default"]["used_by_lanes"] == [1]
    assert rows["friend-a"] == {**rows["friend-a"], "label": "Friend A", "kind": "key",
                                "last4": "3210", "owner_user_id": 42, "used_by_lanes": [2],
                                "rotated_at": None}
    assert env["buf"].getvalue() == "", "the Rich console stays silent under --json"


def test_a_put_and_a_rotate_answer_with_the_key_and_a_note(env, capsys):
    assert _put_friend(env, owner=42, as_json=True) == 0
    put = _doc(capsys)
    assert (put["key"]["id"], put["key"]["owner_user_id"], put["note"]) == ("friend-a", 42, None)
    _stdin(env, NEWER)
    assert dd.cmd_key("rotate", "friend-a", as_json=True) == 0
    rotated = _doc(capsys)
    assert rotated["key"]["last4"] == "4444" and rotated["key"]["rotated_at"]
    assert rotated["key"]["owner_user_id"] == 42, "a rotate keeps the owner"
    assert rotated["note"] == "Lanes using this key pick up the new one when they restart."
    assert dd.Vault(dd.VAULT_SERVICE).secret("friend-a") == NEWER


def test_the_telegram_token_note_says_to_restart_the_bot(env, capsys):
    _stdin(env, "123456789:" + "A" * 35)
    assert dd.cmd_key("put", "telegram", None, "telegram", as_json=True) == 0
    assert _doc(capsys)["note"] == "Restart the Telegram bot to use the new token."


def test_a_delete_answers_with_the_id(env, capsys):
    _stdin(env, FRIEND)
    assert dd.cmd_key("put", "spare", None, as_json=True) == 0
    capsys.readouterr()
    assert dd.cmd_key("delete", "spare", as_json=True) == 0
    assert _doc(capsys) == {"v": 1, "deleted": "spare"}


@pytest.mark.parametrize(("case", "code", "exit_code"), [
    ("key_delete_used", "key_in_use", 2),
    ("key_put_exists", "key_exists", 2),
    ("key_unknown", "key_unknown", 2),
    ("key_bad_id", "invalid_argument", 2),
    ("key_bad_secret", "invalid_secret", 2),
    ("key_tg_wrong_id", "invalid_argument", 2),
])
def test_each_refusal_has_its_code(env, capsys, case, code, exit_code):
    _put_friend(env)
    capsys.readouterr()
    calls = {
        "key_delete_used": lambda: dd.cmd_key("delete", "friend-a", as_json=True),
        "key_put_exists": lambda: (_stdin(env, FRIEND),
                                   dd.cmd_key("put", "friend-a", "Again", as_json=True))[1],
        "key_unknown": lambda: dd.cmd_key("rotate", "nobody", as_json=True),
        "key_bad_id": lambda: dd.cmd_key("put", "Bad Id!", as_json=True),
        "key_bad_secret": lambda: (_stdin(env, "short"),
                                   dd.cmd_key("put", "friend-b", as_json=True))[1],
        "key_tg_wrong_id": lambda: (_stdin(env, FRIEND),
                                    dd.cmd_key("put", "tg", None, "telegram", as_json=True))[1],
    }
    assert calls[case]() == exit_code
    doc = _doc(capsys)
    assert set(doc) == {"v", "error"} and doc["error"]["code"] == code


def test_a_vault_that_cannot_be_used_exits_1(env, capsys, monkeypatch):
    def broken(_service):
        raise dd.VaultError("no key file")

    monkeypatch.setattr(dd, "Vault", broken)
    assert dd.cmd_key("list", as_json=True) == 1
    assert _doc(capsys)["error"]["code"] == "vault_unavailable"
    assert dd.cmd_key("list") == 1
    assert "The key vault can't be used on this host." in env["buf"].getvalue()


def test_no_secret_reaches_the_log(env, capsys, caplog):
    _put_friend(env, as_json=True)
    _stdin(env, NEWER)
    dd.cmd_key("rotate", "friend-a", as_json=True)
    assert not any(secret in caplog.text for secret in SECRETS)


def _cli(*argv, stdin=""):
    import subprocess
    run_env = {**os.environ, "APP_ENV": "testing"}
    for name in ("DB_PATH", "CONFIG_PATH", "STATE_PATH", "PID_PATH", "PRESET_PATH", "RUN_PATH"):
        run_env[f"DUCKDICE_{name}"] = getattr(dd, name)
    return subprocess.run([sys.executable, os.path.join(os.path.dirname(_HERE), "duckdice.py"),
                           *argv], input=stdin, capture_output=True, text=True, env=run_env,
                          timeout=60)


def test_the_cli_takes_json_and_an_owner_on_the_key_commands(env):
    r = _cli("--key-put", "cli-key", "--key-label=CLI", "--key-owner", "7", "--json",
             stdin=FRIEND + "\n")
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["key"]["owner_user_id"] == 7
    assert FRIEND not in r.stdout + r.stderr
    r = _cli("--key-list", "--json")
    assert r.returncode == 0 and "cli-key" in {k["id"] for k in json.loads(r.stdout)["keys"]}
    r = _cli("--key-list", "--key-owner", "7")
    assert r.returncode == 2 and "--key-owner works with --key-put only" in r.stderr
