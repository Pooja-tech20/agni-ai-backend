"""
Agni AI - Streaming STT Adapter

Connects the LiveKit audio pipeline to the team's streaming STT endpoint.

The adapter sends continuous raw PCM16 audio over WebSocket and receives
streaming transcription/VAD events from the STT service.

Expected audio format:
    Sample rate: 16 kHz
    Channels: 1 (mono)
    Encoding: linear16 / PCM16

Expected server endpoint:
    ws://127.0.0.1:8000/api/v1/stt/stream
"""

from __future__ import annotations

import asyncio
import os
from urllib.parse import quote
import json
from typing import Any

import websockets


class STTStreamAdapter:
    """
    WebSocket client for the streaming STT service.

    Responsibilities:
        1. Open the STT WebSocket connection.
        2. Send continuous PCM16 audio chunks.
        3. Receive partial/final transcript and VAD events.
        4. Close the connection cleanly.
    """

    def __init__(self, endpoint: str) -> None:
        self.endpoint = endpoint

        self.websocket: Any | None = None
        self.receive_task: asyncio.Task | None = None

        # Events received from the STT server are placed here so that
        # the LiveKit audio receiving loop is not blocked by STT responses.
        self.event_queue: asyncio.Queue[dict] = asyncio.Queue()

        self._connection_lock = asyncio.Lock()

    async def connect(self) -> None:
        """Open the STT WebSocket connection safely."""
        async with self._connection_lock:
            await self._connect_unlocked()


    async def _connect_unlocked(self) -> None:
        if self.websocket is not None:
            return

        endpoint = self.endpoint
        token = os.getenv("STT_INTERNAL_TOKEN")

        if token:
            sep = "&" if "?" in endpoint else "?"
            endpoint = f"{endpoint}{sep}token={quote(token)}"

        websocket = await websockets.connect(
            endpoint,
            ping_interval=20,
            ping_timeout=20,
            close_timeout=10,
        )

        self.websocket = websocket
        self.receive_task = asyncio.create_task(
            self._receive_loop(websocket)
        )

        print("Connected to streaming STT.")

    async def _receive_loop(self, websocket: Any) -> None:
        """Continuously receive STT events."""

        try:
            async for message in websocket:
                try:
                    payload = json.loads(message)

                    if isinstance(payload, dict):
                        await self.event_queue.put(payload)

                except json.JSONDecodeError:
                    print("[STT] Received invalid JSON message.")

            await self.event_queue.put({
                "type": "error",
                "message": "STT WebSocket closed by server.",
            })

        except asyncio.CancelledError:
            raise

        except Exception as exc:
            print(f"[STT] Receive error: {exc}")

            await self.event_queue.put({
                "type": "error",
                "message": str(exc),
            })

        finally:
            if self.websocket is websocket:
                self.websocket = None

    async def send_audio(self, audio_data: bytes) -> None:
        """Send audio and attempt one reconnection if the connection fails."""

        if not audio_data:
            return

        async with self._connection_lock:
            for attempt in range(2):
                if self.websocket is None:
                    try:
                        await self._connect_unlocked()
                    except Exception as exc:
                        print(f"[STT] Reconnection failed: {exc}")
                        continue

                websocket = self.websocket

                if websocket is None:
                    continue

                try:
                    await websocket.send(audio_data)
                    return

                except Exception as exc:
                    print(f"[STT] Audio send failed: {exc}")

                    if self.websocket is websocket:
                        self.websocket = None

                    old_receive_task = self.receive_task
                    self.receive_task = None

                    try:
                        await websocket.close()
                    except Exception:
                        pass

                    if old_receive_task and not old_receive_task.done():
                        old_receive_task.cancel()
                        try:
                            await old_receive_task
                        except asyncio.CancelledError:
                            pass

            print("[STT] Audio chunk dropped after reconnection attempts.")

    async def receive_event(self) -> dict:
        """
        Wait for the next transcription/VAD event.

        The caller can use this from a separate async task while audio
        continues to be sent through send_audio().
        """

        return await self.event_queue.get()

    async def close(self) -> None:
        """Close the STT WebSocket and stop the receiver task."""

        if self.receive_task is not None:
            self.receive_task.cancel()

            try:
                await self.receive_task
            except asyncio.CancelledError:
                pass

            self.receive_task = None

        if self.websocket is not None:
            await self.websocket.close()
            self.websocket = None

        print("Disconnected from streaming STT.")