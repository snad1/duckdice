#!/usr/bin/env python3
"""
╔══════════════════════════════════════════════════════════╗
║   DuckDice AutoBot v1.0 : Live Dashboard               ║
║   Auto-betting engine with live TUI & session logging   ║
╚══════════════════════════════════════════════════════════╝
"""

import argparse
import csv
import json
import logging
import os
import queue
import random
import signal
import sqlite3
import sys
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from importlib import import_module
from importlib.util import find_spec
from logging.handlers import TimedRotatingFileHandler

from shared.core.database import cleanup_old_bets
from shared.core.diagnostics import benchmark_verdict, percentile
from shared.core.events import EVENTS_URL_SCHEMES, EventPublisher, validate_events_url
from shared.core.net import mask_proxy, validate_proxy
from shared.core.session_rules import (
    RECURRING_DELAY_MAX,
    clamp,
    martingale_chain_depth,
    parse_streak_delay,
    record_outcome,
    restart_delay_for,
    should_restart,
    streak_delay_for,
    streak_reset_stop_reason,
    streak_reset_triggered,
    streakbet_loss_factor,
)
from shared.core.validation import InvalidNumber, finite_float

try:
    import readline  # enables arrow keys, history, and line editing in input()
except ImportError:
    pass  # fallback: input() still works, just no line editing

if find_spec("requests") is None or find_spec("rich") is None:
    print("Missing dependencies. Run:  pip install requests rich")
    sys.exit(1)

# ── Shared core imports (single source of truth) ─────────
from shared.core.stats import (
    fmt_duration,
    normalize_window_bound,
    sessions_time_span,
    stats_date_window,
)

# The lane registry, its writers and the vault client came with casino-shared 0.11.0; an
# older install lacks them, so say how to fix it instead of a traceback.
try:
    from shared.core.database import purge_live_bets
    from shared.core.lanes import (
        LANE_ID_MAX,
        LANE_NAME_HELP,
        LANE_NAME_RE,
        LANE_SPLIT_HELP,
        LANE_SPLIT_MODES,
        LANE_UNSET_VALUES,
        LANES_MAX,
        PRESET_DELETE,
        PRESET_NAME_HELP,
        PRESET_NAME_RE,
        PRESETS_MAX,
        account_lanes,
        autostart_lane_ids,
        check_lane_keys,
        default_lane_name,
        lane_account,
        lane_budget_exceeded,
        lane_config,
        lane_equity,
        lane_file_ids,
        lane_ids,
        lane_name,
        lane_overrides,
        lane_path,
        lane_preset,
        lane_registry,
        lane_share,
        lane_source,
        lane_split,
        lanes_count,
        lanes_max,
        next_lane_id,
        preset_block,
        preset_users,
        recommend_lanes,
        registry_block,
        request_drain,
        set_enabled_count,
        set_lane_stopped,
        split_base_bet,
        split_budget_on,
        split_registry_pairs,
        take_drain,
    )
    from shared.core.lazy import LazyGlobal
    from shared.core.session_box import (
        HALF_SAT,
        PHASE_BASE,
        PHASE_PRESS,
        PHASE_RECOVER,
        WOLFBET_PHASE_KEYS,
        config_errors,
        floor_room,
        loss_room,
        next_phase,
        parse_amount,
        parse_flag,
        parse_multiple,
        parse_strategy_key,
    )
    from shared.core.vault import (
        KEY_ID_RE,
        Vault,
        VaultError,
        check_secret,
        vault_info,
        vault_secret,
    )
except ImportError:
    print("casino-shared 0.21.0 or newer is needed: run duckctl update", file=sys.stderr)
    sys.exit(1)

# Loaded on first use: a short read such as --status --json never needs them.
requests = LazyGlobal(globals(), "requests", lambda: import_module("requests"))
box = LazyGlobal(globals(), "box", lambda: import_module("rich.box"))
Align = LazyGlobal(globals(), "Align", lambda: import_module("rich.align").Align)
Console = LazyGlobal(globals(), "Console", lambda: import_module("rich.console").Console)
Group = LazyGlobal(globals(), "Group", lambda: import_module("rich.console").Group)
Layout = LazyGlobal(globals(), "Layout", lambda: import_module("rich.layout").Layout)
escape = LazyGlobal(globals(), "escape", lambda: import_module("rich.markup").escape)
Panel = LazyGlobal(globals(), "Panel", lambda: import_module("rich.panel").Panel)
Confirm = LazyGlobal(globals(), "Confirm", lambda: import_module("rich.prompt").Confirm)
Prompt = LazyGlobal(globals(), "Prompt", lambda: import_module("rich.prompt").Prompt)
Rule = LazyGlobal(globals(), "Rule", lambda: import_module("rich.rule").Rule)
Table = LazyGlobal(globals(), "Table", lambda: import_module("rich.table").Table)
Text = LazyGlobal(globals(), "Text", lambda: import_module("rich.text").Text)
from shared.core.run_increment import (
    OFF_VALUES as PI_OFF_VALUES,
)
from shared.core.run_increment import (
    PROFIT_INCREMENT_SCOPES,
    bumps_for_base,
    check_profit_increment,
    db_max_session_id,
    increment_on,
    load_run,
    next_milestone,
    parse_scope,
    rebaseline,
    resume_base_bet,
    run_is_stale,
    run_path,
    run_profit_done,
    save_run,
)

from core.database import db_connect, migrate_db, secure_path
from core.database import init_db as _core_init_db
from core.engine import (
    apply_action as _core_apply_action,
)
from core.engine import (
    compute_next_bet as _core_compute_next_bet,
)
from core.engine import (
    evaluate_rules as _core_evaluate_rules,
)
from core.engine import (
    wolfrider_switch as _core_wolfrider_switch,
)
from core.strategy import (
    RULE_ACTIONS,
    SEQ_MODES,
    STRATEGIES,
    StrategyRule,
)
from core.strategy import (
    describe_rule as _describe_rule,
)
from core.strategy import (
    load_rules_from_text as _load_rules_from_text,
)

# ══════════════════════════════════════════════════════════
#  CONSTANTS (configurable via environment variables)
# ══════════════════════════════════════════════════════════
API_BASE     = os.environ.get("DUCKDICE_API_BASE",    "https://duckdice.io/api")
DB_PATH      = os.environ.get("DUCKDICE_DB_PATH",     os.path.expanduser("~/.duckdice_autobot.db"))
CONFIG_PATH  = os.environ.get("DUCKDICE_CONFIG_PATH",  os.path.expanduser("~/.duckdice_autobot.json"))
STATE_PATH   = os.environ.get("DUCKDICE_STATE_PATH",   os.path.expanduser("~/.duckdice_autobot_live.json"))
PID_PATH     = os.environ.get("DUCKDICE_PID_PATH",     os.path.expanduser("~/.duckdice_autobot.pid"))
PRESET_PATH  = os.environ.get("DUCKDICE_PRESET_PATH",  os.path.expanduser("~/.duckdice_presets.json"))
RUN_PATH     = os.environ.get("DUCKDICE_RUN_PATH",     os.path.expanduser("~/.duckdice_run.json"))
LOG_DIR      = os.environ.get("DUCKDICE_LOG_DIR",      os.path.expanduser("~/.duckdice_logs"))
# A lane's restart or removal request for its next session end (.laneK for lanes 2+).
DRAIN_PATH   = os.environ.get("DUCKDICE_DRAIN_PATH", os.path.expanduser("~/.duckdice_autobot.drain"))
PAUSE_PATH   = os.environ.get("DUCKDICE_PAUSE_PATH", os.path.expanduser("~/.duckdice_autobot.paused"))
CTL_PATH     = os.environ.get("DUCKDICE_DUCKCTL", os.path.expanduser("~/.local/bin/duckctl"))
VERSION      = "1.27.1"
APP_ENV      = os.environ.get("APP_ENV", "production")

# ── Daily rotating logger ──
# Default: WARNING (production). Use --verbose for DEBUG.
os.makedirs(LOG_DIR, exist_ok=True)
logger = logging.getLogger("duckdice")
logger.setLevel(logging.WARNING)
_log_handler = TimedRotatingFileHandler(
    os.path.join(LOG_DIR, "duckdice.log"),
    when="midnight", backupCount=30, utc=False,
)
_log_handler.suffix = "%Y-%m-%d"
class _RedactingFormatter(logging.Formatter):
    """v1.9.0: the API key sits in every request URL, so an exception text or
    traceback can carry it. Mask it in every formatted log line."""

    def format(self, record):
        return _redact(super().format(record))


_log_handler.setFormatter(_RedactingFormatter(
    "%(asctime)s  %(levelname)-7s  %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
))
logger.addHandler(_log_handler)

# ══════════════════════════════════════════════════════════
#  PARALLEL LANES  (v1.10.0: WolfBet v2.35.0 / v2.36.0)
# ══════════════════════════════════════════════════════════
# A lane is one bot process with its own session, chain, counters, stops and
# pauses. Lane 1 keeps the classic paths; lanes 2..N run side by side on the
# same account, config file and stats DB (`--lane K`). Helpers: shared.core.lanes.
_BASE_STATE_PATH, _BASE_PID_PATH = STATE_PATH, PID_PATH

# Every setting: how a change reaches running lanes, and whether one lane may override it.
#   live    - a running lane re-reads it on SIGHUP
#   lane    - the lane picks it up when it restarts
#   service - shared by every lane, read at start: every lane must restart
# The key itself, the faucet (its balance can't be split) and the storage settings are shared; a
# lane may bet from its own account through key_ref, currency and proxy / proxy_ref.
_LIVE_PER_LANE = (
    "base_bet", "basebet_pct", "bet_delay", "custom_rules_text",
    "max_profit", "max_loss", "max_bets", "max_wins", "stop_on_balance",
    "milestone_bets", "milestone_wins", "milestone_losses", "milestone_profit",
    "profit_increment", "profit_threshold", "recurring", "recurring_delay",
    "streak_reset_losses", "streak_reset_delay",
    "streak_delay_loss", "streak_delay_win", "streak_delay_bets", "streakbet_loss",
    "proxy",
)
_SESSION_RULE_KEYS = (
    "hard_cap", "restart_after_loss", "balance_goal",
    "hybrid_recover_at", "hybrid_recover_strategy", "hybrid_recover_bet",
    "hybrid_press_at", "hybrid_press_floor", "hybrid_press_strategy", "hybrid_press_bet",
)
# Rule-Based (8) is never a phase strategy.
PHASE_KEYS = WOLFBET_PHASE_KEYS
LOSS_CAP_REASON = "Loss cap"
BALANCE_GOAL_REASON = "Balance goal reached"
_LANE_RESTART = (
    *_SESSION_RULE_KEYS,
    "currency", "game", "rule", "multiplier", "bet_value", 
    "strategy", "strategy_key", "win_mult", "loss_mult", "delay_martin_threshold",
    "profit_increment_scope", "key_ref", "proxy_ref",
)
_SETTINGS = {
    **{k: ("live", True) for k in _LIVE_PER_LANE},
    **{k: ("live", False) for k in ("purge_days", "db_write_mode", "events_enabled", "events_url")},
    **{k: ("lane", True) for k in _LANE_RESTART},
    **{k: ("service", False) for k in ("api_key", "faucet")},
}
_LIVE_RELOAD_KEYS = frozenset(k for k, (apply, _) in _SETTINGS.items() if apply == "live")
_LANE_FORBIDDEN_KEYS = frozenset(k for k, (_, per_lane) in _SETTINGS.items() if not per_lane)
# Never listed as waiting for a restart: the key.
_PENDING_HIDDEN = frozenset({"api_key"})


def _restart_only(keys) -> list:
    """The keys among `keys` that a running lane picks up only when it restarts."""
    return sorted(k for k in set(keys) if k in _SETTINGS and k not in _LIVE_RELOAD_KEYS)

# The host key vault: the main API key is `default`, the Telegram bot token `telegram`.
VAULT_SERVICE = "duckdice"
VAULT_KEY_ID = "default"
TG_KEY_ID = "telegram"

_FAUCET_LANES_MSG = ("Faucet mode can't run with parallel lanes: the faucet balance "
                     "can't be split. Set lanes=1 or faucet off.")


def _faucet_lanes_conflict(count: int, faucet) -> str | None:
    """v1.10.0: the refusal message when lanes > 1 meets faucet mode, else None."""
    return _FAUCET_LANES_MSG if count > 1 and bool(faucet) else None


def _check_lane_id(lane) -> int:
    """`lane` as an int in 1..LANE_ID_MAX (None = 1); raises ValueError otherwise."""
    lane = 1 if lane is None else int(lane)
    if not 1 <= lane <= LANE_ID_MAX:
        raise ValueError(f"--lane must be 1-{LANE_ID_MAX}, got {lane}")
    return lane


_log_tag = ""


def _set_lane_log_prefix(lane: int, name: str) -> None:
    """`[L3]`, or `[L3 friend-A]` once the lane has its own name; lane 1 has none until named.
    The formatter is replaced only when the tag changes (a reload usually changes nothing)."""
    global _log_tag
    named = name != default_lane_name(lane)
    tag = "" if lane <= 1 and not named else f"[L{lane} {name}] " if named else f"[L{lane}] "
    if tag == _log_tag:
        return
    _log_tag = tag
    _log_handler.setFormatter(_RedactingFormatter(
        f"%(asctime)s  %(levelname)-7s  {tag}%(message)s", datefmt="%Y-%m-%d %H:%M:%S"))


def _apply_lane(lane) -> None:
    """Switch this process to lane `lane`: state/pid paths and the log prefix.
    Raises ValueError outside 1..LANE_ID_MAX."""
    global STATE_PATH, PID_PATH
    lane = _check_lane_id(lane)
    state.lane = lane
    if lane > 1:
        STATE_PATH = lane_path(_BASE_STATE_PATH, lane)
        PID_PATH = lane_path(_BASE_PID_PATH, lane)
    _set_lane_log_prefix(lane, lane_name(_read_config_raw() or {}, lane))

# decoy is DuckDice's free play coin: real bets, no money.
CURRENCIES  = ["btc", "eth", "ltc", "doge", "trx", "bch", "xrp", "usdt", "bnb", "usdc", "sol", "xlm",
               "decoy"]

# ══════════════════════════════════════════════════════════
#  DATABASE SETUP (delegates to core.database)
# ══════════════════════════════════════════════════════════
def init_db():
    _core_init_db(DB_PATH)
    migrate_db(DB_PATH)

# ══════════════════════════════════════════════════════════
#  CONFIG PERSISTENCE
# ══════════════════════════════════════════════════════════
_CONFIG_KEYS = [
    "api_key", "currency", "game", "rule", "multiplier", "bet_value",
    "base_bet", "strategy", "strategy_key", "win_mult", "loss_mult",
    "bet_delay", "max_profit", "max_loss", "max_bets", "max_wins",
    "stop_on_balance", "custom_rules_text", "delay_martin_threshold",
    "profit_increment", "profit_threshold", "profit_increment_scope", "faucet",
    # v1.7.0: WolfBet v2.16.0 / v2.25.3 / v2.28.2 / v2.32.0 session keys.
    "recurring", "recurring_delay", "basebet_pct",
    "milestone_bets", "milestone_wins", "milestone_losses", "milestone_profit",
    "streak_reset_losses", "streak_reset_delay",
    # v1.9.0: WolfBet v2.26.0 / v2.27.0 tooling keys.
    "proxy", "purge_days", "db_write_mode",
    "events_enabled", "events_url",
    "key_ref", "proxy_ref",
    *_SESSION_RULE_KEYS,
]

# (N, X) tuples, stored on disk as "N:X" strings (null when off), WolfBet v2.28.2.
_STREAK_TUPLE_KEYS = ["streak_delay_loss", "streak_delay_win", "streak_delay_bets", "streakbet_loss"]

# Delays clamped on load / reload: (attr, label). CLI floor is 0.
_CLAMPED_DELAYS = [("recurring_delay", "recurring_delay"),
                   ("streak_reset_delay", "streak_reset_delay")]


def _encode_streak_tuple(tup):
    if not tup or not tup[0]:
        return None
    return f"{int(tup[0])}:{float(tup[1]):g}"


def _serialize_keys(keys) -> dict:
    data = {k: getattr(state, k) for k in keys}
    for k in _STREAK_TUPLE_KEYS:
        data[k] = _encode_streak_tuple(getattr(state, k))
    return data


def _clamp_delays() -> list:
    """Clamp the pause delays into 0..RECURRING_DELAY_MAX; return the messages."""
    msgs = []
    for attr, label in _CLAMPED_DELAYS:
        try:
            val = float(getattr(state, attr))
        except (TypeError, ValueError):
            val = 0.0
        val, msg = clamp(label, val, 0, RECURRING_DELAY_MAX)
        setattr(state, attr, val)
        if msg:
            msgs.append(msg)
            logger.warning(msg)
    return msgs


def _sanitize_tooling_keys() -> None:
    """Validate proxy / purge_days / db_write_mode after a load or reload; apply the proxy."""
    try:
        state.proxy = validate_proxy(state.proxy)
    except ValueError as e:
        logger.warning("config proxy ignored: %s", e)
        console.print(f"[yellow]Saved proxy ignored: {e}[/]")
        state.proxy = None
    try:
        state.purge_days = int(max(1, min(30, int(state.purge_days))))
    except (TypeError, ValueError):
        state.purge_days = 3
    if str(state.db_write_mode).strip().lower() not in ("async", "sync"):
        state.db_write_mode = "async"
    state.db_write_mode = str(state.db_write_mode).strip().lower()
    _apply_proxy_to_session()


def _apply_loaded(data: dict, keys) -> None:
    """Apply a saved config / preset dict to `state` and re-arm per-session values."""
    for k in keys:
        if k in data:
            setattr(state, k, data[k])
    for k in _STREAK_TUPLE_KEYS:
        if k in data:
            setattr(state, k, parse_streak_delay(data[k]))
    for msg in _clamp_delays():
        console.print(f"[yellow]{msg}[/]")
    _sanitize_tooling_keys()
    state.current_bet = state.base_bet
    if state.profit_threshold:
        state.next_profit_milestone = state.profit_threshold
    if state.custom_rules_text:
        state.custom_rules = _load_rules_from_text(state.custom_rules_text)

def _mask_key(key: str) -> str:
    """Mask API key for safe logging: show first 8 + last 4 chars."""
    if not key or len(key) < 16:
        return "***"
    return f"{key[:8]}...{key[-4:]}"


MIN_BET_MAX_MULTIPLE = 10.0
MIN_BET_MAX_BALANCE_FRACTION = 0.25


def _bounded_min_bet(value, base_bet: float, balance: float) -> float | None:
    """Accept a server-advertised minimum only when it is finite and bounded.

    The ceiling is the larger of 10x the configured base bet and a quarter of the
    balance, so a tampered or misparsed 422 cannot raise the stake without limit.
    """
    try:
        amount = finite_float("minimum bet", value, minimum=0)
    except InvalidNumber:
        return None
    if amount <= 0:
        return None
    if base_bet > 0 and amount > base_bet * MIN_BET_MAX_MULTIPLE:
        return None
    if balance > 0 and amount > balance * MIN_BET_MAX_BALANCE_FRACTION:
        return None
    return amount


def _redact(text) -> str:
    """Replace the live API key in `text` with its masked form (v1.9.0).

    DuckDice puts the key in the URL query (`?api_key=`), so `requests` errors
    (ConnectionError, HTTPError) quote it. Use on every log line, error
    message and printed exception that may come from an API call.
    """
    text = str(text)
    st = globals().get("state")
    key = getattr(st, "api_key", "") or ""
    env_key = os.environ.get("DUCKDICE_API_KEY") or ""
    for k in {key, env_key}:
        if len(k) >= 8 and k in text:
            text = text.replace(k, _mask_key(k))
    return text

def save_config():
    if state.lane > 1:
        # v1.10.0 (WolfBet v2.35.0): a lane's state holds base + its overrides;
        # writing it back would leak them into the shared base config.
        logger.info("save_config skipped on lane %d (base config is lane 1's)", state.lane)
        return
    data = _serialize_keys(_CONFIG_KEYS)
    # v1.10.0 (WolfBet v2.36.0): an untouched split base bet is saved as the full one.
    if state.base_bet_split is not None and state.base_bet == state.base_bet_split:
        data["base_bet"] = state.base_bet_disk
    # v1.10.0 (WolfBet v2.35.0): keep the lanes block (count, split, overrides).
    old = _read_config_raw() or {}
    if "lanes" in old:
        data["lanes"] = old["lanes"]
    # A vault proxy carries a password: the file keeps its own proxy value, never the vault's.
    if state.proxy_ref:
        data["proxy"] = old.get("proxy")
    # The key lives in the vault once it reads back equal. The file keeps a copy only while the
    # vault can't take it, never another account's key and never one that came from the env.
    if _store_key_in_vault():
        if "api_key" in old:
            _backup_config_once(".pre-vault", "moving the API key to the vault")
        data.pop("api_key", None)
    elif state.key_ref != VAULT_KEY_ID or (state.api_key and state.api_key == _env_key()):
        if "api_key" in old:
            data["api_key"] = old["api_key"]
        else:
            data.pop("api_key", None)
    _write_config_raw(data)
    logger.info("Config saved (key=%s)", _mask_key(state.api_key))


def _env_key() -> str:
    return os.environ.get("DUCKDICE_API_KEY") or ""


def _active_key(config_key: str, key_ref: str = VAULT_KEY_ID) -> str:
    """The API key this lane bets with. For `default`: the config's copy (only there while the
    vault can't take it), else the vault, else the env (moved into the vault on lane 1's start).
    Any other key comes from the vault only."""
    if key_ref != VAULT_KEY_ID:
        return vault_secret(VAULT_SERVICE, key_ref, log=logger) or ""
    return (config_key or vault_secret(VAULT_SERVICE, VAULT_KEY_ID, log=logger)
            or _env_key())


def _vault_proxy(merged: dict):
    """(proxy URL, problem): the vault proxy a lane names with proxy_ref, else its own proxy."""
    ref = merged.get("proxy_ref")
    if not ref:
        return merged.get("proxy"), None
    url = vault_secret(VAULT_SERVICE, ref, "proxy", log=logger)
    if url is None:
        return None, f"Lane {state.lane}: proxy {ref} is not in the vault"
    return url, None


def _store_key_in_vault() -> bool:
    """Make the vault's default equal the key in use (lane 1 only). True once it reads back equal."""
    if state.lane > 1 or not state.api_key or state.key_ref != VAULT_KEY_ID:
        return False
    try:
        vault = Vault(VAULT_SERVICE)
        if vault.secret(VAULT_KEY_ID) != state.api_key:
            vault.put(VAULT_KEY_ID, state.api_key, "DuckDice main API key")
            logger.info("API key stored in the vault as %s", VAULT_KEY_ID)
        return vault.secret(VAULT_KEY_ID) == state.api_key
    except (VaultError, OSError, ValueError) as e:
        logger.warning("Key vault unavailable: %s", e)
        return False


def _sync_vault_key() -> None:
    """Move the key into the vault, then drop the config file's plaintext copy (one backup
    kept) and say once that the env copy can go too."""
    if not _store_key_in_vault():
        return
    raw = _read_config_raw() or {}
    if "api_key" in raw:
        _backup_config_once(".pre-vault", "moving the API key to the vault")
        raw.pop("api_key")
        _write_config_raw(raw)
        logger.info("API key removed from %s; the vault keeps it", CONFIG_PATH)
    if _env_key():
        msg = ("DUCKDICE_API_KEY is still set: the vault holds the key now, "
               "remove it from ~/duckdice-bot/.env")
        logger.warning(msg)
        console.print(f"[yellow]{msg}[/]")


def _apply_lane_account(data: dict, merged: dict) -> None:
    """This lane's key, vault proxy and same-account split, read at start: a lane whose key
    or proxy is missing gets an `account_problem` instead of another account's."""
    state.split_lanes = account_lanes(data, state.lane, _LANE_FORBIDDEN_KEYS, VAULT_KEY_ID)
    state.key_ref = merged.get("key_ref") or VAULT_KEY_ID
    state.proxy_ref = merged.get("proxy_ref") or None
    problem = None
    if state.proxy_ref:                   # a plain proxy was already checked on load
        state.proxy, problem = _vault_proxy(merged)
        _apply_proxy_to_session()
    state.api_key = _active_key(data.get("api_key") or "", state.key_ref)
    if problem is None and not state.api_key and state.key_ref != VAULT_KEY_ID:
        problem = f"Lane {state.lane}: key {state.key_ref} is not in the vault"
    state.account_problem = problem

def load_config(base_only: bool = False) -> bool:
    """Load the saved config into state: Base, then this lane's preset, overrides and bet split.

    base_only loads Base alone, for the commands that edit Base: lane 1 may run from a preset,
    and its values must never be written back as Base.
    """
    if not os.path.exists(CONFIG_PATH):
        return False
    try:
        with open(CONFIG_PATH) as f:
            data = json.load(f)
        _apply_loaded(data, _CONFIG_KEYS)
        _apply_lane_account(data, _apply_lane_config(data, base_only))
        # A saved events_url wins; DUCKDICE_EVENTS_URL only fills in a config without one.
        env_events_url = os.environ.get("DUCKDICE_EVENTS_URL")
        if env_events_url and not data.get("events_url"):
            state.events_url = env_events_url
        secure_path(CONFIG_PATH)
        return True
    except Exception:
        return False

def _read_config_raw() -> dict | None:
    """The saved config file as a dict, or None when missing / unreadable."""
    try:
        with open(CONFIG_PATH) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write_config_raw(data: dict) -> None:
    fd = os.open(CONFIG_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)


def _remember_config_base(data: dict, merged: dict) -> None:
    """Keep the file's base and this lane's split base apart from the live, bumped one."""
    state.base_bet_disk = data.get("base_bet")
    state.base_bet_split = (merged.get("base_bet")
                            if merged.get("base_bet") != data.get("base_bet") else None)


def _configured_base():
    return state.base_bet_split if state.base_bet_split is not None else state.base_bet_disk


def _apply_lane_config(data: dict, base_only: bool = False) -> dict:
    """v1.10.0 (WolfBet v2.35.0 / v2.36.0): lane count, split mode and this
    lane's overrides + bet split on top of the base values already applied."""
    state.lanes_count = lanes_count(data)
    state.lane_split = lane_split(data)
    # v1.11.0 (WolfBet v2.36.0): a split bet below the learned 422 minimum
    # stays full (0 until a 422 is seen: no minimum known).
    merged, warning = ((dict(data), None) if base_only else
                     lane_config(data, state.lane, _LANE_FORBIDDEN_KEYS, state.min_bet))
    if warning:
        logger.warning(warning)
    _remember_config_base(data, merged)
    changed = False
    for k, v in merged.items():
        if k in data and data[k] == v:
            continue                      # base value, already applied
        if k in _STREAK_TUPLE_KEYS:
            setattr(state, k, parse_streak_delay(v))
        elif k in _CONFIG_KEYS:
            setattr(state, k, v)
        else:
            continue
        changed = True
    if changed:
        for msg in _clamp_delays():
            console.print(f"[yellow]{msg}[/]")
        _sanitize_tooling_keys()
        state.current_bet = state.base_bet
        if state.profit_threshold:
            state.next_profit_milestone = state.profit_threshold
        if "custom_rules_text" in merged and state.custom_rules_text:
            state.custom_rules = _load_rules_from_text(state.custom_rules_text)
    return merged

# ══════════════════════════════════════════════════════════
#  PRESETS
# ══════════════════════════════════════════════════════════
_PRESET_KEYS = [
    "currency", "game", "rule", "multiplier", "bet_value",
    "base_bet", "strategy", "strategy_key", "win_mult", "loss_mult",
    "bet_delay", "max_profit", "max_loss", "max_bets", "max_wins",
    "stop_on_balance", "custom_rules_text", "delay_martin_threshold",
    "profit_increment", "profit_threshold", "profit_increment_scope", "faucet",
    "recurring", "recurring_delay", "basebet_pct",
    "milestone_bets", "milestone_wins", "milestone_losses", "milestone_profit",
    "streak_reset_losses", "streak_reset_delay",
    "proxy", "purge_days", "db_write_mode",
    *_SESSION_RULE_KEYS,
]



def _reload_live_config() -> dict:
    """Re-read CONFIG_PATH and apply only live-safe fields; return {field: (old, new)}."""
    if not os.path.exists(CONFIG_PATH):
        return {}
    try:
        with open(CONFIG_PATH) as f:
            data = json.load(f)
    except Exception as e:
        logger.warning("live reload: failed to parse config: %s", e)
        return {}
    # v1.10.0 (WolfBet v2.35.0 / v2.36.0): this lane's overrides + bet split.
    raw, data = data, lane_config(data, state.lane, _LANE_FORBIDDEN_KEYS, state.min_bet)[0]
    data["proxy"] = _vault_proxy(data)[0]
    state.lanes_count = lanes_count(raw)
    state.split_lanes = account_lanes(raw, state.lane, _LANE_FORBIDDEN_KEYS, VAULT_KEY_ID)
    _set_lane_log_prefix(state.lane, lane_name(raw, state.lane))
    applied, skipped, pending = {}, [], {}
    tuple_keys = set(_STREAK_TUPLE_KEYS)
    with state.lock:
        for k, v in data.items():
            if k == "base_bet":
                continue
            new_val = parse_streak_delay(v) if k in tuple_keys else v
            old_val = getattr(state, k, None)
            if k in _LIVE_RELOAD_KEYS:
                if old_val != new_val:
                    setattr(state, k, new_val)
                    applied[k] = (old_val, new_val)
            elif k in _CONFIG_KEYS and old_val != new_val:
                skipped.append(k)
                if k in _SETTINGS and k not in _PENDING_HIDDEN:
                    pending[k] = [old_val, new_val]
        _clamp_delays()
    # The live base carries bumps, so a change is judged against the configured base.
    new_base, old_base = data.get("base_bet"), _configured_base()
    if old_base is None:
        old_base = state.base_bet
    if new_base is not None and abs(float(new_base) - float(old_base)) > 1e-12:
        _remember_config_base(raw, data)
        applied["base_bet"] = (state.base_bet, new_base)
        _rebase_run_for_base_change(new_base)
    if {"proxy", "purge_days", "db_write_mode"} & set(applied):
        _sanitize_tooling_keys()
        _sync_writer_mode()
    if "events_enabled" in applied or "events_url" in applied:
        _stop_events()
        _start_events()
    # v1.12.0 (WolfBet v2.37.0): turning the increment off ends the run;
    # turning it back on starts a fresh run at the current session.
    if state.profit_increment_scope == "run" and (
            "profit_increment" in applied or "profit_threshold" in applied):
        if not _increment_on():
            _end_run("increment off")
        elif state.run_first_session is None and state.session_id:
            _attach_run(state.session_id)
            state.next_profit_milestone = state.profit_threshold
    if "custom_rules_text" in applied and state.custom_rules_text:
        try:
            state.custom_rules = _load_rules_from_text(state.custom_rules_text)
        except Exception as e:
            logger.warning("live reload: rule reparse failed: %s", e)
    state.pending_restart = pending
    if skipped:
        logger.warning("live reload: skipped %d unsafe field(s): restart to apply: %s",
                       len(skipped), ", ".join(sorted(skipped)))
    return applied


def _redact_url(url: str | None) -> str:
    """Show an events URL as scheme://host[:port] (unix: the socket path), never credentials."""
    if not url:
        return "off"
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(url)
        if parts.scheme == "unix":
            return f"unix://{parts.path}"
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
        return f"{parts.scheme}://{host}{port}"
    except ValueError:
        return "(invalid url)"


_RELOAD_MASKS = {
    "proxy": lambda v: mask_proxy(v),
    "events_url": lambda v: _redact_url(v),
}


def _sig_reload(sig, frame):
    """SIGHUP handler: reload live-safe config. Never raises."""
    try:
        applied = _reload_live_config()
        if applied:
            logger.info("SIGHUP: reloaded %d live field(s): %s",
                        len(applied), ", ".join(sorted(applied)))
            _emit_lifecycle("reload", {"applied": {
                k: [_RELOAD_MASKS[k](old), _RELOAD_MASKS[k](new)] if k in _RELOAD_MASKS
                else [old, new]
                for k, (old, new) in applied.items()}})
        else:
            logger.info("SIGHUP: no live-safe changes to apply")
    except Exception as e:
        logger.warning("SIGHUP handler raised: %s", e)

def _preset_fields() -> list:
    """Keys a preset holds: what a lane may set, without a plain proxy URL (refs only)."""
    keys = list(_PRESET_KEYS) + [k for k in _STREAK_TUPLE_KEYS if k not in _PRESET_KEYS]
    return [k for k in keys if k not in _LANE_FORBIDDEN_KEYS and k != "proxy"]


def _import_old_presets() -> None:
    """Move presets from the old presets file into the config, once.

    Only keys a lane may set are kept (a plain proxy URL is dropped), a name already in the
    config wins, and the old file is kept as .imported so a second run finds nothing.
    """
    if not os.path.exists(PRESET_PATH) or not os.path.exists(CONFIG_PATH):
        return
    try:
        with open(PRESET_PATH) as f:
            old = json.load(f)
    except (OSError, ValueError):
        return
    raw = _read_config_raw()
    if raw is None:
        return
    presets = preset_block(raw)
    fields = _preset_fields()
    for name, values in (old.items() if isinstance(old, dict) else ()):
        key = str(name).strip().lower()
        if not isinstance(values, dict) or key in presets or not PRESET_NAME_RE.match(key):
            if isinstance(values, dict) and key not in presets:
                logger.warning("preset %r not imported: %s", name, PRESET_NAME_HELP)
            continue
        presets[key] = {k: values[k] for k in fields if k in values}
    if len(presets) > PRESETS_MAX:
        logger.warning("old presets not imported: more than %d presets", PRESETS_MAX)
        return
    raw["presets"] = presets
    _write_config_raw(raw)
    os.replace(PRESET_PATH, PRESET_PATH + ".imported")


def _load_all_presets() -> dict:
    _import_old_presets()
    return preset_block(_read_config_raw() or {})


def _save_all_presets(presets: dict):
    raw = _read_config_raw() or {}
    raw["presets"] = presets
    _write_config_raw(raw)


def save_preset(name: str):
    name = name.strip().lower()
    if not PRESET_NAME_RE.match(name):
        raise ValueError(PRESET_NAME_HELP)
    presets = _load_all_presets()
    if name not in presets and len(presets) >= PRESETS_MAX:
        raise ValueError(f"At most {PRESETS_MAX} presets: delete one first.")
    data = _serialize_keys(_PRESET_KEYS)
    fields = _preset_fields()
    presets[name] = {k: v for k, v in data.items() if k in fields}
    _save_all_presets(presets)


def load_preset(name: str) -> bool:
    presets = _load_all_presets()
    if name not in presets:
        return False
    _apply_loaded(presets[name], _PRESET_KEYS)
    return True


def delete_preset(name: str) -> bool:
    presets = _load_all_presets()
    if name not in presets:
        return False
    users = preset_users(_read_config_raw() or {}, name)
    if users:
        raise ValueError(f"Preset {name} is in use by lane(s) {', '.join(map(str, users))}: "
                         "move them to Base or another preset first.")
    del presets[name]
    _save_all_presets(presets)
    return True


def list_presets() -> dict:
    return _load_all_presets()

# ══════════════════════════════════════════════════════════
#  RULE-BASED STRATEGY ENGINE  (v2: DarkDice-inspired)
# ══════════════════════════════════════════════════════════

# ── Condition types ──
COND_TYPES = {
    "1": "sequence",   # streak / count based
    "2": "profit",     # profit / loss / balance based
    "3": "bet",        # bet property based
}

# SEQ_MODES imported from core.strategy
SEQ_TRIGGERS = {"1": "win", "2": "loss", "3": "bet"}

# ── Profit sub-options ──
PROFIT_FIELDS = {"1": "profit", "2": "loss", "3": "balance"}

# ── Bet sub-options ──
BET_FIELDS = {"1": "amount", "2": "number", "3": "winchance", "4": "payout"}

# ── Comparison operators (for profit and bet conditions) ──
CMP_OPS = {
    "1": ("gte", ">="),
    "2": ("gt",  ">"),
    "3": ("lte", "<="),
    "4": ("lt",  "<"),
}

# RULE_ACTIONS, StrategyRule, _describe_rule, _cmp, _load_rules_from_text
# all imported from core.strategy (single source of truth)


def _apply_action(rule: StrategyRule):
    """Execute a rule's action on the bot state (delegates to core.engine)."""
    mutations = _core_apply_action(
        rule, state.current_bet, state.base_bet,
        state.rule, state.multiplier, state.current_streak,
        initial_multiplier=state.initial_multiplier,
    )
    for k, v in mutations.items():
        if k == "stop_reason":
            state.status = v
            logger.warning("RULE STOP triggered: %s", rule.description)
        elif k == "running":
            state.running = v
        else:
            setattr(state, k, v)
    if mutations:
        logger.debug("RULE FIRED: %s → %s", rule.description, list(mutations.keys()))


def apply_rules(bet_state: str):
    """Evaluate and apply all rule-based strategy rules (delegates to core.engine)."""
    triggered = _core_evaluate_rules(
        state.custom_rules, bet_state, state.wins, state.losses,
        state.total_bets, state.current_streak, state.profit,
        state.current_balance, state.current_bet, state.multiplier,
    )
    for rule in triggered:
        logger.debug("RULE FIRED: %s", rule.description)
        _apply_action(rule)


# ══════════════════════════════════════════════════════════
#  BOT STATE: single shared object
# ══════════════════════════════════════════════════════════
class BotState:
    def __init__(self):
        self.lock = threading.Lock()

        # ── runtime flags ──
        self.running  = False
        self.paused   = False
        self.stopping = False

        # ── config ──
        self.api_key        = ""
        self.currency       = "usdt"
        self.game           = "dice"
        self.rule           = "over"
        self.multiplier     = 2.01
        self.initial_multiplier = 2.01
        self.bet_value      = 50.49
        self.base_bet       = 0.0001
        self.current_bet    = 0.0001
        self.strategy       = "Martingale"
        self.strategy_key   = "2"
        self.win_mult       = 1.0
        self.loss_mult      = 2.0

        # ── rule-based strategy ──
        self.custom_rules: list[StrategyRule] = []
        self.custom_rules_text: str = ""

        # ── stop conditions ──
        self.max_profit      : float | None = None
        self.max_loss        : float | None = None
        self.max_bets        : int | None   = None
        self.max_wins        : int | None   = None
        self.stop_on_balance : float | None = None

        # ── session info ──
        self.session_id     = None
        self.session_start  = time.time()
        self.total_bets     = 0
        self.wins           = 0
        self.losses         = 0
        self.profit         = 0.0
        self.wagered        = 0.0
        self.start_balance  = 0.0
        self.current_balance= 0.0

        # ── streaks ──
        self.current_streak  = 0   # + = win streak, - = loss streak
        self.max_win_streak  = 0
        self.max_loss_streak = 0

        # ── extremes ──
        self.highest_bet     = 0.0
        self.highest_win     = 0.0
        self.biggest_loss    = 0.0
        self.highest_balance = 0.0
        self.lowest_balance  = float("inf")

        # ── bet pacing ──
        # ── faucet mode ──
        self.faucet          = False   # DuckDice faucet mode (free bets)

        self.bet_delay       = 0       # seconds between bets (configurable)
        self.backoff_delay   = 1.0     # current backoff (grows on consecutive errors)
        self.max_backoff     = 30.0    # cap for exponential backoff
        self.consecutive_errors = 0
        self._insufficient_balance = False
        self.refused_run = 0  # bets DuckDice refused in a row (see REFUSED_STOP)

        # ── rate limiting (no headers from DuckDice: Cloudflare-based) ──
        self.rate_limit      = 0
        self.rate_remaining  = 0
        self.rate_wait       = False
        self.rate_backoff    = 2.0     # current probe interval (exponential: 2→4→8→16→32)
        self.rate_reset_at   = 0.0     # legacy (kept for monitor compatibility)

        # ── performance ──
        self.bets_per_minute = 0.0
        self.bets_per_second = 0.0
        self.peak_bps        = 0.0   # highest bets in a single second
        self.low_bps         = float("inf")  # lowest bets in a completed second
        self.peak_bpm        = 0.0   # highest bets in a single minute
        self.low_bpm         = float("inf")  # lowest bets in a completed minute
        self._bets_this_sec  = 0     # counter for current second
        self._bets_this_min  = 0     # counter for current minute
        self._current_sec    = 0     # which second we're in (int timestamp)
        self._current_min    = 0     # which minute we're in (int timestamp // 60)
        self.bet_timestamps  = deque(maxlen=120)

        # ── profit history for sparkline / graph ──
        self.profit_history  = deque(maxlen=80)
        self.profit_history.append(0.0)

        # ── recent bets ──
        self.recent_bets = deque(maxlen=10)

        # ── status messages ──
        self.status     = "Initializing..."
        self.last_error = ""

        # ── profit-based base bet increment ──
        self.profit_increment    : float | None = None   # amount to add to base_bet each milestone
        self.profit_threshold    : float | None = None   # profit interval that triggers increment
        self.next_profit_milestone: float = 0.0              # next profit level to trigger bump
        # v1.12.0 (WolfBet v2.37.0): run-wide scope + its persisted run
        self.profit_increment_scope: str = "session"          # session | run
        self.run_first_session   : int | None = None
        self.run_since           : str | None = None
        self.run_bumps           : int = 0
        self.run_profit_done     : float = 0.0
        self.run_base_origin     : float | None = None  # base the bumps were earned on

        # ── strategy internal state ──
        self.dalembert_unit = 0
        self.paroli_count   = 0
        self.delay_martin_threshold = 3   # Delay Martingale: flat for this many consecutive losses

        # -- session box: pre-bet loss cap, loss restart, balance goal, phases --
        self.hard_cap                : bool = False
        self.restart_after_loss      : bool = False
        self.balance_goal            : float | None = None
        self.hybrid_recover_at       : float | None = None
        self.hybrid_recover_strategy : str = "2"
        self.hybrid_recover_bet      : float = 1.0
        self.hybrid_press_at         : float | None = None
        self.hybrid_press_floor      : float = 0.0
        self.hybrid_press_strategy   : str = "5"
        self.hybrid_press_bet        : float = 1.0
        self.hybrid_phase            : str = PHASE_BASE
        self.hybrid_switches         : int = 0

        # ── v1.7.0 session cycles (WolfBet v2.16.0 / v2.32.0) ──
        self.recurring          = False
        self.recurring_delay    : float = 60
        self.streak_reset_losses: int   = 0      # 0 = off
        self.streak_reset_delay : float = 600
        self.last_broken_loss_streak = 0
        # streak pacing / sizing, (N, X) tuples; N = 0 disables
        self.streak_delay_loss  = (0, 0.0)
        self.streak_delay_win   = (0, 0.0)
        self.streak_delay_bets  = (0, 0.0)
        self.streakbet_loss     = (0, 0.0)
        self.basebet_pct        : float = 0.0    # 0 = off; fraction of balance
        self.min_bet            : float = 0.0    # casino minimum learned from a 422
        # milestone notifications (log + status only)
        self.milestone_bets     : int   = 100
        self.milestone_wins     : int   = 0
        self.milestone_losses   : int   = 0
        self.milestone_profit   : float = 0.0
        self._last_profit_milestone = 0.0
        # uptime freeze during the pause between cycles (WolfBet v2.28.4)
        self.session_bet_ended_at    : float | None = None
        self.session_pause_started_at: float | None = None
        self.session_pause_total     : float = 0.0
        self.run_started_at = time.time()

        # ── v1.9.0 observability (WolfBet v2.17.0 / v2.30.3-v2.30.5) ──
        self._last_api_ms       = 0.0
        self._api_ms_total      = 0.0
        self._api_ms_count      = 0
        self.peak_api_ms        = 0.0
        self._api_samples       = deque(maxlen=500)
        self._on_target_count   = 0
        self._cycle_ms          = 0.0   # alias of cycle p50 (state-file compat)
        self._cycle_overhead_ms = 0.0
        self._cycle_samples     = deque(maxlen=500)

        # ── v1.9.0 tooling (WolfBet v2.26.0 / v2.27.0) ──
        self.proxy        : str | None = None
        self.purge_days   : int = 3
        self.db_write_mode: str = "async"
        self.events_enabled: bool = False
        self.events_url    : str | None = os.environ.get("DUCKDICE_EVENTS_URL") or None

        # ── v1.10.0 parallel lanes (WolfBet v2.35.0 / v2.36.0) ──
        # lane_share None = no split budget. lane_run_profit carries the
        # lane's result across its sessions (recurring / streak-reset cycles).
        self.lane            = 1
        self.lanes_count     = 1
        self.split_lanes     = 1          # enabled lanes on this lane's account (key + currency)
        self.key_ref         = "default"
        self.proxy_ref       : str | None = None
        self.account_problem : str | None = None
        self.pending_restart : dict = {}   # saved restart-only changes: {key: [running, saved]}
        self.lane_split      = "none"     # see shared.core.lanes.LANE_SPLIT_MODES
        self.lane_share      : float | None = None
        self.lane_run_profit = 0.0
        # On-disk vs split base bet, so save_config never writes the split one.
        self.base_bet_disk   = None
        self.base_bet_split  = None


state   = BotState()
console = LazyGlobal(globals(), "console", lambda: Console())


def _console_to_stderr() -> None:
    """Send Rich output to stderr, so stdout carries only the JSON document."""
    global console
    if isinstance(console, LazyGlobal):
        console = LazyGlobal(globals(), "console", lambda: Console(file=sys.stderr))
    else:
        console.file = sys.stderr

# ══════════════════════════════════════════════════════════
#  METRICS  (v1.9.0: WolfBet v2.17.0 / v2.30.3-v2.30.5)
# ══════════════════════════════════════════════════════════
def _compute_api_avg() -> float:
    """All-time mean API time in ms (0 when no samples yet)."""
    if state._api_ms_count == 0:
        return 0.0
    return state._api_ms_total / state._api_ms_count


def _compute_api_p50() -> float:
    """Median API time in ms over the last-500-sample window (0 when empty)."""
    if not state._api_samples:
        return 0.0
    return percentile(sorted(state._api_samples), 0.50)


def _compute_api_p99() -> float:
    """99th-percentile API time in ms over the last-500-sample window (0 when empty)."""
    if not state._api_samples:
        return 0.0
    return percentile(sorted(state._api_samples), 0.99)


def _compute_on_target_pct() -> float | None:
    """% of bets whose API time <= bet_delay; None when no delay or no samples."""
    if state.bet_delay <= 0 or state._api_ms_count == 0:
        return None
    return (state._on_target_count / state._api_ms_count) * 100


def _compute_api_rolling_avg() -> float:
    """Mean API ms over the same window as p50 / p99 (0 when empty)."""
    if not state._api_samples:
        return 0.0
    return sum(state._api_samples) / len(state._api_samples)


def _compute_cycle_p50() -> float:
    """Median per-bet cycle time in ms over the rolling window (0 when empty)."""
    if not state._cycle_samples:
        return 0.0
    return percentile(sorted(state._cycle_samples), 0.50)


def _compute_cycle_p99() -> float:
    """99th-percentile per-bet cycle time in ms (0 when empty)."""
    if not state._cycle_samples:
        return 0.0
    return percentile(sorted(state._cycle_samples), 0.99)


def _compute_cycle_mean() -> float:
    """Mean per-bet cycle time in ms (0 when empty); drives recent BPS."""
    if not state._cycle_samples:
        return 0.0
    return sum(state._cycle_samples) / len(state._cycle_samples)


def _compute_recent_bps() -> float:
    """Windowed BPS = 1000 / cycle mean (same statistic as the theoretical max)."""
    cycle_mean = _compute_cycle_mean()
    return 1000.0 / cycle_mean if cycle_mean > 0 else 0.0


def _compute_theoretical_max_bps() -> float:
    """Ceiling BPS = 1 / max(bet_delay, rolling api avg). 0 when both are 0."""
    floor = max(float(state.bet_delay or 0), _compute_api_rolling_avg() / 1000.0)
    return (1.0 / floor) if floor > 0 else 0.0


def _compute_efficiency_pct() -> float:
    """Recent BPS as % of the theoretical max (capped at 100); session BPS until the window fills."""
    tmax = _compute_theoretical_max_bps()
    if tmax <= 0:
        return 0.0
    recent = _compute_recent_bps() or state.bets_per_second
    return min(100.0, recent / tmax * 100)


def _record_api_ms(dt_ms: float) -> None:
    """Update every API-timing counter from one request."""
    with state.lock:
        state._last_api_ms   = dt_ms
        state._api_ms_total += dt_ms
        state._api_ms_count += 1
        state._api_samples.append(dt_ms)
        state.peak_api_ms = max(state.peak_api_ms, dt_ms)
        if state.bet_delay > 0 and dt_ms <= state.bet_delay * 1000:
            state._on_target_count += 1


def _record_cycle_ms(cycle_ms: float) -> None:
    """Push one full-iteration cycle time; overhead = cycle p50 - api p50 - delay."""
    with state.lock:
        state._cycle_samples.append(cycle_ms)
        state._cycle_ms = _compute_cycle_p50()
        api_ref = _compute_api_p50() if state._api_samples else state._last_api_ms
        state._cycle_overhead_ms = max(
            0.0, state._cycle_ms - api_ref - float(state.bet_delay or 0) * 1000)


def _metrics_state_dict() -> dict:
    """Metric keys written to the state file (read by --status / --monitor / --diagnose)."""
    ot = _compute_on_target_pct()
    return {
        "api_ms": round(state._last_api_ms, 1),
        "api_avg_ms": round(_compute_api_avg(), 1),
        "api_peak_ms": round(state.peak_api_ms, 1),
        "api_p50_ms": round(_compute_api_p50(), 1),
        "api_p99_ms": round(_compute_api_p99(), 1),
        "on_target_pct": round(ot, 1) if ot is not None else None,
        "cycle_ms": round(state._cycle_ms, 1),
        "overhead_ms": round(state._cycle_overhead_ms, 1),
        "cycle_p50_ms": round(_compute_cycle_p50(), 1),
        "cycle_p99_ms": round(_compute_cycle_p99(), 1),
        "cycle_mean_ms": round(_compute_cycle_mean(), 1),
        "cycle_sample_count": len(state._cycle_samples),
        "bets_per_second_recent": round(_compute_recent_bps(), 2),
        "efficiency_pct": round(_compute_efficiency_pct(), 1),
        "theoretical_max_bps": round(_compute_theoretical_max_bps(), 2),
        "db_write_mode": state.db_write_mode,
        "db_writer_stats": dict(_bet_writer_stats),
        "db_writer_queue": _bet_write_queue.qsize(),
    }


# ══════════════════════════════════════════════════════════
#  RISKY CONFIG  (v1.9.0: WolfBet v2.22.1 / v2.32.1)
# ══════════════════════════════════════════════════════════
# Strategy keys match WolfBet: 2 Martingale, 3 Anti-Martingale, 6 WolfRider,
# 7 Delay Martingale, 8 Rule-Based. No remap.
def _check_risky_config() -> list:
    """Heads-up strings for configs known to drain balance fast. Never blocks."""
    warnings = []
    sk = state.strategy_key
    loss_mult = float(state.loss_mult or 0)
    mult = float(state.multiplier or 0)
    bal = float(state.current_balance or state.start_balance or 0)

    if sk == "2" and loss_mult >= 2.5:
        warnings.append(
            f"Aggressive Martingale (loss_mult={loss_mult}): a 5-loss streak needs "
            f"~{loss_mult**5:.0f}× base_bet in reserve."
        )
    if sk in ("2", "7") and state.max_loss is None:
        warnings.append(
            "No `max_loss` set: Martingale-style strategies can drain balance "
            "on a bad streak. Consider `maxloss <amount>` ([T]weak or --config-set) "
            "to establish a floor."
        )
    # v1.10.0 (WolfBet v2.35.0): with a lane budget, a lane may only risk its share.
    split = split_budget_on(state.split_lanes, state.lane_split)
    bank = bal / state.split_lanes if split else bal
    depth = martingale_chain_depth(bank, float(state.base_bet or 0), loss_mult)
    if sk in ("2", "7") and state.streak_reset_losses and state.max_loss is None and depth:
        warnings.append(
            f"Streak reset with no `max_loss`: {'lane share' if split else 'balance'} "
            f"covers a {depth}-loss chain. "
            f"Loss {depth + 1} in a row ends the session with insufficient balance."
        )
    if sk == "3" and state.max_profit is None:
        warnings.append(
            "Anti-Martingale grows bets on wins with no lock-in. "
            "Consider `maxprofit <amount>` to bank a target."
        )
    if bal > 0 and state.base_bet > 0.01 * bal:
        pct = state.base_bet / bal * 100
        warnings.append(
            f"Base bet is {pct:.1f}% of current balance ({state.base_bet:.8f} of "
            f"{bal:.8f}): small bankrolls drain in ~7 losses at this size."
        )
    if mult > 10:
        warnings.append(
            f"Multiplier {mult}x → win chance ≈ {99.0 / mult:.1f}%. "
            "Most sessions at this multiplier end in the red."
        )
    if state.recurring and state.max_profit is None and state.max_bets is None:
        rd = float(state.recurring_delay or 0)
        gap = f"delay {rd:.0f}s between cycles" if rd > 0 else "back-to-back (no delay)"
        warnings.append(
            "Recurring restart is on with no max_profit and no max_bets: "
            f"sessions could restart indefinitely ({gap}). "
            "Consider setting at least one cap."
        )
    if sk == "8" and state.max_bets is None:
        warnings.append(
            "Custom rules (Strategy 8) with no `max_bets` cap can loop. "
            "Consider setting `max_bets` for safety."
        )
    if state.basebet_pct >= 0.05:
        warnings.append(
            f"basebet_pct = {state.basebet_pct*100:.1f}% of balance: "
            "the base bet grows quickly on winning streaks."
        )
    if state.proxy and state.proxy.startswith("http://"):
        warnings.append(
            f"proxy scheme is http:// ({mask_proxy(state.proxy)}): "
            "credentials + traffic travel unencrypted between you and the proxy. "
            "Prefer https:// or socks5:// when possible."
        )
    return warnings


# ══════════════════════════════════════════════════════════
#  RUN-WIDE PROFIT INCREMENT  (v1.12.0, WolfBet v2.37.0)
# ══════════════════════════════════════════════════════════
# Scope "run" measures the profit since the run started: finished sessions
# come from the stats DB, the bumps from a per-lane file, so a restart keeps it.
def _increment_on() -> bool:
    """The increment is active only with both values set and > 0."""
    return increment_on(state.profit_increment, state.profit_threshold)


def _increment_amount(value):
    """A positive increment / threshold, or None for the off values.

    Off is none / off / 0 / 0.0 and any number <= 0. A non-number raises
    ValueError, as the other config values do.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str) and value.strip().lower() in PI_OFF_VALUES:
        return None
    amount = float(value)
    return amount if amount > 0 else None


def _run_path(lane: int = None) -> str:
    return run_path(RUN_PATH, state.lane if lane is None else lane)


def _save_run() -> None:
    if state.run_first_session is None:
        return
    try:
        save_run(_run_path(), {"first_session": state.run_first_session,
                               "started_at": state.run_since,
                               "bumps": state.run_bumps,
                               "base": state.run_base_origin})
    except OSError as e:
        logger.warning("run file save failed: %s", e)


def _run_profit_done_from_db(first_sid: int, exclude_sid=None) -> float:
    """Sum of this lane's session profits since `first_sid`, without `exclude_sid`."""
    try:
        conn = _db_conn()
        try:
            return run_profit_done(conn, first_sid, exclude_sid, state.lane)
        finally:
            conn.close()
    except Exception as e:
        logger.warning("run profit query failed: %s", e)
        return 0.0


def _db_max_session_id() -> int:
    try:
        conn = _db_conn()
        try:
            return db_max_session_id(conn)
        finally:
            conn.close()
    except Exception as e:
        logger.warning("session id query failed: %s", e)
        return 0


def run_profit_total() -> float:
    return state.run_profit_done + state.profit


def _check_profit_increment() -> None:
    """Bump base_bet when profit reaches the next milestone. Caller holds state.lock.

    Scope "run" measures the run total and persists each bump in the run file;
    scope "session" keeps the per-cycle behaviour. No auto-bet to restart: the
    bumped base applies to the next bet.
    """
    if not _increment_on():
        return
    run = state.profit_increment_scope == "run"
    bumped, base_bet, next_ms, bumps = check_profit_increment(
        run_profit_total() if run else state.profit,
        state.next_profit_milestone, state.profit_threshold,
        state.profit_increment, state.base_bet, state.run_bumps)
    if not bumped:
        return
    state.base_bet, state.next_profit_milestone = base_bet, next_ms
    if run:
        state.run_bumps = bumps
        _save_run()
    logger.info("%s: base_bet → %.8f (next milestone at %.8f profit)",
                "RUN PROFIT INCREMENT" if run else "PROFIT INCREMENT",
                state.base_bet, state.next_profit_milestone)


def _init_run() -> None:
    """Restore (or prepare) the run before the first session starts. Scope run only.

    An existing run file restores the bumps on top of the loaded base bet (never
    below the learned casino minimum) and the profit of the run's finished
    sessions. A file pointing past the DB's last session starts a new run.
    """
    state.run_first_session = None
    state.run_since = None
    state.run_bumps = 0
    state.run_profit_done = 0.0
    state.run_base_origin = None
    if state.profit_increment_scope != "run" or not _increment_on():
        # Off (none / 0) or per-session scope: no run in the background, and a
        # leftover run never comes back when the increment is re-enabled.
        _end_run("increment off" if state.profit_increment_scope == "run" else "scope session")
        return
    run = load_run(_run_path())
    if run and run_is_stale(run, _db_max_session_id()):
        logger.warning("RUN file points past the stats DB (reset?); starting a new run")
        run = None
    if run:
        state.run_first_session = run["first_session"]
        state.run_since = run["started_at"]
        state.run_bumps = bumps_for_base(run["bumps"], run["base"], state.base_bet)
        dropped = state.run_bumps != run["bumps"]
        if dropped:
            logger.warning("RUN base changed (%.8f -> %.8f); dropping %d bump(s), re-anchoring",
                           run["base"], state.base_bet, run["bumps"])
        state.run_base_origin = state.base_bet
        state.run_profit_done = _run_profit_done_from_db(run["first_session"])
        if state.run_bumps:
            state.base_bet = max(state.min_bet,
                                 resume_base_bet(state.base_bet, state.run_bumps,
                                                 state.profit_increment))
            state.current_bet = state.base_bet
        if run["base"] is None or dropped:
            _save_run()
    if state.profit_threshold:
        state.next_profit_milestone = (
            rebaseline(state.run_profit_done, state.profit_threshold) if run and dropped
            else next_milestone(state.run_bumps, state.profit_threshold))
    logger.warning("RUN %s  since #%s  bumps=%d  run profit=%+.8f  base_bet=%.8f",
                   "resumed" if run else "new", state.run_first_session or "next",
                   state.run_bumps, state.run_profit_done, state.base_bet)


def _end_run(reason: str) -> None:
    """Drop this lane's run: file removed, run counters cleared."""
    had = state.run_first_session is not None
    if os.path.exists(_run_path()):
        try:
            os.remove(_run_path())
            had = True
        except OSError as e:
            logger.warning("run file remove failed: %s", e)
    state.run_first_session = None
    state.run_since = None
    state.run_bumps = 0
    state.run_profit_done = 0.0
    state.run_base_origin = None
    if had:
        logger.warning("RUN ended (%s); the next run starts fresh", reason)


def _attach_run(session_id: int) -> None:
    """A new run begins at the first session this bot starts."""
    if (state.profit_increment_scope == "run" and _increment_on()
            and state.run_first_session is None):
        state.run_first_session = session_id
        state.run_since = datetime.now().isoformat()
        state.run_base_origin = state.base_bet
        _save_run()


def _rebase_run_for_base_change(new_base: float) -> None:
    """Make an operator-set base the one the bot bets for the rest of the run.

    Bumps earned on the previous base are dropped and the milestone re-anchors
    above the run's current profit, so the next bump needs fresh profit. No
    lock: this runs in the SIGHUP handler, which the main thread may hold.
    """
    state.base_bet = state.current_bet = new_base
    if state.profit_increment_scope == "run" and state.run_first_session is not None:
        state.run_bumps = 0
        state.run_base_origin = new_base
        state.next_profit_milestone = rebaseline(run_profit_total(), state.profit_threshold)
        _save_run()


def cmd_run_reset(lane: int = None) -> int:
    """Delete the run file(s): the next start begins a new run. Returns the count removed."""
    n = 0
    for k in ([lane] if lane else lane_file_ids(RUN_PATH)):
        try:
            os.remove(_run_path(k))
            n += 1
        except OSError:
            continue
    console.print(f"[green]Run reset[/]: {n} run file(s) removed. "
                  "The next start begins a new run total.")
    return n


# ══════════════════════════════════════════════════════════
#  RUNTIME TWEAK  (v1.9.0: WolfBet v2.19.0; mirrors tg /tweak)
# ══════════════════════════════════════════════════════════
_TWEAK_ALIAS = {
    "delay":       "bet_delay",
    "sdloss":      "streak_delay_loss",
    "sdwin":       "streak_delay_win",
    "sdbets":      "streak_delay_bets",
    "sbloss":      "streakbet_loss",
    "bbpct":       "basebet_pct",
    "maxprofit":   "max_profit",
    "maxloss":     "max_loss",
    "maxbets":     "max_bets",
    "maxwins":     "max_wins",
    "minbalance":  "stop_on_balance",
    "msbets":      "milestone_bets",
    "mswins":      "milestone_wins",
    "mslosses":    "milestone_losses",
    "msprofit":    "milestone_profit",
    "pi":          "profit_increment",
    "pt":          "profit_threshold",
    "piscope":     "profit_increment_scope",
    "pscope":      "profit_increment_scope",
    "basebet":     "base_bet",
    "mult":        "multiplier",
    "lossmult":    "loss_mult",
    "winmult":     "win_mult",
    "recdelay":    "recurring_delay",
    "recurringdelay": "recurring_delay",
    "srloss":      "streak_reset_losses",
    "srdelay":     "streak_reset_delay",
    "purgedays":   "purge_days",
    "dbmode":      "db_write_mode",
    "dbwritemode": "db_write_mode",
}
_TWEAK_PARAMS = {
    "bet_delay", "basebet_pct",
    "streak_delay_loss", "streak_delay_win", "streak_delay_bets", "streakbet_loss",
    "max_profit", "max_loss", "max_bets", "max_wins", "stop_on_balance",
    "milestone_bets", "milestone_wins", "milestone_losses", "milestone_profit",
    "profit_increment", "profit_threshold", "profit_increment_scope",
    "recurring", "recurring_delay",
    "streak_reset_losses", "streak_reset_delay",
    "base_bet", "multiplier", "loss_mult", "win_mult",
    "proxy", "purge_days", "db_write_mode",
    "events_enabled", "events_url",
    "currency", "key_ref", "proxy_ref",
    "rule", "strategy_key", "delay_martin_threshold", "custom_rules_text",
    *_SESSION_RULE_KEYS,
}
_TWEAK_OFF_VALUES = (None, "", "off", "none", "0", "disable", "false", "no", "n")


_URL_SCHEMES_PROXY = ("http", "https", "socks5")
RULES_MAX_CHARS = 4000
DICE_RULES = ("over", "under")
_CONFIG_VALUE_RULES = {
    "bet_delay":              {"type": "number"},
    "basebet_pct":            {"type": "number", "off_allowed": True},
    "streak_delay_loss":      {"type": "string", "format": "N:X", "off_allowed": True},
    "streak_delay_win":       {"type": "string", "format": "N:X", "off_allowed": True},
    "streak_delay_bets":      {"type": "string", "format": "N:X", "off_allowed": True},
    "streakbet_loss":         {"type": "string", "format": "N:X", "off_allowed": True},
    "max_profit":             {"type": "number", "off_allowed": True},
    "max_loss":               {"type": "number", "off_allowed": True},
    "max_bets":               {"type": "integer", "off_allowed": True},
    "max_wins":               {"type": "integer", "off_allowed": True},
    "stop_on_balance":        {"type": "number", "off_allowed": True},
    "milestone_bets":         {"type": "integer", "off_allowed": True},
    "milestone_wins":         {"type": "integer", "off_allowed": True},
    "milestone_losses":       {"type": "integer", "off_allowed": True},
    "milestone_profit":       {"type": "number", "off_allowed": True},
    "profit_increment":       {"type": "number", "off_allowed": True},
    "profit_threshold":       {"type": "number", "off_allowed": True},
    "profit_increment_scope": {"type": "string", "choices": tuple(PROFIT_INCREMENT_SCOPES)},
    "recurring":              {"type": "boolean"},
    "recurring_delay":        {"type": "number", "min": 0, "max": RECURRING_DELAY_MAX,
                               "clamps": True, "off_allowed": True},
    "streak_reset_losses":    {"type": "integer", "min": 1, "off_allowed": True},
    "streak_reset_delay":     {"type": "number", "min": 0, "max": RECURRING_DELAY_MAX,
                               "clamps": True, "off_allowed": True},
    # base_bet > 0 and multiplier > 1 are exclusive bounds, so they carry no min.
    "base_bet":               {"type": "number"},
    "multiplier":             {"type": "number"},
    "loss_mult":              {"type": "number"},
    "win_mult":               {"type": "number"},
    "proxy":                  {"type": "string", "format": "url", "schemes": _URL_SCHEMES_PROXY,
                               "off_allowed": True},
    "purge_days":             {"type": "integer", "min": 1, "max": 30, "clamps": True,
                               "off_allowed": True},
    "db_write_mode":          {"type": "string", "choices": ("async", "sync")},
    "events_enabled":         {"type": "boolean"},
    "events_url":             {"type": "string", "format": "url", "schemes": EVENTS_URL_SCHEMES,
                               "off_allowed": True},
    "currency":               {"type": "string", "choices": tuple(CURRENCIES)},
    "key_ref":                {"type": "string", "format": "vault_id"},
    "proxy_ref":              {"type": "string", "format": "vault_id", "off_allowed": True},
    "rule":                   {"type": "string", "choices": DICE_RULES},
    "strategy_key":           {"type": "string", "choices": tuple(sorted(STRATEGIES, key=int))},
    "delay_martin_threshold": {"type": "integer", "min": 1},
    "custom_rules_text":      {"type": "string", "format": "rules", "max_length": RULES_MAX_CHARS,
                               "off_allowed": True},
    "hard_cap":                {"type": "boolean"},
    "restart_after_loss":      {"type": "boolean"},
    "balance_goal":            {"type": "number", "min": 0.0, "off_allowed": True},
    "hybrid_recover_at":       {"type": "number", "min": 0.0, "off_allowed": True},
    "hybrid_press_at":         {"type": "number", "min": 0.0, "off_allowed": True},
    "hybrid_press_floor":      {"type": "number", "min": 0.0, "off_allowed": True},
    "hybrid_recover_bet":      {"type": "number", "min": 1.0},
    "hybrid_press_bet":        {"type": "number", "min": 1.0},
    "hybrid_recover_strategy": {"type": "string", "choices": PHASE_KEYS.allowed},
    "hybrid_press_strategy":   {"type": "string", "choices": PHASE_KEYS.allowed},
}


def _rule_bounds(key: str) -> tuple:
    """(min, max) of a clamped config key, as _apply_mutation clamps it."""
    rule = _CONFIG_VALUE_RULES[key]
    return rule["min"], rule["max"]


def _apply_mutation(changes: dict) -> list:
    """Apply {param: value} to state; return status lines. Raises ValueError on bad input.

    No auto-bet UUID to clear (DuckDice has no server-side auto-bet): every
    change applies to the next bet.
    """
    msgs = []

    def _is_off(v):
        return v is None or (isinstance(v, str) and v.strip().lower() in _TWEAK_OFF_VALUES)

    def _clamped(name: str, raw: float, lo: float, hi: float) -> float:
        val, msg = clamp(name, raw, lo, hi)
        if msg:
            msgs.append(msg)
        return val

    def _num(name, v, cast=float):
        number = finite_float(name, v)
        return int(number) if cast is int else number

    if "bet_delay" in changes:
        v = changes["bet_delay"]
        state.bet_delay = 0.0 if _is_off(v) else max(0.0, _num("bet_delay", v))
        msgs.append(f"Delay: {state.bet_delay:.3f}s")

    if "basebet_pct" in changes:
        v = changes["basebet_pct"]
        state.basebet_pct = 0.0 if _is_off(v) else _num("basebet_pct", v)
        if state.basebet_pct > 0 and state.current_balance > 0:
            _apply_basebet_pct()
            msgs.append(f"Basebet pct: {state.basebet_pct*100:.4f}% → base={state.base_bet:.8f}")
        else:
            msgs.append("Basebet pct: off" if state.basebet_pct <= 0
                        else f"Basebet pct: {state.basebet_pct*100:.4f}%")

    for attr, label in [("streak_delay_loss", "Streak delay loss"),
                        ("streak_delay_win",  "Streak delay win"),
                        ("streak_delay_bets", "Streak delay bets"),
                        ("streakbet_loss",    "Streakbet loss")]:
        if attr in changes:
            v = changes[attr]
            setattr(state, attr, parse_streak_delay(None if _is_off(v) else v))
            tup = getattr(state, attr)
            msgs.append(f"{label}: every {tup[0]} → {tup[1]:.3f}" if tup[0] > 0 else f"{label}: off")

    for attr, label, cast in [("max_profit",      "Max profit",  float),
                              ("max_loss",        "Max loss",    float),
                              ("max_bets",        "Max bets",    int),
                              ("max_wins",        "Max wins",    int),
                              ("stop_on_balance", "Min balance", float)]:
        if attr in changes:
            v = changes[attr]
            if _is_off(v):
                setattr(state, attr, None)
                msgs.append(f"{label}: off")
            else:
                setattr(state, attr, _num(attr, v, cast))
                msgs.append(f"{label}: {getattr(state, attr)}")

    for attr, label in [("milestone_bets",   "Milestone bets"),
                        ("milestone_wins",   "Milestone wins"),
                        ("milestone_losses", "Milestone losses")]:
        if attr in changes:
            v = changes[attr]
            setattr(state, attr, 0 if _is_off(v) else _num(attr, v, int))
            msgs.append(f"{label}: {getattr(state, attr) or 'off'}")
    if "milestone_profit" in changes:
        v = changes["milestone_profit"]
        state.milestone_profit = 0.0 if _is_off(v) else _num("milestone_profit", v)
        msgs.append(f"Milestone profit: {state.milestone_profit:.8f}"
                    if state.milestone_profit else "Milestone profit: off")

    if "profit_increment" in changes:
        state.profit_increment = _increment_amount(changes["profit_increment"])
        msgs.append(f"Profit increment: {state.profit_increment:.8f}"
                    if state.profit_increment else "Profit increment: off")
    if "profit_threshold" in changes:
        state.profit_threshold = _increment_amount(changes["profit_threshold"])
        if state.profit_threshold:
            # Run scope counts the bumps already made into the next milestone.
            _done = state.run_bumps if state.profit_increment_scope == "run" else 0
            state.next_profit_milestone = (_done + 1) * state.profit_threshold
        msgs.append(f"Profit threshold: {state.profit_threshold:.8f}"
                    if state.profit_threshold else "Profit threshold: off")
    if "profit_increment_scope" in changes:
        try:
            state.profit_increment_scope = parse_scope(changes["profit_increment_scope"])
        except ValueError as e:
            raise ValueError(str(e))
        msgs.append(f"Profit increment scope: {state.profit_increment_scope} (restart to apply)")
    # v1.12.0 (WolfBet v2.37.0): increment off ends the run; on with no run
    # starts one at the current session.
    if state.profit_increment_scope == "run" and (
            "profit_increment" in changes or "profit_threshold" in changes):
        if not _increment_on():
            _end_run("increment off")
        elif state.run_first_session is None and state.session_id:
            _attach_run(state.session_id)
            state.next_profit_milestone = state.profit_threshold

    if "recurring" in changes:
        state.recurring = str(changes["recurring"]).strip().lower() in ("on", "true", "yes", "y", "1")
        msgs.append(f"Recurring: {'on' if state.recurring else 'off'}")

    for attr, label in [("recurring_delay", "Recurring delay"),
                        ("streak_reset_delay", "Streak reset delay")]:
        if attr in changes:
            v = changes[attr]
            if _is_off(v):
                setattr(state, attr, 0.0)
            else:
                try:
                    raw = float(v)
                except (TypeError, ValueError):
                    raise ValueError(f"{attr} must be a number 0-{RECURRING_DELAY_MAX}, got {v!r}")
                setattr(state, attr, _clamped(attr, raw, *_rule_bounds(attr)))
            val = getattr(state, attr)
            msgs.append(f"{label}: {val:.0f}s" if val > 0 else f"{label}: off")

    if "streak_reset_losses" in changes:
        v = changes["streak_reset_losses"]
        if _is_off(v):
            state.streak_reset_losses = 0
        else:
            try:
                n = int(v)
            except (TypeError, ValueError):
                raise ValueError(f"streak_reset_losses must be an integer >= 1, got {v!r}")
            if n < 1:
                raise ValueError(f"streak_reset_losses must be an integer >= 1, got {v!r}")
            state.streak_reset_losses = n
        msgs.append(f"Streak reset: after {state.streak_reset_losses} losses"
                    if state.streak_reset_losses else "Streak reset: off")

    if "proxy" in changes:
        try:
            state.proxy = validate_proxy(changes["proxy"])
        except ValueError as e:
            raise ValueError(f"proxy: {e}")
        _apply_proxy_to_session()
        msgs.append(f"Proxy: {mask_proxy(state.proxy)}")

    if "currency" in changes:
        cur = str(changes["currency"] or "").strip().lower()
        if cur not in CURRENCIES:
            raise ValueError(f"currency must be one of {', '.join(CURRENCIES)}, got {changes['currency']!r}")
        state.currency = cur
        msgs.append(f"Currency: {cur.upper()} (restart to apply)")

    # Lane accounts: a vault key and a vault proxy, by id; each must exist and be of its kind.
    for ref_key, kind in (("key_ref", "key"), ("proxy_ref", "proxy")):
        if ref_key not in changes:
            continue
        ref = str(changes[ref_key] or "").strip().lower()
        if ref_key == "proxy_ref" and _is_off(ref):
            state.proxy_ref = None
            msgs.append("Proxy from the vault: off (restart to apply)")
            continue
        info = vault_info(VAULT_SERVICE, ref, log=logger)
        if info is None or info.kind != kind:
            raise ValueError(f"no {kind} named {ref} in the vault")
        setattr(state, ref_key, ref)
        msgs.append(f"{'Key' if kind == 'key' else 'Proxy'}: {ref} (restart to apply)")

    if "purge_days" in changes:
        v = changes["purge_days"]
        if isinstance(v, str) and v.strip().lower() in ("off", "none", "false", "disable", "no"):
            state.purge_days = 3
        else:
            try:
                raw = float(v)
            except (TypeError, ValueError):
                raise ValueError(f"purge_days must be an integer 1-30, got {v!r}")
            state.purge_days = int(_clamped("purge_days", raw, *_rule_bounds("purge_days")))
        msgs.append(f"Purge days: {state.purge_days}")

    if "db_write_mode" in changes:
        v = str(changes["db_write_mode"]).strip().lower()
        if v not in ("async", "sync"):
            raise ValueError(f"db_write_mode must be 'async' or 'sync', got {v!r}")
        state.db_write_mode = v
        msgs.append(f"DB write mode: {state.db_write_mode}")

    if "events_enabled" in changes:
        v = str(changes["events_enabled"]).strip().lower()
        if v in ("on", "true", "yes", "y", "1"):
            state.events_enabled = True
        elif v in ("off", "false", "no", "n", "0"):
            state.events_enabled = False
        else:
            raise ValueError(f"events_enabled must be on or off, got {v!r}")
        msgs.append(f"Events: {'on' if state.events_enabled else 'off'}")

    if "events_url" in changes:
        v = changes["events_url"]
        state.events_url = None if _is_off(v) else validate_events_url(str(v).strip())
        msgs.append(f"Events URL: {_redact_url(state.events_url)}")

    # Strategy config: applies to the next bet (no server-side auto-bet to restart).
    if "base_bet" in changes:
        bet = _num("base_bet", changes["base_bet"])
        if bet <= 0:
            raise ValueError(f"base_bet must be > 0, got {bet!r}")
        if state.min_bet and bet < state.min_bet:
            msgs.append(f"base_bet {bet:.8f} below the casino minimum; using {state.min_bet:.8f}")
            bet = state.min_bet
        with state.lock:
            state.base_bet = bet
            state.current_bet = bet
        msgs.append(f"Base bet: {state.base_bet:.8f}")
    if "multiplier" in changes:
        m = _num("multiplier", changes["multiplier"])
        if m <= 1.0:
            raise ValueError(f"multiplier must be greater than 1, got {m!r}")
        state.multiplier = m
        state.bet_value = round(99.0 / m, 2)   # DuckDice bets by chance (as the wizard)
        msgs.append(f"Multiplier: {state.multiplier:.4f}x (win chance {state.bet_value:.2f}%)")
    if "loss_mult" in changes:
        state.loss_mult = _num("loss_mult", changes["loss_mult"])
        msgs.append(f"Loss mult: {state.loss_mult:.2f}")
    if "win_mult" in changes:
        state.win_mult = _num("win_mult", changes["win_mult"])
        msgs.append(f"Win mult: {state.win_mult:.2f}")

    if "rule" in changes:
        rule = str(changes["rule"]).strip().lower()
        if rule not in DICE_RULES:
            raise ValueError(f"rule must be over or under, got {changes['rule']!r}")
        state.rule = rule
        msgs.append(f"Dice direction: {rule} (restart to apply)")
    if "strategy_key" in changes:
        key = str(changes["strategy_key"]).strip()
        if key not in STRATEGIES:
            raise ValueError(f"strategy_key must be one of {', '.join(sorted(STRATEGIES, key=int))}, "
                             f"got {changes['strategy_key']!r}")
        state.strategy_key = key
        state.strategy = STRATEGIES[key][0]
        msgs.append(f"Strategy: {state.strategy} (restart to apply)")
    if "delay_martin_threshold" in changes:
        threshold = _num("Delay Martingale threshold", changes["delay_martin_threshold"], int)
        if threshold < 1:
            raise ValueError("Delay Martingale threshold must be at least 1")
        state.delay_martin_threshold = threshold
        msgs.append(f"Delay Martingale threshold: {threshold} (restart to apply)")
    if "custom_rules_text" in changes:
        raw = changes["custom_rules_text"]
        text = "" if _is_off(raw) else str(raw).strip()
        if len(text) > RULES_MAX_CHARS:
            raise ValueError(f"Custom rules must be at most {RULES_MAX_CHARS} characters")
        try:
            rules = _load_rules_from_text(text)
        except (AttributeError, TypeError, ValueError):
            rules = []
        if text and not rules:
            raise ValueError("Custom rules: no valid rule found")
        state.custom_rules_text, state.custom_rules = text, rules
        msgs.append(f"Custom rules: {len(rules)} rule(s)")

    for attr in ("hard_cap", "restart_after_loss"):
        if attr in changes:
            setattr(state, attr, parse_flag(attr, changes[attr]))
            msgs.append(f"{attr}: {'on' if getattr(state, attr) else 'off'}")
    for attr in ("balance_goal", "hybrid_recover_at", "hybrid_press_at"):
        if attr in changes:
            amount = parse_amount(attr, changes[attr])
            setattr(state, attr, amount)
            msgs.append(f"{attr}: {amount:.8f}" if amount else f"{attr}: off")
    if "hybrid_press_floor" in changes:
        state.hybrid_press_floor = parse_amount("hybrid_press_floor", changes["hybrid_press_floor"]) or 0.0
        msgs.append(f"hybrid_press_floor: {state.hybrid_press_floor:.8f}")
    for attr in ("hybrid_recover_bet", "hybrid_press_bet"):
        if attr in changes:
            setattr(state, attr, parse_multiple(attr, changes[attr]))
            msgs.append(f"{attr}: {getattr(state, attr):g}x base_bet")
    for attr in ("hybrid_recover_strategy", "hybrid_press_strategy"):
        if attr in changes:
            setattr(state, attr, parse_strategy_key(attr, changes[attr], PHASE_KEYS))
            msgs.append(f"{attr}: {STRATEGIES[getattr(state, attr)][0]}")

    msgs.extend(f"⚠ {problem}" for problem in _session_rule_errors())
    return msgs

# ══════════════════════════════════════════════════════════
#  API HELPERS
# ══════════════════════════════════════════════════════════
# v1.9.0: every API call goes through one session so the proxy (WolfBet
# v2.26.0) and connection pooling apply to bets, balance reads and --benchmark.
_http_session = LazyGlobal(globals(), "_http_session", lambda: _new_http_session())


def _apply_proxy_to_session(session=None) -> None:
    """Route the HTTP session through state.proxy ({} = direct).

    A session not built yet is skipped: it applies the proxy itself when first used.
    """
    if session is None:
        if isinstance(_http_session, LazyGlobal):
            return
        session = _http_session
    st = globals().get("state")
    p = getattr(st, "proxy", None)
    session.proxies = {"http": p, "https": p} if p else {}


def _new_http_session():
    session = requests.Session()
    _apply_proxy_to_session(session)
    return session


def _api_url(endpoint: str) -> str:
    """Build DuckDice API URL with api_key query parameter."""
    return f"{API_BASE}{endpoint}?api_key={state.api_key}"

def _headers() -> dict:
    return {
        "Content-Type":     "application/json",
        "User-Agent":       "DuckDiceBot/1.0.0",
    }

def _stats_url() -> str:
    """Read-only `/bot/stats/{SYMBOL}` URL: balance read, rate-limit probe and --benchmark."""
    return _api_url(f"/bot/stats/{state.currency.upper()}")


def api_get_balances():
    """Fetch balances from DuckDice bot stats endpoint.

    Returns list of dicts with currency, amount, and optional faucet_amount.
    """
    r = _http_session.get(_stats_url(), headers=_headers(), timeout=12)
    r.raise_for_status()
    data = r.json()
    balances_data = data.get("balances", {})
    main_bal = float(balances_data.get("main", 0))
    faucet_bal = float(balances_data.get("faucet", 0))
    return [
        {"currency": state.currency, "amount": main_bal, "faucet_amount": faucet_bal},
    ]

def api_get_user_info():
    """Fetch full user info including all balances."""
    r = _http_session.get(_api_url("/bot/user-info"), headers=_headers(), timeout=12)
    r.raise_for_status()
    return r.json()

# A bet DuckDice answers but refuses (amount, game rules) is refused again on every retry;
# after this many in a row the lane stops and shows why instead of retrying forever.
REFUSED_STOP = 5


def _refuse(amount: float, message: str) -> None:
    """Record a bet DuckDice refused, naming the amount sent. Caller holds state.lock."""
    state.last_error = (f"DuckDice refused the bet ({amount:.8f} {state.currency.upper()}): "
                        f"{str(message).strip().rstrip('.')[:120]}")
    state.refused_run += 1


def _error_message(r) -> str:
    """The message in an error reply's JSON body, else its text."""
    try:
        body = r.json()
    except ValueError:
        return (r.text or "")[:120]
    if isinstance(body, dict):
        value = body.get("error") or body.get("message")
        if isinstance(value, dict):
            value = value.get("message")
        if value:
            return str(value)
    return str(body)[:120]


def _refused_out() -> bool:
    """True when the run of refusals says to stop the lane."""
    return state.refused_run >= REFUSED_STOP


def api_place_bet(amount: float) -> dict | None:
    payload = {
        "symbol":  state.currency.upper(),
        "chance":  str(state.bet_value),
        "isHigh":  state.rule == "over",
        "amount":  str(amount),
        "faucet":  state.faucet,
    }
    logger.debug("BET payload=%s", json.dumps(payload))  # only visible with --verbose
    try:
        t0 = time.time()
        r = _http_session.post(_api_url("/dice/play"), headers=_headers(),
                               json=payload, timeout=15)
        _record_api_ms((time.time() - t0) * 1000)

        if r.status_code == 200:
            data = r.json()
            if "error" in data:
                err_msg = data["error"] if isinstance(data["error"], str) else data["error"].get("message", "")
                err_lower = err_msg.lower()
                if "insufficient" in err_lower:
                    logger.warning("INSUFFICIENT BALANCE")
                    with state.lock:
                        state.last_error = "Insufficient balance"
                        state._insufficient_balance = True
                    return None
                logger.error("Bet refused (%.8f %s): %s", amount, state.currency,
                             _redact(str(err_msg)[:200]))
                with state.lock:
                    _refuse(amount, _redact(str(err_msg)))
                return None
            bet = data.get("bet", {})
            user = data.get("user", {})

            # Map DuckDice response to internal format
            won = bet.get("result", False)
            bet_profit = float(bet.get("profit", 0))
            if not won:
                bet_profit = -float(bet.get("betAmount", amount))

            logger.debug("BET OK  hash=%s result=%s profit=%s",
                         bet.get("hash"), won, bet_profit)
            return {
                "bet": {
                    "id": bet.get("hash", ""),
                    "state": "win" if won else "loss",
                    "amount": float(bet.get("betAmount", amount)),
                    "profit": bet_profit,
                    "result_value": float(bet.get("number", 0)),
                    "bet_value": float(bet.get("chance", state.bet_value)),
                    "multiplier": float(bet.get("payout", state.multiplier)),
                },
                "userBalance": {
                    "amount": float(user.get("balance", state.current_balance)),
                },
            }
        elif r.status_code == 422:
            # Validation error: parse minimum bet or stop
            try:
                err_data = r.json()
                err_msg = err_data.get("error", "")
                params = err_data.get("params", {})
                min_amount = params.get("amount")
                if min_amount and "minimum bet" in err_msg.lower():
                    with state.lock:
                        base_before = state.base_bet
                        balance_now = state.current_balance
                    min_bet = _bounded_min_bet(min_amount, base_before, balance_now)
                    if min_bet is None:
                        logger.error("422 minimum bet %r is out of range; stopping", min_amount)
                        with state.lock:
                            state.running = False
                            state.last_error = "Server minimum bet is out of range"
                            state.stop_reason = "API minimum bet rejected as out of range"
                        return None
                    logger.warning("MIN BET %.8f - adjusting base_bet and current_bet", min_bet)
                    with state.lock:
                        state.min_bet = min_bet   # floor for basebet_pct, kept across cycles
                        state.base_bet = min_bet
                        state.current_bet = min_bet
                        state.last_error = f"Min bet adjusted to {min_bet}"
                        state.status = f"Min bet adjusted to {min_bet:.8f}"
                    return None
            except (ValueError, KeyError):
                pass
            body = r.text[:500]
            logger.error("HTTP 422  response=%s  payload=%s", body, json.dumps(payload))
            with state.lock:
                state.last_error = f"Validation error: {r.text[:120]}"
                state.running = False
                state.stop_reason = f"API validation error: {r.text[:120]}"
        elif r.status_code == 429:
            logger.warning("RATE LIMIT 429: starting exponential backoff")
            with state.lock:
                state.rate_wait    = True
                state.rate_backoff = 2.0
                state.last_error   = "Rate limit 429: backing off..."
        else:
            body = r.text[:500]
            logger.error("HTTP %d  response=%s  payload=%s",
                         r.status_code, body, json.dumps(payload))
            with state.lock:
                if r.status_code == 400:
                    _refuse(amount, _redact(_error_message(r)))
                else:
                    state.last_error = _redact(f"HTTP {r.status_code}: {r.text[:120]}")
    except requests.exceptions.Timeout:
        logger.warning("REQUEST TIMEOUT on bet #%d", state.total_bets + 1)
        with state.lock:
            state.last_error = "Request timeout: retrying..."
    except Exception as e:
        err_str = str(e).lower()
        if "insufficient" in err_str:
            logger.warning("INSUFFICIENT BALANCE")
            with state.lock:
                state.last_error = "Insufficient balance"
                state._insufficient_balance = True
        else:
            # v1.9.0: the message can quote the request URL, which holds the key.
            logger.exception("UNEXPECTED ERROR placing bet: %s", _redact(e))
            with state.lock:
                state.last_error = _redact(e)[:120]
    return None

# ══════════════════════════════════════════════════════════
#  STRATEGY ENGINE
# ══════════════════════════════════════════════════════════
# ===========================================================
#  SESSION BOX: pre-bet cap, loss restart, balance goal, phases
# ===========================================================
def _hybrid_on() -> bool:
    """True when a phase threshold is set."""
    return state.hybrid_recover_at is not None or state.hybrid_press_at is not None


def _hard_cap_on() -> bool:
    """True when a bet is checked against the loss cap before it is placed. Phases always do."""
    return bool(state.hard_cap) or _hybrid_on()


def _active_strategy_key() -> str:
    """Strategy that sizes the next bet: the current phase's, else the configured one."""
    if _hybrid_on():
        if state.hybrid_phase == PHASE_RECOVER:
            return str(state.hybrid_recover_strategy)
        if state.hybrid_phase == PHASE_PRESS:
            return str(state.hybrid_press_strategy)
    return state.strategy_key


def _active_base_bet() -> float:
    """First bet of the current phase: base_bet times the phase's multiple."""
    if _hybrid_on():
        if state.hybrid_phase == PHASE_RECOVER:
            return state.base_bet * state.hybrid_recover_bet
        if state.hybrid_phase == PHASE_PRESS:
            return state.base_bet * state.hybrid_press_bet
    return state.base_bet


def _strategy_label() -> str:
    """Strategy name for the session row; marks sessions that ran with phases."""
    return f"Hybrid: {state.strategy}" if _hybrid_on() else state.strategy


def _session_rule_errors() -> list:
    """Reasons the configured session rules cannot work (empty when usable or all off)."""
    cfg = {key: getattr(state, key) for key in _SESSION_RULE_KEYS}
    for key in ("base_bet", "loss_mult", "win_mult", "max_profit", "max_loss",
                "stop_on_balance", "recurring"):
        cfg[key] = getattr(state, key)
    return config_errors(cfg, PHASE_KEYS)


def _exit_on_session_rule_errors(exit_code: int = 2) -> None:
    """Refuse to start betting with session rules that cannot work, naming each setting.

    The service start passes exit_code 0. Its unit restarts the bot after a
    failure code, which would retry every few seconds and then start betting by
    itself the moment the config is fixed.
    """
    problems = _session_rule_errors()
    if not problems:
        return
    console.print("[red]Cannot start: fix these settings first.[/]")
    for problem in problems:
        console.print(f"  [yellow]{escape(problem)}[/]")
    logger.error("START REFUSED: %s", "; ".join(problems))
    sys.exit(exit_code)


def _hybrid_step() -> bool:
    """Move to the phase the session profit calls for. Returns True on a switch.

    A switch starts the phase's strategy from its first bet.
    """
    target = PHASE_BASE
    if _hybrid_on():
        target = next_phase(state.hybrid_phase, state.profit, state.hybrid_recover_at,
                            state.hybrid_press_at, state.hybrid_press_floor)
    if target == state.hybrid_phase:
        return False
    previous, previous_name = state.hybrid_phase, STRATEGIES.get(_active_strategy_key(), ("?",))[0]
    with state.lock:
        state.hybrid_phase = target
        state.hybrid_switches += 1
        state.current_bet = _active_base_bet()
        state.dalembert_unit = 0
        state.paroli_count = 0
    logger.warning("PHASE session %s: %s (%s) -> %s (%s) at profit %+.8f, next bet %.8f",
                   state.session_id, previous, previous_name, target,
                   STRATEGIES.get(_active_strategy_key(), ("?",))[0],
                   round(state.profit, 8) or 0.0, state.current_bet)
    return True


def _bet_fit_stop(profit: float, balance: float) -> str:
    """Stop reason when the next bet would pass the loss cap or the balance floor, else ''."""
    bet = round(state.current_bet, 8)
    room = loss_room(profit, state.max_loss)
    if bet > room + HALF_SAT:
        if state.max_loss is None:
            return f"{LOSS_CAP_REASON}: hard_cap needs max_loss"
        return f"{LOSS_CAP_REASON}: next bet {bet:.8f} does not fit (left {room:.8f})"
    if bet > floor_room(balance, state.stop_on_balance) + HALF_SAT:
        return (f"Balance floor: next bet {bet:.8f} does not fit above "
                f"{state.stop_on_balance:.8f}")
    return ""


def _loss_restart_allowed(reason: str) -> bool:
    """True when a session that ended in the red may start a new one.

    Needs restart_after_loss with recurring, the pre-bet cap, max_loss and a
    balance floor, a balance still above that floor, and a session that ended
    at its loss cap. Every other loss stop ends the run.
    """
    if not (state.restart_after_loss and state.recurring and _hard_cap_on()):
        return False
    if state.max_loss is None or state.stop_on_balance is None:
        return False
    if state.current_balance <= state.stop_on_balance:
        return False
    return reason.startswith(("Max loss hit", LOSS_CAP_REASON))


def _restarts_after(reason: str) -> bool:
    """Whether a stopped session starts a new one: the recurring rules, or a capped loss."""
    if should_restart(reason, state.profit, state.recurring, state.streak_reset_losses):
        return True
    return state.profit < 0 and _loss_restart_allowed(reason)


def compute_next_bet(last_result: str) -> float:
    """Compute next bet amount (delegates to core.engine)."""
    nxt, state.dalembert_unit, state.paroli_count = _core_compute_next_bet(
        _active_strategy_key(), _active_base_bet(), state.current_bet,
        state.loss_mult, state.win_mult, last_result,
        state.current_streak, state.delay_martin_threshold,
        state.dalembert_unit, state.paroli_count,
    )
    return nxt

def wolfrider_switch():
    """WolfRider post-bet: switch over/under (delegates to core.engine)."""
    new_rule, new_bv = _core_wolfrider_switch(state.total_bets, state.rule, state.multiplier)
    if new_rule is not None:
        state.rule = new_rule
        state.bet_value = new_bv
        logger.debug("WOLFRIDER SWITCH → %s  bet_value=%s  (bet #%d)", new_rule, new_bv, state.total_bets)

def should_stop() -> tuple:
    p = state.profit
    b = state.current_balance
    if state.balance_goal is not None and b >= state.balance_goal:
        return True, f"{BALANCE_GOAL_REASON}: {b:.8f}"
    if state.max_profit is not None and p >= state.max_profit:
        return True, f"Profit target reached: {p:+.8f}"
    if state.max_loss is not None and p <= -abs(state.max_loss):
        return True, f"Max loss hit: {p:+.8f}"
    if state.max_bets is not None and state.total_bets >= state.max_bets:
        return True, f"Max bets reached: {state.total_bets}"
    if state.max_wins is not None and state.wins >= state.max_wins:
        return True, f"Max wins reached: {state.wins}"
    if state.stop_on_balance is not None and b <= state.stop_on_balance:
        return True, f"Balance floor hit: {b:.8f}"
    # Streak reset: only on the win that broke an N+ loss streak, profit >= 0.
    if streak_reset_triggered(state.current_streak, state.last_broken_loss_streak,
                              state.streak_reset_losses, p):
        return True, streak_reset_stop_reason(state.last_broken_loss_streak)
    # v1.10.0 (WolfBet v2.35.0): split budget: a lane may only risk its share.
    # Not on the restart whitelist, so the lane stops for good.
    over, reason = lane_budget_exceeded(state.current_bet, lane_equity_now())
    if over:
        return True, reason
    if _hard_cap_on():
        reason = _bet_fit_stop(p, b)
        if reason:
            return True, reason
    return False, ""


def lane_equity_now() -> float | None:
    """Money this lane may still risk: share + its result so far. None = no split."""
    return lane_equity(state.lane_share, state.lane_run_profit, state.profit)


def _init_lane_budget() -> None:
    """v1.10.0 (WolfBet v2.35.0): fix this lane's share of the balance at bot start."""
    state.lane_share = lane_share(state.current_balance, state.split_lanes, state.lane_split)
    if state.lane_share is not None:
        logger.warning("LANE %d/%d  share=%.8f of balance %.8f",
                       state.lane, state.split_lanes, state.lane_share,
                       state.current_balance)


def _apply_basebet_pct() -> bool:
    """Recompute base_bet as basebet_pct × balance (never below a known casino
    minimum). Returns True if it changed."""
    if state.basebet_pct <= 0 or state.current_balance <= 0:
        return False
    # v1.10.0 (WolfBet v2.36.0): bet split divides by the lane count.
    # v1.11.0: a split bet that rounds to 0 or is below the learned minimum
    # stays full; an unsplit bet below it is still floored to it.
    new_base, note = split_base_bet(
        round(state.current_balance * state.basebet_pct, 8),
        state.split_lanes, state.lane_split, False, state.min_bet)
    if note:
        logger.warning(note)
    new_base = max(state.min_bet, new_base)
    if new_base <= 0 or abs(new_base - state.base_bet) < 1e-12:
        return False
    with state.lock:
        state.base_bet    = new_base
        state.current_bet = new_base
    logger.info("BASEBET_PCT: base_bet -> %.8f (balance %.8f x %.6f)",
                new_base, state.current_balance, state.basebet_pct)
    return True


def _check_milestone(bet_state: str) -> str | None:
    """Milestone text when a bets / wins / losses / profit threshold is crossed."""
    if state.milestone_bets > 0 and state.total_bets > 0 and state.total_bets % state.milestone_bets == 0:
        return f"{state.total_bets} bets"
    if (state.milestone_wins > 0 and bet_state == "win"
            and state.wins > 0 and state.wins % state.milestone_wins == 0):
        return f"{state.wins} wins"
    if (state.milestone_losses > 0 and bet_state != "win"
            and state.losses > 0 and state.losses % state.milestone_losses == 0):
        return f"{state.losses} losses"
    if state.milestone_profit > 0 and state.profit > 0:
        crossed = int(state.profit / state.milestone_profit) * state.milestone_profit
        if crossed > state._last_profit_milestone:
            state._last_profit_milestone = crossed
            return f"{crossed:.8f} profit"
    return None


def _interruptible_sleep(seconds: float) -> None:
    """Sleep in short steps; return early once the bot is told to stop."""
    remaining = float(seconds)
    while remaining > 0 and state.running:
        step = min(0.5, remaining)
        time.sleep(step)
        remaining -= step


def _reset_session_for_recurring(delay: float) -> None:
    """Pause, then open a new sessions row with fresh counters (config kept).

    The bet-end time is frozen before the pause so uptime and ended_at cover
    betting only. A stop during the pause opens no new row. Faucet mode and a
    base_bet raised by a 422 minimum-bet reply carry into the new cycle.
    """
    bet_end = time.time()
    with state.lock:
        state.session_bet_ended_at     = bet_end
        state.session_pause_started_at = bet_end
        state.session_pause_total      = delay
    if delay > 0:
        state.status = f"Recurring pause {delay:.0f}s before next cycle..."
        logger.info("RECURRING pause %.0fs before next cycle", delay)
        _interruptible_sleep(delay)
    if not state.running:
        return
    with state.lock:
        state.session_bet_ended_at     = None
        state.session_pause_started_at = None
    next_session_id = _db_start_session()
    with state.lock:
        state.session_id = next_session_id
        state.session_start  = time.time()
        state.total_bets     = 0
        state.wins           = 0
        state.losses         = 0
        # v1.10.0 (WolfBet v2.35.0): lane equity carries the lane's result.
        state.lane_run_profit += state.profit
        # v1.12.0 (WolfBet v2.37.0): the finished session's profit joins the run total.
        state.run_profit_done += state.profit
        state.profit         = 0.0
        state.wagered        = 0.0
        state.current_streak = 0
        state.max_win_streak = 0
        state.max_loss_streak = 0
        state.last_broken_loss_streak = 0
        state.highest_bet    = 0.0
        state.highest_win    = 0.0
        state.biggest_loss   = 0.0
        state.recent_bets.clear()
        state.profit_history.clear()
        state.profit_history.append(0.0)
        state.start_balance   = state.current_balance
        state.highest_balance = state.current_balance
        state.lowest_balance  = state.current_balance
        # bumped / min-raised base_bet is kept across cycles; the milestone is re-armed
        state.current_bet    = state.base_bet
        state._last_profit_milestone = 0.0
        # v1.12.0 (WolfBet v2.37.0): run scope keeps its milestone across sessions.
        if state.profit_threshold and state.profit_increment_scope != "run":
            state.next_profit_milestone = state.profit_threshold
        state.dalembert_unit = 0
        state.paroli_count   = 0
        state.hybrid_phase = PHASE_BASE
        state.hybrid_switches = 0
        state.bets_per_second = state.bets_per_minute = 0.0
        state.peak_bps = state.peak_bpm = 0.0
        state.low_bps = state.low_bpm = float("inf")
        state._bets_this_sec = state._bets_this_min = 0
        state._current_sec = state._current_min = 0
        state.consecutive_errors = 0
        state.backoff_delay  = 1.0
        state.last_error     = ""
        state.status = f"Recurring restart: session #{state.session_id}"
        _attach_run(state.session_id)
    logger.info("RECURRING RESTART complete: new session #%d, base_bet=%.8f, balance=%.8f, faucet=%s",
                state.session_id, state.base_bet, state.current_balance, state.faucet)

# ══════════════════════════════════════════════════════════
#  BETTING LOOP  (runs in background thread)
# ══════════════════════════════════════════════════════════
def _record_bet_outcome(bet_state: str, amount_used: float, raw_profit: float,
                        new_balance: float) -> None:
    """Fold one bet result into the session totals. Caller holds state.lock.

    Shared by the live loop and the backtest so both count a bet the same way.
    """
    state.total_bets     += 1
    state.wagered        += amount_used
    state.profit         += raw_profit
    state.current_balance = new_balance

    state.current_streak, broken = record_outcome(state.current_streak, bet_state == "win")
    if broken is not None:
        state.last_broken_loss_streak = broken
    if bet_state == "win":
        state.wins += 1
        state.highest_win = max(state.highest_win, raw_profit)
        state.max_win_streak = max(state.max_win_streak, state.current_streak)
    else:
        state.losses += 1
        state.biggest_loss = max(state.biggest_loss, amount_used)
        state.max_loss_streak = max(state.max_loss_streak, abs(state.current_streak))

    state.highest_bet = max(state.highest_bet, amount_used)
    state.highest_balance = max(state.highest_balance, new_balance)
    state.lowest_balance = min(state.lowest_balance, new_balance)

    _check_profit_increment()


def _next_bet_after(bet_state: str) -> float:
    """Next bet from the strategy and the streakbet factor."""
    raw_next  = compute_next_bet(bet_state)
    floor_bet = _active_base_bet()
    next_bet  = max(floor_bet, raw_next)
    sb_factor = streakbet_loss_factor(state.current_streak, state.streakbet_loss)
    if sb_factor != 1.0:
        next_bet = max(floor_bet, next_bet * sb_factor)
        logger.info("STREAKBET_LOSS: current_bet x%.2f -> %.8f (loss streak %d)",
                    sb_factor, next_bet, state.current_streak)
    return next_bet


INTERNAL_ERROR = "internal error"


def _guarded_betting_loop():
    """Run the betting loop; an error it does not handle stops the lane with the reason.

    Without this a crash ended only the thread: the process, its saves and its live file
    carried on, and the lane sat idle looking healthy.
    """
    try:
        betting_loop()
    except Exception as e:
        logger.exception("Lane %d: betting loop crashed", state.lane)
        reason = f"{INTERNAL_ERROR}: {type(e).__name__}: {str(e)[:120]}"
        with state.lock:
            state.running = False
            state.paused = False
            state.status = f"STOPPED: {reason}"
            state.last_error = reason
        for step in (_db_save_session, _save_state_file):
            try:
                step()
            except Exception:
                logger.exception("Lane %d: cleanup after the crash failed", state.lane)


def _log_thread_crash(args: threading.ExceptHookArgs) -> None:
    if args.exc_type is SystemExit:
        return
    logger.error("Thread %s died", args.thread.name if args.thread else "?",
                 exc_info=(args.exc_type, args.exc_value, args.exc_traceback))


def betting_loop():
    last_result = "none"

    while state.running:
        # ── paused ──────────────────────────────────────
        if state.paused:
            state.status = "PAUSED: press [R] to resume"
            time.sleep(0.4)
            continue

        # ── rate-limit cooldown with exponential probe ──
        if state.rate_wait:
            backoff = state.rate_backoff
            state.status = f"Rate limit: probing in {backoff:.0f}s..."
            time.sleep(backoff)

            # Probe: lightweight GET to check if capacity restored
            try:
                r = _http_session.get(_stats_url(), headers=_headers(), timeout=10)
                if r.status_code == 200:
                    with state.lock:
                        state.rate_wait    = False
                        state.rate_backoff = 2.0
                    state.status = "Rate limit cleared: resuming..."
                    logger.info("Rate limit probe OK, resuming")
                else:
                    with state.lock:
                        state.rate_backoff = min(backoff * 2, 32.0)
                    state.status = f"Rate limit: next probe in {state.rate_backoff:.0f}s..."
                    logger.info("Rate limit probe: HTTP %d, backoff → %.0fs", r.status_code, state.rate_backoff)
            except Exception as e:
                with state.lock:
                    state.rate_backoff = min(backoff * 2, 32.0)
                state.status = f"Rate probe failed: retrying in {state.rate_backoff:.0f}s..."
                logger.warning("Rate limit probe failed: %s, backoff → %.0fs", e, state.rate_backoff)
            continue

        cycle_t0 = time.monotonic()   # v1.9.0: per-bet cycle time (WolfBet v2.30.4)

        # ── stop-condition check ─────────────────────────
        # The phase step runs first so the stop check sees the new phase's bet.
        _hybrid_step()
        stop, reason = should_stop()
        if stop:
            logger.warning("SESSION END %s: %s after %d bets, %d phase switches, balance %.8f",
                           state.session_id, reason, state.total_bets,
                           state.hybrid_switches, state.current_balance)
            if _restarts_after(reason):
                logger.info("RECURRING RESTART after: %s", reason)
                _db_save_session()
                if _session_boundary(final=False):
                    state.running = False
                    state.status = f"STOPPED: {reason}"
                    break
                delay = restart_delay_for(reason, state.recurring_delay, state.streak_reset_delay)
                _emit_lifecycle("session_close", _session_close_data())
                _emit_lifecycle("cycle", {"from_session_id": state.session_id,
                                          "reason": reason, "delay_s": delay})
                _reset_session_for_recurring(delay)
                last_result = "none"
                continue
            state.running = False
            state.status  = f"STOPPED: {reason}"
            _db_save_session()
            _session_boundary(final=True)
            break

        # ── streak delay (WolfBet v2.16.0) ─────────────────
        sd = streak_delay_for(state.current_streak, state.total_bets,
                              state.streak_delay_loss, state.streak_delay_win,
                              state.streak_delay_bets)
        if sd > 0:
            state.status = f"Streak delay {sd:.2f}s (streak {state.current_streak})"
            _interruptible_sleep(sd)
            if not state.running:
                break

        if state.basebet_pct > 0 and state.total_bets > 0 and state.total_bets % 10 == 0:
            _apply_basebet_pct()

        # ── bet pacing delay ───────────────────────────────
        if state.bet_delay > 0:
            time.sleep(state.bet_delay)

        # ── place bet ────────────────────────────────────
        state.status = f"Placing bet #{state.total_bets + 1}..."
        result = api_place_bet(state.current_bet)

        if result is None:
            if state._insufficient_balance:
                state.running = False
                state.status = "STOPPED: Insufficient balance"
                _db_save_session()
                break
            if _refused_out():
                state.running = False
                state.status = f"STOPPED: {state.last_error}"
                _db_save_session()
                break
            # exponential backoff on consecutive errors
            with state.lock:
                state.consecutive_errors += 1
                state.backoff_delay = min(
                    state.backoff_delay * 2,
                    state.max_backoff,
                )
            time.sleep(state.backoff_delay)
            continue

        bet_data     = result.get("bet", {})
        balance_data = result.get("userBalance", {})
        bet_state    = bet_data.get("state", "loss")
        result_value = float(bet_data.get("result_value", 0))
        amount_used  = float(bet_data.get("amount", state.current_bet))
        new_balance  = float(balance_data.get("amount", state.current_balance))

        # Use API's profit directly: it's positive on win, negative on loss
        raw_profit = float(bet_data.get("profit", 0))

        with state.lock:
            # reset backoff on success
            state.consecutive_errors = 0
            state.refused_run = 0
            state.backoff_delay      = 1.0

            _record_bet_outcome(bet_state, amount_used, raw_profit, new_balance)

            # profit graph snapshot (every 5 bets)
            if state.total_bets % 5 == 0:
                state.profit_history.append(state.profit)

            # recent bets log
            state.recent_bets.append({
                "n":     state.total_bets,
                "time":  datetime.now().isoformat(),
                "amt":   amount_used,
                "roll":  result_value,
                "state": bet_state,
                "pnl":   raw_profit,
                "bal":   new_balance,
            })

            # bets-per-second (session average) and bets-per-minute (actual)
            now = time.time()
            elapsed = now - state.session_start
            if elapsed > 0:
                state.bets_per_second = state.total_bets / elapsed
                state.bets_per_minute = state.bets_per_second * 60

            # track peak/low bets per individual second and minute
            sec_key = int(now)
            min_key = int(now) // 60
            if sec_key != state._current_sec:
                # new second: record the old second's count
                if state._current_sec > 0 and state._bets_this_sec > 0:
                    state.peak_bps = max(state.peak_bps, state._bets_this_sec)
                    state.low_bps = min(state.low_bps, state._bets_this_sec)
                state._current_sec = sec_key
                state._bets_this_sec = 1
            else:
                state._bets_this_sec += 1

            if min_key != state._current_min:
                # new minute: record the old minute's count
                if state._current_min > 0 and state._bets_this_min > 0:
                    state.peak_bpm = max(state.peak_bpm, state._bets_this_min)
                    state.low_bpm = min(state.low_bpm, state._bets_this_min)
                state._current_min = min_key
                state._bets_this_min = 1
            else:
                state._bets_this_min += 1

            sign  = "+" if raw_profit >= 0 else ""
            emoji = "W" if bet_state == "win" else "L"
            state.status = (
                f"{emoji} {'WIN' if bet_state=='win' else 'LOSS'} | "
                f"Roll: {result_value:.2f} | "
                f"Bet: {amount_used:.8f} | "
                f"P/L: {sign}{raw_profit:.8f} | "
                f"Bal: {new_balance:.8f}"
            )
            state.last_error = ""

        # persist to DB (v1.9.0: async writer unless db_write_mode=sync)
        _db_save_bet_dispatch(bet_data, raw_profit, new_balance)

        # ── WolfRider: switch over/under after bet ──
        if _active_strategy_key() == "6":
            wolfrider_switch()

        # ── Rule-Based: apply custom rules after bet ──
        if _active_strategy_key() == "8" and state.custom_rules:
            apply_rules(bet_state)

        ms_reason = _check_milestone(bet_state)
        if ms_reason:
            logger.info("MILESTONE: %s (balance %.8f, profit %+.8f)",
                        ms_reason, state.current_balance, state.profit)
            with state.lock:
                state.status = f"Milestone: {ms_reason}"

        # no cap: the API rejects a bet the balance cannot cover
        state.current_bet = _next_bet_after(bet_state)
        last_result = bet_state
        _record_cycle_ms((time.monotonic() - cycle_t0) * 1000)

# ══════════════════════════════════════════════════════════
#  DATABASE  I/O
# ══════════════════════════════════════════════════════════
# SQLite never shrinks a WAL by itself; this cuts it back after each checkpoint.
_WAL_SIZE_LIMIT_BYTES = 64 * 1024 * 1024


def _db_conn():
    conn = db_connect(DB_PATH)
    # v1.5.0: mirrors wolfbet v2.27.0. WAL-safe.
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA cache_size = -32000")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute(f"PRAGMA journal_size_limit = {int(_WAL_SIZE_LIMIT_BYTES)}")
    return conn


DB_START_WAIT_S = 120.0
DB_LOCKED_STATUS = "Waiting for the database (another lane is writing)..."


def _db_start_session() -> int:
    """Open the next session row, waiting out a database another lane holds locked.

    Every lane writes the same SQLite file, so a long write elsewhere can outlast the
    connection timeout. Raises after DB_START_WAIT_S; the betting-loop guard then stops
    the lane with the reason instead of leaving it idle.
    """
    delay, waited = 0.5, 0.0
    while True:
        try:
            return _insert_session_row()
        except sqlite3.OperationalError as e:
            if "locked" not in str(e) or waited >= DB_START_WAIT_S:
                raise
            logger.warning("Lane %d: session start waiting, database is locked", state.lane)
        with state.lock:
            state.status = DB_LOCKED_STATUS
        time.sleep(delay)
        waited += delay
        delay = min(delay * 2, 5.0)


def _insert_session_row() -> int:
    conn = _db_conn()
    try:
        c = conn.cursor()
        c.execute("""
            INSERT INTO sessions
                (started_at, currency, game, strategy, base_bet, multiplier, start_balance, lane, key_ref)
            VALUES (?,?,?,?,?,?,?,?,?)
        """, (
            datetime.now().isoformat(),
            state.currency, state.game, _strategy_label(),
            state.base_bet, state.multiplier, state.start_balance,
            state.lane,
            state.key_ref or VAULT_KEY_ID,
        ))
        conn.commit()
        sid = c.lastrowid
    finally:
        conn.close()
    _emit_lifecycle("session_open", _session_open_data(sid))
    return sid

_BET_INSERT_SQL = (
    "INSERT INTO bets "
    "(session_id, timestamp, amount, multiplier, rule, "
    " bet_value, result_value, state, profit, balance_after) "
    "VALUES (?,?,?,?,?,?,?,?,?,?)"
)


def _make_bet_row(bet_data: dict, profit: float, balance: float) -> tuple:
    """The 10-tuple for both the sync and the async INSERT paths."""
    return (
        state.session_id,
        datetime.now().isoformat(),
        float(bet_data.get("amount", 0)),
        float(bet_data.get("multiplier", 0)),
        state.rule,
        float(bet_data.get("bet_value", 0)),
        float(bet_data.get("result_value", 0)),
        bet_data.get("state", ""),
        profit,
        balance,
    )


def _db_save_bet(bet_data: dict, profit: float, balance: float):
    _db_save_bet_row(_make_bet_row(bet_data, profit, balance))


def _db_save_bet_row(row: tuple):
    try:
        conn = _db_conn()
        conn.execute(_BET_INSERT_SQL, row)
        conn.commit()
        conn.close()
    except Exception as e:
        logger.error("DB save_bet failed: %s", e)


# ── v1.9.0 async bet writer (WolfBet v2.27.0) ──
# Bounded queue: if the writer stalls, rows fall back to the sync path, never dropped.
_bet_write_queue: queue.Queue = queue.Queue(maxsize=1000)
_bet_writer_thread: threading.Thread | None = None
_bet_writer_stop = threading.Event()
_bet_writer_stats = {
    "queued": 0,
    "flushed": 0,
    "batches": 0,
    "fallback_sync": 0,
    "queue_high_watermark": 0,
}
_BET_WRITER_BATCH_SIZE   = 32
_BET_WRITER_BATCH_WINDOW = 0.1   # seconds


def _bet_writer_worker():
    """Drain _bet_write_queue in batches; one commit per batch."""
    try:
        conn = _db_conn()
    except Exception as e:
        logger.error("bet writer failed to open DB (%s): rows fall back to sync on overflow", e)
        return
    while not (_bet_writer_stop.is_set() and _bet_write_queue.empty()):
        batch = []
        deadline = time.monotonic() + _BET_WRITER_BATCH_WINDOW
        while len(batch) < _BET_WRITER_BATCH_SIZE:
            timeout = max(0.0, deadline - time.monotonic())
            if timeout == 0:
                break
            try:
                batch.append(_bet_write_queue.get(timeout=timeout))
            except queue.Empty:
                break
        if not batch:
            continue
        try:
            conn.executemany(_BET_INSERT_SQL, batch)
            conn.commit()
            _bet_writer_stats["batches"] += 1
            _bet_writer_stats["flushed"] += len(batch)
        except Exception as e:
            logger.warning("bet writer batch failed (%d rows dropped): %s", len(batch), e)
            try:
                conn.close()
            except Exception:
                pass
            try:
                conn = _db_conn()
            except Exception as reopen_err:
                logger.error("bet writer reopen failed: %s: exiting worker", reopen_err)
                return
    try:
        conn.close()
    except Exception:
        pass


def _start_bet_writer():
    """Spawn the writer thread if not already running. Idempotent."""
    global _bet_writer_thread
    if _bet_writer_thread is not None and _bet_writer_thread.is_alive():
        return
    _bet_writer_stop.clear()
    _bet_writer_thread = threading.Thread(target=_bet_writer_worker, daemon=True, name="BetWriter")
    _bet_writer_thread.start()
    logger.info("BET WRITER started (async, batch=%d)", _BET_WRITER_BATCH_SIZE)


def _stop_bet_writer(timeout: float = 5.0):
    """Tell the writer to drain the queue, then join (bounded wait)."""
    global _bet_writer_thread
    _bet_writer_stop.set()
    if _bet_writer_thread is not None and _bet_writer_thread.is_alive():
        _bet_writer_thread.join(timeout=timeout)
        if _bet_writer_thread.is_alive():
            logger.warning("bet writer did not drain within %.1fs; %d rows may be lost",
                           timeout, _bet_write_queue.qsize())
    _bet_writer_thread = None


def _sync_writer_mode():
    """Start the writer when db_write_mode turns async on a live bot (reload / tweak)."""
    if state.db_write_mode == "async" and (state.running or state.paused):
        _start_bet_writer()


def _db_save_bet_async(bet_data: dict, profit: float, balance: float):
    """Enqueue a bet row; on a full queue write it synchronously (no row lost)."""
    row = _make_bet_row(bet_data, profit, balance)
    try:
        _bet_write_queue.put_nowait(row)
        _bet_writer_stats["queued"] += 1
        qs = _bet_write_queue.qsize()
        _bet_writer_stats["queue_high_watermark"] = max(_bet_writer_stats["queue_high_watermark"], qs)
    except queue.Full:
        _bet_writer_stats["fallback_sync"] += 1
        _db_save_bet_row(row)


def _db_save_bet_dispatch(bet_data: dict, profit: float, balance: float):
    """Async writer when db_write_mode is async and the writer runs; else sync."""
    if state.db_write_mode == "async" and _bet_writer_thread is not None:
        _db_save_bet_async(bet_data, profit, balance)
    else:
        _db_save_bet(bet_data, profit, balance)
    pub = _event_publisher
    if pub is not None and pub.reserve():
        try:
            pub.emit_bet((
                state.session_id,
                float(bet_data.get("amount", 0)),
                float(bet_data.get("multiplier", 0)),
                state.rule,
                float(bet_data.get("bet_value", 0)),
                float(bet_data.get("result_value", 0)),
                bet_data.get("state", ""),
                profit,
                balance,
                state.profit,
                state.total_bets,
                state.current_streak,
                state._last_api_ms,
                bool(state.faucet),
            ))
        except Exception:
            pass


# Bet event payload keys: the bets table columns (minus id and timestamp), then the live
# session totals the dashboard tiles show, then whether the bet was a free faucet bet.
BET_EVENT_FIELDS = (
    "session_id", "amount", "multiplier", "rule", "bet_value", "result_value", "state",
    "profit", "balance_after", "session_profit", "total_bets", "current_streak", "api_ms",
    "faucet",
)
_event_publisher: EventPublisher | None = None


def _start_events() -> None:
    """Start the event publisher when events are enabled and a URL is set."""
    global _event_publisher
    if not state.events_enabled or _event_publisher is not None:
        return
    if not state.events_url:
        logger.warning("EVENTS enabled but no events_url is set: events stay off")
        return
    pub = EventPublisher(state.events_url, stream_prefix="duckdice",
                         bet_fields=BET_EVENT_FIELDS, lane=state.lane)
    if pub.start():
        _event_publisher = pub
        logger.info("EVENTS publisher started (lane %d)", state.lane)
        _emit_lifecycle("start", {
            "version": VERSION, "lane": state.lane, "lanes_count": state.lanes_count,
            "game": state.game, "currency": state.currency, "strategy": state.strategy,
            "strategy_key": state.strategy_key, "base_bet": state.base_bet,
            "multiplier": state.multiplier, "rule": state.rule, "faucet": bool(state.faucet),
            "db_write_mode": state.db_write_mode, "recurring": state.recurring,
        })
        if state.session_id:
            _emit_lifecycle("session_open", _session_open_data(state.session_id))


def _emit_lifecycle(kind: str, data: dict) -> None:
    pub = _event_publisher
    if pub is not None:
        pub.emit_lifecycle(kind, data)


def _session_open_data(session_id: int) -> dict:
    return {"session_id": session_id, "game": state.game, "currency": state.currency,
            "strategy": state.strategy, "base_bet": state.base_bet,
            "multiplier": state.multiplier, "rule": state.rule,
            "faucet": bool(state.faucet), "start_balance": state.start_balance}


def _session_close_data() -> dict:
    return {"session_id": state.session_id, "total_bets": state.total_bets,
            "wins": state.wins, "losses": state.losses, "profit": state.profit,
            "wagered": state.wagered, "end_balance": state.current_balance}


_EVENTS_STATE_EVERY_S = 2.0
_events_next_state = 0.0
_events_last_paused = False


def _events_tick(snapshot: dict | None = None) -> None:
    """Send the state snapshot every 2 s and pause/resume transitions, from the main loop."""
    global _events_next_state, _events_last_paused
    pub = _event_publisher
    if pub is None:
        return
    paused = bool(state.paused)
    if paused != _events_last_paused:
        _events_last_paused = paused
        pub.emit_lifecycle("pause" if paused else "resume", {})
    now = time.monotonic()
    if now < _events_next_state:
        return
    _events_next_state = now + _EVENTS_STATE_EVERY_S
    try:
        pub.emit_state(snapshot if snapshot is not None else _state_snapshot())
    except Exception:
        pass


def _emit_session_end() -> None:
    """Final events for a stopping bot: terminal error, session totals, stop reason."""
    if state._insufficient_balance:
        _emit_lifecycle("error", {"reason": "Insufficient balance"})
    _emit_lifecycle("session_close", _session_close_data())
    _emit_lifecycle("stop", {"reason": state.status})


def _stop_events() -> None:
    """Flush and stop the event publisher if it is running."""
    global _event_publisher
    pub, _event_publisher = _event_publisher, None
    if pub is not None:
        pub.stop()

def _db_save_session():
    try:
        conn = _db_conn()
        lo_bal = state.lowest_balance if state.lowest_balance != float("inf") else state.current_balance
        conn.execute("""
            UPDATE sessions SET
                ended_at=?, total_bets=?, wins=?, losses=?,
                profit=?, wagered=?, end_balance=?,
                max_win_streak=?, max_loss_streak=?,
                highest_balance=?, lowest_balance=?,
                highest_win=?, biggest_loss=?,
                bets_per_minute=?, bets_per_second=?,
                peak_bps=?, low_bps=?, peak_bpm=?, low_bpm=?
            WHERE id=?
        """, (
            # frozen bet-end during a cycle pause, so ended_at excludes the pause
            (datetime.fromtimestamp(state.session_bet_ended_at)
             if state.session_bet_ended_at else datetime.now()).isoformat(),
            state.total_bets, state.wins, state.losses,
            state.profit, state.wagered, state.current_balance,
            state.max_win_streak, state.max_loss_streak,
            state.highest_balance, lo_bal,
            state.highest_win, state.biggest_loss,
            # Save session-average BPM for history
            min(state.bets_per_second * 60, state.rate_limit) if state.bets_per_second else state.bets_per_minute,
            state.bets_per_second,
            state.peak_bps,
            state.low_bps if state.low_bps != float("inf") else 0,
            state.peak_bpm,
            state.low_bpm if state.low_bpm != float("inf") else 0,
            state.session_id,
        ))
        conn.commit()
        conn.close()
    except Exception as e:
        logger.error("DB save_session failed: %s", e)

def _db_get_history(limit: int = 12):
    conn = _db_conn()
    rows = conn.execute("""
        SELECT id, started_at, ended_at, currency, strategy,
               total_bets, profit, wagered, max_win_streak, max_loss_streak
        FROM sessions ORDER BY id DESC LIMIT ?
    """, (limit,)).fetchall()
    conn.close()
    return rows

# ══════════════════════════════════════════════════════════
#  STATE FILE  (for --status / --daemon communication)
# ══════════════════════════════════════════════════════════
def _uptime_sec() -> int:
    return int((state.session_bet_ended_at or time.time()) - state.session_start)


def _pause_remaining_sec() -> int:
    if not state.session_pause_started_at:
        return 0
    left = state.session_pause_total - (time.time() - state.session_pause_started_at)
    return max(0, int(left))


def _state_snapshot() -> dict:
    """Live session state, as written to the state file and sent as the state event."""
    pub = _event_publisher
    return {
            "pid": os.getpid(),
            "session_id": state.session_id,
            "running": state.running,
            "paused": state.paused,
            "currency": state.currency,
            "strategy": state.strategy,
            "multiplier": state.multiplier,
            "base_bet": state.base_bet,
            "current_bet": state.current_bet,
            "total_bets": state.total_bets,
            "wins": state.wins,
            "losses": state.losses,
            "profit": state.profit,
            "wagered": state.wagered,
            "current_balance": state.current_balance,
            "start_balance": state.start_balance,
            "current_streak": state.current_streak,
            "max_win_streak": state.max_win_streak,
            "max_loss_streak": state.max_loss_streak,
            "highest_bet": state.highest_bet,
            "highest_win": state.highest_win,
            "biggest_loss": state.biggest_loss,
            "bets_per_minute": state.bets_per_minute,
            "bets_per_second": state.bets_per_second,
            "peak_bps": state.peak_bps,
            "low_bps": state.low_bps if state.low_bps != float("inf") else 0,
            "peak_bpm": state.peak_bpm,
            "low_bpm": state.low_bpm if state.low_bpm != float("inf") else 0,
            "highest_balance": state.highest_balance,
            "lowest_balance": state.lowest_balance if state.lowest_balance != float("inf") else state.current_balance,
            "rate_remaining": state.rate_remaining,
            "rate_limit": state.rate_limit,
            "rule": state.rule,
            "bet_value": state.bet_value,
            "bet_delay": state.bet_delay,
            "loss_mult": state.loss_mult,
            "win_mult": state.win_mult,
            "strategy_key": state.strategy_key,
            # stop conditions
            "max_profit": state.max_profit,
            "max_loss": state.max_loss,
            "max_bets": state.max_bets,
            "max_wins": state.max_wins,
            "stop_on_balance": state.stop_on_balance,
            "profit_increment": state.profit_increment,
            "profit_threshold": state.profit_threshold,
            "profit_increment_scope": state.profit_increment_scope,
            "run_first_session": state.run_first_session,
            "run_bumps": state.run_bumps,
            "run_profit_total": run_profit_total(),
            # rule-based info
            "rule_count": len(state.custom_rules) if state.strategy_key == "8" else 0,
            "rule_descriptions": [r.description for r in state.custom_rules] if state.strategy_key == "8" else [],
            # v1.7.0: uptime freezes at bet-end during a cycle pause (WolfBet v2.28.4)
            "uptime_sec": _uptime_sec(),
            "run_uptime_sec": int(time.time() - state.run_started_at),
            "pause_remaining_sec": _pause_remaining_sec(),
            "pause_total_sec": int(state.session_pause_total),
            "recurring": state.recurring,
            "recurring_delay_sec": int(state.recurring_delay),
            "streak_reset_losses": state.streak_reset_losses,
            "streak_reset_delay_sec": int(state.streak_reset_delay),
            "next_profit_milestone": state.next_profit_milestone,
            # v1.9.0: observability (WolfBet v2.17.0 / v2.30.3-v2.30.5 / v2.27.0)
            **_metrics_state_dict(),
            "purge_days": state.purge_days,
            # v1.10.0 (WolfBet v2.35.0 / v2.36.0): parallel lanes
            "lane": state.lane,
            "lanes_count": state.lanes_count,
            "key_ref": state.key_ref,
            "faucet": bool(state.faucet),
            "pending_restart": state.pending_restart,
            "code_version": VERSION,
            "lane_share": state.lane_share,
            "lane_split": state.lane_split,
            "lane_equity": lane_equity_now(),
            "proxy": mask_proxy(state.proxy) if state.proxy else "direct",
            "status": state.status,
            "last_error": state.last_error,
            "events": dict({"enabled": state.events_enabled, "running": pub is not None},
                           **(pub.stats() if pub is not None else {})),
            "updated_at": datetime.now().isoformat(),
        }


def _save_state_file() -> dict | None:
    """Write live session state to JSON so --status can read it. Returns the dict written."""
    try:
        data = _state_snapshot()
        fd = os.open(STATE_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
        return data
    except Exception:
        return None

def _cleanup_state_file():
    for p in (STATE_PATH, PID_PATH):
        try:
            os.remove(p)
        except OSError:
            pass

# ══════════════════════════════════════════════════════════
#  TUI: BORDERLESS ULTRA-COMPACT DASHBOARD
# ══════════════════════════════════════════════════════════
SPARKLINE = "▁▂▃▄▅▆▇█"

def _sparkline(values) -> str:
    if not values or len(values) < 2:
        return "-"
    mn, mx = min(values), max(values)
    span   = mx - mn or 1
    return "".join(SPARKLINE[int((v - mn) / span * 7)] for v in values)

# ── ANSI color helpers (no Rich dependency for TUI) ─────
_RST  = "\033[0m"
_BOLD = "\033[1m"
_DIM  = "\033[2m"
_COLORS = {
    "red": "\033[31m", "green": "\033[32m", "yellow": "\033[33m",
    "blue": "\033[34m", "magenta": "\033[35m", "cyan": "\033[36m",
    "white": "\033[37m",
    "bg_blue": "\033[44m",
    "bold_red": "\033[1;31m", "bold_green": "\033[1;32m",
    "bold_yellow": "\033[1;33m", "bold_cyan": "\033[1;36m",
    "bold_white": "\033[1;37m",
    "dim_blue": "\033[2;34m", "dim": "\033[2m",
}
_CLR_EOL = "\033[K"

def _a(color: str, text: str) -> str:
    """Apply ANSI color to text and reset."""
    code = _COLORS.get(color, "")
    return f"{code}{text}{_RST}" if code else text

def _fmt_speed() -> str:
    """Format peak/low BPS and BPM as a compact range string."""
    pbps = int(state.peak_bps) if state.peak_bps > 0 else 0
    lbps = int(state.low_bps) if state.low_bps != float("inf") else 0
    pbpm = int(state.peak_bpm) if state.peak_bpm > 0 else 0
    lbpm = int(state.low_bpm) if state.low_bpm != float("inf") else 0
    return f"{lbps}-{pbps}/s {lbpm}-{pbpm}/m"

def _metrics_rows(m: dict, bet_delay: float) -> list:
    """Two rows: API latency, then efficiency + cycle. `m` = state-file metric keys.

    No rate-limit row: DuckDice sends no quota headers (N/A).
    """
    def num(key):
        try:
            return float(m.get(key) or 0)
        except (TypeError, ValueError):
            return 0.0
    bet_delay = float(bet_delay or 0)
    last, p50, p99 = num("api_ms"), num("api_p50_ms"), num("api_p99_ms")
    avg, peak = num("api_avg_ms"), num("api_peak_ms")
    r1 = (f" {_a('dim', 'API')} {_a('white', f'last {last:.0f}ms')}"
          f"  {_a('dim', 'p50')} {_a('cyan', f'{p50:.0f}ms')}"
          f"  {_a('dim', 'p99')} {_a('yellow', f'{p99:.0f}ms')}"
          f"  {_a('dim', 'avg')} {_a('white', f'{avg:.0f}ms')}"
          f"  {_a('dim', 'peak')} {_a('red', f'{peak:.0f}ms')}")
    ot = m.get("on_target_pct")
    if bet_delay > 0:
        ot_s = f"{float(ot):.0f}%" if ot is not None else "n/a"
        r1 += f"  {_a('dim', 'on-target')} {_a('cyan', ot_s)}"
    eff, tmax = num("efficiency_pct"), num("theoretical_max_bps")
    eff_c = "bold_green" if eff >= 90 else "yellow"
    basis = (f"(max {tmax:.2f} bps @ delay={bet_delay:.3f}s)" if bet_delay > 0
             else "(raw throughput, no delay)")
    cyc, ovh = num("cycle_ms"), num("overhead_ms")
    r2 = (f" {_a('dim', 'Efficiency')} {_a(eff_c, f'{eff:.0f}%')} {_a('dim', basis)}"
          f"  {_a('dim', 'Cycle')} {_a('white', f'{cyc:.0f}ms/bet')}"
          f" {_a('dim', f'(overhead {ovh:.0f}ms)')}"
          f" {_a('dim', '→')} {_a('magenta', f'{tmax:.2f} bps')}")
    return [r1, r2]


def build_dashboard_screen() -> str:
    """Build full-screen dashboard using direct ANSI codes.

    Layout (always exactly term_h lines):
      Row 1:       Header bar
      Row 2:       Balance / PnL / Wagered / WR
      Row 3:       Bets / Wins / Losses / Streaks
      Row 4:       Bet / Strategy / Multiplier / BPM / Rate limit
      Row 5:       Peak / Low bal / Best win / Worst loss / Avg P/L
      Row 6:       Sparkline (P/L graph)
      Row 7:       Separator ───
      Row 8:       Bets table header
      Row 9..N-2:  Recent bets (flex: fills remaining, padded with blanks)
      Row N-1:     Separator ───
      Row N:       Status + controls
    """
    try:
        term_size = os.get_terminal_size()
        term_h = term_size.lines
        term_w = term_size.columns
    except OSError:
        term_h = 24
        term_w = 80

    lines = []  # list of raw ANSI strings, one per terminal row

    def add(s: str):
        lines.append(f"{s}{_CLR_EOL}")

    def add_blank():
        lines.append(_CLR_EOL)

    # ── Row 1: Header ─────────────────────────────────
    uptime = str(timedelta(seconds=_uptime_sec()))
    _pause_left = _pause_remaining_sec()
    if state.running and _pause_left > 0:
        st_ind = _a("bold_cyan", f"◐ PAUSED {timedelta(seconds=_pause_left)}/"
                                 f"{timedelta(seconds=int(state.session_pause_total))}")
    elif state.running and not state.paused:
        st_ind = _a("bold_green", "● LIVE")
    elif state.paused:
        st_ind = _a("bold_yellow", "● PAUSED")
    else:
        st_ind = _a("bold_red", "● STOPPED")

    run_seg = f"  Run {fmt_duration(time.time() - state.run_started_at)}"
    hdr_text = f"DuckDice v{VERSION}  #{state.session_id}  {uptime}{run_seg}  "
    # visible chars used: 4 + len(hdr_text) + len("● STATUS") + 1
    hdr_vis = 4 + len(hdr_text) + len("● STOPPED") + 1
    fill = max(0, term_w - hdr_vis)
    add(f"{_a('dim_blue', '─── ')}{_a('bold_cyan', f'DuckDice v{VERSION}')}"
        f"{_a('white', f'  #{state.session_id}  {uptime}{run_seg}')}  {st_ind} "
        f"{_a('dim_blue', '─' * fill)}")

    # ── Row 2: Balance bar ────────────────────────────
    p = state.profit
    ps = "+" if p >= 0 else ""
    pc = "bold_green" if p >= 0 else "bold_red"
    wr = (state.wins / state.total_bets * 100) if state.total_bets else 0
    wr_c = "bold_green" if wr >= 50 else "bold_red"

    add(f"{_COLORS['bg_blue']}{_BOLD}{_COLORS['white']} BAL {_RST} "
        f"{_a('bold_white', f'{state.current_balance:.8f} {state.currency.upper()}')}"
        f"  {_a('dim', 'PnL')} {_a(pc, f'{ps}{p:.8f}')}"
        f"  {_a('dim', 'WAG')} {_a('yellow', f'{state.wagered:.8f}')}"
        f"  {_a('dim', 'WR')} {_a(wr_c, f'{wr:.1f}%')}")

    # ── Row 3: Stats line 1 ──────────────────────────
    cs = state.current_streak
    if cs > 0:
        sk = _a("green", f"W+{cs}")
    elif cs < 0:
        sk = _a("red", f"L{cs}")
    else:
        sk = _a("dim", "-")

    add(f" {_a('dim', 'Bets')} {_a('bold_white', str(state.total_bets))}"
        f"  {_a('green', 'W')} {_a('bold_green', str(state.wins))}"
        f"  {_a('red', 'L')} {_a('bold_red', str(state.losses))}"
        f"  {_a('dim', 'Str')} {sk}"
        f"  {_a('dim', f'Best W+{state.max_win_streak}/L-{state.max_loss_streak}')}")

    # ── Row 4: Bet / Strategy / Rate ──────────────────
    faucet_ind = _a("bold_green", "FAUCET") if state.faucet else ""

    s4 = (f" {_a('dim', 'Bet')} {_a('yellow', f'{state.current_bet:.8f}')}")
    if state.profit_increment and state.profit_threshold:
        s4 += f"  {_a('dim', 'Base')} {_a('bold_green', f'{state.base_bet:.8f}')}"
    s4 += (f"  {_a('dim', 'Hi')} {_a('white', f'{state.highest_bet:.8f}')}"
           f"  {_a('cyan', state.strategy)}"
           f"  {_a('dim', f'{state.multiplier}x')}"
           f"  {_a('dim', 'High' if state.rule == 'over' else 'Low')}"
           f"  {_a('dim', 'BPS')} {_a('magenta', f'{state.bets_per_second:.1f}')}"
           f"  {_a('dim', 'BPM')} {_a('magenta', f'{state.bets_per_minute:.0f}')}"
           f"  {_a('dim', 'Speed')} {_a('magenta', _fmt_speed())}")
    if faucet_ind:
        s4 += f"  {faucet_ind}"
    add(s4)

    # ── Row 5: Extremes / Performance ────────────────
    hi_bal = state.highest_balance if state.highest_balance > 0 else state.current_balance
    lo_bal = state.lowest_balance if state.lowest_balance != float("inf") else state.current_balance
    avg_pnl = state.profit / state.total_bets if state.total_bets else 0.0
    avg_c = "green" if avg_pnl >= 0 else "red"
    avg_s = "+" if avg_pnl >= 0 else ""
    bal_change = state.current_balance - state.start_balance
    bc_c = "bold_green" if bal_change >= 0 else "bold_red"
    bc_s = "+" if bal_change >= 0 else ""

    s5 = (f" {_a('dim', 'Peak')} {_a('green', f'{hi_bal:.8f}')}"
          f"  {_a('dim', 'Low')} {_a('red', f'{lo_bal:.8f}')}"
          f"  {_a('dim', 'BestW')} {_a('green', f'+{state.highest_win:.8f}')}"
          f"  {_a('dim', 'WorstL')} {_a('red', f'-{state.biggest_loss:.8f}')}"
          f"  {_a('dim', 'Avg')} {_a(avg_c, f'{avg_s}{avg_pnl:.8f}')}"
          f"  {_a('dim', 'Bal')} {_a(bc_c, f'{bc_s}{bal_change:.8f}')}")
    add(s5)

    # ── Row 6: Sparkline ─────────────────────────────
    spark = _sparkline(list(state.profit_history))
    sp_c = "green" if p >= 0 else "red"
    add(f" {_a('dim', 'P/L')} {_a(sp_c, spark)}")

    # ── Rows 6b/6c (v1.9.0): API + cycle metrics (WolfBet v2.17.0 / v2.30.3-v2.30.5) ──
    for row in _metrics_rows(_metrics_state_dict(), state.bet_delay):
        add(row)

    # ── Row 7: Separator ──────────────────────────────
    add(_a("dim_blue", "─" * term_w))

    # ── Row 8: Bets table header ──────────────────────
    add(_a("dim", f"{'#':>6}  {'Time':<9} {'Amount':>14}  {'Roll':>7}  {'W/L':^4}  {'P/L':>15}  {'Balance':>15}"))

    # ── Rows 9..N-2: Recent bet rows (flex area) ─────
    # top(8) + bottom(2) = 10 pinned lines
    bets_avail = max(0, term_h - 12)
    recent = list(state.recent_bets)[-bets_avail:] if bets_avail > 0 else []

    for b in reversed(recent):
        bwl_c = "bold_green" if b["state"] == "win" else "bold_red"
        bwl_t = " W " if b["state"] == "win" else " L "
        bpnl_c = "green" if b["pnl"] >= 0 else "red"
        bsign = "+" if b["pnl"] >= 0 else ""
        bn = b["n"]
        btm = b["time"]
        bamt = b["amt"]
        broll = b["roll"]
        bpnl = b["pnl"]
        bbal = b["bal"]
        add(f"{_a('dim', f'{bn:>6}')}"
            f"  {_a('dim', f'{btm:<9}')}"
            f" {_a('white', f'{bamt:>14.8f}')}"
            f"  {_a('white', f'{broll:>7.2f}')}"
            f"  {_a(bwl_c, bwl_t)}"
            f"  {_a(bpnl_c, f'{bsign}{bpnl:>14.8f}')}"
            f"  {_a('white', f'{bbal:>14.8f}')}")

    # Pad empty lines
    for _ in range(bets_avail - len(recent)):
        add_blank()

    # ── Row N-1: Bottom separator ─────────────────────
    add(_a("dim_blue", "─" * term_w))

    # ── Row N: Status + controls ──────────────────────
    status_txt = state.status[:60]
    keys = "[P]ause [R]esume [F]aucet [T]weak [E]xport [H]istory [Q]uit"
    add(f" {_a('white', status_txt)}  {_a('dim', keys)}")

    return "\r\n".join(lines)

# ══════════════════════════════════════════════════════════
#  HISTORY SCREEN
# ══════════════════════════════════════════════════════════
def show_history():
    was_paused  = state.paused
    state.paused = True
    time.sleep(0.15)

    rows = _db_get_history(15)
    console.clear()
    console.print(Rule("[bold cyan]Session History[/]"))

    t = Table(box=box.SIMPLE, expand=True)
    t.add_column("ID",       width=5,  justify="center")
    t.add_column("Started",  width=17)
    t.add_column("Ended",    width=17)
    t.add_column("Cur",      width=6,  justify="center")
    t.add_column("Strategy", width=18)
    t.add_column("Bets",     width=7,  justify="right")
    t.add_column("Profit",   width=16, justify="right")
    t.add_column("Wagered",  width=16, justify="right")
    t.add_column("W/L Str",  width=10, justify="center")

    for row in rows:
        sid, started, ended, cur, strat, bets, profit, wagered, mws, mls = row
        pc  = "green" if (profit or 0) >= 0 else "red"
        ps  = "+" if (profit or 0) >= 0 else ""
        t.add_row(
            str(sid),
            (started or "").replace("T", " "),
            (ended   or "-").replace("T", " "),
            (cur or "").upper(),
            strat or "-",
            str(bets or 0),
            Text(f"{ps}{profit:.8f}" if profit else "0.00000000", style=pc),
            f"{wagered:.8f}" if wagered else "-",
            f"W{mws or 0}/L{mls or 0}",
        )

    console.print(t)
    console.print("\n[dim]  Press any key to return...[/]")
    _getch()
    state.paused = was_paused

# ══════════════════════════════════════════════════════════
#  KEYBOARD INPUT  (runs in background thread)
# ══════════════════════════════════════════════════════════
def _getch() -> str:
    try:
        import termios
        import tty
        fd  = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        try:
            tty.setraw(fd)
            return sys.stdin.read(1)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
    except Exception:
        return ""

def _print_tweak_help():
    """Compact reference of tweakable params + example values."""
    t = Table(box=box.SIMPLE, expand=True)
    t.add_column("Param",   width=20)
    t.add_column("Example", width=28)
    t.add_column("Notes",   width=32)
    rows = [
        ("delay <sec>",         "delay 0.1",         "bet_delay"),
        ("bbpct <0-1>",         "bbpct 0.001",       "basebet_pct (0 disables)"),
        ("sdloss / sdwin",      "sdloss 3:0.5",      "'N:sec' streak delay"),
        ("sdbets / sbloss",     "sdbets 100:0.5",    "streak-bet reduction"),
        ("maxprofit",           "maxprofit 0.01",    "'off' to disable"),
        ("maxloss / maxbets",   "maxbets 5000",      "instant stop condition"),
        ("maxwins / minbalance","maxwins 1000",      "instant stop condition"),
        ("msbets / mswins",     "msbets 100",        "milestone thresholds"),
        ("mslosses / msprofit", "msprofit 0.001",    "milestone thresholds"),
        ("pi / pt",             "pt 0.001",          "profit increment"),
        ("recurring on/off",    "recurring on",      "restart on non-loss stop"),
        ("srloss / srdelay",    "srloss 20",         "restart on win after N losses"),
        ("recdelay <sec>",      "recdelay 60",       "pause between cycles (0-86400)"),
        ("basebet <amount>",    "basebet 0.00000002","applies to the next bet"),
        ("multiplier / mult",   "multiplier 3.0",    "payout; applies to the next bet"),
        ("lossmult / winmult",  "lossmult 2.01",     "strategy multipliers"),
        ("proxy / purgedays",   "purgedays 7",       "proxy URL or off; 1-30 days"),
        ("dbmode",              "dbmode async",      "async or sync bet writes"),
    ]
    for p, ex, note in rows:
        t.add_row(f"[cyan]{p}[/]", f"[yellow]{ex}[/]", f"[dim]{note}[/]")
    console.print(t)


def show_export():
    """`E` hotkey: pause, ask for a path, export this session, restore pause state."""
    was_paused = state.paused
    state.paused = True
    time.sleep(0.15)
    console.clear()
    console.print(Rule("[bold cyan]Export session[/]"))
    default_path = os.path.expanduser(f"~/duckdice-session-{state.session_id}.csv")
    console.print(f"  [dim]Default[/] [cyan]{default_path}[/]")
    console.print("  [dim]Enter keeps the default, 'back' cancels, '.json' switches format.[/]\n")
    try:
        raw = input("  Path: ").strip()
    except (EOFError, KeyboardInterrupt):
        raw = "back"
    if raw.lower() not in ("back", "cancel", "q", "quit"):
        path = raw or default_path
        try:
            n, fmt = _export_session(state.session_id, path)
            console.print(f"  [green]OK[/] Exported [bold]{n}[/] bets to [cyan]{escape(path)}[/] ({fmt.upper()})")
            logger.info("EXPORT: session=%d format=%s bets=%d path=%s",
                        state.session_id, fmt, n, path)
        except (OSError, ValueError, sqlite3.Error) as e:
            console.print(f"  [red]Export failed:[/] {escape(str(e))}")
        time.sleep(2)
    state.paused = was_paused


def show_tweak():
    """Modal runtime tweak (WolfBet v2.19.0): pause, read `param value`, apply, resume.

    'back' / empty / q cancels."""
    was_paused = state.paused
    state.paused = True
    time.sleep(0.15)

    console.clear()
    console.print(Rule("[bold cyan]Runtime tweak[/]"))
    _print_tweak_help()

    while True:
        console.print("\n[dim]Format: [/][cyan]param value[/]  [dim]|  'back' to cancel[/]")
        try:
            raw = input("  > ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not raw or raw.lower() in ("back", "q", "quit"):
            break
        parts = raw.split(maxsplit=1)
        if len(parts) < 2:
            console.print("  [red]Missing value.[/] Try: [cyan]delay 0.1[/]")
            continue
        param, value = parts[0].lower(), parts[1]
        param = _TWEAK_ALIAS.get(param, param)
        if param not in _TWEAK_PARAMS:
            console.print(f"  [red]Unknown param:[/] [cyan]{param}[/]")
            continue
        try:
            msgs = _apply_mutation({param: value})
        except (ValueError, TypeError) as e:
            console.print(f"  [red]Invalid value:[/] {e}")
            continue
        if param == "db_write_mode":
            _sync_writer_mode()
        for m in msgs:
            console.print(f"  [green]✓[/] {m}")
            logger.info("TWEAK: %s", m)
        time.sleep(2.0)
        break

    console.clear()
    state.paused = was_paused


def input_handler():
    while state.running or state.paused:
        ch = _getch().lower()
        if not ch:
            time.sleep(0.1)
            continue
        if ch in ("q", "\x03", "\x1c"):  # Q, Ctrl+C, Ctrl+backslash
            state.running  = False
            state.paused   = False
            state.status   = "Stopping: saving session..."
            logger.warning("SESSION END (user quit)  bets=%d  profit=%+.8f  balance=%.8f",
                        state.total_bets, state.profit, state.current_balance)
            _db_save_session()
        elif ch == "p":
            state.paused = True
            state.status = "PAUSED"
        elif ch == "r":
            state.paused = False
            state.status = "Resumed"
        elif ch == "f":
            # v1.10.0: faucet can't run with parallel lanes.
            refusal = _faucet_lanes_conflict(state.lanes_count, not state.faucet)
            if refusal:
                state.status = refusal
            else:
                state.faucet = not state.faucet
                state.status = f"Faucet mode: {'ON' if state.faucet else 'OFF'}"
        elif ch == "h":
            show_history()
        elif ch == "t":
            show_tweak()
        elif ch == "e":
            show_export()

# ══════════════════════════════════════════════════════════
#  SETUP WIZARD  (step-based, supports "back" and "none")
# ══════════════════════════════════════════════════════════
_BACK = object()   # sentinel

def _ask(prompt_text: str, default: str = "", choices: list = None) -> str:
    """input()-based prompt with Rich-colored label.
    Arrow keys / editing work normally.
    Type 'back' to go to the previous step."""
    hint = f" [bold yellow]{default}[/]" if default else ""
    console.print(f"  [bold cyan]>[/] {prompt_text}{hint}", end="")
    while True:
        try:
            raw = input(": ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            sys.exit(0)
        if raw.lower() == "back":
            return _BACK
        if not raw:
            if default:
                return default
            if choices:
                console.print(f"    [red]Choose from:[/] {', '.join(choices)}")
                console.print(f"  [bold cyan]>[/] {prompt_text}{hint}", end="")
                continue
            return default
        if choices and raw.lower() not in [c.lower() for c in choices]:
            console.print(f"    [red]Choose from:[/] {', '.join(choices)}")
            console.print(f"  [bold cyan]>[/] {prompt_text}{hint}", end="")
            continue
        return raw

def _ask_optional(prompt_text: str, current) -> str:
    """Like _ask but shows current value and accepts 'none'/'clear' to wipe it."""
    if current is not None:
        hint = f" [bold yellow]{current}[/]  [dim](type 'none' to clear)[/]"
    else:
        hint = " [dim]none[/]"
    console.print(f"  [bold cyan]>[/] {prompt_text}{hint}", end="")
    try:
        raw = input(": ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        sys.exit(0)
    if raw.lower() == "back":
        return _BACK
    if raw.lower() in ("none", "clear", "off", "disable", "0"):
        return ""
    if not raw:
        return str(current) if current is not None else ""
    return raw


def _build_one_rule():
    """Interactive builder for a single rule. Returns StrategyRule, _BACK, or None (done)."""
    console.print("  [bold cyan]── New Rule ──[/]")
    console.print("    [dim]Condition type:[/]")
    for k, name in COND_TYPES.items():
        label = {"sequence": "Sequence (streaks/counts)", "profit": "Profit / Loss / Balance",
                 "bet": "Bet properties"}.get(name, name)
        console.print(f"      [bold yellow][{k}][/] {label}")

    ct = _ask("  Condition type", choices=list(COND_TYPES.keys()))
    if ct is _BACK:
        return _BACK
    cond_type = COND_TYPES[ct]

    cond_field = ""
    cond_mode = ""
    cond_value = 0.0
    cond_trigger = ""

    if cond_type == "sequence":
        # Ask for mode
        console.print("    [dim]When should this fire?[/]")
        for k, (_, label) in SEQ_MODES.items():
            console.print(f"      [bold yellow][{k}][/] {label}")
        sm = _ask("  Sequence mode", choices=list(SEQ_MODES.keys()))
        if sm is _BACK:
            return _BACK
        cond_mode = SEQ_MODES[sm][0]

        # Ask for value N
        nv = _ask("  N value (number)", default="1")
        if nv is _BACK:
            return _BACK
        try:
            cond_value = float(nv)
        except ValueError:
            console.print("    [red]Invalid number[/]")
            return None

        # Ask for trigger (win/loss/bet)
        console.print("    [dim]On which event?[/]")
        for k, t in SEQ_TRIGGERS.items():
            console.print(f"      [bold yellow][{k}][/] {t}")
        st = _ask("  Event", choices=list(SEQ_TRIGGERS.keys()))
        if st is _BACK:
            return _BACK
        cond_trigger = SEQ_TRIGGERS[st]

    elif cond_type == "profit":
        # Ask for field
        console.print("    [dim]Check what?[/]")
        for k, name in PROFIT_FIELDS.items():
            console.print(f"      [bold yellow][{k}][/] {name}")
        pf = _ask("  Field", choices=list(PROFIT_FIELDS.keys()))
        if pf is _BACK:
            return _BACK
        cond_field = PROFIT_FIELDS[pf]

        # Ask for operator
        console.print("    [dim]Comparison:[/]")
        for k, (_, sym) in CMP_OPS.items():
            console.print(f"      [bold yellow][{k}][/] {sym}")
        op = _ask("  Operator", choices=list(CMP_OPS.keys()))
        if op is _BACK:
            return _BACK
        cond_mode = CMP_OPS[op][0]

        # Ask for value
        vl = _ask(f"  Value ({state.currency.upper()})", default="0")
        if vl is _BACK:
            return _BACK
        try:
            cond_value = float(vl)
        except ValueError:
            console.print("    [red]Invalid number[/]")
            return None

    elif cond_type == "bet":
        # Ask for field
        console.print("    [dim]Check what?[/]")
        for k, name in BET_FIELDS.items():
            console.print(f"      [bold yellow][{k}][/] {name}")
        bf = _ask("  Field", choices=list(BET_FIELDS.keys()))
        if bf is _BACK:
            return _BACK
        cond_field = BET_FIELDS[bf]

        # Ask for operator
        console.print("    [dim]Comparison:[/]")
        for k, (_, sym) in CMP_OPS.items():
            console.print(f"      [bold yellow][{k}][/] {sym}")
        op = _ask("  Operator", choices=list(CMP_OPS.keys()))
        if op is _BACK:
            return _BACK
        cond_mode = CMP_OPS[op][0]

        # Ask for value
        unit = "%" if cond_field == "winchance" else ("x" if cond_field == "payout" else "")
        vl = _ask(f"  Value{(' (' + unit + ')') if unit else ''}", default="0")
        if vl is _BACK:
            return _BACK
        try:
            cond_value = float(vl)
        except ValueError:
            console.print("    [red]Invalid number[/]")
            return None

    # ── Ask for action ──
    console.print("    [dim]Then do what?[/]")
    for k, (_, label) in RULE_ACTIONS.items():
        console.print(f"      [bold yellow][{k:>2}][/] {label}")
    ak = _ask("  Action", choices=list(RULE_ACTIONS.keys()))
    if ak is _BACK:
        return _BACK
    action = RULE_ACTIONS[ak][0]

    # Ask for action value if needed
    action_value = 0.0
    needs_value = action in ("increase_amount", "decrease_amount", "add_amount",
                             "deduct_amount", "set_amount", "set_winchance",
                             "increase_wc", "decrease_wc")
    if needs_value:
        if action in ("increase_amount", "decrease_amount", "increase_wc", "decrease_wc"):
            unit_hint = "%"
        elif action == "set_winchance":
            unit_hint = "% win chance"
        else:
            unit_hint = state.currency.upper()
        av = _ask(f"  Value ({unit_hint})", default="0")
        if av is _BACK:
            return _BACK
        try:
            action_value = float(av)
        except ValueError:
            console.print("    [red]Invalid number[/]")
            return None

    rule = StrategyRule(
        cond_type=cond_type, cond_field=cond_field, cond_mode=cond_mode,
        cond_value=cond_value, cond_trigger=cond_trigger,
        action=action, action_value=action_value,
    )
    rule.description = _describe_rule(rule)
    return rule


def _edit_one_rule(old: StrategyRule):
    """Edit an existing rule part-by-part. Returns updated StrategyRule, _BACK, or None."""
    # Work on a mutable copy
    r = StrategyRule.from_dict(old.to_dict())
    act_label = next((v[1] for v in RULE_ACTIONS.values() if v[0] == r.action), r.action)

    while True:
        # Show current rule parts as a numbered menu
        console.print()
        console.print(f"    [bold]{r.description}[/]")
        console.print()

        parts = []
        if r.cond_type == "sequence":
            mode_label = dict(every="Every N", every_streak="Every streak of N",
                              first_streak="First streak of N",
                              streak_above="Streak above N", streak_below="Streak below N").get(r.cond_mode, r.cond_mode)
            parts.append(("Condition",  r.cond_type.title()))
            parts.append(("Mode",       mode_label))
            parts.append(("N value",    str(int(r.cond_value))))
            parts.append(("Event",      r.cond_trigger))
        elif r.cond_type == "profit" or r.cond_type == "bet":
            op_sym = dict(gte=">=", gt=">", lte="<=", lt="<").get(r.cond_mode, r.cond_mode)
            parts.append(("Condition",  r.cond_type.title()))
            parts.append(("Field",      r.cond_field))
            parts.append(("Operator",   op_sym))
            parts.append(("Value",      str(r.cond_value)))

        act_label = next((v[1] for v in RULE_ACTIONS.values() if v[0] == r.action), r.action)
        parts.append(("Action",     act_label))
        if r.action_value:
            parts.append(("Action value", str(r.action_value)))

        for i, (label, val) in enumerate(parts, 1):
            console.print(f"      [bold yellow][{i}][/] {label:14s} [cyan]{val}[/]")
        save_n = len(parts) + 1
        replace_n = save_n + 1
        console.print(f"      [bold yellow][{save_n}][/] [green]Save changes[/]")
        console.print(f"      [bold yellow][{replace_n}][/] [yellow]Rebuild from scratch[/]")

        valid = [str(i) for i in range(1, replace_n + 1)]
        pick = _ask("    Edit which part?", default=str(save_n), choices=valid)
        if pick is _BACK:
            return _BACK
        pick = int(pick)

        if pick == save_n:
            r.description = _describe_rule(r)
            return r

        if pick == replace_n:
            console.print("    [dim]Building replacement rule...[/]")
            replacement = _build_one_rule()
            if replacement is _BACK:
                continue
            return replacement

        label = parts[pick - 1][0]

        # ── Edit the selected part ──
        if label == "Condition":
            console.print("      [dim]Change condition type:[/]")
            for k, name in COND_TYPES.items():
                tag = {"sequence": "Sequence", "profit": "Profit / Loss / Balance",
                       "bet": "Bet properties"}.get(name, name)
                console.print(f"        [bold yellow][{k}][/] {tag}")
            cur_key = next((k for k, v in COND_TYPES.items() if v == r.cond_type), "1")
            ct = _ask("      Type", default=cur_key, choices=list(COND_TYPES.keys()))
            if ct is _BACK:
                continue
            new_type = COND_TYPES[ct]
            if new_type != r.cond_type:
                # Type changed: reset related fields to defaults
                r.cond_type = new_type
                if new_type == "sequence":
                    r.cond_field = ""
                    r.cond_mode = "every"
                    r.cond_value = 1.0
                    r.cond_trigger = "win"
                elif new_type == "profit":
                    r.cond_field = "profit"
                    r.cond_mode = "gte"
                    r.cond_value = 0.0
                    r.cond_trigger = ""
                elif new_type == "bet":
                    r.cond_field = "amount"
                    r.cond_mode = "gte"
                    r.cond_value = 0.0
                    r.cond_trigger = ""

        elif label == "Mode":
            console.print("      [dim]Sequence mode:[/]")
            for k, (_, ml) in SEQ_MODES.items():
                console.print(f"        [bold yellow][{k}][/] {ml}")
            cur_key = next((k for k, v in SEQ_MODES.items() if v[0] == r.cond_mode), "1")
            sm = _ask("      Mode", default=cur_key, choices=list(SEQ_MODES.keys()))
            if sm is _BACK:
                continue
            r.cond_mode = SEQ_MODES[sm][0]

        elif label == "N value":
            nv = _ask("      N value", default=str(int(r.cond_value)))
            if nv is _BACK:
                continue
            try:
                r.cond_value = float(nv)
            except ValueError:
                console.print("      [red]Invalid number[/]")

        elif label == "Event":
            console.print("        [bold yellow][1][/] win  [bold yellow][2][/] loss  [bold yellow][3][/] bet")
            cur_key = {"win": "1", "loss": "2", "bet": "3"}.get(r.cond_trigger, "1")
            st = _ask("      Event", default=cur_key, choices=["1", "2", "3"])
            if st is _BACK:
                continue
            r.cond_trigger = SEQ_TRIGGERS[st]

        elif label == "Field":
            if r.cond_type == "profit":
                console.print("        [bold yellow][1][/] profit  [bold yellow][2][/] loss  [bold yellow][3][/] balance")
                cur_key = next((k for k, v in PROFIT_FIELDS.items() if v == r.cond_field), "1")
                pf = _ask("      Field", default=cur_key, choices=list(PROFIT_FIELDS.keys()))
                if pf is _BACK:
                    continue
                r.cond_field = PROFIT_FIELDS[pf]
            elif r.cond_type == "bet":
                for k, name in BET_FIELDS.items():
                    console.print(f"        [bold yellow][{k}][/] {name}")
                cur_key = next((k for k, v in BET_FIELDS.items() if v == r.cond_field), "1")
                bf = _ask("      Field", default=cur_key, choices=list(BET_FIELDS.keys()))
                if bf is _BACK:
                    continue
                r.cond_field = BET_FIELDS[bf]

        elif label == "Operator":
            for k, (_, sym) in CMP_OPS.items():
                console.print(f"        [bold yellow][{k}][/] {sym}")
            cur_key = next((k for k, v in CMP_OPS.items() if v[0] == r.cond_mode), "1")
            op = _ask("      Operator", default=cur_key, choices=list(CMP_OPS.keys()))
            if op is _BACK:
                continue
            r.cond_mode = CMP_OPS[op][0]

        elif label == "Value":
            vl = _ask("      Value", default=str(r.cond_value))
            if vl is _BACK:
                continue
            try:
                r.cond_value = float(vl)
            except ValueError:
                console.print("      [red]Invalid number[/]")

        elif label == "Action":
            console.print("      [dim]Change action:[/]")
            for k, (_, al) in RULE_ACTIONS.items():
                console.print(f"        [bold yellow][{k:>2}][/] {al}")
            cur_key = next((k for k, v in RULE_ACTIONS.items() if v[0] == r.action), "1")
            ak = _ask("      Action", default=cur_key, choices=list(RULE_ACTIONS.keys()))
            if ak is _BACK:
                continue
            new_action = RULE_ACTIONS[ak][0]
            if new_action != r.action:
                r.action = new_action
                r.action_value = 0.0  # reset value when action changes

        elif label == "Action value":
            av = _ask("      Action value", default=str(r.action_value))
            if av is _BACK:
                continue
            try:
                r.action_value = float(av)
            except ValueError:
                console.print("      [red]Invalid number[/]")


def setup_wizard():
    console.clear()
    console.print()
    console.print(Align.center(
        Panel(
            "[bold cyan]DuckDice AutoBot  v1.0[/]\n"
            "[dim]High-speed dice auto-bettor with live TUI dashboard[/]",
            box=box.DOUBLE, expand=False, padding=(1, 6), style="blue"
        )
    ))
    console.print()
    console.print("[dim]  Tips: arrow keys work  |  type 'back' for previous step  |  'none' to clear a value[/]")
    console.print()

    # ── Load saved config as defaults ─────────────────────
    has_saved = load_config(base_only=True)
    saved_key = state.api_key
    balances  = None
    available_bal = {}

    if has_saved and saved_key:
        console.print("[green]  Found saved config from last session:[/]")
        console.print(f"    [dim]Currency:[/]   [yellow]{state.currency.upper()}[/]")
        console.print(f"    [dim]Strategy:[/]   [yellow]{state.strategy}[/]")
        console.print(f"    [dim]Multiplier:[/] [yellow]{state.multiplier}x[/]")
        console.print(f"    [dim]Base bet:[/]   [yellow]{state.base_bet:.8f}[/]")
        console.print(f"    [dim]API key:[/]    [yellow]{saved_key[:8]}...{saved_key[-4:]}[/]")
        console.print()

    # ── Step functions ────────────────────────────────────
    def step_api_key():
        nonlocal balances, saved_key
        console.print(Rule("[bold cyan]Step 1 / 7: API Authentication[/]"))
        if saved_key:
            console.print(f"  Saved key: [yellow]{saved_key[:8]}...{saved_key[-4:]}[/]")
            v = _ask("Use saved API key? (y/n)", default="y", choices=["y", "n"])
            if v is _BACK:
                return False
            if v.lower() == "y":
                state.api_key = saved_key
            else:
                console.print("  [dim]Get your token from:[/] [underline]https://duckdice.io/settings[/]")
                v = _ask("Paste your DuckDice API key")
                if v is _BACK:
                    return False
                state.api_key = v
                saved_key = v
        else:
            console.print("  [dim]Get your token from:[/] [underline]https://duckdice.io/settings[/]")
            v = _ask("Paste your DuckDice API key")
            if v is _BACK:
                return False
            state.api_key = v
            saved_key = v

        console.print("  [dim]Testing connection...[/]")
        try:
            balances = api_get_balances()
            console.print("[green]  Connected![/]\n")
        except Exception as e:
            detail = f": {_redact(e)}" if APP_ENV != "production" else ""
            console.print(f"[red]  Connection failed{detail}.[/]")
            console.print("[yellow]  Check your API key and try again.[/]\n")
            state.api_key = ""
            saved_key = ""
            return False
        return True

    def step_currency():
        nonlocal available_bal
        console.print(Rule("[bold cyan]Step 2 / 7: Currency[/]"))
        if balances:
            console.print("  [dim]Your balances:[/]")
            for b in balances:
                amt = float(b["amount"])
                available_bal[b["currency"]] = amt
                faucet = float(b.get("faucet_amount", 0))
                if amt > 0 or faucet > 0:
                    line = f"    [yellow]{b['currency'].upper():8s}[/] {amt:.8f}"
                    if faucet > 0:
                        line += f"  [dim](faucet: {faucet:.8f})[/]"
                    console.print(line)
            console.print()

        v = _ask("Select currency", default=state.currency, choices=CURRENCIES)
        if v is _BACK:
            return False
        state.currency = v.lower()
        bal = available_bal.get(state.currency, 0.0)
        state.start_balance   = bal
        state.current_balance = bal
        state.highest_balance = bal
        state.lowest_balance  = bal
        console.print(f"  [green]Balance: {bal:.8f} {state.currency.upper()}[/]\n")
        return True

    def step_bet_config():
        console.print(Rule("[bold cyan]Step 3 / 7: Bet Configuration[/]"))
        console.print("  [dim]Game: Dice (Original Dice on DuckDice)[/]\n")

        v = _ask("Bet direction", default=state.rule, choices=["over", "under"])
        if v is _BACK:
            return False
        state.rule = v.lower()

        console.print()
        console.print("  [dim]Multiplier examples (99% RTP, 1% house edge):[/]")
        for mult, chance in [(1.5, 66.0), (1.98, 50.0), (2.0, 49.5), (3.0, 33.0), (9.9, 10.0)]:
            console.print(f"    [yellow]{mult:5.2f}x[/]  →  ~{chance:.0f}% win")
        console.print()

        while True:
            v = _ask("Multiplier", default=str(state.multiplier))
            if v is _BACK:
                return False
            try:
                m = float(v)
            except ValueError:
                console.print("    [red]Enter a valid number[/]")
                continue
            if m < 1.01:
                console.print("    [red]Multiplier must be at least 1.01[/]")
                continue
            state.multiplier = m
            break
        win_chance = 99.0 / state.multiplier
        # DuckDice: chance = win probability directly (same for both high/low)
        state.bet_value = round(win_chance, 2)
        console.print(f"    [dim]→ Win chance:[/] [yellow]{state.bet_value}%[/]  [dim]Direction:[/] [yellow]{'High' if state.rule == 'over' else 'Low'}[/]\n")

        v = _ask(f"Base bet amount ({state.currency.upper()})", default=str(state.base_bet))
        if v is _BACK:
            return False
        state.base_bet    = float(v)
        state.current_bet = state.base_bet
        return True

    def step_strategy():
        console.print(Rule("[bold cyan]Step 4 / 7: Betting Strategy[/]"))
        for k, (name, desc) in STRATEGIES.items():
            console.print(f"    [bold yellow][{k}][/] [cyan]{name:20s}[/]  [dim]{desc}[/]")
        console.print()

        v = _ask("Select strategy", default=state.strategy_key, choices=list(STRATEGIES.keys()))
        if v is _BACK:
            return False
        state.strategy_key = v
        state.strategy     = STRATEGIES[v][0]

        # ── Strategy parameter editing ──
        if v in ("2", "3", "5", "6", "7"):
            console.print()
            # Set sensible defaults based on strategy if coming from a different one
            if v in ("2", "6", "7"):  # loss-based strategies
                console.print(f"  [dim]On loss: multiply bet by[/] [yellow]{state.loss_mult}x[/]")
                lm = _ask("  Loss multiplier", default=str(state.loss_mult))
                if lm is _BACK:
                    return False
                try:
                    state.loss_mult = float(lm)
                except ValueError:
                    pass
            if v in ("3", "5"):  # win-based strategies
                console.print(f"  [dim]On win: multiply bet by[/] [yellow]{state.win_mult}x[/]")
                wm = _ask("  Win multiplier", default=str(state.win_mult))
                if wm is _BACK:
                    return False
                try:
                    state.win_mult = float(wm)
                except ValueError:
                    pass
            console.print()

        if v == "6":
            console.print("  [bold cyan]WolfRider[/]: your dedicated strategy:")
            console.print("    [green]• On win:[/]  reset to base bet")
            console.print(f"    [green]• On loss:[/] multiply by {state.loss_mult}x")
            console.print("    [green]• Switch over/under[/] on every 2nd, 6th, and 9th bet")
            console.print()

        elif v == "7":
            console.print()
            console.print("  [bold cyan]Delay Martingale[/]: flat bet through the first N")
            console.print("  consecutive losses, then start doubling.")
            console.print()
            d = _ask("  Losses before doubling starts", default=str(state.delay_martin_threshold))
            if d is _BACK:
                return False
            state.delay_martin_threshold = int(d)
            console.print(f"    [green]→ Flat for {state.delay_martin_threshold} losses, then Martingale[/]\n")

        elif v == "8":
            console.print()
            console.print("  [bold cyan]Rule-Based Strategy[/]: build custom conditions & actions")
            console.print("  [dim]Each rule: IF <condition> THEN <action>[/]")
            console.print()

            # Rule management loop
            while True:
                if state.custom_rules:
                    console.print(f"  [yellow]Current rules ({len(state.custom_rules)}):[/]")
                    for i, r in enumerate(state.custom_rules, 1):
                        console.print(f"    [dim]{i}.[/] {r.description}")
                    console.print()
                    console.print("    [bold yellow][1][/] Add rule   [bold yellow][2][/] Edit rule   [bold yellow][3][/] Delete rule   [bold yellow][4][/] Clear all   [bold yellow][5][/] Continue")
                    v2 = _ask("  Select", default="5", choices=["1", "2", "3", "4", "5"])
                    if v2 is _BACK:
                        return False

                    if v2 == "5":
                        break

                    elif v2 == "1":
                        rule = _build_one_rule()
                        if rule is _BACK:
                            continue
                        if rule is not None:
                            state.custom_rules.append(rule)
                            console.print(f"    [green]✓ Rule {len(state.custom_rules)}:[/] {rule.description}\n")

                    elif v2 == "2":
                        if len(state.custom_rules) == 1:
                            idx = 0
                        else:
                            en = _ask(f"  Rule # to edit (1-{len(state.custom_rules)})")
                            if en is _BACK:
                                continue
                            try:
                                idx = int(en) - 1
                                if not (0 <= idx < len(state.custom_rules)):
                                    console.print("    [red]Invalid rule number[/]")
                                    continue
                            except ValueError:
                                console.print("    [red]Enter a number[/]")
                                continue
                        old = state.custom_rules[idx]
                        console.print(f"    [dim]Editing:[/] {old.description}")
                        replacement = _edit_one_rule(old)
                        if replacement is _BACK:
                            continue
                        if replacement is not None:
                            state.custom_rules[idx] = replacement
                            console.print(f"    [green]✓ Updated:[/] {replacement.description}\n")

                    elif v2 == "3":
                        if len(state.custom_rules) == 1:
                            idx = 0
                        else:
                            dn = _ask(f"  Rule # to delete (1-{len(state.custom_rules)})")
                            if dn is _BACK:
                                continue
                            try:
                                idx = int(dn) - 1
                                if not (0 <= idx < len(state.custom_rules)):
                                    console.print("    [red]Invalid rule number[/]")
                                    continue
                            except ValueError:
                                console.print("    [red]Enter a number[/]")
                                continue
                        removed = state.custom_rules.pop(idx)
                        console.print(f"    [red]Deleted:[/] {removed.description}\n")

                    elif v2 == "4":
                        state.custom_rules = []
                        console.print("    [yellow]All rules cleared.[/]\n")

                else:
                    # No existing rules: go straight to builder
                    console.print("  [dim]No rules yet. Let's build some.[/]\n")
                    rule = _build_one_rule()
                    if rule is _BACK:
                        return False
                    if rule is not None:
                        state.custom_rules.append(rule)
                        console.print(f"    [green]✓ Rule {len(state.custom_rules)}:[/] {rule.description}\n")
                    else:
                        break

            if state.custom_rules:
                state.custom_rules_text = json.dumps([r.to_dict() for r in state.custom_rules])
                console.print(f"  [bold green]→ {len(state.custom_rules)} rule(s) configured[/]\n")
            else:
                console.print("  [yellow]No rules configured: will use Flat bet.[/]\n")

        console.print()
        return True

    def step_stop_conditions():
        console.print(Rule("[bold cyan]Step 5 / 7: Stop Conditions[/]"))
        console.print("  [dim]Enter to keep current  |  'none' to clear  |  'back' for previous step[/]\n")

        v = _ask_optional(f"Stop when profit reaches ({state.currency.upper()})", state.max_profit)
        if v is _BACK:
            return False
        state.max_profit = float(v) if v else None

        v = _ask_optional(f"Stop when loss exceeds ({state.currency.upper()})", state.max_loss)
        if v is _BACK:
            return False
        state.max_loss = float(v) if v else None

        v = _ask_optional("Stop after N bets", state.max_bets)
        if v is _BACK:
            return False
        state.max_bets = int(v) if v else None

        v = _ask_optional("Stop after N wins", state.max_wins)
        if v is _BACK:
            return False
        state.max_wins = int(v) if v else None

        v = _ask_optional(f"Stop if balance drops below ({state.currency.upper()})", state.stop_on_balance)
        if v is _BACK:
            return False
        state.stop_on_balance = float(v) if v else None

        console.print("\n  [bold]Profit-based bet increment[/] [dim]- auto-raise base bet as profit grows[/]")
        v = _ask_optional(f"Profit threshold to trigger increment ({state.currency.upper()})", state.profit_threshold)
        if v is _BACK:
            return False
        state.profit_threshold = float(v) if v else None

        v = _ask_optional(f"Increment amount to add to base bet ({state.currency.upper()})", state.profit_increment)
        if v is _BACK:
            return False
        state.profit_increment = float(v) if v else None

        # v1.12.0 (WolfBet v2.37.0): session (default) or run-wide measurement.
        if state.profit_threshold and state.profit_increment:
            v = _ask("Profit increment scope: (s)ession or (r)un",
                     default="r" if state.profit_increment_scope == "run" else "s",
                     choices=["s", "r"])
            if v is _BACK:
                return False
            state.profit_increment_scope = "run" if v == "r" else "session"

        # init milestone
        if state.profit_threshold:
            state.next_profit_milestone = state.profit_threshold

        console.print()
        return True

    def step_advanced_tuning():
        """v1.9.0: optional session tuning (WolfBet v2.18.0 Step 5b): recurring, streak
        reset, basebet_pct, streak delays, milestones. No pipeline (N/A)."""
        console.print(Rule("[bold cyan]Step 5b / 7: Advanced session tuning (optional)[/]"))
        has_any = (state.recurring or state.streak_reset_losses or state.basebet_pct
                   or state.streak_delay_loss[0] or state.streak_delay_win[0]
                   or state.streak_delay_bets[0] or state.streakbet_loss[0])
        gate = _ask("Configure advanced tuning? (y/N)", default="y" if has_any else "n",
                    choices=["y", "n"])
        if gate is _BACK:
            return False
        if gate.lower() != "y":
            console.print()
            return True

        console.print("  [dim]Enter to keep current  |  'none' to clear  |  'back' for previous step[/]\n")

        rec = _ask("Recurring restart on non-loss stop? (y/N)",
                   default="y" if state.recurring else "n", choices=["y", "n"])
        if rec is _BACK:
            return False
        state.recurring = (rec.lower() == "y")

        v = _ask_optional("Pause between recurring cycles in seconds (0 = back-to-back)",
                          state.recurring_delay if state.recurring_delay > 0 else None)
        if v is _BACK:
            return False
        try:
            state.recurring_delay = max(0.0, min(float(RECURRING_DELAY_MAX), float(v))) if v else 0.0
        except ValueError:
            state.recurring_delay = 60.0

        v = _ask_optional("Restart session on first win after N losses in a row (blank/none = off)",
                          state.streak_reset_losses or None)
        if v is _BACK:
            return False
        try:
            state.streak_reset_losses = max(1, int(v)) if v else 0
        except ValueError:
            state.streak_reset_losses = 0
        if state.streak_reset_losses:
            v = _ask_optional("Pause before streak-reset restart in seconds",
                              state.streak_reset_delay if state.streak_reset_delay > 0 else None)
            if v is _BACK:
                return False
            try:
                state.streak_reset_delay = (max(0.0, min(float(RECURRING_DELAY_MAX), float(v)))
                                            if v else 0.0)
            except ValueError:
                state.streak_reset_delay = 600.0

        v = _ask_optional("Base bet as % of balance (0-1, blank/none to disable)",
                          state.basebet_pct or None)
        if v is _BACK:
            return False
        try:
            state.basebet_pct = float(v) if v else 0.0
        except ValueError:
            state.basebet_pct = 0.0

        for attr, prompt in [
            ("streak_delay_loss", "Streak delay on losses (format 'N:sec')"),
            ("streak_delay_win",  "Streak delay on wins (format 'N:sec')"),
            ("streak_delay_bets", "Streak delay every N bets (format 'N:sec')"),
            ("streakbet_loss",    "Streakbet loss reduction (format 'N:multiplier')"),
        ]:
            cur = getattr(state, attr)
            raw = _ask_optional(prompt, f"{cur[0]}:{cur[1]:g}" if cur[0] > 0 else None)
            if raw is _BACK:
                return False
            setattr(state, attr, parse_streak_delay(raw))   # (0, 0.0) on empty / malformed

        v = _ask_optional("Milestone every N bets (default 100)", state.milestone_bets or 100)
        if v is _BACK:
            return False
        try:
            state.milestone_bets = int(v) if v else 100
        except ValueError:
            state.milestone_bets = 100

        for attr, prompt in [("milestone_wins",   "Milestone every N wins"),
                             ("milestone_losses", "Milestone every N losses")]:
            v = _ask_optional(prompt, getattr(state, attr) or None)
            if v is _BACK:
                return False
            try:
                setattr(state, attr, int(v) if v else 0)
            except ValueError:
                setattr(state, attr, 0)

        v = _ask_optional(f"Milestone every {state.currency.upper()} profit crossed",
                          state.milestone_profit or None)
        if v is _BACK:
            return False
        try:
            state.milestone_profit = float(v) if v else 0.0
        except ValueError:
            state.milestone_profit = 0.0

        console.print()
        return True

    def step_preset():
        console.print(Rule("[bold cyan]Step 6 / 7: Presets[/]"))
        presets = list_presets()
        if presets:
            console.print("  [dim]Saved presets:[/]")
            for name, data in presets.items():
                console.print(f"    [yellow]{name}[/]  [dim]→ {data.get('strategy', '?')} on {data.get('currency', '?').upper()}[/]")
            console.print()

        v = _ask("Save current config as preset? (name or 'skip')", default="skip")
        if v is _BACK:
            return False
        if v.lower() != "skip":
            try:
                save_preset(v)
                console.print(f"  [green]Saved preset '{v.strip().lower()}'[/]\n")
            except ValueError as e:
                console.print(f"  [red]{e}[/]\n")
        else:
            console.print()
        return True

    def step_confirm():
        console.print(Rule("[bold green]Step 7 / 7: Review & Confirm[/]"))
        rows = [
            ("Currency",        f"{state.currency.upper()}"),
            ("Balance",         f"{state.start_balance:.8f}"),
            ("Rule",            state.rule),
            ("Multiplier",      f"{state.multiplier}x  (win chance {99/state.multiplier:.2f}%)"),
            ("Bet value",       str(state.bet_value)),
            ("Base bet",        f"{state.base_bet:.8f} {state.currency.upper()}"),
            ("Strategy",        state.strategy),
        ]
        if state.strategy_key == "6":
            rows.append(("Switching",   "over/under on bet 2, 6, 9 multiples"))
        if state.strategy_key == "7":
            rows.append(("Delay",       f"flat for {state.delay_martin_threshold} losses"))
        if state.strategy_key == "8" and state.custom_rules:
            rows.append(("Rules",       f"{len(state.custom_rules)} custom rule(s)"))
        rows += [
            ("Max profit",      str(state.max_profit) if state.max_profit else "-"),
            ("Max loss",        str(state.max_loss)   if state.max_loss   else "-"),
            ("Max bets",        str(state.max_bets)   if state.max_bets   else "Unlimited"),
            ("Max wins",        str(state.max_wins)   if state.max_wins   else "Unlimited"),
            ("Min balance",     str(state.stop_on_balance) if state.stop_on_balance else "-"),
            ("Profit increment", f"+{state.profit_increment:.8f} every {state.profit_threshold} profit"
                if state.profit_increment and state.profit_threshold else "-"),
            ("Increment scope",  state.profit_increment_scope if state.profit_increment and state.profit_threshold else "-"),
        ]
        for k, val in rows:
            console.print(f"  [dim]{k:18s}[/] [yellow]{val}[/]")

        # Show rule details for strategy 8
        if state.strategy_key == "8" and state.custom_rules:
            console.print()
            for i, r in enumerate(state.custom_rules, 1):
                console.print(f"    [dim]{i}.[/] [green]{r.description}[/]")

        risky = _check_risky_config()
        if risky:
            console.print()
            console.print(Panel(
                "\n".join(f"• {w}" for w in risky)
                + "\n\n[dim]These are safety hints, not blockers. Press y to proceed anyway.[/]",
                title="⚠️  Heads-up: review before starting", border_style="yellow"))

        console.print()
        console.print("[bold red]  WARNING: Real money will be wagered. Bet responsibly.[/]")
        console.print()

        v = _ask("Start auto-betting? (y/n/back)", default="n", choices=["y", "n", "back"])
        if v is _BACK or v.lower() == "back":
            return False
        if v.lower() != "y":
            console.print("[yellow]Aborted.[/]")
            sys.exit(0)

        save_config()
        console.print(f"[dim]  Config saved to {CONFIG_PATH}[/]\n")
        return True

    # ── Run steps with back navigation ────────────────────
    steps = [step_api_key, step_currency, step_bet_config, step_strategy,
             step_stop_conditions, step_advanced_tuning, step_preset, step_confirm]
    i = 0
    while i < len(steps):
        ok = steps[i]()
        if ok:
            i += 1
        else:
            i = max(0, i - 1)

# ══════════════════════════════════════════════════════════
#  PRINT SESSION SUMMARY
# ══════════════════════════════════════════════════════════
# ===========================================================
#  EXPORT + BACKTEST  (wolfbet v2.20.0 / v2.21.0)
# ===========================================================
def _read_session(session_id: int) -> dict | None:
    conn = _db_conn()
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
    finally:
        conn.close()
    return dict(row) if row else None


def _read_bets(session_id: int) -> list:
    conn = _db_conn()
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT * FROM bets WHERE session_id = ? ORDER BY id",
                            (session_id,)).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def _latest_session_id() -> int:
    conn = _db_conn()
    try:
        row = conn.execute("SELECT MAX(id) FROM sessions").fetchone()
    finally:
        conn.close()
    return int(row[0]) if row and row[0] else 0


def _export_session(session_id: int, path: str) -> tuple:
    """Write a session and its bets to `path` (mode 0600). Returns (bet_count, format).

    A `.json` path writes {"session", "bets"}; anything else writes CSV with
    the session as leading `# key: value` lines. Raises ValueError when the
    session does not exist.
    """
    path = os.path.expanduser(path)
    fmt = "json" if path.lower().endswith(".json") else "csv"
    session = _read_session(session_id)
    if not session:
        raise ValueError(f"Session #{session_id} not found")
    bets = _read_bets(session_id)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", newline="") as f:
        if fmt == "json":
            json.dump({"session": session, "bets": bets}, f, indent=2, default=str)
        else:
            for k, v in session.items():
                f.write(f"# {k}: {v}\n")
            if bets:
                w = csv.DictWriter(f, fieldnames=list(bets[0].keys()))
                w.writeheader()
                w.writerows(bets)
    return len(bets), fmt


def _simulate_bet_outcome(rng) -> dict:
    """One virtual dice bet at the current bet size, in api_place_bet's shape.

    The bet's win chance is bet_value percent (the `chance` field) and rule
    "over" is isHigh. The roll is a 0-100 percent roll, not duckdice's own
    number scale: "over" wins above 100 minus the chance, "under" below the
    chance. A win pays bet x (multiplier - 1).
    """
    amount, chance, mult = state.current_bet, state.bet_value, state.multiplier
    roll = rng.random() * 100.0
    won = roll > 100.0 - chance if state.rule == "over" else roll < chance
    profit = amount * (mult - 1) if won else -amount
    return {"bet": {"state": "win" if won else "loss", "amount": amount, "profit": profit,
                    "result_value": roll, "bet_value": chance, "multiplier": mult},
            "userBalance": {"amount": state.current_balance + profit}}


def _replay_bets_from_db(session_id: int):
    """Yield a stored session's outcomes, sized and paid by the current strategy."""
    saved = _read_bets(session_id)
    if not saved:
        raise ValueError(f"Session #{session_id} has no bets to replay")

    def _gen():
        for hist in saved:
            amount = state.current_bet
            won = hist.get("state") == "win"
            profit = amount * (state.multiplier - 1) if won else -amount
            yield {"bet": {"state": "win" if won else "loss", "amount": amount,
                           "profit": profit, "result_value": hist.get("result_value") or 0.0,
                           "bet_value": state.bet_value, "multiplier": state.multiplier},
                   "userBalance": {"amount": state.current_balance + profit}}
    return _gen()


def backtest_loop(source, progress_every: int = 100) -> None:
    """Run the strategy over `source` with no API call and no DB write.

    Uses the live loop's stop check, outcome bookkeeping, WolfRider switch,
    rules, milestones and next-bet code. A stop ends the backtest (no
    recurring restart).
    """
    for result in source:
        if not state.running:
            break
        _hybrid_step()
        stop, reason = should_stop()
        if stop:
            state.status = f"[BACKTEST] STOPPED: {reason}"
            break
        bet = result["bet"]
        bet_state = bet["state"]
        with state.lock:
            _record_bet_outcome(bet_state, float(bet["amount"]), float(bet["profit"]),
                                float(result["userBalance"]["amount"]))
        if _active_strategy_key() == "6":
            wolfrider_switch()
        if _active_strategy_key() == "8" and state.custom_rules:
            apply_rules(bet_state)
        _check_milestone(bet_state)
        state.current_bet = _next_bet_after(bet_state)
        state.status = (f"[BACKTEST] bet {state.total_bets}: {bet_state}  "
                        f"bal {state.current_balance:.8f}  p/l {state.profit:+.8f}")
        if progress_every > 0 and state.total_bets % progress_every == 0:
            console.print(f"  [dim]BACKTEST[/] {state.total_bets} bets  "
                          f"W:{state.wins} L:{state.losses}  P/L: {state.profit:+.8f}  "
                          f"bal: {state.current_balance:.8f}")


def _reset_backtest_session() -> None:
    """In-memory session on a 1.0 sandbox balance; nothing is written to the DB."""
    s = state
    s.session_id, s.session_start = -1, time.time()
    s.running, s.paused, s.status = True, False, ""
    s.total_bets = s.wins = s.losses = 0
    s.profit = s.wagered = 0.0
    s.current_streak = s.max_win_streak = s.max_loss_streak = s.last_broken_loss_streak = 0
    s.highest_bet = s.highest_win = s.biggest_loss = 0.0
    s.start_balance = s.current_balance = s.highest_balance = s.lowest_balance = 1.0
    s.current_bet = s.base_bet
    s.dalembert_unit = s.paroli_count = 0
    s._last_profit_milestone = 0.0
    s.next_profit_milestone = s.profit_threshold or 0.0
    s.profit_increment_scope = "session"
    s.lanes_count, s.lane_split = 1, "none"


def _run_backtest(args) -> int:
    """--backtest: load a preset / the saved config / defaults, then simulate or replay."""
    console.print("[bold cyan]BACKTEST MODE[/]  [dim]no API calls, no real balance at risk[/]\n")
    init_db()
    if args.preset:
        if not load_preset(args.preset):
            console.print(f"[red]Preset '{escape(args.preset)}' not found.[/]")
            return 1
        console.print(f"  [dim]Loaded preset:[/] [cyan]{escape(args.preset)}[/]")
    elif load_config():
        console.print(f"  [dim]Loaded saved config from[/] [cyan]{CONFIG_PATH}[/]")
    else:
        console.print("  [dim]Using backtest defaults (Martingale, 2.01x, over).[/]")
    _reset_backtest_session()
    if state.custom_rules_text:
        state.custom_rules = _load_rules_from_text(state.custom_rules_text)

    if args.replay_session:
        try:
            source = _replay_bets_from_db(args.replay_session)
        except ValueError as e:
            console.print(f"[red]{escape(str(e))}[/]")
            return 1
        console.print(f"  [dim]Replaying session[/] [cyan]#{args.replay_session}[/]\n")
        n = 1000
    else:
        n = args.simulate or 1000
        rng = random.Random(args.seed)
        seed_str = f"seed={args.seed}" if args.seed is not None else "seed=system-entropy"
        console.print(f"  [dim]Simulating[/] [cyan]{n}[/] [dim]bets with[/] [cyan]{seed_str}[/]\n")
        source = (_simulate_bet_outcome(rng) for _ in range(n))

    console.print(f"  [dim]Strategy:[/] [bold]{escape(state.strategy)}[/]  "
                  f"[dim]base_bet:[/] {state.base_bet:.8f}  "
                  f"[dim]chance:[/] {state.bet_value}%  [dim]payout:[/] {state.multiplier}x  "
                  f"[dim]rule:[/] {state.rule}" + ("  [dim](faucet: virtual, no real faucet balance)[/]" if state.faucet else "") + "\n")
    backtest_loop(source, progress_every=max(100, n // 20))
    if state.status.startswith("[BACKTEST] bet"):
        state.status = f"[BACKTEST] complete: {state.total_bets} bets"
    _print_summary()
    return 0


def cmd_export(path: str, session_id: int | None = None) -> int:
    """--export: write one session (default: the latest) to PATH."""
    init_db()
    sid = session_id or _latest_session_id()
    if sid <= 0:
        console.print("[red]No sessions in the DB yet.[/]")
        return 1
    try:
        n, fmt = _export_session(sid, path)
    except (OSError, ValueError, sqlite3.Error) as e:
        console.print(f"[red]Export failed:[/] {escape(str(e))}")
        if "not found" in str(e).lower():
            console.print("[dim]  Tip: run `duckdice.py --stats` to see recent session IDs.[/]")
        return 1
    console.print(f"[green]OK[/] Exported [bold]{n}[/] bets from session #{sid} -> "
                  f"[cyan]{escape(os.path.expanduser(path))}[/] ({fmt.upper()})")
    return 0


def _print_summary():
    console.print()
    console.print(Rule("[bold cyan]Session Complete[/]"))
    console.print()
    # Finalize the current second/minute counters so peak/low are accurate
    if state._bets_this_sec > 0:
        state.peak_bps = max(state.peak_bps, state._bets_this_sec)
        state.low_bps = min(state.low_bps, state._bets_this_sec)
    if state._bets_this_min > 0:
        state.peak_bpm = max(state.peak_bpm, state._bets_this_min)
        state.low_bpm = min(state.low_bpm, state._bets_this_min)

    lo_bps = int(state.low_bps) if state.low_bps != float("inf") else 0
    lo_bpm = int(state.low_bpm) if state.low_bpm != float("inf") else 0

    pairs = [
        ("Session ID",      str(state.session_id)),
        ("Stop reason",     escape(state.status) if state.status else "-"),
        ("Total Bets",      str(state.total_bets)),
        ("Wins / Losses",   f"{state.wins} / {state.losses}"),
        ("Win Rate",        f"{state.wins/state.total_bets*100:.1f}%" if state.total_bets else "-"),
        ("Profit",          f"{state.profit:+.8f} {state.currency.upper()}"),
        ("Start Balance",   f"{state.start_balance:.8f} {state.currency.upper()}"),
        ("Final Balance",   f"{state.current_balance:.8f} {state.currency.upper()}"),
        ("Streaks",         f"W+{state.max_win_streak}  L-{state.max_loss_streak}"),
        ("Best Win",        f"+{state.highest_win:.8f}"),
        ("Worst Loss",      f"-{state.biggest_loss:.8f}"),
        ("Speed",           f"{state.bets_per_second:.1f}/s  {state.bets_per_minute:.0f}/m  "
                            f"Range: {lo_bps}-{int(state.peak_bps)}/s  "
                            f"{lo_bpm}-{int(state.peak_bpm)}/m"),
    ]
    for k, v in pairs:
        sty = "green" if ("profit" in k.lower() and state.profit >= 0) else (
              "red"   if ("profit" in k.lower() and state.profit <  0) else "white")
        console.print(f"  [dim]{k:18s}[/] [{sty}]{v}[/]")
    console.print()

# ══════════════════════════════════════════════════════════
#  --monitor COMMAND  (attach live TUI to running daemon)
# ══════════════════════════════════════════════════════════
def _monitor_read_state():
    """Read daemon state file and return dict, or None if not running."""
    if not os.path.exists(STATE_PATH):
        return None
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except Exception:
        return None

def _monitor_get_pid(d: dict) -> int:
    """Get daemon PID and verify it's alive."""
    pid = d.get("pid", 0)
    if pid:
        try:
            os.kill(pid, 0)
            return pid
        except OSError:
            pass
    return 0

def _monitor_get_recent_bets(session_id: int, limit: int) -> list:
    """Fetch recent bets from DB for the monitor view."""
    if not os.path.exists(DB_PATH):
        return []
    try:
        conn = _db_conn()
        rows = conn.execute("""
            SELECT id, substr(timestamp,1,19), amount, result_value, state, profit, balance_after
            FROM bets WHERE session_id=? ORDER BY id DESC LIMIT ?
        """, (session_id, limit)).fetchall()
        conn.close()
        result = []
        for r in rows:
            result.append({
                "n": r[0], "time": (r[1] or "")[11:],
                "amt": r[2] or 0, "roll": r[3] or 0,
                "state": r[4] or "lose", "pnl": r[5] or 0,
                "bal": r[6] or 0,
            })
        return result  # newest first
    except Exception:
        return []

def _pct_color(pct: float) -> str:
    if pct >= 95:
        return "bold_red"
    if pct >= 80:
        return "yellow"
    return "green"


def _build_config_progress_row(d: dict) -> str:
    """Row 6: live config-progress summary (v1.5.0)."""
    segments = []

    profit_threshold = d.get("profit_threshold")
    profit_increment = d.get("profit_increment")
    if profit_threshold and profit_increment is not None:
        # v1.7.0: progress inside the current bump window (WolfBet v2.30.1 / v2.30.7):
        # the bump code's next_profit_milestone, one threshold unit wide.
        # v1.12.0: run scope measures the run total instead of the session profit.
        run_scope = d.get("profit_increment_scope") == "run"
        threshold = float(profit_threshold)
        next_ms = float(d.get("next_profit_milestone") or threshold)
        profit  = float((d.get("run_profit_total") if run_scope else d.get("profit")) or 0.0)
        window_start = max(0.0, next_ms - threshold)
        window_progress = max(0.0, profit - window_start)
        pct = min(100.0, window_progress / threshold * 100)
        segments.append(
            f"{_a('dim','RunMs' if run_scope else 'Ms')} "
            f"{_a(_pct_color(pct), f'+{window_progress:.8f}/{threshold:.8f} ({pct:.0f}%)')}"
        )

    max_profit = d.get("max_profit")
    if max_profit is not None:
        profit = float(d.get("profit", 0.0) or 0.0)
        pct = max(0.0, min(100.0, (profit / float(max_profit) * 100) if max_profit else 0.0))
        segments.append(
            f"{_a('dim','MaxP')} "
            f"{_a(_pct_color(pct), f'+{max(0.0, profit):.8f}/{float(max_profit):.8f} ({pct:.0f}%)')}"
        )

    max_loss = d.get("max_loss")
    if max_loss is not None:
        profit = float(d.get("profit", 0.0) or 0.0)
        loss_target = abs(float(max_loss))
        loss_now = abs(profit) if profit < 0 else 0.0
        pct = max(0.0, min(100.0, (loss_now / loss_target * 100) if loss_target > 0 else 0.0))
        color = _pct_color(pct) if profit < 0 else "dim"
        segments.append(
            f"{_a('dim','MaxL')} "
            f"{_a(color, f'-{loss_now:.8f}/-{loss_target:.8f} ({pct:.0f}%)')}"
        )

    max_bets = d.get("max_bets")
    if max_bets is not None:
        total = int(d.get("total_bets", 0) or 0)
        pct = max(0.0, min(100.0, (total / int(max_bets) * 100) if max_bets else 0.0))
        segments.append(
            f"{_a('dim','MaxB')} "
            f"{_a(_pct_color(pct), f'{total}/{int(max_bets)} ({pct:.0f}%)')}"
        )

    max_wins = d.get("max_wins")
    if max_wins is not None:
        wins = int(d.get("wins", 0) or 0)
        pct = max(0.0, min(100.0, (wins / int(max_wins) * 100) if max_wins else 0.0))
        segments.append(
            f"{_a('dim','MaxW')} "
            f"{_a(_pct_color(pct), f'{wins}/{int(max_wins)} ({pct:.0f}%)')}"
        )

    floor = d.get("stop_on_balance")
    if floor is not None:
        bal = float(d.get("current_balance", 0.0) or 0.0)
        color = "yellow" if bal <= float(floor) * 1.05 else "dim"
        segments.append(
            f"{_a('dim','MinBal')} {_a(color, f'{bal:.8f}/{float(floor):.8f}')}"
        )

    if d.get("recurring"):
        delay = int(d.get("recurring_delay_sec", 0) or 0)
        segments.append(f"{_a('dim','Rec')} {_a('cyan', f'on({delay}s)')}")

    sr_n = int(d.get("streak_reset_losses") or 0)
    if sr_n:
        sr_delay = int(d.get("streak_reset_delay_sec", 0) or 0)
        segments.append(f"{_a('dim','SR')} {_a('cyan', f'{sr_n}L→{sr_delay}s')}")

    if not segments:
        return f" {_a('dim','CFG')}  {_a('dim','─')}  {_a('dim','no goals set')}"
    return " " + _a("dim", "CFG") + "  " + "  ".join(segments)


# Rows the monitor draws besides the bet table: header, 4 stat rows, CFG, 2 metric
# rows, separator, table header, bottom separator, status, hint. Bump on a new row.
_MONITOR_FIXED_ROWS = 13


def _service_unit() -> str:
    """systemd unit of this lane: duckdice (lane 1) or duckdice-lane@K (v1.10.0)."""
    return "duckdice" if state.lane <= 1 else f"duckdice-lane@{state.lane}"


def _is_systemd_managed(pid) -> bool:
    """True when `pid` runs inside the duckdice systemd unit (WolfBet v2.28.1).

    The monitor's stop then goes through `systemctl --user stop` so the unit's
    Restart= policy doesn't respawn it after a clean exit.
    """
    if not pid:
        return False
    try:
        with open(f"/proc/{pid}/cgroup", "r") as f:
            return f"/{_service_unit()}.service" in f.read()
    except OSError:
        return False


def _stop_daemon_pid(pid) -> None:
    """Stop the daemon: systemctl when systemd manages it, else SIGTERM."""
    if _is_systemd_managed(pid):
        try:
            import subprocess as _sp
            _sp.run(["systemctl", "--user", "stop", _service_unit()], check=False, timeout=10)
            return
        except Exception:
            pass
    if pid:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass


def _build_monitor_screen(d: dict, bets: list, pid_alive: bool) -> str:
    """Build full-screen ANSI dashboard from state dict + bet list."""
    try:
        term_size = os.get_terminal_size()
        term_h = term_size.lines
        term_w = term_size.columns
    except OSError:
        term_h, term_w = 24, 80

    lines = []
    def add(s: str):
        lines.append(f"{s}{_CLR_EOL}")
    def add_blank():
        lines.append(_CLR_EOL)

    # Extract fields with safe defaults
    sid       = d.get("session_id", "?")
    uptime    = str(timedelta(seconds=d.get("uptime_sec", 0)))
    currency  = d.get("currency", "?").upper()
    strategy  = d.get("strategy", "?")
    mult      = d.get("multiplier", 0)
    rule      = d.get("rule", "over")
    base_bet  = d.get("base_bet", 0)
    cur_bet   = d.get("current_bet", 0)
    hi_bet    = d.get("highest_bet", 0)
    bal       = d.get("current_balance", 0)
    start_bal = d.get("start_balance", 0)
    profit    = d.get("profit", 0)
    wagered   = d.get("wagered", 0)
    total     = d.get("total_bets", 0)
    wins      = d.get("wins", 0)
    losses    = d.get("losses", 0)
    cs        = d.get("current_streak", 0)
    mws       = d.get("max_win_streak", 0)
    mls       = d.get("max_loss_streak", 0)
    hi_bal    = d.get("highest_balance", 0) or bal
    lo_bal    = d.get("lowest_balance", 0) or bal
    hi_win    = d.get("highest_win", 0)
    big_loss  = d.get("biggest_loss", 0)
    bps       = d.get("bets_per_second", 0)
    bpm       = d.get("bets_per_minute", 0)
    pk_bps    = int(d.get("peak_bps", 0))
    lw_bps    = int(d.get("low_bps", 0))
    pk_bpm    = int(d.get("peak_bpm", 0))
    lw_bpm    = int(d.get("low_bpm", 0))
    rl        = d.get("rate_remaining", 0)
    rl_max    = d.get("rate_limit", 480)
    paused    = d.get("paused", False)
    status    = d.get("status", "")

    # ── Row 1: Header ─────────────────────────────────
    _pause_left = int(d.get("pause_remaining_sec", 0) or 0)
    _pause_total = int(d.get("pause_total_sec") or d.get("recurring_delay_sec", 0) or 0)
    if pid_alive and _pause_left > 0:
        st_ind = _a("bold_cyan", f"◐ PAUSED {timedelta(seconds=_pause_left)}/"
                                 f"{timedelta(seconds=_pause_total)}")
    elif pid_alive and not paused:
        st_ind = _a("bold_green", "● LIVE")
    elif pid_alive and paused:
        st_ind = _a("bold_yellow", "● PAUSED")
    else:
        st_ind = _a("bold_red", "● STOPPED")
    _run = d.get("run_uptime_sec")
    run_seg = f"  Run {fmt_duration(_run)}" if _run is not None else ""
    hdr_vis = 4 + len(f"DuckDice v{VERSION}  #{sid}  {uptime}{run_seg}  ") + len("● STOPPED") + 1
    fill = max(0, term_w - hdr_vis)
    add(f"{_a('dim_blue', '─── ')}{_a('bold_cyan', f'DuckDice v{VERSION}')}"
        f"{_a('white', f'  #{sid}  {uptime}{run_seg}')}  {st_ind} "
        f"{_a('dim_blue', '─' * fill)}")

    # ── Row 2: Balance bar ────────────────────────────
    ps = "+" if profit >= 0 else ""
    pc = "bold_green" if profit >= 0 else "bold_red"
    wr = (wins / total * 100) if total else 0
    wr_c = "bold_green" if wr >= 50 else "bold_red"
    add(f"{_COLORS['bg_blue']}{_BOLD}{_COLORS['white']} BAL {_RST} "
        f"{_a('bold_white', f'{bal:.8f} {currency}')}"
        f"  {_a('dim', 'PnL')} {_a(pc, f'{ps}{profit:.8f}')}"
        f"  {_a('dim', 'WAG')} {_a('yellow', f'{wagered:.8f}')}"
        f"  {_a('dim', 'WR')} {_a(wr_c, f'{wr:.1f}%')}")

    # ── Row 3: Stats line 1 ──────────────────────────
    if cs > 0:
        sk = _a("green", f"W+{cs}")
    elif cs < 0:
        sk = _a("red", f"L{cs}")
    else:
        sk = _a("dim", "-")
    add(f" {_a('dim', 'Bets')} {_a('bold_white', str(total))}"
        f"  {_a('green', 'W')} {_a('bold_green', str(wins))}"
        f"  {_a('red', 'L')} {_a('bold_red', str(losses))}"
        f"  {_a('dim', 'Str')} {sk}"
        f"  {_a('dim', f'Best W+{mws}/L-{mls}')}")

    # ── Row 4: Bet / Strategy / Speed ─────────────────
    s4 = f" {_a('dim', 'Bet')} {_a('yellow', f'{cur_bet:.8f}')}"
    s4 += f"  {_a('dim', 'Base')} {_a('bold_green', f'{base_bet:.8f}')}"
    s4 += (f"  {_a('dim', 'Hi')} {_a('white', f'{hi_bet:.8f}')}"
           f"  {_a('cyan', strategy)}"
           f"  {_a('dim', f'{mult}x')}"
           f"  {_a('dim', 'High' if rule == 'over' else 'Low')}"
           f"  {_a('dim', 'BPS')} {_a('magenta', f'{bps:.1f}')}"
           f"  {_a('dim', 'BPM')} {_a('magenta', f'{bpm:.0f}')}"
           f"  {_a('dim', 'Speed')} {_a('magenta', f'{lw_bps}-{pk_bps}/s {lw_bpm}-{pk_bpm}/m')}")
    add(s4)

    # ── Row 5: Extremes / Performance ────────────────
    avg_pnl = profit / total if total else 0
    avg_c = "green" if avg_pnl >= 0 else "red"
    avg_s = "+" if avg_pnl >= 0 else ""
    bal_change = bal - start_bal
    bc_c = "bold_green" if bal_change >= 0 else "bold_red"
    bc_s = "+" if bal_change >= 0 else ""
    s5 = (f" {_a('dim', 'Peak')} {_a('green', f'{hi_bal:.8f}')}"
          f"  {_a('dim', 'Low')} {_a('red', f'{lo_bal:.8f}')}"
          f"  {_a('dim', 'BestW')} {_a('green', f'+{hi_win:.8f}')}"
          f"  {_a('dim', 'WorstL')} {_a('red', f'-{big_loss:.8f}')}"
          f"  {_a('dim', 'Avg')} {_a(avg_c, f'{avg_s}{avg_pnl:.8f}')}"
          f"  {_a('dim', 'Bal')} {_a(bc_c, f'{bc_s}{bal_change:.8f}')}")
    add(s5)

    # ── Row 6: Sparkline placeholder (no history in state file) ──
    add(_build_config_progress_row(d))
    for row in _metrics_rows(d, d.get("bet_delay", 0)):
        add(row)

    # ── Row 7: Separator ──────────────────────────────
    add(_a("dim_blue", "─" * term_w))

    # ── Row 8: Bets table header ──────────────────────
    add(_a("dim", f"{'#':>6}  {'Time':<9} {'Amount':>14}  {'Roll':>7}  {'W/L':^4}  {'P/L':>15}  {'Balance':>15}"))

    # ── Rows 9..N-2: Recent bet rows ─────────────────
    bets_avail = max(0, term_h - _MONITOR_FIXED_ROWS)
    shown = bets[:bets_avail]  # already newest-first from DB

    for b in shown:
        bn = b["n"]
        btm = b["time"]
        bamt = b["amt"]
        broll = b["roll"]
        bpnl = b["pnl"]
        bbal = b["bal"]
        bwl_c = "bold_green" if b["state"] == "win" else "bold_red"
        bwl_t = " W " if b["state"] == "win" else " L "
        bpnl_c = "green" if bpnl >= 0 else "red"
        bsign = "+" if bpnl >= 0 else ""
        add(f"{_a('dim', f'{bn:>6}')}"
            f"  {_a('dim', f'{btm:<9}')}"
            f" {_a('white', f'{bamt:>14.8f}')}"
            f"  {_a('white', f'{broll:>7.2f}')}"
            f"  {_a(bwl_c, bwl_t)}"
            f"  {_a(bpnl_c, f'{bsign}{bpnl:>14.8f}')}"
            f"  {_a('white', f'{bbal:>14.8f}')}")

    for _ in range(bets_avail - len(shown)):
        add_blank()

    # ── Row N-1: Bottom separator ─────────────────────
    add(_a("dim_blue", "─" * term_w))

    # ── Row N: Status + controls ──────────────────────
    status_txt = status[:60] if status else "Monitoring..."
    keys = "[P]ause [R]esume [Q]uit/Detach [S]top daemon"
    add(f" {_a('bold_white', 'MONITOR')} {_a('white', status_txt)}  {_a('dim', keys)}")
    # v1.9.0: footer hints (WolfBet v2.28.1); the monitor has no tweak prompt.
    add(f" {_a('dim', 'Tweak config: python3 duckdice.py --config-set KEY=VALUE   · Stats: duckctl stats / analytics')}")

    return "\r\n".join(lines)


def cmd_monitor():
    """Attach a live TUI viewer to a running daemon session."""
    d = _monitor_read_state()
    if not d:
        console.print("[yellow]No running session found. Start with: duckctl start[/]")
        return
    pid = _monitor_get_pid(d)
    if not pid:
        console.print("[yellow]Daemon not running (stale state file).[/]")
        return

    sid = d.get("session_id", 0)
    console.print(f"[dim]Attaching to session #{sid} (PID {pid})... "
                  f"Keys: P pause · R resume · Q detach · S stop daemon. "
                  f"Tweak with: python3 duckdice.py --config-set KEY=VALUE[/]")
    time.sleep(0.5)

    # Save terminal state
    _old_term = None
    try:
        import termios
        _old_term = termios.tcgetattr(sys.stdin.fileno())
    except Exception:
        pass

    # Enter alt screen
    sys.stdout.write("\033[?1049h\033[?25l")
    sys.stdout.flush()

    # Keyboard reader in background thread
    _monitor_running = [True]  # mutable so thread can see changes
    _monitor_action = [None]

    def _monitor_keys():
        while _monitor_running[0]:
            try:
                import termios as _t
                import tty as _tty
                fd = sys.stdin.fileno()
                old = _t.tcgetattr(fd)
                try:
                    _tty.setraw(fd)
                    ch = sys.stdin.read(1).lower()
                finally:
                    _t.tcsetattr(fd, _t.TCSADRAIN, old)
                if ch in ("q", "\x03", "\x1c"):  # Q, Ctrl+C, Ctrl+\
                    _monitor_action[0] = "quit"
                    _monitor_running[0] = False
                elif ch == "p":
                    _monitor_action[0] = "pause"
                elif ch == "r":
                    _monitor_action[0] = "resume"
                elif ch == "s":
                    _monitor_action[0] = "stop"
                    _monitor_running[0] = False
            except Exception:
                time.sleep(0.1)

    t_keys = threading.Thread(target=_monitor_keys, daemon=True)
    t_keys.start()

    try:
        while _monitor_running[0]:
            # Handle pending actions
            action = _monitor_action[0]
            _monitor_action[0] = None
            if action == "pause" and pid:
                try:
                    os.kill(pid, signal.SIGUSR1)
                except OSError:
                    pass
            elif action == "resume" and pid:
                try:
                    os.kill(pid, signal.SIGUSR2)
                except OSError:
                    pass

            # Read fresh state
            d = _monitor_read_state()
            if not d:
                break
            pid = _monitor_get_pid(d)

            # Fetch recent bets from DB
            bet_limit = max(0, (os.get_terminal_size().lines if sys.stdout.isatty() else 24)
                            - _MONITOR_FIXED_ROWS)
            recent_bets = _monitor_get_recent_bets(sid, bet_limit)

            # Render
            sys.stdout.write("\033[H")
            sys.stdout.write(_build_monitor_screen(d, recent_bets, bool(pid)))
            sys.stdout.flush()
            time.sleep(0.5)

        # Handle stop action
        if _monitor_action[0] == "stop" or (locals().get("action") == "stop"):
            _stop_daemon_pid(pid)
    finally:
        _monitor_running[0] = False
        # Restore terminal
        sys.stdout.write("\033[?25h\033[?1049l\033[0m")
        sys.stdout.flush()
        if _old_term is not None:
            try:
                import termios
                termios.tcsetattr(sys.stdin.fileno(), termios.TCSAFLUSH, _old_term)
            except Exception:
                pass
        import subprocess
        try:
            subprocess.run(["stty", "sane"], stdin=sys.stdin, check=False)
        except Exception:
            pass

    if _monitor_action[0] == "stop":
        console.print("[bold red]Daemon stopped.[/]")
    else:
        console.print("[dim]Detached from monitor. Daemon continues running.[/]")


# ══════════════════════════════════════════════════════════
#  --status COMMAND
# ══════════════════════════════════════════════════════════
def _read_lane_states() -> list:
    """[(lane, state-dict | None, alive)] for every registry lane; a lane that never ran (no
    state file) is listed as not alive, so a lane that should bet but doesn't is still seen."""
    out = []
    for k in lane_ids(_read_config_raw() or {}):
        path = lane_path(_BASE_STATE_PATH, k)
        if not os.path.exists(path):
            out.append((k, None, False))
            continue
        try:
            with open(path) as f:
                d = json.load(f)
        except (OSError, ValueError):
            out.append((k, None, False))
            continue
        alive = False
        try:
            if d.get("pid"):
                os.kill(int(d["pid"]), 0)
                alive = True
        except (OSError, ValueError, TypeError):
            pass
        out.append((k, d, alive))
    return out


# The JSON reads Telegram lists lanes and sessions from: one document per call, in WolfBet's
# shape (a subset of its fields), with a stable error code instead of a Rich message.
CLI_JSON_VERSION = 1


def _print_json(doc: dict) -> None:
    """Write one JSON document to stdout. Under --json it is the only stdout output."""
    sys.stdout.write(json.dumps({"v": CLI_JSON_VERSION, **doc}, default=str) + "\n")
    sys.stdout.flush()


def _json_error(code: str, message: str) -> None:
    _print_json({"error": {"code": code, "message": message}})


def _lanes_status_json() -> None:
    """Every registry lane's state file (None when it never ran or can't be read) and whether
    it runs or pauses."""
    lanes = []
    for k, d, alive in _read_lane_states():
        paused = bool(alive and d is not None and int(d.get("pause_remaining_sec", 0) or 0) > 0)
        lanes.append({"lane": k, "alive": alive, "paused": paused, "state": d})
    _print_json({"lanes": lanes})


_STATS_JSON_COLS = ("id", "lane", "started_at", "ended_at", "total_bets", "wins", "losses",
                    "wagered", "profit", "currency", "start_balance", "end_balance",
                    "strategy", "multiplier", "base_bet")


def _stats_json(since: str = None, until: str = None, lane: int = None, before: int = None) -> None:
    """Recent sessions (20, or 50 for a date range), newest first; `before` keeps only sessions
    older than that id, so a caller can page back."""
    if not os.path.exists(DB_PATH):
        _json_error("no_database", "No database found.")
        return
    init_db()
    try:
        if lane is not None and not 1 <= int(lane) <= LANE_ID_MAX:
            raise ValueError(f"--lane must be 1-{LANE_ID_MAX}, got {lane}")
        where, params, _ = stats_date_window(since, until, lane)
    except ValueError as e:
        _json_error("invalid_window", str(e))
        return
    if before is not None:
        where = f"{where} AND id < ?" if where else " WHERE id < ?"
        params = [*params, int(before)]
    limit = 50 if (since or until) else 20
    conn = _db_conn()
    try:
        rows = conn.execute(f"""
            SELECT id, COALESCE(lane, 1), started_at, ended_at, total_bets, wins, losses,
                   wagered, profit, UPPER(currency), start_balance, end_balance,
                   strategy, multiplier, base_bet
            FROM sessions{where} ORDER BY id DESC LIMIT ?
        """, (*params, limit)).fetchall()
    finally:
        conn.close()
    _print_json({"sessions": [dict(zip(_STATS_JSON_COLS, r)) for r in rows]})


class _CliError(Exception):
    """Empty or failed state of a command: a stable code, the message, its Rich style,
    an optional hint line and the exit code (None keeps 0), as WolfBet reports them."""

    def __init__(self, code: str, message: str, style: str = "yellow",
                 hint: str | None = None, exit_code: int | None = None):
        super().__init__(message)
        self.code, self.message, self.style = code, message, style
        self.hint, self.exit_code = hint, exit_code


def _cli_report(err: _CliError, as_json: bool) -> None:
    """Print a command's empty or failed state, as JSON or Rich."""
    if as_json:
        _json_error(err.code, err.message)
    else:
        console.print(f"[{err.style}]{escape(err.message)}[/]")
        if err.hint:
            console.print(f"[dim]{err.hint}[/]")


def _cli_fail(err: _CliError, as_json: bool) -> None:
    """Report a command's empty or failed state, then exit with its code."""
    _cli_report(err, as_json)
    if err.exit_code is not None:
        sys.exit(err.exit_code)


def cmd_lanes_status(as_json: bool = False):
    """v1.10.0 (WolfBet v2.35.0): one row per lane + totals. No Pace column:
    DuckDice sends no rate-limit quota headers (no soft pacing)."""
    if as_json:
        _lanes_status_json()
        return
    rows = _read_lane_states()
    if not rows:
        console.print("[yellow]No lane state files found.[/]")
        return
    names = {lane: entry["name"] for lane, entry in lane_registry(_read_config_raw() or {}).items()
             if entry["name"] != default_lane_name(lane)}
    t = Table(title="Parallel lanes", title_style="bold cyan", box=box.SIMPLE)
    cols = ("Lane",) + (("Name",) if names else ()) + (
        "State", "Session", "Uptime", "Run", "Profit", "Equity", "bps", "Code")
    for col in cols:
        t.add_column(col, justify="left" if col in ("Name", "State") else "right")
    tot_bps = tot_profit = 0.0
    for k, d, alive in rows:
        lead = (str(k), escape(names.get(k, ""))) if names else (str(k),)
        if d is None:
            never = not os.path.exists(lane_path(_BASE_STATE_PATH, k))
            t.add_row(*lead, "[red]NOT RUNNING[/]" if never else "[red]unreadable[/]", *["-"] * 7)
            continue
        p = float(d.get("profit", 0) or 0)
        bps = float(d.get("bets_per_second", 0) or 0) if alive else 0.0
        eq = d.get("lane_equity")
        tot_profit += p
        tot_bps += bps
        st = "[green]LIVE[/]" if alive else "[red]STOPPED[/]"
        if alive and int(d.get("pause_remaining_sec", 0) or 0) > 0:
            st = "[cyan]PAUSED[/]"
        run = d.get("run_uptime_sec")
        t.add_row(*lead, st, f"#{d.get('session_id', '?')}",
                  str(timedelta(seconds=int(d.get("uptime_sec", 0) or 0))),
                  fmt_duration(run) if run is not None else "-",
                  f"[{'green' if p >= 0 else 'red'}]{p:+.8f}[/]",
                  f"{eq:.8f}" if isinstance(eq, (int, float)) else "-",
                  f"{bps:.1f}", _lane_code(k, d) if alive else "-")
    console.print(t)
    console.print(f"  [dim]Total:[/] [bold]{tot_bps:.1f}[/] bps   "
                  f"[dim]session P/L[/] [{'green' if tot_profit >= 0 else 'red'}]{tot_profit:+.8f}[/]   "
                  f"[dim]lanes live[/] {sum(1 for _, _, a in rows if a)}/{len(rows)}")
    for k, d, alive in rows:
        pending = (d or {}).get("pending_restart") if alive else None
        if isinstance(pending, dict) and pending:
            parts = ", ".join(f"{key} {_fmt_config_value(key, v[0])} -> {_fmt_config_value(key, v[1])}"
                              for key, v in sorted(pending.items())
                              if isinstance(v, list) and len(v) == 2)
            console.print(f"  [yellow]Lane {k} waits for a restart:[/] {parts} "
                          f"[dim](duckctl restart {k})[/]")


def _lane_code(lane: int, d: dict | None) -> str:
    """Which code a lane runs during an update: `new` (this installed version), `waiting for
    session end` (old code, a restart asked for), or `old`."""
    if d and d.get("code_version") == VERSION:
        return "new"
    try:
        with open(lane_path(DRAIN_PATH, lane)) as f:
            if f.read().strip() == "restart":
                return "waiting for session end"
    except OSError:
        pass
    return "old"


def _fmt_events_row(ev: dict | None) -> str:
    """One-line Events summary for --status from the state file's events dict."""
    if not ev or not ev.get("enabled"):
        return "[dim]off[/]"
    if not ev.get("running"):
        return "[red]on, not running[/] [dim](check events_url / --events-check)[/]"
    conn = "[green]yes[/]" if ev.get("connected") else "[red]no[/]"
    line = (f"[green]on[/]  · sent [cyan]{ev.get('sent', 0)}[/]  · dropped "
            f"[yellow]{ev.get('dropped', 0) + ev.get('overflow', 0)}[/]  · connected {conn}")
    if ev.get("last_error"):
        line += f"  · last error [red]{ev['last_error']}[/]"
    return line


def cmd_events_check() -> None:
    """Ping the events Redis once with a 1 s timeout and print the result. Never prints credentials."""
    load_config()
    if not state.events_enabled:
        console.print("  Events: off")
        return
    if not state.events_url:
        console.print("  Events: on but no events_url is set")
        return
    shown = _redact_url(state.events_url)
    try:
        import redis
    except ImportError:
        console.print("  Events: redis package not installed (pip install -r requirements.txt)")
        return
    try:
        redis.Redis.from_url(state.events_url, socket_connect_timeout=1,
                             socket_timeout=1).ping()
        console.print(f"  Events: Redis OK ({shown})")
    except Exception as e:
        console.print(f"  Events: Redis unreachable at {shown} ({type(e).__name__})")


def _status_data() -> dict:
    """This lane's state file as the daemon wrote it, and whether its pid is alive; a lane with
    no state file yet is simply not running."""
    if not os.path.exists(STATE_PATH):
        return {"running": False, "state": None}
    try:
        with open(STATE_PATH) as f:
            d = json.load(f)
    except Exception:
        raise _CliError("state_unreadable", "Could not read state file.",
                        style="red", exit_code=1) from None
    alive = False
    pid = d.get("pid")
    if pid:
        try:
            os.kill(pid, 0)
            alive = True
        except OSError:
            pass
    return {"running": alive, "state": d}


def cmd_status(as_json: bool = False):
    try:
        data = _status_data()
    except _CliError as e:
        _cli_fail(e, as_json)
        return
    if as_json:
        _print_json(data)
        return
    if data["state"] is None:
        console.print("[yellow]No running session found.[/]")
        sys.exit(0)
    d, alive = data["state"], data["running"]

    status = "[bold green]RUNNING[/]" if alive else "[bold red]STOPPED[/]"
    p = d.get("profit", 0)
    ps = "+" if p >= 0 else ""
    pc = "green" if p >= 0 else "red"
    wr = (d["wins"] / d["total_bets"] * 100) if d.get("total_bets") else 0
    uptime = str(timedelta(seconds=d.get("uptime_sec", 0)))

    # extract all fields
    bets = d.get("total_bets", 0)
    wins = d.get("wins", 0)
    losses = d.get("losses", 0)
    hi_bal = d.get("highest_balance", 0)
    lo_bal = d.get("lowest_balance", 0)
    hi_win = d.get("highest_win", 0)
    big_loss = d.get("biggest_loss", 0)
    bpm = d.get("bets_per_minute", 0)
    bps = d.get("bets_per_second", 0)
    pk_bps = int(d.get("peak_bps", 0))
    lw_bps = int(d.get("low_bps", 0))
    pk_bpm = int(d.get("peak_bpm", 0))
    lw_bpm = int(d.get("low_bpm", 0))
    start_bal = d.get("start_balance", 0)
    cur_bal = d.get("current_balance", 0)
    avg_pnl = p / bets if bets > 0 else 0
    avg_c = "green" if avg_pnl >= 0 else "red"
    avg_s = "+" if avg_pnl >= 0 else ""
    cs = d.get("current_streak", 0)
    if cs > 0:
        sk_now = f"W+{cs}"
    elif cs < 0:
        sk_now = f"L{cs}"
    else:
        sk_now = "-"

    console.print(Rule(f"[bold cyan]DuckDice Session #{d.get('session_id', '?')}  {status}[/]"))

    # ── Session Info ──
    strat_str = f"{d.get('strategy', '?')}  {d.get('multiplier', '?')}x  {d.get('rule', '?')}"
    sk = d.get("strategy_key", "")
    if sk in ("2", "6", "7"):
        strat_str += f"  [dim](loss mult: {d.get('loss_mult', '?')}x)[/]"
    elif sk in ("3", "5"):
        strat_str += f"  [dim](win mult: {d.get('win_mult', '?')}x)[/]"

    rows = [
        ("Uptime",         uptime),
        *([("Running for", fmt_duration(d["run_uptime_sec"]))]
          if d.get("run_uptime_sec") is not None else []),
        ("Currency",       d.get("currency", "?").upper()),
        ("Strategy",       strat_str),
        ("Base / Current", f"{d.get('base_bet', 0):.8f} / {d.get('current_bet', 0):.8f}"),
        ("Highest Bet",    f"{d.get('highest_bet', 0):.8f}"),
    ]

    # Bet delay if set
    delay = d.get("bet_delay", 0)
    if delay:
        rows.append(("Bet Delay",     f"{delay}s"))

    rows += [
        ("Balance",        f"{start_bal:.8f} → {cur_bal:.8f}"),
        ("Peak / Low",     f"[green]{hi_bal:.8f}[/] / [red]{lo_bal:.8f}[/]"),
        ("Profit",         f"[{pc}]{ps}{p:.8f}[/]"),
        ("Wagered",        f"{d.get('wagered', 0):.8f}"),
        ("Avg P/L",        f"[{avg_c}]{avg_s}{avg_pnl:.8f}[/] per bet"),
        ("Bets",           str(bets)),
        ("Wins / Losses",  f"[green]{wins}[/] / [red]{losses}[/]"),
        ("Win Rate",       f"{wr:.1f}%"),
        ("Current Streak", sk_now),
        ("Best Streaks",   f"W+{d.get('max_win_streak', 0)}  L-{d.get('max_loss_streak', 0)}"),
        ("Best Win",       f"[green]+{hi_win:.8f}[/]"),
        ("Worst Loss",     f"[red]-{big_loss:.8f}[/]"),
        ("Speed",          f"{bps:.1f}/s  {bpm:.0f}/m  Range: {lw_bps}-{pk_bps}/s  {lw_bpm}-{pk_bpm}/m"),
    ]
    # v1.9.0: API / cycle / efficiency (WolfBet v2.17.0 / v2.30.3-v2.30.5). The old
    # "Rate Limit" row read `rate_remaining`, which nothing wrote: DuckDice sends no quota headers.
    if "api_p50_ms" in d:
        tmax = float(d.get("theoretical_max_bps") or 0)
        rows += [
            ("API",        f"p50 {d.get('api_p50_ms', 0):.0f}ms · p99 {d.get('api_p99_ms', 0):.0f}ms"
                           f" · peak {d.get('api_peak_ms', 0):.0f}ms"),
            ("Cycle",      f"{d.get('cycle_ms', 0):.0f}ms/bet (overhead {d.get('overhead_ms', 0):.0f}ms)"
                           f"  → {tmax:.2f} BPS ceiling"),
            ("Efficiency", f"{d.get('efficiency_pct', 0):.0f}% of theoretical"),
            ("DB writer",  str(d.get("db_write_mode", "sync"))),
        ]

    # ── Stop Conditions ──
    stop_parts = []
    mp = d.get("max_profit")
    if mp is not None:
        stop_parts.append(f"Profit ≥ {mp}")
    ml = d.get("max_loss")
    if ml is not None:
        stop_parts.append(f"Loss ≥ {ml}")
    mb = d.get("max_bets")
    if mb is not None:
        stop_parts.append(f"Bets ≥ {mb}")
    mw = d.get("max_wins")
    if mw is not None:
        stop_parts.append(f"Wins ≥ {mw}")
    sb = d.get("stop_on_balance")
    if sb is not None:
        stop_parts.append(f"Balance ≤ {sb}")
    if stop_parts:
        rows.append(("Stop Conditions", " | ".join(stop_parts)))
    else:
        rows.append(("Stop Conditions", "[dim]None set[/]"))

    # Profit increment
    pi = d.get("profit_increment")
    pt = d.get("profit_threshold")
    if pi and pt:
        rows.append(("Profit Bump",   f"+{pi:.8f} every {pt} profit"))
    # v1.12.0 (WolfBet v2.37.0): run-wide scope, where the bump total comes from.
    if d.get("profit_increment_scope") == "run" and pi and pt:
        rows.append(("Run Profit",
                     f"[{'green' if float(d.get('run_profit_total') or 0) >= 0 else 'red'}]"
                     f"{float(d.get('run_profit_total') or 0):+.8f}[/]"
                     f" since #{d.get('run_first_session') or '?'}"
                     f"  bumps {int(d.get('run_bumps') or 0)}"
                     f"  next {float(d.get('next_profit_milestone') or 0):.8f}"))

    rows.append(("Events", _fmt_events_row(d.get("events"))))
    rows += [
        ("Last Status",    d.get("status", "")[:80]),
        ("Updated",        d.get("updated_at", "?").replace("T", " ")),
    ]

    for k, v in rows:
        console.print(f"  [dim]{k:18s}[/] {v}")
    if d.get("last_error"):
        console.print(f"  [dim]{'Last Error':18s}[/] [red]{d['last_error'][:60]}[/]")

    # ── Rule-Based rules ──
    rc = d.get("rule_count", 0)
    if rc > 0:
        console.print()
        console.print(f"  [yellow]Rules ({rc}):[/]")
        for i, desc in enumerate(d.get("rule_descriptions", []), 1):
            console.print(f"    [dim]{i}.[/] {desc}")

    console.print()

# ══════════════════════════════════════════════════════════
#  --stop COMMAND
# ══════════════════════════════════════════════════════════
def cmd_stop():
    if not os.path.exists(PID_PATH):
        console.print("[yellow]No running session found (no PID file).[/]")
        sys.exit(0)
    try:
        with open(PID_PATH) as f:
            pid = int(f.read().strip())
        os.kill(pid, signal.SIGTERM)
        console.print(f"[green]Sent stop signal to PID {pid}.[/]")
    except ProcessLookupError:
        console.print("[yellow]Process already stopped.[/]")
        _cleanup_state_file()
    except Exception as e:
        detail = f": {_redact(e)}" if APP_ENV != "production" else ""
        console.print(f"[red]Could not stop{detail}.[/]")

# ══════════════════════════════════════════════════════════
#  --list-presets COMMAND
# ══════════════════════════════════════════════════════════
def cmd_list_presets():
    presets = list_presets()
    if not presets:
        console.print("[yellow]No saved presets.[/]")
        console.print("[dim]Presets are saved during the wizard or with --save-preset NAME[/]")
        return
    console.print(Rule("[bold cyan]Saved Presets[/]"))
    for name, data in presets.items():
        strat = data.get("strategy", "?")
        cur   = data.get("currency", "?").upper()
        mult  = data.get("multiplier", "?")
        base  = data.get("base_bet", 0)
        rules = data.get("custom_rules_text", "")
        rule_count = len(rules.strip().splitlines()) if rules else 0
        extra = f"  ({rule_count} rules)" if rule_count else ""
        console.print(f"  [bold yellow]{name:20s}[/]  [cyan]{strat}[/] on [yellow]{cur}[/]  "
                      f"{mult}x  base={base:.8f}{extra}")
    console.print()

# ══════════════════════════════════════════════════════════
#  DATABASE QUERY COMMANDS
# ══════════════════════════════════════════════════════════
def _window_or_error(since: str = None, until: str = None, lane: int = None):
    """stats_date_window, or None after printing the error (bad bound / lane)."""
    try:
        if lane is not None:
            _check_lane_id(lane)
        return stats_date_window(since, until, lane)
    except ValueError as e:
        console.print(f"[red]{e}[/]")
        return None


def cmd_stats(since: str = None, until: str = None, lane: int = None, as_json: bool = False,
              before: int = None):
    """Show session statistics, optionally filtered to a date window / lane."""
    if as_json:
        _stats_json(since, until, lane, before)
        return
    if not os.path.exists(DB_PATH):
        console.print("[yellow]No database found.[/]")
        return
    init_db()   # migrate old DBs (sessions.lane) before querying
    window = _window_or_error(since, until, lane)
    if window is None:
        return
    where, params, window_label = window
    conn = _db_conn()
    limit = 50 if (since or until) else 20

    # session list: fetch all columns
    rows = conn.execute(f"""
        SELECT id, started_at AS started, ended_at AS ended,
               UPPER(currency) AS cur, strategy, multiplier, base_bet,
               total_bets, wins, losses, profit, wagered,
               start_balance, end_balance,
               max_win_streak, max_loss_streak,
               COALESCE(highest_balance, 0), COALESCE(lowest_balance, 0),
               COALESCE(highest_win, 0), COALESCE(biggest_loss, 0),
               COALESCE(bets_per_minute, 0), COALESCE(bets_per_second, 0),
               COALESCE(peak_bps, 0), COALESCE(low_bps, 0),
               COALESCE(peak_bpm, 0), COALESCE(low_bpm, 0),
               COALESCE(lane, 1)
        FROM sessions{where} ORDER BY id DESC LIMIT ?
    """, (*params, limit)).fetchall()

    console.print(Rule(f"[bold cyan]Session History (last {limit})[/]{window_label}"))

    # Print each session as a detailed block
    for r in rows:
        sid, started, ended, cur, strat, mult, base, bets, wins, losses, \
            profit, wagered, start_bal, end_bal, mws, mls, \
            hi_bal, lo_bal, hi_win, big_loss, \
            bpm, bps, s_peak_bps, s_low_bps, s_peak_bpm, s_low_bpm, s_lane = r
        lane_tag = f" [magenta]\\[L{s_lane}][/]" if s_lane and s_lane > 1 else ""
        bets = bets or 0
        wins = wins or 0
        losses = losses or 0
        profit = profit or 0
        wagered = wagered or 0
        start_bal = start_bal or 0
        end_bal = end_bal or 0
        mws = mws or 0
        mls = mls or 0
        mult = mult or 0
        base = base or 0
        hi_bal = hi_bal or 0
        lo_bal = lo_bal or 0
        hi_win = hi_win or 0
        big_loss = big_loss or 0
        bpm = bpm or 0
        bps = bps or 0
        s_peak_bps = int(s_peak_bps or 0)
        s_low_bps = int(s_low_bps or 0)
        s_peak_bpm = int(s_peak_bpm or 0)
        s_low_bpm = int(s_low_bpm or 0)
        pc = "green" if profit >= 0 else "red"
        ps = "+" if profit >= 0 else ""
        wr = f"{wins/bets*100:.1f}%" if bets > 0 else "-"
        avg_pnl = profit / bets if bets > 0 else 0
        avg_c = "green" if avg_pnl >= 0 else "red"
        avg_s = "+" if avg_pnl >= 0 else ""

        # compute uptime
        uptime_str = ""
        try:
            t0 = datetime.fromisoformat(started) if started else None
            t1 = datetime.fromisoformat(ended) if ended else datetime.now()
            if t0:
                delta = int((t1 - t0).total_seconds())
                h, rem = divmod(max(delta, 0), 3600)
                m, s = divmod(rem, 60)
                uptime_str = f"  [dim]Uptime:[/] {h}h {m}m {s}s"
        except Exception:
            pass

        console.print(f"  [bold cyan]Session #{sid}[/]{lane_tag}  [dim]{(started or '?').replace('T', ' ')} → {(ended or 'running').replace('T', ' ')}[/]{uptime_str}")
        console.print(f"    [dim]Currency:[/] {cur or '?'}  [dim]Strategy:[/] {strat or '?'}  [dim]Mult:[/] {mult}x  [dim]Base:[/] {base:.8f}")
        console.print(f"    [dim]Bets:[/] {bets}  [dim]W:[/] [green]{wins}[/]  [dim]L:[/] [red]{losses}[/]  [dim]WR:[/] {wr}")
        console.print(f"    [dim]Speed:[/] {bps:.1f} avg/s  {bpm:.0f} avg/m  [dim]BPS:[/] {s_low_bps}-{s_peak_bps}/s  [dim]BPM:[/] {s_low_bpm}-{s_peak_bpm}/m")
        console.print(f"    [dim]Profit:[/] [{pc}]{ps}{profit:.8f}[/]  [dim]Wagered:[/] {wagered:.8f}  [dim]Avg P/L:[/] [{avg_c}]{avg_s}{avg_pnl:.8f}[/]")
        console.print(f"    [dim]Balance:[/] {start_bal:.8f} → {end_bal:.8f}  [dim]Peak:[/] [green]{hi_bal:.8f}[/]  [dim]Low:[/] [red]{lo_bal:.8f}[/]")
        console.print(f"    [dim]Streaks:[/] W+{mws}  L-{mls}  [dim]Best Win:[/] [green]+{hi_win:.8f}[/]  [dim]Worst Loss:[/] [red]-{big_loss:.8f}[/]")
        console.print()

    # totals: honor the same window as the listing (WolfBet v2.30.9)
    span_first, span_last, span_sec, bet_sec = sessions_time_span(conn, where, params)
    totals = conn.execute(f"""
        SELECT COUNT(*), COALESCE(SUM(total_bets),0), COALESCE(SUM(wins),0),
               COALESCE(SUM(losses),0), COALESCE(SUM(profit),0), COALESCE(SUM(wagered),0),
               COALESCE(MAX(max_win_streak),0), COALESCE(MAX(max_loss_streak),0),
               COALESCE(MAX(profit),0), COALESCE(MIN(profit),0),
               COALESCE(MAX(total_bets),0), COALESCE(AVG(total_bets),0),
               COALESCE(MAX(highest_balance),0), COALESCE(MAX(highest_win),0),
               COALESCE(MAX(biggest_loss),0), COALESCE(AVG(bets_per_minute),0),
               COALESCE(MAX(peak_bps),0), COALESCE(MAX(peak_bpm),0),
               COALESCE(AVG(bets_per_second),0),
               COALESCE(MAX(wins),0), COALESCE(AVG(wins),0),
               COALESCE(MAX(losses),0), COALESCE(AVG(losses),0)
        FROM sessions{where}
    """, tuple(params)).fetchone()
    conn.close()

    sessions, tot_bets, tot_wins, tot_losses, tot_profit, tot_wagered, \
        best_ws, best_ls, best_profit, worst_profit, max_bets, avg_bets, \
        all_hi_bal, all_hi_win, all_big_loss, avg_bpm, \
        all_peak_bps, all_peak_bpm, avg_bps, \
        max_wins_s, avg_wins_s, max_losses_s, avg_losses_s = totals
    pc = "green" if tot_profit >= 0 else "red"
    ps = "+" if tot_profit >= 0 else ""
    wr = f"{tot_wins/tot_bets*100:.1f}%" if tot_bets > 0 else "-"
    bp_c = "green" if best_profit >= 0 else "red"
    wp_c = "green" if worst_profit >= 0 else "red"
    avg_pnl = tot_profit / tot_bets if tot_bets > 0 else 0
    avg_pc = "green" if avg_pnl >= 0 else "red"
    avg_ps = "+" if avg_pnl >= 0 else ""

    console.print(Rule(f"[bold cyan]{'Range' if (since or until or lane) else 'All-Time'} Totals[/]{window_label}"))
    rng = (f"  [dim]({span_first.isoformat(' ', 'seconds')} → "
           f"{span_last.isoformat(' ', 'seconds')})[/]") if span_first else ""
    console.print(f"  [dim]Sessions:[/]      {sessions}{rng}")
    console.print(f"  [dim]Time Span:[/]     {fmt_duration(span_sec)}   "
                  f"[dim]Bet Time:[/] {fmt_duration(bet_sec)}")
    console.print(f"  [dim]Total Bets:[/]    {tot_bets}  (W {tot_wins} / L {tot_losses}  WR {wr})")
    console.print(f"  [dim]Wagered:[/]       {tot_wagered:.8f}")
    console.print(f"  [dim]Profit:[/]        [{pc}]{ps}{tot_profit:.8f}[/]")
    console.print(f"  [dim]Avg P/L:[/]       [{avg_pc}]{avg_ps}{avg_pnl:.8f}[/] per bet")
    console.print(f"  [dim]Best Session:[/]  [{bp_c}]+{best_profit:.8f}[/]")
    console.print(f"  [dim]Worst Session:[/] [{wp_c}]{worst_profit:.8f}[/]")
    console.print(f"  [dim]Peak Balance:[/]  {all_hi_bal:.8f}")
    console.print(f"  [dim]Best Win:[/]      [green]+{all_hi_win:.8f}[/]")
    console.print(f"  [dim]Worst Loss:[/]    [red]-{all_big_loss:.8f}[/]")
    console.print(f"  [dim]Best Streaks:[/]  W+{best_ws}  L-{best_ls}")
    console.print(f"  [dim]Speed:[/]         {avg_bps:.1f} avg/s  {avg_bpm:.0f} avg/m  [dim]Peak:[/] {int(all_peak_bps)}/s  {int(all_peak_bpm)}/m")
    console.print(f"  [dim]Bets/Session:[/]  Max {max_bets}  Avg {avg_bets:.0f}")
    console.print(f"  [dim]Wins/Session:[/]  Max {max_wins_s}  Avg {avg_wins_s:.1f}")
    console.print(f"  [dim]Losses/Session:[/] Max {max_losses_s}  Avg {avg_losses_s:.1f}")
    console.print()

# -- Analytics (WolfBet v2.23.0 / v2.31.0 / v2.34.0 / v2.35.0) --------------
_AGG_COLS = ("sessions", "bets", "wins", "losses", "profit", "wagered")
_AGG_SQL = """COUNT(*), COALESCE(SUM(total_bets), 0), COALESCE(SUM(wins), 0),
               COALESCE(SUM(losses), 0), COALESCE(SUM(profit), 0),
               COALESCE(SUM(wagered), 0)"""


def _analytics_lifetime(where: str = "", params=()) -> dict:
    """Top-line aggregates over the window. All-zero on an empty DB."""
    conn = _db_conn()
    try:
        row = conn.execute(f"""
            SELECT COUNT(*), COALESCE(SUM(total_bets), 0), COALESCE(SUM(wins), 0),
                   COALESCE(SUM(losses), 0), COALESCE(SUM(wagered), 0),
                   COALESCE(SUM(profit), 0), COALESCE(MAX(profit), 0),
                   COALESCE(MIN(profit), 0),
                   SUM(CASE WHEN profit >= 0 THEN 1 ELSE 0 END),
                   SUM(CASE WHEN profit <  0 THEN 1 ELSE 0 END)
            FROM sessions{where}
        """, tuple(params)).fetchone()
    finally:
        conn.close()
    keys = ("sessions_total", "bets_total", "wins_total", "losses_total",
            "wagered_total", "profit_total", "best_profit", "worst_profit",
            "sessions_in_profit", "sessions_in_loss")
    d = dict(zip(keys, row))
    d["win_rate_pct"] = (d["wins_total"] / d["bets_total"] * 100) if d["bets_total"] > 0 else 0.0
    d["sessions_in_profit"] = d["sessions_in_profit"] or 0
    d["sessions_in_loss"] = d["sessions_in_loss"] or 0
    return d


def _analytics_group(key_sql: str, key_name: str, where: str = "", params=(),
                     order: str = "profit DESC") -> list:
    """Aggregate sessions grouped by key_sql, the group named `key_name` (game / strategy /
    lane) as in WolfBet's documents."""
    conn = _db_conn()
    try:
        rows = conn.execute(f"""
            SELECT {key_sql} AS k, {_AGG_SQL}
            FROM sessions{where}
            GROUP BY k
            ORDER BY {order}
        """, tuple(params)).fetchall()
    finally:
        conn.close()
    return [dict(zip((key_name,) + _AGG_COLS, r)) for r in rows]


def _analytics_by_game(where: str = "", params=()) -> list:
    rows = _analytics_group("COALESCE(game, 'dice')", "game", where, params, "6 DESC")
    for r in rows:
        r["game"] = str(r["game"]).title()
    return rows


def _analytics_by_strategy(where: str = "", params=()) -> list:
    return _analytics_group("COALESCE(strategy, '?')", "strategy", where, params, "6 DESC")


def _analytics_by_lane(where: str = "", params=()) -> list:
    rows = _analytics_group("COALESCE(lane, 1)", "lane", where, params, "k")
    for r in rows:
        r["lane"] = f"Lane {r['lane']}"
    return rows


def _analytics_top_sessions(order: str = "profit_desc", limit: int = 5,
                            where: str = "", params=()) -> list:
    """Top-N sessions by a whitelisted order key."""
    order_sql = {
        "profit_desc": "profit DESC",
        "profit_asc":  "profit ASC",
        "bets_desc":   "total_bets DESC",
    }.get(order, "profit DESC")
    conn = _db_conn()
    try:
        rows = conn.execute(f"""
            SELECT id, COALESCE(game, 'dice'), COALESCE(strategy, '?'),
                   COALESCE(total_bets, 0), COALESCE(wins, 0), COALESCE(losses, 0),
                   COALESCE(profit, 0), COALESCE(wagered, 0), started_at
            FROM sessions{where}
            ORDER BY {order_sql}
            LIMIT ?
        """, (*params, limit)).fetchall()
    finally:
        conn.close()
    out = [dict(zip(("id", "game", "strategy", "bets", "wins", "losses",
                     "profit", "wagered", "started_at"), r)) for r in rows]
    for r in out:
        r["game"] = str(r["game"]).title()
    return out


def _print_analytics_table(title: str, rows: list, key_attr: str, key_label: str):
    if not rows:
        return
    t = Table(title=title, box=box.SIMPLE, expand=True)
    t.add_column(key_label, style="cyan")
    t.add_column("Sessions", justify="right")
    t.add_column("Bets",     justify="right")
    t.add_column("Win rate", justify="right")
    t.add_column("P/L",      justify="right")
    t.add_column("Wagered",  justify="right")
    for r in rows:
        wr = f"{r['wins']/r['bets']*100:.1f}%" if r['bets'] > 0 else "-"
        pc = 'green' if r['profit'] >= 0 else 'red'
        ps = '+' if r['profit'] >= 0 else ''
        t.add_row(str(r[key_attr]), f"{r['sessions']:,}", f"{r['bets']:,}",
                  wr, f"[{pc}]{ps}{r['profit']:.8f}[/]", f"{r['wagered']:.8f}")
    console.print(t)


def _print_top_sessions_table(title: str, rows: list):
    if not rows:
        return
    t = Table(title=title, box=box.SIMPLE, expand=True)
    t.add_column("ID",       justify="right")
    t.add_column("Game",     style="cyan")
    t.add_column("Strategy", style="magenta")
    t.add_column("Bets",     justify="right")
    t.add_column("Win rate", justify="right")
    t.add_column("P/L",      justify="right")
    t.add_column("Wagered",  justify="right")
    t.add_column("Started",  style="dim")
    for r in rows:
        wr = f"{r['wins']/r['bets']*100:.1f}%" if r['bets'] > 0 else "-"
        pc = 'green' if r['profit'] >= 0 else 'red'
        ps = '+' if r['profit'] >= 0 else ''
        started_short = (r['started_at'] or "").replace("T", " ")[:19]
        t.add_row(str(r['id']), str(r['game']), str(r['strategy']), f"{r['bets']:,}",
                  wr, f"[{pc}]{ps}{r['profit']:.8f}[/]", f"{r['wagered']:.8f}",
                  started_short)
    console.print(t)


def _json_window(since, until, lane) -> dict:
    return {"since": normalize_window_bound(since), "until": normalize_window_bound(until),
            "lane": int(lane) if lane else None}


def _span_dict(first, last, span_sec, bet_sec) -> dict:
    return {"first": first.isoformat() if first else None,
            "last": last.isoformat() if last else None,
            "span_sec": span_sec, "bet_sec": bet_sec}


def _span_range(span: dict) -> tuple:
    """(first, last) datetimes back from a _span_dict, for the Rich renderer."""
    if not span["first"]:
        return None, None
    return datetime.fromisoformat(span["first"]), datetime.fromisoformat(span["last"])


def _analytics_data(since: str = None, until: str = None, lane: int = None) -> dict:
    """Aggregates over the sessions in the window: totals, time span, by game / strategy /
    lane, top 5 each way."""
    if not os.path.exists(DB_PATH):
        raise _CliError("no_database", "No database found: run a session first.")
    init_db()
    try:
        if lane is not None:
            _check_lane_id(lane)
        where, wparams, _ = stats_date_window(since, until, lane)
    except ValueError as e:
        raise _CliError("invalid_window", str(e), style="red") from None
    conn = _db_conn()
    try:
        span = _span_dict(*sessions_time_span(conn, where, wparams))
    finally:
        conn.close()
    return {
        "window": _json_window(since, until, lane),
        "lifetime": _analytics_lifetime(where, wparams),
        "span": span,
        "by_game": _analytics_by_game(where, wparams),
        "by_strategy": _analytics_by_strategy(where, wparams),
        "by_lane": _analytics_by_lane(where, wparams),
        "top_best": _analytics_top_sessions("profit_desc", 5, where, wparams),
        "top_worst": _analytics_top_sessions("profit_asc", 5, where, wparams),
    }


def cmd_analytics(since: str = None, until: str = None, lane: int = None, as_json: bool = False):
    """Aggregates over saved sessions, optionally windowed by started_at / lane."""
    try:
        data = _analytics_data(since, until, lane)
    except _CliError as e:
        _cli_fail(e, as_json)
        return
    if as_json:
        _print_json(data)
        return
    wlabel = stats_date_window(since, until, lane)[2]
    lifetime = data["lifetime"]
    if lifetime["sessions_total"] == 0:
        console.print("[yellow]No sessions in the DB yet: run a session first.[/]")
        return

    console.print(Rule(
        f"[bold cyan]{'Range' if (since or until or lane) else 'Lifetime'} analytics[/]: "
        f"{lifetime['sessions_total']:,} sessions, "
        f"{lifetime['bets_total']:,} bets, {lifetime['wagered_total']:.8f} wagered"
        f"{wlabel}"))

    p = lifetime['profit_total']
    pc = 'green' if p >= 0 else 'red'
    ps = '+' if p >= 0 else ''
    grid = Table.grid(padding=(0, 2))
    grid.add_row("Total sessions:", f"{lifetime['sessions_total']:,}")
    a_first, a_last = _span_range(data["span"])
    a_span, a_bet = data["span"]["span_sec"], data["span"]["bet_sec"]
    if a_first:
        grid.add_row("Time range:", f"{a_first.isoformat(' ', 'seconds')} → "
                                    f"{a_last.isoformat(' ', 'seconds')}")
    grid.add_row("Time span:",          fmt_duration(a_span))
    grid.add_row("Bet time:",           fmt_duration(a_bet))
    grid.add_row("Sessions in profit:", f"{lifetime['sessions_in_profit']:,}")
    grid.add_row("Sessions in loss:",   f"{lifetime['sessions_in_loss']:,}")
    grid.add_row("Total bets:", f"{lifetime['bets_total']:,}   W: {lifetime['wins_total']:,}   L: {lifetime['losses_total']:,}")
    grid.add_row("Win rate:",           f"{lifetime['win_rate_pct']:.1f}%")
    grid.add_row("Total wagered:",      f"{lifetime['wagered_total']:.8f}")
    grid.add_row("Total P/L:",          f"[{pc}]{ps}{p:.8f}[/]")
    grid.add_row("Best session:",       f"+{lifetime['best_profit']:.8f}")
    grid.add_row("Worst session:",      f"{lifetime['worst_profit']:.8f}")
    console.print(Panel(grid, title="[bold]💰 Overall[/]", border_style=pc))

    _print_analytics_table("[bold]🎲 By game[/]", data["by_game"], "game", "Game")
    _print_analytics_table("[bold]🎯 By strategy[/]", data["by_strategy"], "strategy", "Strategy")
    if len(data["by_lane"]) > 1:
        _print_analytics_table("[bold]🛣 By lane[/]", data["by_lane"], "lane", "Lane")

    _print_top_sessions_table("[bold]🏆 Top 5 best sessions[/]", data["top_best"])
    _print_top_sessions_table("[bold]🔻 Top 5 worst sessions[/]", data["top_worst"])

    console.print("\n[dim]  Use --stats for recent 20 sessions in detail, "
                  "or --session-bets ID to drill into one.[/]\n")


_LAST_BETS_COLS = ("id", "session_id", "timestamp", "amount", "result_value", "state",
                   "profit", "balance_after")


def _last_bets_data(n: int) -> dict:
    """The newest N bets across all sessions, newest first."""
    if not os.path.exists(DB_PATH):
        raise _CliError("no_database", "No database found.")
    init_db()
    conn = _db_conn()
    try:
        rows = conn.execute("""
            SELECT b.id, b.session_id, substr(b.timestamp,1,19),
                   b.amount, b.result_value, b.state, b.profit, b.balance_after
            FROM bets b ORDER BY b.id DESC LIMIT ?
        """, (n,)).fetchall()
    finally:
        conn.close()
    return {"bets": [dict(zip(_LAST_BETS_COLS, r)) for r in rows]}


def cmd_last_bets(n: int, as_json: bool = False):
    """Show last N bets from database."""
    try:
        data = _last_bets_data(n)
    except _CliError as e:
        _cli_fail(e, as_json)
        return
    if as_json:
        _print_json(data)
        return
    rows = [tuple(b[c] for c in _LAST_BETS_COLS) for b in data["bets"]]

    if not rows:
        console.print("[yellow]No bets found.[/]")
        return

    console.print(Rule(f"[bold cyan]Last {len(rows)} Bets[/]"))
    t = Table(box=box.SIMPLE, expand=True)
    t.add_column("Bet",      width=7,  justify="right")
    t.add_column("Sess",     width=5,  justify="center")
    t.add_column("DateTime", width=19)
    t.add_column("Amount",   width=14, justify="right")
    t.add_column("Roll",     width=7,  justify="right")
    t.add_column("W/L",      width=4,  justify="center")
    t.add_column("P/L",      width=15, justify="right")
    t.add_column("Balance",  width=15, justify="right")

    for r in rows:
        bid, sid, dt, amt, roll, st, pnl, bal = r
        rc = "bold green" if st == "win" else "bold red"
        pc = "green" if (pnl or 0) >= 0 else "red"
        ps = "+" if (pnl or 0) >= 0 else ""
        t.add_row(
            str(bid), str(sid), dt or "?",
            f"{amt:.8f}" if amt else "?",
            f"{roll:.2f}" if roll else "?",
            Text("W" if st == "win" else "L", style=rc),
            Text(f"{ps}{pnl:.8f}" if pnl is not None else "?", style=pc),
            f"{bal:.8f}" if bal else "?"
        )
    console.print(t)
    console.print()

def _compute_streak_distribution(conn, session_id: int) -> dict:
    """Compute streak distribution from bets table.
    Returns {"win": {streak_len: count, ...}, "loss": {streak_len: count, ...}}"""
    rows = conn.execute(
        "SELECT state FROM bets WHERE session_id=? ORDER BY id", (session_id,)
    ).fetchall()
    dist = {"win": {}, "loss": {}}
    if not rows:
        return dist
    cur_type = None
    cur_len = 0
    for (st,) in rows:
        kind = "win" if st == "win" else "loss"
        if kind == cur_type:
            cur_len += 1
        else:
            # Record the streak that just ended
            if cur_type and cur_len > 0:
                dist[cur_type][cur_len] = dist[cur_type].get(cur_len, 0) + 1
            cur_type = kind
            cur_len = 1
    # Record the final streak
    if cur_type and cur_len > 0:
        dist[cur_type][cur_len] = dist[cur_type].get(cur_len, 0) + 1
    return dist


_SESSION_BETS_COLS = ("id", "started_at", "ended_at", "currency", "strategy", "base_bet",
                      "multiplier", "total_bets", "wins", "losses", "profit", "wagered",
                      "start_balance", "end_balance", "max_win_streak", "max_loss_streak",
                      "highest_balance", "lowest_balance", "highest_win", "biggest_loss",
                      "bets_per_minute", "bets_per_second", "peak_bps", "low_bps",
                      "peak_bpm", "low_bpm")
_SESSION_BET_ROW_COLS = ("id", "time", "amount", "result_value", "state", "profit",
                         "balance_after")


def _session_uptime_sec(started, ended):
    """Seconds from started_at to ended_at (to now while running), or None when unparseable."""
    try:
        t0 = datetime.fromisoformat(started) if started else None
        t1 = datetime.fromisoformat(ended) if ended else datetime.now()
        return int((t1 - t0).total_seconds()) if t0 else None
    except Exception:
        return None


def _session_bets_data(session_id: int) -> dict:
    """One session's row, its uptime, its win and loss streak lengths, and its last 50 bets."""
    if not os.path.exists(DB_PATH):
        raise _CliError("no_database", "No database found.")
    init_db()
    conn = _db_conn()
    try:
        sess = conn.execute("""
            SELECT id, started_at, ended_at, UPPER(currency), strategy, base_bet, multiplier,
                   total_bets, wins, losses, profit, wagered,
                   start_balance, end_balance,
                   max_win_streak, max_loss_streak,
                   COALESCE(highest_balance, 0), COALESCE(lowest_balance, 0),
                   COALESCE(highest_win, 0), COALESCE(biggest_loss, 0),
                   COALESCE(bets_per_minute, 0), COALESCE(bets_per_second, 0),
                   COALESCE(peak_bps, 0), COALESCE(low_bps, 0),
                   COALESCE(peak_bpm, 0), COALESCE(low_bpm, 0)
            FROM sessions WHERE id = ?
        """, (session_id,)).fetchone()
        if not sess:
            raise _CliError("session_not_found", f"Session #{session_id} not found.", style="red")
        streaks = _compute_streak_distribution(conn, session_id)
        bets = conn.execute("""
            SELECT id, substr(timestamp,12,8), amount, result_value, state, profit, balance_after
            FROM bets WHERE session_id = ? ORDER BY id DESC LIMIT 50
        """, (session_id,)).fetchall()
    finally:
        conn.close()
    session = dict(zip(_SESSION_BETS_COLS, sess))
    return {"session": session,
            "uptime_sec": _session_uptime_sec(session["started_at"], session["ended_at"]),
            "streaks": streaks,
            "bets": [dict(zip(_SESSION_BET_ROW_COLS, r)) for r in bets]}


def cmd_session_bets(session_id: int, as_json: bool = False):
    """Show full detailed stats and bets for a specific session."""
    try:
        data = _session_bets_data(session_id)
    except _CliError as e:
        _cli_fail(e, as_json)
        return
    if as_json:
        _print_json(data)
        return
    sid, started, ended, cur, strat, base, mult, bets, wins, losses, \
        profit, wagered, start_bal, end_bal, mws, mls, \
        hi_bal, lo_bal, hi_win, big_loss, \
        bpm, bps, s_pk_bps, s_lw_bps, s_pk_bpm, s_lw_bpm = (
            data["session"][c] for c in _SESSION_BETS_COLS)

    # safe defaults
    bets = bets or 0; wins = wins or 0; losses = losses or 0
    profit = profit or 0; wagered = wagered or 0
    start_bal = start_bal or 0; end_bal = end_bal or 0
    mws = mws or 0; mls = mls or 0; mult = mult or 0; base = base or 0
    hi_bal = hi_bal or 0; lo_bal = lo_bal or 0
    hi_win = hi_win or 0; big_loss = big_loss or 0
    bpm = bpm or 0; bps = bps or 0
    s_pk_bps = int(s_pk_bps or 0); s_lw_bps = int(s_lw_bps or 0)
    s_pk_bpm = int(s_pk_bpm or 0); s_lw_bpm = int(s_lw_bpm or 0)

    pc = "green" if profit >= 0 else "red"
    ps = "+" if profit >= 0 else ""
    wr = f"{wins/bets*100:.1f}%" if bets > 0 else "-"
    avg_pnl = profit / bets if bets > 0 else 0
    avg_c = "green" if avg_pnl >= 0 else "red"
    avg_s = "+" if avg_pnl >= 0 else ""

    uptime_str = "-"
    if data["uptime_sec"] is not None:
        h, rem = divmod(max(data["uptime_sec"], 0), 3600)
        m, s = divmod(rem, 60)
        uptime_str = f"{h}h {m}m {s}s"

    console.print(Rule(f"[bold cyan]Session #{sid}: Full Stats[/]"))
    console.print(f"  [dim]Started:[/]       {(started or '?').replace('T', ' ')}")
    console.print(f"  [dim]Ended:[/]         {(ended or 'running').replace('T', ' ')}")
    console.print(f"  [dim]Uptime:[/]        {uptime_str}")
    console.print(f"  [dim]Currency:[/]      {cur}")
    console.print(f"  [dim]Strategy:[/]      {strat}  {mult}x  Base: {base:.8f}")
    console.print(f"  [dim]Bets:[/]          {bets}  [dim]W:[/] [green]{wins}[/]  [dim]L:[/] [red]{losses}[/]  [dim]WR:[/] {wr}")
    console.print(f"  [dim]Profit:[/]        [{pc}]{ps}{profit:.8f}[/]")
    console.print(f"  [dim]Wagered:[/]       {wagered:.8f}")
    console.print(f"  [dim]Avg P/L:[/]       [{avg_c}]{avg_s}{avg_pnl:.8f}[/] per bet")
    console.print(f"  [dim]Balance:[/]       {start_bal:.8f} → {end_bal:.8f}")
    console.print(f"  [dim]Peak / Low:[/]    [green]{hi_bal:.8f}[/] / [red]{lo_bal:.8f}[/]")
    console.print(f"  [dim]Best Streaks:[/]  W+{mws}  L-{mls}")
    console.print(f"  [dim]Best Win:[/]      [green]+{hi_win:.8f}[/]")
    console.print(f"  [dim]Worst Loss:[/]    [red]-{big_loss:.8f}[/]")
    console.print(f"  [dim]Speed:[/]         {bps:.1f} avg/s  {bpm:.0f} avg/m  Range: {s_lw_bps}-{s_pk_bps}/s  {s_lw_bpm}-{s_pk_bpm}/m")

    # ── Streak Distribution ──────────────────────────
    console.print()
    console.print(Rule("[bold cyan]Streak Distribution[/]"))

    dist = data["streaks"]

    # Loss streaks
    loss_dist = dist["loss"]
    if loss_dist:
        console.print("  [bold red]Loss Streaks[/]  (how many times each streak length occurred)")
        t_loss = Table(box=box.SIMPLE, show_edge=False, padding=(0, 2))
        t_loss.add_column("Streak", style="bold red", justify="right")
        t_loss.add_column("Count", justify="right")
        t_loss.add_column("", width=30)  # visual bar
        max_count = max(loss_dist.values()) if loss_dist else 1
        for length in sorted(loss_dist.keys()):
            count = loss_dist[length]
            bar_w = int(count / max_count * 25)
            bar = "[red]" + "█" * bar_w + "[/]"
            t_loss.add_row(f"L-{length}", str(count), bar)
        console.print(t_loss)
    else:
        console.print("  [dim]No loss streaks recorded[/]")

    console.print()

    # Win streaks
    win_dist = dist["win"]
    if win_dist:
        console.print("  [bold green]Win Streaks[/]  (how many times each streak length occurred)")
        t_win = Table(box=box.SIMPLE, show_edge=False, padding=(0, 2))
        t_win.add_column("Streak", style="bold green", justify="right")
        t_win.add_column("Count", justify="right")
        t_win.add_column("", width=30)  # visual bar
        max_count = max(win_dist.values()) if win_dist else 1
        for length in sorted(win_dist.keys()):
            count = win_dist[length]
            bar_w = int(count / max_count * 25)
            bar = "[green]" + "█" * bar_w + "[/]"
            t_win.add_row(f"W+{length}", str(count), bar)
        console.print(t_win)
    else:
        console.print("  [dim]No win streaks recorded[/]")

    # ── Recent Bets ──────────────────────────────────
    rows = [tuple(b[c] for c in _SESSION_BET_ROW_COLS) for b in data["bets"]]

    if rows:
        console.print()
        console.print(Rule(f"[bold cyan]Last {len(rows)} Bets[/]"))
        t = Table(box=box.SIMPLE, expand=True)
        t.add_column("Bet",     width=7, justify="right")
        t.add_column("Time",    width=9)
        t.add_column("Amount",  width=14, justify="right")
        t.add_column("Roll",    width=7, justify="right")
        t.add_column("W/L",     width=4, justify="center")
        t.add_column("P/L",     width=15, justify="right")
        t.add_column("Balance", width=15, justify="right")

        for r in rows:
            bid, tm, amt, roll, st, pnl, bal = r
            rc = "bold green" if st == "win" else "bold red"
            pcc = "green" if (pnl or 0) >= 0 else "red"
            pss = "+" if (pnl or 0) >= 0 else ""
            t.add_row(
                str(bid), tm or "?",
                f"{amt:.8f}" if amt else "?",
                f"{roll:.2f}" if roll else "?",
                Text("W" if st == "win" else "L", style=rc),
                Text(f"{pss}{pnl:.8f}" if pnl is not None else "?", style=pcc),
                f"{bal:.8f}" if bal else "?"
            )
        console.print(t)
    console.print()

# ══════════════════════════════════════════════════════════
#  MAIN
# ══════════════════════════════════════════════════════════
# ══════════════════════════════════════════════════════════
#  --config-show / --config-set  (v1.9.0: WolfBet v2.25.0 / v2.28.3)
# ══════════════════════════════════════════════════════════
_CONFIG_SHOW_FIELDS = [
    ("currency",              "Betting currency"),
    ("game",                  "Game (dice only on DuckDice)"),
    ("rule",                  "Dice wins when the roll lands over or under the threshold"),
    ("multiplier",            "Payout multiplier"),
    ("strategy",              "Strategy name"),
    ("strategy_key",          "How the next bet is sized after a win or a loss"),
    ("base_bet",              "Base bet amount"),
    ("loss_mult",             "Loss multiplier (Martingale / WolfRider)"),
    ("win_mult",              "Win multiplier (Paroli / Anti-M)"),
    ("delay_martin_threshold","Delay Martingale N-loss threshold"),
    ("bet_delay",             "Seconds between bets (0 = full speed)"),
    ("max_profit",            "Stop when profit ≥ this"),
    ("max_loss",              "Stop when loss ≥ this"),
    ("max_bets",              "Stop after this many bets"),
    ("max_wins",              "Stop after this many wins"),
    ("stop_on_balance",       "Stop when balance floor reached"),
    ("profit_increment",      "Bump base_bet by this at every profit milestone"),
    ("profit_threshold",      "Profit interval between increments"),
    ("profit_increment_scope", "session = each session's profit · run = total since run start (--run-reset)"),
    ("recurring",             "Auto-restart cycle on non-loss stop"),
    ("recurring_delay",       "Seconds to pause between recurring cycles (0 = back-to-back)"),
    ("streak_reset_losses",   "Restart session on first win after N losses in a row (profit ≥ 0)"),
    ("streak_reset_delay",    "Seconds to pause before the streak-reset restart"),
    ("basebet_pct",           "Base bet as % of balance (0 = off)"),
    ("streak_delay_loss",     "Pause on every Nth loss in a row, as N:seconds (3:2 = 2 s every 3rd loss; 0:0 = off)"),
    ("streak_delay_win",      "Pause on every Nth win in a row, as N:seconds (3:2 = 2 s every 3rd win; 0:0 = off)"),
    ("streak_delay_bets",     "Pause every N bets, as N:seconds (100:5 = 5 s every 100 bets; 0:0 = off)"),
    ("streakbet_loss",        "Multiply the next bet on every Nth loss in a row, as N:factor (4:0.5 = half the bet every 4th loss; 0:1 = off)"),
    ("milestone_bets",        "Milestone every N bets (0 = off)"),
    ("milestone_wins",        "Milestone every N wins (0 = off)"),
    ("milestone_losses",      "Milestone every N losses (0 = off)"),
    ("milestone_profit",      "Milestone every X profit crossed (0 = off)"),
    ("proxy",                 "HTTP/HTTPS/SOCKS5 proxy URL (credentials masked)"),
    ("purge_days",            "Bet-row retention window in days (1-30)"),
    ("db_write_mode",         "How bets are saved: async writes them in batches (default); sync writes each bet at once and is slower"),
    ("events_enabled",        "Send bets, status and lifecycle events to Redis for the dashboard"),
    ("events_url",            "Redis URL for events (set via config-set or DUCKDICE_EVENTS_URL)"),
    ("faucet",                "Faucet mode: bet the free faucet balance (one lane only)"),
    ("custom_rules_text",     "Rule-Based custom rules (JSON per line)"),
    ("balance_goal",          "Stop the bot when the balance reaches this"),
    ("hard_cap",              "Never place a bet that would pass max_loss or the balance floor"),
    ("restart_after_loss",    "New session after a capped loss (needs recurring, hard_cap, max_loss, stop_on_balance)"),
    ("hybrid_recover_at",     "Session loss that switches to the recovery strategy"),
    ("hybrid_recover_strategy", "Strategy the session switches to once its loss reaches the recovery point"),
    ("hybrid_recover_bet",    "First recovery bet, as a multiple of base_bet"),
    ("hybrid_press_at",       "Session profit that switches to the press strategy"),
    ("hybrid_press_floor",    "Profit at which press hands back to the opening strategy"),
    ("hybrid_press_strategy", "Strategy the session switches to once its profit reaches the press point"),
    ("hybrid_press_bet",      "First press bet, as a multiple of base_bet"),
]


def _fmt_config_value(field: str, val) -> str:
    """Render a config value for --config-show. The proxy is always masked."""
    if field == "proxy":
        return f"[cyan]{mask_proxy(val)}[/]" if val else "[dim]direct[/]"
    if field == "events_url":
        return f"[cyan]{_redact_url(val)}[/]" if val else "[dim]off[/]"
    if val is None:
        return "[dim]off[/]"
    if isinstance(val, bool):
        return "[green]on[/]" if val else "[dim]off[/]"
    if isinstance(val, (tuple, list)) and len(val) == 2:
        n, x = val
        return "[dim]off[/]" if not n else f"{n}:{x}"
    if isinstance(val, float):
        if field in ("balance_goal", "hybrid_recover_at", "hybrid_press_at", "hybrid_press_floor",
                     "base_bet", "max_profit", "max_loss", "stop_on_balance",
                     "profit_increment", "profit_threshold", "milestone_profit"):
            return f"{val:.8f}"
        return f"{val:.4f}".rstrip("0").rstrip(".") or "0"
    if isinstance(val, str) and len(val) > 60:
        return val[:57] + "..."
    return str(val)


def _config_show_value(field: str, val):
    """A config value for JSON: credentials masked, streak pairs as lists, the rest as saved."""
    if field == "proxy":
        return mask_proxy(val) if val else None
    if field == "events_url":
        return _redact_url(val) if val else None
    if isinstance(val, tuple):
        return list(val)
    return val


def _pending_restarts() -> dict:
    """Each running lane's saved changes it picks up only on a restart: {lane: [{key, running, saved}]}."""
    pending = {}
    for lane, d, alive in _read_lane_states():
        rows = (d or {}).get("pending_restart") or {}
        if alive and isinstance(rows, dict) and rows:
            pending[str(lane)] = [{"key": k, "running": v[0], "saved": v[1]}
                                  for k, v in sorted(rows.items())
                                  if isinstance(v, list) and len(v) == 2]
    return pending


def _lane_rollout() -> dict:
    """Which code each running lane runs during an update: {lane: new | waiting for session end | old}."""
    return {str(lane): _lane_code(lane, d) for lane, d, alive in _read_lane_states() if alive}


def _config_show_data() -> dict:
    """Saved config (secrets masked), the running daemon's live base bet, lanes and the file's
    metadata. The API key only says whether it is set, and its ends."""
    if not load_config(base_only=True):
        raise _CliError("no_config", "No config saved yet: run the wizard first.",
                        hint="  Try: python3 duckdice.py --setup-only", exit_code=1)
    config = {field: _config_show_value(field, getattr(state, field, None))
              for field, _ in _CONFIG_SHOW_FIELDS}
    live = _monitor_read_state()
    if not (live and _monitor_get_pid(live)):
        live = None
    raw = _read_config_raw() or {}
    overrides = {}
    for lane in sorted(lane_registry(raw)):
        ov = lane_overrides(raw, lane, _LANE_FORBIDDEN_KEYS)
        if ov:
            overrides[str(lane)] = {k: _config_show_value(k, v) for k, v in sorted(ov.items())}
    try:
        st = os.stat(CONFIG_PATH)
        config_file = {"path": CONFIG_PATH, "mode": oct(st.st_mode & 0o777), "size": st.st_size}
    except OSError:
        config_file = None
    return {
        "api_key": {"set": bool(state.api_key), "masked": _mask_key(state.api_key)},
        "config": config,
        "live_base_bet": (float(live["base_bet"])
                          if live and live.get("base_bet") is not None else None),
        "run_bumps": int(live.get("run_bumps") or 0) if live else None,
        "lanes": lanes_count(raw),
        "lane_split": lane_split(raw),
        "lane_overrides": overrides,
        "presets": {name: {k: _config_show_value(k, v) for k, v in sorted(values.items())}
                    for name, values in sorted(preset_block(raw).items())},
        "lane_presets": {str(lane): entry["preset"]
                         for lane, entry in sorted(lane_registry(raw).items())
                         if entry.get("preset") and lane_preset(raw, lane)},
        "pending": _pending_restarts(),
        "rollout": _lane_rollout(),
        "config_file": config_file,
    }


def cmd_config_show(as_json: bool = False):
    """Print the saved config, or the same as one JSON document. No wizard, no side effects."""
    try:
        data = _config_show_data()
    except _CliError as e:
        _cli_fail(e, as_json)
        return
    if as_json:
        _print_json(data)
        return
    tbl = Table(title="DuckDice AutoBot: Current Config",
                title_style="bold cyan", show_lines=False)
    tbl.add_column("Field",       style="bold yellow", no_wrap=True)
    tbl.add_column("Value",       style="cyan")
    tbl.add_column("Description", style="dim")
    key_state = "[bold green](SET)[/]" if state.api_key else "[bold red](NOT SET)[/]"
    tbl.add_row("api_key", f"[dim]{_mask_key(state.api_key)}[/] {key_state}",
                "API key (kept in the host vault: duckctl key)")
    live = _monitor_read_state()
    if not (live and _monitor_get_pid(live)):
        live = None
    for field, desc in _CONFIG_SHOW_FIELDS:
        val = getattr(state, field, None)
        shown = _fmt_config_value(field, val)
        if field == "base_bet" and live and live.get("base_bet") is not None and val is not None:
            live_base = float(live["base_bet"])
            if abs(live_base - float(val)) > 1e-12:
                shown = (f"{shown}  [dim](live {live_base:.8f}, "
                         f"+{int(live.get('run_bumps') or 0)} bumps)[/]")
        tbl.add_row(field, shown, desc)
    console.print(tbl)
    try:
        st = os.stat(CONFIG_PATH)
        console.print(f"\n[dim]Config file:[/] [cyan]{CONFIG_PATH}[/]  "
                      f"[dim]mode={oct(st.st_mode & 0o777)}  size={st.st_size}B[/]")
    except OSError:
        pass
    # v1.10.0 (WolfBet v2.35.0 / v2.36.0): lane count, split mode, overrides.
    raw = _read_config_raw() or {}
    n_lanes, mode = lanes_count(raw), lane_split(raw)
    console.print(f"\n[dim]Lanes:[/] [bold]{n_lanes}[/]  [dim]split:[/] [bold]{mode}[/]"
                  + (f"  [dim]({LANE_SPLIT_HELP[mode]})[/]" if n_lanes > 1 else ""))
    for lane, entry in sorted(lane_registry(raw).items()):
        ov = lane_overrides(raw, lane, _LANE_FORBIDDEN_KEYS)
        named = entry["name"] != default_lane_name(lane)
        if not (ov or named or not entry["enabled"]):
            continue
        label = f"  [magenta]lane{lane}[/]" + (f" [bold]{escape(entry['name'])}[/]" if named else "")
        if not entry["enabled"]:
            label += " [dim](off)[/]"
        parts = ", ".join(f"{k}={_fmt_config_value(k, v)}" for k, v in sorted(ov.items()))
        console.print(label + (f" overrides: {parts}" if parts else ""))
    console.print("[dim]Tweak with:[/] [cyan]python3 duckdice.py --config-set KEY=VALUE ...[/]")


def _parse_config_set_pairs(pairs: list) -> dict:
    """['max_profit=0.005', 'delay=0'] → {'max_profit': '0.005', 'bet_delay': '0'}.

    Applies _TWEAK_ALIAS. Raises ValueError on malformed input or an unknown key.
    """
    out = {}
    for pair in pairs:
        if "=" not in pair:
            raise ValueError(f"Malformed pair (expected KEY=VALUE): {pair!r}")
        key, val = pair.split("=", 1)
        key = key.strip().lower()
        canonical = _TWEAK_ALIAS.get(key, key)
        if canonical not in _TWEAK_PARAMS:
            raise ValueError(
                f"Unknown config field: {key!r}. Valid: {', '.join(sorted(_TWEAK_PARAMS))}")
        out[canonical] = val.strip()
    return out


# Help for the settable keys --config-show does not list.
_SCHEMA_HELP = {
    "key_ref":   "Vault key this lane bets with (restart to apply)",
    "proxy_ref": "Vault proxy this lane uses, off for none (restart to apply)",
}


# The Config page's sections and plain field titles, in the order shown. Every key
# config-set accepts appears once; the schema emits keys in this order.
_CONFIG_LAYOUT = (
    ("Strategy", (
        ("strategy_key", "Strategy"),
        ("loss_mult", "Multiply on loss"),
        ("win_mult", "Multiply on win"),
        ("delay_martin_threshold", "Losses before multiplying"),
        ("custom_rules_text", "Custom rules"),
    )),
    ("Strategy switching", (
        ("hybrid_recover_at", "Switch to recovery at loss"),
        ("hybrid_recover_strategy", "Recovery strategy"),
        ("hybrid_recover_bet", "First recovery bet"),
        ("hybrid_press_at", "Switch to press at profit"),
        ("hybrid_press_strategy", "Press strategy"),
        ("hybrid_press_bet", "First press bet"),
        ("hybrid_press_floor", "Leave press at profit"),
    )),
    ("Game", (
        ("rule", "Dice direction"),
        ("multiplier", "Payout multiplier"),
        ("currency", "Currency"),
    )),
    ("Bet size", (
        ("base_bet", "Base bet"),
        ("basebet_pct", "Base bet as % of balance"),
        ("streakbet_loss", "Change the bet on a losing streak"),
        ("profit_increment", "Raise the base bet by"),
        ("profit_threshold", "Raise it every"),
        ("profit_increment_scope", "Count profit over"),
    )),
    ("Stops", (
        ("max_profit", "Stop at profit"),
        ("max_loss", "Stop at loss"),
        ("max_bets", "Stop after bets"),
        ("max_wins", "Stop after wins"),
        ("stop_on_balance", "Stop at balance floor"),
        ("balance_goal", "Stop at balance goal"),
        ("hard_cap", "Never bet past a stop"),
    )),
    ("Restarts", (
        ("recurring", "New session after a stop"),
        ("recurring_delay", "Pause between sessions"),
        ("restart_after_loss", "New session after a capped loss"),
        ("streak_reset_losses", "Restart after a losing streak"),
        ("streak_reset_delay", "Pause before that restart"),
    )),
    ("Pacing", (
        ("bet_delay", "Pause between bets"),
        ("streak_delay_loss", "Pause on losing streaks"),
        ("streak_delay_win", "Pause on winning streaks"),
        ("streak_delay_bets", "Pause every N bets"),
    )),
    ("Milestones", (
        ("milestone_bets", "Every N bets"),
        ("milestone_wins", "Every N wins"),
        ("milestone_losses", "Every N losses"),
        ("milestone_profit", "Every profit step"),
    )),
    ("Account and connection", (
        ("key_ref", "Vault key"),
        ("proxy", "Proxy"),
        ("proxy_ref", "Proxy from the vault"),
    )),
    ("System", (
        ("db_write_mode", "Bet history writes"),
        ("purge_days", "Keep bet rows for (days)"),
        ("events_enabled", "Send live events"),
        ("events_url", "Events Redis URL"),
    )),
)


_CONFIG_PLACES = tuple((group, key, title)
                       for group, fields in _CONFIG_LAYOUT for key, title in fields)


_VALUELESS_ACTIONS = frozenset({"switch", "stop"})


def _rule_options() -> dict:
    """The wizard's rule menus (condition, fields, operators, actions) for a rule builder."""
    return {
        "cond_types": list(COND_TYPES.values()),
        "seq_modes": [{"key": key, "label": label} for key, label in SEQ_MODES.values()],
        "seq_triggers": list(SEQ_TRIGGERS.values()),
        "profit_fields": list(PROFIT_FIELDS.values()),
        "bet_fields": list(BET_FIELDS.values()),
        "ops": [{"key": key, "label": label} for key, label in CMP_OPS.values()],
        "actions": [{"key": key, "label": label,
                     "value": not (key.startswith("reset_") or key in _VALUELESS_ACTIONS)}
                    for key, label in RULE_ACTIONS.values()],
    }


def _config_schema_data() -> dict:
    """Every key --config-set accepts: value rule, aliases, default, live reload, lane override, help."""
    defaults = BotState()
    aliases = {}
    for alias, key in _TWEAK_ALIAS.items():
        aliases.setdefault(key, []).append(alias)
    helps = {**dict(_CONFIG_SHOW_FIELDS), **_SCHEMA_HELP}
    keys = []
    for group, key, title in _CONFIG_PLACES:
        entry = {"key": key,
                 "off_allowed": False,
                 **_CONFIG_VALUE_RULES[key],
                 "aliases": sorted(aliases.get(key, [])),
                 "default": _config_show_value(key, getattr(defaults, key, None)),
                 "live_reload": key in _LIVE_RELOAD_KEYS,
                 "lane_overridable": key not in _LANE_FORBIDDEN_KEYS,
                 "restart": _SETTINGS[key][0],
                 "help": helps[key],
                 "title": title,
                 "group": group}
        for name in ("choices", "schemes"):
            if name in entry:
                entry[name] = list(entry[name])
        if entry["key"] == "custom_rules_text":
            entry["rule_options"] = _rule_options()
        if entry["key"] in ("strategy_key", "hybrid_recover_strategy", "hybrid_press_strategy"):
            entry["choice_labels"] = {k: f"{STRATEGIES[k][0]} ({k})" for k in entry["choices"]}
        keys.append(entry)
    return {"keys": keys,
            "lanes": {"count": {"min": 1, "max": lanes_max(_read_config_raw() or {})},
                      "split": {"choices": list(LANE_SPLIT_MODES)},
                      "override_lanes": {"min": 1, "max": LANE_ID_MAX},
                      "unset_values": list(LANE_UNSET_VALUES),
                      "presets": {"name_pattern": PRESET_NAME_RE.pattern}}}


def cmd_config_set(pairs: list, dry_run: bool = False, as_json: bool = False) -> int:
    """Apply KEY=VALUE to the saved config, then restart the lanes whose account changed.
    A refused pair exits with its code; nothing is written."""
    before = _lane_accounts(_read_config_raw() or {})
    rc = _config_set_write(pairs, dry_run, as_json)
    if rc:
        sys.exit(rc)
    if not dry_run:
        _restart_changed_lanes(before, _lane_accounts(_read_config_raw() or {}))
    return 0


def _lane_accounts(raw: dict) -> dict:
    """{lane: (key_ref, currency, proxy_ref)} for the enabled lanes: what a restart must pick
    up. A plain proxy URL applies live, so it is not part of it."""
    reg = lane_registry(raw)
    out = {}
    for lane in sorted(reg):
        if reg[lane]["enabled"]:
            key_ref, currency, _, proxy_ref = lane_account(raw, lane, _LANE_FORBIDDEN_KEYS,
                                                           VAULT_KEY_ID)
            out[lane] = (key_ref, currency, proxy_ref)
    return out


def _lane_running(lane: int) -> bool:
    try:
        with open(lane_path(_BASE_PID_PATH, lane)) as f:
            os.kill(int(f.read().strip()), 0)
        return True
    except (OSError, ValueError):
        return False


def _restart_lane(lane: int) -> bool:
    """Restart one lane's unit (lane 1 is the main service). False when systemd can't do it."""
    import shutil
    import subprocess
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return False
    unit = "duckdice" if lane <= 1 else f"duckdice-lane@{lane}"
    try:
        done = subprocess.run([systemctl, "--user", "restart", unit],
                              capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0


def _restart_changed_lanes(before: dict, after: dict) -> None:
    """Restart, one by one, the running lanes whose key, currency or vault proxy changed."""
    for lane, account in after.items():
        if lane not in before or before[lane] == account or not _lane_running(lane):
            continue
        if _restart_lane(lane):
            console.print(f"Lane {lane} restarted: its key, currency or proxy changed.")
        else:
            console.print(f"[yellow]Restart lane {lane} to apply: [cyan]duckctl restart {lane}[/][/]")


def _config_set_plan(pairs: list) -> dict:
    """Validate every --config-set pair and work out the result, writing and signalling nothing.

    Lane pairs are checked first and the base pairs last, the order the writes happen in, so
    state ends up holding the new base config. Returns {"lanes": _plan_lane_changes result or
    None, "parsed", "old", "before", "msgs"}. Raises _CliError with the message and exit code
    the command has always used.
    """
    for p in pairs:
        key = p.split("=", 1)[0].strip().lower()
        if key.split(".", 1)[-1] == "api_key":
            raise _CliError("api_key_refused", "Refusing to write api_key via --config-set.",
                            style="red", exit_code=2,
                            hint="  Add it to the host vault with: duckctl key add ID "
                                 "(hidden prompt, never in shell history / process args).")
    # lanes=N, lanes_max=N, lane_split=MODE, laneK.name=NAME and laneK.key=value write the
    # lane registry directly.
    try:
        pairs, per_lane, block = split_registry_pairs(pairs, presets=True)
    except ValueError as e:
        raise _CliError("invalid_argument", f"Invalid --config-set argument: {e}",
                        style="red", exit_code=2) from None
    plan = {"lanes": None, "parsed": {}, "old": {}, "before": {}, "msgs": []}
    if per_lane or block:
        plan["lanes"] = _plan_lane_changes(per_lane, block)
        if not pairs:
            return plan
    try:
        parsed = _parse_config_set_pairs(pairs)
    except ValueError as e:
        raise _CliError("invalid_argument", f"Invalid --config-set argument: {e}",
                        style="red", exit_code=2) from None
    if not load_config(base_only=True):
        raise _CliError("no_config", "No config saved yet: run the wizard first.",
                        hint="  Try: python3 duckdice.py --setup-only", exit_code=1)
    keys = list(_CONFIG_KEYS) + list(_STREAK_TUPLE_KEYS)
    plan["before"] = {k: getattr(state, k, None) for k in keys}
    plan["old"] = {k: getattr(state, k, None) for k in parsed}
    try:
        plan["msgs"] = _apply_mutation(parsed) or []
    except ValueError as e:
        raise _CliError("invalid_value", f"Mutation failed: {e}", style="red",
                        exit_code=2) from None
    plan["parsed"] = parsed
    return plan


def _dry_run_value(key: str, value):
    if key in _STREAK_TUPLE_KEYS and isinstance(value, str):
        value = parse_streak_delay(value)
    return _config_show_value(key, value)


def _config_dry_run_data(plan: dict) -> dict:
    """The diff a config-set would write: base keys (given and derived), lane overrides, warnings.

    A lane entry with removed=True drops the override, so the lane uses the base value again.
    """
    def entry(key, old, new):
        return {"key": key, "old": _dry_run_value(key, old), "new": _dry_run_value(key, new),
                "apply": "live" if key in _LIVE_RELOAD_KEYS or key == "name" else "restart"}

    base, lanes, presets, warnings = [], {}, {}, []
    lane_plan = plan["lanes"] or {}
    for c in lane_plan.get("changes", []):
        if c["lane"] is None:
            # Count and bet shares change without a restart; budget shares wait for each lane's.
            budget = c["key"] == "lane_split" and bool({c["old"], c["new"]} & {"budget", "both"})
            base.append({**entry(c["key"], c["old"], c["new"]),
                         "apply": "restart" if budget else "live"})
        elif c["key"] == "preset":
            moved = lane_plan["followed"].get(c["lane"], {})
            lanes.setdefault(str(c["lane"]), []).append(
                {"key": "preset", "old": c["old"], "new": c["new"], "removed": c["removed"],
                 "apply": "restart" if _restart_only(moved) else "live"})
        else:
            lanes.setdefault(str(c["lane"]), []).append(
                {**entry(c["key"], c["old"], c["new"]), "removed": c["removed"]})
    for lane, moved in lane_plan.get("followed", {}).items():
        rows = lanes.setdefault(str(lane), [])
        shown = {r["key"] for r in rows}
        rows += [{**entry(k, old, new), "removed": False}
                 for k, (old, new) in moved.items() if k not in shown]
    for name, rows in lane_plan.get("preset_changes", {}).items():
        presets[name] = ([{"key": "preset", "old": name, "new": None, "removed": True,
                           "apply": "live"}] if rows == PRESET_DELETE else
                         [{**entry(r["key"], r["old"], r["new"]), "removed": r["removed"]}
                          for r in rows])
    if plan["parsed"]:
        for k in plan["parsed"]:
            base.append(entry(k, plan["old"][k], getattr(state, k, None)))
        for k, v in plan["before"].items():
            if k not in plan["parsed"] and getattr(state, k, None) != v:
                base.append(entry(k, v, getattr(state, k, None)))
    if (any(c["lane"] is None for c in lane_plan.get("changes", []))
            and (lane_plan["split"] or lane_split(lane_plan["raw"])) in ("budget", "both")):
        warnings.append("Budget shares update when each lane restarts: duckctl restart K.")
    warnings += [m[1:].strip() for m in plan["msgs"] if isinstance(m, str) and m.startswith("\u26a0")]
    return {"base": base, "lanes": {k: v for k, v in lanes.items() if v}, "presets": presets,
            "warnings": warnings}


def _print_config_dry_run(data: dict) -> None:
    console.print(Rule("[bold cyan]Dry run: nothing saved[/]"))
    rows = [("", e) for e in data["base"]]
    rows += [(f"lane{lane}.", e) for lane, entries in data["lanes"].items() for e in entries]
    rows += [(f"preset.{name}.", e) for name, entries in data["presets"].items() for e in entries]
    for prefix, e in rows:
        unset = "deleted" if prefix.startswith("preset.") and e["key"] == "preset" else "base"
        new = unset if e.get("removed") else _fmt_config_value(e["key"], e["new"])
        console.print(f"  [yellow]{prefix}{escape(e['key'])}[/]: "
                      f"[dim]{_fmt_config_value(e['key'], e['old'])}[/]"
                      f"  ->  [green]{new}[/]  [dim]({e['apply']})[/]")
    for w in data["warnings"]:
        console.print(f"  [yellow]\u26a0 {w}[/]")


def _config_set_write(pairs: list, dry_run: bool = False, as_json: bool = False) -> int:
    """Apply KEY=VALUE pairs to the saved config, save it, then SIGHUP a running daemon.

    Every pair is validated before anything is written, so a bad pair leaves the file and the
    running lanes untouched. With dry_run, print the diff instead (JSON with as_json) and write
    or signal nothing. Returns the exit code.
    """
    try:
        plan = _config_set_plan(pairs)
    except _CliError as e:
        _cli_report(e, as_json)
        return e.exit_code or 0
    if dry_run:
        data = _config_dry_run_data(plan)
        if as_json:
            _print_json(data)
        else:
            _print_config_dry_run(data)
        return 0
    if plan["lanes"]:
        _write_lane_plan(plan["lanes"])
    parsed = plan["parsed"]
    if not parsed:
        return 0
    old, mutation_msgs = plan["old"], plan["msgs"]

    save_config()
    console.print(Rule("[bold cyan]Config updated[/]"))
    for k in parsed:
        console.print(f"  [yellow]{k}[/]: [dim]{_fmt_config_value(k, old[k])}[/]"
                      f"  \u2192  [green]{_fmt_config_value(k, getattr(state, k, None))}[/]")
    for m in mutation_msgs:
        if isinstance(m, str) and m.startswith("\u26a0"):
            console.print(f"  [yellow]{m}[/]")
    console.print(f"\n[dim]Saved to[/] [cyan]{CONFIG_PATH}[/]")

    unsafe = _restart_only(parsed)
    if unsafe:
        console.print(f"[yellow]Restart every lane to apply:[/] {', '.join(unsafe)} "
                      "[dim](duckctl restart).[/]")
    _signal_base_daemon()
    # The base config is shared: reload the other registry lanes too.
    n_lanes = _signal_lane_daemons([k for k in lane_ids(_read_config_raw() or {}) if k > 1])
    if n_lanes:
        console.print(f"[dim]{n_lanes} more lane(s) reloaded live config.[/]")
    return 0


def _signal_base_daemon() -> None:
    """SIGHUP the lane-1 daemon (classic pid file) and say what happened."""
    pid_path = _BASE_PID_PATH
    try:
        if not os.path.exists(pid_path):
            console.print("[dim]Daemon not running; changes apply on next [cyan]duckctl start[/].[/]")
            return
        with open(pid_path) as f:
            daemon_pid = int(f.read().strip())
        if not hasattr(signal, "SIGHUP"):
            console.print("[dim]SIGHUP not supported on this platform; restart the daemon to apply.[/]")
            return
        os.kill(daemon_pid, signal.SIGHUP)
        console.print("[dim]Daemon reloaded live config.[/]")
    except (OSError, ValueError):
        console.print("[dim]Daemon PID stale; changes apply on next [cyan]duckctl start[/].[/]")


def _encode_config_value(k, v):
    if k in _STREAK_TUPLE_KEYS:
        return _encode_streak_tuple(v)
    return v


def _lane_override_changes(lane_pairs: list):
    """v1.10.0 (WolfBet v2.35.0): validate laneK.* pairs through the normal
    mutation path. Returns (sets, removals): sets = {key: encoded value},
    including derived fields (bet_value after multiplier); removals = keys
    whose override goes away (value default / unset / inherit)."""
    removals, to_set = set(), []
    for pair in lane_pairs:
        k, v = pair.split("=", 1)
        canon = _TWEAK_ALIAS.get(k.strip().lower(), k.strip().lower())
        check_lane_keys([canon], _LANE_FORBIDDEN_KEYS)
        if canon == "proxy" and "@" in v:
            raise ValueError("a proxy with a password goes in the vault: add it with "
                             "duckctl key add ID --kind proxy and set proxy_ref")
        if v.strip().lower() in LANE_UNSET_VALUES:
            removals.add(canon)
        else:
            to_set.append(pair)
    parsed = _parse_config_set_pairs(to_set) if to_set else {}
    check_lane_keys(parsed, _LANE_FORBIDDEN_KEYS)
    if not load_config(base_only=True):
        raise ValueError("No config saved yet: run the wizard first.")
    keys = list(_CONFIG_KEYS) + list(_STREAK_TUPLE_KEYS)
    before = {k: getattr(state, k, None) for k in keys}
    _apply_mutation(parsed)
    changes = {k: _encode_config_value(k, getattr(state, k, None))
               for k in keys if getattr(state, k, None) != before[k]}
    for k in parsed:   # same value as base still pins the override
        changes.setdefault(k, _encode_config_value(k, getattr(state, k, None)))
    check_lane_keys(changes, _LANE_FORBIDDEN_KEYS)
    return changes, removals


def _signal_lane_daemons(lanes=None) -> int:
    """SIGHUP every running lane daemon (or just `lanes`). Returns count signalled."""
    if not hasattr(signal, "SIGHUP"):
        return 0
    n = 0
    for k in (lanes if lanes is not None else lane_ids(_read_config_raw() or {})):
        try:
            with open(lane_path(_BASE_PID_PATH, k)) as f:
                os.kill(int(f.read().strip()), signal.SIGHUP)
            n += 1
        except (OSError, ValueError):
            continue
    return n


def _backup_config_once(suffix: str, reason: str) -> None:
    """Copy the config file to CONFIG_PATH + suffix (0600) unless that copy already exists."""
    backup = CONFIG_PATH + suffix
    if os.path.exists(backup) or not os.path.exists(CONFIG_PATH):
        return
    try:
        fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as out, open(CONFIG_PATH, "rb") as src:
            out.write(src.read())
    except OSError as e:
        logger.warning("could not back up the config before %s: %s", reason, e)


def _save_lane_registry(raw: dict, reg: dict, next_id: int, split=None, limit=None) -> None:
    """Write the lane registry; a config still in the numbered-lanes shape is copied once to
    `.pre-registry` first, so older code can be restored."""
    old = raw.get("lanes")
    if isinstance(old, dict) and "items" not in old:
        _backup_config_once(".pre-registry", "the lane registry")
    raw["lanes"] = registry_block(raw, reg, next_id, split, limit)
    _write_config_raw(raw)


def _signal_share_change(before: dict, after: dict) -> None:
    """After the lane count changes, bring the remaining lanes their new share.

    With the bet split each running lane reloads, so its base bet / lanes follows at once.
    The budget share (balance / lanes) is fixed when a lane starts, so it waits for a restart.
    """
    if lanes_count(before) == lanes_count(after):
        return
    split = lane_split(after)
    if split in ("bet", "both"):
        enabled = [lane for lane, entry in lane_registry(after).items() if entry["enabled"]]
        n = _signal_lane_daemons(enabled)
        if n:
            console.print(f"[dim]{n} running lane(s) reloaded their base bet share.[/]")
    if split in ("budget", "both"):
        console.print("[dim]Budget shares update when each lane restarts: "
                      "[cyan]duckctl restart K[/].[/]")


def _plan_lane_changes(per_lane: dict, block: dict) -> dict:
    """Validate lanes=N, lanes_max, lane_split, lane names and overrides and build the lanes block.

    Returns {"raw": config with the new registry, "before": the config as read, "reg",
    "next_id", "split", "limit", "count", "changes": [...], "lanes": [K, ...]}; each change is
    {lane (None for the lanes-wide settings), key, old, new, removed}.
    """
    raw = _read_config_raw()
    if raw is None:
        raise _CliError("no_config", "No config saved yet: run the wizard first.", exit_code=1)
    before = json.loads(json.dumps(raw))
    reg = lane_registry(raw)
    next_id = next_lane_id(raw, reg)
    count, split, limit = block.get("count"), block.get("split"), block.get("max")
    # The faucet balance can't be split between lanes.
    refusal = _faucet_lanes_conflict(count if count is not None else lanes_count(raw),
                                     raw.get("faucet"))
    if refusal and count is not None:
        raise _CliError("invalid_value", f"Refusing lanes={count}: {refusal}", style="red",
                        exit_code=2)
    changes = []
    effective_limit = limit if limit is not None else lanes_max(raw)
    if limit is not None:
        changes.append({"lane": None, "key": "lanes_max", "old": lanes_max(raw), "new": limit,
                        "removed": False})
    if count is not None:
        if count > effective_limit:
            raise _CliError("invalid_argument",
                            f"Invalid --config-set argument: lanes must be 1-{effective_limit}, "
                            f"got {count}", style="red", exit_code=2,
                            hint="  Raise the limit with: duckctl lanes --max N")
        changes.append({"lane": None, "key": "lanes", "old": lanes_count(raw), "new": count,
                        "removed": False})
        try:
            next_id = set_enabled_count(reg, count, next_id)
        except ValueError as e:
            raise _CliError("invalid_argument", f"Invalid --config-set argument: {e}",
                            style="red", exit_code=2) from None
    running = sum(1 for entry in reg.values() if entry["enabled"])
    if limit is not None and limit < running:
        raise _CliError("invalid_argument",
                        f"Invalid --config-set argument: lanes_max can't be below the "
                        f"{running} lane(s) configured", style="red", exit_code=2)
    if split is not None:
        changes.append({"lane": None, "key": "lane_split", "old": lane_split(raw), "new": split,
                        "removed": False})
    presets, preset_changes = _plan_preset_changes(raw, block.get("presets") or {})
    for lane, lane_pairs in sorted(per_lane.items()):
        names = [p.split("=", 1)[1] for p in lane_pairs if p.startswith("name=")]
        picks = [p.split("=", 1)[1] for p in lane_pairs if p.startswith("preset=")]
        lane_pairs = [p for p in lane_pairs if not p.startswith(("name=", "preset="))]
        entry = reg.setdefault(lane, {"name": default_lane_name(lane), "enabled": False,
                                      "overrides": {}})
        for name in names[-1:]:
            changes.append({"lane": lane, "key": "name", "old": entry["name"], "new": name,
                            "removed": False})
            entry["name"] = name
        for pick in picks[-1:]:
            new = None if pick in LANE_UNSET_VALUES else pick
            if new is not None and new not in presets:
                raise _CliError("invalid_lane_override",
                                f"Invalid lane{lane} preset: there is no preset {new}",
                                style="red", exit_code=2)
            changes.append({"lane": lane, "key": "preset", "old": entry.get("preset"),
                            "new": new, "removed": new is None})
            if new is None:
                entry.pop("preset", None)
            else:
                entry["preset"] = new
        if not lane_pairs:
            continue
        try:
            sets, removals = _lane_override_changes(lane_pairs)
        except ValueError as e:
            raise _CliError("invalid_lane_override", f"Invalid lane{lane} override: {e}",
                            style="red", exit_code=2) from None
        ov = entry["overrides"]
        for k in sorted(removals):
            changes.append({"lane": lane, "key": k, "old": ov.pop(k, None), "new": None,
                            "removed": True})
        for k, v in sets.items():
            changes.append({"lane": lane, "key": k, "old": ov.get(k), "new": v, "removed": False})
            ov[k] = v
    next_id = max(next_id, max(reg) + 1)
    after = {**raw, "lanes": registry_block(raw, reg, next_id, split, limit), "presets": presets}
    for name, change in preset_changes.items():
        users = preset_users(after, name)
        if change == PRESET_DELETE and users:
            raise _CliError("invalid_argument",
                            f"Preset {name} is in use by lane(s) {', '.join(map(str, users))}: "
                            "move them to Base or another preset first.",
                            style="red", exit_code=2)
    if presets or "presets" in raw:
        raw["presets"] = presets
    followed = _lanes_following_presets(before, after)
    return {"raw": raw, "before": before, "reg": reg, "next_id": next_id,
            "split": split, "limit": limit, "count": count, "changes": changes,
            "preset_changes": preset_changes,
            "followed": followed, "lanes": sorted(set(per_lane) | set(followed))}


def _plan_preset_changes(raw: dict, given: dict) -> tuple:
    """Validate preset.NAME.* pairs like lane overrides: (presets after, {name: rows or delete}).

    Each row is {key, old, new, removed}. Delete is checked against the lanes by the caller,
    once this change's own lane picks are in.
    """
    presets = preset_block(raw)
    planned: dict = {}
    for name, pairs in given.items():
        if pairs == PRESET_DELETE:
            if name not in presets:
                raise _CliError("invalid_argument", f"There is no preset {name} to delete.",
                                style="red", exit_code=2)
            presets.pop(name)
            planned[name] = PRESET_DELETE
            continue
        try:
            sets, removals = _lane_override_changes(pairs)
        except ValueError as e:
            raise _CliError("invalid_lane_override", f"Invalid preset {name}: {e}",
                            style="red", exit_code=2) from None
        values = presets.setdefault(name, {})
        rows = [{"key": k, "old": values.pop(k, None), "new": None, "removed": True}
                for k in sorted(removals)]
        for k, v in sets.items():
            rows.append({"key": k, "old": values.get(k), "new": v, "removed": False})
            values[k] = v
        planned[name] = rows
    if len(presets) > PRESETS_MAX:
        raise _CliError("invalid_argument", f"At most {PRESETS_MAX} presets: delete one first.",
                        style="red", exit_code=2)
    return presets, planned


def _lanes_following_presets(before: dict, after: dict) -> dict:
    """{lane: {key: (old, new)}} for every lane whose preset values or preset pick changed."""
    def preset_values(cfg: dict, lane: int) -> dict:
        name = lane_preset(cfg, lane)
        return preset_block(cfg)[name] if name else {}

    out = {}
    for lane in sorted(lane_registry(after)):
        old_p, new_p = preset_values(before, lane), preset_values(after, lane)
        picked = lane_preset(before, lane) != lane_preset(after, lane)
        if old_p == new_p and not picked:
            continue
        old_cfg = {**before, **lane_source(before, lane, _LANE_FORBIDDEN_KEYS)}
        new_cfg = {**after, **lane_source(after, lane, _LANE_FORBIDDEN_KEYS)}
        diff = {k: (old_cfg.get(k), new_cfg.get(k)) for k in sorted(set(old_p) | set(new_p))
                if k not in _LANE_FORBIDDEN_KEYS and old_cfg.get(k) != new_cfg.get(k)}
        if diff or picked:
            out[lane] = diff
    return out


def _write_lane_plan(lp: dict) -> None:
    """Write the planned lane registry, print each change and SIGHUP the lanes it touched."""
    lines, waiting = [], {}
    for c in lp["changes"]:
        k, lane = c["key"], c["lane"]
        if lane is None and k in ("lanes", "lanes_max"):
            lines.append(f"  [yellow]{k}[/]: [dim]{c['old']}[/]  \u2192  [green]{c['new']}[/]")
        elif lane is None:
            lines.append(f"  [yellow]lane_split[/]: [dim]{c['old']}[/]  \u2192  [green]{c['new']}[/]  "
                         f"[dim]({LANE_SPLIT_HELP[c['new']]})[/]")
        elif k == "name":
            lines.append(f"  [yellow]lane{lane}.name[/]: [dim]{escape(c['old'])}[/]  \u2192  "
                         f"[green]{escape(c['new'])}[/]")
        elif k == "preset":
            lines.append(f"  [yellow]lane{lane}.preset[/]: [dim]{c['old'] or 'Base'}[/]  ->  "
                         f"[green]{c['new'] or 'Base'}[/]")
        else:
            waiting.setdefault(lane, []).append(k)
            if c["removed"]:
                lines.append(f"  [yellow]lane{lane}.{k}[/]: [dim]override removed (uses base)[/]")
            else:
                v = c["new"]
                shown = parse_streak_delay(v) if k in _STREAK_TUPLE_KEYS else v
                lines.append(f"  [yellow]lane{lane}.{k}[/]  \u2192  [green]{_fmt_config_value(k, shown)}[/]")
    for name, rows in lp.get("preset_changes", {}).items():
        if rows == PRESET_DELETE:
            lines.append(f"  [yellow]preset {name}[/]: [dim]deleted[/]")
            continue
        for r in rows:
            v = parse_streak_delay(r["new"]) if r["key"] in _STREAK_TUPLE_KEYS else r["new"]
            shown = ("[dim]not set in preset[/]" if r["removed"] else
                     f"[green]{_fmt_config_value(r['key'], v)}[/]")
            lines.append(f"  [yellow]preset.{name}.{r['key']}[/]  ->  {shown}")
    for lane, moved in lp.get("followed", {}).items():
        waiting.setdefault(lane, []).extend(moved)
    _save_lane_registry(lp["raw"], lp["reg"], lp["next_id"], lp["split"], lp["limit"])
    console.print(Rule("[bold cyan]Lane config updated[/]"))
    for line in lines:
        console.print(line)
    console.print(f"\n[dim]Saved to[/] [cyan]{CONFIG_PATH}[/]")
    for lane, keys in sorted(waiting.items()):
        if later := _restart_only(keys):
            console.print(f"[yellow]Restart lane {lane} to apply:[/] {', '.join(later)} "
                          f"[dim](duckctl restart {lane}).[/]")
    if lp["lanes"]:
        n = _signal_lane_daemons(lp["lanes"])
        if n:
            console.print(f"[dim]{n} running lane(s) reloaded live config "
                          "(restart-only fields apply on the next start).[/]")
    if lp["count"] is not None:
        _signal_share_change(lp["before"], lp["raw"])
    elif lp["split"] is not None:
        console.print("[dim]lane_split applies on the next lane start: run "
                      "[cyan]duckctl restart[/].[/]")


def _key_users(key_id: str, kind: str) -> list:
    """The enabled lanes that bet with vault entry `key_id`: as their key, or their proxy."""
    if kind == "telegram":
        return []
    at = 0 if kind == "key" else 2
    return [lane for lane, account in _lane_accounts(_read_config_raw() or {}).items()
            if account[at] == key_id]


def _read_secret(kind: str) -> str:
    """One line of stdin: a secret travels there so it never shows in a process list."""
    secret = sys.stdin.readline().rstrip("\r\n")
    check_secret(secret, kind)
    return secret


def _key_row(info) -> dict:
    """One vault entry as the dashboard's Keys page reads it; never the secret."""
    return {"id": info.key_id, "label": info.label, "kind": info.kind, "last4": info.last4,
            "owner_user_id": info.owner_user_id, "created_at": info.created_at,
            "rotated_at": info.rotated_at, "used_by_lanes": _key_users(info.key_id, info.kind)}


def _key_note(action: str, kind: str) -> str | None:
    if kind == "telegram":
        return "Restart the Telegram bot to use the new token."
    if action == "rotate":
        what = "proxy" if kind == "proxy" else "key"
        return f"Lanes using this {what} pick up the new one when they restart."
    return None


def cmd_key(action: str, key_id: str | None = None, label: str | None = None,
            kind: str = "key", owner: int | None = None, as_json: bool = False) -> int:
    """List, add, rotate or delete vault entries, as Rich or as one JSON document.

    No secret is ever printed or logged. A rotate keeps the entry's owner.
    """
    try:
        vault = Vault(VAULT_SERVICE)
        if action == "list":
            infos = vault.keys()
            if as_json:
                _print_json({"keys": [_key_row(info) for info in infos]})
                return 0
            t = Table(title="Vault keys", title_style="bold cyan", box=box.SIMPLE)
            for col in ("Id", "Kind", "Label", "Ends", "Lanes"):
                t.add_column(col)
            for info in infos:
                lanes = ", ".join(str(k) for k in _key_users(info.key_id, info.kind)) or "-"
                t.add_row(info.key_id, info.kind, escape(info.label), info.last4, lanes)
            console.print(t)
            return 0
        if not KEY_ID_RE.match(key_id or ""):
            raise _CliError("invalid_argument",
                            "key id must be 1-32 lowercase letters, digits, _ or -",
                            style="red", exit_code=2)
        old = vault.info(key_id)
        if action == "put":
            if (kind == "telegram") != (key_id == TG_KEY_ID):
                raise _CliError("invalid_argument",
                                f"The Telegram bot token is stored as {TG_KEY_ID}, and only there.",
                                style="red", exit_code=2)
            if old is not None:
                raise _CliError("key_exists", f"A key named {key_id} already exists.",
                                style="red", exit_code=2)
        elif old is None:
            raise _CliError("key_unknown", f"No key named {key_id}.", style="red", exit_code=2)
        if action == "delete":
            users = _key_users(key_id, old.kind)
            if users:
                raise _CliError("key_in_use",
                                f"This key is used by lane {', '.join(str(k) for k in users)}. "
                                "Move the lanes to another key first.", style="red", exit_code=2)
            vault.delete(key_id)
            logger.info("Vault key %s deleted", key_id)
            if as_json:
                _print_json({"deleted": key_id})
            else:
                console.print(f"Key {key_id} deleted.")
            return 0
        kind = old.kind if old else kind
        try:
            secret = _read_secret(kind)
        except ValueError as e:
            raise _CliError("invalid_secret", str(e), style="red", exit_code=2) from None
        info = vault.put(key_id, secret, label or (old.label if old else key_id),
                         old.owner_user_id if old else owner, kind=kind)
    except _CliError as e:
        _cli_report(e, as_json)
        return e.exit_code or 0
    except ValueError as e:
        _cli_report(_CliError("invalid_argument", str(e), style="red", exit_code=2), as_json)
        return 2
    except (VaultError, OSError) as e:
        logger.warning("Key vault unavailable: %s", e)
        _cli_report(_CliError("vault_unavailable", "The key vault can't be used on this host.",
                              style="red", exit_code=1), as_json)
        return 1
    logger.info("Vault key %s %s", key_id, "added" if action == "put" else "rotated")
    if as_json:
        _print_json({"key": _key_row(info), "note": _key_note(action, kind)})
        return 0
    done = "added" if action == "put" else "rotated"
    console.print(f"Key {key_id} {done} (ends {info.last4}).")
    if kind == "telegram":
        console.print("Restart the Telegram bot to use it: duckctl tg restart")
    elif action == "rotate":
        console.print("Lanes using it pick up the new one when they restart.")
    return 0


def cmd_lane_add(name: str, src=None) -> int:
    """Add one enabled lane named `name`, copying lane `src`'s overrides."""
    src = 1 if src is None else int(src)
    name = (name or "").strip()
    if not LANE_NAME_RE.match(name):
        console.print(f"[red]{LANE_NAME_HELP}[/]")
        return 2
    raw = _read_config_raw()
    if raw is None:
        console.print("[yellow]No config saved yet: run the wizard first.[/]")
        return 1
    before = json.loads(json.dumps(raw))
    reg = lane_registry(raw)
    if src not in reg:
        console.print(f"[red]No lane {src}.[/]")
        return 2
    limit, running = lanes_max(raw), lanes_count(raw)
    if running >= limit:
        console.print(f"[red]This bot already runs {running} lane(s), the limit.[/]")
        console.print("[dim]  Raise it with: duckctl lanes --max N[/]")
        return 2
    refusal = _faucet_lanes_conflict(running + 1, raw.get("faucet"))
    if refusal:
        console.print(f"[red]Refusing lane add:[/] {refusal}")
        return 2
    lane = next_lane_id(raw, reg)
    if lane > LANE_ID_MAX:
        console.print(f"[red]Lane ids run out at {LANE_ID_MAX}: removed ids are never reused.[/]")
        return 2
    overrides = dict(reg[src]["overrides"])
    reg[lane] = {"name": name, "enabled": True, "overrides": overrides}
    _save_lane_registry(raw, reg, lane + 1)
    copied = f" with lane {src}'s overrides" if overrides else ""
    console.print(f"Lane {lane} ({escape(name)}) added{copied}.")
    _signal_share_change(before, raw)
    return 0


def cmd_lane_stopped(lane: int, stopped: bool) -> int:
    """Remember that the owner stopped lane `lane`, or forget it once the lane is started again.

    Only duckctl's own start, stop and restart of that lane call this; the lane's process is
    not touched.
    """
    raw = _read_config_raw()
    if not raw:
        console.print("[yellow]No config saved yet: run the wizard first.[/]")
        return 1
    reg = lane_registry(raw)
    if lane not in reg:
        console.print(f"[red]No lane {lane}.[/]")
        return 2
    if bool(reg[lane].get("stopped")) != stopped:
        set_lane_stopped(reg, lane, stopped)
        _save_lane_registry(raw, reg, next_lane_id(raw, reg))
    return 0


def _remember_pause(paused: bool) -> None:
    """Keep a remote pause across restarts: the lane's marker is read once when it starts.

    Runs on the pause and resume signals only, never per bet.
    """
    path = lane_path(PAUSE_PATH, state.lane)
    try:
        if paused:
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600))
        elif os.path.exists(path):
            os.remove(path)
    except OSError as e:
        logger.warning("Lane %d: pause marker not saved: %s", state.lane, e)


def _restore_pause() -> None:
    """A lane paused when it stopped starts paused, until it is resumed."""
    if os.path.exists(lane_path(PAUSE_PATH, state.lane)):
        state.paused = True
        state.status = "PAUSED (remote)"
        logger.warning("Lane %d: starts paused, as it was when it stopped", state.lane)


def cmd_lane_drain(lane: int, action: str) -> int:
    """Ask lane `lane` to restart or be removed when its current session ends, or cancel that."""
    if action == "remove" and lane == 1:
        console.print("[red]Lane 1 holds the base config and can't be removed.[/]")
        return 2
    raw = _read_config_raw()
    if raw is None:
        console.print("[yellow]No config saved yet: run the wizard first.[/]")
        return 1
    if lane not in lane_registry(raw):
        console.print(f"[red]No lane {lane}.[/]")
        return 2
    request_drain(DRAIN_PATH, lane, action)
    if action == "cancel":
        console.print(f"Lane {lane} no longer waits for its session end.")
        return 0
    done = "restarts" if action == "restart" else "is removed"
    console.print(f"Lane {lane} {done} when its session ends. It keeps betting until then.")
    return 0


def _session_boundary(final: bool) -> bool:
    """Carry out a restart or removal the lane was asked to do at its session end.

    Read once per session close, never per bet. The request is deleted before it is acted
    on, so a lane that fails to come back never loops on it. A restart re-executes this
    process on the saved config and code; with `final` (recurring off) the lane stops as
    usual and the restart is dropped. Returns True when the lane must stop now.
    """
    try:
        action = take_drain(DRAIN_PATH, state.lane)
    except OSError as e:
        logger.warning("Lane %d: session-end request unreadable: %s", state.lane, e)
        return False
    if action == "remove":
        logger.warning("Lane %d: removed at the session boundary", state.lane)
        import subprocess
        with open(os.devnull, "wb") as null:
            subprocess.Popen([CTL_PATH, "lane", "remove", str(state.lane)],
                             stdout=null, stderr=null, start_new_session=True)
        return True
    if action != "restart":
        return False
    if final:
        logger.info("Lane %d: restart request dropped, the lane stops at its session end",
                    state.lane)
        return False
    logger.warning("Lane %d: restarting at the session boundary", state.lane)
    _stop_bet_writer(timeout=5.0)
    _save_state_file()
    os.execv(sys.executable, [sys.executable] + sys.argv)
    return True


def cmd_lane_remove(lane: int) -> int:
    """Drop lane `lane` from the registry; its id is never reused and its history stays."""
    if lane == 1:
        console.print("[red]Lane 1 holds the base config and can't be removed.[/]")
        return 2
    raw = _read_config_raw()
    if raw is None:
        console.print("[yellow]No config saved yet: run the wizard first.[/]")
        return 1
    reg = lane_registry(raw)
    if lane not in reg:
        console.print(f"[red]No lane {lane}.[/]")
        return 2
    before = json.loads(json.dumps(raw))
    next_id = next_lane_id(raw, reg)
    name = reg.pop(lane)["name"]
    _save_lane_registry(raw, reg, next_id)
    console.print(f"Lane {lane} ({escape(name)}) removed.")
    _signal_share_change(before, raw)
    return 0


# ══════════════════════════════════════════════════════════
#  RETENTION  (v1.9.0: WolfBet v2.26.0)
# ══════════════════════════════════════════════════════════
def cmd_cleanup(days=None):
    """Purge bet rows of sessions older than N days; session aggregates are kept."""
    load_config()
    n = int(days) if days is not None else state.purge_days
    n = max(1, min(30, n))
    try:
        deleted = cleanup_old_bets(DB_PATH, bet_age_days=n)
    except Exception as e:
        detail = f": {e}" if APP_ENV != "production" else ""
        console.print(f"[red]Cleanup failed{detail}.[/]")
        sys.exit(1)
    deleted = int(deleted or 0)
    if deleted:
        console.print(f"[green]✓[/] Purged [bold]{deleted}[/] bet rows from sessions older than "
                      f"[bold]{n}[/] days. Session aggregates preserved.")
    else:
        console.print(f"[dim]Nothing to purge ({n}-day window; no old session bets found).[/]")


def _retention_worker():
    """Hourly bet-row purge while the bot runs (mirrors the TG engine).

    Every lane shares one database, so only lane 1 purges, in short batches: one big delete
    plus VACUUM held the write lock long enough for the other lanes' session starts to fail.
    """
    if state.lane != 1:
        return
    while state.running or state.paused:
        for _ in range(3600):
            if not (state.running or state.paused):
                return
            time.sleep(1)
        try:
            deleted = purge_live_bets(DB_PATH, bet_age_days=state.purge_days)
            if deleted:
                logger.info("RETENTION purged %d bet rows (>%dd)", deleted, state.purge_days)
        except Exception as e:
            logger.warning("retention purge failed: %s", e)


def _startup_purge():
    try:
        deleted = cleanup_old_bets(DB_PATH, bet_age_days=state.purge_days, vacuum=False)
        if deleted:
            logger.info("STARTUP RETENTION purged %d bet rows (>%dd)", deleted, state.purge_days)
    except Exception as e:
        logger.warning("startup retention purge failed: %s", e)


# ══════════════════════════════════════════════════════════
#  --benchmark / --diagnose  (v1.9.0: WolfBet v2.26.1)
# ══════════════════════════════════════════════════════════
def _bench_client_session():
    """A separate HTTP session per benchmark client (like separate lane
    processes), with the live session's proxy."""
    sess = requests.Session()
    sess.proxies.update(getattr(_http_session, "proxies", {}) or {})
    return sess


def _bench_lanes(n: int, lanes: int) -> dict:
    """v1.10.0 (WolfBet v2.35.0): `lanes` concurrent clients each fire `n`
    read-only GET /bot/stats/{SYMBOL}. Returns {"rps", "p50", "ok", "total", "s429"}."""
    url = _stats_url()
    lock = threading.Lock()
    out = {"samples": [], "ok": 0, "s429": 0}

    def _client():
        sess = _bench_client_session()
        for _ in range(n):
            t0 = time.time()
            try:
                r = sess.get(url, headers=_headers(), timeout=15)
            except Exception as e:
                logger.debug("lane benchmark request failed: %s", e)
                continue
            ms = (time.time() - t0) * 1000
            with lock:
                out["samples"].append(ms)
                out["ok"] += r.status_code == 200
                out["s429"] += r.status_code == 429

    t_start = time.time()
    threads = [threading.Thread(target=_client) for _ in range(lanes)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall = max(1e-6, time.time() - t_start)
    samples = sorted(out["samples"])
    return {"rps": out["ok"] / wall, "p50": percentile(samples, 0.50) if samples else 0.0,
            "ok": out["ok"], "total": n * lanes, "s429": out["s429"]}


def cmd_benchmark_lanes(n: int, lanes: int):
    """v1.10.0 (WolfBet v2.35.0): probe 1..N concurrent clients and recommend
    a lane count (read-only, no bets)."""
    lanes = max(2, min(LANES_MAX, int(lanes)))
    console.print(f"[dim]Lane benchmark: 1..{lanes} concurrent clients × {n} × "
                  f"GET /bot/stats/{state.currency.upper()}?api_key={_mask_key(state.api_key)} "
                  f"(read-only, no bets, proxy={mask_proxy(state.proxy)}) ...[/]")
    rows = {k: _bench_lanes(n, k) for k in range(1, lanes + 1)}
    tbl = Table(title="Concurrent clients", title_style="bold cyan")
    for col in ("lanes", "req/s", "×1 lane", "p50 ms", "ok", "429"):
        tbl.add_column(col, justify="right")
    base = rows[1]["rps"] or 1e-6
    for k, r in rows.items():
        tbl.add_row(str(k), f"{r['rps']:.1f}", f"{r['rps'] / base:.2f}×", f"{r['p50']:.0f}",
                    f"{r['ok']}/{r['total']}", str(r["s429"]))
    console.print(tbl)
    rec = recommend_lanes(rows[1]["rps"], {k: v for k, v in rows.items() if k > 1})
    console.print(f"\n[bold]Recommended lanes:[/] [bold magenta]{rec}[/]  "
                  "[dim](more lanes stop adding speed or start getting throttled)[/]")
    console.print("[dim]Read-only endpoint; the bet endpoint may be throttled differently. "
                  "Confirm live: --config-set lanes=N, start the lanes, then compare "
                  "total bps in --lanes-status.[/]")
    return rec


def cmd_benchmark(n=None, lanes=None):
    """Fire N read-only balance requests through the live session; report latency.

    GET /bot/stats/{SYMBOL}: no bet, no DB write, no session. The key is
    masked in the output. `lanes` > 1 runs the concurrent-client benchmark.
    """
    n = 20 if n is None else int(n)
    n = max(3, min(200, n))
    if not load_config():
        console.print("[red]No config saved yet: run the wizard first.[/]")
        sys.exit(1)
    if lanes and int(lanes) > 1:
        cmd_benchmark_lanes(n, lanes)
        return
    url = _stats_url()
    console.print(f"[dim]Benchmarking {n} × GET /bot/stats/{state.currency.upper()}"
                  f"?api_key={_mask_key(state.api_key)} (proxy={mask_proxy(state.proxy)}) ...[/]")
    samples, statuses, failures = [], [], 0
    for _ in range(n):
        t0 = time.time()
        try:
            r = _http_session.get(url, headers=_headers(), timeout=15)
            samples.append((time.time() - t0) * 1000)
            statuses.append(r.status_code)
        except Exception as e:
            failures += 1
            statuses.append("ERR")
            logger.debug("benchmark request failed: %s", e)
    if not samples:
        console.print("[red]All requests failed. Check API key + network.[/]")
        sys.exit(1)
    samples.sort()
    p50 = percentile(samples, 0.50)
    p99 = percentile(samples, 0.99)
    mean = sum(samples) / len(samples)
    tbl = Table(title="API latency (ms)", title_style="bold cyan", show_lines=False)
    for col, style in (("min", "green"), ("p50", "cyan"), ("mean", "cyan"),
                       ("p99", "yellow"), ("max", "red"), ("ok", "dim")):
        tbl.add_column(col, style=style, justify="right")
    ok_count = sum(1 for s in statuses if s == 200)
    tbl.add_row(f"{samples[0]:.0f}", f"{p50:.0f}", f"{mean:.0f}",
                f"{p99:.0f}", f"{samples[-1]:.0f}", f"{ok_count}/{n}")
    console.print(tbl)
    max_bps = 1000.0 / p50 if p50 > 0 else 0.0
    console.print(f"\n[dim]Theoretical max BPS from p50:[/] [bold magenta]{max_bps:.1f}[/] bps")
    colour, msg = benchmark_verdict(p50=p50, p99=p99, statuses=statuses, sample_count=n,
                                    casino_name="DuckDice")
    console.print(f"[bold {colour}]{msg}[/]")
    if failures:
        console.print(f"[dim]Note: {failures}/{n} network errors.[/]")


def cmd_diagnose():
    """One-shot bottleneck analysis of the running daemon session (reads STATE_PATH)."""
    if not os.path.exists(STATE_PATH):
        console.print("[yellow]No running daemon session found.[/]\n"
                      "  Start one with [cyan]duckctl start[/] then re-run "
                      "[cyan]python3 duckdice.py --diagnose[/].")
        return
    try:
        with open(STATE_PATH) as f:
            d = json.load(f)
    except Exception as e:
        detail = f": {e}" if APP_ENV != "production" else ""
        console.print(f"[red]Failed to read state file{detail}.[/]")
        return

    api_p50    = float(d.get("api_p50_ms") or 0)
    overhead   = float(d.get("overhead_ms") or 0)
    cycle_ms   = float(d.get("cycle_ms") or 0)
    cycle_p50  = float(d.get("cycle_p50_ms") or cycle_ms)
    cycle_p99  = float(d.get("cycle_p99_ms") or 0)
    cycle_n    = int(d.get("cycle_sample_count") or 0)
    recent_bps = float(d.get("bets_per_second_recent") or 0)
    bet_delay  = float(d.get("bet_delay") or 0)
    bps        = float(d.get("bets_per_second") or 0)
    tmax       = float(d.get("theoretical_max_bps") or 0)
    strategy   = d.get("strategy", "?")
    delay_ms   = bet_delay * 1000

    eff_ref = recent_bps if recent_bps > 0 else bps
    if tmax > 0:
        eff_raw = eff_ref / tmax * 100.0
        eff_display = ">100%" if eff_raw > 100.0 else f"{eff_raw:.0f}%"
    else:
        eff_display = "-"

    lines = [
        f"[dim]Game:[/] [cyan]dice[/]  ·  [dim]Strategy:[/] [cyan]{strategy}[/]",
        "",
        (f"[bold]Actual:[/] [magenta]{bps:.1f}[/] BPS (session)  ·  "
         f"[bold]Recent:[/] [magenta]{recent_bps:.1f}[/] BPS  ·  "
         f"[bold]Theoretical:[/] [magenta]{tmax:.1f}[/] BPS  ·  "
         f"[bold]Efficiency:[/] [magenta]{eff_display}[/]"),
        (f"[dim]Cycle:[/] median [cyan]{cycle_p50:.0f}ms[/]  p99 [cyan]{cycle_p99:.0f}ms[/]  "
         f"[dim](n={cycle_n} samples)[/]"),
        (f"[dim]Cycle breakdown:[/] api_p50=[cyan]{api_p50:.0f}ms[/] "
         f"+ overhead=[cyan]{overhead:.0f}ms[/] + delay=[cyan]{delay_ms:.0f}ms[/] "
         f"[dim]≈[/] [magenta]{api_p50 + overhead + delay_ms:.0f}ms[/]/bet [dim](decomposition)[/]"),
        (f"[dim]Measured cycle:[/]  [magenta]{cycle_ms:.0f}ms[/]/bet "
         f"[dim](median of last {cycle_n} iterations)[/]"),
    ]

    db_mode = d.get("db_write_mode") or "sync"
    dbw     = d.get("db_writer_stats") or {}
    dbw_q   = int(d.get("db_writer_queue") or 0)
    dbw_fb  = int(dbw.get("fallback_sync") or 0)
    dbw_hwm = int(dbw.get("queue_high_watermark") or 0)
    if db_mode == "async":
        lines.append(
            f"[dim]DB writer:[/] mode=[cyan]async[/]  queue=[cyan]{dbw_q}/1000[/]  "
            f"batches=[cyan]{int(dbw.get('batches') or 0)}[/]  "
            f"flushed=[cyan]{int(dbw.get('flushed') or 0)}[/]  "
            f"fallback_sync=[{'red' if dbw_fb else 'cyan'}]{dbw_fb}[/]  hwm=[cyan]{dbw_hwm}[/]")
    else:
        lines.append("[dim]DB writer:[/] mode=[yellow]sync[/] (per-bet commit)")

    blockers = [("Network / API latency", api_p50),
                ("CLI overhead",          overhead),
                ("User-configured delay", delay_ms)]
    top_name, top_val = max(blockers, key=lambda x: x[1])

    advice = []
    if top_name == "Network / API latency" and api_p50 >= 100:
        advice.append("• Run [cyan]python3 duckdice.py --benchmark 20[/] to isolate the network path.")
        advice.append("• Consider a proxy in a region closer to duckdice.io, or move to a faster server.")
    elif top_name == "User-configured delay" and delay_ms > 10:
        advice.append(f"• You have bet_delay={bet_delay:.3f}s. Drop it with "
                      "[cyan]python3 duckdice.py --config-set delay=0[/] for max throughput.")
    elif top_name == "CLI overhead" and overhead > 30:
        if db_mode == "sync":
            advice.append("• CLI overhead high AND db_write_mode=sync: flip to async: "
                          "[cyan]python3 duckdice.py --config-set dbmode=async[/]")
        elif dbw_fb == 0 and dbw_hwm < 100:
            advice.append("• CLI overhead is high on this host.")
            advice.append("  DB writer is healthy: overhead is likely shared-tenancy CPU/disk "
                          "jitter (VPS silicon), not a fixable code issue.")
        else:
            advice.append("• CLI overhead is high. Check disk I/O (DB writes) and CPU load "
                          "on the daemon host.")
    if dbw_fb > 0:
        advice.append(f"• DB writer queue overflowed {dbw_fb} times "
                      "(async writer is saturating: check disk perf).")
    if not advice:
        advice.append("• Nothing obvious. Session is running near its natural ceiling.")

    lines += ["", f"[bold yellow]Top blocker:[/] {top_name} ([magenta]{top_val:.0f}ms[/])",
              "", "[bold]Advice:[/]", *advice]
    console.print(Panel("\n".join(lines), title="💡 Diagnostic bottleneck analysis",
                        border_style="cyan"))


# Exit code for an API key the casino does not know: the units list it in
# RestartPreventExitStatus, so systemd leaves the lane down instead of retrying every 10 s.
EXIT_LOGIN_REFUSED = 78


def _key_refused(error: Exception) -> bool:
    """True when DuckDice answered that it does not know the API key (HTTP 401)."""
    response = getattr(error, "response", None)
    if not isinstance(error, requests.HTTPError) or response is None or response.status_code != 401:
        return False
    try:
        return (response.json() or {}).get("error") == "Unauthenticated."
    except ValueError:
        return False


def _connect_failed(error: Exception) -> None:
    """Report a failed start-up connection and exit: 78 when the key is refused, else 1."""
    if _key_refused(error):
        console.print("[red]Login refused: DuckDice does not know this API key. Rotate it "
                      "(duckctl key rotate default) and start again.[/]")
        sys.exit(EXIT_LOGIN_REFUSED)
    detail = f": {_redact(error)}" if APP_ENV != "production" else ""
    console.print(f"[red]Connection failed{detail}. Check your settings and try again.[/]")
    sys.exit(1)


def _load_and_connect():
    """Load saved config and fetch fresh balance. Used by --resume and --daemon."""
    if not load_config():
        console.print("[red]No saved config found. Run without --resume first.[/]")
        sys.exit(1)
    if state.account_problem:
        logger.error("%s", state.account_problem)
        console.print(f"[red]{escape(state.account_problem)}. Add it with duckctl key add "
                      "or fix the lane.[/]")
        sys.exit(1)
    _sync_vault_key()
    console.print("[dim]Loading saved config...[/]")
    try:
        balances = api_get_balances()
        for b in balances:
            if b["currency"] == state.currency:
                bal = float(b["amount"])
                state.start_balance   = bal
                state.current_balance = bal
                state.highest_balance = bal
                state.lowest_balance  = bal
                break
        console.print(f"[green]Resumed: {state.strategy} on {state.currency.upper()} "
                      f"@ {state.base_bet:.8f} base bet[/]")
    except Exception as e:
        _connect_failed(e)

def main():
    parser = argparse.ArgumentParser(
        description="DuckDice AutoBot v" + VERSION,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python3 duckdice.py                       # wizard, then TUI\n"
            "  python3 duckdice.py --daemon              # saved config, background\n"
            "  python3 duckdice.py --config-show         # print the saved config\n"
            "  python3 duckdice.py --config-set delay=0 maxloss=0.01\n"
            "  python3 duckdice.py --benchmark 20        # read-only API latency probe\n"
            "  python3 duckdice.py --diagnose            # bottleneck of the running daemon\n"
            "  python3 duckdice.py --cleanup 7           # purge bet rows older than 7 days\n"
            "  python3 duckdice.py --config-set lanes=3 lane_split=budget   # parallel lanes\n"
            "  python3 duckdice.py --config-set lane2.maxloss=1 lane3.mult=3\n"
            "  python3 duckdice.py --daemon --lane 2     # run lane 2\n"
            "  python3 duckdice.py --lanes-status\n"
            "  python3 duckdice.py --config-set piscope=run   # run-wide profit increment\n"
            "  python3 duckdice.py --run-reset            # next start begins a new run\n"
            "  python3 duckdice.py --benchmark 20 --lanes 4   # concurrent read-only probe\n"
            "  python3 duckdice.py --export ~/s12.csv --export-session-id 12\n"
            "  python3 duckdice.py --backtest --simulate 10000 --seed 42\n"
            "  python3 duckdice.py --backtest --replay-session 12 --preset safe\n"
        ),
    )
    parser.add_argument("--version", action="version", version=f"DuckDice AutoBot v{VERSION}")
    parser.add_argument("--resume",  action="store_true", help="Skip wizard, reuse saved config")
    parser.add_argument("--daemon",  action="store_true", help="Run in background (no TUI, implies --resume)")
    parser.add_argument("--setup-only", action="store_true", help="Run wizard, save config, don't start betting")
    parser.add_argument("--monitor", action="store_true", help="Attach live TUI to a running daemon session")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--status",  action="store_true", help="Show status of running session")
    group.add_argument("--stop",    action="store_true", help="Stop a running daemon session")
    group.add_argument("--list-presets", action="store_true", help="List saved presets")
    group.add_argument("--stats",   action="store_true", help="Show all-time session statistics")
    group.add_argument("--analytics", action="store_true",
                       help="Lifetime aggregates: by game, by strategy, by lane, top 5 best/worst")
    group.add_argument("--last-bets", type=int, metavar="N", help="Show last N bets from database")
    group.add_argument("--session-bets", type=int, metavar="ID", help="Show bets for a specific session")
    group.add_argument("--config-show", action="store_true", help="Print the saved config (key masked)")
    group.add_argument("--config-set", nargs="+", metavar="KEY=VALUE",
                       help="Change saved config fields; a running daemon reloads live-safe ones")
    group.add_argument("--config-schema", action="store_true",
                       help="Print every key --config-set accepts as JSON (type, rules, default)")
    group.add_argument("--benchmark", nargs="?", type=int, const=20, metavar="N",
                       help="Time N read-only balance requests (default 20, 3-200)")
    group.add_argument("--events-check", action="store_true",
                       help="Ping the events Redis (1 s timeout) and report")
    group.add_argument("--diagnose", action="store_true",
                       help="Bottleneck analysis of the running daemon session")
    group.add_argument("--cleanup", nargs="?", type=int, const=-1, metavar="DAYS",
                       help="Purge bet rows of sessions older than DAYS (default purge_days)")
    group.add_argument("--lanes-status", action="store_true",
                       help="Show one row per parallel lane + totals")
    group.add_argument("--lane-ids", nargs="?", const="enabled",
                       choices=("enabled", "autostart", "all"),
                       help="Print the enabled lane ids, space-separated ('autostart': enabled "
                            "and not stopped by hand; 'all': every registry id)")
    group.add_argument("--lane-stopped", nargs=2, metavar=("K", "on|off"),
                       help="Mark lane K stopped by hand (on), so a bot start or restart leaves "
                            "it down, or clear the mark (off)")
    group.add_argument("--lane-add", metavar="NAME",
                       help="Add one lane named NAME; the other lanes keep betting")
    group.add_argument("--lane-remove", type=int, metavar="K",
                       help="Remove lane K from the registry (lane 1 can't be removed)")
    group.add_argument("--lane-drain", nargs=2, metavar=("K", "ACTION"),
                       help="At lane K's session end: restart, remove, or cancel a request")
    group.add_argument("--key-list", action="store_true", help="List the vault keys (no secrets)")
    group.add_argument("--key-put", metavar="ID", help="Add vault key ID; the secret is read from stdin")
    group.add_argument("--key-rotate", metavar="ID", help="Replace vault key ID; the secret is read from stdin")
    group.add_argument("--key-delete", metavar="ID", help="Delete vault key ID (refused while a lane uses it)")
    group.add_argument("--run-reset", action="store_true",
                       help="Delete the run-wide profit increment file(s); the next start begins a new run")
    # modifiers, not commands: must combine WITH --stats, so they live on the
    # standalone parser, NOT the mutually-exclusive command group.
    parser.add_argument("--since", metavar="DATE",
                        help="With --stats/--analytics: window start (YYYY-MM-DD[ HH:MM[:SS]])")
    parser.add_argument("--until", metavar="DATE",
                        help="With --stats/--analytics: window end (bare date = inclusive end of day)")
    parser.add_argument("--lane", type=int, metavar="K", default=None,
                        help=f"Parallel lane to run / inspect (1-{LANE_ID_MAX}; default 1). "
                             "With --stats/--analytics: only that lane's sessions")
    parser.add_argument("--dry-run", action="store_true",
                        help="With --config-set: validate and show the changes, save nothing")
    parser.add_argument("--json", action="store_true",
                        help="With --status, --config-show, --stats, --analytics, --last-bets, "
                             "--session-bets, --lanes-status, --config-schema, --config-set "
                             "--dry-run or a --key-* command: print one JSON document to stdout")
    parser.add_argument("--before", type=int, metavar="ID",
                        help="With --stats --json: only sessions older than #ID (page back)")
    parser.add_argument("--key-label", metavar="LABEL", help="With --key-put: a label (default: the id)")
    parser.add_argument("--key-owner", type=int, metavar="USER", default=None,
                        help="With --key-put: the dashboard user who owns the key")
    parser.add_argument("--key-kind", choices=("key", "proxy", "telegram"), default="key",
                        help="With --key-put: what the entry holds (default: key)")
    parser.add_argument("--lane-from", type=int, metavar="K", default=None,
                        help="With --lane-add: copy lane K's overrides (default: lane 1, none)")
    parser.add_argument("--lanes", type=int, metavar="N", default=None,
                        help="With --benchmark: probe 1..N concurrent clients, recommend a lane count")
    parser.add_argument("--preset", type=str, metavar="NAME",
                        help="Load a named preset and start (skips wizard)")
    parser.add_argument("--export", type=str, metavar="PATH",
                        help="Export a session to PATH (.json = JSON, else CSV)")
    parser.add_argument("--export-session-id", type=int, metavar="ID",
                        help="Session ID for --export (default: latest)")
    parser.add_argument("--backtest", action="store_true",
                        help="Run the strategy offline: no API calls, no real or faucet balance")
    parser.add_argument("--replay-session", type=int, metavar="ID",
                        help="With --backtest: replay a stored session's outcomes")
    parser.add_argument("--simulate", type=int, metavar="N",
                        help="With --backtest: simulate N bets (default 1000)")
    parser.add_argument("--seed", type=int, metavar="N",
                        help="With --simulate: RNG seed for a repeatable run")
    parser.add_argument("--verbose", action="store_true",
                        help="Enable debug logging (dev mode)")

    args = parser.parse_args()

    if args.dry_run and not args.config_set:
        sys.stderr.write("--dry-run works with --config-set only\n")
        sys.exit(2)
    json_reads = (args.status, args.config_show, args.stats, args.analytics, args.last_bets,
                  args.session_bets is not None, args.lanes_status, args.config_schema,
                  args.dry_run, args.key_list, args.key_put, args.key_rotate, args.key_delete)
    if args.json and not any(json_reads):
        sys.stderr.write("--json works with --status, --config-show, --stats, --analytics, "
                         "--last-bets, --session-bets, --lanes-status, --config-schema, "
                         "--config-set --dry-run and the --key-* commands\n")
        sys.exit(2)
    if args.before is not None and not (args.stats and args.json):
        sys.stderr.write("--before works with --stats --json\n")
        sys.exit(2)
    if args.json:
        _console_to_stderr()

    # ── Verbose mode ──────────────────────────────────────
    if args.verbose:
        logger.setLevel(logging.DEBUG)

    # ── --daemon implies --resume ──────────────────────────
    if args.daemon:
        args.resume = True

    # v1.10.0 (WolfBet v2.35.0): lane identity first: every command below
    # (status, monitor, stop, diagnose, the daemon itself) then reads / writes
    # this lane's state + pid files.
    try:
        _apply_lane(args.lane)
    except ValueError as e:
        console.print(f"[red]{e}[/]")
        sys.exit(2)

    if args.export:
        sys.exit(cmd_export(args.export, args.export_session_id))
    if args.backtest:
        sys.exit(_run_backtest(args))

    # ── Quick commands (no DB/state needed) ───────────────
    if args.lanes_status:
        cmd_lanes_status(as_json=args.json)
        return
    if args.lane_ids:
        raw = _read_config_raw() or {}
        if args.lane_ids == "autostart":
            ids = autostart_lane_ids(raw)
        else:
            reg = lane_registry(raw)
            ids = [k for k in sorted(reg) if args.lane_ids == "all" or reg[k]["enabled"]]
        print(" ".join(map(str, ids)))
        return
    if args.lane_stopped is not None:
        lane, flag = args.lane_stopped
        if not lane.isdigit() or flag not in ("on", "off"):
            parser.error("--lane-stopped takes a lane number and on or off")
        sys.exit(cmd_lane_stopped(int(lane), flag == "on"))
    if args.lane_add is not None:
        sys.exit(cmd_lane_add(args.lane_add, args.lane_from))
    if args.lane_remove is not None:
        sys.exit(cmd_lane_remove(args.lane_remove))
    if args.lane_drain is not None:
        k, action = args.lane_drain
        if not k.isdigit() or action not in ("restart", "remove", "cancel"):
            console.print("[red]Usage: --lane-drain K restart|remove|cancel[/]")
            sys.exit(2)
        sys.exit(cmd_lane_drain(int(k), action))
    if args.key_owner is not None and args.key_put is None:
        sys.stderr.write("--key-owner works with --key-put only\n")
        sys.exit(2)
    if args.key_list:
        sys.exit(cmd_key("list", as_json=args.json))
    for action, key_id in (("put", args.key_put), ("rotate", args.key_rotate),
                           ("delete", args.key_delete)):
        if key_id is not None:
            sys.exit(cmd_key(action, key_id, args.key_label, args.key_kind, args.key_owner,
                             as_json=args.json))
    if args.run_reset:
        cmd_run_reset(args.lane)
        return
    if args.status:
        cmd_status(as_json=args.json)
        return
    if args.stop:
        cmd_stop()
        return
    if args.list_presets:
        cmd_list_presets()
        return
    if args.stats:
        cmd_stats(since=args.since, until=args.until, lane=args.lane, as_json=args.json,
                  before=args.before)
        return
    if args.analytics:
        cmd_analytics(since=args.since, until=args.until, lane=args.lane, as_json=args.json)
        return
    if args.last_bets:
        cmd_last_bets(args.last_bets, as_json=args.json)
        return
    if args.session_bets is not None:
        cmd_session_bets(args.session_bets, as_json=args.json)
        return
    if args.config_show:
        cmd_config_show(as_json=args.json)
        return
    if args.config_set:
        sys.exit(cmd_config_set(args.config_set, dry_run=args.dry_run, as_json=args.json))
    if args.config_schema:
        _print_json(_config_schema_data())
        return
    if args.benchmark is not None:
        cmd_benchmark(args.benchmark, lanes=args.lanes)
        return
    if args.events_check:
        cmd_events_check()
        return
    if args.diagnose:
        cmd_diagnose()
        return
    if args.cleanup is not None:
        init_db()
        cmd_cleanup(None if args.cleanup == -1 else args.cleanup)
        return

    # ── Setup-only mode ───────────────────────────────────
    if args.setup_only:
        init_db()
        setup_wizard()
        console.print("[bold green]Config saved.[/] Start with: [cyan]duckctl start[/] or [cyan]python3 duckdice.py --daemon[/]")
        return

    # ── Monitor mode (attach to running daemon) ──────────
    if args.monitor:
        cmd_monitor()
        return

    init_db()

    # ── Load config based on mode ─────────────────────────
    if args.preset:
        if not load_preset(args.preset):
            console.print(f"[red]Preset '{args.preset}' not found.[/]")
            cmd_list_presets()
            sys.exit(1)
        # need API key from main config
        if not state.api_key:
            saved = _read_config_raw() or {}
            state.api_key = _active_key(saved.get("api_key") or "", state.key_ref)
            if not state.api_key:
                console.print("[red]No API key found. Run wizard first.[/]")
                sys.exit(1)
        console.print(f"[green]Loaded preset '{args.preset}': {state.strategy} on "
                      f"{state.currency.upper()} @ {state.base_bet:.8f}[/]")
        # fetch fresh balance
        try:
            balances = api_get_balances()
            for b in balances:
                if b["currency"] == state.currency:
                    bal = float(b["amount"])
                    state.start_balance   = bal
                    state.current_balance = bal
                    state.highest_balance = bal
                    state.lowest_balance  = bal
                    break
        except Exception as e:
            _connect_failed(e)

    elif args.resume or args.daemon:
        _load_and_connect()
    else:
        setup_wizard()

    _startup_purge()   # v1.9.0: WolfBet v2.26.0 retention

    # v1.10.0 (L7): faucet can't run with parallel lanes. The saved lanes
    # block counts on every start path (a --preset run loads no config).
    raw_cfg = _read_config_raw()
    if raw_cfg is not None:
        state.lanes_count = lanes_count(raw_cfg)
        state.lane_split = lane_split(raw_cfg)
    refusal = _faucet_lanes_conflict(state.lanes_count, state.faucet)
    if refusal:
        console.print(f"[red]{refusal}[/]")
        logger.error("START REFUSED: %s", refusal)
        sys.exit(2)

    # v1.10.0 (WolfBet v2.35.0): split budget; lane K>1 staggers its first bet.
    _init_lane_budget()
    if state.lane > 1:
        time.sleep((state.lane - 1) * 2.0)

    _exit_on_session_rule_errors(exit_code=0 if args.daemon else 2)

    _init_run()           # v1.12.0: restore the run-wide increment (scope run)
    state.session_id    = _db_start_session()
    _attach_run(state.session_id)
    state.session_start = time.time()
    state.run_started_at = state.session_start
    state.initial_multiplier = state.multiplier
    state.running       = True
    if args.daemon:
        _restore_pause()

    # write PID file
    with open(PID_PATH, "w") as f:
        f.write(str(os.getpid()))

    logger.warning("SESSION START  id=%s  mode=%s  currency=%s  strategy=%s  "
                   "multiplier=%s  base_bet=%.8f  balance=%.8f",
                   state.session_id,
                   "daemon" if args.daemon else ("preset" if args.preset else "tui"),
                   state.currency, state.strategy,
                   state.multiplier, state.base_bet,
                   state.current_balance)
    for w in _check_risky_config():
        logger.warning("RISKY CONFIG: %s", w)
    if state.db_write_mode == "async":
        _start_bet_writer()
    _start_events()

    # ── Signal handlers ───────────────────────────────────
    def _shutdown(sig, frame):
        state.running = False
        state.status  = "Interrupted: saving session..."
        logger.warning("SESSION END (signal)  bets=%d  profit=%+.8f  balance=%.8f",
                    state.total_bets, state.profit, state.current_balance)
        _stop_bet_writer(timeout=5.0)
        _db_save_session()
        _save_state_file()
        _emit_session_end()
        _stop_events()
        _cleanup_state_file()
        sys.exit(0)

    signal.signal(signal.SIGINT,  _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    # Remote control signals (from monitor)
    def _sig_pause(sig, frame):
        state.paused = True
        state.status = "PAUSED (remote)"
        _remember_pause(True)
    def _sig_resume(sig, frame):
        state.paused = False
        state.status = "Resumed (remote)"
        _remember_pause(False)
    if hasattr(signal, "SIGUSR1"):
        signal.signal(signal.SIGUSR1, _sig_pause)
    if hasattr(signal, "SIGUSR2"):
        signal.signal(signal.SIGUSR2, _sig_resume)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, _sig_reload)

    # ── Betting thread ────────────────────────────────────
    threading.excepthook = _log_thread_crash
    t_bet = threading.Thread(target=_guarded_betting_loop, daemon=True, name="BettingLoop")
    t_bet.start()

    # ── Periodic save (DB + state file) every 5s ─────────
    def periodic_save():
        while state.running or state.paused:
            time.sleep(5)
            _db_save_session()
            _save_state_file()
    t_save = threading.Thread(target=periodic_save, daemon=True, name="PeriodicSave")
    t_save.start()
    threading.Thread(target=_retention_worker, daemon=True, name="Retention").start()

    # ══════════════════════════════════════════════════════
    #  DAEMON MODE: no TUI, just bet in background
    # ══════════════════════════════════════════════════════
    if args.daemon:
        console.print(f"[bold green]Daemon started[/]  PID={os.getpid()}  Session #{state.session_id}")
        console.print("[dim]  Check status:  python3 duckdice.py --status[/]")
        console.print("[dim]  Stop:          python3 duckdice.py --stop[/]")
        console.print("[dim]  Logs:          tail -f ~/.duckdice_logs/duckdice.log[/]")
        try:
            while state.running:
                time.sleep(2)
                _events_tick(_save_state_file())
        except KeyboardInterrupt:
            pass
        state.running = False
        _stop_bet_writer(timeout=5.0)
        _db_save_session()
        logger.warning("DAEMON EXIT  session=%d  bets=%d  profit=%+.8f  reason=%s",
                       state.session_id, state.total_bets, state.profit, state.status)
        _save_state_file()
        _emit_session_end()
        _stop_events()
        _cleanup_state_file()
        _print_summary()
        return

    # ══════════════════════════════════════════════════════
    #  TUI MODE: interactive dashboard (direct ANSI rendering)
    # ══════════════════════════════════════════════════════
    t_input = threading.Thread(target=input_handler, daemon=True, name="InputHandler")
    t_input.start()

    # Save terminal state and enter alternate screen buffer
    _old_term = None
    try:
        import termios
        _old_term = termios.tcgetattr(sys.stdin.fileno())
    except Exception:
        pass

    sys.stdout.write("\033[?1049h")  # enter alt screen
    sys.stdout.write("\033[?25l")    # hide cursor
    sys.stdout.flush()

    try:
        while state.running or state.paused:
            sys.stdout.write("\033[H")  # cursor home
            sys.stdout.write(build_dashboard_screen())
            sys.stdout.flush()
            _events_tick()
            time.sleep(0.5)

        # Final render
        sys.stdout.write("\033[H")
        sys.stdout.write(build_dashboard_screen())
        sys.stdout.flush()
        time.sleep(1.0)
    finally:
        # Restore terminal: order matters
        sys.stdout.write("\033[?25h")    # show cursor
        sys.stdout.write("\033[?1049l")  # leave alt screen
        sys.stdout.write("\033[0m")      # reset colors/attrs
        sys.stdout.flush()
        # Restore saved terminal settings first
        if _old_term is not None:
            try:
                import termios
                termios.tcsetattr(sys.stdin.fileno(), termios.TCSAFLUSH, _old_term)
            except Exception:
                pass
        # Always run stty sane to fix any remaining issues (raw mode, echo, etc.)
        import subprocess
        try:
            subprocess.run(["stty", "sane"], stdin=sys.stdin, check=False)
        except Exception:
            pass
        sys.stdout.write("\033c")  # full terminal reset (RIS)
        sys.stdout.flush()

    _stop_bet_writer(timeout=5.0)
    _db_save_session()
    _emit_session_end()
    _stop_events()
    _cleanup_state_file()
    _print_summary()


if __name__ == "__main__":
    main()
