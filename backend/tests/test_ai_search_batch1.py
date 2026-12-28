"""Batch 1 targeted unit tests for AI search parsing, LLM priority, hard gates, and result caps."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import json
from types import SimpleNamespace
import uuid
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.models import Amenity, Property, PropertyAmenity, User
from app.schemas.ai_search import ParsedSearchFilters, PropertyMatchCard
from app.services.ai_search import (
    MAX_LLM_GROUNDING_PROPERTIES,
    MAX_RETURNED_RESULTS,
    _score_property,
    fallback_parse_query,
    generate_assistant_response,
    parse_query_to_filters,
    search_and_score_properties,
)


@compiles(UUID, "sqlite")
def _compile_uuid_sqlite(_type, _compiler, **_kw):
    return "CHAR(36)"


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(_type, _compiler, **_kw):
    return "JSON"


def _make_sqlite_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as conn:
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

    SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    db = SessionLocal()
    now = datetime.now(timezone.utc)
    user = User(
        id=uuid.uuid4(),
        first_name="Test",
        last_name="User",
        email="batch1@rentmatch.ai",
        password_hash="hashed",
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    db.add(user)
    db.commit()
    return engine, db, user


def _make_prop(owner_id, **overrides) -> Property:
    now = datetime.now(timezone.utc)
    defaults = dict(
        id=uuid.uuid4(),
        owner_id=owner_id,
        title="Sample 2 BHK Flat",
        description="Clean residential home.",
        property_type="apartment",
        listing_type="rent",
        monthly_rent=Decimal("18000.00"),
        bedrooms=2,
        bathrooms=Decimal("2.0"),
        furnishing_status="furnished",
        locality="Kudasan",
        city="Gandhinagar",
        state="Gujarat",
        status="published",
        created_at=now,
        updated_at=now,
    )
    defaults.update(overrides)
    return Property(**defaults)


# ------------------------------------------------------- Budget & number parsing
@pytest.mark.parametrize(
    "query",
    [
        "within 3 km of DA-IICT",
        "at least 2 bedrooms in Kudasan",
        "over 2nd floor near Infocity",
        "under 1500 sqft in Ahmedabad",
        "within 15 minutes of GIFT City",
        "under 150",
        "under 1500000",
    ],
)
def test_non_budget_and_out_of_range_numbers_ignored(query):
    parsed = fallback_parse_query(query)
    assert parsed.budget_min is None
    assert parsed.budget_max is None


@pytest.mark.parametrize(
    "query,expected_min,expected_max",
    [
        ("under 22.5k", None, 22500.0),
        ("under 1.5k", None, 1500.0),
        ("15 to 25k", 15000.0, 25000.0),
        ("between 15 and 25k", 15000.0, 25000.0),
        ("under 1.5 lakh", None, 150000.0),
        ("under 1.2L", None, 120000.0),
        ("under 20 thousand", None, 20000.0),
        ("under ₹1,20,000", None, 120000.0),
        ("within 3 km of DA-IICT under 22.5k", None, 22500.0),
    ],
)
def test_budget_decimals_suffixes_and_shared_ranges(query, expected_min, expected_max):
    parsed = fallback_parse_query(query)
    assert parsed.budget_min == expected_min
    assert parsed.budget_max == expected_max


def test_llm_null_budget_not_overwritten_without_explicit_currency_context():
    llm_null_budget = json.dumps({
        "intent": "search",
        "city": "Gandhinagar",
        "budget_min": None,
        "budget_max": None,
    })
    with patch("app.services.ai_search._call_llm", return_value=llm_null_budget):
        # Ambiguous bare number after "under" must NOT overwrite LLM's explicit None
        p_bare = parse_query_to_filters("2 BHK flat under 1500")
        assert p_bare.budget_max is None

        # Explicit currency / suffix context SHOULD fill LLM's None
        p_explicit = parse_query_to_filters("2 BHK flat under 22.5k")
        assert p_explicit.budget_max == 22500.0

        p_inr = parse_query_to_filters("2 BHK flat under ₹18,000")
        assert p_inr.budget_max == 18000.0


# ------------------------------------------------------- Intent & multi-city
def test_intent_word_boundaries_and_llm_priority():
    assert fallback_parse_query("trendy 2BHK in Bodakdev").intent == "search"
    assert fallback_parse_query("revised listing for devs").intent == "search"
    assert fallback_parse_query("Kudasan vs Raysan").intent == "compare"
    assert fallback_parse_query("rent trends in Kudasan").intent == "rent_trends"

    llm_intent = json.dumps({"intent": "search", "city": "Mumbai"})
    with patch("app.services.ai_search._call_llm", return_value=llm_intent):
        parsed = parse_query_to_filters("compare Pune vs Hyderabad")
        assert parsed.intent == "search"
        assert parsed.city == "Mumbai"
        assert parsed.cities == ["Mumbai"]


def test_multi_city_extraction_and_city_sync():
    parsed = fallback_parse_query("2 BHK in Pune or Hyderabad under 25k")
    assert parsed.cities == ["Pune", "Hyderabad"]
    assert parsed.city == "Pune"

    navi = fallback_parse_query("1 BHK in Navi Mumbai")
    assert navi.cities == ["Navi Mumbai"]
    assert navi.city == "Navi Mumbai"

    direct = ParsedSearchFilters(cities=["Bengaluru", "Pune"])
    assert direct.city == "Bengaluru"


def test_multi_city_search_matches_either_city():
    engine, db, user = _make_sqlite_db()
    try:
        db.add_all([
            _make_prop(user.id, title="Pune Baner 2 BHK", locality="Baner", city="Pune"),
            _make_prop(user.id, title="Hyd Gachibowli 2 BHK", locality="Gachibowli", city="Hyderabad"),
            _make_prop(user.id, title="Surat Vesu 2 BHK", locality="Vesu", city="Surat"),
        ])
        db.commit()

        filters = fallback_parse_query("2 BHK in Pune or Hyderabad")
        outcome = search_and_score_properties(db, filters, user.id, query_text="2 BHK in Pune or Hyderabad")
        cities = {c.city for c in outcome.cards}
        assert cities == {"Pune", "Hyderabad"}
    finally:
        db.close()
        engine.dispose()


# ------------------------------------------------------- Hard gates & negation
def test_expensive_flat_fails_budget_hard_gate():
    engine, db, user = _make_sqlite_db()
    try:
        luxury = _make_prop(
            user.id,
            title="Luxury Kudasan 2 BHK",
            monthly_rent=Decimal("60000.00"),
            bedrooms=2,
            furnishing_status="furnished",
            locality="Kudasan",
            city="Gandhinagar",
            embedding=[1.0, 0.0],
        )
        affordable = _make_prop(
            user.id,
            title="Affordable Kudasan 2 BHK",
            monthly_rent=Decimal("20000.00"),
            bedrooms=2,
            furnishing_status="furnished",
            locality="Kudasan",
            city="Gandhinagar",
            embedding=[0.2, 0.98],
        )
        db.add_all([luxury, affordable])
        db.commit()

        filters = fallback_parse_query("2 BHK furnished in Kudasan under ₹22,000")
        assert _score_property(luxury, [], filters)[0] == 0

        with patch("app.services.ai_search.generate_embedding", return_value=[1.0, 0.0]):
            outcome = search_and_score_properties(
                db,
                filters,
                user.id,
                min_match_score=10,
                query_text="2 BHK furnished in Kudasan under ₹22,000",
            )
        titles = [c.title for c in outcome.cards]
        assert "Affordable Kudasan 2 BHK" in titles
        assert "Luxury Kudasan 2 BHK" not in titles
    finally:
        db.close()
        engine.dispose()


@pytest.mark.parametrize("requested_type", ["pg", "room", "studio"])
def test_strict_property_type_gate_rejects_full_apartment(requested_type):
    engine, db, user = _make_sqlite_db()
    try:
        apt = _make_prop(
            user.id,
            title="Full 2 BHK Apartment",
            property_type="apartment",
            monthly_rent=Decimal("15000.00"),
            locality="Kudasan",
            city="Gandhinagar",
            embedding=[1.0, 0.0],
        )
        exact = _make_prop(
            user.id,
            title=f"Matching {requested_type.upper()}",
            property_type=requested_type,
            monthly_rent=Decimal("12000.00"),
            bedrooms=1,
            locality="Kudasan",
            city="Gandhinagar",
        )
        db.add_all([apt, exact])
        db.commit()

        filters = ParsedSearchFilters(property_type=requested_type, localities=["Kudasan"], city="Gandhinagar")
        assert _score_property(apt, [], filters)[0] == 0

        with patch("app.services.ai_search.generate_embedding", return_value=[1.0, 0.0]):
            outcome = search_and_score_properties(db, filters, user.id, min_match_score=0, query_text=requested_type)
        assert [c.title for c in outcome.cards] == [f"Matching {requested_type.upper()}"]
    finally:
        db.close()
        engine.dispose()


def test_amenities_ignore_raw_description_and_handle_negations():
    # Query negations must not add positive keywords
    assert "parking" not in fallback_parse_query("2 BHK with no parking").keywords
    assert "pet friendly" not in fallback_parse_query("flat with pets not allowed").keywords
    assert "bachelor" not in fallback_parse_query("2 BHK no bachelors").keywords

    # Listing description mention alone must NOT match requested amenity
    desc_only = SimpleNamespace(
        title="Plain Kudasan Flat",
        description="Close to a mall with ample parking outside.",
        property_type="apartment",
        monthly_rent=18000,
        bedrooms=2,
        furnishing_status="furnished",
        locality="Kudasan",
        address_line=None,
        city="Gandhinagar",
        latitude=None,
        longitude=None,
    )
    filters = ParsedSearchFilters(keywords=["parking"])
    assert _score_property(desc_only, [], filters)[0] == 0
    assert _score_property(desc_only, ["Covered Parking"], filters)[0] == 100

    # Explicit negation in listing must fail the gate even if amenity/title overlaps
    negated = SimpleNamespace(**{**desc_only.__dict__, "description": "No parking available here."})
    assert _score_property(negated, ["Parking"], filters)[0] == 0

    pets_neg = SimpleNamespace(**{**desc_only.__dict__, "description": "Pets not allowed."})
    assert _score_property(pets_neg, ["Pet Friendly"], ParsedSearchFilters(keywords=["pet friendly"]))[0] == 0

    bach_neg = SimpleNamespace(**{**desc_only.__dict__, "description": "No bachelors, family only."})
    assert _score_property(bach_neg, [], ParsedSearchFilters(keywords=["bachelor"]))[0] == 0


# ------------------------------------------------------- Descriptive queries & caps
def test_descriptive_query_without_embeddings_returns_no_fabricated_88():
    engine, db, user = _make_sqlite_db()
    try:
        prop = _make_prop(user.id, title="Quiet Flat")
        db.add(prop)
        db.commit()

        assert _score_property(prop, [], ParsedSearchFilters())[0] == 0

        with patch("app.services.ai_search.generate_embedding", return_value=None):
            outcome = search_and_score_properties(
                db,
                ParsedSearchFilters(),
                user.id,
                query_text="warm cozy vibe with great light",
            )
        assert outcome.cards == []
        assert outcome.highest_available_score == 0

        msg = generate_assistant_response(
            query="warm cozy vibe with great light",
            filters=ParsedSearchFilters(),
            cards=[],
            stats=[],
            exact_hits_found=False,
            highest_available_score=0,
        )
        assert "narrow your search" in msg.lower()
    finally:
        db.close()
        engine.dispose()


def test_results_capped_at_20_and_llm_grounding_capped_at_5():
    engine, db, user = _make_sqlite_db()
    try:
        db.add_all([
            _make_prop(
                user.id,
                title=f"Kudasan Flat {i}",
                monthly_rent=Decimal(str(15000 + i * 100)),
                locality="Kudasan",
                city="Gandhinagar",
            )
            for i in range(25)
        ])
        db.commit()

        filters = ParsedSearchFilters(localities=["Kudasan"], city="Gandhinagar", budget_max=25000.0)
        with patch("app.services.ai_search.generate_embedding", return_value=None):
            outcome = search_and_score_properties(db, filters, user.id, query_text="flat in Kudasan")
        assert len(outcome.cards) == MAX_RETURNED_RESULTS == 20

        captured_payloads = []

        def fake_llm(_sys, user_payload, expect_json=False):
            captured_payloads.append(json.loads(user_payload))
            return "Summary response"

        with patch("app.services.ai_search._call_llm", side_effect=fake_llm):
            reply = generate_assistant_response(
                query="flat in Kudasan",
                filters=filters,
                cards=outcome.cards,
                stats=outcome.stats,
                exact_hits_found=True,
            )
        assert reply == "Summary response"
        assert len(captured_payloads) == 1
        assert len(captured_payloads[0]["matched_properties"]) == MAX_LLM_GROUNDING_PROPERTIES == 5
    finally:
        db.close()
        engine.dispose()
