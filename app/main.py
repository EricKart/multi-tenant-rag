import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

import httpx
import psycopg
import redis
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, Response, UploadFile
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from opentelemetry import trace
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from pydantic import BaseModel, Field

from . import ingest, retrieval, workflows
from .auth import Ctx, current, login, ph, require
from .config import settings
from .db import audit, pool, tenant_tx

LATENCY = Histogram("eip_request_seconds", "Request latency", ["route", "status"], buckets=(.01, .05, .1, .25, .5, 1, 2, 5, 10, 30, 60))
TOKENS = Counter("eip_llm_tokens_total", "LLM tokens", ["kind"])
ABSTAINED = Counter("eip_answers_total", "Answers", ["grounded"])
rds = redis.Redis.from_url(settings.redis_url)

if settings.otlp_endpoint:
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    tp = TracerProvider(resource=Resource({"service.name": "eip"}))
    tp.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=settings.otlp_endpoint)))
    trace.set_tracer_provider(tp)
tracer = trace.get_tracer("eip")


@asynccontextmanager
async def lifespan(_):
    pool.open(wait=True)
    yield
    pool.close()

app = FastAPI(title="Enterprise Intelligence Platform", lifespan=lifespan)


@app.middleware("http")
async def observe(req: Request, call_next):
    t = time.perf_counter()
    res = await call_next(req)
    route = getattr(req.scope.get("route"), "path", "unmatched")
    LATENCY.labels(route, res.status_code).observe(time.perf_counter() - t)
    res.headers.update({"X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
                        "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'"})
    return res


@app.exception_handler(LookupError)
def not_found(_, e):        # an invisible document and a missing one look identical
    return JSONResponse({"detail": "not found"}, 404)


@app.exception_handler(httpx.HTTPError)
def model_down(_, e):
    return JSONResponse({"detail": "model backend unavailable"}, 503)


def hit(key, limit):
    k = f"rl:{key}:{int(time.time() // 60)}"
    p = rds.pipeline()
    p.incr(k)
    p.expire(k, 120)
    if p.execute()[0] > limit:
        raise HTTPException(429, "rate limit exceeded")


def limited(ctx: Ctx = Depends(current)):
    hit(f"u:{ctx.user_id}", settings.rate_limit_per_minute)
    return ctx


User = Annotated[Ctx, Depends(limited)]
Editor = Annotated[Ctx, Depends(require("editor"))]
Admin = Annotated[Ctx, Depends(require("admin"))]


class OrgIn(BaseModel):
    slug: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,62}$")
    name: str = Field(min_length=1, max_length=200)
    admin_email: str = Field(pattern=r"^\S+@\S+$", max_length=254)
    admin_password: str = Field(min_length=12, max_length=200)


class LoginIn(BaseModel):
    org: str = Field(max_length=63)
    email: str = Field(max_length=254)
    password: str = Field(max_length=200)


class UserIn(BaseModel):
    email: str = Field(pattern=r"^\S+@\S+$", max_length=254)
    password: str = Field(min_length=12, max_length=200)
    role: Literal["admin", "editor", "viewer"]


