"""Security hotfixes: owner gate, finite limits.

Run: APP_ENV=testing .venv-test/bin/python -m pytest duckdice/tests/test_security_hotfix.py -q
"""

import asyncio
import os
import sys
import types

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import duckdice as cli  # noqa: E402
from tg import handlers as tg_handlers  # noqa: E402

OWNER_ID = 4242


class TestOwnerGate:
    def test_unset_env_owns_nobody(self, monkeypatch):
        monkeypatch.delenv("TG_OWNER_ID", raising=False)
        assert tg_handlers._is_owner(680974641) is False

    def test_only_the_configured_id(self, monkeypatch):
        monkeypatch.setenv("TG_OWNER_ID", str(OWNER_ID))
        assert tg_handlers._is_owner(OWNER_ID) is True
        assert tg_handlers._is_owner(OWNER_ID + 1) is False

    def test_update_refused_without_env(self, monkeypatch):
        monkeypatch.delenv("TG_OWNER_ID", raising=False)
        launched = []
        monkeypatch.setattr(tg_handlers.subprocess, "run",
                            lambda cmd, **kw: launched.append(cmd) or types.SimpleNamespace(
                                returncode=0, stdout="", stderr=""))
        sent = []

        async def reply_text(text, **kw):
            sent.append(text)

        upd = types.SimpleNamespace(
            effective_user=types.SimpleNamespace(id=680974641),
            message=types.SimpleNamespace(reply_text=reply_text))
        asyncio.run(tg_handlers.cmd_update(upd, types.SimpleNamespace(args=[])))
        assert sent == ["Owner only."]
        assert launched == []

    def test_argv_has_no_shell(self):
        argv = tg_handlers._update_argv("/usr/local/bin/duckctl", "/root/duckdice", "/d/update.log")
        assert argv[0] == "systemd-run"
        assert "bash" not in argv and "-c" not in argv
        assert argv[-2:] == ["/usr/local/bin/duckctl", "update"]

    def test_hostile_path_stays_one_argument(self):
        hostile = "/root/duckdice; touch /tmp/pwned"
        argv = tg_handlers._update_argv("/usr/local/bin/duckctl", hostile, "/d/update.log")
        assert f"--working-directory={hostile}" in argv
        assert "touch" not in argv


class TestFiniteLimits:
    @pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
    def test_config_set_rejects_non_finite(self, value):
        with pytest.raises(ValueError):
            cli._apply_mutation({"max_loss": value})

    @pytest.mark.parametrize("value", ["nan", "inf"])
    def test_set_parser_rejects_non_finite(self, value):
        with pytest.raises(ValueError):
            tg_handlers._finite(value)

    def test_set_parser_accepts_numbers(self):
        assert tg_handlers._finite("2.5") == 2.5
        assert tg_handlers._finite("7", int) == 7


class TestCtlUpdate:
    def test_pinned_requirements_and_loud_failure(self):
        ctl = open(os.path.join(_ROOT, "duckctl"), encoding="utf-8").read()
        assert "--force-reinstall" not in ctl
        assert "stopping before the restart" in ctl


class TestRedaction:
    def test_formatter_masks_a_registered_key(self):
        from shared.tg.redact import RedactingFormatter, register_secret
        import logging
        register_secret("supersecretkey123456")
        record = logging.LogRecord("x", logging.WARNING, __file__, 1,
                                   "failed for supersecretkey123456", None, None)
        assert "supersecretkey123456" not in RedactingFormatter("%(message)s").format(record)

    def test_installer_restricts_env_and_ships_the_repo_ctl(self):
        installer = open(os.path.join(_ROOT, "install.sh"), encoding="utf-8").read()
        assert 'chmod 600 "$ENV_FILE"' in installer
        assert "CTLEOF" not in installer
        assert 'install -m 0755 duckctl "$DUCKCTL"' in installer


class TestMinimumBetCap:
    def test_rejects_non_finite_and_oversized(self):
        assert cli._bounded_min_bet("nan", 0.001, 1.0) is None
        assert cli._bounded_min_bet("inf", 0.001, 1.0) is None
        assert cli._bounded_min_bet("0.5", 0.001, 100.0) is None
        assert cli._bounded_min_bet("0.0005", 0.001, 100.0) == 0.0005

    def test_cap_follows_the_balance(self):
        assert cli._bounded_min_bet("0.9", 1.0, 1.0) is None
        assert cli._bounded_min_bet("0.2", 1.0, 1.0) == 0.2

    def test_tg_engine_keeps_the_floor(self):
        source = open(os.path.join(_ROOT, "tg/engine.py"), encoding="utf-8").read()
        assert "self.min_bet" in source and "_bounded_min_bet" in source
