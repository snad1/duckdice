"""Strategy, Delay Martingale threshold, custom rules and the dice direction are set from the dashboard
Config page through --config-set, the same way as every other key."""

import json

import pytest

import duckdice as bot

RULE = [{"cond_type": "sequence", "cond_mode": "first_streak", "cond_trigger": "loss",
         "cond_value": 5, "action": "set_amount", "action_value": 0.0002}]


@pytest.fixture
def saved_config(cli_state):
    s = cli_state()
    s.running = False
    bot.save_config()
    return s


def _saved() -> dict:
    with open(bot.CONFIG_PATH) as f:
        return json.load(f)


def _schema() -> dict:
    return {k["key"]: k for k in bot._config_schema_data()["keys"]}


def test_the_schema_places_the_strategy_keys_with_labels_and_rule_menus():
    keys = _schema()
    assert next(k for k, v in keys.items() if v["group"] == "Strategy") == "strategy_key"
    assert keys["strategy_key"]["choice_labels"]["8"] == "Rule-Based (8)"
    assert keys["delay_martin_threshold"]["min"] == 1
    rules = keys["custom_rules_text"]
    assert rules["format"] == "rules" and rules["max_length"] == bot.RULES_MAX_CHARS
    assert rules["live_reload"]
    actions = {a["key"]: a["value"] for a in rules["rule_options"]["actions"]}
    assert actions["set_amount"] and not actions["reset_amount"] and not actions["stop"]


def test_rule_based_with_a_rule_saves(saved_config):
    assert bot.cmd_config_set(["strategy_key=8", f"custom_rules_text={json.dumps(RULE)}"]) == 0
    cfg = _saved()
    assert cfg["strategy_key"] == "8" and cfg["strategy"] == "Rule-Based"
    assert json.loads(cfg["custom_rules_text"])[0]["action"] == "set_amount"
    assert bot.state.custom_rules[0].action_value == 0.0002


def test_rules_off_clears_them(saved_config):
    bot.cmd_config_set([f"custom_rules_text={json.dumps(RULE)}"])
    assert bot.cmd_config_set(["custom_rules_text=off"]) == 0
    assert _saved()["custom_rules_text"] == "" and bot.state.custom_rules == []


def test_threshold_saves(saved_config):
    assert bot.cmd_config_set(["delay_martin_threshold=3"]) == 0
    assert _saved()["delay_martin_threshold"] == 3


@pytest.mark.parametrize("pair", [
    "strategy_key=9",
    "delay_martin_threshold=0",
    "custom_rules_text=[1, 2]",
    "custom_rules_text=not a rule",
    "custom_rules_text=" + "x" * 4001,
    "rule=sideways",
])
def test_bad_values_are_refused_and_nothing_is_saved(saved_config, pair):
    before = _saved()
    with pytest.raises(SystemExit) as refused:
        bot.cmd_config_set([pair])
    assert refused.value.code == 2
    assert _saved() == before


def test_the_dice_direction_is_on_the_page(saved_config):
    rule = _schema()["rule"]
    assert rule["group"] == "Game" and rule["choices"] == ["over", "under"]
    assert bot.cmd_config_set(["rule=over"]) == 0 and _saved()["rule"] == "over"
    assert bot.cmd_config_set(["lane2.rule=under"]) == 0
    assert _saved()["lanes"]["items"]["2"]["overrides"]["rule"] == "under"
