"""Lanes run from a named preset under their own values; presets live in the config."""

import json
import os

import duckdice as bot

from .test_config_schema_dry_run import env  # noqa: F401  # env is a fixture


def _set(*pairs, **kw):
    """config-set's exit code, whether the bot returns it or exits with it."""
    try:
        return bot.cmd_config_set(list(pairs), **kw)
    except SystemExit as e:
        return e.code


def _raw():
    with open(bot.CONFIG_PATH) as f:
        return json.load(f)


def test_a_lane_runs_from_base_then_its_preset_then_its_own_values(env):
    assert _set("preset.slow.bet_delay=0.5", "preset.slow.max_loss=0.009",
                               "lane3.preset=slow") == 0
    raw = _raw()
    assert raw["presets"] == {"slow": {"bet_delay": 0.5, "max_loss": 0.009}}
    lane3, _ = bot.lane_config(raw, 3, bot._LANE_FORBIDDEN_KEYS)
    lane2, _ = bot.lane_config(raw, 2, bot._LANE_FORBIDDEN_KEYS)
    assert lane3["bet_delay"] == 0.5 and lane3["max_loss"] == 0.002
    assert lane2.get("bet_delay") != 0.5


def test_config_show_lists_presets_and_the_lanes_on_them(env):
    assert _set("preset.slow.bet_delay=0.5", "lane2.preset=slow") == 0
    doc = bot._config_show_data()
    assert doc["presets"] == {"slow": {"bet_delay": 0.5}}
    assert doc["lane_presets"] == {"2": "slow"}


def test_a_preset_in_use_cannot_be_deleted(env):
    assert _set("preset.slow.bet_delay=0.5", "lane2.preset=slow") == 0
    before = _raw()
    assert _set("preset.slow=delete") == 2
    assert _raw() == before
    assert _set("lane2.preset=default", "preset.slow=delete") == 0
    assert _raw()["presets"] == {}


def test_a_lane_cannot_pick_a_preset_that_does_not_exist(env):
    before = _raw()
    assert _set("lane2.preset=ghost") == 2
    assert _raw() == before


def test_the_dry_run_lists_preset_rows_and_the_lanes_that_follow(env, capsys):
    assert _set("preset.slow.bet_delay=0.5", "lane2.preset=slow") == 0
    capsys.readouterr()
    assert _set("preset.slow.bet_delay=0.75", dry_run=True, as_json=True) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["presets"]["slow"] == [{"key": "bet_delay", "old": 0.5, "new": 0.75,
                                       "apply": "live", "removed": False}]
    assert [r["key"] for r in doc["lanes"]["2"]] == ["bet_delay"]
    assert _raw()["presets"]["slow"]["bet_delay"] == 0.5


def test_a_lane_one_preset_is_never_written_back_as_base(env, monkeypatch):
    assert _set("preset.slow.bet_delay=0.5", "lane1.preset=slow") == 0
    monkeypatch.setattr(bot, "state", bot.BotState())
    assert _set("max_profit=0.02") == 0
    raw = _raw()
    assert raw.get("bet_delay") != 0.5 and raw["max_profit"] == 0.02


def test_old_presets_are_imported_once_without_proxy_or_system_keys(env):
    with open(bot.PRESET_PATH, "w") as f:
        json.dump({"Night": {"bet_delay": 1.0, "proxy": "http://h:1", "purge_days": 9},
                   "bad name!": {"bet_delay": 2.0}}, f)
    assert bot.list_presets() == {"night": {"bet_delay": 1.0}}
    assert not os.path.exists(bot.PRESET_PATH)
    assert os.path.exists(bot.PRESET_PATH + ".imported")
    assert bot.list_presets() == {"night": {"bet_delay": 1.0}}


def test_the_schema_says_the_bot_takes_presets():
    pattern = bot._config_schema_data()["lanes"]["presets"]["name_pattern"]
    assert pattern == bot.PRESET_NAME_RE.pattern


def test_lane_one_takes_its_own_values_on_top_of_its_preset(env):
    assert _set("preset.slow.bet_delay=0.5", "lane1.preset=slow", "lane1.bet_delay=0.25") == 0
    raw = _raw()
    assert bot.lane_config(raw, 1, bot._LANE_FORBIDDEN_KEYS)[0]["bet_delay"] == 0.25
    assert raw.get("bet_delay") != 0.25
    assert bot._config_show_data()["lane_overrides"]["1"] == {"bet_delay": 0.25}
    bot.cmd_lane_add("copy-of-1")
    raw = _raw()
    copy = next(e for e in raw["lanes"]["items"].values() if e["name"] == "copy-of-1")
    assert copy["overrides"] == {"bet_delay": 0.25}
    assert _set("lane1.bet_delay=default") == 0
    assert bot.lane_config(_raw(), 1, bot._LANE_FORBIDDEN_KEYS)[0]["bet_delay"] == 0.5
