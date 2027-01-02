"""Parallel upload of file parts to Telegram.

Telethon's ``client.upload_file`` sends one part, waits for the reply, and only
then sends the next part. Each part is at most 128 KiB for files up to 100 MB
and 256 KiB for files up to 750 MB, so on a link with a noticeable round-trip
time the upload is limited by latency, not bandwidth: a 0.5 s round trip gives
roughly 0.25 MB/s.

This module sends several parts at the same time over the existing connection
(MTProto multiplexes requests) and uses the largest part size Telegram allows
(512 KiB), which cuts the number of round trips.
"""

import asyncio
import hashlib
import os
from collections.abc import Awaitable, Callable
from os import environ
from pathlib import Path
from typing import Any

from telethon.errors import FloodPremiumWaitError, FloodWaitError, ServerError
from telethon.helpers import generate_random_long
from telethon.tl import types
from telethon.tl.custom.inputsizedfile import InputSizedFile
from telethon.tl.functions.upload import (
    SaveBigFilePartRequest,
    SaveFilePartRequest,
)

PART_SIZE = 512 * 1024  # Telegram's maximum part size
BIG_FILE_THRESHOLD = 10 * 1024 * 1024  # larger files use SaveBigFilePart
DEFAULT_WORKERS = 8
PART_ATTEMPTS = 5

ProgressCallback = Callable[[int, int], Any]


def upload_workers() -> int:
    """Number of parts uploaded at the same time (TELEGRAM_UPLOAD_WORKERS)."""
    raw = environ.get("TELEGRAM_UPLOAD_WORKERS", "").strip()
    if not raw:
        return DEFAULT_WORKERS
    try:
        workers = int(raw)
    except ValueError:
        return DEFAULT_WORKERS
    return max(1, workers)


def _is_retryable(error: BaseException) -> bool:
    return isinstance(
        error,
        (
            FloodWaitError,
            FloodPremiumWaitError,
            ServerError,
            OSError,
            asyncio.TimeoutError,
        ),
    )


async def upload_file_parallel(
    client: Any,
    file: str,
    progress_callback: ProgressCallback | None = None,
    workers: int | None = None,
) -> types.TypeInputFile:
    """Upload a file on disk, sending several parts concurrently.

    Returns the same kind of handle as ``client.upload_file``:
    :tl:`InputFileBig` for files over 10 MB, otherwise an ``InputSizedFile``.
    """
    file_size = os.path.getsize(file)
    file_name = os.path.basename(file)
    file_id = generate_random_long()
    is_big = file_size > BIG_FILE_THRESHOLD
    part_count = max(1, (file_size + PART_SIZE - 1) // PART_SIZE)
    workers = max(1, min(workers or upload_workers(), part_count))

    loop = asyncio.get_running_loop()
    next_part = 0
    sent_bytes = 0
    failure: BaseException | None = None

    async def send_part(index: int, data: bytes) -> None:
        attempt = 1
        while True:
            if is_big:
                request: Any = SaveBigFilePartRequest(file_id, index, part_count, data)
            else:
                request = SaveFilePartRequest(file_id, index, data)
            try:
                result = await client(request)
            except Exception as error:
                if attempt >= PART_ATTEMPTS or not _is_retryable(error):
                    raise
                delay = float(getattr(error, "seconds", 0) or 0) or attempt
                print(
                    f"Retrying part {index} of {file_name} after error: {error}",
                    flush=True,
                )
                await asyncio.sleep(delay)
                attempt += 1
                continue
            if not result:
                raise RuntimeError(f"Failed to upload file part {index}.")
            return

    fd = os.open(file, os.O_RDONLY)
    try:

        async def worker() -> None:
            nonlocal next_part, sent_bytes, failure
            while failure is None:
                index = next_part
                if index >= part_count:
                    return
                next_part += 1
                # Read this part by offset; workers take parts in order but
                # finish out of order, so never rely on the file position.
                data = await loop.run_in_executor(
                    None, os.pread, fd, PART_SIZE, index * PART_SIZE
                )
                if len(data) != PART_SIZE and index < part_count - 1:
                    failure = ValueError(
                        f"{file_name}: read less than {PART_SIZE} bytes for part {index}"
                    )
                    return
                try:
                    await send_part(index, data)
                except BaseException as error:  # noqa: BLE001 - re-raised below
                    if failure is None:
                        failure = error
                    return
                sent_bytes += len(data)
                if progress_callback:
                    result = progress_callback(sent_bytes, file_size)
                    if isinstance(result, Awaitable):
                        await result

        await asyncio.gather(*(worker() for _ in range(workers)))
    finally:
        os.close(fd)

    if failure is not None:
        raise failure

    if is_big:
        return types.InputFileBig(file_id, part_count, file_name)

    md5 = hashlib.md5(await loop.run_in_executor(None, Path(file).read_bytes))
    return InputSizedFile(file_id, part_count, file_name, md5, file_size)
