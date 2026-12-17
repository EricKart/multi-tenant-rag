# Multi-tenant RAG

Document question answering for several organisations on one shared service, where no organisation can see another's data. Upload documents, ask a question, and get an answer that cites its source. It runs entirely on local models, with no API key.

**Python 3.12 · FastAPI · Postgres + pgvector · LangGraph · Ollama · React · Docker**

Northwind uploaded a leave policy, so its staff get an answer with the source:

![Northwind asks how much vacation they can take and gets 24 days, with the leave policy quoted as the source](docs/answer.png)

Contoso, on the same service, has not uploaded one. It asks the same question and gets nothing from Northwind's document:

![Contoso asks the same question and is told it cannot be answered from the available documents](docs/other-tenant.png)

## At a glance

- **Isolation enforced by the database.** Postgres row-level security applies to the app's queries, so a forgotten filter in the code does not leak data. No cross-tenant result appeared in 144,730 checked.
- **Tests that are tested.** 58 tests run against real databases, and a separate script breaks six security controls one at a time to confirm the tests notice.
- **Measured, including the weak spots.** 88% correct when the answer is in the documents, but only 60% of trick questions are correctly declined. See [Results](#results).
- **More than search.** Follow-up questions, multi-step research, summaries, fact extraction, document versions, sharing, roles and an audit log.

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

## Quick start

Needs Docker, [uv](https://docs.astral.sh/uv/), [pnpm](https://pnpm.io) and [Ollama](https://ollama.com).

**1. Get the code and a chat model**

```bash
git clone https://github.com/EricKart/multi-tenant-rag.git
cd multi-tenant-rag
ollama pull qwen3.5:4b
```

**2. Create the settings.** The first command writes `.env` with random passwords. The rest choose the models; the two search models download from Hugging Face on first use.

```bash
./deploy/init-secrets.sh
cat >> .env <<'EOF'
EIP_LLM_MODEL=qwen3.5:4b
EIP_EMBEDDING_MODEL=BAAI/bge-small-en-v1.5
EIP_RERANKER_MODEL=cross-encoder/ms-marco-MiniLM-L6-v2
EOF
```

**3. Start it**

```bash
docker compose up -d --wait postgres redis qdrant
uv sync && uv run python -m app.db             # creates the tables
(cd web && pnpm install && pnpm build)
uv run uvicorn app.main:app --port 8080
```

**4. Create an organisation** from a second terminal in the same folder, then sign in at http://127.0.0.1:8080:

```bash
curl -X POST http://127.0.0.1:8080/api/orgs \
  -H "X-Bootstrap-Token: $(sed -n 's/^EIP_BOOTSTRAP_TOKEN=//p' .env)" -H "Content-Type: application/json" \
  -d '{"slug":"acme","name":"Acme","admin_email":"admin@acme.test","admin_password":"CHOOSE-A-LONG-PASSWORD"}'
```

The API documentation is at http://127.0.0.1:8080/docs.

### Run the app in a container

The container reads the two search models from a folder and does not download them:

```bash
uvx hf download BAAI/bge-small-en-v1.5 --local-dir ~/rag-models/embedding-models/BAAI--bge-small-en-v1.5
uvx hf download cross-encoder/ms-marco-MiniLM-L6-v2 --local-dir ~/rag-models/rerankers/cross-encoder--ms-marco-MiniLM-L6-v2
MODELS_DIR=~/rag-models docker compose --profile app up -d --build
```

- The chat model stays in Ollama on the host. Set `EIP_CONTAINER_LLM_URL` to use another address.
- Set `EIP_PORT` if port 8080 is taken.
- The container runs as a normal user with a read-only filesystem, and never receives the database owner's password.

### Monitoring

```bash
docker compose --profile monitoring up -d
```

Grafana is at http://127.0.0.1:53000 (user `admin`, password `GRAFANA_PASSWORD` in `.env`) with a ready-made dashboard. Prometheus is at http://127.0.0.1:59090 with alerts for the app being down, server errors and slow answers. It watches the app on port 8080; change `deploy/prometheus.yml` if you use another port.

## Tests

```bash
uv run pytest                        # 58 tests; real databases, stubbed LLM
uv run python tests/mutation_check.py
uv run python eval/smoke_live.py          # needs the server and a real model running
uv run python tests/browser_check.py      # same, and Google Chrome; uses the real page
```

## Results

Everything here was measured on a MacBook Air M5 with 24 GB of memory. The data is in `eval/results/`.

### Answer quality

Measured with `eval/qa_bench.py` on 175 questions from SQuAD v2, using Qwen3.5-4B.

| Check | Result |
|---|---|
| Correct answer, when the documents contain it (100 questions) | 88% |
| Right passage found | 99% |
| Correct answers whose cited source contains the answer | 99% |
| Declined to answer, when the documents do not contain it (50 trick questions) | 60% |
| Another tenant's text retrieved (25 attempts) | 0 |
| Time per answer | 3.9 s median, 7.8 s p95 |

- **The main weakness is the 60%.** The trick questions are written to look answerable, and the model answered 20 of the 50. Some of those are labelling errors in the dataset or refusals in other words, but some are real mistakes.
- The 88% is a strict text match, so some correct paraphrases count as wrong.
- These are small samples from Wikipedia text. Test on your own documents before relying on the answers.

### Retrieval

Measured on two public BEIR datasets with human relevance labels. Scores are nDCG@10; higher is better.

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

- It has only been run on one laptop. It has not been deployed to a server or load tested, and there is no HTTPS or backup setup.
- Alerts show in Prometheus but are not sent anywhere.
- No OCR, so scanned PDFs are rejected. No password reset, single sign-on or token revocation list.
- Retrieved text is treated as data and the model has no tools, which limits prompt injection but does not prevent a malicious document from distorting an answer.
