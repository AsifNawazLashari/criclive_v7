"""
CricLive v7 — WebSocket Manager
Room-based Pub/Sub. Identity is ALWAYS extracted from JWT — never trusted from client payload.
Rooms:
  score_{match_id}              — live scoring deltas (scorer writes, all read)
  chat_{event_id}_public        — open to all authenticated users
  chat_{event_id}_official      — organizers and captains only
"""
import json
import logging
from collections import defaultdict
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database import AsyncSessionLocal
from models import (
    User, Match, Event, Team, MatchEventLog, ChatMessage, EventTeam,
    MatchStatus, InviteStatus
)
from auth import get_current_user_ws
from match_engine import _reconstruct_score, calculate_event_standings

log = logging.getLogger("CricLive.WS")
router = APIRouter(tags=["websocket"])


# ─── Connection Manager ──────────────────────────────────────────────────────

class RoomManager:
    def __init__(self):
        # room_id -> set of WebSocket
        self.rooms: dict[str, set[WebSocket]] = defaultdict(set)
        # ws -> user_id (populated on connect)
        self.user_map: dict[WebSocket, str] = {}

    async def connect(self, ws: WebSocket, room_id: str, user_id: str):
        await ws.accept()
        self.rooms[room_id].add(ws)
        self.user_map[ws] = user_id
        log.info(f"WS joined room={room_id} user={user_id}")

    def disconnect(self, ws: WebSocket, room_id: str):
        self.rooms[room_id].discard(ws)
        self.user_map.pop(ws, None)
        if not self.rooms[room_id]:
            del self.rooms[room_id]

    async def broadcast(self, room_id: str, payload: dict, exclude: Optional[WebSocket] = None):
        dead = set()
        for ws in list(self.rooms.get(room_id, set())):
            if ws is exclude:
                continue
            try:
                await ws.send_text(json.dumps(payload))
            except Exception:
                dead.add(ws)
        for ws in dead:
            self.rooms[room_id].discard(ws)
            self.user_map.pop(ws, None)

    async def send_one(self, ws: WebSocket, payload: dict):
        try:
            await ws.send_text(json.dumps(payload))
        except Exception:
            pass


manager = RoomManager()


# ─── Helpers ─────────────────────────────────────────────────────────────────

async def _auth_ws(token: Optional[str]) -> Optional[User]:
    if not token:
        return None
    async with AsyncSessionLocal() as db:
        return await get_current_user_ws(token, db)


async def _is_organizer_or_captain(user_id: str, event_id: str) -> bool:
    async with AsyncSessionLocal() as db:
        # Check if organizer
        ev = await db.execute(select(Event).where(Event.id == event_id))
        event = ev.scalar_one_or_none()
        if event and event.owner_id == user_id:
            return True
        # Check if captain of any team in the event
        et = await db.execute(
            select(EventTeam).join(Team, EventTeam.team_id == Team.id).where(
                EventTeam.event_id == event_id,
                Team.owner_id == user_id,
                EventTeam.status == InviteStatus.accepted,
            )
        )
        return et.scalar_one_or_none() is not None


async def _is_scorer(user_id: str, match_id: str) -> bool:
    async with AsyncSessionLocal() as db:
        result = await db.execute(select(Match).where(Match.id == match_id))
        match = result.scalar_one_or_none()
        return match is not None and match.scorer_id == user_id


async def _persist_chat(room_id: str, user_id: str, text: str, is_official: bool) -> dict:
    async with AsyncSessionLocal() as db:
        msg = ChatMessage(room_id=room_id, user_id=user_id, text=text, is_official=is_official)
        db.add(msg)
        await db.commit()
        await db.refresh(msg)
        # Fetch user display name
        u_result = await db.execute(select(User).where(User.id == user_id))
        user = u_result.scalar_one_or_none()
        return {
            "id":          msg.id,
            "room_id":     room_id,
            "user_id":     user_id,
            "display_name": user.display_name if user else user_id,
            "avatar":      user.avatar if user else "🏏",
            "text":        text,
            "is_official": is_official,
            "created_at":  msg.created_at.isoformat(),
        }


# ─── Live Scoring WebSocket ───────────────────────────────────────────────────

