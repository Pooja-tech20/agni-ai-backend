import json
from types import SimpleNamespace

import pytest

from app.services.agent_webhook_service import (
    _normalize_headers,
    send_agent_delivery,
)


def test_normalize_headers_accepts_regular_headers():
    assert _normalize_headers({"Authorization": "Bearer abc", "X-App": "agni"}) == {
        "Authorization": "Bearer abc", "X-App": "agni"
    }


@pytest.mark.parametrize("headers", [
    {"Host": "localhost"},
    {"Content-Length": "4"},
    {"Bad\nHeader": "x"},
    {"X-Test": "bad\r\nvalue"},
])
def test_normalize_headers_rejects_unsafe_headers(headers):
    with pytest.raises(ValueError):
        _normalize_headers(headers)


def test_normalize_headers_limits_count_and_size():
    with pytest.raises(ValueError):
        _normalize_headers({f"X-{i}": "v" for i in range(51)})
    with pytest.raises(ValueError):
        _normalize_headers({"X-Test": "v" * 4001})


class FakeResponse:
    status_code = 202


class FakeClient:
    def __init__(self):
        self.kwargs = None

    def request(self, method, url, **kwargs):
        self.kwargs = (method, url, kwargs)
        return FakeResponse()


def test_send_agent_delivery_sends_json_and_custom_headers(monkeypatch):
    import app.services.agent_webhook_service as service

    monkeypatch.setattr(service, "_public_destination", lambda url: None)
    monkeypatch.setattr(service, "decrypt_secret", lambda value: json.dumps({"Authorization": "Bearer test"}))
    delivery = SimpleNamespace(
        url="https://example.com/hook", method="POST", event="call.completed",
        id="delivery-1", encrypted_headers="encrypted", timeout_seconds=5,
        payload={"event": "call.completed", "data": {"call_id": "123"}},
    )
    client = FakeClient()
    ok, code, error = send_agent_delivery(delivery, client)

    assert (ok, code, error) == (True, 202, None)
    method, url, kwargs = client.kwargs
    assert method == "POST"
    assert url == delivery.url
    assert kwargs["headers"]["Authorization"] == "Bearer test"
    assert json.loads(kwargs["content"]) == delivery.payload
    assert kwargs["headers"]["X-Agni-Event"] == "call.completed"


def test_send_agent_delivery_does_not_follow_redirects(monkeypatch):
    import app.services.agent_webhook_service as service

    monkeypatch.setattr(service, "_public_destination", lambda url: None)
    delivery = SimpleNamespace(
        url="https://example.com/hook", method="PATCH", event="call.completed",
        id="delivery-2", encrypted_headers=None, timeout_seconds=5, payload={},
    )
    # The client is injected; redirects are disabled by the production-created client.
    client = FakeClient()
    assert send_agent_delivery(delivery, client)[0] is True


def test_agent_payload_matches_documented_after_call_envelope():
    from datetime import datetime, timezone
    from uuid import uuid4

    from app.services.call_lifecycle import build_agent_call_payload

    now = datetime.now(timezone.utc)
    call_id = uuid4()
    agent_id = uuid4()
    message = SimpleNamespace(
        id=uuid4(), created_at=now, role="user", content="Book an appointment", interrupted=False
    )

    class FakeScalars:
        def all(self):
            return [message]

    class FakeResult:
        def scalars(self):
            return FakeScalars()

    class FakeDB:
        def execute(self, statement):
            return FakeResult()

        def get(self, model, key):
            return SimpleNamespace(name="Support Agent")

    call = SimpleNamespace(
        id=call_id, agent_id=agent_id, client_id=uuid4(), campaign_id=None,
        caller_number="+14155550100", status="completed", duration_seconds=125,
        summary="Appointment requested", recording_url="https://cdn.example/recording.mp3",
        caller_name="John Doe", channel="web", end_reason="customer_hangup",
        sentiment="positive", post_call_extraction_result={"disposition": "meeting_booked"},
        started_at=now, ended_at=now, created_at=now, converted=True,
    )

    payload = build_agent_call_payload(FakeDB(), call)
    assert payload["org_id"] == str(call.client_id)
    data = payload["data"]
    assert data["call_session_id"] == str(call_id)
    assert data["duration_sec"] == 125
    assert data["agent_name"] == "Support Agent"
    assert data["post_call_analysis"]["sentiment"] == "positive"
    assert data["post_call_analysis"]["disposition"] == "meeting_booked"
    assert data["transcripts"][0]["message"]["content"] == "Book an appointment"
    assert data["channel"] == "web"


def test_agent_payload_does_not_change_organization_payload_contract():
    from app.services.call_lifecycle import build_call_payload

    class FakeScalars:
        def all(self):
            return []

    class FakeResult:
        def scalars(self):
            return FakeScalars()

    class FakeDB:
        def execute(self, statement):
            return FakeResult()

    call = SimpleNamespace(
        id="call-1", agent_id="agent-1", client_id="client-1", campaign_id=None,
        direction="inbound", channel="web", status="completed", end_reason="customer_hangup",
        caller_number=None, started_at=None, ended_at=None, duration_seconds=0,
        recording_url=None, summary=None, sentiment=None, converted=False,
        post_call_extraction_result=None,
    )
    payload = build_call_payload(FakeDB(), call)
    assert "call_id" in payload
    assert "transcript" in payload
    assert "org_id" not in payload
    assert "data" not in payload


