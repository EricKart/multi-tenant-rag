"""Retrieval benchmark on BEIR SciFact and NFCorpus, one tenant each, through the application's own code path.

Relevance labels are human judgements published with the datasets. Chunk rankings are collapsed to
document rankings by each document's best chunk. Differences carry paired bootstrap 95% intervals.
"""
import os
from dotenv import dotenv_values
env = dotenv_values(".env")
for k in ("EIP_OWNER_DSN", "EIP_APP_DSN"):
    os.environ[k] = env[k].rsplit("/", 1)[0] + "/eip_bench"
import json, pathlib, sys, time, uuid
from collections import Counter
import numpy as np, pandas as pd, psycopg
from pgvector.psycopg import register_vector
from huggingface_hub import HfApi, snapshot_download
sys.path.insert(0, ".")
with psycopg.connect(env["EIP_OWNER_DSN"], autocommit=True) as c:
    c.execute("DROP DATABASE IF EXISTS eip_bench WITH (FORCE)"); c.execute("CREATE DATABASE eip_bench")
from app import db, ingest, models, retrieval
from app.auth import Ctx
from app.config import settings, MODELS
OUT = pathlib.Path.home() / "AI-Research/benchmarks/retrieval"
DATA = pathlib.Path.home() / "AI-Research/datasets/public"
K, rng = 10, np.random.default_rng(0)

def load(name):
    d = DATA / f"beir-{name}"
    rev = HfApi(token=False).dataset_info(f"mteb/{name}").sha
    snapshot_download(f"mteb/{name}", repo_type="dataset", revision=rev, local_dir=d, token=False)
    def read(stem):
        f = [p for p in d.rglob("*") if p.suffix in (".parquet", ".jsonl") and stem in str(p.relative_to(d)) and ".cache" not in str(p)]
        assert f, (stem, list(d.rglob("*")))
        return pd.concat([pd.read_parquet(p) if p.suffix == ".parquet" else pd.read_json(p, lines=True, dtype={"_id": str, "query-id": str, "corpus-id": str}) for p in f])
    corpus, queries, q = read("corpus"), read("queries"), read("test")
    qrels = {}
    for a, b, s in zip(q["query-id"].astype(str), q["corpus-id"].astype(str), q["score"]):
        if s > 0: qrels.setdefault(a, {})[b] = int(s)
    docs = {str(i): f"{t or ''}. {x}".strip() for i, t, x in zip(corpus["_id"], corpus["title"], corpus["text"])}
    qs = {str(i): t for i, t in zip(queries["_id"], queries["text"]) if str(i) in qrels}
    return docs, qs, qrels, rev

def score(ranked, rel):
    g = [rel.get(d, 0) for d in ranked[:K]]
    dcg = sum((2**x - 1) / np.log2(i + 2) for i, x in enumerate(g))
    ideal = sum((2**x - 1) / np.log2(i + 2) for i, x in enumerate(sorted(rel.values(), reverse=True)[:K]))
    hits = [x > 0 for x in g]
    return dict(ndcg=dcg / ideal, recall=sum(hits) / len(rel), precision=sum(hits) / K, mrr=next((1 / (i + 1) for i, h in enumerate(hits) if h), 0))

def collapse(seq):
    return list(dict.fromkeys(seq))

def boot(a, b):
    d = np.array(a) - np.array(b)
    m = d[rng.integers(0, len(d), (5000, len(d)))].mean(1)
    return [round(float(x), 4) for x in (d.mean(), *np.percentile(m, [2.5, 97.5]))]

results, per_q, meta = [], {}, {}
def record(exp, ds, variant, rows, lat=None):
    df = pd.DataFrame(rows)
    per_q[(exp, ds, variant)] = df.ndcg.tolist()
    r = dict(experiment=exp, dataset=ds, variant=variant, queries=len(df), **{f"{m}@10": round(df[m].mean(), 4) for m in df})
    if lat: r |= dict(p50_ms=round(np.percentile(lat, 50), 1), p95_ms=round(np.percentile(lat, 95), 1))
    results.append(r); print(r, flush=True)

db.migrate(); db.pool.open(wait=True)
retrieval.COLLECTION = "chunks_bench"
if retrieval.QdrantClient(url=settings.qdrant_url, api_key=settings.qdrant_api_key).collection_exists("chunks_bench"):
    retrieval.QdrantClient(url=settings.qdrant_url, api_key=settings.qdrant_api_key).delete_collection("chunks_bench")
