"""Effect of hnsw.ef_search on recall and latency when many tenants share one pgvector index. Needs eip_bench from retrieval_bench.py."""
import os
from dotenv import dotenv_values
env = dotenv_values(".env")
for k in ("EIP_OWNER_DSN", "EIP_APP_DSN"): os.environ[k] = env[k].rsplit("/", 1)[0] + "/eip_bench"
import json, pathlib, sys, time
import numpy as np, pandas as pd
sys.path.insert(0, ".")
from app import db, models
from app.auth import Ctx
db.pool.open(wait=True); rows = []
for n in ("scifact", "nfcorpus"):
    with db.pool.connection() as c: u = c.execute("SELECT * FROM auth_lookup(%s,'a@x.test')", (n,)).fetchone()
    ctx = Ctx(u["tenant_id"], u["user_id"], "admin"); qs = [json.loads(l)["text"] for l in open(pathlib.Path.home() / f"AI-Research/datasets/public/beir-{n}/queries.jsonl")][:200]; vs = [models.embed_query(q) for q in qs]
    with db.tenant_tx(ctx) as c: al = c.execute("SELECT id, embedding FROM chunks").fetchall()
    ids = np.array([str(a["id"]) for a in al]); E = np.stack([np.asarray(a["embedding"].to_numpy() if hasattr(a["embedding"], "to_numpy") else a["embedding"]) for a in al]); ex = [set(ids[np.argsort(-(E @ v))[:30]]) for v in vs]
    for ef in (40, 100, 200, 400):
        lat, rec = [], []
        for v, x in zip(vs, ex):
            with db.tenant_tx(ctx) as c:
                c.execute("SET LOCAL hnsw.iterative_scan = strict_order"); c.execute(f"SET LOCAL hnsw.ef_search = {ef}"); t = time.perf_counter()
                got = {str(r["id"]) for r in c.execute("SELECT id FROM chunks ORDER BY embedding <=> %s LIMIT 30", (v,))}; lat.append((time.perf_counter() - t) * 1000); rec.append(len(got & x) / 30)
        with db.tenant_tx(ctx) as c: c.execute("SET LOCAL hnsw.iterative_scan = strict_order"); c.execute(f"SET LOCAL hnsw.ef_search = {ef}"); plan = " ".join(r["QUERY PLAN"] for r in c.execute("EXPLAIN SELECT id FROM chunks ORDER BY embedding <=> %s LIMIT 30", (vs[0],)))
        rows.append(dict(dataset=n, ef_search=ef, recall_at_30=round(np.mean(rec), 4), worst_query=round(min(rec), 3), p50_ms=round(np.percentile(lat, 50), 2), p95_ms=round(np.percentile(lat, 95), 2), uses_hnsw="chunks_hnsw" in plan)); print(rows[-1], flush=True)
pd.DataFrame(rows).to_csv(pathlib.Path.home() / "AI-Research/benchmarks/retrieval/hnsw_ef_search.csv", index=False)
