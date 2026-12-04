# Agent Builder Webhooks (backend)

Agent Builder webhook settings are now connected to a durable post-call delivery queue. This is separate from organization-level `WebhookEndpoint` / `WebhookDelivery` records.

## Supported behavior

- `webhook_settings.enabled` must be `true`.
- Destinations are read from `webhook_settings.webhooks`; the legacy single-destination `webhook_settings.configuration` shape is also accepted.
- `url`, `method` (`POST`, `PUT`, or `PATCH`), custom `headers`, `retries`, and `timeout_seconds` are applied per destination.
- `retries` means additional attempts after the first attempt (bounded to the Agent Builder schema limit of 5); timeout is bounded to 1–120 seconds.
- Up to 10 webhook destinations are supported by the Agent Full schema; custom headers are limited to 20 per destination and encrypted in the delivery snapshot.
- `webhook_settings.events`, when non-empty, filters events. An empty list subscribes to the Agent events emitted by this backend.
- `call.completed` is queued after post-call analysis (even if analysis fails). `call.failed` is queued when call finalization marks the call failed.
- Delivery is asynchronous through the existing background webhook worker. Failures are retried with bounded exponential backoff and final status is retained in `agent_webhook_deliveries`.
- Custom header snapshots in the delivery queue are Fernet-encrypted using `SECRETS_ENCRYPTION_KEY`.
- Redirects and environment-provided proxies are disabled. At send time every DNS answer is checked; the TCP backend is pinned to the validated public IP set while the original hostname remains in use for the HTTP Host header and TLS SNI/certificate verification. Private, loopback, link-local, reserved, and mixed public/private DNS answers are rejected.
- Queue insertion uses the database unique idempotency constraint inside a savepoint, so simultaneous finalization workers cannot enqueue duplicate deliveries or poison the surrounding call transaction.
- Worker claims use `FOR UPDATE SKIP LOCKED`; network failures and non-2xx responses are retried using 30s, 2m, 10m, 1h, and 6h backoff intervals until the configured attempt limit is reached.

## Example Agent configuration

```json
{
  "enabled": true,
  "events": ["call.completed", "call.failed"],
  "webhooks": [
    {
      "url": "https://example.com/agni/events",
      "method": "POST",
      "headers": {"Authorization": "Bearer YOUR_TOKEN"},
      "retries": 3,
      "timeout_seconds": 10
    }
  ]
}
```

The payload envelope contains `id`, `event`, `created_at`, `agent_id`, `org_id`, and `data`. `data` contains call metadata, recording URL, summary, post-call analysis, and timestamped transcript messages. When a campaign call can be linked to a `CampaignContact`, `contact_id`, `attempt`, contact phone, name, and email are populated from the related contact. Values that the current schema does not persist (for example, call latency and a separate callee number) remain `null`; the backend does not fabricate them.

## Migration and verification

Apply the new migration after the current database revision:

```powershell
alembic upgrade head
```

Run focused tests:

```powershell
pytest tests/test_agent_webhook_service.py -v
```

## Security and storage note

The queued copy of custom headers is Fernet-encrypted. The source `agents.webhook_settings` JSONB configuration remains in the existing Agent Builder storage format, so header values in that source configuration are still plaintext at rest. Encrypting the source field requires a coordinated Agent API read/write compatibility change and should be treated as a separate security migration rather than silently changing the JSON contract. DNS validation is transport-pinned during delivery; redirects and environment proxies are disabled.
