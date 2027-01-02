"""Unit tests for pure functions in main.py (no network, no Telegram API)."""

import os
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from telethon.errors import FilePartMissingError
from telethon.tl.types import PeerChannel, PeerChat, PeerUser

import main as main_module
from main import (
    UploadResult,
    async_main,
    build_message_url,
    get_arg_parser,
    parse_entity,
    process_files_arg,
    upload,
    validate_env,
    write_github_output,
)


class TestProcessFilesArg:
    """Tests for the file argument processing logic."""

    def test_single_file(self):
        assert process_files_arg(["file1.txt"]) == ["file1.txt"]

    def test_multiple_separate_args(self):
        assert process_files_arg(["file1.txt", "file2.txt"]) == [
            "file1.txt",
            "file2.txt",
        ]

    def test_multiline_input(self):
        """GitHub Actions passes multi-line input as a single string."""
        assert process_files_arg(["file1.txt\nfile2.txt"]) == ["file1.txt", "file2.txt"]

    def test_multiline_with_trailing_newline(self):
        assert process_files_arg(["file1.txt\nfile2.txt\n"]) == [
            "file1.txt",
            "file2.txt",
        ]

    def test_multiline_with_carriage_return(self):
        """Windows-style line endings from GitHub Actions."""
        assert process_files_arg(["file1.txt\r\nfile2.txt\r\n"]) == [
            "file1.txt",
            "file2.txt",
        ]

    def test_strips_leading_and_trailing_whitespace(self):
        assert process_files_arg(["  file1.txt  \n  file2.txt  "]) == [
            "file1.txt",
            "file2.txt",
        ]

    def test_filters_empty_lines(self):
        assert process_files_arg(["file1.txt\n\n\nfile2.txt"]) == [
            "file1.txt",
            "file2.txt",
        ]

    def test_filters_whitespace_only_lines(self):
        assert process_files_arg(["file1.txt\n   \n  \nfile2.txt"]) == [
            "file1.txt",
            "file2.txt",
        ]

    def test_multiple_args_each_with_newlines(self):
        result = process_files_arg(["a.txt\nb.txt", "c.txt\nd.txt"])
        assert result == ["a.txt", "b.txt", "c.txt", "d.txt"]

    def test_empty_list(self):
        assert process_files_arg([]) == []

    def test_only_whitespace_input(self):
        assert process_files_arg(["  \n  \n  "]) == []

    def test_preserves_paths_with_spaces(self):
        """File paths may contain spaces - only strip leading/trailing."""
        assert process_files_arg(["path/to/my file.txt"]) == ["path/to/my file.txt"]

    def test_preserves_absolute_paths(self):
        assert process_files_arg(["/tmp/build/artifact.zip"]) == [
            "/tmp/build/artifact.zip"
        ]


class TestGetArgParser:
    """Tests for CLI argument parsing."""

    def test_all_args_parsed(self):
        parser = get_arg_parser()
        args = parser.parse_args(
            ["--to", "chat123", "--message", "hello", "--files", "a.txt", "b.txt"]
        )
        assert args.to == "chat123"
        assert args.message == "hello"
        assert args.files == ["a.txt", "b.txt"]

    def test_single_file(self):
        parser = get_arg_parser()
        args = parser.parse_args(["--to", "x", "--message", "m", "--files", "only.txt"])
        assert args.files == ["only.txt"]

    def test_multiple_files(self):
        parser = get_arg_parser()
        args = parser.parse_args(
            ["--to", "x", "--message", "m", "--files", "f1", "f2", "f3"]
        )
        assert args.files == ["f1", "f2", "f3"]

    def test_no_args_defaults_to_none(self):
        parser = get_arg_parser()
        args = parser.parse_args([])
        assert args.to is None
        assert args.message is None
        assert args.files is None

    def test_message_with_spaces(self):
        parser = get_arg_parser()
        args = parser.parse_args(
            ["--to", "x", "--message", "hello world", "--files", "f.txt"]
        )
        assert args.message == "hello world"


