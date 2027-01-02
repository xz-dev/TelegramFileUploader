"""Parallel upload of file parts to Telegram, with adaptive concurrency.

Telethon's ``client.upload_file`` sends one part, waits for the reply, and only
then sends the next part. Each part is at most 128 KiB for files up to 100 MB
and 256 KiB for files up to 750 MB, so on a link with a noticeable round-trip
time the upload is limited by latency, not bandwidth: a 0.5 s round trip gives
roughly 0.25 MB/s.

This module uses the largest part size Telegram allows (512 KiB) and keeps
several parts in flight. Telegram publishes no hard limit on upload
concurrency, so it starts at the ceiling Telegram Desktop uses
(``storage/file_upload.cpp``): 8 upload sessions with 1 MiB in flight each,
that is 16 parts of 512 KiB. Several MiB in flight on one connection can make
the server close it with transport error -429, so the parts are spread over up
to 8 connections to the same data center, each sharing the main connection's
authorization key, with at most 2 parts in flight per connection.

When Telegram answers with a rate limit (FLOOD_WAIT, FLOOD_PREMIUM_WAIT,
transport -429 or a similar error), the concurrency is multiplied by 0.75 and
rounded down (minimum 1), the wait is honored, and the part is retried. Limit
errors that arrive together, from parts that were in flight at the same time,
count as one reduction. The reduced concurrency is kept for later files in the
same process.
"""

import asyncio
import hashlib
import math
import os
import time
from collections.abc import Awaitable, Callable
from os import environ
from pathlib import Path
from typing import Any

from telethon.errors import (
    FloodError,
    FloodPremiumWaitError,
    FloodWaitError,
    InvalidBufferError,
    ServerError,
)
from telethon.helpers import generate_random_long
from telethon.tl import types
from telethon.tl.custom.inputsizedfile import InputSizedFile
from telethon.tl.functions.upload import (
    SaveBigFilePartRequest,
    SaveFilePartRequest,
)

PART_SIZE = 512 * 1024  # Telegram's maximum part size
BIG_FILE_THRESHOLD = 10 * 1024 * 1024  # larger files use SaveBigFilePart

# Telegram Desktop: kMaxUploadSessions = 8, and each session keeps up to
# 1 MiB in flight, which is 2 parts of 512 KiB.
MAX_CONNECTIONS = 8
PARTS_PER_CONNECTION = 2
MAX_IN_FLIGHT = MAX_CONNECTIONS * PARTS_PER_CONNECTION  # 16
# When the main connection is the only one available, it may carry more than
# 2 parts, up to this many.
MAIN_ONLY_IN_FLIGHT = 8
CONNECT_TIMEOUT = 30.0  # seconds for opening or reopening a connection
PART_TIMEOUT = 120.0  # seconds to wait for one part to be answered
LIMIT_FACTOR = 0.75

PART_ATTEMPTS = 5  # attempts for errors that are not rate limits
LIMIT_ATTEMPTS = 12  # attempts for rate-limit errors
DEFAULT_LIMIT_WAIT = 1.0  # seconds to wait after a limit without a wait time
TRANSPORT_FLOOD_CODE = 429

ProgressCallback = Callable[[int, int], Any]


def max_in_flight() -> int:
    """Starting concurrency: TELEGRAM_UPLOAD_WORKERS, or the maximum (16)."""
    raw = environ.get("TELEGRAM_UPLOAD_WORKERS", "").strip()
    if not raw:
        return MAX_IN_FLIGHT
    try:
        workers = int(raw)
    except ValueError:
        return MAX_IN_FLIGHT
    return max(1, min(workers, MAX_IN_FLIGHT))


def reduced_limit(limit: int) -> int:
    """Concurrency after a rate limit: floor(limit * 0.75), at least 1."""
    return max(1, math.floor(limit * LIMIT_FACTOR))


