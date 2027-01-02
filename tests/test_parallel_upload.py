"""Tests for parallel part uploads (no network, no Telegram API)."""

import asyncio
import hashlib
import os
import struct
from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon.errors import FloodWaitError, InvalidBufferError, ServerError
from telethon.tl.functions.upload import (
    SaveBigFilePartRequest,
    SaveFilePartRequest,
)
from telethon.tl.types import InputFileBig

import parallel_upload
from parallel_upload import PART_SIZE, max_in_flight, upload_file_parallel


async def _no_sleep(_):
    return None


def _fresh(monkeypatch):
    parallel_upload.reset_controller()
    monkeypatch.delenv("TELEGRAM_UPLOAD_WORKERS", raising=False)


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
    # A fake client has only the main connection, which may carry up to 8
    # parts, so the caller's cap of 4 applies.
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
    client = FakeTelegram(delay=0, fail={0: [flood] * 20})
    with pytest.raises(FloodWaitError):
        await upload_file_parallel(client, path, workers=1)
    assert client.attempts[0] == parallel_upload.LIMIT_ATTEMPTS


def test_workers_from_environment(monkeypatch):
    monkeypatch.delenv("TELEGRAM_UPLOAD_WORKERS", raising=False)
    assert max_in_flight() == parallel_upload.MAX_IN_FLIGHT
    monkeypatch.setenv("TELEGRAM_UPLOAD_WORKERS", "3")
    assert max_in_flight() == 3
    monkeypatch.setenv("TELEGRAM_UPLOAD_WORKERS", "0")
    assert max_in_flight() == 1
    monkeypatch.setenv("TELEGRAM_UPLOAD_WORKERS", "many")
    assert max_in_flight() == parallel_upload.MAX_IN_FLIGHT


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


class RecordingTelegram(FakeTelegram):
    """Fake client that exposes Telethon internals for extra connections."""

    def __init__(self, delay=0.01, fail=None, extra_fail=False):
        super().__init__(delay, fail)
        self.session = SimpleNamespace(
            auth_key=object(), server_address="127.0.0.1", port=443, dc_id=2
        )
        self._log = None
        self._proxy = None
        self._sender = "main"
        self.calls = []
        self.thresholds = []
        self.extra_fail = extra_fail
        self.opened = 0

    def _connection(self, *args, **kwargs):
        return object()

    async def _call(self, sender, request, ordered=False, flood_sleep_threshold=None):
        self.calls.append(sender)
        self.thresholds.append(flood_sleep_threshold)
        return await self(request)

    def is_connected(self):
        return True


class FakeSender:
    def __init__(self):
        self.closed = False

    async def disconnect(self):
        self.closed = True


def use_fake_extra_connections(monkeypatch, fail_after=None):
    opened = []

    async def fake_open(client):
        if fail_after is not None and len(opened) >= fail_after:
            raise OSError("cannot connect")
        sender = FakeSender()
        opened.append(sender)
        return sender

    monkeypatch.setattr(parallel_upload, "_open_extra_sender", fake_open)
    return opened


def test_reduced_limit_steps():
    limit = 16
    steps = []
    for _ in range(12):
        limit = parallel_upload.reduced_limit(limit)
        steps.append(limit)
    assert steps == [12, 9, 6, 4, 3, 2, 1, 1, 1, 1, 1, 1]


def test_limit_error_detection():
    from telethon.errors import FloodPremiumWaitError

    assert parallel_upload.is_limit_error(FloodWaitError(request=None, capture=3))
    assert parallel_upload.is_limit_error(
        FloodPremiumWaitError(request=None, capture=3)
    )
    assert parallel_upload.is_limit_error(InvalidBufferError(struct.pack("<i", -429)))
    assert not parallel_upload.is_limit_error(
        InvalidBufferError(struct.pack("<i", -404))
    )
    assert not parallel_upload.is_limit_error(ValueError("bad"))


async def test_starts_at_maximum_spread_over_connections(tmp_path, monkeypatch):
    _fresh(monkeypatch)
    opened = use_fake_extra_connections(monkeypatch)
    path = write_file(tmp_path, PART_SIZE * 40)
    client = RecordingTelegram(delay=0.03)
    await upload_file_parallel(client, path)
    assert len(opened) == 7
    assert client.max_in_flight == 16
    assert set(client.calls) == {"main", *opened}
    for sender in opened:
        assert client.calls.count(sender) > 0
        assert sender.closed
    assert all(t == 0 for t in client.thresholds)
    assert client.assembled() == Path(path).read_bytes()


