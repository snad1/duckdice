"""--config-schema and --config-set --dry-run.

The schema is built from the tables config-set validates with, and a dry run goes through the
same validation as the real set, writing and signalling nothing. The real set validates every
pair before it writes anything.

The real-set snapshots in fixtures/cli_v1/snapshots/set_*.txt and err_*.txt were captured
before the set was split into a plan and a write; set DUCKDICE_WRITE_SNAPSHOTS=1 to
capture again.

Reference: wolfbet/tests/test_phase11h_config_schema.py and goated's test of the same name.
"""

import io
import json
import os
import signal
import subprocess
import sys

import pytest
from rich.console import Console

import duckdice as dd

from .test_cli_json_documents import _CONFIG, API_KEY, EVENTS_URL, PROXY, SECRETS

_HERE = os.path.dirname(os.path.abspath(__file__))
_FIXTURES = os.path.join(_HERE, "fixtures", "cli_v1")
_SNAPSHOTS = os.path.join(_FIXTURES, "snapshots")
DAEMON_PID = 424242
LANE2_PID = 424243


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Saved config, pid files for lanes 1 and 2, a fake os.kill and systemctl, a fixed console."""
    monkeypatch.chdir(tmp_path)
    with open(dd.CONFIG_PATH, "w") as f:
        json.dump(_CONFIG, f, indent=2)
    os.chmod(dd.CONFIG_PATH, 0o600)
    monkeypatch.setattr(dd, "_BASE_PID_PATH", dd.PID_PATH)
    with open(dd.PID_PATH, "w") as f:
        f.write(str(DAEMON_PID))
    with open(dd.lane_path(dd.PID_PATH, 2), "w") as f:
        f.write(str(LANE2_PID))
    kills = []
    monkeypatch.setattr(dd.os, "kill", lambda pid, sig: kills.append((pid, sig)))
    monkeypatch.setattr("shutil.which", lambda name: None)
    monkeypatch.setattr(dd, "_apply_proxy_to_session", lambda: None)
    monkeypatch.delenv("DUCKDICE_EVENTS_URL", raising=False)
    monkeypatch.delenv("DUCKDICE_API_KEY", raising=False)
    buf = io.StringIO()
    monkeypatch.setattr(dd, "console", Console(file=buf, width=160, color_system=None,
                                               force_terminal=False, legacy_windows=False))
    return {"buf": buf, "kills": kills, "tmp": str(tmp_path)}


_SET_CASES = {
    "set_live_clamped":   ["maxloss=0.02", "recdelay=99999", "delay=0.5", "sdloss=4:2"],
    "set_restart":        ["multiplier=3", "piscope=run", "currency=btc"],
    "set_secrets":        ["proxy=http://u2:p2secret@10.0.0.2:3128",
                           "events_url=redis://x:pw2secret@127.0.0.1:6380/1"],
    "set_lanes":          ["lanes=4", "lane_split=budget", "lane2.multiplier=default",
                           "lane3.maxwins=5"],
    "set_mixed":          ["lane2.maxloss=0.003", "maxbets=100"],
    "err_unknown_key":    ["foo=1"],
    "err_bad_value":      ["maxloss=abc"],
    "err_lane_forbidden": ["lane2.purge_days=5"],
    "err_credentials":    ["api_key=zzz"],
    "err_lanes_count":    ["lanes=99"],
    "err_malformed":      ["maxloss"],
    "err_no_config":      ["maxloss=0.01"],
    "err_faucet_lanes":   ["lanes=4"],
}


def _set(pairs) -> int:
    """duckdice' config-set exits on a refusal and returns on success: give one exit code."""
    try:
        dd.cmd_config_set(pairs)
    except SystemExit as e:
        return e.code
    return 0


def _save(config: dict) -> None:
    with open(dd.CONFIG_PATH, "w") as f:
        json.dump(config, f, indent=2)


def _saved() -> str:
    try:
        with open(dd.CONFIG_PATH) as f:
            return f.read()
    except OSError:
        return "<no config>"