def is_limit_error(error: BaseException) -> bool:
    """Whether Telegram reported a rate limit."""
    if isinstance(error, (FloodWaitError, FloodPremiumWaitError, FloodError)):
        return True
    if isinstance(error, InvalidBufferError) and error.code == TRANSPORT_FLOOD_CODE:
        return True
    text = f"{type(error).__name__} {error}".upper()
    return "FLOOD" in text or "-429" in text or "HTTP CODE 429" in text


def _is_retryable(error: BaseException) -> bool:
    return isinstance(error, (ServerError, OSError, asyncio.TimeoutError))


def limit_wait_seconds(error: BaseException) -> float:
    seconds = getattr(error, "seconds", None)
    if isinstance(seconds, (int, float)) and seconds > 0:
        return float(seconds)
    return DEFAULT_LIMIT_WAIT


class ConcurrencyController:
    """Limits how many parts are in flight, and backs off on rate limits."""

    def __init__(self, limit: int | None = None) -> None:
        self.limit = limit if limit is not None else max_in_flight()
        self.reductions = 0
        self.in_flight = 0
        self._condition: asyncio.Condition | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def _cond(self) -> asyncio.Condition:
        loop = asyncio.get_running_loop()
        if self._condition is None or self._loop is not loop:
            self._condition = asyncio.Condition()
            self._loop = loop
        return self._condition

    async def acquire(
        self,
        connections: list["UploadConnection"],
        cap: int | None = None,
        blocked: "UploadConnection | None" = None,
    ) -> "UploadConnection":
        """Wait for a free slot and reserve it on the least loaded connection.

        ``blocked`` is a connection this part should avoid if another one has
        room (used right after that connection returned a rate limit).
        """
        condition = self._cond()
        async with condition:
            while True:
                limit = self.limit if cap is None else min(self.limit, cap)
                if self.in_flight < limit:
                    usable = [
                        c for c in connections if not c.broken and not c.recovering
                    ]
                    if not usable:
                        if any(c.recovering for c in connections):
                            # Every usable connection is reconnecting; wait
                            # until one of them is ready again.
                            await condition.wait()
                            continue
                        usable = connections[:1]
                    # With a single usable connection, allow more parts on it.
                    per_connection = (
                        MAIN_ONLY_IN_FLIGHT
                        if len(usable) == 1
                        else PARTS_PER_CONNECTION
                    )
                    free = [c for c in usable if c.in_flight < per_connection]
                    preferred = [c for c in free if c is not blocked] or free
                    if preferred:
                        connection = min(preferred, key=lambda c: c.in_flight)
                        self.in_flight += 1
                        connection.in_flight += 1
                        return connection
                await condition.wait()

    async def on_connection_lost(self) -> None:
        condition = self._cond()
        async with condition:
            condition.notify_all()

    async def release(self, connection: "UploadConnection") -> None:
        condition = self._cond()
        async with condition:
            self.in_flight -= 1
            connection.in_flight -= 1
            condition.notify_all()

    async def on_limit(self, seen_reductions: int, error: BaseException) -> None:
        """Record a rate limit seen by a part that started at ``seen_reductions``.

        If the concurrency was already reduced after this part was sent, the
        error belongs to the same burst and does not reduce it again.
        """
        condition = self._cond()
        async with condition:
            if self.reductions == seen_reductions:
                old = self.limit
                self.limit = reduced_limit(old)
                self.reductions += 1
                print(
                    f"Telegram rate limit ({type(error).__name__}: {error}); "
                    f"upload concurrency {old} -> {self.limit}",
                    flush=True,
                )
            else:
                print(
                    f"Telegram rate limit ({type(error).__name__}: {error}) "
                    f"during the same burst; concurrency stays {self.limit}",
                    flush=True,
                )
            condition.notify_all()


_controller: ConcurrencyController | None = None


def controller() -> ConcurrencyController:
    """Process-wide controller, so a reduced level carries across files."""
    global _controller
    if _controller is None:
        _controller = ConcurrencyController()
    return _controller


