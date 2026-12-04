from __future__ import annotations

import asyncio
import hmac
import inspect
import logging
import time
from collections import deque
from typing import AsyncIterator

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.core.config import settings
from app.services.streaming_stt_service import DeepgramSTTService
from app.services import streaming_stt_service as _sts_module


logger = logging.getLogger("stt_api")

router = APIRouter(prefix="/stt", tags=["stt"])

_SENTINEL = object()

# A dead Deepgram session is replaced when the next microphone audio
# arrives (never while idle, so a closed browser tab does not cause a
# reconnect loop or billed silence).  Restarts are capped so a permanent
# failure (bad key, no network) still closes the socket.
MAX_RESTARTS = 5
RESTART_WINDOW_S = 60.0
RESTART_CANCEL_TIMEOUT_S = 3.0

SUPPORTED_LANGUAGE_MODES = {
    "english", "hindi", "hinglish", "marathi", "multi"
}

LANGUAGE_ALIASES = {
    "en": "english",
    "en-in": "english",
    "english": "english",
    "hi": "hindi",
    "hindi": "hindi",
    "hinglish": "hinglish",
    "mr": "marathi",
    "marathi": "marathi",
    "auto": "multi",
    "multi": "multi",
}


try:
    logger.info("STT endpoint loaded from: %s", __file__)
    logger.info(
        "Streaming STT service loaded from: %s",
        inspect.getfile(_sts_module),
    )
    logger.info(
        "DeepgramSTTService source: %s",
        inspect.getsourcefile(DeepgramSTTService),
    )
except Exception:
    logger.exception("Unable to inspect STT module paths")


def _swallow_task_result(task: asyncio.Task) -> None:
    """Retrieve a replaced task's outcome so asyncio does not warn."""
    if not task.cancelled():
        task.exception()


