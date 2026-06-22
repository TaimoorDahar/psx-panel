# PSX Panel

Real-time Pakistan Stock Exchange dashboard — market overview, technical analysis, fundamental data, breakout & accumulation scanners, and AI analytics via MCP tools.

## Features

- Live market prices polled every 30s during market hours (09:15–15:30 PKT)
- KSE-100 index intraday chart
- Stock detail pages with RSI, MACD, SMA, Bollinger Bands
- Screener with filters (sector, volume, price change)
- Watchlist
- Fundamentals & announcement scraper with PDF text extraction
- MCP server exposing 20+ tools for AI assistants (Claude Code)

---

## Prerequisites

- Python 3.10 or higher
- pip
- Linux / macOS (Windows: use WSL)

---

## Setup

### 1. Clone the repository

```bash
git clone https://github.com/<your-username>/psx-panel.git
cd psx-panel
```

### 2. Install dependencies

```bash
pip install -r requirements.txt
```

Or inside a virtual environment:

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### 3. Create the environment file

```bash
cp .env.example .env
```

Edit `.env` and set a secret token for the MCP server:

```
PSX_MCP_TOKEN=your_random_secret_here
```

Generate a token with:

```bash
python3 -c "import secrets; print(secrets.token_hex(32))"
```

### 4. Run the dashboard

```bash
bash start.sh
```

The dashboard opens at **http://localhost:9000**.

Or run directly:

```bash
cd dashboard
python3 -m uvicorn main:app --host 0.0.0.0 --port 9000
```

The SQLite database (`psx.db`) is created automatically on first run. Market data starts populating once the collector thread starts.

---

## MCP Server (Claude Code integration)

The MCP server exposes PSX data as tools for AI assistants.

### Start the MCP server

```bash
python3 psx_mcp.py
```

### Register with Claude Code

Add to your `~/.claude.json` under `mcpServers`:

```json
{
  "mcpServers": {
    "psx-panel": {
      "command": "python3",
      "args": ["/path/to/psx-panel/psx_mcp.py"]
    }
  }
}
```

Replace `/path/to/psx-panel` with your actual project directory.

---

## Systemd Service (auto-start on login)

Copy and edit the service file:

```bash
mkdir -p ~/.config/systemd/user
cp psx-dashboard.service ~/.config/systemd/user/
```

Edit `~/.config/systemd/user/psx-dashboard.service` and update these two lines to match your setup:

```ini
WorkingDirectory=/home/<your-username>/path/to/psx-panel/dashboard
ExecStart=/usr/bin/python3 -m uvicorn main:app --host 0.0.0.0 --port 9000
```

Then enable and start it:

```bash
systemctl --user daemon-reload
systemctl --user enable psx-dashboard
systemctl --user start psx-dashboard
```

Check status:

```bash
systemctl --user status psx-dashboard
journalctl --user -u psx-dashboard -f
```

---

## Project Structure

```
psx-panel/
├── database.py          # SQLite schema and query helpers
├── collector.py         # Background data collector (polls PSX every 30s)
├── indicators.py        # RSI, MACD, SMA, Bollinger Bands
├── scraper.py           # Fundamentals and announcement scraper
├── psx_mcp.py           # MCP server (AI tools)
├── dashboard/
│   ├── main.py          # FastAPI app
│   └── static/          # HTML, JS, CSS frontend
├── requirements.txt
├── start.sh             # Quick-start script
└── psx-dashboard.service  # Systemd unit file
```

---

## Environment Variables

| Variable | Description |
|---|---|
| `PSX_MCP_TOKEN` | Secret token for MCP server authentication |

Create a `.env.example` file (committed) so others know what variables are needed — never commit `.env` itself.
