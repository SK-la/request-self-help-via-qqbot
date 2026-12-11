"""Outbound QQ gateway loop.

The PC connects out to the platform. A stored session id and sequence let a
short disconnect resume and receive events that arrived in between. A long
power-off still needs people to send again; QQ does not keep those events.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone

from qq_codex_bridge.qq_protocol import (
    GatewaySession,
    group_message_from_dispatch,
    heartbeat_payload,
)
from qq_codex_bridge.store import Store

log = logging.getLogger(__name__)

_STOP_CLOSE = {4914, 4915}


async def run_gateway(
    *,
    token_factory,
    url_factory,
    app_id: str,
    store: Store,
    on_message,
    stop: asyncio.Event,
) -> None:
    import websockets

    backoff = 1
    session_id, seq = store.load_gateway_cursor()
    while not stop.is_set():
        try:
            token = await asyncio.to_thread(token_factory)
            url = await asyncio.to_thread(url_factory)
            session = GatewaySession(token, session_id=session_id, seq=seq)
            headers = {"Authorization": f"QQBot {token}", "X-Union-Appid": app_id}
            async with websockets.connect(
                url,
                additional_headers=headers,
                open_timeout=30,
                ping_interval=None,
                max_size=8 * 1024 * 1024,
            ) as websocket:
                backoff = 1
                await _pump(websocket, session, store, on_message, stop)
                session_id, seq = session.session_id, session.seq
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            code = getattr(exc, "code", None)
            if code in _STOP_CLOSE:
                log.error("qq gateway refused the bot (close %s); check the sandbox or ban status", code)
                session_id, seq = None, None
                store.save_gateway_cursor(None, None)
                await _sleep(stop, 300)
                continue
            if code in {4006, 4007, 4013, 4014}:
                session_id, seq = None, None
                store.save_gateway_cursor(None, None)
            else:
                session_id, seq = store.load_gateway_cursor()
            log.warning("qq gateway disconnected (%s); retrying in %ss", type(exc).__name__, backoff)
            await _sleep(stop, backoff)
            backoff = min(backoff * 2, 60)


async def _pump(websocket, session: GatewaySession, store: Store, on_message, stop: asyncio.Event) -> None:
    heartbeat_task: asyncio.Task | None = None
    try:
        while not stop.is_set():
            timeout = max(((session.heartbeat_ms or 45000) / 1000) * 2, 30)
            raw = await asyncio.wait_for(websocket.recv(), timeout=timeout)
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            payload = json.loads(raw)
            replies = session.observe(payload)
            store.save_gateway_cursor(session.session_id, session.seq)
            for reply in replies:
                await websocket.send(json.dumps(reply))
            if heartbeat_task is None and session.heartbeat_ms:
                heartbeat_task = asyncio.create_task(_heartbeats(websocket, session, stop))
            event_type = payload.get("t")
            data = payload.get("d")
            if payload.get("op") == 0 and isinstance(event_type, str) and isinstance(data, dict):
                message = group_message_from_dispatch(
                    event_type,
                    data,
                    datetime.now(timezone.utc),
                )
                if message is not None:
                    await on_message(message)
    finally:
        if heartbeat_task is not None:
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except asyncio.CancelledError:
                pass


async def _heartbeats(websocket, session: GatewaySession, stop: asyncio.Event) -> None:
    while not stop.is_set():
        await _sleep(stop, (session.heartbeat_ms or 45000) / 1000)
        if stop.is_set():
            return
        await websocket.send(json.dumps(heartbeat_payload(session.seq)))


async def _sleep(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        return
