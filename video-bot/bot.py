"""Telegram video downloader bot.

Small videos go back into the chat. Videos over the direct limit are uploaded to
Cloudflare R2 and the bot sends a private download link that expires.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import secrets
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest

from config import Settings, load_settings
from downloader import (
    QUALITIES,
    BotDownloadError,
    download,
    extract_audio,
    extract_url,
    is_safe_url,
    probe,
)
from storage import LinkStore, R2Storage, new_key

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("video-bot")

JOB_TTL = 1800  # seconds that a quality menu stays valid
CLEANUP_EVERY = 300  # seconds between checks for expired links


@dataclass
class Job:
    url: str
    title: str
    name: str
    duration: int | None
    chat_id: int
    user_id: int
    created_at: float


def display_name(uploader: str | None, uploader_id: str | None) -> str:
    """Short public name of the video author, with a @ when possible."""
    for raw in (uploader_id, uploader):
        name = (raw or "").strip().lstrip("@")
        if not name or name.startswith("UC") or name.isdigit():
            continue
        # A real username has no spaces. Channel names with spaces stay plain.
        if any(ch.isspace() for ch in name):
            return name
        return f"@{name}"
    return ""


def fmt_duration(seconds: int | None) -> str:
    if not seconds:
        return "unknown length"
    seconds = int(seconds)
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def help_text(settings: Settings) -> str:
    expire = settings.link_expire_hours
    return (
        "🎬 Video Downloader\n\n"
        "Send me a link to a video (http or https).\n"
        "I read the link, then show quality buttons: "
        + ", ".join(f"{q}p" for q in QUALITIES)
        + ".\n\n"
        f"• Up to {settings.direct_limit_mb} MB: I send the video file in this chat.\n"
        f"• Over {settings.direct_limit_mb} MB: I upload the video and send a private "
        f"download link. The link works for {expire} hours, then the file is deleted.\n\n"
        f"Limits: {settings.max_file_mb} MB per video, "
        f"{settings.max_duration_min} minutes.\n\n"
        "Only download videos that you have the right to download."
    )


def _progress_line(pct: float | None, speed: float | None, eta: float | None) -> str:
    parts: list[str] = []
    if pct is not None:
        parts.append(f"{pct:.0f}%")
    if speed:
        parts.append(f"{speed / (1024 * 1024):.1f} MB/s")
    if eta:
        parts.append(f"{fmt_duration(int(eta))} left")
    return " • ".join(parts) if parts else "starting…"


def _is_allowed(settings: Settings, user_id: int | None) -> bool:
    if not settings.allowed_user_ids:
        return True
    return user_id in settings.allowed_user_ids


async def _edit(message, text: str, **kwargs) -> None:
    with contextlib.suppress(TelegramError):
        await message.edit_text(text, **kwargs)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message:
        settings: Settings = context.bot_data["settings"]
        log.info("command from user %s in chat %s", update.effective_user.id if update.effective_user else None, update.message.chat_id)
        await update.message.reply_text(help_text(settings))


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if not message or not message.text:
        return
    settings: Settings = context.bot_data["settings"]
    user = update.effective_user
    log.info("message from user %s: %r", user.id if user else None, (message.text or "")[:80])

    if not _is_allowed(settings, user.id if user else None):
        await message.reply_text("This bot is private.")
        return

    url = extract_url(message.text)
    if not url:
        await message.reply_text("Send me a link that starts with http:// or https://")
        return
    if not is_safe_url(url):
        await message.reply_text("This link is not allowed.")
        return

    status = await message.reply_text("🔎 Checking the link…")
    try:
        info = await asyncio.to_thread(probe, url, settings.max_file_mb)
    except BotDownloadError as exc:
        await _edit(status, f"❌ {exc}")
        return
    except Exception:
        log.exception("probe failed for %s", url)
        await _edit(status, "❌ Could not read this link.")
        return

    if info.duration and info.duration > settings.max_duration_min * 60:
        await _edit(
            status,
            f"⏱ This video is {fmt_duration(info.duration)} long. "
            f"The limit is {settings.max_duration_min} minutes.",
        )
        return

    jobs: dict[str, Job] = context.bot_data["jobs"]
    now = time.time()
    for old_id in [jid for jid, job in jobs.items() if now - job.created_at > JOB_TTL]:
        jobs.pop(old_id, None)

    name = display_name(info.uploader, info.uploader_id)
    job_id = secrets.token_urlsafe(6)
    jobs[job_id] = Job(
        url=info.url,
        title=info.title,
        name=name,
        duration=info.duration,
        chat_id=message.chat_id,
        user_id=user.id if user else 0,
        created_at=now,
    )

    buttons = [
        InlineKeyboardButton(f"{q}p", callback_data=f"dl:{job_id}:{q}") for q in QUALITIES
    ]
    lines = [f"📥 Download from {name}" if name else "📥 Download"]
    details: list[str] = []
    if info.duration:
        details.append(f"⏱ {fmt_duration(info.duration)}")
    if info.max_height:
        details.append(f"📺 Best: {info.max_height}p")
    if details:
        lines.append(" • ".join(details))
    lines.append("Choose a quality:")
    await _edit(
        status,
        "\n".join(lines)[:4000],
        reply_markup=InlineKeyboardMarkup([buttons]),
    )


async def on_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.message:
        return
    await query.answer()

    settings: Settings = context.bot_data["settings"]
    jobs: dict[str, Job] = context.bot_data["jobs"]
    message = query.message

    parts = (query.data or "").split(":")
    if len(parts) != 3:
        return
    _, job_id, height_raw = parts

    if not _is_allowed(settings, update.effective_user.id if update.effective_user else None):
        return

    job = jobs.get(job_id)
    if job is None or time.time() - job.created_at > JOB_TTL:
        jobs.pop(job_id, None)
        await _edit(message, "⌛ This menu expired. Send the link again.")
        return
    if update.effective_user and update.effective_user.id != job.user_id:
        await query.answer("This is not your link.", show_alert=True)
        return

    jobs.pop(job_id, None)  # one download per menu
    height = int(height_raw) if height_raw.isdigit() else 720

    await _edit(message, f"⬇️ Downloading {height}p…")
    asyncio.create_task(run_job(context, job, height, message))


async def run_job(context: ContextTypes.DEFAULT_TYPE, job: Job, height: int, message) -> None:
    settings: Settings = context.bot_data["settings"]
    r2: R2Storage = context.bot_data["r2"]
    store: LinkStore = context.bot_data["links"]
    semaphore: asyncio.Semaphore = context.bot_data["semaphore"]
    chat_id = job.chat_id
    tmp_dir = Path(tempfile.mkdtemp(prefix="job-", dir=str(settings.tmp_dir)))

    try:
        free = shutil.disk_usage(settings.tmp_dir).free
        if free < settings.max_file_bytes:
            await _edit(message, "💾 The server is low on disk space. Try again later.")
            return

        if semaphore.locked():
            await _edit(message, f"⏳ Waiting for another download to finish…")

        progress: dict[str, float | None] = {"pct": None, "speed": None, "eta": None}

        def on_progress(pct, speed, eta) -> None:
            progress.update(pct=pct, speed=speed, eta=eta)

        stop = asyncio.Event()

        async def progress_loop() -> None:
            while not stop.is_set():
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=4)
                if stop.is_set():
                    break
                line = _progress_line(progress["pct"], progress["speed"], progress["eta"])
                await _edit(message, f"⬇️ Downloading {height}p…\n{line}")

        async with semaphore:
            updater = asyncio.create_task(progress_loop())
            try:
                file = await asyncio.to_thread(
                    download, job.url, height, tmp_dir, settings.max_file_bytes, on_progress
                )
            finally:
                stop.set()
                with contextlib.suppress(Exception):
                    await updater

        size_mb = file.size_bytes / (1024 * 1024)
        sent_directly = False

        await _edit(message, f"🎵 Making the audio file ({height}p)…")
        audio = None
        try:
            audio = await asyncio.to_thread(extract_audio, file.path, tmp_dir, file.title)
        except Exception:
            log.exception("audio extract failed for %s (%sp)", job.url, height)

        if file.size_bytes <= settings.direct_limit_bytes:
            await _edit(message, f"⬆️ Sending file ({size_mb:.1f} MB)…")
            with contextlib.suppress(TelegramError):
                await context.bot.send_chat_action(chat_id, ChatAction.UPLOAD_VIDEO)
            try:
                with open(file.path, "rb") as video_fh:
                    await context.bot.send_video(
                        chat_id=chat_id,
                        video=video_fh,
                        caption=f"🎬 {job.name or file.title}"[:1024],
                        supports_streaming=True,
                    )
                sent_directly = True
                with contextlib.suppress(TelegramError):
                    await message.delete()
            except TelegramError as exc:
                log.warning("Direct send failed for %.1f MB: %s", size_mb, exc)
                if not r2.configured:
                    await _edit(message, "❌ Telegram did not accept this file. Try a lower quality.")
                    return

        if not sent_directly:
            if not r2.configured:
                await _edit(
                    message,
                    f"❌ This video is {size_mb:.0f} MB (limit for a direct send: "
                    f"{settings.direct_limit_mb} MB), and cloud storage is not set up.",
                )
                return

            await _edit(message, f"☁️ Uploading {size_mb:.0f} MB to storage…")
            key = new_key()
            await asyncio.to_thread(r2.upload, file.path, key)
            expires_in = max(1, settings.link_expire_hours) * 3600
            expires_at = time.time() + expires_in
            link = await asyncio.to_thread(
                r2.presigned_url, key, expires_in, file.title + ".mp4"
            )

            text = (
                f"🎬 {html.escape(job.name or job.title)}\n"
                f"📦 {size_mb:.0f} MB\n"
                f'🔗 <a href="{html.escape(link, quote=True)}">Click to download the video</a>\n'
                f"⌛ The link works for {settings.link_expire_hours} hours, "
                "then the file is deleted."
            )
            sent = await context.bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            store.add(key, expires_at, chat_id, sent.message_id)
            await _edit(message, "✅ Sent the download link above.")

        if audio is not None:
            audio_mb = audio.size_bytes / (1024 * 1024)
            audio_sent = False
            if audio.size_bytes <= settings.direct_limit_bytes:
                await _edit(message, f"🎵 Sending the audio ({audio_mb:.1f} MB)…")
                with contextlib.suppress(TelegramError):
                    await context.bot.send_chat_action(chat_id, ChatAction.UPLOAD_DOCUMENT)
                try:
                    with open(audio.path, "rb") as audio_fh:
                        await context.bot.send_audio(
                            chat_id=chat_id,
                            audio=audio_fh,
                            title=(job.name or file.title)[:64],
                            caption=f"🎵 Audio: {job.name or file.title}"[:1024],
                        )
                    audio_sent = True
                except TelegramError as exc:
                    log.warning("Audio send failed for %.1f MB: %s", audio_mb, exc)

            if not audio_sent:
                if not r2.configured:
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=f"❌ The audio file is {audio_mb:.0f} MB and cloud storage is not set up.",
                    )
                else:
                    audio_key = new_key("audio", "mp3")
                    await asyncio.to_thread(r2.upload, audio.path, audio_key)
                    audio_expires_in = max(1, settings.link_expire_hours) * 3600
                    audio_link = await asyncio.to_thread(
                        r2.presigned_url, audio_key, audio_expires_in, file.title + ".mp3"
                    )
                    sent_audio = await context.bot.send_message(
                        chat_id=chat_id,
                        text=(
                            f"🎵 {html.escape(job.name or job.title)} (audio)\n"
                            f"📦 {audio_mb:.1f} MB\n"
                            f'🔗 <a href="{html.escape(audio_link, quote=True)}">Click to download the audio</a>\n'
                            f"⌛ The link works for {settings.link_expire_hours} hours, "
                            "then the file is deleted."
                        ),
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                    )
                    store.add(
                        audio_key,
                        time.time() + audio_expires_in,
                        chat_id,
                        sent_audio.message_id,
                    )

    except BotDownloadError as exc:
        await _edit(message, f"❌ {exc}")
    except Exception:
        log.exception("job failed for %s (%sp)", job.url, height)
        await _edit(message, "❌ Something went wrong. Try again.")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


async def cleanup_loop(app: Application) -> None:
    r2: R2Storage = app.bot_data["r2"]
    store: LinkStore = app.bot_data["links"]
    while True:
        try:
            for item in store.due(time.time()):
                key = item["key"]
                try:
                    if r2.configured:
                        await asyncio.to_thread(r2.delete, key)
                    store.remove(key)
                    log.info("deleted expired file %s", key)
                except Exception:
                    log.exception("delete failed for %s (will retry)", key)
                    continue
                if item.get("chat_id") and item.get("message_id"):
                    with contextlib.suppress(TelegramError):
                        await app.bot.edit_message_text(
                            chat_id=item["chat_id"],
                            message_id=item["message_id"],
                            text="⌛ This download link expired. The file was deleted.",
                        )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("cleanup error")
        await asyncio.sleep(CLEANUP_EVERY)


async def post_init(app: Application) -> None:
    app.bot_data["cleanup_task"] = asyncio.create_task(cleanup_loop(app))


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("update error", exc_info=context.error)


def main() -> None:
    settings = load_settings()

    # Remove temp files left over from a previous run (for example after a restart).
    for child in settings.tmp_dir.iterdir():
        if child.is_dir():
            shutil.rmtree(child, ignore_errors=True)
        else:
            with contextlib.suppress(OSError):
                child.unlink()

    request = HTTPXRequest(connect_timeout=30, read_timeout=120, write_timeout=600)
    app = (
        Application.builder()
        .token(settings.bot_token)
        .request(request)
        .post_init(post_init)
        .build()
    )

    app.bot_data["settings"] = settings
    app.bot_data["r2"] = R2Storage(
        settings.r2_account_id,
        settings.r2_access_key_id,
        settings.r2_secret_access_key,
        settings.r2_bucket,
    )
    app.bot_data["links"] = LinkStore(settings.state_dir / "links.json")
    app.bot_data["jobs"] = {}
    app.bot_data["semaphore"] = asyncio.Semaphore(1)

    if not settings.r2_ready:
        log.warning("R2 is not configured. Videos over %s MB cannot be sent.", settings.direct_limit_mb)

    app.add_handler(CommandHandler(["start", "help"], cmd_start))
    app.add_handler(CallbackQueryHandler(on_choice, pattern=r"^dl:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)

    log.info("Bot is running (direct limit: %s MB, max file: %s MB)", settings.direct_limit_mb, settings.max_file_mb)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
