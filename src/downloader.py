"""Downloads one file / a batch of files. Never drops a file on its own.

Progress is reported to a `Progress` object (see src/progress.py),
which the web UI polls. What was downloaded lives in the library (src/db.py).

Files go to DOWNLOADS_DIR/<channel_id>/<type>/<date>_<message_id><ext>.

Skipped only when this exact message (same channel + message id) is already on disk.
Everything else is downloaded. It is flagged To delete as a 'download_copy' when:
  deleted_before  the file was deleted before
  same_file_id    the same Telegram file is kept from another message (forwards, re-posts)
  same_content    the same content (SHA-256) is kept in any channel
Deciding what to delete is left to the user.
"""
import asyncio
import json
from pathlib import Path
from src.config import DOWNLOADS_DIR
from src.dedup import hash_file
from src.utils import describe_error, guess_extension, get_media_key, media_folder, media_rel_path

COPY_REASONS = ("deleted_before", "same_file_id", "same_content")


def _discard(path) -> None:
    try:
        if path and path.exists():
            path.unlink()
    except OSError:
        pass


def _on_disk(row) -> bool:
    return bool(row) and row["status"] == "downloaded" and (DOWNLOADS_DIR / row["path"]).is_file()


async def download_file(message, channel, library, progress):
    key = get_media_key(message)
    own = library.message_file(channel["id"], message.id) if key else None
    if _on_disk(own):
        progress.file_end(message.id, "skipped")
        return "skipped"

    file_size = (message.file.size if message.file else 0) or 0
    if message.text:
        label = message.text.strip().replace("\n", " ")[:60]
    else:
        label = f"msg {message.id}"
    progress.file_start(message.id, label, file_size)

    rel = media_rel_path(channel["id"], message, guess_extension(message))
    dest = DOWNLOADS_DIR / rel
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        result_path = await message.download_media(
            file=str(dest),
            progress_callback=lambda cur, tot: progress.file_update(message.id, cur, tot),
        )
    except asyncio.CancelledError:
        _discard(dest)
        raise
    except Exception as e:
        _discard(dest)
        progress.log(f"✗ #{message.id} {describe_error(e)}", "error")
        progress.file_end(message.id, "error")
        return "error"

    if not result_path:
        _discard(dest)
        progress.file_end(message.id, "error")
        return "error"

    rel = Path(result_path).resolve().relative_to(DOWNLOADS_DIR.resolve()).as_posix()
    sha = await asyncio.to_thread(hash_file, Path(result_path))
    # No await from here to save_file(): parallel downloads in a batch see each other's rows.
    by_id = library.get_file(key) if key else None
    other = by_id if by_id and not (own and by_id["media_key"] == own["media_key"]) else None
    if own:
        store_key = own["media_key"]
    elif other:
        store_key = f"{key}@{channel['id']}/{message.id}"
    else:
        store_key = key
    existing = next((p for p in library.find_copy(sha, rel)
                     if (DOWNLOADS_DIR / p).is_file()), None)

    if (own and own["status"] == "deleted") or (by_id and by_id["status"] == "deleted"):
        why, keeper = "deleted_before", existing
    elif _on_disk(other) and other["path"] != rel:
        why, keeper = "same_file_id", other["path"]
    elif existing:
        why, keeper = "same_content", existing
    else:
        why, keeper = None, None

    if store_key:
        library.save_file(
            store_key, channel["id"], message.id, rel, media_folder(message),
            message.file.mime_type if message.file else None, file_size, sha,
            message.message or None, message.date.isoformat() if message.date else None,
            grouped_id=getattr(message, "grouped_id", None),
        )

    if why:
        library.mark_to_delete([(rel, json.dumps({"type": "download_copy", "why": why, "keeper": keeper}))])
        progress.log(f"= #{message.id} flagged to delete ({why.replace('_', ' ')})"
                     + (f", kept file {keeper}" if keeper else ""), "warn")
        progress.file_end(message.id, "duplicate", why)
        return why

    progress.file_end(message.id, "downloaded")
    return "downloaded"


async def download_in_batches(messages, channel, batch_size, library, progress):
    """Counts per result: downloaded, skipped, error, and each copy reason."""
    counts = dict.fromkeys(("downloaded", "skipped", "error") + COPY_REASONS, 0)
    progress.channel_files(len(messages))
    library.channel_downloaded(channel["id"], channel["title"], channel["username"])

    for start in range(0, len(messages), batch_size):
        batch = messages[start:start + batch_size]
        results = await asyncio.gather(*(
            download_file(m, channel, library, progress) for m in batch
        ))
        for r in results:
            counts[r] += 1

    return counts
