"""Session box: pre-bet loss cap, restart after a capped loss, balance goal and strategy phases.

Everything is off by default; with it off a session bets exactly as before.
"""

import json

import pytest

import duckdice as st

B = 0.01  # the fixture base bet


def _martingale(s, **over):
    s.strategy_key, s.strategy = "2", "Martingale"
    s.loss_mult = 2.0
    for key, value in over.items():
        setattr(s, key, value)
    s.current_bet = st._active_base_bet()


# ── pre-bet loss cap ──────────────────────────────────────
def test_cap_stops_before_the_bet_that_would_pass_max_loss(fake_casino, cli_state, run_cli):
    fake_casino.queue("loss", "loss", "loss", "loss")
    s = cli_state(max_bets=None)
    _martingale(s, max_loss=10 * B, hard_cap=True)
    run_cli()
    # 1 + 2 + 4 lost = 7; the next bet of 8 would reach 15, past the cap of 10.
    assert s.total_bets == 3
    assert fake_casino.bet_posts == 3
    assert s.status.startswith("STOPPED: Loss cap: next bet")


def test_without_the_cap_the_oversized_bet_is_placed(fake_casino, cli_state, run_cli):
    fake_casino.queue("loss", "loss", "loss", "loss")
    s = cli_state(max_bets=None)
    _martingale(s, max_loss=10 * B)
    run_cli()
    assert s.total_bets == 4
    assert s.status.startswith("STOPPED: Max loss hit")


def test_cap_allows_a_bet_that_fits_exactly(cli_state):
    s = cli_state()
    _martingale(s, max_loss=15 * B, hard_cap=True)
    s.profit, s.current_bet = -7 * B, 8 * B
    assert st.should_stop() == (False, "")


def test_cap_keeps_the_balance_above_the_floor(cli_state):
    s = cli_state()
    _martingale(s, max_loss=100 * B, hard_cap=True)
    s.current_balance, s.stop_on_balance, s.current_bet = 1.0, 1.0 - 2 * B, 4 * B
    stop, reason = st.should_stop()
    assert stop and reason.startswith("Balance floor: next bet")


def test_cap_without_max_loss_stops_and_says_why(cli_state):
    s = cli_state()
    _martingale(s, hard_cap=True, max_loss=None)
    assert st.should_stop() == (True, "Loss cap: hard_cap needs max_loss")


# ── restart after a capped loss ───────────────────────────
def _guarded(s, **over):
    _martingale(s, max_loss=10 * B, hard_cap=True, restart_after_loss=True, recurring=True,
                stop_on_balance=1.0)
    for key, value in over.items():
        setattr(s, key, value)
    s.profit = -7 * B


@pytest.mark.parametrize("reason", ["Loss cap: next bet 0.00080000 does not fit", "Max loss hit: -0.001"])
def test_a_capped_loss_restarts_with_every_guard_in_place(cli_state, reason):
    _guarded(cli_state())
    assert st._restarts_after(reason)


@pytest.mark.parametrize("field, value", [
    ("restart_after_loss", False), ("recurring", False), ("hard_cap", False),
    ("max_loss", None), ("stop_on_balance", None),
])
def test_a_capped_loss_does_not_restart_with_a_guard_missing(cli_state, field, value):
    _guarded(cli_state(), **{field: value})
    assert not st._restarts_after("Loss cap: next bet 0.00080000 does not fit")


@pytest.mark.parametrize("reason", ["Balance floor hit: 1.0", "Balance floor: next bet",
                                    "Lane budget exceeded", "Rule stop"])
def test_other_loss_stops_never_restart(cli_state, reason):
    _guarded(cli_state())
    assert not st._restarts_after(reason)


def test_a_balance_at_the_floor_does_not_restart(cli_state):
    s = cli_state()
    _guarded(s)
    s.current_balance = s.stop_on_balance
    assert not st._restarts_after("Loss cap: next bet")


def test_restarts_in_profit_are_unchanged(cli_state):
    s = cli_state()
    s.recurring, s.profit = True, 5 * B
    assert st._restarts_after("Profit target reached: +0.0005")
    s.recurring = False
    assert not st._restarts_after("Profit target reached: +0.0005")


