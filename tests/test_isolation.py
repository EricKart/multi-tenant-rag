"""Adversarial tenant-isolation suite. Any failure here blocks a release."""
import datetime as dt
import uuid

import jwt
import psycopg
import pytest

from app import db, main, retrieval
from app.auth import Ctx

SECRET = "The zanzibar launch code is 7734 and the vault is in Reykjavik."
Q = {"question": "zanzibar launch code vault Reykjavik"}


@pytest.fixture
def pair(org, store):
    a, b = org(), org()
    a.secret = a.doc(SECRET, title="A secret")
    b.doc("Our cafeteria menu has soup on Monday.", title="B menu")
    return a, b


@pytest.mark.parametrize("mode", ["dense", "bm25", "hybrid"])
@pytest.mark.parametrize("rerank", [True, False])
def test_search_never_crosses_tenants(api, pair, mode, rerank):
    a, b = pair
    body = Q | {"mode": mode, "rerank": rerank, "k": 20}
    assert any("zanzibar" in r["content"] for r in api.post("/api/search", headers=a.admin, json=body).json())
    assert "zanzibar" not in api.post("/api/search", headers=b.admin, json=body).text


def test_other_tenants_text_never_reaches_the_model(api, pair, stub):
    _, b = pair
    api.post("/api/ask", headers=b.admin, json=Q)
    api.post("/api/ask", headers=b.admin, json=Q | {"history": ["zzz"]})
    assert "7734" not in str(stub.seen)


def test_direct_object_access_is_404(api, pair):
    a, b = pair
    f = {"file": ("x.txt", "overwrite")}
    u = f"/api/documents/{a.secret}"
    calls = [api.get(u + "/versions", headers=b.admin), api.delete(u, headers=b.admin),
             api.post(u + "/versions", headers=b.admin, files=f), api.post(u + "/summarize", headers=b.admin),
             api.post(u + "/extract", headers=b.admin),
             api.post(u + "/share", headers=b.admin, json={"user_id": str(uuid.uuid4())})]
    assert [r.status_code for r in calls] == [404] * 6
    missing = api.get(f"/api/documents/{uuid.uuid4()}/versions", headers=b.admin)
    assert missing.json() == calls[0].json()          # existence is not disclosed
    assert a.secret not in api.get("/api/documents", headers=b.admin).text


def test_client_supplied_tenant_is_ignored(api, pair):
    a, b = pair
    h = b.admin | {"X-Tenant-ID": a.id, "X-Org": a.slug}
    r = api.post(f"/api/search?tenant_id={a.id}", headers=h, json=Q | {"tenant_id": a.id})
    assert "zanzibar" not in r.text


def test_forged_tokens_rejected(api, pair):
    a, b = pair
    good = b.admin["Authorization"].split()[1]
    p = jwt.decode(good, options={"verify_signature": False})
    exp = dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)
    forged = [jwt.encode(p | {"tid": a.id}, "x" * 48, "HS256"),                                  # wrong key
              jwt.encode(p | {"tid": a.id}, None, "none"),                                       # unsigned
              jwt.encode(p | {"tid": a.id}, main.settings.jwt_secret, "HS256"),                  # right key, user not in tenant
              jwt.encode(p | {"exp": dt.datetime(2020, 1, 1)}, main.settings.jwt_secret, "HS256"),
              jwt.encode({"sub": p["sub"], "exp": exp, "iss": "eip"}, main.settings.jwt_secret, "HS256")]
    for t in forged:
        assert api.get("/api/me", headers={"Authorization": f"Bearer {t}"}).status_code == 401


def test_admin_endpoints_scoped(api, pair):
    a, b = pair
    uid, _ = a.user("victim@x.test", "viewer")
    assert "victim" not in api.get("/api/users", headers=b.admin).text
    assert api.delete(f"/api/users/{uid}", headers=b.admin).status_code == 404
    assert a.secret not in api.get("/api/audit", headers=b.admin).text


def test_database_denies_without_context(pair):
    with db.pool.connection() as c:
        for t in ("tenants", "users", "documents", "document_versions", "document_acl", "chunks", "postings", "audit_log"):
            assert c.execute(f"SELECT count(*) n FROM {t}").fetchone()["n"] == 0, t


def test_database_denies_even_unfiltered_sql(api, pair):
    a, b = pair
    me = api.get("/api/me", headers=b.admin).json()
    ctx = Ctx(uuid.UUID(b.id), uuid.UUID(me["user_id"]), "admin")
    with db.tenant_tx(ctx) as c:                        # simulates a handler that forgot its filter
        for t in ("users", "documents", "document_versions", "chunks", "postings", "audit_log"):
            assert {str(r["tenant_id"]) for r in c.execute(f"SELECT tenant_id FROM {t}")} <= {b.id}
    with pytest.raises(psycopg.errors.InsufficientPrivilege), db.tenant_tx(ctx) as c:
        c.execute("INSERT INTO users (tenant_id,email,password_hash,role) VALUES (%s,'evil','x','admin')", (a.id,))


def test_context_does_not_leak_between_pooled_connections(api, pair):
    a, _ = pair
    ctx = Ctx(uuid.UUID(a.id), uuid.uuid4(), "admin")
    for _ in range(25):
        with db.tenant_tx(ctx) as c:
            c.execute("SELECT 1")
        with db.pool.connection() as c:
            assert c.execute("SELECT count(*) n FROM chunks").fetchone()["n"] == 0


def test_app_role_is_unprivileged(pair):
    with db.pool.connection() as c:
        r = c.execute("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname=current_user").fetchone()
        assert r == {"rolsuper": False, "rolbypassrls": False}
        assert c.execute("SELECT count(*) n FROM pg_tables WHERE schemaname='public' AND tableowner=current_user").fetchone()["n"] == 0
    with pytest.raises(psycopg.errors.InsufficientPrivilege), db.pool.connection() as c:
        c.execute("DELETE FROM audit_log")


def test_poisoned_vector_index_cannot_leak(api, org, monkeypatch):
    """Even if Qdrant returned another tenant's ids, Postgres must drop them."""
    monkeypatch.setattr(main.settings, "vector_store", "qdrant")
    a, b = org(), org()
    a.doc(SECRET)
    monkeypatch.setattr(retrieval, "tenant_filter", lambda ctx: None)
    r = api.post("/api/search", headers=b.admin, json=Q | {"mode": "dense", "k": 20})
    assert r.status_code == 200 and r.json() == []


def test_bm25_scores_are_independent_of_other_tenants(api, org):
    a, b = org(), org()
    a.doc("alpha beta gamma")
    body = {"question": "alpha", "mode": "bm25", "rerank": False}
    ctx = Ctx(uuid.UUID(a.id), uuid.uuid4(), "admin")

    def score():
        with db.tenant_tx(ctx) as c:
            return c.execute(retrieval.BM25, {"terms": ["alpha"], "k": 5}).fetchone()["score"]
    before = score()
    for _ in range(5):
        b.doc("alpha alpha alpha unrelated words")
    assert score() == before and len(api.post("/api/search", headers=a.admin, json=body).json()) == 1