sets = {n: load(n) for n in ("scifact", "nfcorpus")}
ctxs, doc_of, vecs = {}, {}, {}

for n, (docs, qs, qrels, rev) in sets.items():
    with db.pool.connection() as c:
        tid = c.execute("SELECT create_org(%s,%s,%s,'x') id", (n, n, "a@x.test")).fetchone()["id"]
        uid = c.execute("SELECT user_id FROM auth_lookup(%s,%s)", (n, "a@x.test")).fetchone()["user_id"]
    ctx = ctxs[n] = Ctx(tid, uid, "admin")
    ids = list(docs); ch = [(d, i, p) for d in ids for i, p in enumerate(ingest.chunk(docs[d]))]
    t = time.perf_counter(); v = models.embed_documents([p for *_, p in ch]); t = time.perf_counter() - t
    meta[n] = dict(revision=rev, documents=len(docs), queries=len(qs), chunks=len(ch), embed_seconds=round(t, 1))
    print(meta[n], flush=True)
    # Bulk load as the owner: Postgres refuses COPY for a role under row-level security. Queries use eip_app.
    with psycopg.connect(os.environ["EIP_OWNER_DSN"]) as c:
        register_vector(c)
        did = {d: uuid.uuid4() for d in ids}; cids = [uuid.uuid4() for _ in ch]
        tfs = [Counter(ingest.terms(p)) for *_, p in ch]
        with c.cursor().copy("COPY documents (id,tenant_id,owner_id,title) FROM STDIN") as cp:
            for d in ids: cp.write_row((did[d], tid, uid, d))
        with c.cursor().copy("COPY chunks (id,tenant_id,document_id,version,ordinal,content,n_terms,embedding) FROM STDIN WITH (FORMAT BINARY)") as cp:
            cp.set_types(["uuid", "uuid", "uuid", "int4", "int4", "text", "int4", "vector"])
            for cid, (d, i, p), tf, x in zip(cids, ch, tfs, v): cp.write_row((cid, tid, did[d], 1, i, p, sum(tf.values()), x))
        with c.cursor().copy("COPY postings (tenant_id,term,chunk_id,tf) FROM STDIN") as cp:
            for cid, tf in zip(cids, tfs):
                for w, f in tf.items(): cp.write_row((tid, w, cid, f))
    for i in range(0, len(ch), 500):
        retrieval.qdrant().upsert("chunks_bench", [retrieval.q.PointStruct(id=str(cids[j]), vector=v[j].tolist(), payload={"tenant_id": str(tid), "document_id": str(did[ch[j][0]])}) for j in range(i, min(i + 500, len(ch)))], wait=True)
    doc_of[n] = {str(c): d for c, (d, *_) in zip(cids, ch)}; vecs[n] = (cids, v)
with psycopg.connect(os.environ["EIP_OWNER_DSN"], autocommit=True) as c: c.execute("VACUUM ANALYZE")

leaks = checked = 0
for n, (docs, qs, qrels, _) in sets.items():
    ctx = ctxs[n]; models.embed_query("warm"); models.rerank_scores("warm", ["x"] * 30)
    # A. retrieval mode and reranking, pgvector
    for mode in ("bm25", "dense", "hybrid"):
        for rr in (False, True):
            rows, lat = [], []
            for qid, text in qs.items():
                t = time.perf_counter()
                with db.tenant_tx(ctx) as c: out = retrieval.retrieve(c, ctx, text, mode=mode, k=30, rerank=rr, pool=30)
                lat.append((time.perf_counter() - t) * 1000)
                leaks += sum(str(r["id"]) not in doc_of[n] for r in out); checked += len(out)
                rows.append(score(collapse(r["title"] for r in out), qrels[qid]))
            record("mode", n, mode + ("+rerank" if rr else ""), rows, lat)
    # B. vector store: same vectors, recall against exact search
    cids, v = vecs[n]
    for st in ("pgvector", "qdrant"):
        settings.vector_store = st; rows, lat, rec = [], [], []
        for qid, text in qs.items():
            qv = models.embed_query(text); orig, retrieval.embed_query = retrieval.embed_query, lambda _: qv
            t = time.perf_counter()
            with db.tenant_tx(ctx) as c: got = retrieval.dense(c, ctx, text, 30)
            lat.append((time.perf_counter() - t) * 1000); retrieval.embed_query = orig
            leaks += sum(g not in doc_of[n] for g in got); checked += len(got)
            exact = {str(cids[i]) for i in np.argsort(-(v @ qv))[:30]}
            rec.append(len(exact & set(got)) / 30); rows.append(score(collapse(doc_of[n][g] for g in got), qrels[qid]))
        record("store", n, st, rows, lat); results[-1]["ann_recall@30"] = round(float(np.mean(rec)), 4); print("  ann recall", results[-1]["ann_recall@30"])
    settings.vector_store = "pgvector"

