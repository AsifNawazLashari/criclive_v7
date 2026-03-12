"""
CricLive v7 — Match Engine (Event Sourcing)
Actions are appended to MatchEventLog; state is always recomputed from the log.
Undo = delete last row + recompute. Zero memory leak.
"""
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select, func, delete
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models import (
    Match, MatchEventLog, MatchRoster, Player,
    EventStanding, Event, EventTeam, MatchStatus, InviteStatus
)
from auth import (
    get_current_user, require_match_scorer,
    require_match_scorer_or_organizer, require_team_captain
)
from models import User

router = APIRouter(prefix="/api/matches", tags=["matches"])


# ─── Pydantic schemas ─────────────────────────────────────────────────────────

class BallAction(BaseModel):
    action:        str         # SCORE_BALL | WIDE | NO_BALL | BYE | LEG_BYE | WICKET | UNDO
    runs:          int  = 0
    extras:        int  = 0
    extra_type:    Optional[str] = None
    is_wicket:     bool = False
    wicket_type:   Optional[str] = None
    batter_id:     Optional[str] = None
    non_striker_id: Optional[str] = None
    bowler_id:     Optional[str] = None
    innings:       int  = 1

class LockRosterRequest(BaseModel):
    team_id:    str
    player_ids: list[str]   # exactly 11

class MatchCreateRequest(BaseModel):
    event_id:     str
    team1_id:     str
    team2_id:     str
    scorer_id:    Optional[str] = None
    scheduled_at: Optional[str] = None
    overs:        int = 20


# ─── Score reconstruction ────────────────────────────────────────────────────

def _reconstruct_score(logs: list[MatchEventLog]) -> dict:
    """
    Pure function: rebuilds score from event log rows.
    Returns a lightweight delta dict suitable for WebSocket broadcast.
    """
    innings = {1: _blank_innings(), 2: _blank_innings()}
    current_innings = 1

    for log in logs:
        if log.action == "UNDO":
            continue  # handled by deletion; should never appear post-delete
        inn = innings[log.innings]

        legal_ball = log.action in ("SCORE_BALL", "WICKET")

        if legal_ball:
            inn["balls"] += 1
        inn["runs"] += log.runs + log.extras

        if log.is_wicket:
            inn["wickets"] += 1

        if log.batter_id:
            b = inn["batters"].setdefault(log.batter_id, {"runs": 0, "balls": 0, "fours": 0, "sixes": 0})
            b["runs"]  += log.runs
            if legal_ball:
                b["balls"] += 1
            if log.runs == 4:
                b["fours"] += 1
            if log.runs == 6:
                b["sixes"] += 1

        if log.bowler_id:
            bw = inn["bowlers"].setdefault(log.bowler_id, {"runs": 0, "balls": 0, "wickets": 0})
            bw["runs"] += log.runs + log.extras
            if legal_ball:
                bw["balls"] += 1
            if log.is_wicket:
                bw["wickets"] += 1

    # Compute overs string
    for k, inn in innings.items():
        balls = inn["balls"]
        inn["overs_str"] = f"{balls // 6}.{balls % 6}"

    return {"innings": innings, "current_innings": current_innings}


def _blank_innings() -> dict:
    return {
        "runs": 0, "wickets": 0, "balls": 0,
        "overs_str": "0.0",
        "batters": {}, "bowlers": {},
    }


# ─── NRR / Standings ─────────────────────────────────────────────────────────

