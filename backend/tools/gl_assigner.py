"""
GL Code Assigner — RAG-based semantic GL code assignment.
Embeds line item descriptions with gemini-embedding-001 (3072 dims), cached in
Redis, then searches MongoDB Atlas Vector Search for the closest GL codes.
"""

import asyncio
import hashlib
import json

import config
from services.gemini import embed
from services.mongodb import gl_codes_col
from services.redis_cache import get_redis

UNCLASSIFIED = {"gl_code": "9999", "gl_description": "Unclassified", "confidence": 0, "category": "Unknown"}


async def embed_cached(text: str) -> list:
    """Embedding with a Redis cache — repeat vendors send the same descriptions."""
    key = "emb:" + hashlib.sha1(f"{config.EMBEDDING_MODEL}:{text}".encode()).hexdigest()
    r = await get_redis()
    if r:
        try:
            if hit := await r.get(key):
                return json.loads(hit)
        except Exception:
            pass
    emb = await embed(text)
    if r:
        try:
            await r.set(key, json.dumps(emb), ex=config.EMBEDDING_CACHE_TTL)
        except Exception:
            pass
    return emb


async def gl_candidates(description: str, k: int = 3) -> list[dict]:
    """Top-k GL codes by vector similarity. Score is Atlas vectorSearchScore × 100."""
    pipeline = [
        {"$vectorSearch": {
            "index": config.GL_VECTOR_INDEX,
            "path": "embedding",
            "queryVector": await embed_cached(description),
            "numCandidates": max(20, k * 10),
            "limit": k,
        }},
        {"$project": {"_id": 0, "code": 1, "description": 1, "category": 1,
                      "score": {"$meta": "vectorSearchScore"}}},
    ]
    results = await gl_codes_col().aggregate(pipeline).to_list(k)
    return [
        {"gl_code": r.get("code"), "gl_description": r.get("description"),
         "category": r.get("category"), "confidence": round(r.get("score", 0) * 100, 1)}
        for r in results
    ]


async def assign_gl_code(line_item_description: str) -> dict:
    best = await gl_candidates(line_item_description, k=1)
    return best[0] if best else UNCLASSIFIED


async def assign_gl_codes_batch(line_items: list) -> list:
    """Assign GL codes to all line items in parallel."""
    async def enrich(item: dict) -> dict:
        if not item.get("description"):
            return item
        gl = await assign_gl_code(item["description"])
        return {**item, "gl_code": gl["gl_code"], "gl_description": gl["gl_description"],
                "gl_confidence": gl["confidence"], "gl_category": gl["category"]}

    return list(await asyncio.gather(*(enrich(i) for i in line_items)))
