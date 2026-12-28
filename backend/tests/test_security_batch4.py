"""Batch 4 targeted tests for security, logging, rate-limiting, config guard, and admin cleanup."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import logging
import uuid
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api import admin as admin_api
from app.api import ai_search as ai_search_api
from app.api.deps import get_current_user
from app.core.config import DEFAULT_SECRET_KEY, Settings, settings
from app.core.database import get_db
from app.db.models import Property, SearchSession, User
from app.main import app
from app.schemas.ai_search import ParsedSearchFilters
from app.services.ai_search import _call_llm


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
        CREATE TABLE property_images (
            id CHAR(36) PRIMARY KEY,
            property_id CHAR(36) NOT NULL,
            image_url TEXT NOT NULL,
            category VARCHAR(30) NOT NULL DEFAULT 'all',
            display_order INTEGER NOT NULL DEFAULT 0,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """))
    conn.execute(text("""
        CREATE TABLE amenities (
            id CHAR(36) PRIMARY KEY,
            name VARCHAR(100) NOT NULL,
            category VARCHAR(50),
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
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


@pytest.fixture()
def sec_env():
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

    owner = User(
        id=uuid.uuid4(),
        first_name="Owner",
        last_name="Sec",
        email="owner-sec@rentmatch.ai",
        password_hash="hashed",
        phone="+91 98765 00001",
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    other = User(
        id=uuid.uuid4(),
        first_name="Tenant",
        last_name="Sec",
        email="tenant-sec@rentmatch.ai",
        password_hash="hashed",
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    db.add_all([owner, other])
    db.flush()

    pub = Property(
        id=uuid.uuid4(),
        owner_id=owner.id,
        title="Published Flat",
        description="Public listing.",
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
    draft = Property(
        id=uuid.uuid4(),
        owner_id=owner.id,
        title="Secret Draft Flat",
        description="Draft listing.",
        property_type="apartment",
        listing_type="rent",
        monthly_rent=Decimal("19000.00"),
        bedrooms=2,
        bathrooms=Decimal("2.0"),
        furnishing_status="furnished",
        locality="Kudasan",
        city="Gandhinagar",
        state="Gujarat",
        status="draft",
        created_at=now,
        updated_at=now,
    )
    archived = Property(
        id=uuid.uuid4(),
        owner_id=owner.id,
        title="Hidden Archived Flat",
        description="Archived listing.",
        property_type="apartment",
        listing_type="rent",
        monthly_rent=Decimal("17000.00"),
        bedrooms=2,
        bathrooms=Decimal("2.0"),
        furnishing_status="furnished",
        locality="Kudasan",
        city="Gandhinagar",
        state="Gujarat",
        status="archived",
        created_at=now,
        updated_at=now,
    )
    db.add_all([pub, draft, archived])
    db.commit()

    current_user_box = {"user": owner}

    def override_get_db():
        yield db

    def override_current_user():
        return current_user_box["user"]

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_current_user
    ai_search_api._rate_limit_buckets.clear()

    with TestClient(app) as client:
        yield client, db, owner, other, pub, draft, archived, current_user_box

    ai_search_api._rate_limit_buckets.clear()
    app.dependency_overrides.clear()
    db.close()
    engine.dispose()


# ------------------------------------------------------- API key header & logging
def test_call_llm_sends_gemini_key_in_header_and_sanitizes_errors(caplog):
    secret = "super-secret-gemini-api-key-999"
    mock_resp = MagicMock()
    mock_resp.raise_for_status.return_value = None
    mock_resp.json.return_value = {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}

    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.post.return_value = mock_resp

    with (
        patch.object(settings, "GEMINI_API_KEY", secret),
        patch.object(settings, "OPENAI_API_KEY", None),
        patch("app.services.ai_search.httpx.Client", return_value=mock_client),
    ):
        result = _call_llm("sys", "user")

    assert result == "ok"
    called_url = mock_client.post.call_args.args[0]
    called_headers = mock_client.post.call_args.kwargs.get("headers") or {}
    assert "key=" not in called_url
    assert secret not in called_url
    assert called_headers.get("x-goog-api-key") == secret

    err_response = httpx.Response(
        status_code=403,
        request=httpx.Request("POST", called_url, headers=called_headers),
    )
    mock_client.post.side_effect = httpx.HTTPStatusError(
        f"Forbidden {secret}",
        request=err_response.request,
        response=err_response,
    )
    with (
        caplog.at_level("WARNING", logger="rentmatch.ai_search"),
        patch.object(settings, "GEMINI_API_KEY", secret),
        patch.object(settings, "OPENAI_API_KEY", None),
        patch("app.services.ai_search.httpx.Client", return_value=mock_client),
    ):
        assert _call_llm("sys", "user") is None

    assert "403" in caplog.text
    assert secret not in caplog.text


def test_httpx_and_httpcore_loggers_silenced_to_warning():
    assert logging.getLogger("httpx").level >= logging.WARNING
    assert logging.getLogger("httpcore").level >= logging.WARNING


# ------------------------------------------------------- Public property exposure
def test_public_property_endpoints_hide_draft_and_archived(sec_env):
    client, _db, _owner, _other, pub, draft, archived, _box = sec_env

    # Default list shows only published
    res_default = client.get("/api/v1/properties/")
    assert res_default.status_code == 200
    assert [p["id"] for p in res_default.json()] == [str(pub.id)]

    # Explicitly asking for draft or archived returns empty
    assert client.get("/api/v1/properties/?status=draft").json() == []
    assert client.get("/api/v1/properties/?status=archived").json() == []

    # Detail route returns 200 for published, 404 for draft and archived
    assert client.get(f"/api/v1/properties/{pub.id}").status_code == 200
    assert client.get(f"/api/v1/properties/{draft.id}").status_code == 404
    assert client.get(f"/api/v1/properties/{archived.id}").status_code == 404

    # Authenticated owner /mine still returns all owned listings
    mine = client.get("/api/v1/properties/mine")
    assert mine.status_code == 200
    assert {p["id"] for p in mine.json()} == {str(pub.id), str(draft.id), str(archived.id)}


# ------------------------------------------------------- Rate limit & deferred DB write
def test_ai_search_rate_limit_returns_429(sec_env):
    client, _db, _owner, other, *_rest, current_user_box = sec_env

    with (
        patch.object(settings, "AI_SEARCH_RATE_LIMIT_PER_MINUTE", 2),
        patch("app.services.ai_search._call_llm", return_value=None),
        patch("app.services.ai_search.generate_embedding", return_value=None),
    ):
        assert client.post("/api/v1/ai-search/query", json={"query": "2 BHK"}).status_code == 200
        assert client.post("/api/v1/ai-search/query", json={"query": "2 BHK"}).status_code == 200
        blocked = client.post("/api/v1/ai-search/query", json={"query": "2 BHK"})
        assert blocked.status_code == 429
        assert "Retry-After" in blocked.headers

        # Separate user has their own rate-limit bucket
        current_user_box["user"] = other
        assert client.post("/api/v1/ai-search/query", json={"query": "2 BHK"}).status_code == 200


def test_run_ai_search_defers_session_persistence_until_after_llm(sec_env):
    client, db, *_ = sec_env
    session_counts_during_llm = []

    def fake_parse(query, previous_filters=None):
        session_counts_during_llm.append(db.query(SearchSession).count())
        return ParsedSearchFilters(city="Gandhinagar", bedrooms=2)

    with (
        patch("app.api.ai_search.parse_query_to_filters", side_effect=fake_parse),
        patch("app.services.ai_search.generate_embedding", return_value=None),
        patch("app.services.ai_search._call_llm", return_value=None),
    ):
        res = client.post("/api/v1/ai-search/query", json={"query": "2 BHK in Gandhinagar"})

    assert res.status_code == 200
    assert session_counts_during_llm == [0]
    assert db.query(SearchSession).count() == 1


# ------------------------------------------------------- Prod guard, CORS & admin cleanup
def test_production_secret_key_guard():
    with pytest.raises(ValidationError):
        Settings(ENVIRONMENT="production", SECRET_KEY=DEFAULT_SECRET_KEY)

    prod_ok = Settings(ENVIRONMENT="production", SECRET_KEY="a-very-strong-unique-production-secret-key")
    assert prod_ok.ENVIRONMENT == "production"

    dev_ok = Settings(ENVIRONMENT="development", SECRET_KEY=DEFAULT_SECRET_KEY)
    assert dev_ok.ENVIRONMENT == "development"


def test_app_title_cors_regex_and_admin_route_dedup(sec_env):
    client, *_ = sec_env
    assert "Sprint 1" not in app.title

    # Allowed RentMatch Vercel preview origin
    ok_cors = client.options(
        "/api/v1/properties/",
        headers={
            "Origin": "https://rentmatch-preview-123.vercel.app",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert ok_cors.headers.get("access-control-allow-origin") == "https://rentmatch-preview-123.vercel.app"

    # Unrelated Vercel app is rejected
    bad_cors = client.options(
        "/api/v1/properties/",
        headers={
            "Origin": "https://unrelated-evil.vercel.app",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert bad_cors.headers.get("access-control-allow-origin") is None

    # No duplicate DELETE routes in admin router
    delete_paths = [
        (route.path, tuple(sorted(route.methods or ())))
        for route in admin_api.router.routes
        if "DELETE" in (route.methods or ())
    ]
    assert len(delete_paths) == len(set(delete_paths))
    assert ("/users/{user_id}", ("DELETE",)) in delete_paths
    assert ("/properties/{property_id}", ("DELETE",)) in delete_paths