async def calculate_event_standings(event_id: str, db: AsyncSession) -> list[dict]:
    """
    Recalculate standings for an event using ICC NRR formula.
    NRR = (Total runs scored / Total overs faced) - (Total runs conceded / Total overs bowled)
    Called automatically when a match status changes to 'completed'.
    """
    # Fetch all completed matches in the event
    matches_result = await db.execute(
        select(Match).where(
            Match.event_id == event_id,
            Match.status == MatchStatus.completed,
        )
    )
    matches = matches_result.scalars().all()

    # Aggregate per team
    stats: dict[str, dict] = {}

    def team_entry() -> dict:
        return {
            "played": 0, "won": 0, "lost": 0,
            "tied": 0, "no_result": 0, "points": 0,
            "runs_for": 0, "balls_faced": 0,
            "runs_against": 0, "balls_bowled": 0,
        }

    for match in matches:
        # Get all log entries for this match
        log_result = await db.execute(
            select(MatchEventLog)
            .where(MatchEventLog.match_id == match.id)
            .order_by(MatchEventLog.sequence)
        )
        logs = log_result.scalars().all()
        score = _reconstruct_score(logs)

        inn1 = score["innings"][1]
        inn2 = score["innings"][2]

        t1_id = match.team1_id
        t2_id = match.team2_id

        for tid in [t1_id, t2_id]:
            if tid not in stats:
                stats[tid] = team_entry()

        t1 = stats[t1_id]
        t2 = stats[t2_id]

        t1["played"] += 1
        t2["played"] += 1

        # Team1 batted first (innings 1), Team2 batted second (innings 2)
        t1_runs  = inn1["runs"];  t1_balls  = inn1["balls"]
        t2_runs  = inn2["runs"];  t2_balls  = inn2["balls"]

        max_balls = match.overs * 6

        # NRR contribution
        t1["runs_for"]     += t1_runs;   t1["balls_faced"]  += (t1_balls if t1_balls > 0 else max_balls)
        t1["runs_against"] += t2_runs;   t1["balls_bowled"] += (t2_balls if t2_balls > 0 else max_balls)
        t2["runs_for"]     += t2_runs;   t2["balls_faced"]  += (t2_balls if t2_balls > 0 else max_balls)
        t2["runs_against"] += t1_runs;   t2["balls_bowled"] += (t1_balls if t1_balls > 0 else max_balls)

        # Result
        if t1_runs > t2_runs:
            t1["won"] += 1; t1["points"] += 2
            t2["lost"] += 1
        elif t2_runs > t1_runs:
            t2["won"] += 1; t2["points"] += 2
            t1["lost"] += 1
        else:
            t1["tied"] += 1; t1["points"] += 1
            t2["tied"] += 1; t2["points"] += 1

    # Compute NRR and upsert EventStanding rows
    result_rows = []
    for team_id, s in stats.items():
        overs_for    = s["balls_faced"]  / 6 or 1
        overs_against = s["balls_bowled"] / 6 or 1
        nrr = round((s["runs_for"] / overs_for) - (s["runs_against"] / overs_against), 4)

        # Upsert
        existing = await db.execute(
            select(EventStanding).where(
                EventStanding.event_id == event_id,
                EventStanding.team_id  == team_id,
            )
        )
        row = existing.scalar_one_or_none()
        if not row:
            row = EventStanding(event_id=event_id, team_id=team_id)
            db.add(row)

        row.played      = s["played"]
        row.won         = s["won"]
        row.lost        = s["lost"]
        row.tied        = s["tied"]
        row.no_result   = s["no_result"]
        row.points      = s["points"]
        row.runs_for    = s["runs_for"]
        row.balls_faced = s["balls_faced"]
        row.runs_against = s["runs_against"]
        row.balls_bowled = s["balls_bowled"]
        row.nrr         = nrr
        row.updated_at  = datetime.utcnow()
        result_rows.append({"team_id": team_id, "nrr": nrr, **s})

    await db.commit()

    # Return sorted standings (points desc, NRR desc)
    result_rows.sort(key=lambda x: (-x["points"], -x["nrr"]))
    return result_rows


# ─── API Routes ───────────────────────────────────────────────────────────────

