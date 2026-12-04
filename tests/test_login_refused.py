"""An API key DuckDice does not know (HTTP 401 "Unauthenticated.") exits 78 and stays down,
since the units list 78 in RestartPreventExitStatus; any other start-up failure exits 1 and
systemd retries it."""

from pathlib import Path

import pytest
import requests

import duckdice as dd

from tests.test_duckctl_lanes import _checkout
from tests.test_wolfbet_sync_e7 import _config, _ctl, _log, env  # noqa: F401  # env is a fixture

_ROOT = Path(__file__).resolve().parents[1]
SECRET = "dd-test-key-0123456789abcdef0123456789abcdef"  # noqa: S105  # a fake key for tests


def _http_error(status: int, body: str) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status
    response._content = body.encode()
    response.url = f"https://duckdice.io/api/bot/user-info?api_key={SECRET}"
    return requests.HTTPError(f"{status} Client Error for url: {response.url}", response=response)


def _start(monkeypatch, error: Exception) -> int:
    monkeypatch.setattr(dd, "load_config", lambda: True)
    monkeypatch.setattr(dd, "_sync_vault_key", lambda: None)
    dd.state.account_problem = None

    def refuse():
        raise error

    monkeypatch.setattr(dd, "api_get_balances", refuse)
    with pytest.raises(SystemExit) as stop:
        dd._load_and_connect()
    return stop.value.code


def test_an_unknown_key_exits_78_and_says_what_to_do(monkeypatch, capsys):
    code = _start(monkeypatch, _http_error(401, '{"error":"Unauthenticated."}'))
    assert code == dd.EXIT_LOGIN_REFUSED == 78
    out = " ".join(capsys.readouterr().out.split())
    assert "Login refused" in out and "duckctl key rotate default" in out
    assert SECRET not in out


@pytest.mark.parametrize("error", [
    _http_error(422, '{"error":"Unauthenticated."}'),
    _http_error(401, "<html>not json</html>"),
    _http_error(500, '{"error":"Unauthenticated."}'),
    requests.ConnectionError("network down"),
])
def test_another_failure_exits_1_so_systemd_retries(monkeypatch, capsys, error):
    assert _start(monkeypatch, error) == 1
    out = capsys.readouterr().out
    assert "Connection failed" in out and SECRET not in out


def test_the_preset_path_uses_the_same_exit():
    with pytest.raises(SystemExit) as stop:
        dd._connect_failed(_http_error(401, '{"error":"Unauthenticated."}'))
    assert stop.value.code == 78


def test_every_bot_unit_keeps_a_refused_login_down():
    install = (_ROOT / "install.sh").read_text()
    ctl = (_ROOT / "duckctl").read_text()
    for unit in (install.split("SERVICEEOF")[1], install.split("LANESERVICEEOF")[1]):
        assert "RestartSec=10\n# A refused login (exit 78) stays down until started again.\n" \
               "RestartPreventExitStatus=78\n" in unit
    lane_unit = ctl.split("duckdice.py --resume --daemon --lane %i")[1].split("UNITEOF")[0]
    assert "RestartPreventExitStatus=78" in lane_unit


def test_an_update_adds_the_line_to_an_older_unit_once(env, tmp_path):
    _config(env, lanes=1)
    units = env["home"] / ".config/systemd/user"
    units.mkdir(parents=True, exist_ok=True)
    old = "[Service]\nNice=-5\nExecStart=/x\nRestart=on-failure\nRestartSec=10\n"
    (units / "duckdice.service").write_text(old)
    (units / "duckdice-lane@.service").write_text(old)
    (units / "duckdice-tg.service").write_text(old)
    for run in ("0", "1"):
        (tmp_path / run).mkdir()
        res = _ctl(env, "update", cwd=_checkout(env, tmp_path / run))
        assert res.returncode == 0, res.stderr
    for name in ("duckdice.service", "duckdice-lane@.service"):
        text = (units / name).read_text()
        assert text.count("RestartPreventExitStatus=78") == 1, name
        assert "RestartSec=10\nRestartPreventExitStatus=78\n" in text, name
    assert "RestartPreventExitStatus" not in (units / "duckdice-tg.service").read_text()


@pytest.mark.parametrize("flag", ["--yes", "-y"])
def test_benchmark_takes_yes_without_passing_it_to_the_bot(env, flag):
    res = _ctl(env, "benchmark", "10", flag, "--lanes", "2")
    assert res.returncode == 0, res.stderr
    call = [line for line in _log(env, "py.log").splitlines() if "--benchmark" in line][-1]
    assert "--benchmark 10 --lanes 2" in call and "--yes" not in call
