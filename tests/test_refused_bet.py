"""A bet DuckDice answers but refuses stops the lane after a run of refusals, naming the amount
and DuckDice's reason; a refusal followed by a landed bet, a timeout or a 429 keeps it betting.

Run: APP_ENV=testing .venv-test/bin/python -m pytest duckdice/tests/test_refused_bet.py -q
"""

import duckdice as dd


def test_a_run_of_refusals_stops_the_lane_with_the_reason(fake_casino, cli_state, run_cli):
    fake_casino.queue(*["api_error_balance"] * dd.REFUSED_STOP, "win")
    s = cli_state(max_bets=10)
    sent = s.current_bet
    run_cli()
    assert not s.running
    assert s.status == (f"STOPPED: DuckDice refused the bet ({sent:.8f} {s.currency.upper()}): "
                        "Balance currency not supported")
    assert s.total_bets == 0
    assert list(fake_casino.script) == ["win"]


def test_a_landed_bet_restarts_the_count(fake_casino, cli_state, run_cli):
    run = ["api_error_balance"] * (dd.REFUSED_STOP - 1)
    fake_casino.queue(*run, "win", *run, "win")
    s = cli_state(max_bets=2)
    run_cli()
    assert s.status == "STOPPED: Max bets reached: 2"
    assert s.total_bets == 2


def test_timeouts_and_rate_limits_do_not_count(fake_casino, cli_state, run_cli):
    fake_casino.queue(*["timeout", "http_429"] * dd.REFUSED_STOP, "win")
    s = cli_state(max_bets=1)
    run_cli()
    assert s.status == "STOPPED: Max bets reached: 1"