def _run_real_set(env, case) -> str:
    """Real config-set: Rich output, exit code, then the config file and the signals sent."""
    if case == "err_no_config":
        os.remove(dd.CONFIG_PATH)
    if case == "err_faucet_lanes":
        _save({**_CONFIG, "faucet": True, "lanes": {"count": 1}})
    code = _set(list(_SET_CASES[case]))
    text = (env["buf"].getvalue() + f"[exit {code}]\n" + _saved()
            + f"\n[signals {sorted(env['kills'])}]\n")
    for secret, shown in ((API_KEY, "<api_key>"), (PROXY, "<proxy>"), (EVENTS_URL, "<events_url>"),
                          ("p2secret", "<pw>"), ("pw2secret", "<pw>")):
        text = text.replace(secret, shown)
    return text.replace(env["tmp"], "<tmp>")


@pytest.mark.parametrize("case", sorted(_SET_CASES))
def test_real_config_set_output_unchanged(env, case):
    path = os.path.join(_SNAPSHOTS, f"{case}.txt")
    text = _run_real_set(env, case)
    if os.environ.get("DUCKDICE_WRITE_SNAPSHOTS") == "1":
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    with open(path, encoding="utf-8") as f:
        assert text == f.read()




# -- --config-schema --
def _validate(doc: dict, name: str) -> None:
    import jsonschema
    with open(os.path.join(_FIXTURES, f"duckdice-cli-{name}-v1.json")) as f:
        jsonschema.Draft202012Validator(json.load(f)).validate(doc)


def _schema_doc(capsys) -> dict:
    dd._print_json(dd._config_schema_data())
    out = capsys.readouterr().out
    assert out.count("\n") == 1
    doc = json.loads(out)
    _validate(doc, "config-schema")
    return doc


def test_schema_lists_exactly_the_keys_config_set_accepts(env, capsys):
    keys = {k["key"]: k for k in _schema_doc(capsys)["keys"]}
    assert set(keys) == dd._TWEAK_PARAMS
    assert set(dd._CONFIG_VALUE_RULES) == dd._TWEAK_PARAMS
    for alias, canonical in dd._TWEAK_ALIAS.items():
        assert alias in keys[canonical]["aliases"]
        assert dd._parse_config_set_pairs([f"{alias}=1"]) == {canonical: "1"}
    for key in keys:
        assert dd._parse_config_set_pairs([f"{key}=1"]) == {key: "1"}
    with pytest.raises(ValueError, match="Unknown config field"):
        dd._parse_config_set_pairs(["not_a_key=1"])


def test_schema_flags_match_the_reload_and_lane_tables(env, capsys):
    for k in _schema_doc(capsys)["keys"]:
        assert k["live_reload"] == (k["key"] in dd._LIVE_RELOAD_KEYS)
        assert k["lane_overridable"] == (k["key"] not in dd._LANE_FORBIDDEN_KEYS)
        assert k["restart"] == dd._SETTINGS[k["key"]][0]
        assert k["help"]


def test_schema_defaults_and_lanes(env, capsys):
    doc = _schema_doc(capsys)
    keys = {k["key"]: k for k in doc["keys"]}
    defaults = dd.BotState()
    assert keys["multiplier"]["default"] == defaults.multiplier
    assert keys["multiplier"]["restart"] == "lane" and keys["multiplier"]["aliases"] == ["mult"]
    assert "min" not in keys["multiplier"] and "min" not in keys["base_bet"], \
        "exclusive bounds (> 1, > 0) are not a min"
    assert keys["streakbet_loss"]["default"] == list(defaults.streakbet_loss)
    assert keys["proxy"]["default"] is None
    assert keys["proxy"]["schemes"] == ["http", "https", "socks5"]
    assert keys["currency"]["choices"] == list(dd.CURRENCIES)
    assert keys["purge_days"] == {**keys["purge_days"], "min": 1, "max": 30, "clamps": True}
    assert keys["events_url"]["restart"] == "live" and not keys["events_url"]["lane_overridable"]
    assert "api_key" not in keys and keys["custom_rules_text"]["format"] == "rules"
    assert doc["lanes"] == {"count": {"min": 1, "max": dd.lanes_max(_CONFIG)},
                            "split": {"choices": ["none", "budget", "bet", "both"]},
                            "override_lanes": {"min": 1, "max": dd.LANE_ID_MAX},
                            "unset_values": ["default", "unset", "inherit"],
                            "presets": {"name_pattern": "^[a-z0-9][a-z0-9_-]{0,31}$"}}


def _dry(env, capsys, *pairs):
    """Run a JSON dry run; return (doc, exit code)."""
    try:
        code = dd.cmd_config_set(list(pairs), dry_run=True, as_json=True)
    except SystemExit as e:
        code = e.code
    out = capsys.readouterr().out
    assert out.count("\n") == 1, out
    doc = json.loads(out)
    _validate(doc, "config-dry-run")
    return doc, code


