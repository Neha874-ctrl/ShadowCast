# ShadowCast Cockpit (`desktop-gtk`)

Native Ubuntu / GNOME desktop application for **ShadowCast**, built with **Python**, **GTK4**, **Libadwaita**, **PyGObject**, and **HTTPX**.

It is **not** an Electron app or web wrapper — it renders native GTK4 widgets on Wayland/X11 and shares the exact same configuration file and Bearer Token as the ShadowCast CLI.

---

## Features

- **Shared CLI Config (`~/.config/shadowcast/config.toml`)**
  - Respects `SHADOWCAST_CONFIG_DIR`.
  - Automatically reuses `server_url`, `api_token`, and `default_workspace`.
  - Tokens are masked in the UI and redacted from error messages/logs.
- **Sessions & Control**
  - Live list of all sessions with search and status filtering (`ACTIVE`, `PAUSED`, `INITIALIZED`, `CIRCUIT_BREAKER_TRIPPED`).
  - Adjust mirror percentage (`0–100%`) with a GTK Scale and explicit **Apply %** button.
  - **Apply**, **Pause**, **Delete** (with `Adw.AlertDialog` confirmation), and **Open Grafana ↗** via native `Gtk.UriLauncher`.
- **New Session & Pre-Flight**
  - Runs authoritative backend SSRF, DNS, and HTTP reachability checks (`POST /api/v1/validation/preflight`).
  - Displays reachability, HTTP status, latency (`ms`), and resolved IP for both Primary and Shadow targets.
  - Quick-fill buttons for verified Kubernetes services returned by `GET /api/v1/cluster/services`.
  - Double-click guarded **Create & Apply Session** and **Create Only** actions.
- **Live Telemetry**
  - Primary vs Shadow differential comparison matrix (RPS, 2xx pass rate, P50/P95/P99 latency, Apdex score, Shadow 5xx error rate, Diferencia mismatch rate, circuit breaker status).
  - Real Prometheus timeseries chart rendered via Cairo (no mock data).
  - Session anomaly & circuit breaker event log.
- **Non-Blocking Architecture**
  - All HTTP requests run on worker threads via `AsyncTaskRunner`, with key-based request deduplication, stale-response invalidation, and `GLib.idle_add` marshalling back to the GTK main loop.

---

## Prerequisites (Ubuntu)

Required system bindings:

```bash
sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1
```

On this development machine, GTK 4.22.4, Libadwaita 1.9.1, and PyGObject are already installed.

---

## Installation (Local Project Virtualenv)

Create a virtualenv inheriting system GTK4/Libadwaita bindings (no system packages modified):

```bash
python3 -m venv --system-site-packages desktop-gtk/.venv
desktop-gtk/.venv/bin/pip install -e "desktop-gtk[dev]"
```

---

## Configuration

Authenticate once using the existing ShadowCast CLI (creates `~/.config/shadowcast/config.toml` with mode `0600`):

```bash
shadowcast login --server http://localhost:8000 --token <YOUR_API_TOKEN>
```

---

## Launch Instructions

Run directly from the virtualenv:

```bash
desktop-gtk/.venv/bin/shadowcast-gtk
```

Or via Python module execution:

```bash
desktop-gtk/.venv/bin/python -m shadowcast_gtk
```

*(Ensure the ShadowCast FastAPI backend is running on your configured `server_url`, e.g. `backend/.venv/bin/uvicorn app.main:app --app-dir backend --port 8000`.)*

### Optional: Add to Ubuntu App Launcher

Copy `io.shadowcast.Desktop.desktop` into `~/.local/share/applications/` and point `Exec=` to the absolute path of `desktop-gtk/.venv/bin/shadowcast-gtk`.

---

## Running Tests

```bash
desktop-gtk/.venv/bin/pytest desktop-gtk/tests -v
```

---

## Project Layout

```
desktop-gtk/
├── pyproject.toml
├── README.md
├── io.shadowcast.Desktop.desktop
├── shadowcast_gtk/
│   ├── __init__.py
│   ├── __main__.py
│   ├── app.py              # Adw.Application (io.shadowcast.Desktop)
│   ├── config.py           # Shared TOML loader
│   ├── api_client.py       # Thread-safe HTTPX client matching backend/app/main.py
│   ├── window.py           # Responsive Adw.NavigationSplitView shell & timers
│   ├── pages/
│   │   ├── sessions.py     # Sessions & Control
│   │   ├── new_session.py  # New Session & Pre-Flight
│   │   └── telemetry.py    # Live Telemetry
│   ├── widgets/
│   │   ├── status_badge.py # Semantic status pills
│   │   ├── metric_row.py   # KPI cards & comparison rows
│   │   └── sparkline.py    # Cairo RPS timeseries chart
│   ├── utils/
│   │   ├── async_tasks.py  # Thread pool + GLib.idle_add + stale cancellation
│   │   └── formatting.py   # URL safety, secret redaction, error extraction
│   └── styles/
│       └── style.css       # Matte dark GNOME / Libadwaita theme
└── tests/
    └── test_api_client.py
```

---

## Troubleshooting

- **`ModuleNotFoundError: No module named 'gi'`**
  Make sure your virtualenv was created with `--system-site-packages` and `python3-gi` is installed.
- **`CONFIG ERROR` banner on launch**
  Run `shadowcast login --server <URL> --token <TOKEN>` and click **Reload Config**.
- **`AUTH ERROR (401/403)`**
  Verify `api_token` in `~/.config/shadowcast/config.toml` matches `SHADOWCAST_API_TOKEN` on the backend.
- **`DISCONNECTED` status badge**
  Verify the backend is reachable at `server_url` (`curl <server_url>/healthz`).
- **Telemetry shows `0.00` or no timeseries points**
  Prometheus is either unreachable from the backend or has not scraped upstream traffic for the selected window yet.
- **Grafana button disabled**
  A session only receives `grafana_url` after being activated via **Apply**.
- **Cannot connect to display**
  Ensure `DISPLAY` or `WAYLAND_DISPLAY` is set in your terminal session.
