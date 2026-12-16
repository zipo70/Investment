"""
tests/test_login_on_demand.py — Netværksfri tests af login-on-demand
(dec. 2026): udløbet Saxo-login er en forventet tilstand, der giver højst
én login-anmodning pr. døgn — ikke en kill switch.

Kør med:  python -m pytest tests/test_login_on_demand.py
"""

import datetime
import functools
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

os.environ.setdefault("NTFY_TOPIC", "")
os.environ.setdefault("SAXO_CLIENT_ID", "test-client-id")

import pytest  # noqa: E402

from trading import db, guardrails, oauth  # noqa: E402
from trading import run_execution_cycle as cycle  # noqa: E402


class _Proceeded(Exception):
    """Rejses af den mockede saxo_api.get_account — beviser at cyklussen
    gik videre til selve eksekveringen."""


@pytest.fixture
def env(tmp_path, monkeypatch):
    db_path = tmp_path / "trading.db"
    monkeypatch.setattr(db, "connect", functools.partial(db.connect, db_path))
    monkeypatch.setattr(guardrails, "KILL_SWITCH_FILE", tmp_path / "KILL_SWITCH")
    notify = mock.MagicMock()
    monkeypatch.setattr(cycle, "notify_order_activity", notify)
    get_account = mock.MagicMock(side_effect=_Proceeded())
    monkeypatch.setattr(cycle.saxo_api, "get_account", get_account)
    return {"db_path": db_path, "notify": notify, "get_account": get_account, "tmp": tmp_path}


def _add_signal(ticker="NOVO-B.CO", direction="KØB", hours_ago=1.0):
    created = (datetime.datetime.utcnow() - datetime.timedelta(hours=hours_ago)).isoformat()
    with db.connect() as conn:
        db.insert_signal(
            conn, external_reference=f"mineaktier-{ticker}-{direction}-{hours_ago}",
            ticker=ticker, direction=direction, score=10.0, last_price=100.0,
            stop_price=85.0 if direction == "KØB" else None, created_at=created,
        )


def _no_token(monkeypatch):
    monkeypatch.setattr(oauth.token_store, "load_tokens", lambda: None)


def _expired_token(monkeypatch):
    monkeypatch.setattr(oauth.token_store, "load_tokens", lambda: {
        "access_token": "old", "refresh_token": "dead", "expires_in": 1200,
        "obtained_at": time.time() - 10_000})
    monkeypatch.setattr(oauth, "refresh_access_token",
                        mock.MagicMock(side_effect=oauth.OAuthError("Token-endpoint fejlede (HTTP 401)")))


def _valid_token(monkeypatch):
    monkeypatch.setattr(oauth.token_store, "load_tokens", lambda: {
        "access_token": "good", "refresh_token": "r", "expires_in": 1200,
        "obtained_at": time.time()})


# --- oauth ---------------------------------------------------------------------

def test_missing_token_raises_login_required_without_kill_switch(env, monkeypatch):
    _no_token(monkeypatch)
    with pytest.raises(oauth.LoginRequired):
        oauth.get_valid_access_token()
    assert not guardrails.kill_switch_active()


def test_failed_refresh_raises_login_required_without_kill_switch(env, monkeypatch):
    _expired_token(monkeypatch)
    with pytest.raises(oauth.LoginRequired):
        oauth.get_valid_access_token()
    assert not guardrails.kill_switch_active()


# --- run_once --------------------------------------------------------------------

def test_no_signals_no_saxo_calls_no_notification(env, monkeypatch):
    load = mock.MagicMock(return_value=None)
    monkeypatch.setattr(oauth.token_store, "load_tokens", load)
    cycle.run_once()
    load.assert_not_called()  # ikke engang token-opslag
    env["get_account"].assert_not_called()
    env["notify"].assert_not_called()


def test_stale_signals_are_rejected_without_login(env, monkeypatch):
    _no_token(monkeypatch)
    _add_signal(hours_ago=100)
    cycle.run_once()
    env["notify"].assert_not_called()
    with db.connect() as conn:
        assert conn.execute("SELECT status FROM signals").fetchone()["status"] == "rejected"


def test_signals_and_valid_token_proceeds_to_execution(env, monkeypatch):
    _valid_token(monkeypatch)
    _add_signal()
    with pytest.raises(_Proceeded):
        cycle.run_once()
    env["notify"].assert_not_called()


def test_signals_and_expired_token_sends_login_link(env, monkeypatch):
    _expired_token(monkeypatch)
    _add_signal("NOVO-B.CO", "KØB")
    _add_signal("MAERSK-B.CO", "SÆLG")
    cycle.run_once()
    env["get_account"].assert_not_called()
    assert not guardrails.kill_switch_active()
    env["notify"].assert_called_once()
    title, body = env["notify"].call_args.args
    assert "Log ind" in title
    assert "KØB NOVO-B.CO" in body
    assert "logonvalidation.net/authorize" in body and "client_id=" in body
    assert "1 SÆLG-signal" in body
    with db.connect() as conn:  # signalet venter stadig — ikke afvist
        assert conn.execute(
            "SELECT status FROM signals WHERE ticker='NOVO-B.CO'").fetchone()["status"] == "pending"


def test_login_request_sent_at_most_once_per_day(env, monkeypatch):
    _no_token(monkeypatch)
    _add_signal()
    cycle.run_once()
    cycle.run_once()
    assert env["notify"].call_count == 1


def test_login_request_repeats_after_a_day(env, monkeypatch):
    _no_token(monkeypatch)
    _add_signal()
    with db.connect() as conn:
        db.set_state(conn, cycle.LOGIN_NOTICE_KEY,
                     (datetime.datetime.utcnow() - datetime.timedelta(hours=25)).isoformat())
    cycle.run_once()
    assert env["notify"].call_count == 1


def test_manual_kill_switch_still_stops_everything(env, monkeypatch):
    _valid_token(monkeypatch)
    _add_signal()
    guardrails.activate_kill_switch("test: nødstop")
    cycle.run_once()
    env["get_account"].assert_not_called()
    env["notify"].assert_not_called()


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
