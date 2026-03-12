"""
CricLive v7 — SQLAlchemy Models
UUIDs as primary keys, Foreign Keys, ABAC via owner_id / scorer_id.
"""
import uuid
from datetime import datetime
from sqlalchemy import (
    Column, String, Boolean, Integer, Float,
    ForeignKey, DateTime, Text, Enum as SAEnum
)
from sqlalchemy.orm import relationship
import enum
from database import Base


def new_uuid() -> str:
    return str(uuid.uuid4())


# ─── Enums ───────────────────────────────────────────────────────────────────

class PlayerRole(str, enum.Enum):
    batsman  = "batsman"
    bowler   = "bowler"
    allrounder = "allrounder"
    wicketkeeper = "wicketkeeper"

class MatchStatus(str, enum.Enum):
    scheduled  = "scheduled"
    live       = "live"
    completed  = "completed"
    abandoned  = "abandoned"

class EventFormat(str, enum.Enum):
    t20   = "T20"
    odi   = "ODI"
    test  = "Test"
    t10   = "T10"
    custom = "Custom"

class InviteStatus(str, enum.Enum):
    pending  = "pending"
    accepted = "accepted"
    declined = "declined"


# ─── User ────────────────────────────────────────────────────────────────────

class User(Base):
    __tablename__ = "users"

    id            = Column(String(36), primary_key=True, default=new_uuid)
    username      = Column(String(64), unique=True, nullable=False, index=True)
    display_name  = Column(String(128), nullable=True)
    password_hash = Column(String(256), nullable=False)
    avatar        = Column(String(8), default="🏏")
    created_at    = Column(DateTime, default=datetime.utcnow)

    # Relationships (back-populated)
    owned_teams   = relationship("Team",  back_populates="owner",     foreign_keys="Team.owner_id")
    owned_events  = relationship("Event", back_populates="owner",     foreign_keys="Event.owner_id")
    scored_matches = relationship("Match", back_populates="scorer",   foreign_keys="Match.scorer_id")
    chat_messages = relationship("ChatMessage", back_populates="user")


# ─── Team ────────────────────────────────────────────────────────────────────

class Team(Base):
    __tablename__ = "teams"

    id       = Column(String(36), primary_key=True, default=new_uuid)
    name     = Column(String(128), nullable=False, index=True)
    logo_url = Column(String(512), nullable=True)
    flag     = Column(String(8),   default="🏏")
    owner_id = Column(String(36),  ForeignKey("users.id"), nullable=False)

    owner   = relationship("User",   back_populates="owned_teams", foreign_keys=[owner_id])
    players = relationship("Player", back_populates="team", cascade="all, delete-orphan")
    event_teams = relationship("EventTeam", back_populates="team")


# ─── Player ──────────────────────────────────────────────────────────────────

class Player(Base):
    __tablename__ = "players"

    id      = Column(String(36), primary_key=True, default=new_uuid)
    team_id = Column(String(36), ForeignKey("teams.id"), nullable=False)
    name    = Column(String(128), nullable=False)
    jersey  = Column(Integer,  nullable=True)
    role    = Column(SAEnum(PlayerRole), default=PlayerRole.batsman)

    team = relationship("Team", back_populates="players")


# ─── Event ───────────────────────────────────────────────────────────────────

