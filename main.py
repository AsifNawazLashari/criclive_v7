"""
CricLive v7 — FastAPI Application Entry Point
Run: uvicorn main:app --host 0.0.0.0 --port 8000 --reload
"""
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Depends, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from typing import Optional
import os

from database import get_db, init_db
from models import (
    User, Team, Player, Event, EventTeam, Match, EventStanding, ChatMessage,
    InviteStatus, MatchStatus, PlayerRole, EventFormat
)
from auth import get_current_user, router as auth_router
from match_engine import router as match_router, calculate_event_standings
from websockets import router as ws_router

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("CricLive")


# ─── Lifespan ────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    log.info("=" * 54)
    log.info("  🏏  CricLive v7  — FastAPI + SQLAlchemy")
    log.info("  API  : http://0.0.0.0:8000")
    log.info("  Docs : http://0.0.0.0:8000/docs")
    log.info("=" * 54)
    yield


# ─── App ─────────────────────────────────────────────────────────────────────

app = FastAPI(title="CricLive v7", version="7.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router)
app.include_router(match_router)
app.include_router(ws_router)


# ─── Pydantic Request Bodies ─────────────────────────────────────────────────

class TeamCreate(BaseModel):
    name:     str
    flag:     Optional[str] = "🏏"
    logo_url: Optional[str] = None

class PlayerCreate(BaseModel):
    name:   str
    role:   Optional[PlayerRole] = PlayerRole.batsman
    jersey: Optional[int] = None

class EventCreate(BaseModel):
    name:   str
    format: Optional[EventFormat] = EventFormat.t20
    overs:  Optional[int] = 20

class InviteRequest(BaseModel):
    team_id: str

class InviteRespond(BaseModel):
    status: str   # "accepted" | "declined"


# ─── Teams ───────────────────────────────────────────────────────────────────

@app.post("/api/teams", status_code=201)
async def create_team(
    body: TeamCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    team = Team(name=body.name, flag=body.flag, logo_url=body.logo_url, owner_id=current_user.id)
    db.add(team)
    await db.commit()
    await db.refresh(team)
    return {"id": team.id, "name": team.name, "flag": team.flag, "owner_id": team.owner_id}


@app.get("/api/teams")
async def list_teams(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Team))
    teams = result.scalars().all()
    return [{"id": t.id, "name": t.name, "flag": t.flag, "logo_url": t.logo_url} for t in teams]


@app.get("/api/teams/{team_id}")
async def get_team(team_id: str, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Team).where(Team.id == team_id))
    team = result.scalar_one_or_none()
    if not team:
        raise HTTPException(404, "Team not found")
    return {"id": team.id, "name": team.name, "flag": team.flag, "logo_url": team.logo_url, "owner_id": team.owner_id}


# ─── Players ─────────────────────────────────────────────────────────────────

@app.post("/api/teams/{team_id}/players", status_code=201)
async def add_player(
    team_id: str,
    body: PlayerCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(Team).where(Team.id == team_id))
    team = result.scalar_one_or_none()
    if not team:
        raise HTTPException(404, "Team not found")
    if team.owner_id != current_user.id:
        raise HTTPException(403, "Only the captain can add players")

    player = Player(team_id=team_id, name=body.name, role=body.role, jersey=body.jersey)
    db.add(player)
    await db.commit()
    await db.refresh(player)
    return {"id": player.id, "name": player.name, "role": player.role, "jersey": player.jersey}


@app.get("/api/teams/{team_id}/players")
async def list_players(team_id: str, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Player).where(Player.team_id == team_id))
    players = result.scalars().all()
    return [{"id": p.id, "name": p.name, "role": p.role, "jersey": p.jersey} for p in players]


# ─── Events ──────────────────────────────────────────────────────────────────

@app.post("/api/events", status_code=201)
async def create_event(
    body: EventCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    event = Event(name=body.name, format=body.format, overs=body.overs, owner_id=current_user.id)
    db.add(event)
    await db.commit()
    await db.refresh(event)
    return {"id": event.id, "name": event.name, "format": event.format, "owner_id": event.owner_id}


@app.get("/api/events")
async def list_events(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Event).where(Event.is_active == True))
    events = result.scalars().all()
    return [{"id": e.id, "name": e.name, "format": e.format, "overs": e.overs} for e in events]


@app.get("/api/events/{event_id}")
async def get_event(event_id: str, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Event).where(Event.id == event_id))
    event = result.scalar_one_or_none()
    if not event:
        raise HTTPException(404, "Event not found")
    return {"id": event.id, "name": event.name, "format": event.format, "overs": event.overs, "owner_id": event.owner_id}


@app.get("/api/events/{event_id}/teams")
async def event_teams(event_id: str, db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(EventTeam, Team)
        .join(Team, EventTeam.team_id == Team.id)
        .where(EventTeam.event_id == event_id)
    )
    rows = result.all()
    return [
        {
            "team_id": row.Team.id,
            "name":    row.Team.name,
            "flag":    row.Team.flag,
            "status":  row.EventTeam.status,
        }
        for row in rows
    ]