@router.post("", status_code=201)
async def create_match(
    body: MatchCreateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Create a new match. Only the event organizer can do this."""
    ev_result = await db.execute(select(Event).where(Event.id == body.event_id))
    event = ev_result.scalar_one_or_none()
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")
    if event.owner_id != current_user.id:
        raise HTTPException(status_code=403, detail="Only event organizer can create matches")

    scheduled = None
    if body.scheduled_at:
        try:
            scheduled = datetime.fromisoformat(body.scheduled_at)
        except ValueError:
            pass

    match = Match(
        event_id     = body.event_id,
        team1_id     = body.team1_id,
        team2_id     = body.team2_id,
        scorer_id    = body.scorer_id,
        scheduled_at = scheduled,
        overs        = body.overs,
    )
    db.add(match)
    await db.commit()
    await db.refresh(match)
    return {"id": match.id, "status": match.status}


@router.post("/{match_id}/lock-roster")
async def lock_roster(
    match_id: str,
    body: LockRosterRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Captain locks exactly 11 players for a team in a match."""
    if len(body.player_ids) != 11:
        raise HTTPException(status_code=400, detail="Exactly 11 players must be selected")

    # Verify captain owns this team
    from models import Team
    team_result = await db.execute(select(Team).where(Team.id == body.team_id))
    team = team_result.scalar_one_or_none()
    if not team:
        raise HTTPException(status_code=404, detail="Team not found")
    if team.owner_id != current_user.id:
        raise HTTPException(status_code=403, detail="Only the team captain can lock the roster")

    # Validate all player_ids belong to this team
    players_result = await db.execute(
        select(Player).where(
            Player.id.in_(body.player_ids),
            Player.team_id == body.team_id,
        )
    )
    valid_players = players_result.scalars().all()
    if len(valid_players) != 11:
        raise HTTPException(status_code=400, detail="Some player IDs are invalid or not in this team")

    # Remove previous roster entries for this match+team
    await db.execute(
        delete(MatchRoster).where(
            MatchRoster.match_id == match_id,
            MatchRoster.team_id  == body.team_id,
        )
    )

    for pid in body.player_ids:
        db.add(MatchRoster(match_id=match_id, team_id=body.team_id, player_id=pid))

    await db.commit()
    return {"locked": True, "player_count": 11}


@router.get("/{match_id}/roster/{team_id}")
async def get_roster(
    match_id: str,
    team_id:  str,
    db: AsyncSession = Depends(get_db),
):
    """Return the locked 11 players for a team in a match (for scorer dropdown)."""
    result = await db.execute(
        select(MatchRoster, Player)
        .join(Player, MatchRoster.player_id == Player.id)
        .where(
            MatchRoster.match_id == match_id,
            MatchRoster.team_id  == team_id,
        )
    )
    rows = result.all()
    if not rows:
        raise HTTPException(status_code=404, detail="Roster not locked yet")
    return [
        {"id": p.id, "name": p.name, "role": p.role, "jersey": p.jersey}
        for _, p in rows
    ]


@router.post("/{match_id}/action")
async def post_ball_action(
    match_id: str,
    body: BallAction,
    db: AsyncSession = Depends(get_db),
    match: Match = Depends(require_match_scorer),
):
    """
    Score a ball event (SCORE_BALL, WICKET, WIDE, etc.) or UNDO last action.
    This is the ONLY place match state is written — via event log, not in-memory.
    """
    if body.action == "UNDO":
        return await _undo_last_action(match_id, db)

    # Get current max sequence for this match
    seq_result = await db.execute(
        select(func.max(MatchEventLog.sequence)).where(MatchEventLog.match_id == match_id)
    )
    max_seq = seq_result.scalar() or 0
    next_seq = max_seq + 1

    log_entry = MatchEventLog(
        match_id        = match_id,
        sequence        = next_seq,
        action          = body.action,
        runs            = body.runs,
        extras          = body.extras,
        extra_type      = body.extra_type,
        is_wicket       = body.is_wicket,
        wicket_type     = body.wicket_type,
        batter_id       = body.batter_id,
        non_striker_id  = body.non_striker_id,
        bowler_id       = body.bowler_id,
        innings         = body.innings,
    )
    db.add(log_entry)
    await db.commit()

    # Reconstruct delta
    all_logs_result = await db.execute(
        select(MatchEventLog)
        .where(MatchEventLog.match_id == match_id)
        .order_by(MatchEventLog.sequence)
    )
    all_logs = all_logs_result.scalars().all()
    delta = _reconstruct_score(all_logs)
    delta["match_id"] = match_id
    delta["last_action"] = {"action": body.action, "runs": body.runs, "is_wicket": body.is_wicket}

    return delta


async def _undo_last_action(match_id: str, db: AsyncSession) -> dict:
    """Delete the last log entry and return recomputed score."""
    seq_result = await db.execute(
        select(func.max(MatchEventLog.sequence)).where(MatchEventLog.match_id == match_id)
    )
    max_seq = seq_result.scalar()
    if max_seq is None:
        raise HTTPException(status_code=400, detail="No actions to undo")

    await db.execute(
        delete(MatchEventLog).where(
            MatchEventLog.match_id == match_id,
            MatchEventLog.sequence == max_seq,
        )
    )
    await db.commit()

    remaining_result = await db.execute(
        select(MatchEventLog)
        .where(MatchEventLog.match_id == match_id)
        .order_by(MatchEventLog.sequence)
    )
    remaining = remaining_result.scalars().all()
    delta = _reconstruct_score(remaining)
    delta["match_id"] = match_id
    delta["last_action"] = {"action": "UNDO"}
    return delta


@router.post("/{match_id}/complete")
async def complete_match(
    match_id: str,
    db: AsyncSession = Depends(get_db),
    match: Match = Depends(require_match_scorer_or_organizer),
):
    """Mark match as completed and trigger standing recalculation."""
    match.status = MatchStatus.completed
    match.completed_at = datetime.utcnow()
    await db.commit()

    standings = await calculate_event_standings(match.event_id, db)
    return {"status": "completed", "standings_updated": True, "standings": standings}


@router.get("/{match_id}/score")
async def get_score(match_id: str, db: AsyncSession = Depends(get_db)):
    """Return current reconstructed score (for viewer polling)."""
    logs_result = await db.execute(
        select(MatchEventLog)
        .where(MatchEventLog.match_id == match_id)
        .order_by(MatchEventLog.sequence)
    )
    logs = logs_result.scalars().all()
    delta = _reconstruct_score(logs)
    delta["match_id"] = match_id
    return delta


@router.get("/{match_id}/player-stats")
async def get_player_stats(match_id: str, db: AsyncSession = Depends(get_db)):
    """Aggregate batter/bowler stats for a specific match from event log."""
    logs_result = await db.execute(
        select(MatchEventLog)
        .where(MatchEventLog.match_id == match_id)
        .order_by(MatchEventLog.sequence)
    )
    logs = logs_result.scalars().all()
    score = _reconstruct_score(logs)

    # Enrich player IDs with names
    all_ids = set()
    for inn in score["innings"].values():
        all_ids.update(inn["batters"].keys())
        all_ids.update(inn["bowlers"].keys())

    names: dict[str, str] = {}
    if all_ids:
        p_result = await db.execute(select(Player).where(Player.id.in_(all_ids)))
        for p in p_result.scalars().all():
            names[p.id] = p.name

    for inn in score["innings"].values():
        for pid, stats in inn["batters"].items():
            stats["name"] = names.get(pid, pid)
        for pid, stats in inn["bowlers"].items():
            stats["name"] = names.get(pid, pid)

    return score