def reset_controller() -> None:
    """Forget the process-wide controller (used by tests)."""
    global _controller
    _controller = None


class UploadConnection:
    """One connection used to send parts. ``sender`` None means the main one."""

    def __init__(self, sender: Any = None, extra: bool = False) -> None:
        self.sender = sender
        self.extra = extra
        self.in_flight = 0
        self.broken = False
        # Set while the connection is being reconnected, so no part is sent
        # on it (or replaces its sender) in the meantime.
        self.recovering = False
        # Bumped whenever the sender is closed by us after a failure, so
        # parts that were in flight on the old sender can tell.
        self.generation = 0


async def _close_sender(sender: Any) -> None:
    if sender is None:
        return
    try:
        await sender.disconnect()
    except Exception:  # noqa: BLE001, S110 - closing is best effort
        pass


async def _open_extra_sender(client: Any) -> Any:
    """Open another connection to the same DC, sharing the auth key."""
    from telethon.network import MTProtoSender

    session = client.session
    auth_key = session.auth_key
    if auth_key is None or not getattr(auth_key, "key", True):
        raise RuntimeError("no authorization key")
    # No automatic reconnect: after a reconnect Telethon would not send
    # initConnection again on this connection, and a failed automatic
    # reconnect can leave the sender unusable. Failures are handled by
    # reopening the connection here instead.
    sender = MTProtoSender(auth_key, loggers=client._log, auto_reconnect=False)
    try:
        async with asyncio.timeout(CONNECT_TIMEOUT):
            await sender.connect(
                client._connection(
                    session.server_address,
                    session.port,
                    session.dc_id,
                    loggers=client._log,
                    proxy=client._proxy,
                    local_addr=getattr(client, "_local_addr", None),
                )
            )
            # Initialize the session on this connection (layer, client info),
            # as Telethon does for its main connection.
            init = getattr(client, "_init_request", None)
            if init is not None:
                from telethon.tl.alltlobjects import LAYER
                from telethon.tl.functions import InvokeWithLayerRequest

                request: Any = init
                if getattr(client, "_no_updates", False):
                    from telethon.tl.functions import InvokeWithoutUpdatesRequest

                    request = InvokeWithoutUpdatesRequest(request)
                await sender.send(InvokeWithLayerRequest(LAYER, request))
    except BaseException:
        await _close_sender(sender)
        raise
    return sender


def _supports_extra_connections(client: Any) -> bool:
    return all(
        hasattr(client, name) for name in ("session", "_connection", "_log")
    ) and (hasattr(client, "_call") or hasattr(client, "_sender"))


async def open_connections(client: Any, wanted: int) -> list[UploadConnection]:
    """Main connection plus extra ones, up to ``wanted`` connections in total."""
    connections = [UploadConnection()]
    if wanted <= 1 or not _supports_extra_connections(client):
        return connections
    for _ in range(wanted - 1):
        try:
            sender = await _open_extra_sender(client)
        except Exception as error:  # noqa: BLE001 - any failure means fall back
            print(
                f"Could not open extra upload connection "
                f"({type(error).__name__}: {error}); using "
                f"{len(connections)} connection(s)",
                flush=True,
            )
            break
        connections.append(UploadConnection(sender, extra=True))
    if len(connections) > 1:
        print(f"Uploading over {len(connections)} connections", flush=True)
    return connections


async def close_connections(connections: list[UploadConnection]) -> None:
    for connection in connections:
        if connection.extra:
            sender, connection.sender = connection.sender, None
            await _close_sender(sender)


async def _notify(limits: "ConcurrencyController") -> None:
    condition = limits._cond()
    async with condition:
        condition.notify_all()


