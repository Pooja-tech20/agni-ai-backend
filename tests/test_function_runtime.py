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
