"""Backend-owned configuration; the local API address is fixed."""

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from .paths import subfolder_path

HOST = "127.0.0.1"
PORT = 8765


class BackendConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    output_dir: str = Field(default="abc", min_length=1)
    subfolder: str = Field(default="", max_length=120)
    database: str = Field(default=".calier.sqlite3", min_length=1)
    concurrency: int = Field(default=4, ge=1, le=32)
    max_file_mb: int = Field(default=250, ge=1, le=10240)


def load_config(path: Path) -> tuple[BackendConfig, Path, Path]:
    path = path.resolve()
    config = BackendConfig.model_validate_json(path.read_text(encoding="utf-8-sig"))
    output = (path.parent / config.output_dir).resolve()
    database = (path.parent / config.database).resolve()
    subfolder_path(output, config.subfolder)
    return config, output, database
