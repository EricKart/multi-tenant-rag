# Multi-tenant RAG platform

Several organisations share one document question-answering service, and none of them can see another's data. Users upload documents, ask questions and get answers that cite their sources. It runs on local models; no API key is needed.

This is a working prototype, not a production system. See [Limitations](#limitations).

## How it works

```mermaid
flowchart LR
  U[User] --> A[FastAPI: login, roles, rate limit]
  A -->|upload| I[Parse, chunk, embed]
  I --> P[(Postgres + pgvector)]
  I -.optional.-> Q[(Qdrant)]
  A -->|question| S[Dense + BM25 search]
  P --> S
  Q -.-> S
  S --> R[Permission check in Postgres, then rerank]
  R --> L[Local LLM]
  L --> V[Check citations] --> U
  A --> D[(Redis: rate limits)]
```

| Code | What it does |
|---|---|
| `app/ingest.py` | Reads PDF, DOCX, TXT, Markdown, HTML and CSV, and splits them into chunks |
| `app/retrieval.py` | Dense, BM25 and hybrid search, with reranking |
| `app/workflows.py` | Answers, multi-step research, summaries, fact extraction |
| `app/schema.sql` | Tables and the row-level security policies |
| `app/auth.py`, `app/db.py` | Login, roles, and the tenant context for each request |
| `app/main.py` | The API |
| `web/` | React interface |

## How tenants are kept apart

- The tenant comes from a signed token, never from anything else the client sends.
- The app connects as a Postgres role that is subject to row-level security. If a query forgets its tenant filter, the database still returns only that tenant's rows.
- Every search result is read back through those policies, so a wrong result from Qdrant is dropped.
- `tests/mutation_check.py` breaks six of these controls one at a time and confirms the test suite fails each time.

## Run it

Needs Docker, [uv](https://docs.astral.sh/uv/), pnpm and [Ollama](https://ollama.com).

1. Set the model locations. By default the embedding model (`BAAI/bge-small-en-v1.5`) and reranker (`cross-encoder/ms-marco-MiniLM-L6-v2`) are read from `~/AI-Research/models`. To download them from Hugging Face instead, set `EIP_EMBEDDING_MODEL` and `EIP_RERANKER_MODEL` to those names. Set `EIP_LLM_MODEL` to a chat model you have in Ollama.
2. Start everything:

```bash
./deploy/init-secrets.sh                       # writes .env with random passwords
docker compose up -d postgres redis qdrant
uv sync && uv run python -m app.db             # creates the tables
(cd web && pnpm install && pnpm build)
uv run uvicorn app.main:app --port 8080
```

3. Create an organisation, using `EIP_BOOTSTRAP_TOKEN` from `.env`, then sign in at http://127.0.0.1:8080:

```bash
curl -X POST http://127.0.0.1:8080/api/orgs -H "X-Bootstrap-Token: TOKEN" -H "Content-Type: application/json" \
  -d '{"slug":"acme","name":"Acme","admin_email":"admin@acme.test","admin_password":"CHOOSE-A-LONG-PASSWORD"}'
```

## Tests

```bash
uv run pytest                        # 58 tests; real databases, stubbed LLM
uv run python tests/mutation_check.py
uv run python eval/smoke_live.py     # needs the server and a real model running
```

## Retrieval results

Measured on two public BEIR datasets with human relevance labels, on a MacBook Air M5 (24 GB). Scores are nDCG@10; higher is better. Full data is in `eval/results/`.

| Method | SciFact | NFCorpus | p95 latency |
|---|---|---|---|
| BM25 (words) | 0.655 | 0.304 | 9-17 ms |
| Dense (meaning) | 0.705 | 0.338 | 22-35 ms |
| Hybrid | 0.701 | 0.354 | 41-45 ms |
| Hybrid + reranking | 0.707 | 0.365 | 342-358 ms |

- Dense beat BM25 on both datasets. Hybrid beat dense only on NFCorpus.
- Reranking added about 200 ms, and its gain over hybrid was within the margin of error.
- An embedding model about 10 times slower (Qwen3-Embedding-0.6B) was not distinguishably better.
- pgvector's default `hnsw.ef_search` of 40 missed about 6% of true neighbours on the shared index. At 200 it misses under 1%, so the app uses 200. The table above was measured before that change.
- None of the 144,730 results checked crossed tenants.

## Limitations

- Answer quality has only been checked with the seven cases in `eval/smoke_live.py`. `eval/qa_bench.py` is written but has not been run.
- The web interface builds and is served, but has not been tested in a browser.
- The Prometheus and Grafana setup has not been run, and there is no container image for the API.
- No OCR, so scanned PDFs are rejected. No password reset, single sign-on or token revocation list.
- Retrieved text is treated as data and the model has no tools, which limits prompt injection but does not prevent a malicious document from distorting an answer.
