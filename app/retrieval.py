"""Dense, BM25, hybrid (reciprocal rank fusion) and reranked retrieval.

Every path ends in a Postgres read under the caller's row-level security, so that read,
not the vector index, is the authority on what the caller may see.
"""
from functools import lru_cache

from qdrant_client import QdrantClient, models as q

from .config import settings
from .ingest import terms
from .models import embed_query, rerank_scores

COLLECTION = "chunks"
HYDRATE = """SELECT c.id, c.document_id, d.title, c.version, c.ordinal, c.content
             FROM chunks c JOIN documents d ON d.id=c.document_id WHERE c.id = ANY(%s)
             AND (%s::text[] IS NULL OR d.tags && %s::text[])"""
BM25 = """
WITH stats AS (SELECT count(*)::float n, avg(n_terms)::float avgdl FROM chunks),
hits AS (SELECT p.term, p.tf, c.id, c.n_terms FROM postings p JOIN chunks c ON c.id=p.chunk_id WHERE p.term = ANY(%(terms)s)),
df AS (SELECT term, count(*)::float df FROM hits GROUP BY term)
SELECT h.id, sum(ln(1+(s.n-df.df+0.5)/(df.df+0.5)) * h.tf*2.2/(h.tf+1.2*(0.25+0.75*h.n_terms/s.avgdl))) score
FROM hits h JOIN df USING (term) CROSS JOIN stats s GROUP BY h.id ORDER BY score DESC, h.id LIMIT %(k)s"""


@lru_cache
def qdrant():
    c = QdrantClient(url=settings.qdrant_url, api_key=settings.qdrant_api_key)
    if not c.collection_exists(COLLECTION):
        c.create_collection(COLLECTION, vectors_config=q.VectorParams(size=settings.embedding_dim, distance=q.Distance.COSINE),
                            hnsw_config=q.HnswConfigDiff(m=0, payload_m=16))   # one graph per tenant
        c.create_payload_index(COLLECTION, "tenant_id", q.KeywordIndexParams(type="keyword", is_tenant=True))
        c.create_payload_index(COLLECTION, "document_id", "keyword")
    return c


def tenant_filter(ctx):
    return q.Filter(must=[q.FieldCondition(key="tenant_id", match=q.MatchValue(value=str(ctx.tenant_id)))])


def qdrant_delete(ctx, document_id):
    f = tenant_filter(ctx)
    f.must.append(q.FieldCondition(key="document_id", match=q.MatchValue(value=str(document_id))))
    qdrant().delete(COLLECTION, q.FilterSelector(filter=f), wait=True)


def qdrant_upsert(ctx, document_id, ids, vecs):
    qdrant().upsert(COLLECTION, [q.PointStruct(id=str(i), vector=v.tolist(), payload={
        "tenant_id": str(ctx.tenant_id), "document_id": str(document_id)}) for i, v in zip(ids, vecs)], wait=True)


def dense(c, ctx, query, k):
    v = embed_query(query)
    if settings.vector_store == "qdrant":
        # Over-fetch: document-level permissions are applied afterwards by Postgres.
        pts = qdrant().query_points(COLLECTION, query=v.tolist(), query_filter=tenant_filter(ctx), limit=k * 4).points
        ids = [p.id for p in pts]
        ok = {str(r["id"]) for r in c.execute("SELECT id FROM chunks WHERE id = ANY(%s::uuid[])", (ids,))}
        return [i for i in ids if i in ok][:k]
    # Filtered HNSW can return too few rows; iterative scan keeps going until k are found.
    c.execute("SET LOCAL hnsw.iterative_scan = strict_order")
    # The default of 40 missed about 6% of true neighbours on a shared multi-tenant index (eval/results/hnsw_ef_search.csv).
    c.execute("SET LOCAL hnsw.ef_search = 200")
    return [str(r["id"]) for r in c.execute("SELECT id FROM chunks ORDER BY embedding <=> %s LIMIT %s", (v, k))]


def bm25(c, ctx, query, k):
    t = list(dict.fromkeys(terms(query)))
    return [str(r["id"]) for r in c.execute(BM25, {"terms": t, "k": k})] if t else []


def rrf(*rankings, k=60):
    s = {}
    for r in rankings:
        for i, x in enumerate(r):
            s[x] = s.get(x, 0) + 1 / (k + i + 1)
    return sorted(s, key=lambda x: (-s[x], x))


def retrieve(c, ctx, query, *, mode="hybrid", k=6, rerank=True, tags=None, pool=30):
    n = max(pool, k)
    if mode == "dense":
        ids = dense(c, ctx, query, n)
    elif mode == "bm25":
        ids = bm25(c, ctx, query, n)
    else:
        ids = rrf(dense(c, ctx, query, n), bm25(c, ctx, query, n))
    rows = {str(r["id"]): r for r in c.execute(HYDRATE, (ids, tags, tags))}
    out = [rows[i] for i in ids if i in rows][:n]
    if rerank and out:
        for r, s in zip(out, rerank_scores(query, [r["content"] for r in out])):
            r["score"] = s
        out.sort(key=lambda r: -r["score"])
    return out[:k]
