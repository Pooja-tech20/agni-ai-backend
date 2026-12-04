"""Runtime execution for Agent Builder functions used by voice sessions."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
import ipaddress
import socket
from datetime import datetime
from urllib.parse import urlsplit
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from livekit import api, rtc

from app.core.url_safety import check_public_http_url

logger = logging.getLogger(__name__)

def _function_config(fn: dict[str, Any]) -> dict[str, Any]:
    """Read Agent Builder settings from either persisted UI key.

    Current Agent Builder payloads persist `configuration`; older backend
    records may use `config`. Prefer the current UI key when both exist.
    """
    configuration = fn.get("configuration")
    if isinstance(configuration, dict):
        return configuration
    config = fn.get("config")
    return config if isinstance(config, dict) else {}



def build_openai_tools(functions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert enabled Agent Builder functions to Responses API tools."""
    tools: list[dict[str, Any]] = []
    for fn in functions:
        if not fn.get("enabled", True):
            continue
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        config = _function_config(fn)
        if fn.get("type") == "webhook":
            schema = config.get("parameters") or {"type": "object", "properties": {}}
        elif fn.get("type") == "transfer_call" and config.get("transfer_to") == "dynamic":
            schema = {
                "type": "object",
                "properties": {
                    "phone_number": {
                        "type": "string",
                        "description": "Destination phone number in E.164 format, including country code.",
                    }
                },
                "required": ["phone_number"],
                "additionalProperties": False,
            }
        else:
            schema = {"type": "object", "properties": {}, "additionalProperties": False}
        tools.append({
            "type": "function",
            "name": name,
            "description": str(fn.get("description") or "Execute the configured agent function."),
            "parameters": schema,
            "strict": False,
        })
    return tools


async def _assert_public_dns(url: str) -> None:
    host = urlsplit(url).hostname
    if not host:
        raise ValueError("Webhook URL has no hostname")
    try:
        records = await asyncio.to_thread(
            socket.getaddrinfo, host, urlsplit(url).port or (443 if url.startswith("https:") else 80),
            type=socket.SOCK_STREAM,
        )
    except OSError as exc:
        raise ValueError("Webhook hostname could not be resolved") from exc
    addresses = {record[4][0] for record in records}
    if not addresses:
        raise ValueError("Webhook hostname has no public address")
    for address in addresses:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
        if not ip.is_global:
            raise ValueError("Webhook hostname resolves to a private or internal address")


async def _execute_client_function(
    fn: dict[str, Any], arguments: dict[str, Any], *, room: rtc.Room, timeout_seconds: int = 30
) -> dict[str, Any]:
    """Dispatch a browser function and await its correlated frontend result.

    The browser must listen on ``agni/function-call`` and publish a JSON object
    on ``agni/function-result`` containing the same ``request_id`` and either
    ``{"ok": true, "result": ...}`` or ``{"ok": false, "error": "..."}``.
    """
    request_id = str(uuid.uuid4())
    loop = asyncio.get_running_loop()
    result_future: asyncio.Future[dict[str, Any]] = loop.create_future()

    def complete(payload: dict[str, Any]) -> None:
        def _set_result() -> None:
            if not result_future.done():
                result_future.set_result(payload)
        loop.call_soon_threadsafe(_set_result)

    def on_data_received(packet: Any) -> None:
        if getattr(packet, "topic", "") != "agni/function-result":
            return
        try:
            raw = bytes(packet.data)
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
            # A packet without a parseable request_id cannot safely be
            # attributed to this invocation; ignore it and let timeout apply.
            logger.warning("Ignoring malformed client-function result packet")
            return

        if not isinstance(payload, dict) or payload.get("request_id") != request_id:
            return
        if not isinstance(payload.get("ok"), bool):
            complete({"_protocol_error": "Client function result field 'ok' must be a boolean."})
            return
        if payload["ok"] is True:
            if "result" not in payload:
                complete({"_protocol_error": "Successful client function result must include 'result'."})
                return
        else:
            error = payload.get("error")
            if not isinstance(error, str) or not error.strip():
                complete({"_protocol_error": "Failed client function result must include a non-empty string 'error'."})
                return
        complete(payload)

    room.on("data_received", on_data_received)
    event = {
        "type": "function_call",
        "request_id": request_id,
        "function_name": fn.get("name"),
        "description": fn.get("description", ""),
        "arguments": arguments,
        "timeout_seconds": timeout_seconds,
    }
    try:
        await room.local_participant.publish_data(
            json.dumps(event, ensure_ascii=False).encode("utf-8"),
            reliable=True,
            topic="agni/function-call",
        )
        try:
            response = await asyncio.wait_for(result_future, timeout=timeout_seconds)
        except asyncio.TimeoutError:
            return {"ok": False, "error": "Client function timed out waiting for the frontend result."}

        if "_protocol_error" in response:
            return {"ok": False, "error": response["_protocol_error"], "error_code": "invalid_client_response"}
        if response["ok"] is False:
            return {
                "ok": False,
                "error": response["error"].strip(),
                "error_code": "client_function_failed",
                "execution_message": _function_config(fn).get("execution_message"),
            }
        return {
            "ok": True,
            "data": response["result"],
            "execution_message": _function_config(fn).get("execution_message"),
        }
    finally:
        if not result_future.done():
            result_future.cancel()
        try:
            room.off("data_received", on_data_received)
        except Exception:
            logger.debug("Could not unregister client-function data listener", exc_info=True)


