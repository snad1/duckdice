"""The config schema names every field and places it once, in the Config page's section order."""

import re

import duckdice as bot

SECTIONS = ["Strategy", "Strategy switching", "Game", "Bet size", "Stops", "Restarts", "Pacing",
            "Milestones", "Account and connection", "System"]


def test_every_key_config_set_accepts_is_placed_once_with_a_title():
    placed = [key for _, fields in bot._CONFIG_LAYOUT for key, _ in fields]
    assert sorted(placed) == sorted(bot._TWEAK_PARAMS)
    assert len(placed) == len(set(placed))
    for _, fields in bot._CONFIG_LAYOUT:
        for key, title in fields:
            assert title and title[0].isupper() and "_" not in title, key


def test_the_schema_sends_keys_in_section_order_with_title_and_group():
    keys = bot._config_schema_data()["keys"]
    groups = [k["group"] for k in keys]
    order = [g for i, g in enumerate(groups) if i == 0 or groups[i - 1] != g]
    assert len(order) == len(set(order))
    assert order == [g for g in SECTIONS if g in order]
    assert all(k["title"] for k in keys)


def test_coded_and_n_x_fields_say_what_they_do():
    helps = {k["key"]: k["help"] for k in bot._config_schema_data()["keys"]}
    for key in ("streak_delay_loss", "streak_delay_win", "streak_delay_bets", "streakbet_loss"):
        assert "off" in helps[key] and re.search(r"\d+:\d", helps[key]), key
    assert dict(bot._CONFIG_SHOW_FIELDS)["strategy_key"].find("(1-") == -1