class Event(Base):
    __tablename__ = "events"

    id         = Column(String(36), primary_key=True, default=new_uuid)
    name       = Column(String(256), nullable=False)
    format     = Column(SAEnum(EventFormat), default=EventFormat.t20)
    overs      = Column(Integer, default=20)
    owner_id   = Column(String(36), ForeignKey("users.id"), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    is_active  = Column(Boolean, default=True)

    owner       = relationship("User",  back_populates="owned_events", foreign_keys=[owner_id])
    event_teams = relationship("EventTeam", back_populates="event", cascade="all, delete-orphan")
    matches     = relationship("Match", back_populates="event",   cascade="all, delete-orphan")
    standings   = relationship("EventStanding", back_populates="event", cascade="all, delete-orphan")


# ─── EventTeam (association) ──────────────────────────────────────────────────

class EventTeam(Base):
    """Many-to-many association between Event and Team via IDs (never by name)."""
    __tablename__ = "event_teams"

    id         = Column(String(36), primary_key=True, default=new_uuid)
    event_id   = Column(String(36), ForeignKey("events.id"), nullable=False)
    team_id    = Column(String(36), ForeignKey("teams.id"),  nullable=False)
    status     = Column(SAEnum(InviteStatus), default=InviteStatus.pending)
    invited_at = Column(DateTime, default=datetime.utcnow)

    event = relationship("Event", back_populates="event_teams")
    team  = relationship("Team",  back_populates="event_teams")


# ─── Match ───────────────────────────────────────────────────────────────────

class Match(Base):
    __tablename__ = "matches"

    id           = Column(String(36), primary_key=True, default=new_uuid)
    event_id     = Column(String(36), ForeignKey("events.id"), nullable=False)
    team1_id     = Column(String(36), ForeignKey("teams.id"),  nullable=False)
    team2_id     = Column(String(36), ForeignKey("teams.id"),  nullable=False)
    scorer_id    = Column(String(36), ForeignKey("users.id"),  nullable=True)
    status       = Column(SAEnum(MatchStatus), default=MatchStatus.scheduled)
    scheduled_at = Column(DateTime, nullable=True)
    started_at   = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    toss_winner  = Column(String(36), ForeignKey("teams.id"), nullable=True)
    toss_decision = Column(String(16), nullable=True)  # "bat" | "field"
    result_summary = Column(Text, nullable=True)
    overs          = Column(Integer, default=20)

    event  = relationship("Event",  back_populates="matches")
    team1  = relationship("Team",   foreign_keys=[team1_id])
    team2  = relationship("Team",   foreign_keys=[team2_id])
    scorer = relationship("User",   back_populates="scored_matches", foreign_keys=[scorer_id])
    toss_winning_team = relationship("Team", foreign_keys=[toss_winner])
    event_log = relationship("MatchEventLog", back_populates="match", cascade="all, delete-orphan",
                             order_by="MatchEventLog.sequence")
    rosters   = relationship("MatchRoster",   back_populates="match", cascade="all, delete-orphan")


# ─── MatchRoster (locked squad) ──────────────────────────────────────────────

class MatchRoster(Base):
    """The 11 locked players per team per match."""
    __tablename__ = "match_rosters"

    id        = Column(String(36), primary_key=True, default=new_uuid)
    match_id  = Column(String(36), ForeignKey("matches.id"), nullable=False)
    team_id   = Column(String(36), ForeignKey("teams.id"),   nullable=False)
    player_id = Column(String(36), ForeignKey("players.id"), nullable=False)
    is_playing_xi = Column(Boolean, default=True)

    match  = relationship("Match",  back_populates="rosters")
    player = relationship("Player")


# ─── MatchEventLog (Event Sourcing) ──────────────────────────────────────────

class MatchEventLog(Base):
    """
    Immutable event log. Each row = one action (SCORE_BALL, WICKET, WIDE, etc.)
    The current match state is always reconstructed from this log — never stored separately.
    """
    __tablename__ = "match_event_logs"

    id         = Column(String(36), primary_key=True, default=new_uuid)
    match_id   = Column(String(36), ForeignKey("matches.id"), nullable=False, index=True)
    sequence   = Column(Integer,    nullable=False)           # auto-incremented per match
    action     = Column(String(32), nullable=False)           # SCORE_BALL | WICKET | WIDE | NO_BALL | BYE | UNDO | etc.
    runs       = Column(Integer,    default=0)
    extras     = Column(Integer,    default=0)
    extra_type = Column(String(16), nullable=True)            # "wide" | "no_ball" | "bye" | "leg_bye"
    is_wicket  = Column(Boolean,    default=False)
    wicket_type = Column(String(32), nullable=True)           # "caught" | "bowled" | "run_out" | etc.
    batter_id  = Column(String(36), ForeignKey("players.id"), nullable=True)
    non_striker_id = Column(String(36), ForeignKey("players.id"), nullable=True)
    bowler_id  = Column(String(36), ForeignKey("players.id"), nullable=True)
    innings    = Column(Integer,    default=1)
    timestamp  = Column(DateTime,   default=datetime.utcnow)

    match      = relationship("Match",  back_populates="event_log")
    batter     = relationship("Player", foreign_keys=[batter_id])
    non_striker = relationship("Player", foreign_keys=[non_striker_id])
    bowler     = relationship("Player", foreign_keys=[bowler_id])


# ─── EventStanding (cache, recomputed on match completion) ───────────────────

class EventStanding(Base):
    __tablename__ = "event_standings"

    id         = Column(String(36), primary_key=True, default=new_uuid)
    event_id   = Column(String(36), ForeignKey("events.id"), nullable=False)
    team_id    = Column(String(36), ForeignKey("teams.id"),  nullable=False)
    played     = Column(Integer, default=0)
    won        = Column(Integer, default=0)
    lost       = Column(Integer, default=0)
    tied       = Column(Integer, default=0)
    no_result  = Column(Integer, default=0)
    points     = Column(Integer, default=0)
    runs_for   = Column(Integer, default=0)
    balls_faced = Column(Integer, default=0)
    runs_against = Column(Integer, default=0)
    balls_bowled = Column(Integer, default=0)
    nrr        = Column(Float,   default=0.0)
    updated_at = Column(DateTime, default=datetime.utcnow)

    event = relationship("Event", back_populates="standings")
    team  = relationship("Team")


# ─── ChatMessage ─────────────────────────────────────────────────────────────

class ChatMessage(Base):
    __tablename__ = "chat_messages"

    id       = Column(String(36), primary_key=True, default=new_uuid)
    room_id  = Column(String(128), nullable=False, index=True)  # "chat_{event_id}_public" etc.
    user_id  = Column(String(36),  ForeignKey("users.id"), nullable=False)
    text     = Column(Text, nullable=False)
    is_official = Column(Boolean, default=False)
    created_at  = Column(DateTime, default=datetime.utcnow)

    user = relationship("User", back_populates="chat_messages")


# ─── MatchNotification ────────────────────────────────────────────────────────

class MatchNotification(Base):
    __tablename__ = "match_notifications"

    id         = Column(String(36), primary_key=True, default=new_uuid)
    user_id    = Column(String(36), ForeignKey("users.id"), nullable=False)
    match_id   = Column(String(36), ForeignKey("matches.id"), nullable=True)
    text       = Column(Text, nullable=False)
    is_read    = Column(Boolean, default=False)
    created_at = Column(DateTime, default=datetime.utcnow)
