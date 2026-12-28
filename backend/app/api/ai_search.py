from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import threading
import time
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.config import settings
from app.core.database import get_db
from app.db.models import SearchMessage, SearchSession, User
from app.schemas.ai_search import (
    AISearchQueryRequest,
    AISearchQueryResponse,
    ParsedSearchFilters,
    PropertyMatchCard,
    SearchHistoryItemResponse,
    SearchMessageResponse,
    SearchSessionCreate,
    SearchSessionDetailResponse,
    VisitQuestionsBlock,
)
from app.services.ai_search import (
    derive_session_title,
    format_history_metadata,
    format_message_time,
    generate_assistant_response,
    parse_query_to_filters,
    search_and_score_properties,
)
from app.services.visit_questions import handle_visit_questions_turn

router = APIRouter()

_RATE_LIMIT_WINDOW_SECONDS = 60.0
_rate_limit_lock = threading.Lock()
_rate_limit_buckets: dict[str, deque[float]] = {}


def _enforce_search_rate_limit(user_id: UUID) -> None:
    """Thread-safe per-user sliding-window rate limit protecting LLM/embedding endpoints."""
    limit = max(1, int(settings.AI_SEARCH_RATE_LIMIT_PER_MINUTE))
    now = time.monotonic()
    cutoff = now - _RATE_LIMIT_WINDOW_SECONDS
    key = str(user_id)
    with _rate_limit_lock:
        bucket = _rate_limit_buckets.get(key)
        if bucket is None:
            bucket = deque()
            _rate_limit_buckets[key] = bucket
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            retry_after = max(1, int(_RATE_LIMIT_WINDOW_SECONDS - (now - bucket[0])) + 1)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Rate limit exceeded. Maximum {limit} AI search requests per minute.",
                headers={"Retry-After": str(retry_after)},
            )
        bucket.append(now)


def _serialize_session_item(session: SearchSession) -> SearchHistoryItemResponse:
    category, rel_time = format_history_metadata(session.updated_at)
    return SearchHistoryItemResponse(
        id=session.id,
        title=session.title,
        preview_prompt=session.preview_prompt,
        category=category,  # type: ignore[arg-type]
        timestamp=rel_time,
        created_at=session.created_at,
        updated_at=session.updated_at,
    )


def _serialize_message(msg: SearchMessage) -> SearchMessageResponse:
    parsed = None
    if msg.parsed_filters:
        try:
            parsed = ParsedSearchFilters.model_validate(msg.parsed_filters)
        except Exception:  # noqa: BLE001
            parsed = None

    cards: list[PropertyMatchCard] = []
    if msg.matched_properties:
        for item in msg.matched_properties:
            try:
                cards.append(PropertyMatchCard.model_validate(item))
            except Exception:  # noqa: BLE001
                continue
        cards.sort(key=lambda c: (-c.matchScore, c.monthly_rent))

    visit_questions: Optional[VisitQuestionsBlock] = None
    raw_vq = getattr(msg, "visit_questions", None)
    if raw_vq:
        try:
            visit_questions = VisitQuestionsBlock.model_validate(raw_vq)
        except Exception:  # noqa: BLE001
            visit_questions = None

    return SearchMessageResponse(
        id=msg.id,
        role=msg.role,  # type: ignore[arg-type]
        content=msg.content,
        timestamp=format_message_time(msg.created_at),
        created_at=msg.created_at,
        parsed_filters=parsed,
        properties=cards,
        visit_questions=visit_questions,
    )


def _extract_session_property_ids(db: Session, session_id: UUID) -> list[UUID]:
    messages = (
        db.execute(
            select(SearchMessage)
            .where(SearchMessage.session_id == session_id, SearchMessage.role == "assistant")
            .order_by(SearchMessage.created_at.desc())
            .limit(10)
        )
        .scalars()
        .all()
    )
    seen: list[UUID] = []
    for msg in messages:
        if msg.visit_questions and isinstance(msg.visit_questions, dict):
            pid_str = msg.visit_questions.get("property_id")
            if pid_str:
                try:
                    pid = UUID(str(pid_str))
                    if pid not in seen:
                        seen.append(pid)
                except ValueError:
                    pass
        if msg.matched_properties:
            for card in msg.matched_properties:
                pid_str = card.get("id") if isinstance(card, dict) else None
                if pid_str:
                    try:
                        pid = UUID(str(pid_str))
                        if pid not in seen:
                            seen.append(pid)
                    except ValueError:
                        pass
    return seen


def _get_owned_session(db: Session, session_id: UUID, user_id: UUID) -> SearchSession:
    session = db.execute(
        select(SearchSession).where(SearchSession.id == session_id)
    ).scalar_one_or_none()
    if not session:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Search session not found")
    if session.user_id != user_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized to access this search session")
    return session