_CHOICE_KEYS = sorted(k for k, r in dd._CONFIG_VALUE_RULES.items() if "choices" in r)
_CLAMP_KEYS = sorted(k for k, r in dd._CONFIG_VALUE_RULES.items() if r.get("clamps"))
_MIN_KEYS = sorted(k for k, r in dd._CONFIG_VALUE_RULES.items()
                   if "min" in r and not r.get("clamps"))


@pytest.mark.parametrize("key", _CHOICE_KEYS)
def test_every_listed_choice_is_accepted_and_nothing_else(env, capsys, key):
    for choice in dd._CONFIG_VALUE_RULES[key]["choices"]:
        doc, code = _dry(env, capsys, f"{key}={choice}")
        assert code == 0 and doc["base"][0]["key"] == key, choice
    doc, code = _dry(env, capsys, f"{key}=bogus")
    assert code == 2 and doc["error"]["code"] == "invalid_value"


def test_the_free_play_coin_decoy_is_a_currency(env, capsys):
    assert "decoy" in dd._CONFIG_VALUE_RULES["currency"]["choices"]
    doc, code = _dry(env, capsys, "currency=decoy")
    assert code == 0 and doc["base"][0]["new"] == "decoy"


@pytest.mark.parametrize("key", _CLAMP_KEYS)
def test_clamp_bounds_are_the_ones_the_validator_uses(env, capsys, key):
    lo, hi = dd._rule_bounds(key)
    doc, code = _dry(env, capsys, f"{key}={hi * 10}")
    assert code == 0 and doc["base"][0]["new"] == hi
    assert any(w.startswith(f"{key} clamped") for w in doc["warnings"])
    doc, _ = _dry(env, capsys, f"{key}={hi}")
    assert doc["base"][0]["new"] == hi and doc["warnings"] == []


@pytest.mark.parametrize("key", _MIN_KEYS)
def test_a_value_below_the_minimum_is_refused(env, capsys, key):
    # "0" means off for some keys, so test well below the minimum.
    lo = dd._CONFIG_VALUE_RULES[key]["min"]
    doc, code = _dry(env, capsys, f"{key}={lo - 2}")
    assert code == 2 and doc["error"]["code"] == "invalid_value"


@pytest.mark.parametrize("pairs", [["base_bet=0"], ["multiplier=1"]])
def test_the_exclusive_bounds_are_refused(env, capsys, pairs):
    doc, code = _dry(env, capsys, *pairs)
    assert code == 2 and doc["error"]["code"] == "invalid_value"


@pytest.mark.parametrize("key", sorted(k for k, r in dd._CONFIG_VALUE_RULES.items()
                                       if r["type"] == "boolean"))
def test_boolean_keys_take_on_and_off(env, capsys, key):
    assert _dry(env, capsys, f"{key}=on")[0]["base"][0]["new"] is True
    assert _dry(env, capsys, f"{key}=off")[0]["base"][0]["new"] is False


# -- --config-set --dry-run --
def _files():
    out = {}
    for name in sorted(os.listdir(".")):
        if os.path.isdir(name):
            continue
        st = os.stat(name)
        with open(name, "rb") as f:
            out[name] = (st.st_mtime_ns, f.read())
    return out


def test_dry_run_reports_the_diff_and_writes_and_signals_nothing(env, capsys):
    before = _files()
    doc, code = _dry(env, capsys, "maxloss=0.02", "recdelay=99999", "multiplier=3",
                     "proxy=http://u9:p9secret@10.0.0.9:3128", "lanes=4", "lane_split=none",
                     "lane2.multiplier=default", "lane3.sdloss=2:3", "piscope=run")
    assert code == 0
    assert _files() == before and env["kills"] == []
    base = {e["key"]: e for e in doc["base"]}
    assert base["lanes"] == {"key": "lanes", "old": 3, "new": 4, "apply": "live"}
    assert base["lane_split"]["new"] == "none" and base["lane_split"]["apply"] == "live"
    assert base["max_loss"] == {"key": "max_loss", "old": 0.005, "new": 0.02, "apply": "live"}
    assert base["recurring_delay"]["new"] == 86400
    assert base["multiplier"] == {"key": "multiplier", "old": 2.0, "new": 3.0, "apply": "restart"}
    assert base["profit_increment_scope"]["new"] == "run"
    assert base["proxy"] == {"key": "proxy", "old": "http://10.0.0.1:8080",
                             "new": "http://10.0.0.9:3128", "apply": "live"}
    assert doc["lanes"] == {
        "2": [{"key": "multiplier", "old": 3.0, "new": None, "apply": "restart",
               "removed": True}],
        "3": [{"key": "streak_delay_loss", "old": None, "new": [2, 3.0], "apply": "live",
               "removed": False}]}
    assert doc["warnings"] == ["recurring_delay clamped from 99999 to 86400 (allowed: 0..86400)"]