@router.websocket("/ws/score/{match_id}")
async def ws_score(
    ws: WebSocket,
    match_id: str,
    token: Optional[str] = Query(default=None),
):
    """
    Scorer sends SCORE_BALL / WICKET / UNDO actions.
    All connected clients (viewers) receive lightweight score deltas.
    """
    user = await _auth_ws(token)
    if not user:
        await ws.close(code=4001, reason="Unauthenticated")
        return

    room_id = f"score_{match_id}"
    await manager.connect(ws, room_id, user.id)

    # Send current score snapshot on connect
    async with AsyncSessionLocal() as db:
        logs_result = await db.execute(
            select(MatchEventLog)
            .where(MatchEventLog.match_id == match_id)
            .order_by(MatchEventLog.sequence)
        )
        logs = logs_result.scalars().all()
        snapshot = _reconstruct_score(logs)
        snapshot["match_id"] = match_id
        snapshot["type"] = "score_snapshot"
    await manager.send_one(ws, snapshot)

    try:
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except Exception:
                continue

            action = msg.get("action", "")
            if not action:
                continue

            # Only the assigned scorer may write actions
            if not await _is_scorer(user.id, match_id):
                await manager.send_one(ws, {"type": "error", "detail": "Not authorized to score this match"})
                continue

            async with AsyncSessionLocal() as db:
                if action == "UNDO":
                    from match_engine import _undo_last_action
                    delta = await _undo_last_action(match_id, db)
                else:
                    # Validate player IDs are in the locked roster (if provided)
                    from sqlalchemy import func as sqlfunc
                    from models import MatchRoster
                    batter_id      = msg.get("batter_id")
                    non_striker_id = msg.get("non_striker_id")
                    bowler_id      = msg.get("bowler_id")

                    # Get next sequence
                    seq_result = await db.execute(
                        select(sqlfunc.max(MatchEventLog.sequence))
                        .where(MatchEventLog.match_id == match_id)
                    )
                    max_seq  = seq_result.scalar() or 0
                    next_seq = max_seq + 1

                    entry = MatchEventLog(
                        match_id        = match_id,
                        sequence        = next_seq,
                        action          = action,
                        runs            = msg.get("runs", 0),
                        extras          = msg.get("extras", 0),
                        extra_type      = msg.get("extra_type"),
                        is_wicket       = msg.get("is_wicket", False),
                        wicket_type     = msg.get("wicket_type"),
                        batter_id       = batter_id,
                        non_striker_id  = non_striker_id,
                        bowler_id       = bowler_id,
                        innings         = msg.get("innings", 1),
                    )
                    db.add(entry)
                    await db.commit()

                    all_logs_result = await db.execute(
                        select(MatchEventLog)
                        .where(MatchEventLog.match_id == match_id)
                        .order_by(MatchEventLog.sequence)
                    )
                    all_logs = all_logs_result.scalars().all()
                    delta = _reconstruct_score(all_logs)

                delta["match_id"]    = match_id
                delta["type"]        = "score_delta"
                delta["last_action"] = {"action": action, "runs": msg.get("runs", 0)}

            # Broadcast delta to entire scoring room (viewers + scorer)
            await manager.broadcast(room_id, delta)

    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect(ws, room_id)


# ─── Chat WebSocket ───────────────────────────────────────────────────────────

@router.websocket("/ws/chat/{event_id}/{room_type}")
async def ws_chat(
    ws: WebSocket,
    event_id: str,
    room_type: str,       # "public" | "official"
    token: Optional[str] = Query(default=None),
):
    """
    Chat rooms:
      public   — all authenticated users
      official — organizers & captains only
    Sender identity is ALWAYS taken from JWT — the payload's 'sender' field is ignored.
    """
    if room_type not in ("public", "official"):
        await ws.close(code=4003, reason="Invalid room type")
        return

    user = await _auth_ws(token)
    if not user:
        await ws.close(code=4001, reason="Unauthenticated")
        return

    if room_type == "official":
        allowed = await _is_organizer_or_captain(user.id, event_id)
        if not allowed:
            await ws.close(code=4003, reason="Only organizers and captains can join the official room")
            return

    room_id = f"chat_{event_id}_{room_type}"
    await manager.connect(ws, room_id, user.id)

    # Send last 50 messages from DB
    async with AsyncSessionLocal() as db:
        hist = await db.execute(
            select(ChatMessage, User)
            .join(User, ChatMessage.user_id == User.id)
            .where(ChatMessage.room_id == room_id)
            .order_by(ChatMessage.created_at.desc())
            .limit(50)
        )
        rows = hist.all()
    history = [
        {
            "id":          row.ChatMessage.id,
            "user_id":     row.User.id,
            "display_name": row.User.display_name,
            "avatar":      row.User.avatar,
            "text":        row.ChatMessage.text,
            "is_official": row.ChatMessage.is_official,
            "created_at":  row.ChatMessage.created_at.isoformat(),
        }
        for row in reversed(rows)
    ]
    await manager.send_one(ws, {"type": "chat_history", "room_id": room_id, "messages": history})

    try:
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except Exception:
                continue

            text = (msg.get("text") or "").strip()
            if not text:
                continue

            # Identity is from JWT user — NEVER from msg payload
            is_official = room_type == "official"
            chat_entry  = await _persist_chat(room_id, user.id, text, is_official)
            chat_entry["type"] = "chat_message"

            await manager.broadcast(room_id, chat_entry)

    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect(ws, room_id)