class TestValidateEnv:
    """Tests for environment variable validation."""

    def test_all_env_vars_present(self):
        with patch.dict(
            "os.environ",
            {"API_ID": "12345", "API_HASH": "abc123", "BOT_TOKEN": "tok:en"},
            clear=True,
        ):
            api_id, api_hash, bot_token = validate_env()
            assert api_id == 12345
            assert api_hash == "abc123"
            assert bot_token == "tok:en"

    def test_missing_api_id_exits(self):
        with patch.dict("os.environ", {}, clear=True), pytest.raises(SystemExit):
            validate_env()

    def test_missing_api_hash_exits(self):
        with (
            patch.dict("os.environ", {"API_ID": "123"}, clear=True),
            pytest.raises(SystemExit),
        ):
            validate_env()

    def test_missing_bot_token_exits(self):
        with (
            patch.dict("os.environ", {"API_ID": "123", "API_HASH": "abc"}, clear=True),
            pytest.raises(SystemExit),
        ):
            validate_env()

    def test_non_numeric_api_id_raises(self):
        with (
            patch.dict(
                "os.environ",
                {"API_ID": "not_a_number", "API_HASH": "abc", "BOT_TOKEN": "tok"},
                clear=True,
            ),
            pytest.raises(ValueError),
        ):
            validate_env()


class TestBuildMessageUrl:
    """Tests for building Telegram message URLs."""

    def test_public_channel_with_username(self):
        peer = PeerChannel(channel_id=123456)
        url = build_message_url(peer, 42, chat_username="mychannel")
        assert url == "https://t.me/mychannel/42"

    def test_private_channel_no_username(self):
        peer = PeerChannel(channel_id=123456)
        url = build_message_url(peer, 42)
        assert url == "https://t.me/c/123456/42"

    def test_private_channel_username_none(self):
        peer = PeerChannel(channel_id=789)
        url = build_message_url(peer, 10, chat_username=None)
        assert url == "https://t.me/c/789/10"

    def test_group_chat(self):
        peer = PeerChat(chat_id=654321)
        url = build_message_url(peer, 99)
        assert url == "https://t.me/c/654321/99"

    def test_group_chat_with_username(self):
        """Public groups with a username should use the username format."""
        peer = PeerChat(chat_id=654321)
        url = build_message_url(peer, 99, chat_username="mygroup")
        assert url == "https://t.me/mygroup/99"

    def test_direct_message(self):
        peer = PeerUser(user_id=111)
        url = build_message_url(peer, 5)
        assert url == "https://t.me/c/111/5"

    def test_direct_message_with_username(self):
        peer = PeerUser(user_id=111)
        url = build_message_url(peer, 5, chat_username="someuser")
        assert url == "https://t.me/someuser/5"

    def test_message_id_is_integer(self):
        peer = PeerChannel(channel_id=1)
        url = build_message_url(peer, 1)
        assert "/1" in url

    def test_large_ids(self):
        peer = PeerChannel(channel_id=1234567890123)
        url = build_message_url(peer, 999999)
        assert url == "https://t.me/c/1234567890123/999999"


class TestUploadResult:
    """Tests for the UploadResult dataclass."""

    def test_creation(self):
        result = UploadResult(
            message_urls=["https://t.me/c/123/1"],
            message_ids=[1],
        )
        assert result.message_urls == ["https://t.me/c/123/1"]
        assert result.message_ids == [1]

    def test_multiple_messages(self):
        result = UploadResult(
            message_urls=["https://t.me/c/123/1", "https://t.me/c/123/2"],
            message_ids=[1, 2],
        )
        assert len(result.message_urls) == 2
        assert len(result.message_ids) == 2