def test_dry_run_says_a_budget_split_waits_for_each_lane_restart(env, capsys):
    doc, code = _dry(env, capsys, "lanes=4", "lane_split=budget")
    assert code == 0
    base = {e["key"]: e for e in doc["base"]}
    assert base["lanes"]["apply"] == "live"
    assert base["lane_split"] == {"key": "lane_split", "old": "bet", "new": "budget",
                                  "apply": "restart"}
    assert doc["warnings"] == ["Budget shares update when each lane restarts: duckctl restart K."]


def test_dry_run_of_a_split_without_budget_applies_live(env, capsys):
    doc, code = _dry(env, capsys, "lane_split=none")
    assert code == 0
    assert {e["key"]: e["apply"] for e in doc["base"]} == {"lane_split": "live"}
    assert doc["warnings"] == []


def test_dry_run_never_prints_a_secret(env, capsys):
    dd.cmd_config_set(["proxy=http://u9:p9secret@10.0.0.9:3128",
                       "events_url=redis://x:pw9secret@127.0.0.1:6380/2"], dry_run=True, as_json=True)
    out = capsys.readouterr().out
    for secret in (*SECRETS, "p9secret", "pw9secret", "u9", API_KEY):
        assert secret not in out
    assert env["buf"].getvalue() == "", "the Rich console stays silent under --json"


_BAD_INPUTS = [
    ("invalid_value", ["maxloss=abc"]),
    ("invalid_value", ["multiplier=1"]),
    ("invalid_value", ["currency=nope"]),
    ("invalid_argument", ["foo=1"]),
    ("invalid_argument", ["maxloss"]),
    ("invalid_argument", ["lanes=99"]),
    ("invalid_argument", ["lane_split=sideways"]),
    ("invalid_lane_override", ["lane2.purge_days=5"]),
    ("api_key_refused", ["api_key=zzz"]),
    ("api_key_refused", ["lane2.api_key=zzz"]),
]


@pytest.mark.parametrize("code_name,pairs", _BAD_INPUTS)
def test_invalid_dry_run_matches_the_real_set(env, capsys, code_name, pairs):
    doc, code = _dry(env, capsys, *pairs)
    assert code == 2 and doc["error"]["code"] == code_name
    before = _files()
    assert _set(list(pairs)) == 2
    printed = " ".join(env["buf"].getvalue().split())     # Rich wraps long lines
    assert printed.startswith(" ".join(doc["error"]["message"].split()))
    assert _files() == before and env["kills"] == []


@pytest.mark.parametrize("pairs", [["maxloss=0.01"], ["lanes=2"]])
def test_dry_run_without_config_exits_1(env, capsys, pairs):
    os.remove(dd.CONFIG_PATH)
    doc, code = _dry(env, capsys, *pairs)
    assert code == 1 and doc["error"]["code"] == "no_config"


def test_rich_dry_run(env, capsys):
    assert dd.cmd_config_set(["maxloss=0.02", "lane2.multiplier=default"], dry_run=True) == 0
    out = env["buf"].getvalue()
    assert "Dry run: nothing saved" in out
    assert "max_loss: 0.00500000  ->  0.02000000  (live)" in out
    assert "lane2.multiplier: 3  ->  base  (restart)" in out
    assert capsys.readouterr().out == "" and env["kills"] == []


# -- the real set validates everything before it writes --
@pytest.mark.parametrize("pairs", [
    ["lane2.maxloss=0.003", "maxloss=abc"],
    ["lanes=4", "lane3.maxwins=5", "foo=1"],
    ["lane_split=both", "lane2.purge_days=5"],
    ["lane2.name=Fast", "lane3.maxwins=5", "currency=nope"],
])
def test_failed_pair_writes_nothing_and_signals_no_lane(env, pairs):
    before = _files()
    assert _set(pairs) == 2
    assert _files() == before and env["kills"] == []
    assert "Saved to" not in env["buf"].getvalue()