# C. embedding models and D. chunking: exact search, so index effects are excluded
from sentence_transformers import SentenceTransformer
def exact(exp, n, label, owners, dv, qv):
    docs, qs, qrels, _ = sets[n]
    record(exp, n, label, [score(collapse(owners[i] for i in np.argsort(-(dv @ x))[:100]), qrels[q]) for q, x in zip(qs, qv)])
bge = models.embedder()
for n, (docs, qs, *_ ) in sets.items():
    qv = bge.encode([settings.query_prefix + x for x in qs.values()], normalize_embeddings=True)
    for strat, size, ov in (("fixed", 64, 10), ("sentence", 64, 10), ("fixed", 180, 30), ("sentence", 180, 30), ("sentence", 350, 0)):
        ch = [(d, p) for d, t in docs.items() for p in ingest.chunk(t, strat, size, ov)]
        exact("chunking", n, f"{strat}-{size}w", [d for d, _ in ch], bge.encode([p for _, p in ch], normalize_embeddings=True, batch_size=64), qv)
qw = SentenceTransformer(str(MODELS / "embedding-models/Qwen--Qwen3-Embedding-0.6B"), device=models.DEVICE, model_kwargs={"dtype": "float16"}); qw.max_seq_length = 512
for n, (docs, qs, *_ ) in sets.items():
    ch = [(d, p) for d, t in docs.items() for p in ingest.chunk(t)]; own = [d for d, _ in ch]; txt = [p for _, p in ch]
    for label, m, qenc in (("bge-small-en-v1.5", bge, lambda x: bge.encode([settings.query_prefix + y for y in x], normalize_embeddings=True)),
                           ("Qwen3-Embedding-0.6B", qw, lambda x: qw.encode(x, prompt_name="query", normalize_embeddings=True, batch_size=16))):
        t = time.perf_counter(); dv = m.encode(txt, normalize_embeddings=True, batch_size=16); t = time.perf_counter() - t
        exact("embedding", n, label, own, dv, qenc(list(qs.values()))); results[-1] |= dict(dim=dv.shape[1], chunks_per_s=round(len(txt) / t, 1)); print("  ", results[-1]["chunks_per_s"], "chunks/s")

cmp = []
for n in sets:
    for exp, a, b in (("mode", "dense", "bm25"), ("mode", "hybrid", "dense"), ("mode", "hybrid+rerank", "hybrid"), ("embedding", "Qwen3-Embedding-0.6B", "bge-small-en-v1.5"),
                      ("chunking", "sentence-64w", "fixed-64w"), ("chunking", "sentence-180w", "sentence-64w"), ("chunking", "sentence-180w", "fixed-180w"), ("store", "qdrant", "pgvector")):
        m, lo, hi = boot(per_q[(exp, n, a)], per_q[(exp, n, b)])
        cmp.append(dict(dataset=n, a=a, b=b, ndcg_diff=m, ci_low=lo, ci_high=hi, distinguishable=lo > 0 or hi < 0))
pd.DataFrame(results).to_csv(OUT / "results.csv", index=False); pd.DataFrame(cmp).to_csv(OUT / "comparisons.csv", index=False)
(OUT / "run.json").write_text(json.dumps(dict(date=time.strftime("%F"), datasets=meta, isolation=dict(results_checked=checked, cross_tenant=leaks), config=settings.model_dump(include={"embedding_model", "reranker_model", "chunk_words", "chunk_overlap"})), indent=1).replace(str(pathlib.Path.home()), "~"))
print(pd.DataFrame(cmp).to_string()); print("isolation", leaks, "of", checked)
