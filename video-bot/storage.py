"""Cloudflare R2 upload and the list of links with an expiry time."""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any


class R2Storage:
    """Small Cloudflare R2 client (S3 API). boto3 loads only on first use, to save RAM."""

    def __init__(self, account_id: str, access_key_id: str, secret_access_key: str, bucket: str) -> None:
        self._account_id = account_id
        self._access_key_id = access_key_id
        self._secret_access_key = secret_access_key
        self._bucket = bucket
        self._client: Any = None
        self._lock = threading.Lock()

    @property
    def configured(self) -> bool:
        return bool(
            self._account_id and self._access_key_id and self._secret_access_key and self._bucket
        )

    def _get_client(self) -> Any:
        with self._lock:
            if self._client is None:
                import boto3
                from botocore.config import Config

                self._client = boto3.client(
                    "s3",
                    endpoint_url=f"https://{self._account_id}.r2.cloudflarestorage.com",
                    aws_access_key_id=self._access_key_id,
                    aws_secret_access_key=self._secret_access_key,
                    region_name="auto",
                    config=Config(
                        signature_version="s3v4",
                        retries={"max_attempts": 3},
                        connect_timeout=30,
                        read_timeout=600,
                    ),
                )
            return self._client

    def upload(self, local_path: Path, key: str) -> None:
        client = self._get_client()
        with open(local_path, "rb") as fh:
            client.put_object(Bucket=self._bucket, Key=key, Body=fh)

    def presigned_url(self, key: str, expires_in: int, filename: str | None = None) -> str:
        client = self._get_client()
        params: dict[str, Any] = {"Bucket": self._bucket, "Key": key}
        if filename:
            safe = "".join(
                ch for ch in filename if ch.isascii() and (ch.isalnum() or ch in " ._-()")
            ).strip() or "video"
            if "." not in safe:
                safe += ".mp4"
            params["ResponseContentDisposition"] = f'attachment; filename="{safe}"'
        return client.generate_presigned_url("get_object", Params=params, ExpiresIn=expires_in)

    def delete(self, key: str) -> None:
        self._get_client().delete_object(Bucket=self._bucket, Key=key)


class LinkStore:
    """Keeps uploaded file keys with their expiry time in a small JSON file."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._items: list[dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                self._items = [item for item in data if isinstance(item, dict) and item.get("key")]
        except FileNotFoundError:
            self._items = []
        except Exception:
            self._items = []

    def _save(self) -> None:
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._items), encoding="utf-8")
        os.replace(tmp, self._path)

    def add(self, key: str, expires_at: float, chat_id: int | None, message_id: int | None) -> None:
        self._items.append(
            {
                "key": key,
                "expires_at": expires_at,
                "chat_id": chat_id,
                "message_id": message_id,
            }
        )
        self._save()

    def remove(self, key: str) -> None:
        self._items = [item for item in self._items if item.get("key") != key]
        self._save()

    def due(self, now: float) -> list[dict[str, Any]]:
        return [item for item in self._items if float(item.get("expires_at") or 0) <= now]


def new_key(prefix: str = "videos", ext: str = "mp4") -> str:
    return f"{prefix}/{time.strftime('%Y%m%d')}/{uuid.uuid4().hex}.{ext}"