@router.post("/query", response_model=AISearchQueryResponse)
def run_ai_search(
    payload: AISearchQueryRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Parse a natural-language search query, match & score DB properties, and persist the chat turn."""
    _enforce_search_rate_limit(current_user.id)

    previous_filters: Optional[ParsedSearchFilters] = None
    session_property_ids: list[UUID] = []
    existing_session: Optional[SearchSession] = None
    if payload.session_id is not None:
        existing_session = _get_owned_session(db, payload.session_id, current_user.id)
        session_property_ids = _extract_session_property_ids(db, existing_session.id)
        recent_assistants = (
            db.execute(
                select(SearchMessage)
                .where(SearchMessage.session_id == existing_session.id, SearchMessage.role == "assistant")
                .order_by(SearchMessage.created_at.desc())
                .limit(10)
            )
            .scalars()
            .all()
        )
        for msg in recent_assistants:
            if not msg.parsed_filters:
                continue
            try:
                candidate_filters = ParsedSearchFilters.model_validate(msg.parsed_filters)
            except Exception:  # noqa: BLE001
                continue
            if candidate_filters.intent != "visit_questions":
                previous_filters = candidate_filters
                break

    # Perform all external LLM/embedding/geocoding calls before opening a DB write transaction
    filters = parse_query_to_filters(payload.query, previous_filters=previous_filters)
    if payload.property_id is not None or filters.intent == "visit_questions":
        filters.intent = "visit_questions"
        assistant_text, visit_questions_block = handle_visit_questions_turn(
            db=db,
            user_id=current_user.id,
            query=payload.query,
            property_name_hint=filters.property_name,
            explicit_property_id=payload.property_id,
            session_property_ids=session_property_ids,
        )
        cards = []
        near_miss_cards = []
        applied_score = payload.min_match_score
        highest_score = None
        suggested_thresh = None
        suggested_count = 0
    else:
        outcome = search_and_score_properties(
            db=db,
            filters=filters,
            user_id=current_user.id,
            min_match_score=payload.min_match_score,
            query_text=payload.query,
        )
        if outcome.effective_filters is not None:
            filters = outcome.effective_filters
        cards = outcome.cards
        near_miss_cards = outcome.near_miss_cards
        visit_questions_block = None
        assistant_text = generate_assistant_response(
            query=payload.query,
            filters=filters,
            cards=cards,
            stats=outcome.stats,
            exact_hits_found=outcome.exact_hits_found,
            applied_min_match_score=outcome.applied_min_match_score,
            highest_available_score=outcome.highest_available_score,
            suggested_threshold=outcome.suggested_threshold,
            suggested_match_count=outcome.suggested_match_count,
            location_had_no_listings=outcome.location_had_no_listings,
            applied_preferences=outcome.applied_preferences,
        )
        applied_score = outcome.applied_min_match_score
        highest_score = outcome.highest_available_score
        suggested_thresh = outcome.suggested_threshold
        suggested_count = outcome.suggested_match_count

    if existing_session is not None:
        session = existing_session
    else:
        session = SearchSession(
            user_id=current_user.id,
            title=derive_session_title(payload.query),
            preview_prompt=payload.query,
        )
        db.add(session)
        db.flush()

    user_msg = SearchMessage(
        session_id=session.id,
        role="user",
        content=payload.query,
    )
    assistant_msg = SearchMessage(
        session_id=session.id,
        role="assistant",
        content=assistant_text,
        parsed_filters=filters.model_dump(),
        matched_properties=[c.model_dump() for c in cards],
        visit_questions=visit_questions_block.model_dump() if visit_questions_block else None,
    )
    session.updated_at = datetime.now(timezone.utc)

    db.add(user_msg)
    db.add(assistant_msg)
    db.commit()
    db.refresh(session)
    db.refresh(user_msg)
    db.refresh(assistant_msg)

    return AISearchQueryResponse(
        session=_serialize_session_item(session),
        user_message=_serialize_message(user_msg),
        assistant_message=_serialize_message(assistant_msg),
        applied_min_match_score=applied_score,
        highest_available_score=highest_score,
        suggested_threshold=suggested_thresh,
        suggested_match_count=suggested_count,
        near_miss_properties=near_miss_cards,
    )


@router.get("/history", response_model=list[SearchHistoryItemResponse])
def list_search_history(
    q: Optional[str] = Query(None, description="Optional search filter on session title or prompt"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List saved AI search sessions for the authenticated user, newest first."""
    stmt = select(SearchSession).where(SearchSession.user_id == current_user.id)
    if q and q.strip():
        pattern = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                SearchSession.title.ilike(pattern),
                SearchSession.preview_prompt.ilike(pattern),
            )
        )
    stmt = stmt.order_by(SearchSession.updated_at.desc())
    sessions = db.execute(stmt).scalars().all()
    return [_serialize_session_item(s) for s in sessions]


@router.post("/history", response_model=SearchHistoryItemResponse, status_code=status.HTTP_201_CREATED)
def save_search_session(
    payload: SearchSessionCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Explicitly save a new search history session for the authenticated user."""
    session = SearchSession(
        user_id=current_user.id,
        title=payload.title,
        preview_prompt=payload.preview_prompt,
    )
    db.add(session)
    db.commit()
    db.refresh(session)
    return _serialize_session_item(session)


@router.get("/history/{session_id}", response_model=SearchSessionDetailResponse)
def get_search_session(
    session_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Fetch a single saved AI search session and all of its persisted messages."""
    session = _get_owned_session(db, session_id, current_user.id)
    messages = db.execute(
        select(SearchMessage)
        .where(SearchMessage.session_id == session.id)
        .order_by(SearchMessage.created_at.asc())
    ).scalars().all()

    base = _serialize_session_item(session)
    return SearchSessionDetailResponse(
        **base.model_dump(),
        messages=[_serialize_message(m) for m in messages],
    )


@router.delete("/history/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_search_session(
    session_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Delete a single search history session owned by the current user."""
    session = _get_owned_session(db, session_id, current_user.id)
    db.delete(session)
    db.commit()
    return None


@router.delete("/history", status_code=status.HTTP_204_NO_CONTENT)
def clear_search_history(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Clear all saved search history sessions for the authenticated user."""
    db.execute(delete(SearchSession).where(SearchSession.user_id == current_user.id))
    db.commit()
    return None