async def test_falls_back_when_extra_connections_fail(tmp_path, monkeypatch):
    _fresh(monkeypatch)
    opened = use_fake_extra_connections(monkeypatch, fail_after=2)
    path = write_file(tmp_path, PART_SIZE * 20)
    client = RecordingTelegram(delay=0.02)
    await upload_file_parallel(client, path)
    assert len(opened) == 2
    # main + 2 extra connections, 2 parts each
    assert client.max_in_flight == 6
    assert client.assembled() == Path(path).read_bytes()


async def test_burst_of_limits_reduces_once_and_carries_over(
    tmp_path, monkeypatch, capsys
):
    _fresh(monkeypatch)
    flood = FloodWaitError(request=None, capture=0)
    # Parts 0 and 1 are in flight together and both hit the limit.
    client = FakeTelegram(delay=0.01, fail={0: [flood], 1: [flood]})
    path = write_file(tmp_path, PART_SIZE * 6)
    await upload_file_parallel(client, path)
    limits = parallel_upload.controller()
    assert limits.limit == 12
    assert limits.reductions == 1
    assert client.assembled() == Path(path).read_bytes()

    # Next file starts from the reduced level.
    client2 = FakeTelegram(delay=0)
    await upload_file_parallel(client2, write_file(tmp_path, PART_SIZE * 2, "b.bin"))
    out = capsys.readouterr().out
    assert "upload concurrency 16 -> 12" in out
    assert "same burst" in out
    assert "concurrency 12 -> 12" in out
    assert "MiB/s" in out


async def test_later_limit_reduces_again(tmp_path, monkeypatch):
    _fresh(monkeypatch)
    monkeypatch.setattr(parallel_upload.asyncio, "sleep", _no_sleep)
    flood = FloodWaitError(request=None, capture=1)
    # Part 0 fails once, and is retried; make a later part fail after the
    # first reduction has been observed by a newly sent part.
    client = FakeTelegram(delay=0.01, fail={0: [flood]})
    await upload_file_parallel(client, write_file(tmp_path, PART_SIZE * 3))
    assert parallel_upload.controller().limit == 12
    client2 = FakeTelegram(delay=0.01, fail={0: [flood]})
    await upload_file_parallel(client2, write_file(tmp_path, PART_SIZE * 3, "c.bin"))
    assert parallel_upload.controller().limit == 9


async def test_limit_wait_is_honored(tmp_path, monkeypatch):
    _fresh(monkeypatch)
    waits = []

    async def record(seconds):
        waits.append(seconds)

    monkeypatch.setattr(parallel_upload.asyncio, "sleep", record)
    flood = FloodWaitError(request=None, capture=7)
    client = FakeTelegram(delay=0, fail={0: [flood]})
    await upload_file_parallel(client, write_file(tmp_path, PART_SIZE, "d.bin"))
    assert 7.0 in waits
    assert client.attempts[0] == 2


async def test_small_file_opens_no_extra_connections(tmp_path, monkeypatch):
    _fresh(monkeypatch)
    opened = use_fake_extra_connections(monkeypatch)
    client = RecordingTelegram(delay=0)
    await upload_file_parallel(client, write_file(tmp_path, PART_SIZE * 2, "two.bin"))
    assert opened == []
    assert client.assembled() == Path(tmp_path / "two.bin").read_bytes()


async def test_main_connection_alone_carries_up_to_eight(tmp_path, monkeypatch):
    _fresh(monkeypatch)
    opened = use_fake_extra_connections(monkeypatch, fail_after=0)
    client = RecordingTelegram(delay=0.03)
    await upload_file_parallel(client, write_file(tmp_path, PART_SIZE * 20))
    assert opened == []
    assert client.max_in_flight == 8
    assert client.assembled() == Path(tmp_path / "blob.bin").read_bytes()


async def test_flood_wait_is_not_slept_through_by_telethon(tmp_path, monkeypatch):
    """A flood wait from the real Telethon sender path reaches the backoff."""
    from telethon import TelegramClient
    from telethon.sessions import MemorySession

    _fresh(monkeypatch)
    monkeypatch.setattr(parallel_upload.asyncio, "sleep", _no_sleep)

    class FloodOnceSender:
        def __init__(self):
            self.sent = 0

        def is_connected(self):
            return True

        def send(self, request, ordered=False):
            self.sent += 1
            future = asyncio.get_running_loop().create_future()
            if self.sent == 1:
                future.set_exception(FloodWaitError(request=None, capture=2))
            else:
                future.set_result(True)
            return future

    client = TelegramClient(MemorySession(), 1, "x")
    sender = FloodOnceSender()
    client._sender = sender
    await asyncio.wait_for(
        upload_file_parallel(client, write_file(tmp_path, 1000, "flood.bin")), 5
    )
    assert sender.sent == 2
    assert parallel_upload.controller().limit == 12
