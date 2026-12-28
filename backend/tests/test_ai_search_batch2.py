"""Batch 2 targeted unit tests for location matching, geocoding cache, amenity flush, task types, and hybrid blending."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
import uuid
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.properties import _refresh_property_embedding, _sync_property_amenities
from app.core.config import settings
from app.db.models import Amenity, Property, PropertyAmenity, User
from app.schemas.ai_search import ParsedSearchFilters
from app.services import ai_search as ai_svc
from app.services.embeddings import EMBEDDING_MODEL, generate_embedding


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
        first_name="Batch",
        last_name="Two",
        email="batch2@rentmatch.ai",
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


# ------------------------------------------------------- Location & distance
def test_description_mention_does_not_trigger_direct_location_match():
    filters = ParsedSearchFilters(localities=["Infocity"], city="Gandhinagar")
    far_mention = SimpleNamespace(
        title="Suburban Retreat",
        description="Located 10 km from Infocity, not near Infocity traffic.",
        property_type="apartment",
        monthly_rent=18000,
        bedrooms=2,
        furnishing_status="furnished",
        locality="RemoteZone",
        address_line="Outer Ring Road",
        city="Gandhinagar",
        latitude=None,
        longitude=None,
    )
    direct_title = SimpleNamespace(**{**far_mention.__dict__, "title": "Studio near Infocity"})

    score_desc, reasons_desc, _ = ai_svc._score_property(far_mention, [], filters, target_coords=None)
    score_title, reasons_title, _ = ai_svc._score_property(direct_title, [], filters, target_coords=None)

    assert score_desc < 100
    assert not any("Located near Infocity" in r for r in reasons_desc)
    assert score_title == 100
    assert "Located near Infocity" in reasons_title


def test_continuous_distance_scoring_and_same_city_floor():
    target = ai_svc.GANDHINAGAR_COORDS["infocity"]  # (23.1927, 72.6369)
    filters = ParsedSearchFilters(localities=["Infocity"], city="Gandhinagar")

    def make_ns(lat, lon, locality="Zone"):
        return SimpleNamespace(
            title="Test Home",
            description="Quiet flat.",
            property_type="apartment",
            monthly_rent=18000,
            bedrooms=2,
            furnishing_status="furnished",
            locality=locality,
            address_line=None,
            city="Gandhinagar",
            latitude=lat,
            longitude=lon,
        )

    close = make_ns(23.2017, 72.6369)   # ~1.0 km north
    mid = make_ns(23.2287, 72.6369)     # ~4.0 km north
    far = make_ns(23.2737, 72.6369)     # ~9.0 km north (>7 km)
    no_coords = make_ns(None, None, locality="UnmappedArea")

    with patch("app.services.ai_search._geocode_with_google", return_value=None):
        s_close = ai_svc._score_property(close, [], filters, target_coords=target)[0]
        s_mid = ai_svc._score_property(mid, [], filters, target_coords=target)[0]
        s_far = ai_svc._score_property(far, [], filters, target_coords=target)[0]
        s_missing = ai_svc._score_property(no_coords, [], filters, target_coords=target)[0]

    assert s_close > s_mid > s_far
    # Far same-city listing with known coords must not unfairly lose to missing coords
    assert s_far >= s_missing


# ------------------------------------------------------- Geocoding & caching
def test_geocode_uses_city_and_does_not_cache_none_failures():
    ai_svc._geocode_with_google.cache_clear()
    fail_resp = MagicMock()
    fail_resp.raise_for_status.return_value = None
    fail_resp.json.return_value = {"results": []}

    ok_resp = MagicMock()
    ok_resp.raise_for_status.return_value = None
    ok_resp.json.return_value = {"results": [{"geometry": {"location": {"lat": 12.9352, "lng": 77.6245}}}]}

    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.get.side_effect = [fail_resp, ok_resp]

    with (
        patch.object(settings, "GOOGLE_MAPS_API_KEY", "fake-maps-key"),
        patch("app.services.ai_search.httpx.Client", return_value=mock_client),
    ):
        first = ai_svc._geocode_with_google("Koramangala", city="Bengaluru")
        second = ai_svc._geocode_with_google("Koramangala", city="Bengaluru")
        third = ai_svc._geocode_with_google("Koramangala", city="Bengaluru")

    assert first is None
    assert second == (12.9352, 77.6245)
    assert third == (12.9352, 77.6245)  # Served from cache
    assert mock_client.get.call_count == 2  # Failed first attempt was NOT cached

    called_address = mock_client.get.call_args_list[0].kwargs["params"]["address"]
    assert "Bengaluru" in called_address
    assert "Gandhinagar" not in called_address
    ai_svc._geocode_with_google.cache_clear()


def test_target_coords_resolved_once_per_search_query():
    engine, db, user = _make_sqlite_db()
    try:
        db.add_all([
            _make_prop(user.id, title=f"Flat {i}", locality="Kudasan", city="Gandhinagar", latitude=23.1852, longitude=72.6288)
            for i in range(5)
        ])
        db.commit()

        filters = ParsedSearchFilters(landmark="CustomLandmark", city="Gandhinagar")
        with (
            patch("app.services.ai_search._resolve_coords", return_value=(23.19, 72.63)) as mock_resolve,
            patch("app.services.ai_search.generate_embedding", return_value=None),
        ):
            ai_svc.search_and_score_properties(db, filters, user.id, query_text="flat near CustomLandmark")

        mock_resolve.assert_called_once_with("CustomLandmark", city="Gandhinagar")
    finally:
        db.close()
        engine.dispose()


# ------------------------------------------------------- Amenity flush before embedding
def test_sync_property_amenities_flushes_before_embedding_with_autoflush_false():
    engine, db, user = _make_sqlite_db()
    try:
        prop = _make_prop(user.id, title="Amenity Flush Flat")
        db.add(prop)
        db.flush()

        # Confirm autoflush is False on the session
        assert db.autoflush is False
        _sync_property_amenities(db, prop.id, ["EV Charging", "Wi-Fi"])

        captured = {}

        def fake_embed(text_in, task_type=None):
            captured["text"] = text_in
            captured["task_type"] = task_type
            return [0.1, 0.2, 0.3]

        with patch("app.api.properties.generate_embedding", side_effect=fake_embed):
            _refresh_property_embedding(db, prop)  # No amenities arg: must see flushed rows

        assert "EV Charging" in captured["text"]
        assert "Wi-Fi" in captured["text"]
        assert captured["task_type"] == "RETRIEVAL_DOCUMENT"
        assert prop.embedding == [0.1, 0.2, 0.3]
        assert prop.embedding_model == EMBEDDING_MODEL

        # Clearing amenities also flushes before re-embedding
        _sync_property_amenities(db, prop.id, [])
        with patch("app.api.properties.generate_embedding", side_effect=fake_embed):
            _refresh_property_embedding(db, prop)
        assert "EV Charging" not in captured["text"]
        assert "Wi-Fi" not in captured["text"]
    finally:
        db.close()
        engine.dispose()


# ------------------------------------------------------- Embedding taskType
def test_generate_embedding_passes_task_type_when_specified():
    mock_resp = MagicMock()
    mock_resp.raise_for_status.return_value = None
    mock_resp.json.return_value = {"embedding": {"values": [0.5, 0.5]}}

    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.post.return_value = mock_resp

    with (
        patch.object(settings, "GEMINI_API_KEY", "test-key"),
        patch("app.services.embeddings.httpx.Client", return_value=mock_client),
    ):
        generate_embedding("doc text", task_type="RETRIEVAL_DOCUMENT")
        generate_embedding("query text", task_type="RETRIEVAL_QUERY")
        generate_embedding("plain text")

    p_doc, p_query, p_plain = [call.kwargs["json"] for call in mock_client.post.call_args_list]
    assert p_doc["taskType"] == "RETRIEVAL_DOCUMENT"
    assert p_query["taskType"] == "RETRIEVAL_QUERY"
    assert "taskType" not in p_plain


# ------------------------------------------------------- Calibrated hybrid blending
def test_hybrid_blending_bounded_and_cannot_lift_weak_rule_match():
    engine, db, user = _make_sqlite_db()
    try:
        # Weak rule match: wrong locality (0/40? no, same city floor 12/40), wrong BHK (0/16), wrong furnishing (0/8), right budget (35/35?)
        # Use wrong locality + wrong city floor? Even simpler:
        # budget_max=22000 (35), bedrooms=3 (16), furnishing=furnished (8), locality=Infocity (40) -> total=99
        # Listing: remote locality (12), 1 BHK (0), unfurnished (0), slightly over budget 25000 (10) -> 22/99 = 22%
        weak_prop = _make_prop(
            user.id,
            title="Weak Match",
            locality="FarAway",
            city="Gandhinagar",
            monthly_rent=Decimal("25000.00"),
            bedrooms=1,
            furnishing_status="unfurnished",
            embedding=[1.0, 0.0],  # Perfect cosine similarity = 1.0
        )
        # Two identical strong listings: one vectorized (high similarity 0.95), one unvectorized
        strong_vec = _make_prop(
            user.id,
            title="Strong Vectorized",
            locality="Kudasan",
            city="Gandhinagar",
            monthly_rent=Decimal("20000.00"),
            bedrooms=2,
            furnishing_status="semi-furnished",
            embedding=[0.95, 0.31225],
        )
        strong_plain = _make_prop(
            user.id,
            title="Strong Unvectorized",
            locality="Kudasan",
            city="Gandhinagar",
            monthly_rent=Decimal("20000.00"),
            bedrooms=2,
            furnishing_status="semi-furnished",
            embedding=None,
        )
        db.add_all([weak_prop, strong_vec, strong_plain])
        db.commit()

        filters = ParsedSearchFilters(
            localities=["Infocity"],
            city="Gandhinagar",
            budget_max=22000.0,
            bedrooms=2,
            furnishing_status="furnished",
        )
        with patch("app.services.ai_search.generate_embedding", return_value=[1.0, 0.0]):
            outcome = ai_svc.search_and_score_properties(
                db,
                filters,
                user.id,
                min_match_score=50,
                query_text="2 BHK furnished near Infocity under 22k",
            )

        by_title = {c.title: c for c in outcome.cards}
        assert "Weak Match" not in by_title
        assert "Strong Vectorized" in by_title
        assert "Strong Unvectorized" in by_title
        # Bounded adjustment prevents an artificial +20 jump over identical unvectorized listing
        diff = by_title["Strong Vectorized"].matchScore - by_title["Strong Unvectorized"].matchScore
        assert 0 <= diff <= ai_svc.SEMANTIC_MAX_ADJUST
    finally:
        db.close()
        engine.dispose()
