"""Tests for parallel part uploads (no network, no Telegram API)."""

import asyncio
import hashlib
import os
from pathlib import Path

import pytest
from telethon.errors import FloodWaitError, ServerError
from telethon.tl.functions.upload import (
    SaveBigFilePartRequest,
    SaveFilePartRequest,
)
from telethon.tl.types import InputFileBig

import parallel_upload
from parallel_upload import PART_SIZE, upload_file_parallel, upload_workers


class FakeTelegram:
    """Accepts part requests, records them, and tracks concurrency."""

    def __init__(self, delay=0.01, fail=None):
        self.delay = delay
        self.fail = fail or {}
        self.parts = {}
        self.requests = []
        self.in_flight = 0
        self.max_in_flight = 0
        self.attempts = {}

    async def __call__(self, request):
        self.requests.append(request)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(self.delay)
            index = request.file_part
            self.attempts[index] = self.attempts.get(index, 0) + 1
            errors = self.fail.get(index, [])
            if self.attempts[index] <= len(errors):
                raise errors[self.attempts[index] - 1]
            self.parts[index] = bytes(request.bytes)
            return True
        finally:
            self.in_flight -= 1

    def assembled(self):
        return b"".join(self.parts[i] for i in sorted(self.parts))


def write_file(tmp_path, size, name="blob.bin"):
    path = tmp_path / name
    path.write_bytes(os.urandom(size))
    return str(path)


async def test_small_file_parts_and_md5(tmp_path):
    path = write_file(tmp_path, PART_SIZE * 3 + 123, "small.bin")
    client = FakeTelegram()
    handle = await upload_file_parallel(client, path, workers=4)
    data = Path(path).read_bytes()
    assert client.assembled() == data
    assert all(isinstance(r, SaveFilePartRequest) for r in client.requests)
    assert handle.parts == 4
    assert handle.name == "small.bin"
    assert handle.md5 == hashlib.md5(data).digest()
    assert handle.size == len(data)
    assert sorted(client.parts) == [0, 1, 2, 3]
    assert len(client.parts[3]) == 123


async def test_big_file_uses_save_big_file_part(tmp_path):
    size = 11 * 1024 * 1024 + 5
    path = write_file(tmp_path, size, "big.apk")
    client = FakeTelegram(delay=0)
    handle = await upload_file_parallel(client, path, workers=8)
    assert isinstance(handle, InputFileBig)
    assert all(isinstance(r, SaveBigFilePartRequest) for r in client.requests)
    expected_parts = (size + PART_SIZE - 1) // PART_SIZE
    assert handle.parts == expected_parts
    assert all(r.file_total_parts == expected_parts for r in client.requests)
    assert len({r.file_id for r in client.requests}) == 1
    assert client.assembled() == Path(path).read_bytes()
    assert handle.name == "big.apk"


async def test_parts_are_sent_concurrently(tmp_path):
    path = write_file(tmp_path, PART_SIZE * 16)
    client = FakeTelegram(delay=0.02)
    await upload_file_parallel(client, path, workers=4)
    assert client.max_in_flight == 4


async def test_single_worker_is_sequential(tmp_path):
    path = write_file(tmp_path, PART_SIZE * 4)
    client = FakeTelegram(delay=0.005)
    await upload_file_parallel(client, path, workers=1)
    assert client.max_in_flight == 1


async def test_empty_file(tmp_path):
    path = write_file(tmp_path, 0, "empty.txt")
    client = FakeTelegram()
    handle = await upload_file_parallel(client, path)
    assert handle.parts == 1
    assert client.parts == {0: b""}


async def test_progress_reports_every_byte(tmp_path):
    size = PART_SIZE * 5 + 7
    path = write_file(tmp_path, size)
    seen = []
    await upload_file_parallel(
        FakeTelegram(delay=0),
        path,
        progress_callback=lambda c, t: seen.append((c, t)),
        workers=3,
    )
    assert len(seen) == 6
    assert seen[-1] == (size, size)
    assert all(t == size for _, t in seen)
    assert [c for c, _ in seen] == sorted(c for c, _ in seen)


async def test_transient_errors_are_retried(tmp_path, monkeypatch):
    async def no_sleep(_):
        return None

    monkeypatch.setattr(parallel_upload.asyncio, "sleep", no_sleep)
    path = write_file(tmp_path, PART_SIZE * 3)
    flood = FloodWaitError(request=None, capture=1)
    server = ServerError(request=None, message="Internal Server Error", code=500)
    client = FakeTelegram(delay=0, fail={1: [flood, server]})
    await upload_file_parallel(client, path, workers=2)
    assert client.attempts[1] == 3
    assert client.assembled() == Path(path).read_bytes()


async def test_permanent_error_fails_upload(tmp_path):
    path = write_file(tmp_path, PART_SIZE * 6)
    client = FakeTelegram(delay=0, fail={2: [ValueError("bad part")]})
    with pytest.raises(ValueError, match="bad part"):
        await upload_file_parallel(client, path, workers=2)


async def test_gives_up_after_attempts(tmp_path, monkeypatch):
    async def no_sleep(_):
        return None

    monkeypatch.setattr(parallel_upload.asyncio, "sleep", no_sleep)
    path = write_file(tmp_path, PART_SIZE * 2)
    flood = FloodWaitError(request=None, capture=1)
    client = FakeTelegram(delay=0, fail={0: [flood] * 10})
    with pytest.raises(FloodWaitError):
        await upload_file_parallel(client, path, workers=1)
    assert client.attempts[0] == parallel_upload.PART_ATTEMPTS


def test_workers_from_environment(monkeypatch):
    monkeypatch.delenv("TELEGRAM_UPLOAD_WORKERS", raising=False)
    assert upload_workers() == parallel_upload.DEFAULT_WORKERS
    monkeypatch.setenv("TELEGRAM_UPLOAD_WORKERS", "3")
    assert upload_workers() == 3
    monkeypatch.setenv("TELEGRAM_UPLOAD_WORKERS", "0")
    assert upload_workers() == 1
    monkeypatch.setenv("TELEGRAM_UPLOAD_WORKERS", "many")
    assert upload_workers() == parallel_upload.DEFAULT_WORKERS


async def test_upload_one_uses_parallel_upload_for_files(tmp_path, monkeypatch):
    import main

    path = write_file(tmp_path, 1024, "f.bin")
    calls = []

    async def fake_parallel(client, file, progress_callback=None):
        calls.append(file)
        return "handle"

    monkeypatch.setattr(main, "upload_file_parallel", fake_parallel)
    assert await main.upload_one(object(), path, None) == "handle"
    assert calls == [path]
