"""
AutoFix AI v5.0 — WebSocket Endpoint
Real-time repair events over WebSocket (alternative to SSE).
Same event stream as SSE, different transport.

Why WebSocket over SSE:
  - Bidirectional: client can send cancellation signal mid-repair
  - Better proxy compatibility (some corporate proxies kill SSE)
  - More natural for browser apps

Protocol:
  Client connects: ws://api/api/v1/ws/repairs
  Client sends:    {"action": "repair", "traceback": "...", "validation_level": "basic"}
  Server sends:    {"event": "REPAIR_STARTED", "session_id": "...", ...}
                   {"event": "FINGERPRINT_COMPUTED", ...}
                   {"event": "RULE_HIT", ...}
                   {"event": "REPAIR_COMPLETE", "status": "fixed", "patch": "..."}
  Client can send: {"action": "cancel"}  → cancels in-flight repair
"""
from __future__ import annotations
import asyncio
import json
import uuid
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect, status

from app.dependencies import get_current_user_from_token, get_repair_orchestrator
from app.services.repair_orchestrator import RepairOrchestrator, RepairRequest

log = structlog.get_logger(__name__)
router = APIRouter()


@router.websocket("/repairs")
async def websocket_repairs(
    websocket: WebSocket,
    token: str = "",
) -> None:
    """
    WebSocket endpoint for repair events.
    Authenticate via query param: ws://api/api/v1/ws/repairs?token=<jwt>
    """
    await websocket.accept()

    # Authenticate
    try:
        from app.dependencies import verify_ws_token
        current_user = await verify_ws_token(token)
        if not current_user:
            await websocket.send_json({"event": "ERROR", "message": "Authentication failed"})
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return
    except Exception:
        await websocket.send_json({"event": "ERROR", "message": "Authentication required"})
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    session_id = str(uuid.uuid4())
    log.info("websocket_connected", session_id=session_id[:12], user=str(current_user.id)[:8])

    cancel_event = asyncio.Event()
    active_task: asyncio.Task | None = None

    try:
        while True:
            try:
                raw = await asyncio.wait_for(websocket.receive_json(), timeout=300)
            except asyncio.TimeoutError:
                await websocket.send_json({"event": "HEARTBEAT", "done": False})
                continue

            action = raw.get("action", "")

            if action == "repair":
                traceback_text = raw.get("traceback", "")
                if not traceback_text.strip():
                    await websocket.send_json({
                        "event": "ERROR",
                        "message": "traceback is required"
                    })
                    continue

                # Cancel any existing repair
                if active_task and not active_task.done():
                    cancel_event.set()
                    await asyncio.sleep(0.1)
                    cancel_event.clear()

                # Start new repair
                request = RepairRequest(
                    traceback_text=traceback_text,
                    repo_path=raw.get("repo_path"),
                    validation_level=raw.get("validation_level", "basic"),
                    allow_auto_apply=raw.get("allow_auto_apply", False),
                )

                async def run_repair():
                    try:
                        from app.dependencies import get_repair_orchestrator_direct
                        orchestrator = get_repair_orchestrator_direct()
                        async for event in orchestrator.repair(request):
                            if cancel_event.is_set():
                                await websocket.send_json({
                                    "event": "CANCELLED",
                                    "session_id": session_id,
                                })
                                return
                            payload = {"event": event.event_type, "session_id": session_id}
                            payload.update(event.payload)
                            await websocket.send_json(payload)
                    except WebSocketDisconnect:
                        pass
                    except Exception as e:
                        log.error("ws_repair_error", error=str(e))
                        try:
                            await websocket.send_json({
                                "event": "ERROR",
                                "message": str(e)[:200],
                                "session_id": session_id,
                            })
                        except Exception:
                            pass

                active_task = asyncio.create_task(run_repair())

            elif action == "cancel":
                cancel_event.set()
                await websocket.send_json({
                    "event": "CANCELLED",
                    "session_id": session_id,
                    "message": "Repair cancelled by client"
                })

            elif action == "ping":
                await websocket.send_json({"event": "PONG", "session_id": session_id})

            else:
                await websocket.send_json({
                    "event": "ERROR",
                    "message": f"Unknown action: {action}. Valid: repair, cancel, ping"
                })

    except WebSocketDisconnect:
        log.info("websocket_disconnected", session_id=session_id[:12])
    except Exception as e:
        log.error("websocket_error", error=str(e), session_id=session_id[:12])
    finally:
        if active_task and not active_task.done():
            active_task.cancel()