class AskIn(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    history: list[Annotated[str, Field(max_length=2000)]] = Field(default=[], max_length=10)
    mode: Literal["dense", "bm25", "hybrid"] | None = None
    k: int | None = Field(default=None, ge=1, le=20)
    rerank: bool | None = None
    tags: list[str] | None = None


class ConfigIn(BaseModel):
    mode: Literal["dense", "bm25", "hybrid"] = "hybrid"
    k: int = Field(default=6, ge=1, le=20)
    rerank: bool = True


class ShareIn(BaseModel):
    user_id: UUID


@app.get("/api/health")
def health():
    with pool.connection() as c:
        c.execute("SELECT 1")
    rds.ping()
    return {"status": "ok"}


@app.get("/metrics")
def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.post("/api/orgs", status_code=201)
def create_org(b: OrgIn, x_bootstrap_token: Annotated[str, Header()] = ""):
    if not secrets.compare_digest(x_bootstrap_token.encode(), settings.bootstrap_token.encode()):
        raise HTTPException(403, "invalid bootstrap token")
    try:
        with pool.connection() as c:
            return {"id": c.execute("SELECT create_org(%s,%s,%s,%s) id", (b.slug, b.name, b.admin_email, ph.hash(b.admin_password))).fetchone()["id"]}
    except psycopg.errors.UniqueViolation:
        raise HTTPException(409, "organisation already exists")


@app.post("/api/login")
def do_login(b: LoginIn, req: Request):
    hit(f"login:{req.client.host}", 30)
    hit(f"login:{b.org}:{b.email.lower()}", 10)
    return {"token": login(b.org, b.email, b.password)}


@app.get("/api/me")
def me(ctx: User):
    with tenant_tx(ctx) as c:
        t = c.execute("SELECT slug,name,config FROM tenants").fetchone()
    return {"user_id": ctx.user_id, "role": ctx.role, "tenant": t}


@app.post("/api/users", status_code=201)
def add_user(b: UserIn, ctx: Admin):
    try:
        with tenant_tx(ctx) as c:
            uid = c.execute("INSERT INTO users (tenant_id,email,password_hash,role) VALUES (%s,%s,%s,%s) RETURNING id",
                            (ctx.tenant_id, b.email.lower(), ph.hash(b.password), b.role)).fetchone()["id"]
            audit(c, ctx, "user.create", user_id=uid, role=b.role)
        return {"id": uid}
    except psycopg.errors.UniqueViolation:
        raise HTTPException(409, "user already exists")


@app.get("/api/users")
def users(ctx: Admin):
    with tenant_tx(ctx) as c:
        return c.execute("SELECT id,email,role,active FROM users ORDER BY email").fetchall()


@app.delete("/api/users/{uid}", status_code=204)
def deactivate(uid: UUID, ctx: Admin):
    if uid == ctx.user_id:
        raise HTTPException(400, "cannot deactivate yourself")
    with tenant_tx(ctx) as c:
        if not c.execute("UPDATE users SET active=false WHERE id=%s", (uid,)).rowcount:
            raise LookupError
        audit(c, ctx, "user.deactivate", user_id=uid)


@app.put("/api/config")
def set_config(b: ConfigIn, ctx: Admin):
    with tenant_tx(ctx) as c:
        c.execute("UPDATE tenants SET config=%s WHERE id=%s", (b.model_dump_json(), ctx.tenant_id))
        audit(c, ctx, "tenant.config", **b.model_dump())
    return b


@app.get("/api/audit")
def read_audit(ctx: Admin, limit: int = 100):
    with tenant_tx(ctx) as c:
        return c.execute("SELECT at,user_id,action,detail FROM audit_log ORDER BY id DESC LIMIT %s", (max(1, min(limit, 500)),)).fetchall()


def _store(ctx, **kw):
    try:
        with tenant_tx(ctx) as c:
            doc, version, ids, vecs = ingest.store(c, ctx, **kw)
            if settings.vector_store == "qdrant":
                retrieval.qdrant_delete(ctx, doc)
                retrieval.qdrant_upsert(ctx, doc, ids, vecs)
    except LookupError:
        raise
    except psycopg.Error:
        raise
    except Exception as e:      # parsers raise many types on malformed files
        raise HTTPException(422, f"could not process file: {type(e).__name__}: {str(e)[:150]}")
    return {"id": doc, "version": version, "chunks": len(ids)}


@app.post("/api/documents", status_code=201)
def upload(ctx: Editor, file: UploadFile = File(), title: str = Form("", max_length=300),
           visibility: Literal["tenant", "restricted"] = Form("tenant"), tags: str = Form("", max_length=500)):
    data = file.file.read(settings.max_upload_bytes + 1)
    if len(data) > settings.max_upload_bytes:
        raise HTTPException(413, "file too large")
    name = Path(file.filename or "upload").name
    return _store(ctx, title=title or name, filename=name, data=data, visibility=visibility,
                  tags=[t.strip() for t in tags.split(",") if t.strip()])


def _writable(c, ctx, doc):
    d = c.execute("SELECT owner_id FROM documents WHERE id=%s", (doc,)).fetchone()
    if not d:
        raise LookupError
    if ctx.role != "admin" and d["owner_id"] != ctx.user_id:
        raise HTTPException(403, "only the owner or an admin can change this document")


@app.post("/api/documents/{doc}/versions", status_code=201)
def new_version(doc: UUID, ctx: Editor, file: UploadFile = File()):
    data = file.file.read(settings.max_upload_bytes + 1)
    if len(data) > settings.max_upload_bytes:
        raise HTTPException(413, "file too large")
    with tenant_tx(ctx) as c:
        _writable(c, ctx, doc)
    return _store(ctx, title="", filename=Path(file.filename or "upload").name, data=data, document_id=doc)


@app.get("/api/documents")
def documents(ctx: User):
    with tenant_tx(ctx) as c:
        return c.execute("SELECT id,title,visibility,tags,current_version,owner_id,created_at FROM documents ORDER BY created_at DESC LIMIT 500").fetchall()


@app.get("/api/documents/{doc}/versions")
def versions(doc: UUID, ctx: User):
    with tenant_tx(ctx) as c:
        rows = c.execute("SELECT version,filename,sha256,metadata,created_at FROM document_versions WHERE document_id=%s ORDER BY version DESC", (doc,)).fetchall()
    if not rows:
        raise LookupError
    return rows


@app.delete("/api/documents/{doc}", status_code=204)
def delete(doc: UUID, ctx: Editor):
    with tenant_tx(ctx) as c:
        _writable(c, ctx, doc)
        c.execute("DELETE FROM documents WHERE id=%s", (doc,))
        if settings.vector_store == "qdrant":
            retrieval.qdrant_delete(ctx, doc)
        audit(c, ctx, "document.delete", document_id=doc)


@app.post("/api/documents/{doc}/share", status_code=204)
def share(doc: UUID, b: ShareIn, ctx: Editor):
    with tenant_tx(ctx) as c:
        _writable(c, ctx, doc)
        if not c.execute("SELECT 1 FROM users WHERE id=%s", (b.user_id,)).fetchone():
            raise LookupError
        c.execute("INSERT INTO document_acl VALUES (%s,%s,%s) ON CONFLICT DO NOTHING", (ctx.tenant_id, doc, b.user_id))
        audit(c, ctx, "document.share", document_id=doc, with_user=b.user_id)


def _opts(c, b: AskIn):
    o = ConfigIn(**(c.execute("SELECT config FROM tenants").fetchone()["config"] or {})).model_dump()
    o |= {k: v for k, v in b.model_dump(include={"mode", "k", "rerank", "tags"}).items() if v is not None}
    return o


@app.post("/api/search")
def search(b: AskIn, ctx: User):
    with tenant_tx(ctx) as c, tracer.start_as_current_span("search"):
        rows = retrieval.retrieve(c, ctx, b.question, **_opts(c, b))
        audit(c, ctx, "search", results=len(rows))
    return rows


@app.post("/api/ask")
def ask(b: AskIn, ctx: User):
    t = time.perf_counter()
    with tenant_tx(ctx) as c, tracer.start_as_current_span("ask") as span:
        out = workflows.qa_graph(c, ctx).invoke({"question": b.question, "history": b.history, "opts": _opts(c, b)})
        tok = out.get("tokens") or {"prompt": 0, "completion": 0}
        ms = round((time.perf_counter() - t) * 1000)
        # Question text is left out of traces and audit rows because it may be sensitive.
        audit(c, ctx, "ask", grounded=out["grounded"], latency_ms=ms, tokens=tok, documents=[x["document_id"] for x in out["citations"]])
        span.set_attributes({"llm.model_name": settings.llm_model, "llm.token_count.prompt": tok["prompt"],
                             "llm.token_count.completion": tok["completion"], "eip.grounded": out["grounded"]})
    for kind, n in tok.items():
        TOKENS.labels(kind).inc(n)
    ABSTAINED.labels(str(out["grounded"]).lower()).inc()
    return {k: out.get(k) for k in ("answer", "citations", "grounded", "query")} | {"tokens": tok, "latency_ms": ms}


@app.post("/api/research")
def do_research(b: AskIn, ctx: User):
    with tenant_tx(ctx) as c:
        out = workflows.research(c, ctx, b.question)
        audit(c, ctx, "research", queries=len(out["queries"]))
    return out


@app.post("/api/documents/{doc}/{action}")
def doc_workflow(doc: UUID, action: Literal["summarize", "extract"], ctx: User):
    with tenant_tx(ctx) as c:
        out = {"summary": workflows.summarize(c, doc)} if action == "summarize" else workflows.extract(c, doc)
        audit(c, ctx, f"document.{action}", document_id=doc)
    return out


ui = Path(__file__).parent.parent / "web" / "dist"
if ui.exists():
    app.mount("/", StaticFiles(directory=ui, html=True))
