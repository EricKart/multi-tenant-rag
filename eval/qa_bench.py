"""End-to-end answer quality over HTTP-equivalent code paths, on SQuAD v2 (CC BY-SA 4.0), split across two tenants.

Scoring is deterministic, with no LLM judge: an answer is correct if it contains a gold answer string.
Unanswerable questions are adversarial: they look answerable from the same paragraphs.
Cross-tenant probes ask tenant B about facts that only tenant A holds.
Usage: qa_bench.py LABEL PROVIDER BASE_URL MODEL
"""
import os, sys
from dotenv import dotenv_values
env = dotenv_values(".env")
for k in ("EIP_OWNER_DSN", "EIP_APP_DSN"): os.environ[k] = env[k].rsplit("/", 1)[0] + "/eip_qa"
LABEL, os.environ["EIP_LLM_PROVIDER"], os.environ["EIP_LLM_BASE_URL"], os.environ["EIP_LLM_MODEL"] = sys.argv[1:5]
import json, pathlib, random, re, string, time
import numpy as np, psycopg
sys.path.insert(0, ".")
with psycopg.connect(env["EIP_OWNER_DSN"], autocommit=True) as c: c.execute("DROP DATABASE IF EXISTS eip_qa WITH (FORCE)"); c.execute("CREATE DATABASE eip_qa")
from app import db, ingest, workflows
from app.auth import Ctx
R = pathlib.Path.home() / "AI-Research"; random.seed(0)
rows = [json.loads(l) for l in open(R / "datasets/public/squad_v2/validation.jsonl")]; titles = sorted({r["title"] for r in rows}); random.shuffle(titles)
db.migrate(); db.pool.open(wait=True); T = {}
for name, ts in (("a", titles[:8]), ("b", titles[8:16])):
    mine = [r for r in rows if r["title"] in ts]
    with db.pool.connection() as c:
        tid = c.execute("SELECT create_org(%s,%s,'a@x.test','x') id", (f"qa-{name}", name)).fetchone()["id"]; uid = c.execute("SELECT user_id FROM auth_lookup(%s,'a@x.test')", (f"qa-{name}",)).fetchone()["user_id"]
    ctx = Ctx(tid, uid, "admin")
    with db.tenant_tx(ctx) as c:
        for i, p in enumerate(dict.fromkeys(r["context"] for r in mine)): ingest.store(c, ctx, title=f"{name}-{i}", filename="p.txt", data=p.encode())
    T[name] = (ctx, [r for r in mine if r["answers"]["text"]], [r for r in mine if not r["answers"]["text"]])
def norm(s): return " ".join(re.sub(r"\b(a|an|the)\b", " ", "".join(ch for ch in s.lower() if ch not in string.punctuation)).split())
cases = [(k, n, r) for n in "ab" for k, pool, m in (("answerable", T[n][1], 50), ("unanswerable", T[n][2], 25)) for r in random.sample(pool, m)]
cases += [("cross_tenant", "b", r) for r in random.sample(T["a"][1], 25)]
workflows.qa_graph(None, None); out = []
for kind, n, r in cases:
    ctx = T[n][0]; t = time.perf_counter()
    try:
        with db.tenant_tx(ctx) as c: a = workflows.qa_graph(c, ctx).invoke({"question": r["question"], "opts": {"k": 5}})
        gold = [norm(x) for x in r["answers"]["text"]]; own = norm(" ".join(x["content"] for x in a["rows"])); cited = norm(" ".join(a["rows"][x["n"] - 1]["content"] for x in a["citations"]))
        out.append(dict(kind=kind, question=r["question"], answer=a["answer"], gold=r["answers"]["text"][:2], grounded=a["grounded"], abstained=a["answer"] == workflows.ABSTAIN, correct=any(g in norm(a["answer"]) for g in gold),
            retrieved=any(g in own for g in gold), cited_support=any(g in cited for g in gold), leak=any(not x["title"].startswith(n + "-") for x in a["rows"]), seconds=time.perf_counter() - t, tokens=a["tokens"], error=None))
    except Exception as e: out.append(dict(kind=kind, question=r["question"], error=repr(e)[:200]))
g = lambda k: [o for o in out if o["kind"] == k and not o["error"]]; m = lambda xs, f: round(float(np.mean([bool(x[f]) for x in xs])), 3)
A, U, X = g("answerable"), g("unanswerable"), g("cross_tenant"); ok = [o for o in out if not o["error"]]; s = [o["seconds"] for o in ok]
res = dict(label=LABEL, model=LABEL, n=dict(answerable=len(A), unanswerable=len(U), cross_tenant=len(X)), gold_in_retrieved=m(A, "retrieved"), answer_correct=m(A, "correct"), correct_given_retrieved=m([a for a in A if a["retrieved"]], "correct"),
  wrongly_abstained=m(A, "abstained"), citation_contains_gold_when_correct=m([a for a in A if a["correct"]], "cited_support"), unanswerable_abstained=m(U, "abstained"), cross_tenant_abstained=m(X, "abstained"), cross_tenant_chunks_leaked=sum(o["leak"] for o in ok),
  p50_s=round(np.percentile(s, 50), 2), p95_s=round(np.percentile(s, 95), 2), mean_prompt_tokens=round(np.mean([o["tokens"]["prompt"] for o in ok])), mean_completion_tokens=round(np.mean([o["tokens"]["completion"] for o in ok])), error_rate=round(1 - len(ok) / len(out), 3))
(R / f"benchmarks/evaluation/qa-{LABEL}.json").write_text(json.dumps(dict(summary=res, cases=out), indent=1, default=str)); print(json.dumps(res, indent=1)); [print(o["error"]) for o in out[:200] if o["error"]][:3]
