"""Embedding, reranking and LLM adapters. Switching models is configuration only."""
import threading
from dataclasses import dataclass
from functools import lru_cache

import httpx
import torch

from .config import settings

DEVICE = "mps" if torch.backends.mps.is_available() else "cpu"
_lock = threading.Lock()      # MPS models are shared by request threads


@lru_cache(maxsize=2)
def embedder(path=None):
    from sentence_transformers import SentenceTransformer
    return SentenceTransformer(path or settings.embedding_model, device=DEVICE, trust_remote_code=False)


@lru_cache(maxsize=2)
def reranker(path=None):
    from sentence_transformers import CrossEncoder
    return CrossEncoder(path or settings.reranker_model, device=DEVICE, trust_remote_code=False, max_length=512)


def embed_documents(texts):
    with _lock:
        return embedder().encode(texts, normalize_embeddings=True, batch_size=32)


def embed_query(q):
    with _lock:
        return embedder().encode(settings.query_prefix + q, normalize_embeddings=True)


def rerank_scores(q, texts):
    with _lock:
        return reranker().predict([(q, t) for t in texts]).tolist()


@dataclass
class Completion:
    text: str
    prompt_tokens: int
    completion_tokens: int


class Ollama:
    def complete(self, messages, max_tokens=512, schema=None):
        body = {"model": settings.llm_model, "messages": messages, "stream": False, "think": False,
                "options": {"temperature": 0, "seed": 0, "num_predict": max_tokens, "num_ctx": 8192}}
        if schema:
            body["format"] = schema
        r = httpx.post(f"{settings.llm_base_url}/api/chat", json=body, timeout=settings.llm_timeout_s)
        r.raise_for_status()
        d = r.json()
        return Completion(d["message"]["content"], d.get("prompt_eval_count", 0), d.get("eval_count", 0))


class OpenAICompatible:
    """mlx_lm.server, llama-server, `transformers serve`, vLLM, or a hosted API with an explicit key."""
    def complete(self, messages, max_tokens=512, schema=None):
        body = {"model": settings.llm_model, "messages": messages, "temperature": 0, "max_tokens": max_tokens, **settings.llm_extra_body}
        if schema:
            body["response_format"] = {"type": "json_schema", "json_schema": {"name": "out", "schema": schema, "strict": True}}
        h = {"Authorization": f"Bearer {settings.llm_api_key}"} if settings.llm_api_key else {}
        r = httpx.post(f"{settings.llm_base_url}/v1/chat/completions", json=body, headers=h, timeout=settings.llm_timeout_s)
        r.raise_for_status()
        d = r.json()
        u = d.get("usage") or {}
        return Completion(d["choices"][0]["message"]["content"] or "", u.get("prompt_tokens", 0), u.get("completion_tokens", 0))


def llm():
    return {"ollama": Ollama, "openai_compatible": OpenAICompatible}[settings.llm_provider]()
