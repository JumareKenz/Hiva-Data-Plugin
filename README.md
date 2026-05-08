# HIVA Data Plugin

> **Natural-language SQL analytics with DHIS2 integration for Nigerian state health insurance schemes.**

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.109+-00a393.svg)](https://fastapi.tiangolo.com)
[![Port](https://img.shields.io/badge/port-8001-orange.svg)]()
[![License](https://img.shields.io/badge/license-Proprietary-red.svg)](LICENSE)

---

## Overview

HIVA Data Plugin is the analytics intelligence layer of the HIVA platform. It lets internal staff and state administrators ask plain-English questions about health data and receive SQL-backed answers — without writing a single line of SQL.

It bridges two worlds:

| Source | What it unlocks |
|--------|----------------|
| **MySQL analytics DB** | Claims, enrollment, premium, utilisation data per state |
| **DHIS2 instances** | National/state health programme indicators, facility-level data |

A single `/chat` call can resolve "How many beneficiaries enrolled in Zamfara last quarter?" into a real SQL query, execute it, and return a structured answer with an optional Recharts-compatible visualisation payload.

---

## Key Features

- **Universal NL → SQL engine** — understands multi-state schemas, date ranges, aggregations, and comparisons via Vanna AI + a hand-tuned fallback generator
- **DHIS2 analytics bridge** — connects to live DHIS2 instances, discovers metadata (indicators, data elements, org units), and answers natural-language queries against the DHIS2 Analytics API
- **Schema Sage** — automated schema discovery, column annotation, and RAG-backed schema embeddings so the LLM always has the right table context
- **Multi-org connection manager** — admins register external databases (MySQL, PostgreSQL) with encrypted credentials (HKDF-derived DEK, AES-256-GCM); queries are routed to the right org at runtime
- **Safety & validation pipeline** — SQL is parsed, validated, and sanitised before execution; PII fields are masked; query results are confidence-scored
- **Groq LLM backend** — fast inference via `llama-3.3-70b-versatile`; optional RunPod GPU endpoint for heavier workloads
- **Redis conversation memory** — multi-turn chat with full history compaction
- **REST + WebSocket API** — streaming responses for real-time chat UIs
- **Evaluation harness** — built-in accuracy metrics, confidence scoring, and a feedback learning loop

---

## Architecture

```
┌──────────────────────────────────────────────────────────────────┐
│                     HIVA Data Plugin  (:8001)                    │
├──────────────────────────────────────────────────────────────────┤
│                                                                  │
│  ┌─────────────┐   ┌──────────────┐   ┌────────────────────┐    │
│  │  REST API   │   │  WebSocket   │   │  Internal Bridge   │    │
│  │  /api/v2/*  │   │  /ws/chat    │   │  /internal/*       │    │
│  └──────┬──────┘   └──────┬───────┘   └────────┬───────────┘    │
│         └─────────────────┼────────────────────┘                │
│                           │                                      │
│  ┌────────────────────────▼────────────────────────────────┐    │
│  │                  Domain Router                           │    │
│  │  ┌─────────────┐  ┌──────────────┐  ┌───────────────┐  │    │
│  │  │ MySQL/PG    │  │ DHIS2 Bridge │  │ Universal     │  │    │
│  │  │ Analytics   │  │ (NL → API)   │  │ NL→SQL Engine │  │    │
│  │  └─────────────┘  └──────────────┘  └───────────────┘  │    │
│  └────────────────────────────────────────────────────────┘    │
│                                                                  │
│  ┌─────────────────────────────────────────────────────────┐    │
│  │                  Service Layer                           │    │
│  │  Vanna AI  │  Schema Sage  │  Groq LLM  │  Confidence   │    │
│  │  SQL Gen   │  RAG Embed    │  Fallback   │  Scorer       │    │
│  └─────────────────────────────────────────────────────────┘    │
│                                                                  │
│  ┌────────────────────────────────────────────────────────┐     │
│  │                  Data Layer                             │     │
│  │  MySQL (analytics) │ PostgreSQL (platform) │ Redis      │     │
│  │  DHIS2 REST API    │ Qdrant (schema RAG)   │ (sessions) │     │
│  └────────────────────────────────────────────────────────┘     │
│                                                                  │
└──────────────────────────────────────────────────────────────────┘
```

---

## Directory Structure

```
admin_chat/
├── app/
│   ├── api/
│   │   ├── v1/agency/          # Agency-scoped chat & connection endpoints
│   │   ├── v2/routes.py        # Universal query API (state-isolated)
│   │   ├── internal/           # Service-to-service bridge endpoints
│   │   └── health.py
│   ├── core/
│   │   ├── config.py           # Pydantic settings (env-driven)
│   │   ├── connection_manager.py  # Encrypted org DB pool
│   │   ├── credential_crypto.py   # HKDF + AES-256-GCM
│   │   ├── platform_db.py      # asyncpg pool (platform DB)
│   │   ├── nl_to_sql.py        # State NL→SQL engine
│   │   ├── universal_nl2sql.py # Multi-org NL→SQL engine
│   │   └── groq_state_manager.py
│   ├── services/
│   │   ├── dhis2_analytics.py  # DHIS2 Analytics API client
│   │   ├── dhis2_metadata.py   # Metadata discovery & caching
│   │   ├── dhis2_nl_query.py   # NL→DHIS2 query translator
│   │   ├── schema_sage/        # Schema discovery & embedding
│   │   │   ├── wizard.py       # Interactive schema mapping
│   │   │   └── mapping_engine.py
│   │   ├── vanna_service.py    # Vanna AI SQL generation
│   │   ├── groq_client.py      # Groq/OpenAI-compat LLM client
│   │   ├── llm_client.py       # LLM abstraction layer
│   │   ├── database_service.py # Analytics DB query executor
│   │   ├── schema_discovery.py # Live schema introspection
│   │   ├── sql_generator.py    # Fallback SQL generator
│   │   ├── sql_validator.py    # Pre-execution SQL safety check
│   │   ├── confidence_scorer.py
│   │   ├── clinical_reporting.py  # Clinical KPI reports
│   │   └── chat_handler.py
│   └── models/                 # Pydantic request/response models
├── alembic/                    # Platform DB migrations
├── data/metrics/               # Evaluation benchmark dataset
├── tests/
└── main.py
```

---

## Quick Start

### Prerequisites

| Dependency | Version | Purpose |
|-----------|---------|---------|
| Python | 3.11+ | Runtime |
| PostgreSQL | 14+ | Platform / org registry |
| MySQL | 8.0+ | Analytics data (read-only replica) |
| Redis | 7+ | Conversation history, session cache |
| Qdrant | 1.7+ | Schema embedding vector store |

### Run with Docker Compose (Recommended)

```bash
# From the project root (hiva platform)
docker compose up admin_chat

# Or build and run this service alone
cd admin_chat
cp .env.example .env        # fill in all required values
docker build -t hiva-data-plugin .
docker run -p 8001:8001 --env-file .env hiva-data-plugin
```

### Local Development

```bash
cd admin_chat
python -m venv venv && source venv/bin/activate
pip install -r requirements.txt

cp .env.example .env        # configure environment variables
alembic upgrade head        # run platform DB migrations

uvicorn main:app --host 0.0.0.0 --port 8001 --reload
```

---

## Configuration

All settings are read from environment variables (or a `.env` file in the service directory).

### Core Settings

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `PORT` | No | `8001` | Service listen port |
| `ANALYTICS_DB_HOST` | Yes | — | MySQL analytics host |
| `ANALYTICS_DB_PORT` | No | `3306` | MySQL port |
| `ANALYTICS_DB_NAME` | Yes | — | Analytics database name |
| `ANALYTICS_DB_USER` | Yes | — | Analytics DB username |
| `ANALYTICS_DB_PASSWORD` | Yes | — | Analytics DB password |
| `DATABASE_URL` | Yes | — | PostgreSQL platform DB (`postgresql+asyncpg://...`) |
| `REDIS_URL` | No | `redis://localhost:6379/0` | Redis connection string |

### LLM Settings

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `OPENROUTER_API_KEY` | Yes | — | Groq API key (uses OpenAI-compat endpoint) |
| `RUNPOD_API_KEY` | No | — | RunPod GPU endpoint key (fallback for heavy queries) |
| `RUNPOD_BASE_URL` | No | — | RunPod proxy URL |
| `LLM_MODEL` | No | `llama-3.3-70b-versatile` | Model name |

### Vanna AI

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `USE_VANNA_AI` | No | `true` | Enable Vanna AI SQL generation |
| `VANNA_FALLBACK_TO_LEGACY` | No | `true` | Fall back to built-in SQL generator on Vanna failure |

### Security & Auth

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `ADMIN_API_KEY` | Yes | — | Bearer token for admin endpoints |
| `MASTER_ENCRYPTION_KEY` | Yes | — | Base64 master key for credential encryption (HKDF) |
| `INTERNAL_BRIDGE_SECRET` | Yes | — | Shared secret for service-to-service calls |
| `JWT_PUBLIC_KEY_PATH` | No | `/app/keys/jwt-public.pem` | RS256 public key for validating tokens from port 8400 |

---

## API Reference

### Health

```
GET /health
```
Returns service status, DB connectivity, Redis, and LLM availability.

---

### Universal Analytics Query (v2)

```
POST /api/v2/query
Authorization: Bearer <ADMIN_API_KEY>
Content-Type: application/json

{
  "question": "How many claims were processed in Osun state last month?",
  "org_id": "osun-nhia",
  "connection_id": "uuid",        // optional: specific org DB to query
  "include_sql": true,
  "include_chart": true
}
```

**Response**

```json
{
  "answer": "3,847 claims were processed in Osun state in April 2026.",
  "sql": "SELECT COUNT(*) FROM claims WHERE state='osun' AND ...",
  "confidence": 0.91,
  "chart": {
    "type": "bar",
    "data": [...]
  },
  "query_id": "qry_abc123"
}
```

---

### Agency Chat (v1)

```
POST /api/v1/agency/chat
Authorization: Bearer <ORG_API_KEY>

{
  "message": "Show me enrollment trends for Q1 2026",
  "session_id": "sess_xyz",
  "state_code": "ZM"
}
```

Streaming variant via WebSocket:

```
WS /api/v1/agency/chat/stream?token=<JWT>
```

---

### DHIS2 Query

```
POST /api/v2/dhis2/query
Authorization: Bearer <ADMIN_API_KEY>

{
  "question": "What is the ANC 4+ coverage rate for Lagos in 2025?",
  "connection_id": "uuid"   // registered DHIS2 connection
}
```

---

### Org Connection Management

```
POST   /api/v2/connections            Register a new org DB / DHIS2 connection
GET    /api/v2/connections            List connections for an org
GET    /api/v2/connections/:id        Connection detail + health check
DELETE /api/v2/connections/:id        Remove connection
POST   /api/v2/connections/:id/test   Test connectivity (no data returned)
```

---

### Schema Sage

```
POST /api/v2/schema-sage/discover     Trigger schema discovery for a connection
GET  /api/v2/schema-sage/status/:id  Discovery job status
GET  /api/v2/schema-sage/mapping/:id Annotated schema mapping
POST /api/v2/schema-sage/embed        Re-embed schema into Qdrant
```

---

## DHIS2 Integration

The service connects to DHIS2 via its REST API. Credentials are stored encrypted (AES-256-GCM) in PostgreSQL.

**Supported DHIS2 operations:**

- Indicator and data element metadata discovery
- Organisation unit hierarchy traversal
- Analytics API queries (aggregated and raw)
- Period resolution (relative and fixed)
- Natural-language → DHIS2 analytics parameter translation

**Registering a DHIS2 instance:**

```bash
curl -X POST http://localhost:8001/api/v2/connections \
  -H "Authorization: Bearer $ADMIN_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "org_id": "lagos-nhia",
    "type": "dhis2",
    "dhis2_url": "https://dhis2.lagos.gov.ng",
    "username": "api_user",
    "password": "secret"
  }'
```

---

## Security Model

- All org database credentials are encrypted at rest using AES-256-GCM with per-org HKDF-derived keys
- The master encryption key never leaves the service process
- SQL is validated and sanitised before execution; only `SELECT` statements are permitted
- PHI/PII field masking is applied to query results based on schema annotations
- Rate limiting and circuit breakers protect downstream databases
- All admin endpoints require bearer authentication

---

## Testing

```bash
# Unit + integration tests
pytest tests/ -v

# Run specific test category
pytest tests/test_integration.py -v

# With coverage
pytest tests/ --cov=app --cov-report=html
```

---

## Deployment

This service is deployed as part of the HIVA platform via Docker Compose. See the root `docker-compose.yml` for the full orchestration configuration.

The service depends on:
- `postgres` (platform DB, service registry)
- `mysql` (analytics data — read-only)
- `redis` (conversation sessions)
- `qdrant` (schema vector embeddings)

Health check: `GET http://localhost:8001/health`

---

## Related Services

| Service | Port | Repo | Description |
|---------|------|------|-------------|
| Chatbot Engine | 8400 | [Hiva-chatbot-engine](https://github.com/JumareKenz/Hiva-chatbot-engine) | Multi-tenant RAG chatbot platform |
| HIVA Compiler | 8700 | [Hiva-compiler](https://github.com/JumareKenz/Hiva-compiler) | Clinical document → .hiv bundle pipeline |
