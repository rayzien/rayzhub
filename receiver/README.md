# RayzHub Dedicated Message Receiving Outlet

A real-time control center and recovery inbox for viewing all incoming messages, crypto tips, feature requests, and feedback sent from RayzHub (`https://rayzien.github.io/rayzhub/`).

## Features

1. **Multi-Source Message Recovery**: Aggregates messages from Supabase (via BLAST Proxy `/v1/proxy/rest/v1/requests`), BLAST Dead Letter Queue (`/v1/dlq`), BLAST Completed Jobs (`/v1/jobs/completed`), and an automatic local SQLite archive (`receiver_archive.db`) so messages are never lost even when Supabase is paused or offline.
2. **Credit-Safe Polling**: Uses `RECEIVER_BLAST_KEY` (`blast-dev-key`) separately from the website key (`blast-secret-key-1`) and skips doomed `/v1/proxy` polls when BLAST's `/v1/awake` reports Supabase is offline.
3. **1-Click Diagnostics & Repair**: Displays live BLAST + Supabase health, remaining credits, and DLQ counts, with built-in buttons to configure/test a Supabase project, replay DLQ jobs into Supabase, and refill credits.
4. **Alerts & Exports**: Audio chime, browser desktop alerts, search/sort/filter, card & table views, proof lightbox, raw payload inspector, and JSON/CSV export.

## Quick Launch (Windows)

Double-click `run_receiver.bat` or run:

```powershell
python receiver/main.py
```

## Quick Launch (Linux / macOS)

```bash
cd receiver
./run_receiver.sh
```

Open your browser at `http://127.0.0.1:8001`.
