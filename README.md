# 📚 Goodreads → StoryGraph Sync

> Copies your Goodreads books, ratings and reviews to StoryGraph, then keeps StoryGraph up to date as you read

## 💻 Get the App

| Your computer | Download |
|---|---|
| Windows 10 or 11 | **[Windows](https://github.com/timbroder/Goodreads2Storygraph/releases/latest/download/Goodreads-to-StoryGraph-Windows.exe)** |
| Mac with an M1 chip or newer | **[Mac (Apple silicon)](https://github.com/timbroder/Goodreads2Storygraph/releases/latest/download/Goodreads-to-StoryGraph-Mac-Apple-Silicon.dmg)** |
| Older Mac with an Intel chip | **[Mac (Intel)](https://github.com/timbroder/Goodreads2Storygraph/releases/latest/download/Goodreads-to-StoryGraph-Mac-Intel.dmg)** |

Your computer will warn you the first time you open it. [Here's how to get past that](README_DESKTOP.md#installing).

1. Click **Add Account** and enter your Goodreads and StoryGraph logins.
2. Click **Sync Now**.
3. Tick **Sync automatically every day** if you'd like it to look after itself.

- **More than one person?** Add an account for each of them, and they all sync together.
- **Two-factor codes, or signing in with Apple?** Sign in through a browser window instead of saving a password.
- **New versions** install with one click, from inside the app.
- **Your passwords** stay in your Mac's Keychain or Windows Credential Manager.

**[Read the full guide to the app](README_DESKTOP.md)**

Prefer to run it on a server? See [Docker Service and Command Line](#-docker-service-and-command-line).

---

[![Tests](https://github.com/timbroder/Goodreads2Storygraph/actions/workflows/tests.yml/badge.svg)](https://github.com/timbroder/Goodreads2Storygraph/actions/workflows/tests.yml)
[![Docker](https://img.shields.io/badge/docker-ready-blue.svg)](https://www.docker.com/)
[![Python](https://img.shields.io/badge/python-3.11+-green.svg)](https://www.python.org/)
[![Playwright](https://img.shields.io/badge/playwright-automated-orange.svg)](https://playwright.dev/)

# 🐳 Docker Service and Command Line

Everything from here on is for people who'd rather run the sync on a server, or work on the code.

## 🎯 What Is This?

A fully automated service that keeps your Goodreads and StoryGraph libraries in sync. Set it up once, and it runs on a schedule (default: daily at 3 AM), intelligently syncing your reading data without manual intervention.

### Why?

Manually exporting from Goodreads and importing to StoryGraph is tedious. This tool automates the entire process:
- Exports your Goodreads library
- Uploads it to StoryGraph
- Skips uploads when nothing has changed
- Runs on your schedule
- Logs everything for troubleshooting

---

## ✨ Features

- ✅ **Fully Automated** - Set-it-and-forget-it scheduling with cron
- ✅ **Multi-Account Support** - Sync multiple Goodreads → StoryGraph account pairs
- ✅ **Smart Sync** - Only uploads when your library changes (hash-based comparison)
- ✅ **Session Persistence** - Reuses login sessions to avoid repeated logins
- ✅ **Docker-Based** - No manual dependency management
- ✅ **Comprehensive Logging** - Per-run logs with timestamps and error screenshots
- ✅ **Dry Run Mode** - Test without affecting your StoryGraph library

---

## 🚀 Quick Start

### 1. Prerequisites

- Docker and Docker Compose
- Goodreads account (with books)
- StoryGraph account
- **Important**: Disable 2FA on both accounts (automation requirement)

### 2. Setup

```bash
# Clone the repository
git clone <repository-url>
cd Goodreads2Storygraph

# Create environment file
cp .env.example .env

# Edit .env with your credentials
nano .env
```

**Minimum required configuration in `.env`:**
```bash
GOODREADS_EMAIL=your-email@example.com
GOODREADS_PASSWORD=your-password
STORYGRAPH_EMAIL=your-email@example.com
STORYGRAPH_PASSWORD=your-password
```

### 3. Start the Service

```bash
# Create data directory
mkdir -p data/{logs/runs,artifacts,state}

# Build and start
docker compose up -d
```

That's it! The service will now run automatically based on your schedule (default: daily at 3 AM).

---

## 👥 Multi-Account Support

**NEW**: You can now sync multiple Goodreads → StoryGraph account pairs! Perfect for:
- Managing your friends' accounts
- Syncing family members' libraries
- Maintaining multiple personal accounts

### Setup Multi-Account Mode

1. **Create the accounts configuration file:**

```bash
# Copy the example
mkdir -p data/config
cp accounts.example.json data/config/accounts.json

# Edit with your accounts
nano data/config/accounts.json
```

2. **Add your accounts:**

```json
{
  "accounts": [
    {
      "name": "my_account",
      "goodreads_email": "me@example.com",
      "goodreads_password": "my-password",
      "storygraph_email": "me@example.com",
      "storygraph_password": "my-password"
    },
    {
      "name": "friend1",
      "goodreads_email": "friend1@example.com",
      "goodreads_password": "friend-password",
      "storygraph_email": "friend1@example.com",
      "storygraph_password": "friend-password"
    }
  ]
}
```

3. **Restart the service:**

```bash
docker compose restart
```

### How Multi-Account Works

- **Independent State**: Each account has its own sync history and state tracking
- **Separate Sessions**: Browser sessions are isolated per account (no login conflicts)
- **Error Isolation**: If one account fails, others continue syncing
- **Organized Artifacts**: Exports and logs are tagged with account names
- **Backwards Compatible**: Single-account `.env` credentials still work if no `accounts.json` exists

### Account Naming

Account names must:
- Be unique
- Contain only alphanumeric characters and underscores
- Examples: `my_account`, `friend1`, `john_doe_2024`

---

## 📖 Usage

### Manual Sync

Run a sync immediately:
```bash
docker exec goodreads2storygraph-sync python -m sync.main
```

### View Logs

```bash
# Real-time container logs
docker logs -f goodreads2storygraph-sync

# Main sync log
tail -f data/logs/sync.log

# Per-run logs
ls data/logs/runs/
```

### Test Without Uploading

```bash
docker exec goodreads2storygraph-sync sh -c "DRY_RUN=true python -m sync.main"
```

### Force Full Sync

```bash
docker exec goodreads2storygraph-sync sh -c "FORCE_FULL_SYNC=true python -m sync.main"
```

---

## ⚙️ Configuration

### Scheduling

Edit `CRON_SCHEDULE` in `.env`:

```bash
# Daily at 3 AM (default)
CRON_SCHEDULE=0 3 * * *

# Every 6 hours
CRON_SCHEDULE=0 */6 * * *

# Twice daily (6 AM and 6 PM)
CRON_SCHEDULE=0 6,18 * * *
```

### Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `CRON_SCHEDULE` | `0 3 * * *` | When to run sync |
| `TZ` | `America/New_York` | Timezone |
| `HEADLESS` | `false` | Hide browser window (Goodreads login has stopped working with this on) |
| `LOG_LEVEL` | `INFO` | Logging verbosity |
| `DRY_RUN` | `false` | Test mode (no upload) |
| `FORCE_FULL_SYNC` | `false` | Sync every book again, even if nothing changed |

See [`.env.example`](.env.example) for all options.

---

## 🔍 How It Works

1. **Export**: Logs into Goodreads and downloads your library CSV
2. **Compare**: Calculates hash and checks if library changed since last sync
3. **Upload**: If changed (or forced), uploads CSV to StoryGraph
4. **Track**: Saves state to avoid redundant uploads
5. **Repeat**: Runs on schedule automatically

### Smart Skip Logic

The service maintains a hash of your last exported CSV. If your Goodreads library hasn't changed, it skips the upload step entirely. This:
- Saves time
- Reduces server load
- Minimizes CAPTCHA risk
- Respects rate limits

---

## 📁 Project Structure

```
Goodreads2Storygraph/
├── sync/                      # Core Python package
│   ├── main.py               # Entry point & orchestration
│   ├── config.py             # Multi-account configuration loader
│   ├── engine.py             # Finds and syncs what changed
│   ├── goodreads.py          # Goodreads export automation
│   ├── storygraph.py         # StoryGraph upload automation
│   ├── state.py              # Hash tracking & persistence
│   ├── transform.py          # CSV validation
│   ├── selectors.py          # Web element selectors
│   ├── logging_setup.py      # Logging configuration
│   └── exceptions.py         # Custom exceptions
├── desktop/                   # Mac and Windows app
├── packaging/                 # Installers for the app
├── docker/                    # Docker infrastructure
│   ├── Dockerfile            # Container image
│   ├── entrypoint.sh         # Startup script
│   └── crontab               # Cron template
├── data/                      # Persistent data (mounted volume)
│   ├── config/               # Multi-account configuration
│   │   └── accounts.json     # Account credentials (if using multi-account)
│   ├── logs/                 # Sync logs
│   ├── artifacts/            # Exported CSVs & screenshots
│   │   ├── goodreads_export_account1_*.csv
│   │   └── goodreads_export_account2_*.csv
│   └── state/                # Session & sync state (per-account)
│       ├── last_sync_state_account1.json
│       ├── last_sync_state_account2.json
│       ├── playwright_storage_goodreads_account1.json
│       └── playwright_storage_storygraph_account1.json
├── docker-compose.yml        # Service orchestration
├── .env.example              # Configuration template
├── accounts.example.json     # Multi-account template
└── README_SYNC.md            # Detailed documentation
```

---

## 🛠️ Troubleshooting

### Login Issues

Delete session files and retry:
```bash
rm data/state/playwright_storage_*.json
docker compose restart
```

### Check Container Status

```bash
# Is it running?
docker ps | grep goodreads2storygraph-sync

# Is cron configured?
docker exec goodreads2storygraph-sync crontab -l

# Recent logs
docker logs --tail 50 goodreads2storygraph-sync
```

### Debug Mode

Run with full logging:
```bash
docker exec goodreads2storygraph-sync sh -c "LOG_LEVEL=DEBUG python -m sync.main"
```

### Error Screenshots

When errors occur, screenshots are automatically saved:
```bash
ls data/artifacts/screenshots/
```

For more troubleshooting, see [README_SYNC.md](README_SYNC.md#troubleshooting).

---

## ⚠️ Known Limitations

1. **No 2FA Support** - Both accounts must have two-factor authentication disabled (the desktop app doesn't need this)
2. **CAPTCHA Risk** - Frequent automation may trigger CAPTCHA challenges
3. **UI Changes** - Website updates may break selectors (requires updates to `sync/selectors.py`)
4. **Terms of Service** - Automation may violate site ToS (use at your own risk)
5. **Read Dates Aren't Copied** - Sending them added a second read to each book, so it's switched off for now
6. **Network Dependency** - Requires stable internet connection

---

## 🔒 Security Notes

- Credentials are stored in `.env` (excluded from git via `.gitignore`)
- Ensure proper file permissions: `chmod 600 .env`
- Browser sessions cached in `/data/state/` (local volume only)
- No data transmitted to third parties
- All automation happens in your local Docker container

---

## 📚 Documentation

- **[README_DESKTOP.md](README_DESKTOP.md)** - The Mac and Windows app
- **[README_SYNC.md](README_SYNC.md)** - Docker and command line setup, configuration, and troubleshooting
- **[.env.example](.env.example)** - All available configuration options
- **[PROJECT_PLAN.md](PROJECT_PLAN.md)** - Implementation details and architecture

---

## 🤝 Contributing

Contributions welcome! Especially valuable:
- Updates to `sync/selectors.py` when websites change
- Bug fixes and error handling improvements
- Documentation enhancements
- Testing on different platforms

Please test thoroughly and include:
1. Description of changes
2. Testing performed
3. Any breaking changes

---

## ❓ FAQ

**Q: Will this create duplicates in StoryGraph?**
A: No. Earlier versions added a second *read* to books that have a read date, so StoryGraph listed those
books more than once. Current versions correct the date of the read that's already there. They only add a
read if Goodreads says you've read the book more times than StoryGraph does.

**Q: How often should I sync?**
A: Once daily (default) is recommended. More frequent syncing increases CAPTCHA risk.

**Q: Can I run this without Docker?**
A: Yes. The [Mac and Windows app](#-get-the-app) is the easy way. For the command line, you'll need to manually install Python, Playwright, and set up scheduling. See [README_SYNC.md](README_SYNC.md#running-without-docker).

**Q: What happens if my library hasn't changed?**
A: The sync detects this via hash comparison and skips the upload, saving time.

**Q: Is this safe?**
A: The tool runs locally in Docker. Your credentials never leave your machine. However, automation may violate site ToS.

For more questions, see [README_SYNC.md](README_SYNC.md#faq).

---

## 📜 License

This project is provided as-is for personal use. Use at your own risk. The authors are not responsible for any violations of terms of service or account issues.

---

## 🙏 Acknowledgments

- Built with [Playwright](https://playwright.dev/) for browser automation
- Inspired by the need for better cross-platform reading tracking
- Thanks to Goodreads and StoryGraph for great reading platforms

---

**Happy Reading!** 📖✨

For detailed documentation, see [README_DESKTOP.md](README_DESKTOP.md) for the app or
[README_SYNC.md](README_SYNC.md) for the Docker service.
