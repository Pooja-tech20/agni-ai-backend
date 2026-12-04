from app.voice.function_runtime import build_openai_tools


def test_build_tools_uses_configured_webhook_schema():
    functions = [{
        "name": "lookup_order",
        "description": "Look up an order by its ID",
        "type": "webhook",
        "enabled": True,
        "config": {
            "function_type": "custom",
            "parameters": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
            },
        },
    }]

    tools = build_openai_tools(functions)

    assert len(tools) == 1
    assert tools[0]["name"] == "lookup_order"
    assert tools[0]["parameters"]["required"] == ["order_id"]


def test_build_tools_dynamic_transfer_requires_phone_number():
    tools = build_openai_tools([{
        "name": "transfer_to_team",
        "description": "Transfer to the number requested by the caller",
        "type": "transfer_call",
        "enabled": True,
        "config": {"transfer_to": "dynamic"},
    }])

    assert tools[0]["parameters"]["required"] == ["phone_number"]


def test_build_tools_ignores_disabled_functions():
    assert build_openai_tools([{
        "name": "hang_up",
        "type": "end_call",
        "enabled": False,
        "config": {},
    }]) == []


def test_transfer_builder_combines_country_code_with_digits_only_number():
    from app.schemas.agent_full import FunctionItem

    item = FunctionItem(
        type="transfer_call",
        name="transfer_to_sales",
        configuration={
            "transfer_to": "static",
            "country_code": "+91",
            "phone_number": "9876543210",
        },
    )

    assert item.backend_config()["phone_number"] == "+919876543210"


