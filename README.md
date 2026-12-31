# Telegram File Uploader

A GitHub Action (and standalone CLI tool) for uploading files to Telegram using [Telethon](https://github.com/LonamiWebs/Telethon). Upload build artifacts, logs, or any files directly to a Telegram chat as a grouped message.

## Features

- Upload multiple files as a single grouped message (album)
- Automatically split more than 10 files into albums of up to 10 files, with each album replying to the previous one
- Optionally send the uploaded files as a reply to an existing message
- Upload progress reporting
- Returns message URLs and IDs after upload
- GitHub Actions outputs for downstream steps
- Works as a GitHub Action or standalone CLI tool
- Docker support

## Prerequisites

- Python 3.9+
- A Telegram Bot Token from [BotFather](https://t.me/botfather)
- Telegram API credentials (`API_ID` and `API_HASH`) from [my.telegram.org](https://my.telegram.org/)

## Environment Variables

| Variable | Required | Description |
|----------|----------|-------------|
| `API_ID` | Yes | Your Telegram API ID (integer) |
| `API_HASH` | Yes | Your Telegram API hash |
| `BOT_TOKEN` | Yes | Bot token from BotFather |

## GitHub Action Usage

### Inputs

| Input | Required | Description |
|-------|----------|-------------|
| `to-who` | Yes | The recipient (chat ID or username) |
| `message` | Yes | The message/caption to send with the files |
| `files` | Yes | File paths to upload, one file per line |
| `reply-to` | No | ID of the message to reply to, in the same chat. If omitted or empty, sends a normal message |

### Outputs

| Output | Description |
|--------|-------------|
| `message_url` | URL of the first uploaded message |
| `message_urls` | Comma-separated URLs of all uploaded messages |
| `message_id` | ID of the first uploaded message |
| `message_ids` | Comma-separated IDs of all uploaded messages |
| `last_message_id` | ID of the last uploaded message |
| `last_album_message_id` | ID of the first message in the last uploaded album. Use it as `reply-to` in a later step to continue the chain |

### Example Workflow

Create `.github/workflows/telegram-upload.yml`:

```yaml
name: Upload Files to Telegram

on: [push]

jobs:
  upload-to-telegram:
    runs-on: ubuntu-latest
    steps:
    - uses: actions/checkout@v3

    - name: Upload files to Telegram
      id: upload
      uses: xz-dev/TelegramFileUploader@v1
      with:
        to-who: 'username_or_chat_id'
        message: 'Here are your files!'
        files: |
          /path/to/file1
          /path/to/file2
      env:
        API_ID: ${{ secrets.API_ID }}
        API_HASH: ${{ secrets.API_HASH }}
        BOT_TOKEN: ${{ secrets.BOT_TOKEN }}

    - name: Print message URL
      run: echo "Uploaded to ${{ steps.upload.outputs.message_url }}"
```

Set `API_ID`, `API_HASH`, and `BOT_TOKEN` in your repository's **Settings > Secrets and variables > Actions**.

For a real-world usage example, see the [UpgradeAll Android CI workflow](https://github.com/DUpdateSystem/UpgradeAll/blob/master/.github/workflows/android.yml).

### Replying to a Message

Set `reply-to` to a message ID, for example the `message_id` output of an earlier upload:

```yaml
    - name: Upload more files as a reply
      uses: xz-dev/TelegramFileUploader@v1.4.0
      with:
        to-who: 'username_or_chat_id'
        message: 'Here are the remaining files!'
        files: /path/to/file3
        reply-to: ${{ steps.upload.outputs.message_id }}
      env:
        API_ID: ${{ secrets.API_ID }}
        API_HASH: ${{ secrets.API_HASH }}
        BOT_TOKEN: ${{ secrets.BOT_TOKEN }}
```

Files are sent in albums of up to 10, Telegram's limit. The first album carries the caption and replies to `reply-to` if it is set. Each subsequent album has no caption and replies to the first message of the previous album.

If `reply-to` is empty (for example, because the earlier step failed), the files are sent as a normal message. A value that is not a positive integer fails before any file is uploaded.

## Standalone CLI Usage

```bash
pip install -r requirements.txt

export API_ID="your_api_id"
export API_HASH="your_api_hash"
export BOT_TOKEN="your_bot_token"

python3 main.py --to "chat_id_or_username" --message "Hello!" --files "file1.txt" "file2.txt"
```

To reply to an existing message, add `--reply-to` with its message ID:

```bash
python3 main.py --to "chat_id_or_username" --message "More files" --files "file3.txt" --reply-to 123
```

## Docker Usage

```bash
docker build -t telegram-uploader .

docker run \
  -e API_ID="your_api_id" \
  -e API_HASH="your_api_hash" \
  -e BOT_TOKEN="your_bot_token" \
  telegram-uploader \
  --to "chat_id_or_username" --message "Hello!" --files "file1.txt"
```

## Running Tests

Install test dependencies:

```bash
pip install -r requirements.txt pytest pytest-asyncio pytest-dotenv
```

Run unit tests (no network required):

```bash
pytest tests/test_unit.py -v
```

Run integration tests (requires Telegram API credentials):

```bash
# Option 1: environment variables
export API_ID="your_api_id"
export API_HASH="your_api_hash"
export BOT_TOKEN="your_bot_token"
export CHAT_ID="target_chat_id"

# Option 2: .env file
cat > .env <<EOF
API_ID=your_api_id
API_HASH=your_api_hash
BOT_TOKEN=your_bot_token
CHAT_ID=target_chat_id
EOF

pytest tests/test_integration.py -v
```

## License

[MIT](LICENSE)