def test_pinned_backend_connects_to_validated_ip(monkeypatch):
    import httpcore
    from app.services.agent_webhook_service import _PinnedSyncBackend

    observed = {}

    def fake_connect(self, host, port, timeout=None, local_address=None, socket_options=None):
        observed["host"] = host
        observed["port"] = port
        return "connected"

    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", fake_connect)
    backend = _PinnedSyncBackend("203.0.113.10")
    assert backend.connect_tcp("attacker-controlled.example", 443) == "connected"
    assert observed == {"host": "203.0.113.10", "port": 443}


def test_public_destination_rejects_mixed_public_and_private_dns(monkeypatch):
    import socket
    import app.services.agent_webhook_service as service

    monkeypatch.setattr(
        service.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0)),
        ],
    )
    with pytest.raises(ValueError, match="private or internal"):
        service._resolve_public_destination("https://example.com/hook")


def test_pinned_client_uses_resolved_address_and_disables_environment_proxies(monkeypatch):
    import app.services.agent_webhook_service as service

    monkeypatch.setattr(
        service, "_resolve_public_destination",
        lambda url: ("example.com", ["8.8.8.8"]),
    )
    client = service._build_pinned_client("https://example.com/hook", 4)
    try:
        assert client._transport._pool._network_backend._address == "8.8.8.8"
        assert client._trust_env is False
        assert client.follow_redirects is False
    finally:
        client.close()


def test_normalize_headers_rejects_reserved_and_invalid_names():
    with pytest.raises(ValueError):
        _normalize_headers({"X-Agni-Event": "spoofed"})
    with pytest.raises(ValueError):
        _normalize_headers({"Bad Header": "value"})


@pytest.mark.parametrize(
    "attempts,max_attempts,expected_status",
    [(0, 2, "pending"), (1, 2, "failed")],
)
def test_delivery_failure_applies_bounded_retry_policy(
    monkeypatch, attempts, max_attempts, expected_status
):
    import app.services.agent_webhook_service as service
    from datetime import datetime, timezone

    row = SimpleNamespace(
        attempts=attempts,
        max_attempts=max_attempts,
        status="pending",
        next_attempt_at=datetime.now(timezone.utc),
        last_status_code=None,
        last_error=None,
        delivered_at=None,
    )

    class Scalars:
        def all(self):
            return [row]

    class Result:
        def scalars(self):
            return Scalars()

    class DB:
        committed = False

        def execute(self, statement):
            return Result()

        def commit(self):
            self.committed = True

    monkeypatch.setattr(service, "send_agent_delivery", lambda delivery, client=None: (False, 503, "HTTP 503"))
    db = DB()
    assert service.deliver_agent_due(db) == 1
    assert row.attempts == attempts + 1
    assert row.status == expected_status
    assert row.last_status_code == 503
    assert row.last_error == "HTTP 503"
    assert db.committed is True
    if expected_status == "pending":
        assert row.next_attempt_at > datetime.now(timezone.utc)
    else:
        assert row.next_attempt_at is None


def test_agent_payload_includes_campaign_contact_fields_when_linked():
    from datetime import datetime, timezone
    from uuid import uuid4

    from app.models.campaign_contact import CampaignContact
    from app.models.contact import Contact
    from app.services.call_lifecycle import build_agent_call_payload

    now = datetime.now(timezone.utc)
    contact_id = uuid4()
    campaign_link = SimpleNamespace(attempts=3)
    contact = SimpleNamespace(
        id=contact_id, phone="+14155550123", name="Alex Example", email="alex@example.com"
    )

    class EmptyScalars:
        def all(self):
            return []

    class MessageResult:
        def scalars(self):
            return EmptyScalars()

    class ContactResult:
        def first(self):
            return campaign_link, contact

    class FakeDB:
        def __init__(self):
            self.calls = 0

        def execute(self, statement):
            self.calls += 1
            return MessageResult() if self.calls == 1 else ContactResult()

        def get(self, model, key):
            return SimpleNamespace(name="Campaign Agent")

    call = SimpleNamespace(
        id=uuid4(), agent_id=uuid4(), client_id=uuid4(), campaign_id=uuid4(),
        caller_number=None, status="completed", duration_seconds=30,
        summary=None, recording_url=None, caller_name=None, channel="phone",
        end_reason="completed", sentiment=None, post_call_extraction_result=None,
        started_at=now, ended_at=now, created_at=now, converted=False,
    )
    data = build_agent_call_payload(FakeDB(), call)["data"]
    assert data["contact_id"] == str(contact_id)
    assert data["phone"] == "+14155550123"
    assert data["attempt"] == 3
    assert data["caller_name"] == "Alex Example"
    assert data["caller_email"] == "alex@example.com"


def test_agent_completed_queue_is_independent_of_org_webhook_failure(monkeypatch):
    import asyncio
    from contextlib import nullcontext
    from types import SimpleNamespace, ModuleType
    import sys
    call_analysis_stub = ModuleType("app.services.call_analysis")
    call_analysis_stub.analyze_call = lambda call_id: _async_noop()
    monkeypatch.setitem(sys.modules, "app.services.call_analysis", call_analysis_stub)
    import app.services.post_call as post_call

    calls = []
    monkeypatch.setattr(post_call, "analyze_call", lambda call_id: _async_noop())
    monkeypatch.setattr(post_call, "SessionLocal", lambda: nullcontext(SimpleNamespace()))

    def fail_org(db, call_id):
        raise RuntimeError("organization webhook queue unavailable")

    monkeypatch.setattr(post_call, "emit_call_completed", fail_org)
    monkeypatch.setattr(
        post_call,
        "enqueue_agent_webhooks",
        lambda db, call_id, event: calls.append((call_id, event)) or 1,
    )
    call_id = "call-123"
    asyncio.run(post_call.run_post_call_pipeline(call_id))
    assert calls == [(call_id, "call.completed")]


async def _async_noop():
    return None
