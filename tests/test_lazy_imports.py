"""Short reads never load the HTTP or terminal libraries; the first real use builds them once."""

import json
import os
import subprocess
import sys

import pytest
from shared.core.lazy import LazyGlobal

import duckdice as bot

BOT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "duckdice.py")
HEAVY = ("requests", "rich")
# Runs the bot the way the dashboard agent does, then reports which heavy libraries were loaded.
RUN = (
    "import atexit, json, os, runpy, sys\n"
    f"heavy = {HEAVY!r}\n"
    "atexit.register(lambda: sys.stderr.write(\n"
    "    'LOADED=' + json.dumps(sorted(m for m in heavy if m in sys.modules)) + '\\n'))\n"
    "f = sys.argv.pop(1); sys.path[0] = os.path.dirname(f)\n"
    "runpy.run_module(os.path.basename(f)[:-3], run_name='__main__', alter_sys=True)\n"
)


def _run(home, *args):
    env = {k: v for k, v in os.environ.items() if not k.endswith("_CONFIG_PATH")}
    env.update(HOME=str(home), APP_ENV="testing")
    result = subprocess.run(
        [sys.executable, "-c", RUN, BOT, *args],
        cwd=home, env=env, check=False, capture_output=True, text=True, timeout=60,
    )
    line = next(x for x in result.stderr.splitlines() if x.startswith("LOADED="))
    return result, json.loads(line[len("LOADED="):])


@pytest.fixture
def home(tmp_path):
    (tmp_path / ".duckdice_autobot.json").write_text(json.dumps({"api_key": "k" * 40}))
    return tmp_path


@pytest.mark.parametrize(
    "args",
    [("--lane-ids", "all"), ("--lane-ids", "enabled"), ("--status", "--json"), ("--config-show", "--json")],
)
def test_a_dashboard_read_loads_no_heavy_library(home, args):
    result, loaded = _run(home, *args)
    assert result.returncode == 0, result.stderr
    assert loaded == []


def test_a_json_error_still_goes_to_stdout_without_loading_them(tmp_path):
    result, loaded = _run(tmp_path, "--config-show", "--json")
    assert result.returncode == 1
    assert json.loads(result.stdout)["error"]["code"] == "no_config"
    assert loaded == []


def test_the_console_becomes_a_real_rich_console_on_first_use():
    from rich.console import Console

    _ = bot.console.width
    assert isinstance(bot.console, Console)


def test_the_http_session_becomes_the_real_session_on_first_use():
    _ = bot._http_session.headers
    assert not isinstance(bot._http_session, LazyGlobal)
    assert hasattr(bot._http_session, "get")