def _schedule_allows_execution(schedule: dict[str, Any] | None, *, now: datetime | None = None) -> tuple[bool, str | None]:
    """Check a configured local-time window, including overnight windows."""
    if not schedule:
        return True, None
    timezone_name = str(schedule.get("timezone") or "UTC").strip()
    try:
        tz = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        return False, f"Invalid transfer schedule timezone: {timezone_name}"
    start = schedule.get("start_time")
    end = schedule.get("end_time")
    if not start or not end:
        return False, "Transfer schedule requires both start_time and end_time."
    try:
        start_minutes = _parse_clock_time(start)
        end_minutes = _parse_clock_time(end)
    except ValueError:
        return False, "Transfer schedule times must use HH:MM (24-hour) format."
    local_now = (now or datetime.now(tz)).astimezone(tz)
    current_minutes = local_now.hour * 60 + local_now.minute
    if start_minutes == end_minutes:
        return True, None  # Equal endpoints mean all day.
    if start_minutes < end_minutes:
        allowed = start_minutes <= current_minutes < end_minutes
    else:  # e.g. 22:00–06:00
        allowed = current_minutes >= start_minutes or current_minutes < end_minutes
    if not allowed:
        return False, f"Transfer is unavailable outside its configured schedule ({start}–{end} {timezone_name})."
    return True, None


def _parse_clock_time(value: Any) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
        raise ValueError("invalid clock time")
    hour, minute = value.split(":", 1)
    return int(hour) * 60 + int(minute)


async def _execute_webhook(
    fn: dict[str, Any], arguments: dict[str, Any], *, room: rtc.Room
) -> dict[str, Any]:
    config = _function_config(fn)
    if config.get("function_type", "custom") == "client":
        timeout = max(1, min(30, int(config.get("timeout_seconds", 10))))
        return await _execute_client_function(fn, arguments, room=room, timeout_seconds=timeout)

    url = check_public_http_url(str(config.get("url") or ""))
    method = str(config.get("method") or "POST").upper()
    headers = config.get("headers") or {}
    timeout = max(1, min(30, int(config.get("timeout_seconds", 10))))
    # Do not follow redirects: a public endpoint must not redirect this worker
    # to a private address (SSRF protection).
    retries = max(0, min(5, int(config.get("retries", 0))))
    last_error: Exception | None = None
    attempts_made = 0
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        for attempt in range(retries + 1):
            attempts_made += 1
            try:
                # Re-resolve on every attempt so DNS changes cannot bypass the
                # private-address check between retries.
                await _assert_public_dns(url)
                if method == "GET":
                    response = await client.request(method, url, params=arguments, headers=headers)
                else:
                    response = await client.request(method, url, json=arguments, headers=headers)
                if response.status_code in {408, 425, 429} or response.status_code >= 500:
                    response.raise_for_status()
                response.raise_for_status()
                content_type = response.headers.get("content-type", "")
                if "json" in content_type.lower():
                    try:
                        payload: Any = response.json()
                    except ValueError:
                        payload = response.text[:8000]
                else:
                    payload = response.text[:8000]
                return {
                    "ok": True,
                    "status_code": response.status_code,
                    "data": payload,
                    "attempts": attempt + 1,
                    "execution_message": config.get("execution_message"),
                }
            except httpx.HTTPStatusError as exc:
                last_error = exc
                status = exc.response.status_code
                if status not in {408, 425, 429} and status < 500:
                    break
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                last_error = exc
            if attempt < retries:
                await asyncio.sleep(min(4.0, 0.25 * (2 ** attempt)))
    if isinstance(last_error, httpx.HTTPStatusError):
        return {"ok": False, "error": f"Webhook returned HTTP {last_error.response.status_code}.", "attempts": attempts_made}
    return {"ok": False, "error": f"Webhook request failed after {attempts_made} attempt(s): {type(last_error).__name__ if last_error else 'unknown error'}.", "attempts": attempts_made}


async def close_livekit_room(room_name: str, *, retries: int = 2) -> None:
    """Delete a LiveKit room so every participant is disconnected.

    This is intentionally separate from end_call execution: the caller must
    first finish any configured goodbye audio before invoking this helper.
    """
    room_name = str(room_name or "").strip()
    if not room_name:
        raise ValueError("room_name is required to end a LiveKit call")

    attempts = max(1, min(3, int(retries) + 1))
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            async with api.LiveKitAPI() as lkapi:
                await lkapi.room.delete_room(
                    api.DeleteRoomRequest(room=room_name)
                )
            logger.info("End Call completed: LiveKit room %s deleted", room_name)
            return
        except Exception as exc:
            last_error = exc
            if attempt + 1 < attempts:
                await asyncio.sleep(0.25 * (2 ** attempt))

    raise RuntimeError(
        f"Could not delete LiveKit room after {attempts} attempt(s)"
    ) from last_error


