"""
Universal NL-to-SQL Engine for org-owned databases.

Ports the best capabilities from the retired v1 OrgSQLGenerationPipeline
into a clean, self-contained class that serves both the platform API and
the existing v2 state-router fallback (backward-compatible org queries).

Capabilities inherited from v1 (org_sql_pipeline.py)
--------------------------------------------------
• Conversational short-circuit (greetings / farewells)
• Fast intent classification for large-schema filtering
• Schema meta-query short-circuit ("list tables", "what is this db about?")
• Cache-first schema fetch (org_schema_cache → live discovery)
• Compact DDL prompt construction with intent-filtered tables
• JSON-mode LLM response parsing with regex fallback
• Universal SQL sanitizer (Layer-3 read-only enforcement)
• Retry loop with error feedback (up to MAX_RETRIES)
• Optional executive narrative generation with PII redaction
• Prometheus metrics + audit logging

New capabilities
----------------
• Redis cache keys are namespaced by org_id + connection_id
• Generic prompt builder (no hard-coded state joins)
• Dual read-only enforcement (session-level + sanitizer-level)
• Graceful degradation when schema or LLM is unavailable
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections import Counter
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from app.core.config import settings

logger = logging.getLogger("hiva.universal_nl2sql")

# ── Constants ────────────────────────────────────────────────────────────────

MAX_RETRIES = 3
MAX_SCHEMA_TABLES = 15  # fallback when intent classification fails
_DDL_COL_CAP = 25

# Intent category → table-name keyword fragments
_INTENT_KEYWORDS: Dict[str, List[str]] = {
    "claims":      ["claim", "invoice", "submission", "preauth"],
    "diagnoses":   ["diagnos", "icd", "condition", "morbid"],
    "facilities":  ["facilit", "hospital", "clinic", "provider", "hmo"],
    "patients":    ["patient", "enrolle", "beneficiar", "member", "subscriber"],
    "financial":   ["payment", "disburse", "amount", "fee", "premium", "revenue"],
    "inventory":   ["drug", "medicine", "stock", "supply", "pharmacy", "item"],
}
_INTENT_OTHER = "other"
VALID_INTENTS = set(_INTENT_KEYWORDS) | {_INTENT_OTHER}

# PII patterns for narrative redaction
_PII_PATTERNS = [
    (re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}"), "[REDACTED_EMAIL]"),
    (re.compile(r"(?<!\d)(\+234|0)[789]\d{9}(?!\d)"), "[REDACTED_PHONE]"),
    (re.compile(r"\b\d{11}\b"), "[REDACTED_NIN]"),
]

# Sensitive column substrings — DDL builder + result scrubber
_BLOCKED_COLUMNS = frozenset({
    "password", "passw", "hash", "secret", "token", "api_key",
    "salt", "private_key", "otp", "pin", "crypt", "credential",
})

# Conversational / meta-schema detection (ported from v1)
_CONVERSATIONAL_RE = re.compile(
    r"^\s*("
    r"hi|hello|hey(\s+(there|you|all|everyone|folks|friend|team))?|howdy|greetings|"
    r"good\s+(morning|afternoon|evening|day|night)|"
    r"bye|goodbye|see\s+you(\s+later)?|farewell|take\s+care|ciao|"
    r"thanks?(\s+(you|a\s+lot|so\s+much))?|thank\s+you|cheers|much\s+appreciated|"
    r"ok(ay)?|got\s+it|sure|great|cool|nice|awesome|perfect|wonderful|"
    r"help|what\s+can\s+you\s+do"
    r")[\s!?.]*$",
    re.IGNORECASE,
)

_SCHEMA_META_RE = re.compile(
    r"\b("
    r"what\s+(is\s+this\s+(db|database)|tables?\s+(do\s+you\s+have|are\s+(there|available))|"
    r"data\s+(is\s+)?available|can\s+(i|you)\s+(ask|query|do))|"
    r"tell\s+me\s+about\s+(the\s+)?(db|database|schema)|"
    r"describe\s+(the\s+)?(db|database|schema|tables?)|"
    r"show\s+(me\s+)?(the\s+)?tables?|"
    r"list\s+(all\s+)?(the\s+)?tables?|"
    r"what('?s|\s+is)\s+(in\s+(this|the)\s+)?(db|database)|"
    r"database\s+overview|overview\s+of\s+(the\s+)?(db|database)|"
    r"what\s+kind\s+of\s+data|"
    r"what\s+is\s+this\s+about"
    r")\b",
    re.IGNORECASE,
)

_AUDIT_TIME_COLS = frozenset({
    "created_at", "updated_at", "deleted_at",
    "created_by", "updated_by", "modified_at", "modified_by",
})


# ── Result dataclass ───────────────────────────────────────────────────────────

@dataclass
class UniversalQueryResult:
    success: bool
    answer: Optional[str]
    data: Optional[List[Dict[str, Any]]]
    sql_query: Optional[str]
    explanation: Optional[str]
    confidence: float
    execution_ms: int
    row_count: int
    query_id: Optional[str]
    error: Optional[str]
    intent: Optional[str] = None
    source: Optional[str] = None
    was_blocked: bool = False
    block_reason: Optional[str] = None


# ── Helper functions ─────────────────────────────────────────────────────────

def _is_conversational(query: str) -> bool:
    return bool(_CONVERSATIONAL_RE.match(query))


def _conversational_response(query: str) -> str:
    q = query.strip().lower().rstrip("!?.,")
    if any(w in q for w in ("bye", "goodbye", "see you", "farewell", "take care", "ciao")):
        return "Goodbye! Feel free to return whenever you need data insights."
    if any(w in q for w in ("thank", "thanks", "cheers", "appreciated")):
        return "You're welcome! Let me know if you have more questions."
    return (
        "Hello! I can help you query and analyse your database in plain English.\n"
        "Some things you can try:\n"
        '• "How many reports were submitted this month?"\n'
        '• "What are the top 5 wards by maternal deliveries?"\n'
        '• "What is this database about?" — for a schema overview.'
    )


def _is_schema_meta_query(query: str) -> bool:
    return bool(_SCHEMA_META_RE.search(query))


def _summarize_schema_for_human(schema: Dict[str, Any]) -> str:
    tables = schema.get("tables", [])
    if not tables:
        return "The database schema has not been indexed yet. Try again in a moment."
    lines = [f"This database ({schema.get('database', 'unknown')}) has {len(tables)} table(s):"]
    for t in tables[:20]:
        rows_hint = f"~{t['estimated_rows']:,} rows" if t.get("estimated_rows") else "row count unknown"
        safe_cols = [c["name"] for c in t.get("columns", []) if not _is_blocked_column(c.get("name", ""))][:6]
        lines.append(f"• {t['name']} ({rows_hint}) — columns: {', '.join(safe_cols) if safe_cols else '—'}")
    if len(tables) > 20:
        lines.append(f"• … and {len(tables) - 20} more table(s)")
    return "\n".join(lines)


def _is_blocked_column(name: str) -> bool:
    lower = name.lower()
    return any(b in lower for b in _BLOCKED_COLUMNS)


def scrub_sensitive_columns(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Remove blocked columns from every row. Public export for v1 chat.py bridge."""
    if not rows:
        return rows
    try:
        blocked_keys = {k for k in rows[0] if _is_blocked_column(k)}
        if not blocked_keys:
            return rows
        return [{k: v for k, v in row.items() if k not in blocked_keys} for row in rows]
    except Exception:
        return rows


