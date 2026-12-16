"""End-to-end check against a running server and a real model. Creates two throwaway organisations and deletes them afterwards.

Run: uv run python eval/smoke_live.py
"""
import os
import secrets
import sys

import httpx
import psycopg
from dotenv import dotenv_values

env = dotenv_values(".env")
api = httpx.Client(base_url=os.environ.get("EIP_URL", "http://127.0.0.1:8080") + "/api", timeout=200)
slugs, failed = [], 0


def org(text):
    slug, pw = "smoke-" + secrets.token_hex(4), secrets.token_hex(12)
    api.post("/orgs", headers={"X-Bootstrap-Token": env["EIP_BOOTSTRAP_TOKEN"]},
             json={"slug": slug, "name": slug, "admin_email": "a@x.test", "admin_password": pw}).raise_for_status()
    slugs.append(slug)
    h = {"Authorization": "Bearer " + api.post("/login", json={"org": slug, "email": "a@x.test", "password": pw}).json()["token"]}
    r = api.post("/documents", headers=h, files={"file": ("policy.txt", text)})
    r.raise_for_status()
    return h, r.json()["id"]


def check(name, ok, shown):
    global failed
    failed += not ok
    print("PASS" if ok else "FAIL", name, "|", str(shown)[:260].replace("\n", " "))


try:
    a, doc = org("Every employee at Acme gets 24 days of paid leave each year. Unused leave up to 10 days carries over.")
    b, _ = org("Globex refunds hotel costs up to 5000 rupees per night.")
    ask = lambda h, q, path="/ask", **k: api.post(path, headers=h, json={"question": q, **k}).json()
    r = ask(a, "How much vacation can I take?")
    check("answers with a source", "24" in r["answer"] and r["grounded"], f"{r['answer']} ({r['latency_ms']} ms)")
    r = ask(b, "How many days of paid leave does Acme give?")
    check("other company gets nothing", "24" not in r["answer"] and not r["grounded"], r["answer"])
    r = ask(a, "What is the CEO's phone number?")
    check("says it does not know", not r["grounded"], r["answer"])
    r = ask(a, "And how much carries over?", history=["How many leave days do I get?", "24 days [1]."])
    check("follow-up question", "10" in r["answer"], f"{r['answer']} | searched: {r['query']}")
    r = ask(a, "How much leave is there and how much carries over?", "/research")
    check("multi-step research", "24" in r["answer"] and "10" in r["answer"], r["answer"])
    r = api.post(f"/documents/{doc}/summarize", headers=a).json()
    invented = [w for w in ("forfeit", "lost", "expire", "ensure", "lapse") if w in r.get("summary", "").lower()]
    check("summary adds nothing", "24" in r.get("summary", "") and not invented, r)
    r = api.post(f"/documents/{doc}/extract", headers=a).json()
    check("fact extraction", bool(r.get("entities")), r)
finally:
    with psycopg.connect(env["EIP_OWNER_DSN"]) as c:
        c.execute("DELETE FROM documents WHERE tenant_id IN (SELECT id FROM tenants WHERE slug = ANY(%s))", (slugs,))
        c.execute("DELETE FROM audit_log WHERE tenant_id IN (SELECT id FROM tenants WHERE slug = ANY(%s))", (slugs,))
        c.execute("DELETE FROM tenants WHERE slug = ANY(%s)", (slugs,))
sys.exit(failed)
