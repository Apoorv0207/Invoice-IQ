"""
Gemini client — one place for every model call (google-genai SDK, async).

LangSmith traces these automatically when LANGSMITH_TRACING=true.
"""

import json

from google import genai
from google.genai import types
from langsmith import traceable

import config

_client = None


def client() -> genai.Client:
    global _client
    if _client is None:
        # Retry rate limits (free tier: 15 req/min) and transient 5xx with backoff:
        # waits ~5, 10, 20, 40 s. Runs in the background task, so the wait is fine.
        _client = genai.Client(api_key=config.GEMINI_API_KEY, http_options=types.HttpOptions(
            retry_options=types.HttpRetryOptions(
                attempts=5, initial_delay=5, max_delay=60, http_status_codes=[429, 500, 503, 504])))
    return _client


def _drop_bytes(inputs: dict) -> dict:
    # Keep multi-MB invoice files out of the traces.
    return {k: v for k, v in inputs.items() if k != "file_bytes"}


@traceable(run_type="llm", name="gemini_json", process_inputs=_drop_bytes)
async def generate_json(prompt: str, file_bytes: bytes = None, mime_type: str = None):
    """Prompt (+ optional document) → parsed JSON. JSON mode, no fence-stripping."""
    contents = [prompt]
    if file_bytes:
        contents.append(types.Part.from_bytes(data=file_bytes, mime_type=mime_type))
    response = await client().aio.models.generate_content(
        model=config.GEMINI_MODEL,
        contents=contents,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0,
        ),
    )
    try:
        return json.loads(response.text)
    except (TypeError, json.JSONDecodeError) as e:
        raise ValueError(f"Gemini returned invalid JSON: {e} | raw: {(response.text or '')[:300]}")


@traceable(run_type="embedding", name="gemini_embed")
async def embed(text: str, task_type: str = "RETRIEVAL_QUERY") -> list[float]:
    response = await client().aio.models.embed_content(
        model=config.EMBEDDING_MODEL,
        contents=text,
        config=types.EmbedContentConfig(task_type=task_type),
    )
    return response.embeddings[0].values