class TestWriteGithubOutput:
    """Tests for GitHub Actions output writing."""

    def test_no_github_output_env(self):
        """Should do nothing when GITHUB_OUTPUT is not set."""
        result = UploadResult(
            message_urls=["https://t.me/c/123/1"],
            message_ids=[1],
        )
        with patch.dict("os.environ", {}, clear=True):
            # Should not raise
            write_github_output(result)

    def test_writes_to_github_output_file(self):
        """Should write outputs to the GITHUB_OUTPUT file."""
        result = UploadResult(
            message_urls=["https://t.me/chan/1", "https://t.me/chan/2"],
            message_ids=[1, 2],
        )
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            output_path = f.name

        try:
            with patch.dict("os.environ", {"GITHUB_OUTPUT": output_path}, clear=True):
                write_github_output(result)
            with open(output_path) as f:
                content = f.read()
            assert "message_urls=https://t.me/chan/1,https://t.me/chan/2" in content
            assert "message_ids=1,2" in content
            assert "message_url=https://t.me/chan/1" in content
            assert "message_id=1" in content
        finally:
            os.unlink(output_path)

    def test_single_message_output(self):
        """Single message should still produce all output keys."""
        result = UploadResult(
            message_urls=["https://t.me/test/5"],
            message_ids=[5],
        )
        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            output_path = f.name

        try:
            with patch.dict("os.environ", {"GITHUB_OUTPUT": output_path}, clear=True):
                write_github_output(result)
            with open(output_path) as f:
                content = f.read()
            assert "message_urls=https://t.me/test/5" in content
            assert "message_ids=5" in content
            assert "message_url=https://t.me/test/5" in content
            assert "message_id=5" in content
        finally:
            os.unlink(output_path)


class TestParseEntity:
    """Tests for the --to argument parsing."""

    def test_numeric_string_becomes_int(self):
        assert parse_entity("-1003746238037") == -1003746238037

    def test_positive_numeric_string(self):
        assert parse_entity("123456") == 123456

    def test_username_stays_string(self):
        assert parse_entity("@mychannel") == "@mychannel"

    def test_plain_username_stays_string(self):
        assert parse_entity("mychannel") == "mychannel"

    def test_empty_string_stays_string(self):
        assert parse_entity("") == ""


def make_telegram_client(file_count: int) -> AsyncMock:
    client = AsyncMock()
    client.upload_file.side_effect = [f"uploaded-{i}" for i in range(file_count)]
    sent = [
        SimpleNamespace(id=100 + i, peer_id=PeerChannel(channel_id=123))
        for i in range(file_count)
    ]
    client.send_file.return_value = sent[0] if file_count == 1 else sent
    client.get_entity.return_value = SimpleNamespace(username="testchannel")
    return client