@app.post("/api/events/{event_id}/invite")
async def invite_team(
    event_id: str,
    body: InviteRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Organizer invites a team to an event."""
    ev_result = await db.execute(select(Event).where(Event.id == event_id))
    event = ev_result.scalar_one_or_none()
    if not event:
        raise HTTPException(404, "Event not found")
    if event.owner_id != current_user.id:
        raise HTTPException(403, "Only the organizer can invite teams")

    # Check not already invited
    existing = await db.execute(
        select(EventTeam).where(
            EventTeam.event_id == event_id,
            EventTeam.team_id  == body.team_id,
        )
    )
    if existing.scalar_one_or_none():
        raise HTTPException(409, "Team already invited")

    et = EventTeam(event_id=event_id, team_id=body.team_id, status=InviteStatus.pending)
    db.add(et)
    await db.commit()
    return {"invited": True, "team_id": body.team_id}


@app.post("/api/events/{event_id}/respond-invite")
async def respond_invite(
    event_id: str,
    body: InviteRespond,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Captain accepts or declines an invitation to an event."""
    # Find team owned by current_user that is invited to this event
    result = await db.execute(
        select(EventTeam, Team)
        .join(Team, EventTeam.team_id == Team.id)
        .where(
            EventTeam.event_id == event_id,
            Team.owner_id      == current_user.id,
        )
    )
    row = result.one_or_none()
    if not row:
        raise HTTPException(404, "No invitation found for your team in this event")

    et = row.EventTeam
    if body.status == "accepted":
        et.status = InviteStatus.accepted
    elif body.status == "declined":
        et.status = InviteStatus.declined
    else:
        raise HTTPException(400, "status must be 'accepted' or 'declined'")

    await db.commit()
    return {"status": et.status}


@app.get("/api/events/{event_id}/matches")
async def event_matches(event_id: str, db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(Match, Team, Team)
        .join(Team, Match.team1_id == Team.id, isouter=True)
        .where(Match.event_id == event_id)
        .order_by(Match.scheduled_at)
    )
    matches = await db.execute(select(Match).where(Match.event_id == event_id))
    return [
        {
            "id":           m.id,
            "team1_id":     m.team1_id,
            "team2_id":     m.team2_id,
            "status":       m.status,
            "scheduled_at": m.scheduled_at.isoformat() if m.scheduled_at else None,
        }
        for m in matches.scalars().all()
    ]


@app.get("/api/events/{event_id}/standings")
async def event_standings(event_id: str, db: AsyncSession = Depends(get_db)):
    """
    Return pre-computed standings from DB.
    Frontend calls this — no math in JS.
    """
    result = await db.execute(
        select(EventStanding, Team)
        .join(Team, EventStanding.team_id == Team.id)
        .where(EventStanding.event_id == event_id)
        .order_by(EventStanding.points.desc(), EventStanding.nrr.desc())
    )
    rows = result.all()
    if not rows:
        # Trigger calculation if no cache yet
        standings = await calculate_event_standings(event_id, db)
        return standings

    return [
        {
            "pos":     i + 1,
            "team_id": row.Team.id,
            "name":    row.Team.name,
            "flag":    row.Team.flag,
            "played":  row.EventStanding.played,
            "won":     row.EventStanding.won,
            "lost":    row.EventStanding.lost,
            "tied":    row.EventStanding.tied,
            "points":  row.EventStanding.points,
            "nrr":     row.EventStanding.nrr,
        }
        for i, row in enumerate(rows)
    ]


# ─── Chat REST (pagination) ───────────────────────────────────────────────────

@app.get("/api/chat/{room_id}")
async def get_chat_history(
    room_id:  str,
    limit:    int = Query(default=50, le=200),
    offset:   int = Query(default=0),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(ChatMessage, User)
        .join(User, ChatMessage.user_id == User.id)
        .where(ChatMessage.room_id == room_id)
        .order_by(ChatMessage.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    rows = result.all()
    return [
        {
            "id":           row.ChatMessage.id,
            "user_id":      row.User.id,
            "display_name": row.User.display_name,
            "avatar":       row.User.avatar,
            "text":         row.ChatMessage.text,
            "is_official":  row.ChatMessage.is_official,
            "created_at":   row.ChatMessage.created_at.isoformat(),
        }
        for row in reversed(rows)
    ]


# ─── Static files (serve HTML frontend) ──────────────────────────────────────

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
if os.path.isdir(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/")
    async def serve_index():
        return FileResponse(os.path.join(STATIC_DIR, "index.html"))

    @app.get("/dashboard")
    async def serve_dashboard():
        return FileResponse(os.path.join(STATIC_DIR, "dashboard.html"))

    @app.get("/admin")
    async def serve_admin():
        return FileResponse(os.path.join(STATIC_DIR, "admin.html"))
