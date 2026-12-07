"""A lane stopped by hand leaves the autostart set; a paused lane starts paused."""

import json
import os
import sys

import pytest

import duckdice as bot


@pytest.fixture
def lanes(monkeypatch):
    with open(bot.CONFIG_PATH, "w") as f:
        json.dump({"lanes": {"items": {
            "1": {"name": "main"}, "8": {"name": "eight"}, "10": {"name": "ten"}}}}, f)
    return bot.CONFIG_PATH


def _items(path):
    with open(path) as f:
        return json.load(f)["lanes"]["items"]


def _lane_ids(monkeypatch, capsys, kind):
    monkeypatch.setattr(sys, "argv", ["duckdice.py", "--lane-ids", kind])
    bot.main()
    return capsys.readouterr().out.split()


def test_a_lane_marked_stopped_leaves_autostart_and_comes_back_when_cleared(
        lanes, monkeypatch, capsys):
    assert bot.cmd_lane_stopped(8, True) == 0
    items = _items(lanes)
    assert items["8"]["stopped"] is True and "stopped" not in items["10"]
    assert _lane_ids(monkeypatch, capsys, "autostart") == ["1", "10"]
    assert _lane_ids(monkeypatch, capsys, "enabled") == ["1", "8", "10"]
    assert bot.cmd_lane_stopped(8, False) == 0
    assert "stopped" not in _items(lanes)["8"]
    assert _lane_ids(monkeypatch, capsys, "autostart") == ["1", "8", "10"]


def test_marking_an_unknown_lane_exits_2(lanes, capsys):
    assert bot.cmd_lane_stopped(9, True) == 2
    assert "No lane 9." in capsys.readouterr().out


def test_the_lane_stopped_flag_checks_its_arguments(lanes, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["duckdice.py", "--lane-stopped", "8", "maybe"])
    with pytest.raises(SystemExit) as exc:
        bot.main()
    assert exc.value.code == 2


def test_a_paused_lane_starts_paused_and_a_resumed_one_does_not(lanes):
    bot.state.lane = 10
    bot._remember_pause(True)
    marker = bot.lane_path(bot.PAUSE_PATH, 10)
    assert oct(os.stat(marker).st_mode & 0o777) == "0o600"
    bot._restore_pause()
    assert bot.state.paused is True

    bot.state.paused = False
    bot.state.lane = 8
    bot._restore_pause()
    assert bot.state.paused is False

    bot.state.lane = 10
    bot._remember_pause(False)
    assert not os.path.exists(marker)
    bot._restore_pause()
    assert bot.state.paused is False