def test_transfer_schedule_allows_regular_window_and_rejects_outside():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from app.voice.function_runtime import _schedule_allows_execution

    schedule = {"timezone": "Asia/Kolkata", "start_time": "09:00", "end_time": "18:00"}
    inside = datetime(2026, 12, 2, 10, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
    outside = datetime(2026, 12, 2, 20, 0, tzinfo=ZoneInfo("Asia/Kolkata"))

    assert _schedule_allows_execution(schedule, now=inside) == (True, None)
    allowed, error = _schedule_allows_execution(schedule, now=outside)
    assert allowed is False
    assert "outside its configured schedule" in error


def test_transfer_schedule_supports_overnight_window():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from app.voice.function_runtime import _schedule_allows_execution

    schedule = {"timezone": "Asia/Kolkata", "start_time": "22:00", "end_time": "06:00"}
    at_night = datetime(2026, 12, 2, 23, 30, tzinfo=ZoneInfo("Asia/Kolkata"))
    early_morning = datetime(2026, 12, 2, 5, 30, tzinfo=ZoneInfo("Asia/Kolkata"))
    daytime = datetime(2026, 12, 2, 12, 0, tzinfo=ZoneInfo("Asia/Kolkata"))

    assert _schedule_allows_execution(schedule, now=at_night)[0] is True
    assert _schedule_allows_execution(schedule, now=early_morning)[0] is True
    assert _schedule_allows_execution(schedule, now=daytime)[0] is False


def test_transfer_schedule_rejects_invalid_timezone_and_clock_values():
    from app.voice.function_runtime import _schedule_allows_execution

    allowed, error = _schedule_allows_execution({
        "timezone": "Not/A_Real_Zone", "start_time": "09:00", "end_time": "18:00"
    })
    assert allowed is False
    assert "Invalid transfer schedule timezone" in error

    allowed, error = _schedule_allows_execution({
        "timezone": "UTC", "start_time": "9am", "end_time": "18:00"
    })
    assert allowed is False
    assert "HH:MM" in error


def test_webhook_retries_transient_server_errors(monkeypatch):
    import asyncio
    import httpx
    from app.voice import function_runtime

    calls = {"count": 0}

    def handler(request):
        calls["count"] += 1
        if calls["count"] < 3:
            return httpx.Response(503, text="temporarily unavailable")
        return httpx.Response(200, json={"found": True})

    async def no_dns_check(_url):
        return None

    monkeypatch.setattr(function_runtime, "_assert_public_dns", no_dns_check)
    original_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return original_client(*args, **kwargs)

    monkeypatch.setattr(function_runtime.httpx, "AsyncClient", client_factory)
    result = asyncio.run(function_runtime._execute_webhook({
        "name": "test", "config": {
            "url": "https://example.com/hook", "method": "POST",
            "timeout_seconds": 2, "retries": 2,
        }
    }, {"id": "123"}, room=None))

    assert result["ok"] is True
    assert result["attempts"] == 3
    assert result["data"] == {"found": True}


def test_webhook_does_not_retry_client_errors(monkeypatch):
    import asyncio
    import httpx
    from app.voice import function_runtime

    calls = {"count": 0}

    def handler(request):
        calls["count"] += 1
        return httpx.Response(400, text="bad request")

    async def no_dns_check(_url):
        return None

    monkeypatch.setattr(function_runtime, "_assert_public_dns", no_dns_check)
    original_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return original_client(*args, **kwargs)

    monkeypatch.setattr(function_runtime.httpx, "AsyncClient", client_factory)
    result = asyncio.run(function_runtime._execute_webhook({
        "name": "test", "config": {
            "url": "https://example.com/hook", "method": "POST",
            "timeout_seconds": 2, "retries": 3,
        }
    }, {}, room=None))

    assert result["ok"] is False
    assert calls["count"] == 1



def test_end_call_returns_deferred_room_close_signal_and_goodbye_message():
    import asyncio
    from app.voice.function_runtime import execute_agent_function

    result = asyncio.run(execute_agent_function(
        "hang_up",
        {},
        functions=[{
            "name": "hang_up",
            "type": "end_call",
            "enabled": True,
            "config": {"execution_message": "Thank you for calling. Goodbye."},
        }],
        room=None,
        room_name="test-room",
    ))

    assert result["ok"] is True
    assert result["end_call_after_response"] is True
    assert result["execution_message"] == "Thank you for calling. Goodbye."


def test_close_livekit_room_deletes_room(monkeypatch):
    import asyncio
    from app.voice import function_runtime

    calls = []

    class FakeRoomAPI:
        async def delete_room(self, request):
            calls.append(request.room)

    class FakeLiveKitAPI:
        def __init__(self):
            self.room = FakeRoomAPI()

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

    monkeypatch.setattr(function_runtime.api, "LiveKitAPI", FakeLiveKitAPI)
    asyncio.run(function_runtime.close_livekit_room("test-room"))
    assert calls == ["test-room"]


def test_close_livekit_room_retries_transient_api_failure(monkeypatch):
    import asyncio
    from app.voice import function_runtime

    calls = {"count": 0}

    class FakeRoomAPI:
        async def delete_room(self, request):
            calls["count"] += 1
            if calls["count"] == 1:
                raise RuntimeError("temporary LiveKit API failure")

    class FakeLiveKitAPI:
        def __init__(self):
            self.room = FakeRoomAPI()

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(function_runtime.api, "LiveKitAPI", FakeLiveKitAPI)
    monkeypatch.setattr(function_runtime.asyncio, "sleep", no_sleep)
    asyncio.run(function_runtime.close_livekit_room("test-room", retries=1))
    assert calls["count"] == 2




def _run_client_function_with_packet(
    packet_payload,
    *,
    response_topic="agni/function-result",
):
    import asyncio
    import json
    from types import SimpleNamespace
    from app.voice import function_runtime

    class FakeParticipant:
        async def publish_data(self, data, *, reliable, topic):
            assert topic == "agni/function-call"

            request = json.loads(data.decode("utf-8"))
            payload = (
                packet_payload(request)
                if callable(packet_payload)
                else packet_payload
            )

            raw = (
                payload
                if isinstance(payload, bytes)
                else json.dumps({
                    **payload,
                    "request_id": payload.get(
                        "request_id", request["request_id"]
                    ),
                }).encode("utf-8")
            )

            # Simulate the frontend publishing its response
            # on the response topic, not the request topic.
            room.callback(
                SimpleNamespace(
                    topic=response_topic,
                    data=raw,
                )
            )

    class FakeRoom:
        def __init__(self):
            self.callback = None
            self.local_participant = FakeParticipant()
            self.listeners = 0

        def on(self, event, callback):
            assert event == "data_received"
            self.callback = callback
            self.listeners += 1

        def off(self, event, callback):
            assert event == "data_received"
            assert callback is self.callback
            self.callback = None
            self.listeners -= 1

    room = FakeRoom()

    result = asyncio.run(
        function_runtime._execute_client_function(
            {"name": "browser_lookup", "config": {}},
            {"id": "123"},
            room=room,
            timeout_seconds=1,
        )
    )

    assert room.listeners == 0
    assert room.callback is None

    return result



def test_client_function_success_returns_frontend_result():
    result = _run_client_function_with_packet(
        lambda request: {"request_id": request["request_id"], "ok": True, "result": {"found": True}}
    )
    assert result["ok"] is True
    assert result["data"] == {"found": True}


def test_client_function_failure_returns_frontend_error():
    result = _run_client_function_with_packet(
        lambda request: {"request_id": request["request_id"], "ok": False, "error": "Browser action failed"}
    )
    assert result["ok"] is False
    assert result["error"] == "Browser action failed"
    assert result["error_code"] == "client_function_failed"


def test_client_function_rejects_malformed_matching_response():
    result = _run_client_function_with_packet(
        lambda request: {"request_id": request["request_id"], "ok": "yes", "result": {}}
    )
    assert result["ok"] is False
    assert result["error_code"] == "invalid_client_response"


def test_client_function_rejects_success_without_result():
    result = _run_client_function_with_packet(
        lambda request: {"request_id": request["request_id"], "ok": True}
    )
    assert result["ok"] is False
    assert result["error_code"] == "invalid_client_response"


def test_client_function_ignores_wrong_topic_until_timeout():
    import asyncio
    from types import SimpleNamespace
    from app.voice import function_runtime

    class FakeParticipant:
        async def publish_data(self, data, *, reliable, topic):
            room.callback(SimpleNamespace(topic="unrelated", data=b'{}'))

    class FakeRoom:
        def __init__(self):
            self.callback = None
            self.local_participant = FakeParticipant()

        def on(self, event, callback):
            self.callback = callback

        def off(self, event, callback):
            self.callback = None

    room = FakeRoom()
    result = asyncio.run(function_runtime._execute_client_function(
        {"name": "browser_lookup", "config": {}}, {},
        room=room, timeout_seconds=0.01,
    ))
    assert result["ok"] is False
    assert "timed out" in result["error"].lower()
    assert room.callback is None



def test_webhook_reports_actual_attempt_count_for_non_retryable_error(monkeypatch):
    import asyncio
    import httpx
    from app.voice import function_runtime

    calls = {"count": 0}

    def handler(request):
        calls["count"] += 1
        return httpx.Response(400, text="bad request")

    async def no_dns_check(_url):
        return None

    monkeypatch.setattr(function_runtime, "_assert_public_dns", no_dns_check)
    original_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return original_client(*args, **kwargs)

    monkeypatch.setattr(function_runtime.httpx, "AsyncClient", client_factory)
    result = asyncio.run(function_runtime._execute_webhook({
        "name": "test", "config": {
            "url": "https://example.com/hook", "method": "POST",
            "timeout_seconds": 2, "retries": 4,
        }
    }, {}, room=None))

    assert result["ok"] is False
    assert result["attempts"] == 1
    assert calls["count"] == 1


def test_webhook_retries_network_failures(monkeypatch):
    import asyncio
    import httpx
    from app.voice import function_runtime

    calls = {"count": 0}

    def handler(request):
        calls["count"] += 1
        if calls["count"] == 1:
            raise httpx.ConnectError("temporary network failure", request=request)
        return httpx.Response(200, json={"ok": True})

    async def no_dns_check(_url):
        return None

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(function_runtime, "_assert_public_dns", no_dns_check)
    monkeypatch.setattr(function_runtime.asyncio, "sleep", no_sleep)
    original_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return original_client(*args, **kwargs)

    monkeypatch.setattr(function_runtime.httpx, "AsyncClient", client_factory)
    result = asyncio.run(function_runtime._execute_webhook({
        "name": "test", "config": {
            "url": "https://example.com/hook", "method": "POST",
            "timeout_seconds": 2, "retries": 1,
        }
    }, {}, room=None))

    assert result["ok"] is True
    assert result["attempts"] == 2


def test_end_call_reads_current_agent_builder_configuration_key():
    import asyncio
    from app.voice.function_runtime import execute_agent_function, build_openai_tools

    functions = [{
        "name": "end_call",
        "type": "end_call",
        "enabled": True,
        "description": "End after the caller's request is complete.",
        "configuration": {
            "execution_message": "Thank you for speaking with us. Goodbye!"
        },
    }]

    tools = build_openai_tools(functions)
    result = asyncio.run(execute_agent_function(
        "end_call", {}, functions=functions, room=None, room_name="test-room"
    ))

    assert len(tools) == 1
    assert tools[0]["name"] == "end_call"
    assert result["ok"] is True
    assert result["end_call_after_response"] is True
    assert result["execution_message"] == "Thank you for speaking with us. Goodbye!"


def test_function_configuration_key_takes_precedence_over_legacy_config():
    from app.voice.function_runtime import _function_config

    fn = {
        "configuration": {"execution_message": "new UI value"},
        "config": {"execution_message": "legacy value"},
    }
    assert _function_config(fn)["execution_message"] == "new UI value"
