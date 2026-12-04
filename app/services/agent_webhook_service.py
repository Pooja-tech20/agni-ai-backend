"""Queue and deliver Agent Builder webhooks with bounded retries."""
from __future__ import annotations

import ipaddress
import json
import logging
import re
import socket
import hashlib
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpcore
import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.crypto import SecretsNotConfigured, decrypt_secret, encrypt_secret
from app.core.url_safety import check_public_http_url
from app.models.agent import Agent
from app.models.agent_webhook import AgentWebhookDelivery
from app.models.call import Call
from app.services.call_lifecycle import build_agent_call_payload

logger = logging.getLogger(__name__)
BACKOFF_SECONDS = (30, 120, 600, 3600, 21600)
ALLOWED_METHODS = {"POST", "PUT", "PATCH"}
FORBIDDEN_HEADERS = {"host", "content-length", "connection", "transfer-encoding", "proxy-authorization", "content-type", "user-agent", "x-agni-event", "x-agni-delivery"}
_HEADER_NAME = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")


def _resolve_public_destination(url: str) -> tuple[str, list[str]]:
    """Validate the URL and resolve every address that may be used to connect.

    The returned addresses are later pinned into the TCP connection so the
    HTTP client cannot perform a second, attacker-controlled DNS lookup. All
    DNS answers must be public; connection fallback stays within that set.
    """
    check_public_http_url(url)
    host = urlsplit(url).hostname or ""
    try:
        literal = ipaddress.ip_address(host)
        addresses = [str(literal)]
    except ValueError:
        try:
            records = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise ValueError(f"Webhook host could not be resolved: {exc}") from exc
        addresses = list(dict.fromkeys(record[4][0] for record in records))

    if not addresses:
        raise ValueError("Webhook host did not resolve")
    for value in addresses:
        address = ipaddress.ip_address(value)
        if address.version == 6 and address.ipv4_mapped:
            address = address.ipv4_mapped
        if not address.is_global:
            raise ValueError("Webhook destination resolves to a private or internal address")
    return host, addresses


def _public_destination(url: str) -> None:
    """Compatibility wrapper for URL validation without opening a socket."""
    _resolve_public_destination(url)


class _PinnedSyncBackend(httpcore.SyncBackend):
    """Connect only to the address validated for this individual delivery."""

    def __init__(self, addresses: list[str] | str):
        self._addresses = [addresses] if isinstance(addresses, str) else list(addresses)
        if not self._addresses:
            raise ValueError("No validated webhook destination addresses")
        self._address = self._addresses[0]  # useful for diagnostics/tests

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        last_error = None
        for address in self._addresses:
            try:
                return super().connect_tcp(
                    address, port, timeout=timeout,
                    local_address=local_address, socket_options=socket_options,
                )
            except Exception as exc:
                last_error = exc
        raise last_error


def _build_pinned_client(url: str, timeout_seconds: int) -> httpx.Client:
    _host, addresses = _resolve_public_destination(url)
    transport = httpx.HTTPTransport()
    # HTTPTransport delegates TCP creation to httpcore. Replacing this backend
    # pins the socket to the exact public IP checked above while preserving the
    # original URL hostname for HTTP Host and TLS certificate/SNI validation.
    transport._pool._network_backend = _PinnedSyncBackend(addresses)
    return httpx.Client(
        timeout=httpx.Timeout(timeout_seconds),
        follow_redirects=False,
        trust_env=False,
        transport=transport,
    )


