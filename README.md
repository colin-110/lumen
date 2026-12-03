# Lumen

Ask questions about your documents and get answers that cite the exact passage they came from. If an answer contains a number its source doesn't, Lumen flags it.

**[Live demo](https://lumen-three-nu.vercel.app)**: the login form is pre-filled with a demo account.

![Lumen chat](docs/screenshot-chat.png)

## Problem

A useful document Q&A app needs more than one call to a language model. It has to find the right passage, take uploads without making people wait, keep each user's documents separate and keep working when a model provider fails. Lumen does that with keyword and vector search together, background processing for uploads, a cache for repeated questions and a fallback to a second provider. Each step can be measured, so retrieval is not a black box.

## Architecture

~~~text
                     +------------------+
                     |    Next.js UI    |
                     +--------+---------+
                              |
                         HTTPS / SSE
                              |
                     +--------v---------+
                     |    FastAPI API   |
                     +---+----------+---+
                         |          |
                  chat pipeline    documents
                         |          |
             +-----------+          +----> PostgreSQL
             |           |
             v           v
          Redis       Qdrant
       cache/rate     retrieval
         limits
             |           |
             +-----+-----+
                   |
                   v
             LLM providers
                   |
              streamed answer
~~~

Document ingestion runs asynchronously:

~~~text
Upload -> parse -> chunk -> embed -> index
                     |
                     +-> PostgreSQL
                     +-> Qdrant
~~~

## Engineering decisions

- **Hybrid retrieval:** combine dense retrieval with BM25 and fuse rankings with Reciprocal Rank Fusion.
- **Late-interaction reranking (ColBERT):** token vectors are computed once at ingestion and Qdrant ranks candidates by MaxSim at query time, so no model re-reads them per question. A cross-encoder remains available as a setting.
- **Figure verification:** every number in an answer is checked against the passage it cites; statements whose figures aren't in their source are flagged in the UI.
- **Automatic comparison scoping:** a question that names two or more documents ("does the Northwind invoice match the services agreement?") is restricted to them with a fair share of context each, without the user picking them.
- **Semantic caching:** avoid repeating expensive work for near-duplicate queries.
- **Content-addressed uploads:** uploads are SHA-256 hashed; identical bytes return the existing document instead of being stored, embedded and indexed again (which would also flush the tenant's answer cache).
- **Idempotent ingestion:** chunk ids derive from (document, position), so a retried Celery task overwrites instead of duplicating chunks, and failed documents can be reprocessed from storage without re-uploading.
- **Query-embedding memoization:** a bounded per-process LRU means a question is embedded once, not separately for cache lookup, retrieval and cache write.
- **SSE streaming:** return generated output incrementally instead of waiting for the complete response.
- **Celery ingestion:** move document parsing, embedding, and indexing off the request path.
- **Tenant isolation:** enforce organization-level document boundaries in the backend.
- **Retrieval evaluation:** measure Recall@k, MRR, and NDCG against a fixed golden dataset.
- **Observability:** expose Prometheus metrics and a retrieval debugger for pipeline inspection.

## Screenshots

| Documents | Retrieval debugger |
|---|---|
| ![Documents](docs/screenshot-documents.png) | ![Retrieval debugger](docs/screenshot-debugger.png) |

## Measured

Retrieval on the golden set (22 questions, 17 documents, 2 CPU threads, `make eval-retrieval`):

| Reranking | Recall@5 | Recall@10 | MRR | NDCG@10 | Latency |
|---|---|---|---|---|---|
| Cross-encoder | 100% | 100% | 0.95 | 0.97 | 1,222 ms |
| ColBERT late interaction | 98% | 100% | 0.98 | 0.98 | 25 ms |

The trade-off is at ingestion: ColBERT roughly doubles indexing time and raises peak memory during uploads (whole stack ~1.8 GB vs ~1.3 GB under a three-document load test), while question-time memory stays flat.

## Tech stack

| Layer | Technologies |
|---|---|
| Frontend | Next.js, React, Tailwind |
| Backend | FastAPI, SQLAlchemy, Alembic |
| Data | PostgreSQL, Redis, Qdrant |
| Async processing | Celery |
| Retrieval | Dense embeddings, BM25, RRF, cross-encoder |
| AI | LiteLLM, Gemini, OpenAI, Anthropic, Groq, Ollama |
| Infrastructure | Docker, S3 or local disk storage, Prometheus, Grafana |

## Run locally

Requires Docker with the Compose plugin, and an API key for at least one LLM provider (a free [Gemini key](https://aistudio.google.com/apikey) works).

~~~bash
git clone https://github.com/colin-110/lumen.git
cd lumen
make setup                      # creates backend/.env and frontend/.env.local
# edit backend/.env and set GEMINI_API_KEY (or another provider's key)
docker compose up --build -d    # migrations run automatically on first start
make seed                       # creates the admin account from backend/.env
~~~

| Service | URL |
|---|---|
| App | http://localhost:3000 |
| API docs | http://localhost:8000/docs (or your `BACKEND_HOST_PORT`) |
| Grafana (with `--profile monitoring`) | http://localhost:3001 |

Sign in with `FIRST_SUPERUSER_EMAIL` / `FIRST_SUPERUSER_PASSWORD` from `backend/.env`, or register a new account.

## Tests and evaluation

Tests are layered the way they fail in practice:

| Layer | What it proves | Command |
|---|---|---|
| Unit | Chunking, figure checks, name detection, the chat pipeline's every branch (LLM faked) | `make test-unit` |
| Integration | API, ingestion, streaming chat and rate limits against real Postgres + Redis | `make test` |
| Search | Indexing, hybrid + ColBERT ranking, tenant filters and the semantic cache against a real Qdrant with the real models | `make test` (with Qdrant running) |
| End to end | A real browser: pre-filled login, cited streaming answers, auto comparison, upload to delete, account isolation | `cd frontend && npm run e2e` |
| Smoke | A deployment is usable: health, TLS, login, indexed demo docs, CORS, one answer | `python backend/scripts/smoke_test.py <api-url> --origin <site>` and `E2E_BASE_URL=<site> npm run e2e:smoke` |

CI runs everything except the end-to-end suite (which needs an LLM key) on every push, with a coverage floor. The backend suite needs Poetry and Python 3.12; the browser tests need the stack up (`docker compose up`) and Chromium (`npx playwright install chromium`).

~~~bash
make eval-retrieval    # Recall@k, MRR and NDCG against the golden dataset
~~~

## Deploying to AWS

The backend runs on one Graviton instance (`t4g.small`, 2 GB) from a CloudFormation stack; the frontend runs on Vercel.

~~~bash
# 1. Store the LLM key (encrypted, never in the repo)
aws ssm put-parameter --name /lumen/GEMINI_API_KEY --type SecureString --value "<key>"

# 2. Create the stack: instance, Elastic IP, HTTP/HTTPS-only security group, SSM role
aws cloudformation deploy --stack-name lumen --template-file deploy/aws/lumen.yml \
  --capabilities CAPABILITY_IAM --parameter-overrides SubnetId=<public subnet in an AZ with t4g>
~~~

First boot runs [deploy/aws/setup.sh](deploy/aws/setup.sh): swap, Docker, secrets, the low-memory compose overlay, Caddy with a Let's Encrypt certificate on `<elastic-ip>.nip.io`, and the demo seed. The stack's `ApiUrl` output is the frontend's `NEXT_PUBLIC_API_URL`; the frontend's origin goes in the `/lumen/CORS_ORIGINS` parameter.

Redeploy after pushing, with no SSH (the instance has no port 22 open):

~~~bash
aws ssm send-command --instance-ids <id> --document-name AWS-RunShellScript \
  --parameters 'commands=["cd /opt/lumen && git pull --ff-only && bash deploy/aws/setup.sh"]'
~~~

`aws cloudformation delete-stack --stack-name lumen` removes everything the stack created.

## What I focused on

The main engineering goal was to make retrieval behavior measurable and debuggable. The system exposes the stages from query rewriting through caching, retrieval, fusion, reranking, and generation so changes can be evaluated systematically rather than judged only from a few manual prompts.

## License

Apache-2.0