async def _recover(
    client: Any, connection: UploadConnection, limits: "ConcurrencyController"
) -> None:
    """Reconnect a connection that was closed.

    The caller must have set ``connection.recovering``.
    """
    try:
        if connection.extra:
            await _close_sender(connection.sender)
            connection.sender = None
            try:
                connection.sender = await _open_extra_sender(client)
                connection.broken = False
            except Exception as error:  # noqa: BLE001
                connection.broken = True
                print(
                    f"Could not reopen upload connection ({type(error).__name__}: "
                    f"{error}); continuing without it",
                    flush=True,
                )
        else:
            try:
                async with asyncio.timeout(CONNECT_TIMEOUT):
                    if client.is_connected():
                        # Connected, but a part timed out: the connection is
                        # stuck, so close it before connecting again.
                        await client._sender.disconnect()
                    await client.connect()
            except Exception as error:  # noqa: BLE001
                print(
                    f"Could not reconnect ({type(error).__name__}: {error})",
                    flush=True,
                )
    finally:
        connection.recovering = False
        await _notify(limits)


def _sender_for(client: Any, connection: UploadConnection) -> Any:
    return connection.sender if connection.extra else getattr(client, "_sender", None)


async def _send(client: Any, connection: UploadConnection, request: Any) -> Any:
    """Send one part request so that flood waits and disconnects surface here.

    Telethon's ``_call`` sleeps through flood waits up to
    ``client.flood_sleep_threshold`` (60 s by default) even when
    ``flood_sleep_threshold=0`` is passed, because it compares the wait with
    the client-wide threshold. Sending through the sender directly lets the
    flood wait reach the adaptive concurrency logic right away.

    Telethon also leaves requests that were still queued, and not yet
    written, unresolved when a connection is closed (for example by transport
    error -429). Waiting on the sender's ``disconnected`` future as well
    turns that into an error instead of a hang.
    """
    sender = _sender_for(client, connection)
    if sender is None or not hasattr(sender, "send"):
        # Test doubles and clients without direct sender access.
        if hasattr(client, "_call"):
            target = connection.sender if connection.extra else client._sender
            return await client._call(target, request, flood_sleep_threshold=0)
        if connection.extra:
            raise RuntimeError("extra connection without client._call")
        return await client(request)

    if getattr(client, "_no_updates", False):
        from telethon.tl.functions import InvokeWithoutUpdatesRequest

        request = InvokeWithoutUpdatesRequest(request)
    future = sender.send(request)
    disconnected = getattr(sender, "disconnected", None)
    if not asyncio.isfuture(disconnected):
        return await future
    waiter = asyncio.ensure_future(disconnected)
    try:
        await asyncio.wait(
            {future, waiter},
            timeout=PART_TIMEOUT,
            return_when=asyncio.FIRST_COMPLETED,
        )
    except BaseException:
        future.cancel()
        raise
    finally:
        if not waiter.done():
            waiter.cancel()
        elif not waiter.cancelled():
            waiter.exception()  # retrieve it so it is not logged as unretrieved
    if future.done():
        return future.result()
    future.cancel()
    if waiter.done():
        raise ConnectionError(
            "upload connection disconnected before the part was answered"
        )
    raise TimeoutError(f"upload part was not answered within {PART_TIMEOUT:g}s")


