"""/web sends the one-time dashboard sign-in link, and says when it isn't set up.

The link and its token are tested in casino-shared (tests/test_tg_dashboard_link.py).

Run: APP_ENV=testing .venv-test/bin/python -m pytest duckdice/tests/test_tg_web_link.py -q
"""

import asyncio
import types

import pytest

from tg import config as tg_config
from tg import handlers as tg_handlers

SECRET = "test-dashboard-link-0123456789abcdefXYZ-q8"


class _Message:
    def __init__(self):
        self.replies = []

    async def reply_text(self, text, **kw):
        self.replies.append(text)


def _update(uid=42):
    message = _Message()
    return types.SimpleNamespace(
        message=message, effective_user=types.SimpleNamespace(id=uid, username="u")
    ), message


def test_web_sends_the_dashboard_link_when_configured(monkeypatch):
    monkeypatch.setattr(tg_config, "DASHBOARD_URL", "https://dash.example.com")
    monkeypatch.setattr(tg_config, "DASHBOARD_SECRET", SECRET)
    update, message = _update()
    asyncio.run(tg_handlers.cmd_web(update, None))
    assert "https://dash.example.com/tg/login#token=" in message.replies[0]
    assert "works once" in message.replies[0]


@pytest.mark.parametrize("url,secret", [("", SECRET), ("https://d", ""), ("https://d", "weak")])
def test_web_says_it_is_not_set_up_and_sends_no_link(monkeypatch, url, secret):
    monkeypatch.setattr(tg_config, "DASHBOARD_URL", url)
    monkeypatch.setattr(tg_config, "DASHBOARD_SECRET", secret)
    update, message = _update()
    asyncio.run(tg_handlers.cmd_web(update, None))
    assert message.replies == ["The web dashboard isn't set up yet."]