class TestReplyTo:
    """Tests for the optional reply-to input."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("file_count", [1, 2])
    async def test_upload_replies_to_message(self, file_count):
        client = make_telegram_client(file_count)
        files = [f"file{i}.txt" for i in range(file_count)]

        result = await upload(client, "chat", "hello", files, reply_to=42)

        client.send_file.assert_awaited_once_with(
            entity="chat",
            file=[f"uploaded-{i}" for i in range(file_count)],
            caption=[None] * (file_count - 1) + ["hello"],
            reply_to=42,
        )
        assert result.message_ids == [100 + i for i in range(file_count)]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("file_count", [1, 2])
    async def test_upload_without_reply_is_unchanged(self, file_count):
        client = make_telegram_client(file_count)
        files = [f"file{i}.txt" for i in range(file_count)]

        await upload(client, "chat", "hello", files)

        client.send_file.assert_awaited_once_with(
            entity="chat",
            file=[f"uploaded-{i}" for i in range(file_count)],
            caption=[None] * (file_count - 1) + ["hello"],
        )

    def test_parser_default(self):
        assert get_arg_parser().parse_args([]).reply_to is None

    @pytest.mark.parametrize(
        "value,expected", [("", None), ("  ", None), ("42", 42), (" 42 ", 42)]
    )
    def test_parser_reply_to(self, value, expected):
        args = get_arg_parser().parse_args([f"--reply-to={value}"])
        assert args.reply_to == expected

    @pytest.mark.parametrize("value", ["abc", "0", "-1", "1,2", "1.5"])
    def test_parser_rejects_invalid_reply_to(self, value):
        with pytest.raises(SystemExit) as exc:
            get_arg_parser().parse_args([f"--reply-to={value}"])
        assert exc.value.code == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "extra,expected",
        [
            ([], None),
            (["--reply-to="], None),
            (["--reply-to=42"], 42),
            (["--reply-to", "42"], 42),
        ],
    )
    async def test_async_main_reply_to(self, extra, expected):
        client = make_telegram_client(2)
        env = {"API_ID": "12345", "API_HASH": "abc123", "BOT_TOKEN": "tok:en"}
        argv = [
            "main.py",
            "--to=123",
            "--message=hello",
            "--files=a.txt\nb.txt",
            *extra,
        ]
        with (
            patch.dict("os.environ", env, clear=True),
            patch.object(sys, "argv", argv),
            patch("main.TelegramClient") as client_class,
        ):
            client_class.return_value = client
            await async_main()

        kwargs = client.send_file.await_args.kwargs
        if expected is None:
            assert "reply_to" not in kwargs
        else:
            assert kwargs["reply_to"] == expected
        client.disconnect.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_invalid_reply_to_fails_before_connecting(self):
        env = {"API_ID": "12345", "API_HASH": "abc123", "BOT_TOKEN": "tok:en"}
        argv = [
            "main.py",
            "--to=123",
            "--message=hello",
            "--files=a.txt",
            "--reply-to=bad",
        ]
        with (
            patch.dict("os.environ", env, clear=True),
            patch.object(sys, "argv", argv),
            patch("main.TelegramClient") as client_class,
            pytest.raises(SystemExit),
        ):
            await async_main()
        client_class.assert_not_called()


class TestAlbumChunking:
    """Tests for splitting large uploads into a chain of albums."""

    def make_client(self, count: int) -> AsyncMock:
        client = AsyncMock()
        client.upload_file.side_effect = [f"uploaded-{i}" for i in range(count)]
        next_id = 100

        async def send_file(*, entity, file, caption, **kwargs):
            nonlocal next_id
            sent = []
            for _ in file:
                sent.append(
                    SimpleNamespace(id=next_id, peer_id=PeerChannel(channel_id=123))
                )
                next_id += 1
            return sent[0] if len(sent) == 1 else sent

        client.send_file.side_effect = send_file
        client.get_entity.return_value = SimpleNamespace(username="testchannel")
        return client

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "count,sizes",
        [
            (10, [10]),
            (11, [10, 1]),
            (12, [10, 2]),
            (20, [10, 10]),
            (21, [10, 10, 1]),
            (31, [10, 10, 10, 1]),
        ],
    )
    @pytest.mark.parametrize("reply_to", [None, 42])
    async def test_albums_form_reply_chain(self, count, sizes, reply_to):
        client = self.make_client(count)
        files = [f"file{i}.txt" for i in range(count)]

        result = await upload(client, "chat", "hello", files, reply_to=reply_to)

        calls = client.send_file.await_args_list
        assert [len(call.kwargs["file"]) for call in calls] == sizes
        assert [f for call in calls for f in call.kwargs["file"]] == [
            f"uploaded-{i}" for i in range(count)
        ]
        expected_reply = reply_to
        offset = 0
        for index, (call, size) in enumerate(zip(calls, sizes)):
            expected_caption = [None] * size
            if index == 0:
                expected_caption[-1] = "hello"
            assert call.kwargs["caption"] == expected_caption
            if expected_reply is None:
                assert "reply_to" not in call.kwargs
            else:
                assert call.kwargs["reply_to"] == expected_reply
            expected_reply = 100 + offset
            offset += size

        assert result.message_ids == list(range(100, 100 + count))
        assert result.message_urls == [
            f"https://t.me/testchannel/{100 + i}" for i in range(count)
        ]
        assert result.last_album_message_id == 100 + count - sizes[-1]
        client.get_entity.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_writes_last_message_outputs(self, tmp_path):
        result = await upload(
            self.make_client(21), "chat", "hello", [f"{i}.txt" for i in range(21)]
        )
        output = tmp_path / "output"
        with patch.dict("os.environ", {"GITHUB_OUTPUT": str(output)}, clear=True):
            write_github_output(result)
        values = dict(line.split("=", 1) for line in output.read_text().splitlines())
        assert values["message_id"] == "100"
        assert values["last_message_id"] == "120"
        assert values["last_album_message_id"] == "120"

    @pytest.mark.asyncio
    async def test_last_album_output_for_multiple_files(self, tmp_path):
        result = await upload(
            self.make_client(13), "chat", "hello", [f"{i}.txt" for i in range(13)]
        )
        output = tmp_path / "output"
        with patch.dict("os.environ", {"GITHUB_OUTPUT": str(output)}, clear=True):
            write_github_output(result)
        values = dict(line.split("=", 1) for line in output.read_text().splitlines())
        assert values["last_message_id"] == "112"
        assert values["last_album_message_id"] == "110"

    @pytest.mark.asyncio
    async def test_failure_stops_remaining_albums(self):
        client = self.make_client(25)
        client.send_file.side_effect = [
            [
                SimpleNamespace(id=100 + i, peer_id=PeerChannel(channel_id=123))
                for i in range(10)
            ],
            RuntimeError("send failed"),
        ]
        with pytest.raises(RuntimeError, match="send failed"):
            await upload(client, "chat", "hello", [f"{i}.txt" for i in range(25)])
        assert client.send_file.await_count == 2


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeClient:
    """Records uploads and sends; can fail sends with FilePartMissingError."""

    def __init__(self, clock, upload_seconds=60.0, fail_sends=0):
        self.clock = clock
        self.upload_seconds = upload_seconds
        self.fail_sends = fail_sends
        self.uploads = []
        self.sends = []
        self._next_id = 100

    async def upload_file(self, file, progress_callback=None):
        self.uploads.append(file)
        self.clock.now += self.upload_seconds
        return f"handle:{file}:{len(self.uploads)}"

    async def send_file(self, entity, file, caption, **options):
        if self.fail_sends > 0:
            self.fail_sends -= 1
            raise FilePartMissingError(request=None, capture=248)
        files = list(file) if isinstance(file, list) else [file]
        self.sends.append((files, caption, dict(options)))
        messages = []
        for _ in files or [None]:
            messages.append(
                SimpleNamespace(
                    id=self._next_id,
                    peer_id=PeerChannel(channel_id=1),
                )
            )
            self._next_id += 1
        return messages if isinstance(file, list) else messages[0]

    async def get_entity(self, to):
        return SimpleNamespace(username="chan")


class TestStaleUploadRefresh:
    @pytest.mark.asyncio
    async def test_fresh_uploads_are_not_reuploaded(self, monkeypatch):
        clock = FakeClock()
        monkeypatch.setattr(main_module.time, "monotonic", clock)
        client = FakeClient(clock, upload_seconds=30)
        await upload(client, 1, "m", ["a", "b", "c"])
        assert client.uploads == ["a", "b", "c"]
        assert len(client.sends) == 1

    @pytest.mark.asyncio
    async def test_stale_uploads_are_refreshed_newest_first(self, monkeypatch):
        clock = FakeClock()
        monkeypatch.setattr(main_module.time, "monotonic", clock)
        # Each upload takes 6 minutes; after 4 files the first is 18 min old.
        client = FakeClient(clock, upload_seconds=360)
        await upload(client, 1, "m", ["a", "b", "c", "big"])
        # c finished 6 min before sending, so it is still fresh.
        assert client.uploads == ["a", "b", "c", "big", "b", "a"]
        sent_files = client.sends[0][0]
        assert sent_files == [
            "handle:a:6",
            "handle:b:5",
            "handle:c:3",
            "handle:big:4",
        ]

    @pytest.mark.asyncio
    async def test_missing_parts_trigger_reupload_and_retry(self, monkeypatch):
        clock = FakeClock()
        monkeypatch.setattr(main_module.time, "monotonic", clock)
        client = FakeClient(clock, upload_seconds=10, fail_sends=1)
        result = await upload(client, 1, "m", ["a", "b"])
        assert client.uploads == ["a", "b", "b", "a"]
        assert len(client.sends) == 1
        assert client.sends[0][0] == ["handle:a:4", "handle:b:3"]
        assert len(result.message_ids) == 2

    @pytest.mark.asyncio
    async def test_missing_parts_gives_up_after_attempts(self, monkeypatch):
        clock = FakeClock()
        monkeypatch.setattr(main_module.time, "monotonic", clock)
        client = FakeClient(clock, upload_seconds=10, fail_sends=5)
        with pytest.raises(FilePartMissingError):
            await upload(client, 1, "m", ["a"])
        assert len(client.uploads) == 1 + 2

    @pytest.mark.asyncio
    async def test_other_errors_are_not_retried(self, monkeypatch):
        clock = FakeClock()
        monkeypatch.setattr(main_module.time, "monotonic", clock)
        client = FakeClient(clock, upload_seconds=10)

        async def boom(**kwargs):
            raise RuntimeError("nope")

        client.send_file = boom
        with pytest.raises(RuntimeError):
            await upload(client, 1, "m", ["a"])
        assert client.uploads == ["a"]
