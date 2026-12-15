from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict

MODELS = Path.home() / "AI-Research" / "models"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="EIP_", env_file=".env", extra="ignore")

    owner_dsn: str          # migrations only
    app_dsn: str            # request path; role is subject to row-level security
    redis_url: str
    qdrant_url: str
    qdrant_api_key: str
    jwt_secret: str
    bootstrap_token: str
    token_minutes: int = 60

    embedding_model: str = str(MODELS / "embedding-models/BAAI--bge-small-en-v1.5")
    embedding_dim: int = 384
    query_prefix: str = "Represent this sentence for searching relevant passages: "
    reranker_model: str = str(MODELS / "rerankers/cross-encoder--ms-marco-MiniLM-L6-v2")
    vector_store: str = "pgvector"          # pgvector | qdrant
    chunker: str = "sentence"               # fixed | sentence | heading
    chunk_words: int = 180
    chunk_overlap: int = 30

    llm_provider: str = "ollama"            # ollama | openai_compatible
    llm_base_url: str = "http://127.0.0.1:11434"
    llm_model: str = "qwen3.5-4b-q4"
    llm_api_key: str = ""                   # hosted endpoints only, supplied explicitly
    llm_extra_body: dict = {}               # merged into OpenAI-compatible requests, e.g. chat_template_kwargs
    llm_timeout_s: float = 180

    max_upload_bytes: int = 20_000_000
    rate_limit_per_minute: int = 60
    otlp_endpoint: str = ""                 # e.g. http://127.0.0.1:6006/v1/traces (Phoenix)


settings = Settings()
