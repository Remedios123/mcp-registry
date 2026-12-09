"""DCR cleanup eligibility and deletion safety."""

import runpy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[3] / "keycloak/setup/cleanup-stale-dcr-clients.py"
)
APPROVED = "11111111-1111-4111-8111-111111111111"
UNAPPROVED = "22222222-2222-4222-8222-222222222222"
START = datetime(2026, 10, 1, tzinfo=timezone.utc)


@pytest.fixture
def observe():
    return runpy.run_path(str(SCRIPT))["observe_clients"]


@pytest.fixture
def keycloak():
    api = Mock()
    api.clients.return_value = [
        {"id": internal_id, "clientId": internal_id}
        for internal_id in (APPROVED, UNAPPROVED)
    ]
    api.session_counts.return_value = (0, 0)
    api.activity_history_ready.return_value = True
    api.active_since.return_value = False
    return api


def _run_for_days(observe, keycloak, days):
    state = {}
    for day in range(days):
        state, _ = observe(keycloak, {APPROVED}, state, START + timedelta(days=day))
    return state


def test_report_then_deletion_limited_to_approved_idle_client(observe, keycloak):
    state = _run_for_days(observe, keycloak, 30)
    _, report = observe(keycloak, {APPROVED}, state, START + timedelta(days=30))
    assert {row["status"] for row in report} == {"eligible", "unapproved"}
    keycloak.delete_client.assert_not_called()

    _, report = observe(keycloak, {APPROVED}, state, START + timedelta(days=30), apply=True)
    assert {row["status"] for row in report} == {"deleted", "unapproved"}
    keycloak.delete_client.assert_called_once_with(APPROVED)


@pytest.mark.parametrize("recheck", [(1, 0), (0, 1), RuntimeError("offline check failed")])
def test_final_checks_protect_online_offline_and_unknown_sessions(observe, keycloak, recheck):
    state = _run_for_days(observe, keycloak, 30)
    keycloak.session_counts.side_effect = [(0, 0), recheck]
    state, _ = observe(keycloak, {APPROVED}, state, START + timedelta(days=30), apply=True)
    assert APPROVED not in state
    keycloak.delete_client.assert_not_called()


def test_missed_observation_restarts_idle_clock(observe, keycloak):
    state = _run_for_days(observe, keycloak, 30)
    state, _ = observe(keycloak, {APPROVED}, state, START + timedelta(days=31), apply=True)
    assert state[APPROVED]["idle_since"] == (START + timedelta(days=31)).isoformat()
    keycloak.delete_client.assert_not_called()


def test_usage_between_checks_prevents_cleanup(observe, keycloak):
    state = _run_for_days(observe, keycloak, 30)
    keycloak.active_since.return_value = True
    state, report = observe(keycloak, {APPROVED}, state, START + timedelta(days=30), apply=True)
    assert APPROVED not in state
    assert report[0]["status"] == "active"
    keycloak.delete_client.assert_not_called()


def test_incomplete_event_history_prevents_cleanup(observe, keycloak):
    state = _run_for_days(observe, keycloak, 30)
    keycloak.activity_history_ready.return_value = False
    state, report = observe(keycloak, {APPROVED}, state, START + timedelta(days=30), apply=True)
    assert APPROVED not in state
    assert report[0]["status"] == "history_unavailable"
    keycloak.delete_client.assert_not_called()


def test_keycloak_checks_both_session_types_and_rejects_missing_count():
    keycloak_class = runpy.run_path(str(SCRIPT))["Keycloak"]
    api = keycloak_class.__new__(keycloak_class)
    api.path = "/admin/realms/mcp-gateway/clients"
    api.request = Mock(side_effect=[{"count": 0}, {}])

    with pytest.raises(RuntimeError, match="offline-session-count"):
        api.session_counts(APPROVED)

    assert [call.args[0].split("/")[-1] for call in api.request.call_args_list] == [
        "session-count",
        "offline-session-count",
    ]