# Backward-compatible alias used by v1 chat.py
_scrub_sensitive_columns = scrub_sensitive_columns


def _redact_pii(text: str) -> str:
    for pattern, replacement in _PII_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _compute_data_facts(data: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not data:
        return {"row_count": 0, "columns": {}}
    cols = list(data[0].keys())
    facts: Dict[str, Any] = {"row_count": len(data), "columns": {}}
    for col in cols:
        values = [row.get(col) for row in data if row.get(col) is not None]
        if not values:
            facts["columns"][col] = {"type": "empty", "non_null_count": 0}
            continue
        nums: List[float] = []
        for v in values:
            try:
                nums.append(float(v))
            except (TypeError, ValueError):
                break
        if len(nums) == len(values):
            total = sum(nums)
            facts["columns"][col] = {
                "type": "numeric",
                "count": len(nums),
                "min": min(nums),
                "max": max(nums),
                "sum": round(total, 4),
                "mean": round(total / len(nums), 4),
            }
        else:
            str_vals = [str(v) for v in values]
            top5 = Counter(str_vals).most_common(5)
            facts["columns"][col] = {
                "type": "categorical",
                "count": len(str_vals),
                "unique_count": len(set(str_vals)),
                "top_values": [{"value": v, "count": c} for v, c in top5],
            }
    return facts


# ── Intent classification ──────────────────────────────────────────────────

async def classify_query_intent(query: str) -> str:
    categories_str = " | ".join(sorted(VALID_INTENTS - {_INTENT_OTHER}))
    prompt = (
        f"Classify this healthcare analytics query into exactly ONE category:\n"
        f"Categories: {categories_str} | other\n\n"
        f"Query: {query}\n\n"
        f"Return ONLY the category name, nothing else."
    )
    try:
        from app.services.groq_client import groq_client
        raw = await groq_client.generate(
            prompt=prompt,
            system_prompt=(
                "You are a query classifier. "
                "Reply with ONLY the category name — no punctuation, no explanation."
            ),
            temperature=0.0,
            max_tokens=10,
        )
        intent = raw.strip().lower().split()[0] if raw.strip() else _INTENT_OTHER
        intent = re.sub(r"[^a-z]", "", intent)
        return intent if intent in VALID_INTENTS else _INTENT_OTHER
    except Exception as exc:
        logger.debug("Intent classification failed (using 'other'): %s", exc)
        return _INTENT_OTHER


def filter_tables_by_intent(
    tables: List[Dict[str, Any]],
    intent: str,
    max_tables: int,
) -> List[Dict[str, Any]]:
    keywords = _INTENT_KEYWORDS.get(intent, [])

    def _score(tbl: Dict[str, Any]) -> Tuple[int, int]:
        name = tbl.get("name", "").lower()
        keyword_hit = any(kw in name for kw in keywords)
        rows = tbl.get("estimated_rows") or 0
        return (2 if keyword_hit else 0, rows)

    sorted_tables = sorted(tables, key=_score, reverse=True)
    return sorted_tables[:max_tables]


# ── Schema → DDL ──────────────────────────────────────────────────────────────

def _compact_ddl(schema: Dict[str, Any], max_tables: int = MAX_SCHEMA_TABLES) -> str:
    tables = schema.get("tables", [])
    tables_sorted = sorted(tables, key=lambda t: t.get("estimated_rows", 0), reverse=True)[:max_tables]
    return _ddl_from_table_list(tables_sorted, schema)


def _compact_ddl_filtered(schema: Dict[str, Any], intent: str, max_tables: int) -> str:
    tables = schema.get("tables", [])
    filtered = filter_tables_by_intent(tables, intent, max_tables)
    return _ddl_from_table_list(filtered, schema)


def _ddl_from_table_list(tables: List[Dict[str, Any]], schema: Dict[str, Any]) -> str:
    lines: List[str] = [
        f"-- Database: {schema.get('database', 'unknown')} ({schema.get('db_type', 'mysql')})"
    ]
    for tbl in tables:
        rows_hint = f"~{tbl['estimated_rows']:,} rows" if tbl.get("estimated_rows") else "rows unknown"
        lines.append(f"\n-- TABLE {tbl['name']} ({rows_hint})")
        safe_cols = [col for col in tbl.get("columns", []) if not _is_blocked_column(col.get("name", ""))]
        # Sort: PKs first → regular → audit-time last
        def _col_sort_key(col: Dict[str, Any]) -> Tuple[int, str]:
            name = col.get("name", "").lower()
            if col.get("key") in ("PRI", "p"):
                return (0, name)
            if name in _AUDIT_TIME_COLS:
                return (2, name)
            return (1, name)
        safe_cols.sort(key=_col_sort_key)
        safe_cols = safe_cols[:_DDL_COL_CAP]
        for col in safe_cols:
            pk_marker = " [PK]" if col.get("key") in ("PRI", "p") else ""
            nullable = "" if col.get("nullable", True) else " NOT NULL"
            lines.append(f"  {col['name']} {col['type']}{nullable}{pk_marker}")
    return "\n".join(lines)


# ── System prompt ────────────────────────────────────────────────────────────

def _build_system_prompt(ddl: str) -> str:
    return f"""You are a SQL expert generating read-only queries for a healthcare analytics database.

DATABASE SCHEMA:
{ddl}

RULES:
1. Return ONLY valid JSON: {{"sql": "...", "explanation": "...", "confidence": 0.0-1.0}}
2. SQL must be a single SELECT statement (no DDL, DML, or multiple statements).
3. Always use table aliases when joining.
4. Prefer COUNT(*), SUM(), AVG() for aggregations.
5. Do NOT add a LIMIT clause — it will be enforced automatically.
6. For date ranges, use standard SQL date functions appropriate for the database type.
7. Confidence: 1.0 = certain schema match, 0.5 = reasonable guess, 0.3 = low confidence.
8. For columns that likely contain enum or categorical values (e.g. role, status, type, category), infer the exact values from the schema DDL provided. Use those exact strings in WHERE clauses — do not paraphrase or guess casing.

FEW-SHOT EXAMPLES:
User: How many active facilities are there?
Assistant: {{"sql": "SELECT COUNT(*) AS active_facilities FROM facilities WHERE status = 'active'", "explanation": "Counts facilities with active status", "confidence": 0.9}}

User: What are the top 5 states by claim volume this year?
Assistant: {{"sql": "SELECT state_code, COUNT(*) AS claim_count FROM claims WHERE YEAR(created_at) = YEAR(CURDATE()) GROUP BY state_code ORDER BY claim_count DESC LIMIT 5", "explanation": "Aggregates claims by state filtered to current year", "confidence": 0.85}}

User: Average claim amount per LGA last month?
Assistant: {{"sql": "SELECT lga, AVG(amount) AS avg_amount FROM claims WHERE MONTH(created_at) = MONTH(DATE_SUB(CURDATE(), INTERVAL 1 MONTH)) AND YEAR(created_at) = YEAR(DATE_SUB(CURDATE(), INTERVAL 1 MONTH)) GROUP BY lga ORDER BY avg_amount DESC", "explanation": "Average claim amount grouped by LGA for last month", "confidence": 0.8}}
"""


# ── LLM response parser ───────────────────────────────────────────────────────

def _parse_llm_response(raw: str) -> Tuple[Optional[str], Optional[str], float]:
    clean = re.sub(r"```(?:json)?", "", raw).strip().strip("`").strip()
    try:
        data = json.loads(clean)
        return data.get("sql"), data.get("explanation", ""), float(data.get("confidence", 0.5))
    except (json.JSONDecodeError, ValueError):
        pass
    m = re.search(r'"sql"\s*:\s*"((?:[^"\\]|\\.)*)"', clean, re.DOTALL)
    if m:
        sql = m.group(1).replace('\\"', '"').replace("\\n", "\n")
        return sql, "Parsed via regex fallback", 0.4
    return None, None, 0.0


# ── Cache helpers (org-namespaced) ────────────────────────────────────────────

def _cache_key(query: str, org_id: str, conn_id: str) -> str:
    normalized = query.strip().lower()
    query_hash = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
    return f"hiva:org:{org_id}:{conn_id}:{query_hash}"


async def _check_cache(query: str, org_id: str, conn_id: str) -> Optional[Dict[str, Any]]:
    try:
        from app.core.redis_cache import get_query_cache
        cache = get_query_cache()
        if cache is None or not cache.is_available:
            return None
        key = _cache_key(query, org_id, conn_id)
        raw = await cache._client.get(key)
        if raw is None:
            return None
        result = json.loads(raw)
        logger.info("Cache hit for org=%s conn=%s", org_id, conn_id)
        return result
    except Exception as e:
        logger.debug("Cache check failed: %s", e)
        return None


async def _set_cache(
    query: str,
    org_id: str,
    conn_id: str,
    result: Dict[str, Any],
    ttl_seconds: int = 1800,
):
    try:
        from app.core.redis_cache import get_query_cache
        cache = get_query_cache()
        if cache is None or not cache.is_available:
            return
        key = _cache_key(query, org_id, conn_id)
        serialized = json.dumps(result, default=str)
        await cache._client.setex(key, ttl_seconds, serialized)
        logger.debug("Cache set for org=%s conn=%s", org_id, conn_id)
    except Exception as e:
        logger.debug("Cache set failed: %s", e)


# ── Narrative generation ─────────────────────────────────────────────────────

async def _narrate(
    question: str,
    data: List[Dict[str, Any]],
    org_name: str = "",
) -> str:
    if not data:
        return "No results were found for your query."

    context_name = org_name.strip() or "this organisation"
    row_count = len(data)
    display = data[:20]
    row_lines = "\n".join(
        f"  {i + 1}. " + " | ".join(f"{k}: {v}" for k, v in row.items())
        for i, row in enumerate(display)
    )
    if row_count > 20:
        row_lines += f"\n  ... and {row_count - 20} more rows"

    system_prompt = (
        f"You are an Executive Healthcare Intelligence Assistant for {context_name}.\n\n"
        "Generate a concise, executive-grade insight from the query results provided.\n\n"
        "Rules:\n"
        "1. Use ONLY the data provided — never invent numbers or facts.\n"
        "2. Format: **Insight** -> **Evidence** -> **Implication**\n"
        "3. Keep response under 200 words.\n"
        "4. STRICT: Be purely descriptive. State only what the data shows — nothing more.\n"
        "   - Do NOT write recommendations, advice, or action items.\n"
        "   - Do NOT use phrases like 'should', 'must', 'recommend', 'verify', 'ensure',\n"
        "     'prioritize', 'consider', 'we suggest', 'it is advised'.\n"
        "   - The Implication section must describe what the data pattern means factually,\n"
        "     not what someone should do about it.\n"
        "5. Do NOT address or name any person or organisation in imperative/directive sentences.\n"
        "6. If data is empty, state clearly that no data matches the criteria."
    )

    prompt = (
        f"Question: {question}\n\n"
        f"Query Results ({row_count} row(s)):\n{row_lines}\n\n"
        "Generate an executive insight from the data above."
    )

    try:
        from app.services.groq_client import groq_client
        narrative = await groq_client.generate(
            prompt=prompt,
            system_prompt=system_prompt,
            temperature=0.3,
            max_tokens=500,
        )
        return _redact_pii(narrative)
    except Exception as exc:
        logger.warning("Narrative generation failed: %s", exc)
        if row_count == 1 and len(data[0]) == 1:
            col, val = next(iter(data[0].items()))
            label = col.replace("_", " ").strip()
            return f"**Insight**: {label.title()} for {context_name} is {val}."
        return f"Query returned {row_count} result(s) for {context_name}."


# ── Execution helper ─────────────────────────────────────────────────────────

async def _execute_sql(
    sql: str,
    conn_row: Dict[str, Any],
    org_id: str,
    mgr,  # DynamicConnectionManager
) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
    conn_id = str(conn_row["id"])
    db_type = conn_row.get("db_type", "mysql")
    rows: List[Dict[str, Any]] = []

    try:
        async with mgr.get_connection(conn_id, conn_row, org_id) as (conn, _):
            if db_type == "mysql":
                async with conn.cursor() as cur:
                    await cur.execute(sql)
                    cols = [d[0] for d in cur.description] if cur.description else []
                    raw_rows = await cur.fetchall()
                    for row in raw_rows:
                        rows.append(dict(zip(cols, row)))
            elif db_type == "sqlite":
                async with conn.execute(sql) as cur:
                    cols = [d[0] for d in cur.description] if cur.description else []
                    raw_rows = await cur.fetchall()
                    for row in raw_rows:
                        rows.append(dict(zip(cols, row)))
            else:
                records = await conn.fetch(sql)
                for rec in records:
                    rows.append(dict(rec))
        return _scrub_sensitive_columns(rows), None
    except Exception as exc:
        return None, str(exc)


# ── MongoDB helpers ───────────────────────────────────────────────────────────

# Allowlist of pipeline stages permitted in read-only mode.
_MONGO_ALLOWED_STAGES = frozenset({
    "$match", "$group", "$sort", "$project", "$count", "$limit", "$skip",
    "$lookup", "$unwind", "$addFields", "$set", "$replaceRoot", "$facet",
    "$bucket", "$bucketAuto", "$sample", "$sortByCount", "$redact",
    "$geoNear", "$graphLookup",
})

# Operators that must never appear anywhere in a pipeline (code execution / writes).
_MONGO_BLOCKED_OPERATORS = frozenset({
    "$where", "$function", "$accumulator",
    "$out", "$merge",
})


def _check_blocked_mongo_ops(obj: Any) -> Optional[str]:
    """Recursively scan a pipeline value for blocked operators."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in _MONGO_BLOCKED_OPERATORS:
                return f"Operator {k!r} is not permitted"
            err = _check_blocked_mongo_ops(v)
            if err:
                return err
    elif isinstance(obj, list):
        for item in obj:
            err = _check_blocked_mongo_ops(item)
            if err:
                return err
    return None


def _validate_mongo_pipeline(pipeline: Any) -> Optional[str]:
    """Return an error string if the pipeline is unsafe or malformed, else None."""
    if not isinstance(pipeline, list):
        return "Pipeline must be a JSON array"
    for stage in pipeline:
        if not isinstance(stage, dict):
            return f"Invalid pipeline stage (not an object): {stage!r}"
        for key in stage:
            if key not in _MONGO_ALLOWED_STAGES:
                return f"Stage {key!r} is not permitted in read-only mode"
        err = _check_blocked_mongo_ops(stage)
        if err:
            return err
    return None


def _bson_to_python(v: Any) -> Any:
    """Recursively convert BSON-specific types to JSON-serializable Python."""
    cls = type(v).__name__
    if cls in ("ObjectId", "Decimal128", "Binary", "UUID", "Code"):
        return str(v)
    if cls == "datetime":
        return v.isoformat()
    if isinstance(v, dict):
        return {k: _bson_to_python(val) for k, val in v.items()}
    if isinstance(v, list):
        return [_bson_to_python(i) for i in v]
    return v


def _compact_mongo_schema(schema: Dict[str, Any], max_collections: int = MAX_SCHEMA_TABLES) -> str:
    """Render MongoDB collection schema as a compact text block for LLM prompts."""
    tables = schema.get("tables", [])
    tables_sorted = sorted(
        tables, key=lambda t: t.get("estimated_rows", 0), reverse=True
    )[:max_collections]
    lines = [f"-- Database: {schema.get('database', 'unknown')} (mongodb)"]
    for tbl in tables_sorted:
        doc_count = tbl.get("estimated_rows", 0)
        hint = f"~{doc_count:,} documents" if doc_count else "document count unknown"
        lines.append(f"\n-- COLLECTION {tbl['name']} ({hint})")
        safe_cols = [
            col for col in tbl.get("columns", [])
            if not _is_blocked_column(col.get("name", ""))
        ][:_DDL_COL_CAP]
        for col in safe_cols:
            optional_hint = " (optional)" if col.get("nullable", True) else ""
            lines.append(f"  {col['name']}: {col['type']}{optional_hint}")
    return "\n".join(lines)


def _build_mongo_system_prompt(collection_schema: str) -> str:
    return f"""You are a MongoDB expert generating read-only aggregation pipeline queries.

DATABASE SCHEMA (collections and sampled fields):
{collection_schema}

RULES:
1. Return ONLY valid JSON: {{"pipeline": [...], "collection": "name", "explanation": "...", "confidence": 0.0-1.0}}
2. "pipeline" must be a valid MongoDB aggregation pipeline (array of stage objects).
3. "collection" must be one of the collections listed in the schema above.
4. Only use these pipeline stages: $match $group $sort $project $count $limit $skip $lookup $unwind $addFields $set $replaceRoot $facet $bucket $bucketAuto $sample $sortByCount $redact.
5. Do NOT use $out, $merge, $where, $function, $accumulator, or any admin/write operators.
6. Always add a $limit stage (max 1000) unless the pipeline is a pure $count.
7. Use $match for filters, $group for aggregations, $sort for ordering, $project to shape output.
8. Confidence: 1.0 = certain field/collection match, 0.5 = reasonable guess, 0.3 = low confidence.

FEW-SHOT EXAMPLES:
User: How many patient documents are there?
Assistant: {{"pipeline": [{{"$count": "total_patients"}}], "collection": "patients", "explanation": "Counts all documents in the patients collection", "confidence": 0.95}}

User: Top 5 facilities by encounter count
Assistant: {{"pipeline": [{{"$group": {{"_id": "$facility_name", "count": {{"$sum": 1}}}}}}, {{"$sort": {{"count": -1}}}}, {{"$limit": 5}}], "collection": "encounters", "explanation": "Groups encounters by facility_name and returns top 5", "confidence": 0.85}}

User: Average claim amount per state
Assistant: {{"pipeline": [{{"$group": {{"_id": "$state", "avg_amount": {{"$avg": "$amount"}}}}}}, {{"$sort": {{"avg_amount": -1}}}}, {{"$limit": 50}}], "collection": "claims", "explanation": "Average claim amount grouped by state", "confidence": 0.80}}
"""


def _parse_mongo_response(
    raw: str,
) -> Tuple[Optional[List], Optional[str], Optional[str], float]:
    """Parse LLM response into (pipeline, collection, explanation, confidence)."""
    clean = re.sub(r"```(?:json)?", "", raw).strip().strip("`").strip()
    try:
        data = json.loads(clean)
        pipeline = data.get("pipeline")
        collection = data.get("collection")
        explanation = data.get("explanation", "")
        confidence = float(data.get("confidence", 0.5))
        if isinstance(pipeline, list) and collection:
            return pipeline, str(collection), explanation, confidence
    except (json.JSONDecodeError, ValueError):
        pass
    return None, None, None, 0.0


async def _execute_mql(
    pipeline: List[Any],
    collection_name: str,
    conn_row: Dict[str, Any],
    org_id: str,
    mgr,
    max_rows: int = 1000,
) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
    """Execute a MongoDB aggregation pipeline and return (rows, error_string)."""
    conn_id = str(conn_row["id"])
    try:
        async with mgr.get_connection(conn_id, conn_row, org_id) as (db, _):
            coll = db[collection_name]
            safe_pipeline = list(pipeline)
            # Enforce max_rows via $limit if the pipeline has no $limit stage
            if not any("$limit" in stage for stage in safe_pipeline):
                safe_pipeline.append({"$limit": max_rows})

            cursor = coll.aggregate(safe_pipeline)
            raw_docs = await cursor.to_list(length=max_rows)

        rows: List[Dict[str, Any]] = [
            {k: _bson_to_python(v) for k, v in doc.items()} for doc in raw_docs
        ]
        return _scrub_sensitive_columns(rows), None
    except Exception as exc:
        return None, str(exc)


# ── Main engine ──────────────────────────────────────────────────────────────

class UniversalNL2SQLEngine:
    """
    End-to-end NL-to-SQL pipeline for org-owned databases.

    Parameters
    ----------
    platform_pool       asyncpg.Pool for the platform metadata DB (or None).
    connection_manager  DynamicConnectionManager singleton (or None).
    crypto              CredentialCrypto singleton (or None).
    """

    def __init__(
        self,
        platform_pool,  # asyncpg.Pool or None
        connection_manager,  # DynamicConnectionManager or None
        crypto,  # CredentialCrypto or None
    ):
        self._platform_pool = platform_pool
        self._mgr = connection_manager
        self._crypto = crypto

    async def run(
        self,
        query: str,
        org_id: str,
        connection_id: Optional[str],
        user_id: str = "",
        session_id: Optional[str] = None,
        max_rows: int = 1000,
        narrate: bool = True,
        org_name: str = "",
    ) -> UniversalQueryResult:
        """
        Execute the full pipeline and return a UniversalQueryResult.
        """
        t_start = time.monotonic()

        # ── Guard: infrastructure must be available ──────────────────────────
        if not self._platform_pool or not self._mgr:
            return UniversalQueryResult(
                success=False,
                answer=None,
                data=None,
                sql_query=None,
                explanation=None,
                confidence=0.0,
                execution_ms=int((time.monotonic() - t_start) * 1000),
                row_count=0,
                query_id=None,
                error="Platform infrastructure not available",
            )

        # ── Resolve connection_id if not provided ──────────────────────────
        resolved_conn_id = connection_id
        if not resolved_conn_id:
            # First: look in synced_connections (Port 8400 bridge path)
            try:
                from app.repositories.synced_connection_repo import SyncedConnectionRepository
                sync_repo = SyncedConnectionRepository(self._platform_pool)
                primary = await sync_repo.get_primary(org_id)
                if primary:
                    resolved_conn_id = primary["connection_id"]
            except Exception as exc:
                logger.warning("Primary connection lookup failed for org %s: %s", org_id, exc)

        if not resolved_conn_id:
            # Fallback: look in org_db_connections (direct Platform API path)
            try:
                from app.repositories.org_connection_repo import OrgConnectionRepository
                direct_repo = OrgConnectionRepository(self._platform_pool)
                direct_rows = await direct_repo.list_by_org(org_id)
                primary_row = next(
                    (r for r in direct_rows if r.get("is_primary") and r.get("status") == "active"),
                    None,
                ) or next(
                    (r for r in direct_rows if r.get("status") == "active"),
                    None,
                )
                if primary_row:
                    resolved_conn_id = primary_row["id"]
            except Exception as exc:
                logger.warning("Direct connection fallback failed for org %s: %s", org_id, exc)

        if not resolved_conn_id:
            return UniversalQueryResult(
                success=False,
                answer=None,
                data=None,
                sql_query=None,
                explanation=None,
                confidence=0.0,
                execution_ms=int((time.monotonic() - t_start) * 1000),
                row_count=0,
                query_id=None,
                error="No primary database is configured for your organisation. Register a database connection first.",
            )

        # ── Fetch connection row ─────────────────────────────────────────────
        from app.repositories.org_connection_repo import OrgConnectionRepository
        repo = OrgConnectionRepository(self._platform_pool)
        conn_row = await repo.get_by_id(resolved_conn_id, org_id)
        if not conn_row:
            return UniversalQueryResult(
                success=False,
                answer=None,
                data=None,
                sql_query=None,
                explanation=None,
                confidence=0.0,
                execution_ms=int((time.monotonic() - t_start) * 1000),
                row_count=0,
                query_id=None,
                error=f"Connection {resolved_conn_id!r} not found or access denied",
            )

        db_type = conn_row.get("db_type", "mysql")

        # ── Step 1: Conversational short-circuit ─────────────────────────────
        if _is_conversational(query):
            return UniversalQueryResult(
                success=True,
                answer=_conversational_response(query),
                data=None,
                sql_query=None,
                explanation="conversational",
                confidence=1.0,
                execution_ms=int((time.monotonic() - t_start) * 1000),
                row_count=0,
                query_id=None,
                error=None,
            )

        # ── Step 2: Intent classification ───────────────────────────────────
        intent = await classify_query_intent(query)
        logger.debug("Intent classified as %r for query: %s", intent, query[:60])

        # ── Step 3: Schema (cache-first) ─────────────────────────────────────
        schema: Optional[Dict[str, Any]] = None
        try:
            from app.services.schema_discovery import get_cached_schema, refresh_schema_cache
            schema = await get_cached_schema(resolved_conn_id, self._platform_pool)
            if not schema:
                schema = await refresh_schema_cache(
                    conn_row, org_id, self._mgr, self._platform_pool,
                    ttl_seconds=settings.SCHEMA_CACHE_TTL_SECONDS,
                )
        except Exception as exc:
            logger.warning("Schema fetch failed for conn %s: %s", resolved_conn_id, exc)

        # ── Step 3b: Schema meta-query short-circuit ─────────────────────────
        if _is_schema_meta_query(query):
            if schema:
                summary = _summarize_schema_for_human(schema)
            else:
                import asyncio as _asyncio
                try:
                    from app.services.connection_sync import crawl_and_cache_schema
                    _asyncio.create_task(crawl_and_cache_schema(
                        connection_id=resolved_conn_id,
                        org_id=org_id,
                        db_type=db_type,
                        platform_pool=self._platform_pool,
                        platform_8400_url=settings.PLATFORM_8400_INTERNAL_URL,
                        internal_secret=settings.INTERNAL_BRIDGE_SECRET or "",
                        sage_url="",
                    ))
                except Exception as _crawl_exc:
                    logger.info("Background crawl trigger failed: %s", _crawl_exc)
                summary = (
                    "Your database is being indexed — this usually takes a few seconds. "
                    "Please try again in a moment."
                )
            return UniversalQueryResult(
                success=True,
                answer=summary,
                data=None,
                sql_query=None,
                explanation="schema_overview",
                confidence=1.0,
                execution_ms=int((time.monotonic() - t_start) * 1000),
                row_count=0,
                query_id=None,
                error=None,
            )

        # ── MongoDB: NL-to-MQL branch (bypasses SQL sanitizer) ──────────────
        if db_type == "mongodb":
            return await self._run_mongodb(
                query=query,
                conn_row=conn_row,
                org_id=org_id,
                schema=schema,
                intent=intent,
                t_start=t_start,
                user_id=user_id,
                max_rows=max_rows,
                narrate=narrate,
                org_name=org_name,
                resolved_conn_id=resolved_conn_id,
            )

        # ── Step 4: Build system prompt ──────────────────────────────────────
        if schema:
            max_tables = getattr(settings, "INTENT_SCHEMA_MAX_TABLES", 12)
            ddl = _compact_ddl_filtered(schema, intent, max_tables)
        else:
            # Schema not yet available — trigger background crawl and refuse
            import asyncio as _asyncio
            try:
                from app.services.connection_sync import crawl_and_cache_schema
                _asyncio.create_task(crawl_and_cache_schema(
                    connection_id=resolved_conn_id,
                    org_id=org_id,
                    db_type=db_type,
                    platform_pool=self._platform_pool,
                    platform_8400_url=settings.PLATFORM_8400_INTERNAL_URL,
                    internal_secret=settings.INTERNAL_BRIDGE_SECRET or "",
                    sage_url="",
                ))
            except Exception as _crawl_exc:
                logger.info("Background crawl trigger failed: %s", _crawl_exc)

            return UniversalQueryResult(
                success=False,
                answer=(
                    "Your database schema is still being indexed — this usually takes "
                    "a few seconds on first use. Please try your question again in a moment."
                ),
                data=None,
                sql_query=None,
                explanation="schema_not_ready",
                confidence=0.0,
                execution_ms=int((time.monotonic() - t_start) * 1000),
                row_count=0,
                query_id=None,
                error="Schema not available",
                intent=intent,
            )

        system_prompt = _build_system_prompt(ddl)

        # ── Step 5: Check cache for identical query ────────────────────────────
        cached = await _check_cache(query, org_id, resolved_conn_id)
        if cached is not None:
            cached["source"] = f"cache:{cached.get('source', 'groq_v2')}"
            cached["execution_ms"] = int((time.monotonic() - t_start) * 1000)
            return UniversalQueryResult(
                success=cached.get("success", True),
                answer=cached.get("answer"),
                data=cached.get("data"),
                sql_query=cached.get("sql_query"),
                explanation=cached.get("explanation"),
                confidence=cached.get("confidence", 0.7),
                execution_ms=cached["execution_ms"],
                row_count=cached.get("row_count", 0),
                query_id=cached.get("query_id"),
                error=cached.get("error"),
                source=cached.get("source"),
            )

        # ── Step 6: LLM → sanitize → execute (with retry) ────────────────────
        from app.services.groq_client import groq_client
        from app.services.universal_sql_sanitizer import sanitize

        sql_query: Optional[str] = None
        explanation: Optional[str] = None
        confidence: float = 0.0
        data: Optional[List[Dict[str, Any]]] = None
        error: Optional[str] = None
        was_blocked = False
        block_reason: Optional[str] = None
        last_error_feedback = ""

        for attempt in range(MAX_RETRIES):
            prompt = query
            if last_error_feedback:
                prompt = (
                    f"Original question: {query}\n\n"
                    f"Previous SQL attempt failed with: {last_error_feedback}\n\n"
                    "Please generate a corrected SQL query."
                )

            try:
                raw_response = await groq_client.generate(
                    prompt=prompt,
                    system_prompt=system_prompt,
                    temperature=0.1,
                    max_tokens=1000,
                )
            except Exception as exc:
                error = f"LLM call failed: {exc}"
                logger.error("Universal LLM error (attempt %d): %s", attempt + 1, exc)
                break

            sql_query, explanation, confidence = _parse_llm_response(raw_response)

            if not sql_query:
                error = "LLM did not return a parseable SQL query"
                last_error_feedback = "The response was not valid JSON with a 'sql' field."
                continue

            # Sanitize
            clean_sql, san_err = sanitize(sql_query, dialect=db_type, max_rows=max_rows)
            if san_err:
                error = f"SQL rejected by safety gate: {san_err}"
                was_blocked = True
                block_reason = san_err
                last_error_feedback = san_err
                sql_query = None
                continue

            sql_query = clean_sql
            was_blocked = False
            block_reason = None

            # Execute
            try:
                data, exec_error = await _execute_sql(sql_query, conn_row, org_id, self._mgr)
                if exec_error:
                    last_error_feedback = exec_error
                    error = exec_error
                    continue
                error = None
                break
            except Exception as exc:
                last_error_feedback = str(exc)
                error = str(exc)
                logger.warning(
                    "SQL execution error (attempt %d/%d): %s", attempt + 1, MAX_RETRIES, exc
                )

        t_exec_ms = int((time.monotonic() - t_start) * 1000)

        # ── Step 7: Optional narrative ─────────────────────────────────────────
        answer: Optional[str] = None
        if data is not None and narrate:
            answer = await _narrate(query, data, org_name)

        # ── Step 8: Metrics ────────────────────────────────────────────────────
        try:
            from app.core.prometheus_metrics import agency_metrics
            agency_metrics.record_chat_query(
                org_id=org_id,
                connection_id=resolved_conn_id,
                success=data is not None,
                latency_seconds=t_exec_ms / 1000,
            )
        except Exception:
            pass

        # ── Step 9: Audit log ──────────────────────────────────────────────────
        query_id: Optional[str] = None
        try:
            from app.repositories.org_connection_repo import QueryAuditRepository
            audit = QueryAuditRepository(self._platform_pool)
            query_id = await audit.log(
                org_id=org_id,
                conn_id=resolved_conn_id,
                user_id=user_id,
                nl_query=query,
                generated_sql=sql_query,
                row_count_returned=len(data) if data else 0,
                execution_ms=t_exec_ms,
                was_blocked=was_blocked,
                block_reason=block_reason,
                client_ip=None,
            )
        except Exception as exc:
            logger.warning("Audit log failed: %s", exc)

        # ── Step 10: Cache successful result ────────────────────────────────────
        if data is not None and not error:
            await _set_cache(
                query, org_id, resolved_conn_id,
                {
                    "success": True,
                    "answer": answer,
                    "data": data,
                    "sql_query": sql_query,
                    "explanation": explanation,
                    "confidence": confidence,
                    "row_count": len(data),
                    "query_id": query_id,
                    "error": None,
                    "source": "groq_v2",
                },
                ttl_seconds=1800,
            )

        return UniversalQueryResult(
            success=data is not None,
            answer=answer,
            data=data,
            sql_query=sql_query,
            explanation=explanation,
            confidence=confidence,
            execution_ms=t_exec_ms,
            row_count=len(data) if data else 0,
            query_id=query_id,
            error=error,
            intent=intent,
            source="groq_v2",
            was_blocked=was_blocked,
            block_reason=block_reason,
        )


    # ── MongoDB NL-to-MQL pipeline ────────────────────────────────────────────

    async def _run_mongodb(
        self,
        *,
        query: str,
        conn_row: Dict[str, Any],
        org_id: str,
        schema: Optional[Dict[str, Any]],
        intent: str,
        t_start: float,
        user_id: str,
        max_rows: int,
        narrate: bool,
        org_name: str,
        resolved_conn_id: str,
    ) -> UniversalQueryResult:
        """MongoDB NL-to-MQL pipeline (runs instead of the SQL path for mongodb connections)."""
        from app.services.groq_client import groq_client

        # Guard: schema must be available to form a useful prompt
        if not schema:
            return UniversalQueryResult(
                success=False,
                answer=(
                    "Your MongoDB schema is still being indexed — this usually takes "
                    "a few seconds on first use. Please try your question again in a moment."
                ),
                data=None,
                sql_query=None,
                explanation="schema_not_ready",
                confidence=0.0,
                execution_ms=int((time.monotonic() - t_start) * 1000),
                row_count=0,
                query_id=None,
                error="Schema not available",
                intent=intent,
            )

        # Cache check
        cached = await _check_cache(query, org_id, resolved_conn_id)
        if cached is not None:
            cached["source"] = f"cache:{cached.get('source', 'groq_mongodb')}"
            cached["execution_ms"] = int((time.monotonic() - t_start) * 1000)
            return UniversalQueryResult(
                success=cached.get("success", True),
                answer=cached.get("answer"),
                data=cached.get("data"),
                sql_query=cached.get("sql_query"),
                explanation=cached.get("explanation"),
                confidence=cached.get("confidence", 0.7),
                execution_ms=cached["execution_ms"],
                row_count=cached.get("row_count", 0),
                query_id=cached.get("query_id"),
                error=cached.get("error"),
                source=cached.get("source"),
                intent=intent,
            )

        max_tables = getattr(settings, "INTENT_SCHEMA_MAX_TABLES", 12)
        collection_schema_text = _compact_mongo_schema(schema, max_tables)
        system_prompt = _build_mongo_system_prompt(collection_schema_text)

        pipeline: Optional[List[Any]] = None
        collection_name: Optional[str] = None
        explanation: Optional[str] = None
        confidence: float = 0.0
        data: Optional[List[Dict[str, Any]]] = None
        error: Optional[str] = None
        was_blocked = False
        block_reason: Optional[str] = None
        last_error_feedback = ""

        for attempt in range(MAX_RETRIES):
            prompt = query
            if last_error_feedback:
                prompt = (
                    f"Original question: {query}\n\n"
                    f"Previous MongoDB pipeline attempt failed with: {last_error_feedback}\n\n"
                    "Please generate a corrected aggregation pipeline."
                )

            try:
                raw_response = await groq_client.generate(
                    prompt=prompt,
                    system_prompt=system_prompt,
                    temperature=0.1,
                    max_tokens=1000,
                )
            except Exception as exc:
                error = f"LLM call failed: {exc}"
                logger.error("MongoDB LLM error (attempt %d): %s", attempt + 1, exc)
                break

            pipeline, collection_name, explanation, confidence = _parse_mongo_response(
                raw_response
            )

            if not pipeline or not collection_name:
                error = "LLM did not return a parseable MongoDB pipeline"
                last_error_feedback = (
                    "The response was not valid JSON with 'pipeline' and 'collection' fields."
                )
                continue

            # Read-only enforcement (allowlist + blocked-operator scan)
            validation_err = _validate_mongo_pipeline(pipeline)
            if validation_err:
                error = f"Pipeline rejected by safety gate: {validation_err}"
                was_blocked = True
                block_reason = validation_err
                last_error_feedback = validation_err
                pipeline = None
                continue

            was_blocked = False
            block_reason = None

            # Execute
            data, exec_error = await _execute_mql(
                pipeline, collection_name, conn_row, org_id, self._mgr, max_rows
            )
            if exec_error:
                last_error_feedback = exec_error
                error = exec_error
                continue
            error = None
            break

        t_exec_ms = int((time.monotonic() - t_start) * 1000)

        # Narrative
        answer: Optional[str] = None
        if data is not None and narrate:
            answer = await _narrate(query, data, org_name)

        # Metrics
        try:
            from app.core.prometheus_metrics import agency_metrics
            agency_metrics.record_chat_query(
                org_id=org_id,
                connection_id=resolved_conn_id,
                success=data is not None,
                latency_seconds=t_exec_ms / 1000,
            )
        except Exception:
            pass

        # Audit log — store the MQL pipeline JSON in place of sql_query
        query_id: Optional[str] = None
        pipeline_json: Optional[str] = (
            json.dumps(pipeline, default=str) if pipeline else None
        )
        try:
            from app.repositories.org_connection_repo import QueryAuditRepository
            audit = QueryAuditRepository(self._platform_pool)
            query_id = await audit.log(
                org_id=org_id,
                conn_id=resolved_conn_id,
                user_id=user_id,
                nl_query=query,
                generated_sql=pipeline_json,
                row_count_returned=len(data) if data else 0,
                execution_ms=t_exec_ms,
                was_blocked=was_blocked,
                block_reason=block_reason,
                client_ip=None,
            )
        except Exception as exc:
            logger.warning("MongoDB audit log failed: %s", exc)

        # Cache successful result
        if data is not None and not error:
            await _set_cache(
                query, org_id, resolved_conn_id,
                {
                    "success": True,
                    "answer": answer,
                    "data": data,
                    "sql_query": pipeline_json,
                    "explanation": explanation,
                    "confidence": confidence,
                    "row_count": len(data),
                    "query_id": query_id,
                    "error": None,
                    "source": "groq_mongodb",
                },
                ttl_seconds=1800,
            )

        return UniversalQueryResult(
            success=data is not None,
            answer=answer,
            data=data,
            sql_query=pipeline_json,
            explanation=explanation,
            confidence=confidence,
            execution_ms=t_exec_ms,
            row_count=len(data) if data else 0,
            query_id=query_id,
            error=error,
            intent=intent,
            source="groq_mongodb",
            was_blocked=was_blocked,
            block_reason=block_reason,
        )


# ── Module-level singleton ────────────────────────────────────────────────────

_universal_engine: Optional[UniversalNL2SQLEngine] = None


def init_universal_engine(
    platform_pool,
    connection_manager,
    crypto,
) -> UniversalNL2SQLEngine:
    """Initialise the global UniversalNL2SQLEngine. Call once in lifespan."""
    global _universal_engine
    _universal_engine = UniversalNL2SQLEngine(
        platform_pool=platform_pool,
        connection_manager=connection_manager,
        crypto=crypto,
    )
    return _universal_engine


def get_universal_engine() -> Optional[UniversalNL2SQLEngine]:
    """Return the singleton."""
    return _universal_engine
