import pytest


@pytest.fixture(autouse=True)
def _no_real_error_reports(monkeypatch):
    """Tests never post real reports or write the real state file, even inside a container that has ESCALATION_* set.
    Tests that need the reporter set their own values (tests/test_escalate.py Base.setUp)."""
    for k in ('ESCALATION_QUEUE_URL', 'ESCALATION_QUEUE_TOKEN', 'ESCALATION_REPO', 'ESCALATION_STATE_FILE'):
        monkeypatch.delenv(k, raising=False)
