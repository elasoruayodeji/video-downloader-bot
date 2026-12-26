"""Link checks and video downloads with yt-dlp + ffmpeg."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

import imageio_ffmpeg
import yt_dlp
from yt_dlp.utils import DownloadError as YtDlpError

QUALITIES = (360, 720, 1080)

_URL_RE = re.compile(r"https?://[^\s<>\"']+")
_HASHTAG_RE = re.compile(r"#\S+")
_SPACE_RE = re.compile(r"\s+")
_PRIVATE_PREFIXES = ("localhost", "127.", "10.", "192.168.", "169.254.", "172.16.", "0.")


class BotDownloadError(Exception):
    """A download error with a short message that is safe to show to the user."""


@dataclass(frozen=True)
class VideoInfo:
    url: str
    title: str
    duration: int | None
    uploader: str | None
    uploader_id: str | None
    max_height: int | None


@dataclass(frozen=True)
class DownloadedFile:
    path: Path
    size_bytes: int
    title: str


def clean_title(title: str | None) -> str:
    """Remove hashtags and extra spaces from a video title."""
    text = _HASHTAG_RE.sub(" ", title or "")
    text = _SPACE_RE.sub(" ", text).strip(" -_|:")
    return text[:200] or "Video"


def extract_url(text: str) -> str | None:
    match = _URL_RE.search(text or "")
    if not match:
        return None
    return match.group(0).rstrip(").,;!?")


def is_safe_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    host = parts.hostname.lower()
    if host.endswith((".local", ".internal", ".localhost")):
        return False
    if host.startswith(_PRIVATE_PREFIXES):
        return False
    return True


def format_selector(height: int) -> str:
    return (
        f"bv*[height<={height}][ext=mp4]+ba[ext=m4a]/"
        f"bv*[height<={height}]+ba/"
        f"b[height<={height}]/"
        f"b"
    )


def _friendly_error(message: str, max_mb: int) -> str:
    low = message.lower()
    if "unsupported url" in low:
        return "This site is not supported."
    if "age" in low and ("restrict" in low or "confirm" in low or "sign in" in low):
        return "This video has an age limit. The site needs an account to open it."
    if "private video" in low or "login" in low or "sign in" in low or "cookies" in low:
        return "This video is private or needs a login."
    if "requested format is not available" in low:
        return f"No version of this video fits the {max_mb} MB limit. Try a lower quality."
    if "larger than max" in low or "max-filesize" in low or "filesize" in low:
        return f"The file is bigger than the {max_mb} MB limit."
    if "geo" in low and "block" in low:
        return "This video is blocked in the server's country."
    if "live event" in low or "not started" in low or "premieres" in low:
        return "This live video has not started yet."
    if "unavailable" in low or "not available" in low or "removed" in low or "not found" in low:
        return "This video is not available."
    return "Could not download this video. Try again or use another link."


def _ffmpeg_location() -> str | None:
    try:
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def _first_video(info: dict | None) -> dict:
    if not info:
        raise BotDownloadError("Could not read this link.")
    if info.get("_type") == "playlist":
        entries = [entry for entry in (info.get("entries") or []) if entry]
        if not entries:
            raise BotDownloadError("This link has no playable video.")
        return entries[0]
    return info


def probe(url: str, max_mb: int = 500) -> VideoInfo:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "socket_timeout": 30,
        "cachedir": False,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
        info = _first_video(info)
    except BotDownloadError:
        raise
    except YtDlpError as exc:
        raise BotDownloadError(_friendly_error(str(exc), max_mb)) from exc
    except Exception as exc:
        raise BotDownloadError("Could not read this link.") from exc

    heights = [
        int(f["height"])
        for f in (info.get("formats") or [])
        if isinstance(f.get("height"), (int, float)) and f.get("height")
    ]
    duration = info.get("duration")
    return VideoInfo(
        url=info.get("webpage_url") or url,
        title=clean_title(info.get("title")),
        duration=int(duration) if duration else None,
        uploader=info.get("uploader") or info.get("channel"),
        uploader_id=info.get("uploader_id"),
        max_height=max(heights) if heights else None,
    )


def extract_audio(video_path: Path, out_dir: Path, title: str) -> DownloadedFile | None:
    """Make an MP3 file from the audio track of a video file. Returns None if there is no audio."""
    ffmpeg = _ffmpeg_location()
    if not ffmpeg:
        return None
    out_path = Path(out_dir) / "audio.mp3"
    cmd = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(video_path),
        "-vn",
        "-map",
        "0:a:0?",
        "-c:a",
        "libmp3lame",
        "-q:a",
        "2",
        str(out_path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=600)
    except Exception:
        return None
    if proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
        return None
    return DownloadedFile(path=out_path, size_bytes=out_path.stat().st_size, title=title)


def download(
    url: str,
    height: int,
    tmp_dir: Path,
    max_bytes: int,
    on_progress: Callable[[float | None, float | None, float | None], None] | None = None,
) -> DownloadedFile:
    tmp_dir = Path(tmp_dir)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    max_mb = max_bytes // (1024 * 1024)

    hooks = []

    def hook(data: dict) -> None:
        if not on_progress:
            return
        status = data.get("status")
        if status == "downloading":
            total = data.get("total_bytes") or data.get("total_bytes_estimate")
            done = data.get("downloaded_bytes") or 0
            pct = (done / total * 100) if total else None
            on_progress(pct, data.get("speed"), data.get("eta"))
        elif status == "finished":
            on_progress(100.0, None, None)

    hooks.append(hook)

    opts: dict = {
        "outtmpl": str(tmp_dir / "%(title).90B.%(ext)s"),
        "restrictfilenames": True,
        "windowsfilenames": True,
        "noplaylist": True,
        "format": format_selector(height),
        "merge_output_format": "mp4",
        "max_filesize": max_bytes,
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "cachedir": False,
        "progress_hooks": hooks,
    }
    ffmpeg = _ffmpeg_location()
    if ffmpeg:
        opts["ffmpeg_location"] = ffmpeg

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
        info = _first_video(info)
    except BotDownloadError:
        raise
    except YtDlpError as exc:
        raise BotDownloadError(_friendly_error(str(exc), max_mb)) from exc
    except Exception as exc:
        raise BotDownloadError("The download failed. Try again.") from exc

    files = [
        p
        for p in tmp_dir.rglob("*")
        if p.is_file() and p.suffix.lower() not in (".part", ".ytdl") and not p.name.endswith(".part")
    ]
    if not files:
        raise BotDownloadError("No video file was produced. Try a lower quality.")

    biggest = max(files, key=lambda p: p.stat().st_size)
    size = biggest.stat().st_size
    if size > max_bytes:
        raise BotDownloadError(f"The file is bigger than the {max_mb} MB limit.")

    title = clean_title(info.get("title"))
    return DownloadedFile(path=biggest, size_bytes=size, title=title)