def test_the_loop_restarts_after_a_capped_loss_and_resets_the_session(fake_casino, cli_state,
                                                                      run_cli):
    fake_casino.queue("loss", "loss", "loss", "win")
    s = cli_state(max_bets=None)
    _guarded(s, stop_on_balance=fake_casino.balance - 100 * B)
    s.profit = 0.0
    first = s.session_id
    run_cli()
    assert s.session_id > first
    # The new session bet once from base_bet and won; then the empty script stops it.
    assert (s.total_bets, s.wins) == (1, 1)


# ── balance goal ──────────────────────────────────────────
def test_balance_goal_stops_for_good(cli_state):
    s = cli_state()
    s.recurring, s.balance_goal = True, s.current_balance
    stop, reason = st.should_stop()
    assert stop and reason.startswith("Balance goal reached")
    s.profit = 1.0
    assert not st._restarts_after(reason)


def test_balance_goal_off_changes_nothing(cli_state):
    cli_state()
    assert st.should_stop() == (False, "")


# ── strategy phases ───────────────────────────────────────
def test_active_strategy_and_first_bet_follow_the_phase(cli_state):
    s = cli_state()
    _martingale(s, hybrid_recover_at=5 * B, hybrid_recover_strategy="4", hybrid_recover_bet=3.0,
                hybrid_press_at=5 * B, hybrid_press_strategy="5", hybrid_press_bet=2.0)
    assert (st._active_strategy_key(), st._active_base_bet()) == ("2", B)
    s.hybrid_phase = st.PHASE_RECOVER
    assert (st._active_strategy_key(), st._active_base_bet()) == ("4", pytest.approx(3 * B))
    s.hybrid_phase = st.PHASE_PRESS
    assert (st._active_strategy_key(), st._active_base_bet()) == ("5", pytest.approx(2 * B))


def test_phases_off_use_the_configured_strategy_even_with_a_stale_phase(cli_state):
    s = cli_state()
    _martingale(s)
    s.hybrid_phase = st.PHASE_RECOVER
    assert (st._active_strategy_key(), st._active_base_bet()) == ("2", B)


def test_phases_imply_the_pre_bet_cap(cli_state):
    s = cli_state()
    assert not st._hard_cap_on()
    s.hybrid_recover_at = 5 * B
    assert st._hard_cap_on()


def test_a_phase_switch_restarts_the_strategy_from_its_first_bet(cli_state):
    s = cli_state()
    _martingale(s, max_loss=100 * B, hybrid_recover_at=5 * B, hybrid_recover_strategy="1",
                hybrid_recover_bet=2.0)
    s.profit, s.current_bet, s.dalembert_unit = -5 * B, 8 * B, 3
    assert st._hybrid_step()
    assert s.hybrid_phase == st.PHASE_RECOVER and s.hybrid_switches == 1
    assert s.current_bet == pytest.approx(2 * B) and s.dalembert_unit == 0
    assert not st._hybrid_step()
    s.profit = 0.0
    assert st._hybrid_step() and s.hybrid_phase == st.PHASE_BASE
    assert s.current_bet == pytest.approx(B)


def test_the_loop_bets_with_the_recovery_strategy_then_returns_to_base(fake_casino, cli_state,
                                                                       run_cli):
    fake_casino.queue("loss", "loss", "win", "win")
    s = cli_state(max_bets=4)
    # Base is Martingale; at 3 B down the session bets flat at 4 B until it is back to even.
    _martingale(s, max_loss=100 * B, hybrid_recover_at=3 * B, hybrid_recover_strategy="1",
                hybrid_recover_bet=4.0)
    run_cli()
    amounts = [round(b["amt"] / B) for b in s.recent_bets]
    assert amounts == [1, 2, 4, 1]
    assert s.hybrid_switches == 2


def test_the_session_row_marks_sessions_that_ran_with_phases(cli_state):
    s = cli_state()
    assert st._strategy_label() == s.strategy
    s.hybrid_press_at = 5 * B
    assert st._strategy_label() == f"Hybrid: {s.strategy}"


# ── config-set ────────────────────────────────────────────
@pytest.fixture
def saved(cli_state):
    s = cli_state()
    s.running = False
    st.save_config()
    return s


def _saved() -> dict:
    with open(st.CONFIG_PATH) as f:
        return json.load(f)


