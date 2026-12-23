#!/usr/bin/env python3
"""RayzHub Dedicated Message Receiving Outlet & Recovery Engine.

Fetches messages from Supabase via BLAST Proxy, recovers buffered/queued
submissions from BLAST DLQ and completed jobs, and archives all received
items locally in SQLite so no transmission is ever lost.
"""

from datetime import datetime, timezone
import hashlib
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

# Base Directories
CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
RAYZHUB_DIR = os.path.dirname(CURRENT_DIR)

_uploads_candidates = [
    os.path.join(CURRENT_DIR, "uploads"),
    os.path.join(RAYZHUB_DIR, "uploads"),
    os.path.join(os.path.dirname(RAYZHUB_DIR), "uploads"),
]
UPLOADS_DIR = next(
    (p for p in _uploads_candidates if os.path.isdir(p)),
    os.path.join(CURRENT_DIR, "uploads"),
)

ARCHIVE_DB_PATH = os.path.join(CURRENT_DIR, "receiver_archive.db")
_archive_lock = threading.RLock()


def load_env():
    """Load configuration from .env file if available."""
    candidates = [
        os.path.join(CURRENT_DIR, ".env"),
        os.path.join(RAYZHUB_DIR, ".env"),
        ".env",
    ]
    for env_path in candidates:
        if os.path.isfile(env_path):
            try:
                with open(env_path, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line and not line.startswith("#") and "=" in line:
                            k, v = line.split("=", 1)
                            k = k.strip()
                            v = v.strip().strip("'\"")
                            if k not in os.environ:
                                os.environ[k] = v
            except Exception as exc:
                sys.stderr.write(f"[-] Error loading {env_path}: {exc}\n")


load_env()

# Configuration
BLAST_URL = (
    os.getenv("BLAST_URL")
    or "https://sas-the-treasure-grape-xr-prototype.onrender.com"
).rstrip("/")
BLAST_KEY = (
    os.getenv("BLAST_KEY") or os.getenv("BLAST_API_KEY") or "blast-secret-key-1"
)
RECEIVER_BLAST_KEY = (
    os.getenv("RECEIVER_BLAST_KEY")
    or os.getenv("BLAST_KEY_2")
    or "blast-dev-key"
)
RECEIVER_PORT = int(os.getenv("RECEIVER_PORT") or "8001")
HOST = "0.0.0.0"

SOURCE_PRIORITY = {
    "supabase": 5,
    "blast_completed": 4,
    "dlq_buffered": 3,
    "local_db": 2,
    "local_archive": 1,
}


def get_blast_headers(custom: dict = None, api_key: str = None) -> dict:
    """Create authentication and telemetry headers for Blast Gateway."""
    headers = {
        "User-Agent": "RayzHub-DedicatedReceiver/3.0",
        "X-Blast-Key": api_key or BLAST_KEY,
        "Accept": "application/json",
    }
    if custom:
        headers.update(custom)
    return headers


def _epoch_to_iso(ts_val) -> str:
    """Convert Unix epoch seconds or ISO string to normalized UTC ISO-8601 string."""
    if ts_val is None or ts_val == "":
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(ts_val, (int, float)):
        return datetime.fromtimestamp(float(ts_val), tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
    raw = str(ts_val).strip()
    try:
        num = float(raw)
        return datetime.fromtimestamp(num, tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
    except ValueError:
        return raw


def _parse_iso_epoch(iso_str: str) -> float:
    """Parse ISO string to epoch seconds for stable sorting."""
    if not iso_str:
        return 0.0
    try:
        s = str(iso_str).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return 0.0


def _compute_fingerprint(item: dict) -> str:
    """Generate stable deduplication fingerprint from message identity fields."""
    parts = [
        str(item.get("name") or "").strip().lower(),
        str(item.get("email") or "").strip().lower(),
        str(item.get("message") or "").strip(),
        str(item.get("request_type") or "message").strip().lower(),
        str(item.get("amount") or "").strip(),
        str(item.get("transaction_id") or "").strip(),
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:24]


def init_archive_db(db_path: str = None):
    """Initialize local durable SQLite archive for received messages."""
    target = db_path or ARCHIVE_DB_PATH
    with _archive_lock:
        os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
        conn = sqlite3.connect(target, timeout=15.0)
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS archived_messages (
                    uid TEXT PRIMARY KEY,
                    fingerprint TEXT NOT NULL,
                    external_id TEXT,
                    job_id TEXT,
                    name TEXT,
                    email TEXT,
                    message TEXT,
                    photo_path TEXT,
                    request_type TEXT,
                    amount TEXT,
                    transaction_id TEXT,
                    is_anonymous INTEGER DEFAULT 0,
                    status TEXT,
                    delivery_state TEXT,
                    source_origin TEXT,
                    error_reason TEXT,
                    client_country TEXT,
                    origin TEXT,
                    created_at TEXT,
                    raw_json TEXT,
                    archived_at REAL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_archive_fp ON archived_messages(fingerprint);"
            )
            conn.commit()
        finally:
            conn.close()


def _normalize_message_record(
    raw: dict,
    delivery_state: str,
    source_origin: str,
    job_id: str = None,
    error_reason: str = None,
    headers: dict = None,
    fallback_ts=None,
) -> dict:
    """Normalize a row from Supabase, BLAST DLQ, BLAST completed jobs, or SQLite."""
    headers = headers or {}
    raw_id = raw.get("id")
    effective_id = raw_id if raw_id is not None else (job_id or f"msg-{int(time.time() * 1000)}")
    created_at = _epoch_to_iso(raw.get("created_at") or fallback_ts)
    is_anon = bool(raw.get("is_anonymous"))
    name = "Anonymous" if is_anon else (raw.get("name") or "Guest")
    req_type = (raw.get("request_type") or "message").strip() or "message"

    record = {
        "id": effective_id,
        "job_id": job_id or raw.get("job_id"),
        "name": name,
        "email": raw.get("email"),
        "message": raw.get("message") or "",
        "photo_path": raw.get("photo_path"),
        "request_type": req_type,
        "amount": raw.get("amount"),
        "transaction_id": raw.get("transaction_id"),
        "is_anonymous": is_anon,
        "status": raw.get("status") or ("buffered" if delivery_state == "dlq_buffered" else "delivered"),
        "delivery_state": delivery_state,
        "source_origin": source_origin,
        "error_reason": error_reason,
        "client_country": headers.get("Cf-Ipcountry") or raw.get("client_country"),
        "origin": headers.get("Origin") or raw.get("origin"),
        "created_at": created_at,
    }
    record["fingerprint"] = raw.get("fingerprint") or _compute_fingerprint(record)
    if delivery_state == "supabase" and raw_id is not None:
        record["uid"] = f"sb:{raw_id}"
    elif job_id:
        record["uid"] = f"job:{job_id}"
    else:
        record["uid"] = f"fp:{record['fingerprint']}:{created_at}"
    return record


def upsert_archive_items(items: list, db_path: str = None):
    """Persist live items into local SQLite archive, upgrading status when synced."""
    if not items:
        return
    target = db_path or ARCHIVE_DB_PATH
    init_archive_db(target)
    now = time.time()
    with _archive_lock:
        conn = sqlite3.connect(target, timeout=15.0)
        try:
            for item in items:
                fp = item.get("fingerprint") or _compute_fingerprint(item)
                uid = item.get("uid") or f"fp:{fp}"
                cur = conn.execute(
                    "SELECT uid, delivery_state FROM archived_messages WHERE fingerprint = ?",
                    (fp,),
                )
                existing = cur.fetchall()
                new_prio = SOURCE_PRIORITY.get(item.get("delivery_state"), 0)
                skip_insert = False
                for ex_uid, ex_state in existing:
                    ex_prio = SOURCE_PRIORITY.get(ex_state, 0)
                    if ex_prio > new_prio:
                        skip_insert = True
                    elif ex_uid != uid and new_prio >= ex_prio:
                        conn.execute("DELETE FROM archived_messages WHERE uid = ?", (ex_uid,))
                if skip_insert:
                    continue

                conn.execute(
                    """
                    INSERT OR REPLACE INTO archived_messages (
                        uid, fingerprint, external_id, job_id, name, email, message,
                        photo_path, request_type, amount, transaction_id, is_anonymous,
                        status, delivery_state, source_origin, error_reason,
                        client_country, origin, created_at, raw_json, archived_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        uid,
                        fp,
                        str(item.get("id") or ""),
                        item.get("job_id"),
                        item.get("name"),
                        item.get("email"),
                        item.get("message"),
                        item.get("photo_path"),
                        item.get("request_type"),
                        item.get("amount"),
                        item.get("transaction_id"),
                        1 if item.get("is_anonymous") else 0,
                        item.get("status"),
                        item.get("delivery_state"),
                        item.get("source_origin"),
                        item.get("error_reason"),
                        item.get("client_country"),
                        item.get("origin"),
                        item.get("created_at"),
                        json.dumps(item, ensure_ascii=False),
                        now,
                    ),
                )
            conn.commit()
        finally:
            conn.close()


def load_archive_items(db_path: str = None) -> list:
    """Load archived messages from local SQLite database."""
    target = db_path or ARCHIVE_DB_PATH
    if not os.path.isfile(target):
        return []
    with _archive_lock:
        conn = sqlite3.connect(target, timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT * FROM archived_messages ORDER BY created_at DESC"
            ).fetchall()
            items = []
            for row in rows:
                ext_id = row["external_id"]
                parsed_id = int(ext_id) if (ext_id and ext_id.isdigit()) else (row["job_id"] or ext_id or row["uid"])
                items.append(
                    {
                        "uid": row["uid"],
                        "fingerprint": row["fingerprint"],
                        "id": parsed_id,
                        "job_id": row["job_id"],
                        "name": row["name"],
                        "email": row["email"],
                        "message": row["message"],
                        "photo_path": row["photo_path"],
                        "request_type": row["request_type"],
                        "amount": row["amount"],
                        "transaction_id": row["transaction_id"],
                        "is_anonymous": bool(row["is_anonymous"]),
                        "status": row["status"],
                        "delivery_state": row["delivery_state"] or "local_archive",
                        "source_origin": row["source_origin"] or "local_archive",
                        "error_reason": row["error_reason"],
                        "client_country": row["client_country"],
                        "origin": row["origin"],
                        "created_at": row["created_at"],
                    }
                )
            return items
        finally:
            conn.close()


def load_local_rayzhub_db(db_path: str = None) -> list:
    """Read optional local rayzhub requests.db if present alongside receiver."""
    candidates = [db_path] if db_path else [
        os.path.join(RAYZHUB_DIR, "requests.db"),
        os.path.join(CURRENT_DIR, "requests.db"),
    ]
    target = next((p for p in candidates if p and os.path.isfile(p)), None)
    if not target:
        return []
    try:
        conn = sqlite3.connect(target, timeout=5.0)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT id, name, email, message, photo_path, request_type, amount, transaction_id, is_anonymous, created_at, status FROM requests ORDER BY id DESC"
        ).fetchall()
        conn.close()
        return [
            _normalize_message_record(
                dict(row),
                delivery_state="local_db",
                source_origin="local_sqlite",
            )
            for row in rows
        ]
    except Exception:
        return []


def _blast_request(
    method: str,
    path: str,
    params: dict = None,
    payload: dict = None,
    api_key: str = None,
    timeout: float = 12.0,
) -> tuple:
    """Execute HTTP call against BLAST_URL and return (status_code, latency_ms, data, error_text)."""
    query = f"?{urllib.parse.urlencode(params)}" if params else ""
    url = f"{BLAST_URL}{path}{query}"
    headers = get_blast_headers(api_key=api_key)
    data_bytes = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data_bytes = json.dumps(payload).encode("utf-8")

    start = time.time()
    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            elapsed = round((time.time() - start) * 1000, 2)
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw) if raw else {}
            except Exception:
                parsed = {"raw": raw}
            return resp.status, elapsed, parsed, None
    except urllib.error.HTTPError as he:
        elapsed = round((time.time() - start) * 1000, 2)
        raw = he.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw else {}
        except Exception:
            parsed = {"raw": raw}
        return he.code, elapsed, parsed, f"HTTP {he.code}: {raw[:300]}"
    except Exception as exc:
        elapsed = round((time.time() - start) * 1000, 2)
        return 0, elapsed, None, str(exc)


def _extract_job_message(job_entry: dict, is_dlq: bool) -> dict:
    """Convert a BLAST /v1/dlq or /v1/jobs/completed entry into a normalized message record."""
    data = job_entry.get("data") if is_dlq else job_entry
    if not isinstance(data, dict):
        return None
    path = (data.get("path") or "").rstrip("/")
    method = (data.get("method") or "").upper()
    if method != "POST" or not path.endswith("/rest/v1/requests"):
        return None

    body_raw = data.get("body")
    if not body_raw:
        return None
    try:
        body = json.loads(body_raw) if isinstance(body_raw, str) else body_raw
    except Exception:
        return None
    if not isinstance(body, dict) or not (body.get("message") or body.get("name")):
        return None

    job_id = job_entry.get("job_id") if is_dlq else data.get("id")
    headers = data.get("headers") if isinstance(data.get("headers"), dict) else {}
    reason = job_entry.get("reason") if is_dlq else (data.get("error_message") or None)
    resp_status = data.get("response_status")

    if is_dlq:
        delivery_state = "dlq_buffered"
        source_origin = "blast_dlq"
    elif resp_status and not (200 <= int(resp_status) < 300):
        delivery_state = "dlq_buffered"
        source_origin = "blast_completed_err"
        reason = reason or f"Supabase returned HTTP {resp_status}"
    else:
        delivery_state = "blast_completed"
        source_origin = "blast_completed"

    return _normalize_message_record(
        body,
        delivery_state=delivery_state,
        source_origin=source_origin,
        job_id=job_id,
        error_reason=reason,
        headers=headers,
        fallback_ts=data.get("created_at"),
    )


def _merge_and_deduplicate(records: list) -> list:
    """Merge records across sources, preferring Supabase synced > BLAST > local archive."""
    by_fp = {}
    for rec in records:
        fp = rec.get("fingerprint") or _compute_fingerprint(rec)
        rec["fingerprint"] = fp
        existing = by_fp.get(fp)
        if not existing:
            by_fp[fp] = rec
            continue
        cur_prio = SOURCE_PRIORITY.get(existing.get("delivery_state"), 0)
        new_prio = SOURCE_PRIORITY.get(rec.get("delivery_state"), 0)
        if new_prio > cur_prio:
            # Preserve client_country/job_id metadata from queue record if Supabase row lacks it
            if not rec.get("job_id") and existing.get("job_id"):
                rec["job_id"] = existing["job_id"]
            if not rec.get("client_country") and existing.get("client_country"):
                rec["client_country"] = existing["client_country"]
            by_fp[fp] = rec
        else:
            if not existing.get("job_id") and rec.get("job_id"):
                existing["job_id"] = rec["job_id"]
            if not existing.get("client_country") and rec.get("client_country"):
                existing["client_country"] = rec["client_country"]
    return list(by_fp.values())


def check_blast_status(include_pathway: bool = False) -> dict:
    """Probe BLAST health, Supabase connectivity, queue counts, and credit balances."""
    h_code, latency_ms, h_data, h_err = _blast_request("GET", "/health", timeout=8.0)
    if h_code != 200:
        return {
            "healthy": False,
            "status": "unreachable",
            "blast_url": BLAST_URL,
            "latency_ms": latency_ms,
            "error": h_err or "BLAST unreachable",
            "supabase_healthy": False,
            "supabase_error": "BLAST Gateway is unreachable",
        }

    _, _, awake_data, _ = _blast_request("GET", "/v1/awake", timeout=6.0)
    _, _, stats_data, _ = _blast_request("GET", "/v1/queue/stats", timeout=6.0)
    _, _, credits_data, _ = _blast_request("GET", "/v1/credits/stats", timeout=6.0)

    supa_target = ((awake_data or {}).get("targets_status") or {}).get("supabase") or {}
    supa_healthy = bool(supa_target.get("success"))
    supa_error = supa_target.get("error")
    supa_url = supa_target.get("url", "")
    if supa_url.endswith("/auth/v1/health"):
        supa_url = supa_url[: -len("/auth/v1/health")]

    if include_pathway:
        p_code, _, p_data, p_err = _blast_request("GET", "/v1/test/pathway", timeout=8.0)
        if p_code == 200 and isinstance(p_data, dict):
            s_status = p_data.get("supabase_status")
            if s_status and 200 <= int(s_status) < 300:
                supa_healthy = True
                supa_error = None
            elif s_status:
                supa_healthy = False
                resp_obj = p_data.get("supabase_response")
                if isinstance(resp_obj, dict):
                    supa_error = resp_obj.get("details") or resp_obj.get("message") or resp_obj.get("error") or f"HTTP {s_status}"
                else:
                    supa_error = f"HTTP {s_status}"
        elif p_err:
            supa_error = supa_error or p_err

    dlq_count = int((stats_data or {}).get("dead_letter") or 0)
    pending_count = int((stats_data or {}).get("pending") or 0)
    completed_count = int((stats_data or {}).get("completed") or 0)

    clients = (credits_data or {}).get("clients") or {}
    site_key_prefix = f"client-{BLAST_KEY[:8]}"
    rx_key_prefix = f"client-{RECEIVER_BLAST_KEY[:8]}"
    site_balance = (clients.get(site_key_prefix) or {}).get("balance")
    rx_balance = (clients.get(rx_key_prefix) or {}).get("balance")

    if supa_healthy:
        summary = "Full pipeline online (RayzHub -> BLAST -> Supabase -> Receiver)."
    elif supa_error:
        summary = f"BLAST is online, but Supabase failed ({supa_error}). Incoming messages are safely buffered in BLAST DLQ / Local Archive."
    else:
        summary = "BLAST is online; Supabase status unconfirmed. Checking BLAST queue recovery & local archive."

    return {
        "healthy": True,
        "status": "online",
        "blast_url": BLAST_URL,
        "latency_ms": latency_ms,
        "gateway_info": h_data,
        "supabase_healthy": supa_healthy,
        "supabase_url": supa_url,
        "supabase_error": supa_error,
        "dlq_count": dlq_count,
        "pending_count": pending_count,
        "completed_count": completed_count,
        "credits": {
            "enabled": bool((credits_data or {}).get("enabled")),
            "site_client": site_key_prefix,
            "site_balance": site_balance,
            "receiver_client": rx_key_prefix,
            "receiver_balance": rx_balance,
        },
        "diagnosis_summary": summary,
    }


def fetch_from_blast_url(
    order: str = "created_at.desc",
    limit: int = 500,
    request_type: str = None,
    force_proxy: bool = False,
) -> dict:
    """Fetch messages across Supabase (via BLAST proxy), BLAST DLQ/completed jobs, and local archive."""
    diag = check_blast_status(include_pathway=False)
    blast_online = bool(diag.get("healthy"))
    latency_ms = diag.get("latency_ms", 0)
    supa_healthy = bool(diag.get("supabase_healthy"))
    supa_error = diag.get("supabase_error")

    live_records = []
    dlq_records = []
    completed_records = []
    proxy_records = []

    if blast_online:
        # 1. Free (0-credit) BLAST DLQ & Completed Queue inspection
        d_code, _, d_data, _ = _blast_request("GET", "/v1/dlq", params={"limit": "200"}, timeout=10.0)
        if d_code == 200 and isinstance(d_data, dict):
            for entry in d_data.get("items") or []:
                rec = _extract_job_message(entry, is_dlq=True)
                if rec:
                    dlq_records.append(rec)

        c_code, _, c_data, _ = _blast_request("GET", "/v1/jobs/completed", params={"limit": "200"}, timeout=10.0)
        if c_code == 200 and isinstance(c_data, dict):
            for entry in c_data.get("items") or []:
                rec = _extract_job_message(entry, is_dlq=False)
                if rec:
                    completed_records.append(rec)

        # 2. Only hit /v1/proxy/rest/v1/requests when Supabase is healthy or force_proxy=True
        #    so polling never burns BLAST credits on doomed 502s.
        if force_proxy or supa_healthy:
            params = {"select": "*", "order": order or "created_at.desc"}
            if limit and limit > 0:
                params["limit"] = str(limit)

            p_code, p_lat, p_data, p_err = _blast_request(
                "GET",
                "/v1/proxy/rest/v1/requests",
                params=params,
                api_key=RECEIVER_BLAST_KEY,
                timeout=12.0,
            )
            if p_code in (401, 403) and RECEIVER_BLAST_KEY != BLAST_KEY:
                p_code, p_lat, p_data, p_err = _blast_request(
                    "GET",
                    "/v1/proxy/rest/v1/requests",
                    params=params,
                    api_key=BLAST_KEY,
                    timeout=12.0,
                )
            if p_lat:
                latency_ms = p_lat

            if p_code == 200 and isinstance(p_data, list):
                supa_healthy = True
                supa_error = None
                for row in p_data:
                    if isinstance(row, dict):
                        proxy_records.append(
                            _normalize_message_record(
                                row,
                                delivery_state="supabase",
                                source_origin="supabase_proxy",
                            )
                        )
            else:
                supa_healthy = False
                if isinstance(p_data, dict):
                    supa_error = p_data.get("details") or p_data.get("message") or p_data.get("error") or p_err
                else:
                    supa_error = p_err or f"HTTP {p_code}"

        live_records = proxy_records + completed_records + dlq_records
        if live_records:
            upsert_archive_items(live_records)

    # 3. Merge live items + optional local rayzhub/requests.db + local archive
    local_db_records = load_local_rayzhub_db()
    archive_records = load_archive_items()
    merged = _merge_and_deduplicate(live_records + local_db_records + archive_records)

    if request_type and request_type != "all":
        merged = [
            it for it in merged
            if request_type.lower() in (it.get("request_type") or "message").lower()
        ]

    reverse_order = not (order or "").lower().endswith(".asc")
    merged.sort(key=lambda x: _parse_iso_epoch(x.get("created_at")), reverse=reverse_order)
    if limit and limit > 0:
        merged = merged[:limit]

    from_archive = (not blast_online) and len(merged) > 0
    if not blast_online:
        summary = (
            f"BLAST unreachable ({diag.get('error')}). Showing {len(merged)} locally archived message(s)."
            if merged
            else f"BLAST unreachable ({diag.get('error')}) and local archive is empty."
        )
    elif not supa_healthy:
        summary = (
            f"Supabase offline ({supa_error or 'unavailable'}). "
            f"Showing {len(merged)} recovered message(s) from BLAST DLQ / Queue / Local Archive."
        )
    else:
        summary = f"Connected to Supabase via BLAST Proxy ({len(merged)} messages)."

    return {
        "success": True,
        "source": "local_archive" if from_archive else ("supabase+blast" if supa_healthy else "blast_recovery"),
        "blast_url": BLAST_URL,
        "latency_ms": latency_ms,
        "count": len(merged),
        "items": merged,
        "synced_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "diagnostics": {
            "blast_online": blast_online,
            "blast_error": diag.get("error"),
            "supabase_healthy": supa_healthy,
            "supabase_url": diag.get("supabase_url"),
            "supabase_error": supa_error,
            "dlq_count": len(dlq_records) if blast_online else diag.get("dlq_count", 0),
            "completed_jobs_count": len(completed_records),
            "archived_count": len(archive_records),
            "from_archive": from_archive,
            "credits": diag.get("credits"),
            "diagnosis_summary": summary,
        },
    }


def transmit_test_via_blast(payload: dict) -> dict:
    """Send a test message through BLAST Queue and poll /v1/jobs/<job_id> for actual status."""
    idem = f"rx-test-{int(time.time() * 1000)}"
    code, _, data, err = _blast_request(
        "POST",
        "/v1/queue/rest/v1/requests",
        payload=payload,
        api_key=BLAST_KEY,
        timeout=10.0,
    )
    if code not in (200, 201, 202) or not isinstance(data, dict):
        return {
            "success": False,
            "error": (data.get("error") if isinstance(data, dict) else None) or err or f"HTTP {code}",
            "details": data.get("details") if isinstance(data, dict) else err,
        }

    job_id = data.get("job_id")
    job_status = data.get("status", "queued")
    response_status = None
    error_message = None

    if job_id:
        for _ in range(8):
            time.sleep(0.5)
            j_code, _, j_data, _ = _blast_request("GET", f"/v1/jobs/{job_id}", api_key=BLAST_KEY, timeout=6.0)
            if j_code == 200 and isinstance(j_data, dict):
                job_status = j_data.get("status", job_status)
                response_status = j_data.get("response_status")
                error_message = j_data.get("error_message")
                if job_status in ("completed", "dead_letter", "failed"):
                    break

    # Persist into local archive immediately so UI displays it cleanly
    state_label = (
        "blast_completed"
        if (job_status == "completed" and (response_status is None or 200 <= int(response_status) < 300))
        else "dlq_buffered"
    )
    rec = _normalize_message_record(
        payload,
        delivery_state=state_label,
        source_origin="receiver_test_transmit",
        job_id=job_id,
        error_reason=error_message,
    )
    upsert_archive_items([rec])

    return {
        "success": True,
        "status": data.get("status", "queued"),
        "job_id": job_id,
        "job_status": job_status,
        "response_status": response_status,
        "error_message": error_message,
        "idempotency_key": idem,
    }


def retry_dlq_jobs(job_id: str = None, retry_all: bool = False) -> dict:
    """Replay one or all /rest/v1/requests DLQ jobs on BLAST."""
    targets = []
    if retry_all:
        d_code, _, d_data, d_err = _blast_request("GET", "/v1/dlq", params={"limit": "200"})
        if d_code != 200 or not isinstance(d_data, dict):
            return {"success": False, "error": d_err or f"HTTP {d_code}"}
        for entry in d_data.get("items") or []:
            if _extract_job_message(entry, is_dlq=True):
                jid = entry.get("job_id")
                if jid:
                    targets.append(jid)
    elif job_id:
        targets = [job_id]
    else:
        return {"success": False, "error": "Provide job_id or retry_all=true"}

    retried = []
    failed = []
    for jid in targets:
        code, _, data, err = _blast_request("POST", f"/v1/dlq/{urllib.parse.quote(jid)}/retry")
        if code == 200:
            retried.append({"job_id": jid, "result": data})
        else:
            failed.append({"job_id": jid, "error": err or f"HTTP {code}"})

    return {"success": len(failed) == 0, "retried": retried, "failed": failed}


def refill_blast_credits(client_id: str = None, amount: int = 1000) -> dict:
    """Refill BLAST credit balance for the configured key client."""
    target_cid = client_id or f"client-{BLAST_KEY[:8]}"
    code, _, data, err = _blast_request(
        "POST",
        "/v1/credits/refill",
        payload={"client_id": target_cid, "amount": int(amount)},
    )
    if code == 200 and isinstance(data, dict):
        return data
    return {"success": False, "error": err or f"HTTP {code}"}


def _probe_direct_supabase(supabase_url: str, anon_key: str) -> dict:
    """Verify DNS, GoTrue health, and public.requests schema on target Supabase URL."""
    base = supabase_url.strip().rstrip("/")
    if not base.startswith(("https://", "http://")):
        return {"ok": False, "error": "Supabase URL must start with https:// or http://"}

    key = (anon_key or "").strip()
    if key and not key.startswith(("sb_", "eyJ")):
        full_key = f"sb_publishable_{key}"
    else:
        full_key = key

    try:
        req = urllib.request.Request(
            f"{base}/auth/v1/health",
            headers={"apikey": full_key} if full_key else {},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            auth_status = resp.status
    except urllib.error.HTTPError as he:
        auth_status = he.code
    except Exception as exc:
        return {"ok": False, "stage": "dns_or_connect", "error": str(exc)}

    if not full_key:
        return {"ok": False, "stage": "auth", "error": "Supabase Anon/Publishable key is required"}

    req2 = urllib.request.Request(
        f"{base}/rest/v1/requests?select=id&limit=1",
        headers={"apikey": full_key, "Authorization": f"Bearer {full_key}"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req2, timeout=8.0) as resp:
            return {"ok": True, "auth_status": auth_status, "requests_table_status": resp.status}
    except urllib.error.HTTPError as he:
        body = he.read().decode("utf-8", errors="ignore")
        return {
            "ok": False,
            "stage": "requests_table",
            "auth_status": auth_status,
            "requests_table_status": he.code,
            "error": f"HTTP {he.code}: {body[:250]} (Run master_supabase.sql in Supabase SQL Editor if PGRST205)",
        }
    except Exception as exc:
        return {"ok": False, "stage": "requests_table", "error": str(exc)}


def update_blast_supabase(supabase_url: str, supabase_anon_key: str, supabase_service_role_key: str = "") -> dict:
    """Probe target Supabase instance and update BLAST gateway /v1/settings."""
    probe = _probe_direct_supabase(supabase_url, supabase_anon_key)
    if not probe.get("ok"):
        return {"success": False, "probe": probe, "error": probe.get("error")}

    cur_code, _, cur_settings, _ = _blast_request("GET", "/v1/settings")
    if cur_code != 200 or not isinstance(cur_settings, dict):
        cur_settings = {}

    payload = {
        "supabase_url": supabase_url.strip().rstrip("/"),
        "supabase_anon_key": supabase_anon_key.strip(),
        "supabase_service_role_key": (supabase_service_role_key or "").strip(),
        "blast_api_key_1": cur_settings.get("blast_api_key_1") or BLAST_KEY,
        "blast_api_key_2": cur_settings.get("blast_api_key_2") or RECEIVER_BLAST_KEY,
        "blast_cluster_secrets": cur_settings.get("blast_cluster_secrets") or ["blast-cluster-mesh-secret-key"],
    }
    s_code, _, s_data, s_err = _blast_request("POST", "/v1/settings", payload=payload)
    if s_code == 200:
        return {"success": True, "probe": probe, "blast_response": s_data}
    return {"success": False, "probe": probe, "error": s_err or f"HTTP {s_code}"}


class ReceiverOutletHandler(SimpleHTTPRequestHandler):
    """HTTP Request Handler for RayzHub Dedicated Message Outlet."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=CURRENT_DIR, **kwargs)

    def do_OPTIONS(self):
        self.send_response(200)
        self._send_cors_headers()
        self.end_headers()

    def _send_cors_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Blast-Key")

    def _send_json(self, code: int, obj: dict, no_cache: bool = True):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if no_cache:
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self._send_cors_headers()
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict:
        content_length = int(self.headers.get("Content-Length", 0) or 0)
        body = self.rfile.read(content_length).decode("utf-8") if content_length > 0 else ""
        return json.loads(body) if body else {}

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)

        if parsed.path in ("/", "/receiver", "/receiver.html", "/index.html"):
            for candidate in ("receiver.html", "index.html"):
                page_path = os.path.join(CURRENT_DIR, candidate)
                if os.path.exists(page_path):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache, must-revalidate")
                    self._send_cors_headers()
                    self.end_headers()
                    with open(page_path, "rb") as f:
                        self.wfile.write(f.read())
                    return
            self.send_error(404, "receiver.html not found")
            return

        if parsed.path == "/api/received":
            order = query.get("order", ["created_at.desc"])[0]
            limit = int(query.get("limit", [500])[0])
            req_type = query.get("type", ["all"])[0]
            force_proxy = query.get("force", ["0"])[0] in ("1", "true", "yes")
            result = fetch_from_blast_url(
                order=order,
                limit=limit,
                request_type=req_type,
                force_proxy=force_proxy,
            )
            self._send_json(200, result)
            return

        if parsed.path == "/api/status":
            include_pathway = query.get("probe", ["0"])[0] in ("1", "true", "yes")
            status = check_blast_status(include_pathway=include_pathway)
            self._send_json(200 if status.get("healthy") else 503, status)
            return

        if parsed.path == "/api/stats":
            result = fetch_from_blast_url(limit=1000)
            items = result.get("items", [])
            types_breakdown = {}
            tips_count = 0
            anonymous_count = 0
            latest_time = None
            for it in items:
                t = it.get("request_type") or "message"
                types_breakdown[t] = types_breakdown.get(t, 0) + 1
                if it.get("amount") or "tip" in t.lower():
                    tips_count += 1
                if it.get("is_anonymous") or it.get("name") == "Anonymous":
                    anonymous_count += 1
                if not latest_time and it.get("created_at"):
                    latest_time = it.get("created_at")

            self._send_json(
                200,
                {
                    "total_received": len(items),
                    "types_breakdown": types_breakdown,
                    "tips_count": tips_count,
                    "anonymous_count": anonymous_count,
                    "latest_activity": latest_time,
                    "blast_url": BLAST_URL,
                    "blast_latency_ms": result.get("latency_ms"),
                    "diagnostics": result.get("diagnostics"),
                },
            )
            return

        if parsed.path.startswith("/uploads/"):
            rel_name = urllib.parse.unquote(parsed.path[len("/uploads/") :]).lstrip("/\\")
            uploads_real = os.path.realpath(UPLOADS_DIR)
            file_path = os.path.realpath(os.path.join(uploads_real, rel_name))
            if not (file_path == uploads_real or file_path.startswith(uploads_real + os.sep)):
                self.send_error(403, "Forbidden")
                return
            if os.path.isfile(file_path):
                ext = os.path.splitext(file_path)[1].lower()
                content_type = {
                    ".jpg": "image/jpeg",
                    ".jpeg": "image/jpeg",
                    ".png": "image/png",
                    ".webp": "image/webp",
                    ".gif": "image/gif",
                }.get(ext, "application/octet-stream")
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Cache-Control", "public, max-age=86400")
                self._send_cors_headers()
                self.end_headers()
                with open(file_path, "rb") as f:
                    self.wfile.write(f.read())
                return
            self.send_error(404, "Uploaded asset not found")
            return

        return super().do_GET()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        try:
            payload = self._read_json_body()
        except Exception as exc:
            self._send_json(400, {"error": str(exc)})
            return

        if parsed.path == "/api/transmit":
            res = transmit_test_via_blast(payload)
            self._send_json(200 if res.get("success") else 502, res)
            return

        if parsed.path == "/api/dlq/retry":
            res = retry_dlq_jobs(
                job_id=payload.get("job_id"),
                retry_all=bool(payload.get("retry_all")),
            )
            self._send_json(200 if res.get("success") else 400, res)
            return

        if parsed.path == "/api/credits/refill":
            res = refill_blast_credits(
                client_id=payload.get("client_id"),
                amount=int(payload.get("amount", 1000)),
            )
            self._send_json(200 if "new_balance" in res else 502, res)
            return

        if parsed.path == "/api/blast/supabase":
            res = update_blast_supabase(
                supabase_url=payload.get("supabase_url", ""),
                supabase_anon_key=payload.get("supabase_anon_key", ""),
                supabase_service_role_key=payload.get("supabase_service_role_key", ""),
            )
            self._send_json(200 if res.get("success") else 400, res)
            return

        self.send_error(404, "Endpoint not found")

    def log_message(self, format, *args):
        sys.stderr.write(f"[{time.strftime('%H:%M:%S')}] ReceiverOutlet: {format % args}\n")


def is_port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def open_browser(url: str):
    """Open the webpage in the default browser using 127.0.0.1 (no localhost)."""
    try:
        webbrowser.open(url)
    except Exception:
        pass
    if shutil.which("xdg-open"):
        try:
            subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass


def main():
    init_archive_db(ARCHIVE_DB_PATH)
    port = RECEIVER_PORT
    url = f"http://127.0.0.1:{port}"

    if is_port_in_use(port):
        print(f"[!] Port {port} is already bound by an active instance.")
        print(f"[*] Opening Receiver Outlet at {url} (no localhost)...")
        open_browser(url)
        print(f"[+] Webpage opened: {url}")
        sys.exit(0)

    def _open_when_ready():
        time.sleep(1.0)
        open_browser(url)

    threading.Thread(target=_open_when_ready, daemon=True).start()

    print("==================================================================")
    print(" RAYZHUB DEDICATED MESSAGE RECEIVING OUTLET (v3.0)")
    print(" BLAST Proxy + DLQ Recovery + Local SQLite Archive")
    print("==================================================================")
    print(f"[*] Serving on:           {url}")
    print(f"[*] BLAST URL:            {BLAST_URL}")
    print(f"[*] Local Archive DB:     {ARCHIVE_DB_PATH}")
    print("==================================================================")

    probe = check_blast_status()
    if probe.get("healthy"):
        print(f"[+] BLAST Gateway Online! Latency: {probe.get('latency_ms')}ms")
        print(f"[*] Diagnosis: {probe.get('diagnosis_summary')}")
    else:
        print(f"[!] Warning: BLAST Gateway error: {probe.get('error')}")
    print("==================================================================")

    server = ThreadingHTTPServer((HOST, port), ReceiverOutletHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[*] Stopping Receiver Outlet server.")
        server.server_close()


if __name__ == "__main__":
    main()
