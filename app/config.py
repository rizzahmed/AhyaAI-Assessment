import os
import tempfile
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Everything comes from environment variables. There are no default secrets on purpose:
    the app refuses to start if DATABASE_URL or JWT_SECRET is missing."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str  # postgresql+asyncpg://user:pass@host:5432/db
    redis_url: str = "redis://localhost:6379/0" #fallback to default redis url if not provided
    jwt_secret: str
    jwt_algorithm: str = "HS256"
    access_token_minutes: int = 15
    refresh_token_days: int = 7

    idempotency_ttl_hours: int = 24

    # S3 (on AWS the app uses its IAM role: leave the keys empty. For MinIO/LocalStack set the endpoint and keys)
    s3_bucket: str = "expense-receipts"
    s3_region: str = "us-east-1"
    s3_endpoint_url: str | None = None
    aws_access_key_id: str | None = None
    aws_secret_access_key: str | None = None
    receipt_max_bytes: int = 5 * 1024 * 1024
    receipt_upload_seconds: int = 10 * 60
    receipt_download_seconds: int = 15 * 60

    # CSV import
    import_max_rows: int = 100_000
    import_max_bytes: int = 50 * 1024 * 1024
    import_batch_size: int = 1000
    import_tmp_dir: str = os.path.join(tempfile.gettempdir(), "expense-imports")
    import_max_errors_stored: int = 1000
    import_stale_minutes: int = 10

    # worker
    worker_batch_size: int = 200
    worker_poll_seconds: float = 1.0
    worker_pause_seconds: float = 0.05  # small pause between full batches so a big backlog cannot hog the database
    worker_max_attempts: int = 5

    # login rate limit: max attempts per email in the window
    login_max_attempts: int = 5
    login_window_seconds: int = 15 * 60


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
