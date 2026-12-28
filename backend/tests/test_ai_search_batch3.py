"""Batch 3 targeted tests for follow-up slot merging, visit_questions skip, saved preference surfacing, and near-miss recovery."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid
from unittest.mock import patch

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_user
from app.core.database import get_db
from app.db.models import Property, RentalPreference, SearchMessage, SearchSession, User
from app.main import app
from app.schemas.ai_search import ParsedSearchFilters
from app.services.ai_search import (
    MAX_NEAR_MISS_RESULTS,
    parse_query_to_filters,
    search_and_score_properties,
)


@compiles(UUID, "sqlite")
def _compile_uuid_sqlite(_type, _compiler, **_kw):
    return "CHAR(36)"


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(_type, _compiler, **_kw):
    return "JSON"


def _setup_sqlite_schema(conn) -> None:
    conn.execute(text("""
        CREATE TABLE users (
            id CHAR(36) PRIMARY KEY,
            first_name VARCHAR(100) NOT NULL,
            last_name VARCHAR(100),
            email VARCHAR(255) NOT NULL,
            password_hash TEXT,
            google_sub VARCHAR(255),
            phone VARCHAR(20),
            is_active BOOLEAN NOT NULL DEFAULT 1,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL
        )
    """))
    conn.execute(text("""
        CREATE TABLE properties (
            id CHAR(36) PRIMARY KEY,
            owner_id CHAR(36) NOT NULL,
            title VARCHAR(150) NOT NULL,
            description TEXT NOT NULL,
            property_type VARCHAR(30) NOT NULL,
            listing_type VARCHAR(20) NOT NULL DEFAULT 'rent',
            monthly_rent NUMERIC(12,2) NOT NULL,
            security_deposit NUMERIC(12,2),
            bedrooms SMALLINT NOT NULL DEFAULT 1,
            bathrooms NUMERIC(3,1) NOT NULL DEFAULT 1,
            area_sqft NUMERIC(10,2),
            furnishing_status VARCHAR(20),
            address_line VARCHAR(255),
            locality VARCHAR(100),
            city VARCHAR(100) NOT NULL,
            state VARCHAR(100) NOT NULL,
            postal_code VARCHAR(12),
            latitude FLOAT,
            longitude FLOAT,
            status VARCHAR(20) NOT NULL DEFAULT 'draft',
            available_from DATE,
            embedding JSON,
            embedding_model VARCHAR(100),
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL
        )
    """))
    conn.execute(text("""
        CREATE TABLE amenities (
            id CHAR(36) PRIMARY KEY,
            name VARCHAR(100) NOT NULL,
            category VARCHAR(50),
            created_at DATETIME NOT NULL
        )
    """))
    conn.execute(text("""
        CREATE TABLE property_amenities (
            property_id CHAR(36) NOT NULL,
            amenity_id CHAR(36) NOT NULL,
            PRIMARY KEY (property_id, amenity_id)
        )
    """))
    conn.execute(text("""
        CREATE TABLE rental_preferences (
            id CHAR(36) PRIMARY KEY,
            user_id CHAR(36) NOT NULL UNIQUE,
            property_type VARCHAR(30),
            budget_min NUMERIC(12,2),
            budget_max NUMERIC(12,2),
            city VARCHAR(100),
            furnishing_status VARCHAR(20),
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL
        )
    """))
    conn.execute(text("""
        CREATE TABLE search_sessions (
            id CHAR(36) PRIMARY KEY,
            user_id CHAR(36) NOT NULL,
            title VARCHAR(150) NOT NULL,
            preview_prompt TEXT NOT NULL,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL
        )
    """))
    conn.execute(text("""
        CREATE TABLE search_messages (
            id CHAR(36) PRIMARY KEY,
            session_id CHAR(36) NOT NULL,
            role VARCHAR(20) NOT NULL,
            content TEXT NOT NULL,
            parsed_filters JSON,
            matched_properties JSON,
            visit_questions JSON,
            created_at DATETIME NOT NULL
        )
    """))
    conn.execute(text("""
        CREATE TABLE saved_properties (
            user_id CHAR(36) NOT NULL,
            property_id CHAR(36) NOT NULL,
            created_at DATETIME NOT NULL,
            PRIMARY KEY (user_id, property_id)
        )
    """))
    conn.execute(text("""
        CREATE TABLE saved_visit_questions (
            id CHAR(36) PRIMARY KEY,
            user_id CHAR(36) NOT NULL,
            property_id CHAR(36) NOT NULL,
            question_text VARCHAR(500) NOT NULL,
            created_at DATETIME NOT NULL
        )
    """))


@pytest.fixture()
def batch3_env():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as conn:
        _setup_sqlite_schema(conn)

    SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    db = SessionLocal()
    now = datetime.now(timezone.utc)

    tenant = User(
        id=uuid.uuid4(),
        first_name="Meera",
        last_name="Nair",
        email="batch3-tenant@rentmatch.ai",
        password_hash="hashed",
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    owner = User(
        id=uuid.uuid4(),
        first_name="Rohan",
        last_name="Desai",
        email="batch3-owner@rentmatch.ai",
        password_hash="hashed",
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    db.add_all([tenant, owner])
    db.flush()

    props = [
        Property(
            id=uuid.uuid4(),
            owner_id=owner.id,
            title=f"Kudasan Home {i}",
            description="Bright flat in Kudasan.",
            property_type="apartment",
            listing_type="rent",
            monthly_rent=Decimal(str(18000 + i * 500)),
            bedrooms=2,
            bathrooms=Decimal("2.0"),
            furnishing_status="furnished" if i < 2 else "semi-furnished",
            locality="Kudasan",
            city="Gandhinagar",
            state="Gujarat",
            status="published",
            created_at=now,
            updated_at=now,
        )
        for i in range(6)
    ]
    props.append(
        Property(
            id=uuid.uuid4(),
            owner_id=owner.id,
            title="Pune Baner 2 BHK",
            description="Modern 2 BHK in Baner.",
            property_type="apartment",
            listing_type="rent",
            monthly_rent=Decimal("24000.00"),
            bedrooms=2,
            bathrooms=Decimal("2.0"),
            furnishing_status="furnished",
            locality="Baner",
            city="Pune",
            state="Maharashtra",
            status="published",
            created_at=now,
            updated_at=now,
        )
    )
    db.add_all(props)
    db.commit()

    def override_get_db():
        yield db

    def override_current_user():
        return tenant

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_current_user

    with TestClient(app) as client:
        yield client, db, tenant

    app.dependency_overrides.clear()
    db.close()
    engine.dispose()


# ------------------------------------------------------- Follow-up slot merging
def test_followup_slot_merging_retains_unspecified_slots():
    prev = ParsedSearchFilters(
        city="Gandhinagar",
        cities=["Gandhinagar"],
        localities=["Kudasan"],
        landmark="Kudasan",
        bedrooms=2,
        budget_min=15000.0,
        budget_max=22000.0,
        furnishing_status="furnished",
        property_type="apartment",
        keywords=["balcony"],
    )

    with patch("app.services.ai_search._call_llm", return_value=None):
        f1 = parse_query_to_filters("make it 3 BHK under 25k", previous_filters=prev)
        assert f1.city == "Gandhinagar"
        assert f1.localities == ["Kudasan"]
        assert f1.bedrooms == 3
        assert f1.budget_min == 15000.0
        assert f1.budget_max == 25000.0
        assert f1.furnishing_status == "furnished"
        assert f1.property_type == "apartment"
        assert "balcony" in f1.keywords

        f2 = parse_query_to_filters("with parking", previous_filters=prev)
        assert f2.city == "Gandhinagar"
        assert f2.localities == ["Kudasan"]
        assert f2.bedrooms == 2
        assert f2.budget_max == 22000.0
        assert f2.property_type == "apartment"
        assert {"balcony", "parking"}.issubset(set(f2.keywords))

        # Switching to a different city starts fresh without carrying over Kudasan/Gandhinagar
        f_switch = parse_query_to_filters("2 BHK in Pune", previous_filters=prev)
        assert f_switch.city == "Pune"
        assert f_switch.localities == []

        # Contradicting budget_min drops stale budget_min
        f_low = parse_query_to_filters("under 10k", previous_filters=prev)
        assert f_low.budget_max == 10000.0
        assert f_low.budget_min is None

        # Negating an inherited keyword removes it
        f_neg = parse_query_to_filters("no balcony", previous_filters=prev)
        assert "balcony" not in f_neg.keywords


def test_followup_after_visit_questions_skips_non_search_turn(batch3_env):
    client, db, tenant = batch3_env
    now = datetime.now(timezone.utc)

    session = SearchSession(
        id=uuid.uuid4(),
        user_id=tenant.id,
        title="Kudasan Search",
        preview_prompt="2 BHK furnished in Kudasan under 22k",
        created_at=now - timedelta(minutes=5),
        updated_at=now - timedelta(minutes=1),
    )
    db.add(session)
    db.flush()

    search_msg = SearchMessage(
        id=uuid.uuid4(),
        session_id=session.id,
        role="assistant",
        content="Found Kudasan listings.",
        parsed_filters=ParsedSearchFilters(
            intent="search",
            city="Gandhinagar",
            localities=["Kudasan"],
            landmark="Kudasan",
            bedrooms=2,
            budget_max=22000.0,
            furnishing_status="furnished",
        ).model_dump(),
        matched_properties=[],
        created_at=now - timedelta(minutes=4),
    )
    visit_msg = SearchMessage(
        id=uuid.uuid4(),
        session_id=session.id,
        role="assistant",
        content="Here are visit questions.",
        parsed_filters=ParsedSearchFilters(intent="visit_questions").model_dump(),
        matched_properties=[],
        created_at=now - timedelta(minutes=2),
    )
    db.add_all([search_msg, visit_msg])
    db.commit()

    with (
        patch("app.services.ai_search._call_llm", return_value=None),
        patch("app.services.ai_search.generate_embedding", return_value=None),
    ):
        resp = client.post(
            "/api/v1/ai-search/query",
            json={"query": "make it 3 BHK under 25k", "session_id": str(session.id)},
        )

    assert resp.status_code == 200, resp.text
    pf = resp.json()["assistant_message"]["parsed_filters"]
    assert pf["city"] == "Gandhinagar"
    assert "Kudasan" in pf["localities"]
    assert pf["bedrooms"] == 3
    assert pf["budget_max"] == 25000.0
    assert pf["furnishing_status"] == "furnished"


# ------------------------------------------------------- Saved preference surfacing
def test_saved_preferences_surfaced_in_parsed_filters_and_reply(batch3_env):
    client, db, tenant = batch3_env
    now = datetime.now(timezone.utc)
    db.add(
        RentalPreference(
            id=uuid.uuid4(),
            user_id=tenant.id,
            budget_max=Decimal("22000.00"),
            city="Gandhinagar",
            furnishing_status="furnished",
            created_at=now,
            updated_at=now,
        )
    )
    db.commit()

    with (
        patch("app.services.ai_search._call_llm", return_value=None),
        patch("app.services.ai_search.generate_embedding", return_value=None),
    ):
        resp = client.post(
            "/api/v1/ai-search/query",
            json={"query": "2 BHK"},
        )

    assert resp.status_code == 200, resp.text
    assistant = resp.json()["assistant_message"]
    pf = assistant["parsed_filters"]
    assert pf["city"] == "Gandhinagar"
    assert pf["budget_max"] == 22000.0
    assert pf["furnishing_status"] == "furnished"
    assert "saved preferences" in assistant["content"].lower()


# ------------------------------------------------------- Near-miss recovery
def test_near_miss_results_returned_when_nothing_clears_threshold(batch3_env):
    client, db, _tenant = batch3_env

    # Force a strict threshold (99) so none of the 6 Kudasan listings (some score < 100) or use a mismatch filter
    with (
        patch("app.services.ai_search._call_llm", return_value=None),
        patch("app.services.ai_search.generate_embedding", return_value=None),
    ):
        resp = client.post(
            "/api/v1/ai-search/query",
            json={
                "query": "3 BHK furnished house in Kudasan under ₹22,000 with pool",
                "min_match_score": 80,
            },
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    # Strict matches stay empty for backward compatibility
    assert body["assistant_message"]["properties"] == []
    assert body["applied_min_match_score"] == 80
    assert body["highest_available_score"] is not None
    assert body["highest_available_score"] <= 80
    assert body["suggested_threshold"] is not None
    assert body["suggested_match_count"] >= 1

    near_misses = body["near_miss_properties"]
    assert 1 <= len(near_misses) <= MAX_NEAR_MISS_RESULTS
    assert all(card["is_near_miss"] is True for card in near_misses)
    assert all(card["badge"] == "NEAR MISS" for card in near_misses)
    assert all(
        any("Near miss" in r for r in card["match_reasons"])
        for card in near_misses
    )
    # Sorted descending by score
    scores = [c["matchScore"] for c in near_misses]
    assert scores == sorted(scores, reverse=True)
