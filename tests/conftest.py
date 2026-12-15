"""Tests run on a throwaway database. The LLM is stubbed; embeddings, reranker and databases are real."""
import os
import uuid
from types import SimpleNamespace

import psycopg
import pytest
from dotenv import dotenv_values

env = dotenv_values(".env")
for k in ("EIP_OWNER_DSN", "EIP_APP_DSN"):
    os.environ[k] = env[k].rsplit("/", 1)[0] + "/eip_test"
os.environ["EIP_REDIS_URL"] = env["EIP_REDIS_URL"].rsplit("/", 1)[0] + "/9"
os.environ["EIP_RATE_LIMIT_PER_MINUTE"] = "100000"

with psycopg.connect(env["EIP_OWNER_DSN"], autocommit=True) as c:
    c.execute("DROP DATABASE IF EXISTS eip_test WITH (FORCE)")
    c.execute("CREATE DATABASE eip_test")

from fastapi.testclient import TestClient  # noqa: E402
from app import db, main, models, retrieval, workflows  # noqa: E402

db.migrate()
retrieval.COLLECTION = "chunks_test"
PW = "correct-horse-battery"


class StubLLM:
    reply = "Stub answer [1]."
    seen = []

    def complete(self, messages, max_tokens=0, schema=None):
        StubLLM.seen.append(messages)
        return models.Completion(self.reply, 10, 5)


@pytest.fixture(scope="session")
def api():
    main.rds.flushdb()
    with TestClient(main.app) as c:
        yield c


@pytest.fixture(autouse=True)
def stub(monkeypatch):
    StubLLM.seen = []
    StubLLM.reply = "Stub answer [1]."
    monkeypatch.setattr(workflows, "llm", lambda: StubLLM())
    monkeypatch.setattr(main, "hit", lambda *a: None)
    return StubLLM


@pytest.fixture(params=["pgvector", "qdrant"])
def store(request, monkeypatch):
    monkeypatch.setattr(main.settings, "vector_store", request.param)
    return request.param


@pytest.fixture
def org(api):
    def make():
        slug = "t" + uuid.uuid4().hex[:10]
        r = api.post("/api/orgs", headers={"X-Bootstrap-Token": main.settings.bootstrap_token},
                     json={"slug": slug, "name": slug, "admin_email": "a@x.test", "admin_password": PW})
        assert r.status_code == 201, r.text
        o = SimpleNamespace(id=r.json()["id"], slug=slug)

        def login(email="a@x.test"):
            return {"Authorization": "Bearer " + api.post("/api/login", json={"org": slug, "email": email, "password": PW}).json()["token"]}

        def user(email, role):
            uid = api.post("/api/users", headers=o.admin, json={"email": email, "password": PW, "role": role}).json()["id"]
            return uid, login(email)

        def doc(text, headers=None, name="d.txt", **form):
            r = api.post("/api/documents", headers=headers or o.admin, files={"file": (name, text)}, data=form)
            assert r.status_code == 201, r.text
            return r.json()["id"]
        o.admin, o.user, o.doc, o.login = login(), user, doc, login
        return o
    return make
