"""Tenant-scoped preference memory.

ChromaDB is the search index; DynamoDB (preferences table, partition key tenant_id) is the
durable copy, because Lambda has no persistent disk. On first use of a tenant in a warm
container, that tenant's preferences are loaded from DynamoDB into Chroma.

Isolation rules enforced here:
  * every record carries metadata {"tenant_id": ...}
  * every Chroma read uses where={"tenant_id": <id>}
  * the id is validated first (fail closed), and results are re-checked afterwards.
"""
import hashlib
import re
import threading
import uuid
from datetime import datetime, timezone

import chromadb
from boto3.dynamodb.conditions import Key

import config
from tenancy import require_tenant_id

DIM = 256
_state = {}
_init_lock = threading.Lock()


class PreferenceLimitError(ValueError):
    """The tenant already stores the maximum number of preferences."""


def _embed(text):
    """Small deterministic hashed bag-of-words embedding (no model download, no network).
    Good enough for short preference notes; swap for Bedrock Titan embeddings if needed."""
    vec = [0.0] * DIM
    for tok in re.findall(r"[a-z0-9]+", text.lower()):
        h = int(hashlib.md5(tok.encode()).hexdigest(), 16)
        vec[h % DIM] += 1.0 if (h >> 8) % 2 == 0 else -1.0
        vec[(h >> 16) % DIM] += 0.5
    norm = sum(v * v for v in vec) ** 0.5 or 1.0
    return [v / norm for v in vec]


def reset():
    _state.clear()


def _collection():
    with _init_lock:
        if "col" in _state:
            return _state["col"]
        client = chromadb.EphemeralClient()
        try:
            client.delete_collection("preferences")
        except Exception:
            pass
        _state["col"] = client.create_collection("preferences", embedding_function=None,
                                                 metadata={"hnsw:space": "cosine"})
        _state["loaded"] = set()
        return _state["col"]


def _hydrate(tenant_id):
    col = _collection()
    if tenant_id in _state["loaded"]:
        return
    kwargs = {"KeyConditionExpression": Key("tenant_id").eq(tenant_id)}
    loaded = 0
    while loaded < config.MAX_PREFS_PER_TENANT:  # paginated and bounded per tenant
        resp = config.table(config.PREFS_TABLE).query(**kwargs)
        for item in resp["Items"][: config.MAX_PREFS_PER_TENANT - loaded]:
            col.upsert(ids=[f"{tenant_id}:{item['pref_id']}"], documents=[item["text"]],
                       embeddings=[_embed(item["text"])], metadatas=[{"tenant_id": tenant_id}])
            loaded += 1
        if "LastEvaluatedKey" not in resp:
            break
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    _state["loaded"].add(tenant_id)


def save_preference(tenant_id, text):
    tenant_id = require_tenant_id(tenant_id)
    if not isinstance(text, str) or not text.strip():
        raise ValueError("text is required")
    text = text.strip()[:500]
    _hydrate(tenant_id)
    stored = config.table(config.PREFS_TABLE).query(
        KeyConditionExpression=Key("tenant_id").eq(tenant_id), Select="COUNT")["Count"]
    # Guardrail: per-tenant limit on stored preferences (bounds memory growth).
    if stored >= config.MAX_PREFS_PER_TENANT:
        raise PreferenceLimitError(f"preference limit of {config.MAX_PREFS_PER_TENANT} reached")
    pref_id = uuid.uuid4().hex[:12]
    config.table(config.PREFS_TABLE).put_item(Item={
        "tenant_id": tenant_id, "pref_id": pref_id, "text": text,
        "created_at": datetime.now(timezone.utc).isoformat()})
    _collection().upsert(ids=[f"{tenant_id}:{pref_id}"], documents=[text], embeddings=[_embed(text)],
                         metadatas=[{"tenant_id": tenant_id}])
    return {"pref_id": pref_id, "text": text}


def recall_preferences(tenant_id, query, k=5):
    tenant_id = require_tenant_id(tenant_id)  # fail closed: no id, no query
    _hydrate(tenant_id)
    col = _collection()
    # Guardrail: every ChromaDB read is filtered to this tenant.
    where = {"tenant_id": tenant_id}
    count = len(col.get(where=where, include=[])["ids"])
    if count == 0:
        return []
    res = col.query(query_embeddings=[_embed(query or "")], n_results=min(k, count), where=where,
                    include=["documents", "metadatas"])
    out = []
    for doc, meta in zip(res["documents"][0], res["metadatas"][0]):
        # Guardrail: second check. A record from another tenant must never be returned.
        if meta.get("tenant_id") != tenant_id:  # defence in depth; must never trigger
            raise RuntimeError("isolation violation: foreign record returned by memory store")
        out.append(doc)
    return out