@router.websocket("/stream")
async def stt_stream(websocket: WebSocket) -> None:
    connection_id = f"{id(websocket):x}"
    started_at = time.monotonic()

    requested_language = (
        websocket.query_params.get("language") or ""
    ).strip().lower()

    language = (
        LANGUAGE_ALIASES.get(requested_language)
        if requested_language
        else None
    )

    # Validate token before accepting the connection.
    expected_token = settings.STT_INTERNAL_TOKEN

    if expected_token:
        supplied_token = websocket.query_params.get("token") or ""

        if not hmac.compare_digest(supplied_token, expected_token):
            logger.warning(
                "[%s] Rejected STT connection: invalid token",
                connection_id,
            )
            await websocket.close(code=1008)
            return

    if requested_language and language is None:
        await websocket.accept()
        await websocket.send_json({
            "type": "error",
            "message": (
                f"Unsupported language '{requested_language}'. "
                f"Supported: {', '.join(sorted(SUPPORTED_LANGUAGE_MODES))}"
            ),
        })
        await websocket.close(code=1008)
        return

    await websocket.accept()

    logger.info(
        "[%s] STT WebSocket connected | language=%s | client=%s",
        connection_id,
        language or "configured-default",
        websocket.client,
    )

    audio_queue: asyncio.Queue = asyncio.Queue(maxsize=500)

    client_connected = True
    closing = False
    needs_restart = False
    stt_task: asyncio.Task | None = None
    stt_generation = 0
    restart_times: deque[float] = deque()

    received_chunks = 0
    received_bytes = 0
    last_audio_log = time.monotonic()
    audio_log_interval = 5.0

    async def audio_generator() -> AsyncIterator[bytes]:
        """Yield queued PCM audio to the Deepgram service."""

        while True:
            item = await audio_queue.get()

            try:
                if item is _SENTINEL:
                    logger.info(
                        "[%s] Audio generator received shutdown signal",
                        connection_id,
                    )
                    return

                if not isinstance(item, bytes) or not item:
                    continue

                yield item

            finally:
                audio_queue.task_done()

    async def send_to_client(payload: dict) -> None:
        """Send one event to the voice worker (no restart logic)."""

        nonlocal client_connected

        if not client_connected:
            logger.debug(
                "[%s] Client disconnected; dropping event %s",
                connection_id,
                payload.get("type", "unknown"),
            )
            return

        try:
            await websocket.send_json(payload)

        except (WebSocketDisconnect, RuntimeError):
            client_connected = False
            logger.info(
                "[%s] WebSocket unavailable while sending STT event",
                connection_id,
            )

        except Exception:
            client_connected = False
            logger.exception(
                "[%s] Failed to send STT event",
                connection_id,
            )

    async def on_transcript(payload: dict) -> None:
        """Forward normalized Deepgram events to the caller."""

        nonlocal needs_restart

        event_type = payload.get("type", "unknown")
        transcript = payload.get("transcript", "")

        logger.info(
            "[%s] STT EVENT | type=%s | transcript=%r | backend=%s",
            connection_id,
            event_type,
            transcript,
            payload.get("stt_backend", "unknown"),
        )

        if event_type == "error" and not closing:
            # The Deepgram session is unhealthy (for example the 1011
            # idle timeout).  Replace it when the next audio arrives.
            needs_restart = True
            logger.warning(
                "[%s] Deepgram reported an error; session will be "
                "replaced on the next audio chunk",
                connection_id,
            )

        await send_to_client(payload)

    def make_callback(generation: int):
        async def callback(payload: dict) -> None:
            # Events from a session that was already replaced are stale.
            if generation != stt_generation:
                return
            await on_transcript(payload)

        return callback

    async def run_stt(generation: int) -> None:
        logger.info(
            "[%s] Deepgram task started | generation=%d",
            connection_id,
            generation,
        )

        stt = DeepgramSTTService(
            samplerate=16_000,
            language=language,
        )

        logger.info(
            "[%s] Deepgram initialized | mode=%s | backend=%s | "
            "model=%s | language=%s",
            connection_id,
            stt.language_mode,
            stt.backend,
            stt.model,
            stt.language,
        )

        await stt.stream_audio_chunks(
            audio_gen=audio_generator(),
            on_transcript=make_callback(generation),
            trailing_wait_s=2.0,
            encoding="linear16",
            sample_rate=16_000,
            channels=1,
        )

        logger.info(
            "[%s] Deepgram stream_audio_chunks finished | generation=%d",
            connection_id,
            generation,
        )

    def on_stt_done(task: asyncio.Task) -> None:
        nonlocal needs_restart

        if task is not stt_task or closing or task.cancelled():
            return

        exception = task.exception()

        if exception is not None:
            logger.error(
                "[%s] Deepgram task failed: %s",
                connection_id,
                exception,
            )
        else:
            logger.warning(
                "[%s] Deepgram task ended while the client is connected",
                connection_id,
            )

        needs_restart = True

    def start_stt() -> None:
        nonlocal stt_task, stt_generation

        stt_generation += 1

        task = asyncio.create_task(
            run_stt(stt_generation),
            name=f"deepgram-stt-{connection_id}-{stt_generation}",
        )
        task.add_done_callback(on_stt_done)
        stt_task = task

    async def restart_stt(reason: str) -> None:
        nonlocal stt_task, needs_restart

        now = time.monotonic()

        while restart_times and now - restart_times[0] > RESTART_WINDOW_S:
            restart_times.popleft()

        if len(restart_times) >= MAX_RESTARTS:
            raise RuntimeError(
                f"Deepgram restarted {MAX_RESTARTS} times in "
                f"{RESTART_WINDOW_S:.0f}s; giving up"
            )

        restart_times.append(now)

        logger.warning(
            "[%s] Restarting Deepgram | reason=%s",
            connection_id,
            reason,
        )

        old = stt_task
        stt_task = None

        if old is not None:
            old.add_done_callback(_swallow_task_result)

            if not old.done():
                old.cancel()
                await asyncio.wait(
                    {old},
                    timeout=RESTART_CANCEL_TIMEOUT_S,
                )

        needs_restart = False
        start_stt()

    try:
        start_stt()

        while True:
            message = await websocket.receive()

            if message.get("type") == "websocket.disconnect":
                client_connected = False
                logger.info(
                    "[%s] Client disconnected",
                    connection_id,
                )
                break

            audio_chunk = message.get("bytes")

            if audio_chunk is None:
                # Ignore text messages but log them for diagnosis.
                text_message = message.get("text")
                if text_message is not None:
                    logger.debug(
                        "[%s] Ignoring WebSocket text message: %r",
                        connection_id,
                        text_message[:200],
                    )
                continue

            if not audio_chunk:
                continue

            if needs_restart:
                await restart_stt("previous Deepgram session ended")

            received_chunks += 1
            received_bytes += len(audio_chunk)

            if len(audio_chunk) % 2 != 0:
                logger.warning(
                    "[%s] Odd PCM16 chunk size: %d bytes",
                    connection_id,
                    len(audio_chunk),
                )

            now = time.monotonic()

            if received_chunks == 1 or now - last_audio_log >= audio_log_interval:
                logger.info(
                    "[%s] AUDIO RECEIVED | chunks=%d | bytes=%d | "
                    "chunk_size=%d | elapsed=%.2fs | queue=%d",
                    connection_id,
                    received_chunks,
                    received_bytes,
                    len(audio_chunk),
                    now - started_at,
                    audio_queue.qsize(),
                )
                last_audio_log = now

            try:
                audio_queue.put_nowait(audio_chunk)
            except asyncio.QueueFull:
                logger.error(
                    "[%s] Audio queue full; dropping incoming audio",
                    connection_id,
                )
                await send_to_client({
                    "type": "error",
                    "message": "STT audio queue is full",
                })

    except WebSocketDisconnect:
        client_connected = False
        logger.info("[%s] WebSocket disconnected", connection_id)

    except Exception as exc:
        logger.exception(
            "[%s] STT endpoint failed",
            connection_id,
        )

        if client_connected:
            await send_to_client({
                "type": "error",
                "message": str(exc),
            })

    finally:
        closing = True

        logger.info(
            "[%s] Shutting down STT | received_chunks=%d | "
            "received_bytes=%d",
            connection_id,
            received_chunks,
            received_bytes,
        )

        # Do not disable client_connected until Deepgram has had a chance
        # to deliver its final transcript.
        task = stt_task

        if task is not None and not task.done():
            try:
                try:
                    audio_queue.put_nowait(_SENTINEL)
                except asyncio.QueueFull:
                    # Consumer is dead or far behind: make room.
                    try:
                        audio_queue.get_nowait()
                        audio_queue.task_done()
                    except asyncio.QueueEmpty:
                        pass
                    audio_queue.put_nowait(_SENTINEL)

                await asyncio.wait_for(
                    task,
                    timeout=8.0,
                )

            except asyncio.TimeoutError:
                logger.warning(
                    "[%s] STT shutdown timed out; cancelling task",
                    connection_id,
                )
                task.cancel()
                await asyncio.gather(
                    task,
                    return_exceptions=True,
                )

            except Exception:
                logger.exception(
                    "[%s] Error while finalizing Deepgram",
                    connection_id,
                )

        elif task is not None:
            try:
                task.result()
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception(
                    "[%s] Deepgram task ended with an error",
                    connection_id,
                )

        client_connected = False

        try:
            await websocket.close()
        except Exception:
            pass

        logger.info(
            "[%s] STT WebSocket closed | duration=%.2fs",
            connection_id,
            time.monotonic() - started_at,
        )
