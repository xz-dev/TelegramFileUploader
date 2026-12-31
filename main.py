#!/usr/bin/env python3

import asyncio
import sys
from argparse import ArgumentParser, ArgumentTypeError
from dataclasses import dataclass
from os import environ
from typing import Any

from telethon import TelegramClient
from telethon.tl.types import PeerChannel, PeerChat

ALBUM_LIMIT = 10


@dataclass
class UploadResult:
    """Result of a file upload operation."""

    message_urls: list[str]
    message_ids: list[int]
    last_album_message_id: int | None = None


def validate_env():
    """Validate required environment variables. Returns (api_id, api_hash, bot_token)."""
    api_id = environ.get("API_ID")
    if not api_id:
        print("API_ID is missing", flush=True)
        sys.exit(1)
    api_id = int(api_id)
    api_hash = environ.get("API_HASH")
    if not api_hash:
        print("API_HASH is missing", flush=True)
        sys.exit(1)
    bot_token = environ.get("BOT_TOKEN")
    if not bot_token:
        print("BOT_TOKEN is missing", flush=True)
        sys.exit(1)
    return api_id, api_hash, bot_token


def build_message_url(
    peer_id, message_id: int, chat_username: str | None = None
) -> str:
    """Build a Telegram message URL from peer info and message ID.

    Args:
        peer_id: The peer ID object from the message (PeerChannel, PeerChat, or PeerUser).
        message_id: The message ID.
        chat_username: The chat's public username, if available.

    Returns:
        A URL string like https://t.me/username/123 or https://t.me/c/channel_id/123.
    """
    if chat_username:
        return f"https://t.me/{chat_username}/{message_id}"

    if isinstance(peer_id, PeerChannel):
        return f"https://t.me/c/{peer_id.channel_id}/{message_id}"

    if isinstance(peer_id, PeerChat):
        return f"https://t.me/c/{peer_id.chat_id}/{message_id}"

    # PeerUser (direct message) - no web URL available
    return f"https://t.me/c/{peer_id.user_id}/{message_id}"


async def upload(
    client: TelegramClient,
    to: int | str,
    message: str,
    files: list[str],
    reply_to: int | None = None,
) -> UploadResult:
    """Upload files and send them as a grouped message to the target chat.

    Returns:
        UploadResult containing message URLs and IDs.
    """

    # Printing upload progress
    def callback(current, total):
        print(f"Uploaded: {current / total * 100}%", flush=True)

    # Upload files
    uploaded_files = []
    for file in files:
        print(f"Uploading {file}", flush=True)
        ufile = await client.upload_file(file, progress_callback=callback)
        print(f"Uploaded {file}", flush=True)
        uploaded_files.append(ufile)

    print("Sending message", flush=True)
    chunks = [
        uploaded_files[i : i + ALBUM_LIMIT]
        for i in range(0, len(uploaded_files), ALBUM_LIMIT)
    ] or [[]]
    sent_messages = []
    current_reply = reply_to
    last_album_message_id = None
    for index, chunk in enumerate(chunks):
        caption: list[str | None] = [None] * len(chunk)
        if index == 0:
            caption = [None] * (len(chunk) - 1) + [message]
        reply_options: dict[str, Any] = {}
        if current_reply is not None:
            reply_options["reply_to"] = current_reply
        sent = await client.send_file(
            entity=to,
            file=chunk,
            caption=caption,  # type: ignore[arg-type]
            **reply_options,
        )
        # Normalize to list (single file returns a single Message, not a list)
        album = list(sent) if isinstance(sent, list) else [sent]
        sent_messages.extend(album)
        if album:
            # The next album replies to this album, forming a chain.
            last_album_message_id = album[0].id
            current_reply = last_album_message_id
    print("Sent message", flush=True)

    # Resolve chat username for public URL construction
    chat_username = None
    try:
        entity = await client.get_entity(to)
        chat_username = getattr(entity, "username", None)
    except Exception as e:  # noqa: BLE001 - username lookup is best-effort; any failure falls back to private URL format
        print(
            f"Could not resolve chat username, using private URL format: {e}",
            flush=True,
        )

    # Build URLs for each message
    message_urls = []
    message_ids = []
    for msg in sent_messages:
        message_ids.append(msg.id)
        url = build_message_url(msg.peer_id, msg.id, chat_username)
        message_urls.append(url)

    return UploadResult(
        message_urls=message_urls,
        message_ids=message_ids,
        last_album_message_id=last_album_message_id,
    )


def write_github_output(result: UploadResult):
    """Write upload results to GitHub Actions output file if running in CI."""
    github_output = environ.get("GITHUB_OUTPUT")
    if not github_output:
        return
    with open(github_output, "a") as f:
        f.write(f"message_urls={','.join(result.message_urls)}\n")
        f.write(f"message_ids={','.join(str(i) for i in result.message_ids)}\n")
        # First URL/ID as convenience outputs
        f.write(f"message_url={result.message_urls[0]}\n")
        f.write(f"message_id={result.message_ids[0]}\n")
        f.write(f"last_message_id={result.message_ids[-1]}\n")
        last_album = result.last_album_message_id
        if last_album is None:
            last_album = result.message_ids[-1]
        f.write(f"last_album_message_id={last_album}\n")


def parse_reply_to(value: str) -> int | None:
    """Parse an optional reply target. An empty value means no reply."""
    value = value.strip()
    if not value:
        return None
    if not (value.isascii() and value.isdigit()) or int(value) <= 0:
        raise ArgumentTypeError(
            f"--reply-to must be a positive message ID or empty, got {value!r}"
        )
    return int(value)


def get_arg_parser():
    """Create the argument parser for CLI usage."""
    parser = ArgumentParser(prog="TelegramFileUploader", epilog="@GitHub:xz-dev")
    parser.add_argument("--to", help="Chat ID or username")
    parser.add_argument("--message", help="Message")
    parser.add_argument("--files", help="Files", nargs="+")
    parser.add_argument(
        "--reply-to",
        type=parse_reply_to,
        default=None,
        help="ID of the message to reply to (empty sends a normal message)",
    )
    return parser


def parse_entity(to: str) -> int | str:
    """Parse the --to argument into an int (chat ID) or str (username).

    Telethon bots cannot resolve entity from numeric strings;
    they must be passed as int.
    """
    try:
        return int(to)
    except (ValueError, TypeError):
        return to


def process_files_arg(files):
    """Process --files argument to handle newlines from GitHub Actions multi-line input."""
    processed_files = []
    for file_arg in files:
        processed_files.extend(
            [arg.strip() for arg in file_arg.splitlines() if arg.strip()]
        )
    return processed_files


async def async_main():
    api_id, api_hash, bot_token = validate_env()

    parser = get_arg_parser()
    args = parser.parse_args()

    if args.files:
        args.files = process_files_arg(args.files)

    bot = TelegramClient("bot", api_id, api_hash)
    await bot.start(bot_token=bot_token)
    try:
        if args.reply_to is not None:
            result = await upload(
                bot,
                parse_entity(args.to),
                args.message,
                args.files,
                reply_to=args.reply_to,
            )
        else:
            result = await upload(bot, parse_entity(args.to), args.message, args.files)
    finally:
        await bot.disconnect()

    # Output results
    for url in result.message_urls:
        print(f"Message URL: {url}", flush=True)

    write_github_output(result)


if __name__ == "__main__":
    asyncio.run(async_main())

    # Example:
    # python3 main.py --to "me" --message "Hello, World!" --files "file1.txt" "file2.txt"