async def execute_agent_function(
    name: str,
    arguments: dict[str, Any],
    *,
    functions: list[dict[str, Any]],
    room: rtc.Room,
    room_name: str,
) -> dict[str, Any]:
    """Execute a configured function. Unknown/disabled functions fail closed."""
    fn = next((item for item in functions if item.get("name") == name and item.get("enabled", True)), None)
    if fn is None:
        return {"ok": False, "error": "Function is not configured or is disabled."}

    kind = fn.get("type")
    config = _function_config(fn)
    try:
        if kind == "webhook":
            return await _execute_webhook(fn, arguments, room=room)

        if kind == "end_call":
            # Defer room deletion until the model has spoken the configured
            # execution message and its final audio has played.
            message = config.get("execution_message") or config.get("message")
            return {"ok": True, "end_call_after_response": True, "execution_message": message}

        if kind == "press_digit":
            digit = str(config.get("digit") or config.get("digits") or "")
            if len(digit) != 1 or digit not in "0123456789*#":
                return {"ok": False, "error": "IVR digit must be one of 0-9, * or #."}
            sip_participant = next(
                (p for p in room.remote_participants.values()
                 if p.kind == rtc.ParticipantKind.PARTICIPANT_KIND_SIP),
                None,
            )
            if sip_participant is None:
                return {"ok": False, "error": "DTMF is only available for SIP phone participants; this session is a browser web call."}
            delay_ms = max(0, min(60000, int(config.get("pause_detection_delay_ms", 1000))))
            if delay_ms:
                await asyncio.sleep(delay_ms / 1000)
            # LiveKit SIP participant DTMF is sent through the SIP service.
            code = int(digit) if digit.isdigit() else (10 if digit == "*" else 11)
            await room.local_participant.publish_dtmf(code=code, digit=digit)
            return {"ok": True, "digit_sent": digit}

        if kind == "transfer_call":
            allowed, schedule_error = _schedule_allows_execution(config.get("schedule"))
            if not allowed:
                return {"ok": False, "error": schedule_error, "transfer_available": False}
            if config.get("assign_human_agent") and not config.get("client_transfer_number"):
                return {"ok": False, "error": "Human-agent assignment is enabled but no client transfer number is configured."}
            if config.get("transfer_mode", "cold_transfer") == "warm_transfer":
                return {
                    "ok": False,
                    "error": (
                        "Warm transfer cannot be completed by the configured LiveKit blind-transfer API. "
                        "An outbound SIP trunk and an attended-transfer/conference handoff service are required."
                    ),
                    "requires_telephony_configuration": True,
                }
            target = (
                config.get("client_transfer_number") if config.get("assign_human_agent")
                else config.get("phone_number") or arguments.get("phone_number") or config.get("client_transfer_number")
            )
            if not target:
                return {"ok": False, "error": "No transfer destination was supplied."}
            target = re.sub(r"[\s\-()]", "", str(target))
            if not re.fullmatch(r"\+[1-9]\d{6,14}", target):
                return {"ok": False, "error": "Transfer destination must be a valid E.164 phone number."}
            sip_participant = next(
                (p for p in room.remote_participants.values()
                 if p.kind == rtc.ParticipantKind.PARTICIPANT_KIND_SIP),
                None,
            )
            if sip_participant is None:
                return {"ok": False, "error": "LiveKit SIP transfer requires a SIP caller. This session is a browser web call."}
            async with api.LiveKitAPI() as lkapi:
                transfer_result = await lkapi.sip.transfer_sip_participant(
                    api.TransferSIPParticipantRequest(
                        room_name=room_name,
                        participant_identity=sip_participant.identity,
                        transfer_to=str(target),
                        play_dialtone=True,
                    )
                )
            transfer_status = str(getattr(transfer_result, "status", "")).lower()
            if transfer_status and transfer_status not in {"1", "success", "sip_transfer_status_success"}:
                return {
                    "ok": False,
                    "error": "The SIP provider did not confirm the transfer.",
                    "transfer_status": transfer_status,
                }
            return {
                "ok": True,
                "transferred": True,
                "execution_message": config.get("execution_message"),
                "on_hold_music_applied": False,
                "warning": (
                    "Custom hold music is not injected by the LiveKit blind-transfer endpoint. "
                    "The transfer uses the provider dialtone when enabled."
                ),
                "human_agent_assigned": bool(config.get("assign_human_agent")),
            }

        return {"ok": False, "error": f"Unsupported function type: {kind}"}
    except Exception as exc:  # runtime errors are returned to the model, not leaked to caller
        logger.exception("Agent function %s failed", name)
        return {"ok": False, "error": f"Function execution failed: {type(exc).__name__}"}