def test_a_sighup_reaches_the_running_lanes_only_after_a_good_set(env):
    assert _set(["maxloss=0.01"]) == 0
    assert (DAEMON_PID, signal.SIGHUP) in env["kills"]


# -- the real CLI entry point --
def _cli(*argv):
    run_env = {**os.environ, "APP_ENV": "testing", "HOME": os.getcwd()}
    run_env.pop("DUCKDICE_EVENTS_URL", None)
    run_env.pop("DUCKDICE_API_KEY", None)
    for name in ("DB_PATH", "CONFIG_PATH", "STATE_PATH", "PID_PATH", "PRESET_PATH", "RUN_PATH"):
        run_env[f"DUCKDICE_{name}"] = getattr(dd, name)
    return subprocess.run([sys.executable, os.path.join(os.path.dirname(_HERE), "duckdice.py"),
                           *argv], capture_output=True, text=True, env=run_env, timeout=60)


def test_cli_schema_and_dry_run(env):
    r = _cli("--config-schema")
    assert r.returncode == 0, r.stderr
    _validate(json.loads(r.stdout), "config-schema")
    assert json.loads(_cli("--config-schema", "--json").stdout) == json.loads(r.stdout)
    before = _files()
    r = _cli("--dry-run", "--json", "--config-set", "maxloss=0.01")
    assert r.returncode == 0, r.stderr
    doc = json.loads(r.stdout)
    _validate(doc, "config-dry-run")
    assert doc["base"] == [{"key": "max_loss", "old": 0.005, "new": 0.01, "apply": "live"}]
    r = _cli("--dry-run", "--json", "--config-set", "maxloss=abc")
    assert r.returncode == 2 and json.loads(r.stdout)["error"]["code"] == "invalid_value"
    assert _files() == before


def test_cli_reads_take_json(env):
    r = _cli("--status", "--json")
    assert r.returncode == 0, r.stderr
    _validate(json.loads(r.stdout), "status")
    r = _cli("--config-show", "--json")
    assert r.returncode == 0, r.stderr
    assert API_KEY not in r.stdout + r.stderr
    _validate(json.loads(r.stdout), "config-show")


def test_cli_flag_combinations(env):
    r = _cli("--stats", "--dry-run")
    assert r.returncode == 2 and "--dry-run works with --config-set only" in r.stderr
    r = _cli("--json", "--config-set", "maxloss=0.01")
    assert r.returncode == 2 and r.stdout == ""
    r = _cli("--json", "--list-presets")
    assert r.returncode == 2 and "--json works with --status" in r.stderr


# -- faucet mode: service-wide, read-only here, and it holds the service to one lane --
def _faucet_on(lanes: int = 1) -> None:
    _save({**_CONFIG, "faucet": True, "lanes": {"count": lanes}})


def test_faucet_is_not_a_config_set_key(env, capsys):
    assert "faucet" not in {k["key"] for k in _schema_doc(capsys)["keys"]}
    doc, code = _dry(env, capsys, "faucet=on")
    assert code == 2 and doc["error"]["code"] == "invalid_argument"
    doc, code = _dry(env, capsys, "lane2.faucet=on")
    assert code == 2 and doc["error"]["code"] in ("invalid_argument", "invalid_lane_override")


def test_more_lanes_while_faucet_is_on_are_refused_and_nothing_is_written(env, capsys):
    _faucet_on()
    before = _files()
    doc, code = _dry(env, capsys, "lanes=2")
    assert code == 2 and doc["error"]["code"] == "invalid_value"
    assert doc["error"]["message"].startswith("Refusing lanes=2: Faucet mode can't run")
    assert _set(["lanes=2", "maxloss=0.01"]) == 2
    assert _files() == before and env["kills"] == []


def test_one_lane_while_faucet_is_on_is_fine(env, capsys):
    _faucet_on()
    doc, code = _dry(env, capsys, "lanes=1", "maxloss=0.01")
    assert code == 0 and doc["base"][0]["key"] == "lanes"


def test_a_config_change_reaches_lane_2_while_lane_1_is_down(env):
    os.remove(dd.PID_PATH)
    assert dd.cmd_config_set(["maxloss=0.01"]) == 0
    assert (LANE2_PID, signal.SIGHUP) in env["kills"]