def _normalize_headers(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ValueError("Webhook headers must be an object")
    if len(value) > 20:
        raise ValueError("A webhook may have at most 20 custom headers")
    normalized: dict[str, str] = {}
    for key, val in value.items():
        name = str(key).strip()
        content = str(val)
        if not name or len(name) > 100 or len(content) > 4000:
            raise ValueError("Webhook header name or value is too long")
        if not _HEADER_NAME.fullmatch(name) or "\r" in content or "\n" in content:
            raise ValueError("Webhook headers contain invalid characters")
        if name.lower() in FORBIDDEN_HEADERS:
            raise ValueError(f"Webhook header '{name}' cannot be overridden")
        normalized[name] = content
    return normalized


def _webhook_configs(settings: dict) -> list[dict]:
    rows = settings.get("webhooks")
    if isinstance(rows, list) and rows:
        return [row for row in rows if isinstance(row, dict)]
    legacy = settings.get("configuration")
    if isinstance(legacy, dict) and legacy.get("url"):
        return [legacy]
    return []


def enqueue_agent_webhooks(
    db: Session, call_id: uuid.UUID, event: str = "call.completed", *, commit: bool = True
) -> int:
    """Snapshot enabled Agent Builder destinations into a durable queue."""
    call = db.get(Call, call_id)
    if call is None or call.agent_id is None:
        return 0
    agent = db.get(Agent, call.agent_id)
    if agent is None:
        return 0
    config = agent.webhook_settings or {}
    if not isinstance(config, dict) or not config.get("enabled"):
        return 0
    selected_events = config.get("events") or []
    if selected_events and event not in selected_events:
        return 0

    payload_data = build_agent_call_payload(db, call)
    payload = {
        "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"agni:{agent.id}:{call.id}:{event}")),
        "event": event,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "agent_id": str(agent.id),
        "org_id": payload_data.pop("org_id"),
        "data": payload_data["data"],
    }
    queued = 0
    for item in _webhook_configs(config):
        url = item.get("url")
        if not isinstance(url, str) or not url.strip():
            continue
        url = url.strip()
        method = str(item.get("method") or "POST").upper().strip()
        if method not in ALLOWED_METHODS:
            logger.warning("Skipping Agent webhook with unsupported method %s (agent=%s)", method, agent.id)
            continue
        try:
            check_public_http_url(url)
            headers = _normalize_headers(item.get("headers") or {})
            encrypted_headers = encrypt_secret(json.dumps(headers)) if headers else None
        except (ValueError, SecretsNotConfigured) as exc:
            logger.warning("Skipping invalid Agent webhook for agent %s: %s", agent.id, exc)
            continue
        idempotency_key = hashlib.sha256(
            f"{agent.id}:{call.id}:{event}:{url}".encode("utf-8")
        ).hexdigest()
        existing = db.execute(
            select(AgentWebhookDelivery.id).where(AgentWebhookDelivery.idempotency_key == idempotency_key)
        ).scalar_one_or_none()
        if existing is not None:
            continue
        try:
            retries = max(0, min(int(item.get("retries", 0)), 5))
            timeout = max(1, min(int(item.get("timeout_seconds", 10)), 120))
        except (TypeError, ValueError):
            logger.warning("Skipping Agent webhook with invalid retry/timeout settings (agent=%s)", agent.id)
            continue
        delivery = AgentWebhookDelivery(
            agent_id=agent.id,
            call_id=call.id,
            event=event,
            idempotency_key=idempotency_key,
            url=url,
            method=method,
            encrypted_headers=encrypted_headers,
            payload=payload,
            max_attempts=retries + 1,
            timeout_seconds=timeout,
            status="pending",
            attempts=0,
            next_attempt_at=datetime.now(timezone.utc),
        )
        # A read-before-insert check alone races when two call-finalization
        # workers enqueue simultaneously. The database unique constraint is
        # authoritative; a savepoint keeps the outer call transaction usable.
        try:
            with db.begin_nested():
                db.add(delivery)
                db.flush()
            queued += 1
        except IntegrityError:
            logger.info("Skipped duplicate Agent webhook delivery %s", idempotency_key)
    if queued and commit:
        db.commit()
    return queued


def send_agent_delivery(delivery: AgentWebhookDelivery, client: httpx.Client | None = None) -> tuple[bool, int | None, str | None]:
    try:
        if client is not None:
            # Injected clients are used by tests and controlled callers; retain
            # the same URL safety check even when transport pinning is external.
            _public_destination(delivery.url)
        custom_headers = {}
        if delivery.encrypted_headers:
            custom_headers = _normalize_headers(json.loads(decrypt_secret(delivery.encrypted_headers)))
        headers = {**custom_headers, "Content-Type": "application/json", "User-Agent": "Agni-Agent-Webhooks/1.0",
                   "X-Agni-Event": delivery.event, "X-Agni-Delivery": str(delivery.id)}
        body = json.dumps(delivery.payload, separators=(",", ":"), default=str).encode()
        http = client or _build_pinned_client(delivery.url, delivery.timeout_seconds)
        try:
            response = http.request(delivery.method, delivery.url, content=body, headers=headers)
        finally:
            if client is None:
                http.close()
        ok = 200 <= response.status_code < 300
        return ok, response.status_code, None if ok else f"HTTP {response.status_code}"
    except Exception as exc:
        return False, None, str(exc)[:500]


def deliver_agent_due(db: Session, limit: int = 50, client: httpx.Client | None = None) -> int:
    now = datetime.now(timezone.utc)
    limit = max(1, min(int(limit), 100))
    rows = db.execute(
        select(AgentWebhookDelivery)
        .where(AgentWebhookDelivery.status == "pending", AgentWebhookDelivery.next_attempt_at <= now)
        .order_by(AgentWebhookDelivery.next_attempt_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    ).scalars().all()
    for delivery in rows:
        ok, code, error = send_agent_delivery(delivery, client)
        delivery.attempts += 1
        delivery.last_status_code = code
        delivery.last_error = error
        if ok:
            delivery.status = "delivered"
            delivery.delivered_at = now
            delivery.next_attempt_at = None
        elif delivery.attempts >= delivery.max_attempts:
            delivery.status = "failed"
            delivery.next_attempt_at = None
        else:
            delay = BACKOFF_SECONDS[min(delivery.attempts - 1, len(BACKOFF_SECONDS) - 1)]
            delivery.next_attempt_at = now + timedelta(seconds=delay)
    if rows:
        db.commit()
    return len(rows)
