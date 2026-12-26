"""Settings for the video downloader bot. All values come from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def load_env_file(path: Path) -> None:
    """Read KEY=VALUE lines from a .env file. Real environment variables win."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a whole number") from exc


@dataclass(frozen=True)
class Settings:
    bot_token: str
    r2_account_id: str
    r2_access_key_id: str
    r2_secret_access_key: str
    r2_bucket: str
    link_expire_hours: int
    direct_limit_mb: int
    max_file_mb: int
    max_duration_min: int
    allowed_user_ids: frozenset[int]
    tmp_dir: Path
    state_dir: Path

    @property
    def direct_limit_bytes(self) -> int:
        return self.direct_limit_mb * 1024 * 1024

    @property
    def max_file_bytes(self) -> int:
        return self.max_file_mb * 1024 * 1024

    @property
    def r2_endpoint(self) -> str:
        return f"https://{self.r2_account_id}.r2.cloudflarestorage.com"

    @property
    def r2_ready(self) -> bool:
        return bool(
            self.r2_account_id
            and self.r2_access_key_id
            and self.r2_secret_access_key
            and self.r2_bucket
        )


def load_settings() -> Settings:
    load_env_file(Path(__file__).with_name(".env"))
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN is missing. Save it in the project secrets or the host environment."
        )

    users_raw = os.environ.get("ALLOWED_USER_IDS", "").replace(" ", "")
    try:
        allowed = frozenset(int(part) for part in users_raw.split(",") if part)
    except ValueError as exc:
        raise ValueError("ALLOWED_USER_IDS must be user IDs separated by commas") from exc

    settings = Settings(
        bot_token=token,
        r2_account_id=os.environ.get("R2_ACCOUNT_ID", "").strip(),
        r2_access_key_id=os.environ.get("R2_ACCESS_KEY_ID", "").strip(),
        r2_secret_access_key=os.environ.get("R2_SECRET_ACCESS_KEY", "").strip(),
        r2_bucket=os.environ.get("R2_BUCKET_NAME", "").strip(),
        link_expire_hours=_env_int("LINK_EXPIRE_HOURS", 6),
        direct_limit_mb=_env_int("DIRECT_LIMIT_MB", 45),
        max_file_mb=_env_int("MAX_FILE_MB", 500),
        max_duration_min=_env_int("MAX_DURATION_MIN", 180),
        allowed_user_ids=allowed,
        tmp_dir=Path(os.environ.get("TMP_DIR", "tmp")),
        state_dir=Path(os.environ.get("STATE_DIR", "state")),
    )
    settings.tmp_dir.mkdir(parents=True, exist_ok=True)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    return settings