def test_config_set_saves_every_session_rule(saved):
    assert st.cmd_config_set([
        "max_loss=0.01", "stop_on_balance=1", "recurring=on",
        "hard_cap=on", "restart_after_loss=on", "balance_goal=20",
        "hybrid_recover_at=0.002", "hybrid_recover_strategy=7", "hybrid_recover_bet=2",
        "hybrid_press_at=0.001", "hybrid_press_floor=0.0005", "hybrid_press_strategy=5",
        "hybrid_press_bet=1.5"]) == 0
    cfg = _saved()
    assert cfg["hard_cap"] is True and cfg["restart_after_loss"] is True
    assert cfg["balance_goal"] == 20.0 and cfg["hybrid_recover_strategy"] == "7"
    assert cfg["hybrid_press_floor"] == 0.0005 and cfg["hybrid_press_bet"] == 1.5


def test_config_set_switches_the_rules_off_again(saved):
    st.cmd_config_set(["max_loss=0.01", "hard_cap=on", "balance_goal=20", "hybrid_press_at=0.001"])
    assert st.cmd_config_set(["hard_cap=off", "balance_goal=off", "hybrid_press_at=off"]) == 0
    cfg = _saved()
    assert cfg["hard_cap"] is False and cfg["balance_goal"] is None
    assert cfg["hybrid_press_at"] is None


@pytest.mark.parametrize("pair", [
    "hard_cap=maybe", "balance_goal=-1", "hybrid_recover_at=nan",
    "hybrid_recover_bet=0.5", "hybrid_press_strategy=8", "hybrid_recover_strategy=0",
])
def test_config_set_refuses_bad_values(saved, pair):
    before = _saved()
    with pytest.raises(SystemExit) as refused:
        st.cmd_config_set([pair])
    assert refused.value.code == 2
    assert _saved() == before


def test_config_set_warns_when_the_rules_cannot_work(saved, capsys):
    assert st.cmd_config_set(["max_loss=off", "hard_cap=on"]) == 0
    assert "hard_cap needs max_loss" in capsys.readouterr().out


def test_no_warning_when_nothing_is_switched_on(saved):
    assert st._session_rule_errors() == []


def test_the_rules_survive_a_config_round_trip(saved):
    st.cmd_config_set(["max_loss=0.01", "hybrid_recover_at=0.002", "hybrid_recover_bet=3"])
    st.state = st.BotState()
    assert st.load_config()
    assert st.state.hybrid_recover_at == 0.002 and st.state.hybrid_recover_bet == 3.0


def test_a_lane_takes_its_own_session_rules(saved):
    assert st.cmd_config_set(["lane2.hard_cap=on", "lane2.max_loss=0.01"]) == 0
    assert _saved()["lanes"]["items"]["2"]["overrides"]["hard_cap"] is True


# ── start-up refusal ──────────────────────────────────────
@pytest.mark.parametrize("code", [0, 2])
def test_start_is_refused_with_rules_that_cannot_work(cli_state, capsys, code):
    s = cli_state()
    s.hard_cap, s.max_loss = True, None
    with pytest.raises(SystemExit) as refused:
        st._exit_on_session_rule_errors(exit_code=code)
    assert refused.value.code == code
    assert "hard_cap needs max_loss" in capsys.readouterr().out


def test_start_goes_ahead_with_usable_rules(cli_state):
    s = cli_state()
    _martingale(s, hard_cap=True, max_loss=10 * B)
    st._exit_on_session_rule_errors()


# ── Config page ───────────────────────────────────────────
def test_the_config_page_shows_the_session_box():
    keys = {k["key"]: k for k in st._config_schema_data()["keys"]}
    switching = [k for k, v in keys.items() if v["group"] == "Strategy switching"]
    assert switching[0] == "hybrid_recover_at" and len(switching) == 7
    assert keys["hybrid_recover_strategy"]["choices"] == ["1", "2", "3", "4", "5", "6", "7"]
    assert keys["hybrid_press_strategy"]["choice_labels"]["7"] == "Delay Martingale (7)"
    assert keys["hard_cap"]["group"] == "Stops" and keys["balance_goal"]["group"] == "Stops"
    assert keys["restart_after_loss"]["group"] == "Restarts"
    assert keys["hard_cap"]["lane_overridable"] and keys["hard_cap"]["restart"] == "lane"
