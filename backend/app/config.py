import os
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


BACKEND_DIR = Path(__file__).resolve().parent.parent
DEFAULT_SOURCE_TOKEN_LIMIT = 16_000
MAX_SOURCE_TOKEN_LIMIT = 32_000


def is_desktop() -> bool:
    """Return whether the desktop app started this process."""

    return os.environ.get("CODEGRAPH_DESKTOP") == "1"


class Settings(BaseSettings):
    """Application configuration loaded from environment variables and `.env`."""

    # Credentials have no in-code fallbacks; set them in backend/.env.
    # ``repr=False`` keeps a value out of logs and tracebacks that print the settings.
    GITHUB_WEBHOOK_SECRET: str = Field(default="", repr=False)
    GITHUB_TOKEN: str | None = Field(default=None, repr=False)
    NEO4J_URI: str = Field(default="bolt://localhost:7687", repr=False)
    NEO4J_USER: str = Field(default="neo4j", repr=False)
    NEO4J_PASSWORD: str = Field(default="", repr=False)
    # Nothing contacts a paid model provider unless this is set; keys alone do not.
    ENABLE_PAID_API: bool = False
    # Uses an embedding model already installed in Ollama on this machine, if any.
    ENABLE_LOCAL_EMBEDDINGS: bool = True
    # Higher ceilings are available only for questions exploring across files.
    SOURCE_TOKEN_LIMIT: int = Field(
        default=DEFAULT_SOURCE_TOKEN_LIMIT, ge=DEFAULT_SOURCE_TOKEN_LIMIT, le=MAX_SOURCE_TOKEN_LIMIT
    )
    ANTHROPIC_API_KEY: str = Field(default="", repr=False)
    OPENAI_API_KEY: str = Field(default="", repr=False)
    EMBEDDING_CACHE_PATH: str = str(BACKEND_DIR / ".cache" / "embeddings.sqlite3")
    # Browser origins allowed to call the API: the dashboard's dev servers.
    CORS_ORIGINS: list[str] = ["http://localhost:3000", "http://localhost:5173"]

    model_config = SettingsConfigDict(
        # The tests set SETTINGS_ENV_FILE to an empty value so no file is read.
        env_file=os.environ.get("SETTINGS_ENV_FILE", BACKEND_DIR / ".env") or None,
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        hide_input_in_errors=True,
    )

    @property
    def use_local_embeddings(self) -> bool:
        """Whether local embeddings may be used; paid mode has its own."""

        return self.ENABLE_LOCAL_EMBEDDINGS and not self.ENABLE_PAID_API


settings = Settings()