def _connection_lost(
    client: Any, connection: UploadConnection, error: BaseException, generation: int
) -> bool:
    """Whether the connection of this part was closed by the failure."""
    if connection.generation != generation:
        return False
    if isinstance(error, InvalidBufferError) and error.code == TRANSPORT_FLOOD_CODE:
        return True
    if isinstance(error, TimeoutError):
        return True
    sender = _sender_for(client, connection)
    check = getattr(sender, "is_connected", None)
    if callable(check):
        return not check()
    return isinstance(error, (OSError, ConnectionError))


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

    limits = controller()
    cap = max(1, workers) if workers is not None else None
    start_limit = limits.limit

    effective = limits.limit if cap is None else min(limits.limit, cap)
    # Only open as many connections as this file can use: a small file
    # should not open connections it never sends on.
    usable_parts = min(part_count, effective)
    wanted = min(
        MAX_CONNECTIONS, max(1, math.ceil(usable_parts / PARTS_PER_CONNECTION))
    )
    connections = await open_connections(client, wanted)

    loop = asyncio.get_running_loop()
    sent_bytes = 0
    failure: BaseException | None = None
    started = time.monotonic()

    async def send_part(index: int, data: bytes) -> None:
        attempts = 0
        limit_attempts = 0
        avoid: UploadConnection | None = None
        while True:
            connection = await limits.acquire(connections, cap, avoid)
            avoid = None
            seen_reductions = limits.reductions
            generation = connection.generation
            if is_big:
                request: Any = SaveBigFilePartRequest(file_id, index, part_count, data)
            else:
                request = SaveFilePartRequest(file_id, index, data)
            lost = False
            error: BaseException = RuntimeError("unreachable")
            try:
                result = await _send(client, connection, request)
            except Exception as exc:  # noqa: BLE001 - classified below
                error = exc
                lost = _connection_lost(client, connection, error, generation)
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    await limits.release(connection)
                    raise
                # Telethon cancels pending requests when it closes a
                # connection without an error.
                error = ConnectionError("upload connection closed")
                lost = True
            else:
                await limits.release(connection)
                if not result:
                    raise RuntimeError(f"Failed to upload file part {index}.")
                return

            limit_error = is_limit_error(error)
            if (
                lost
                and not connection.recovering
                and connection.generation == generation
            ):
                # First part to notice this failure reconnects the connection.
                # It stays unavailable until then, so other parts are not sent
                # on a closed connection.
                connection.recovering = True
                connection.generation += 1
                await limits.release(connection)
                await _recover(client, connection, limits)
            else:
                await limits.release(connection)

            if limit_error:
                limit_attempts += 1
                await limits.on_limit(seen_reductions, error)
                if limit_attempts >= LIMIT_ATTEMPTS:
                    raise error
                avoid = connection
                wait = limit_wait_seconds(error)
                print(
                    f"Waiting {wait:g}s before retrying part {index} of {file_name}",
                    flush=True,
                )
                await asyncio.sleep(wait)
                continue
            if (
                lost
                and connection.extra
                and connection.broken
                and any(not c.broken for c in connections)
            ):
                # The extra connection could not be reopened; retry elsewhere.
                await limits.on_connection_lost()
                continue
            attempts += 1
            if attempts >= PART_ATTEMPTS or not (lost or _is_retryable(error)):
                raise error
            print(
                f"Retrying part {index} of {file_name} after error: {error}",
                flush=True,
            )
            await asyncio.sleep(attempts)
            continue

    fd = os.open(file, os.O_RDONLY)
    try:
        parts: asyncio.Queue[int] = asyncio.Queue()
        for index in range(part_count):
            parts.put_nowait(index)

        async def worker() -> None:
            nonlocal sent_bytes, failure
            while failure is None:
                try:
                    index = parts.get_nowait()
                except asyncio.QueueEmpty:
                    return
                # Read this part by offset; workers finish out of order.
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

        # Enough workers to fill every connection; the controller caps
        # how many parts are actually in flight.
        worker_count = max(1, min(part_count, MAX_IN_FLIGHT))
        await asyncio.gather(*(worker() for _ in range(worker_count)))
    finally:
        os.close(fd)
        await close_connections(connections)

    elapsed = max(time.monotonic() - started, 1e-9)
    if failure is not None:
        raise failure

    print(
        f"Uploaded {file_name}: {file_size / (1024 * 1024):.1f} MiB in "
        f"{elapsed:.1f}s ({file_size / elapsed / (1024 * 1024):.2f} MiB/s), "
        f"concurrency {start_limit} -> {limits.limit}, "
        f"{len(connections)} connection(s)",
        flush=True,
    )

    if is_big:
        return types.InputFileBig(file_id, part_count, file_name)

    md5 = hashlib.md5(await loop.run_in_executor(None, Path(file).read_bytes))
    return InputSizedFile(file_id, part_count, file_name, md5, file_size)
