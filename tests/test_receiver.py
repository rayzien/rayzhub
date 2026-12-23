import http.server
import importlib.util
import json
import pathlib
import sqlite3
import tempfile
import threading
import urllib.parse
import urllib.request
import pytest
from playwright.sync_api import sync_playwright

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
RECEIVER_DIR = REPO_ROOT / "receiver"
RECEIVER_MAIN = RECEIVER_DIR / "main.py"


def load_receiver_module():
    spec = importlib.util.spec_from_file_location("rayzhub_receiver_main", str(RECEIVER_MAIN))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MockBlastState:
    def __init__(self):
        self.proxy_calls = 0
        self.proxy_keys_seen = []
        self.dlq_retried = []
        self.refill_calls = []
        self.settings_updates = []
        self.supabase_healthy = False
        self.supabase_status_code = 502
        self.supabase_error = {
            "error": "Supabase gateway connection error",
            "details": "[Errno -2] Name or service not known",
        }
        self.supabase_rows = []
        self.dlq_items = [
            {
                "job_id": "job_9c30053a829f4d47",
                "moved_at": 1798017924.38,
                "reason": 'Max retries (3) exceeded. Last error: Transient Supabase HTTP 502: {"error": "Supabase gateway connection error", "details": "[Errno -2] Name or service not known"}',
                "data": {
                    "id": "job_9c30053a829f4d47",
                    "method": "POST",
                    "path": "/rest/v1/requests",
                    "created_at": 1798017917.31,
                    "status": "dead_letter",
                    "headers": {"Cf-Ipcountry": "IN", "Origin": "https://rayzien.github.io"},
                    "body": json.dumps(
                        {
                            "name": "rtydrthytdh",
                            "email": None,
                            "message": "gdfgdgdgdg",
                            "request_type": "message",
                            "is_anonymous": False,
                        }
                    ),
                },
            }
        ]
        self.completed_jobs = []
        self.queued_jobs = {}
        self.credits = {
            "client-blast-se": {"balance": 997, "lifetime_spent": 3},
            "client-blast-de": {"balance": 1000, "lifetime_spent": 0},
        }
        self.reachable = True


def start_mock_blast(state: MockBlastState):
    class MockBlastHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _send_json(self, code, payload):
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if not state.reachable:
                self.send_error(503, "Blast unreachable")
                return
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            if path == "/health":
                self._send_json(
                    200,
                    {
                        "status": "healthy",
                        "service": "blast",
                        "workers_running": True,
                        "supabase_configured": True,
                        "queue_depth": 0,
                    },
                )
                return

            if path == "/v1/awake":
                supa_status = (
                    {
                        "success": True,
                        "status_code": 200,
                        "url": "https://alive.supabase.co/auth/v1/health",
                    }
                    if state.supabase_healthy
                    else {
                        "success": False,
                        "status_code": 0,
                        "error": "[Errno -2] Name or service not known",
                        "url": "https://wroxiurfsjvfsonrqdyn.supabase.co/auth/v1/health",
                    }
                )
                self._send_json(
                    200,
                    {
                        "enabled": True,
                        "is_running": True,
                        "targets_status": {"supabase": supa_status},
                    },
                )
                return

            if path == "/v1/queue/stats":
                self._send_json(
                    200,
                    {
                        "pending": 0,
                        "processing": 0,
                        "completed": len(state.completed_jobs),
                        "dead_letter": len(state.dlq_items),
                        "failed": 0,
                        "total_jobs": len(state.completed_jobs) + len(state.dlq_items),
                    },
                )
                return

            if path == "/v1/credits/stats":
                self._send_json(
                    200,
                    {
                        "enabled": True,
                        "default_credits": 1000,
                        "credits_per_proxy": 1,
                        "credits_per_queue": 2,
                        "clients": state.credits,
                    },
                )
                return

            if path == "/v1/settings":
                self._send_json(
                    200,
                    {
                        "supabase_url": "https://wroxiurfsjvfsonrqdyn.supabase.co",
                        "supabase_anon_key": "sb_publishable_test",
                        "blast_api_key_1": "blast-secret-key-1",
                        "blast_api_key_2": "blast-dev-key",
                    },
                )
                return

            if path == "/v1/dlq":
                self._send_json(200, {"count": len(state.dlq_items), "items": state.dlq_items})
                return

            if path == "/v1/jobs/completed":
                self._send_json(200, {"count": len(state.completed_jobs), "items": state.completed_jobs})
                return

            if path.startswith("/v1/jobs/"):
                job_id = path.rsplit("/", 1)[-1]
                job = state.queued_jobs.get(job_id)
                if not job:
                    self._send_json(404, {"error": "Job not found"})
                else:
                    self._send_json(200, job)
                return

            if path == "/v1/proxy/rest/v1/requests":
                state.proxy_calls += 1
                state.proxy_keys_seen.append(self.headers.get("X-Blast-Key"))
                if state.supabase_healthy:
                    self._send_json(200, state.supabase_rows)
                else:
                    self._send_json(state.supabase_status_code, state.supabase_error)
                return

            self._send_json(404, {"error": "Not found"})

        def do_POST(self):
            parsed = urllib.parse.urlparse(self.path)
            length = int(self.headers.get("Content-Length", "0") or 0)
            body_raw = self.rfile.read(length).decode("utf-8") if length else ""
            payload = json.loads(body_raw) if body_raw else {}

            if parsed.path.startswith("/v1/dlq/") and parsed.path.endswith("/retry"):
                job_id = parsed.path.split("/")[3]
                state.dlq_retried.append(job_id)
                self._send_json(200, {"status": "requeued", "job_id": job_id})
                return

            if parsed.path == "/v1/credits/refill":
                cid = payload.get("client_id", "client-blast-se")
                amt = int(payload.get("amount", 500))
                entry = state.credits.setdefault(cid, {"balance": 1000, "lifetime_spent": 0})
                entry["balance"] += amt
                state.refill_calls.append((cid, amt))
                self._send_json(
                    200,
                    {"status": "success", "client_id": cid, "amount_added": amt, "new_balance": entry["balance"]},
                )
                return

            if parsed.path == "/v1/settings":
                state.settings_updates.append(payload)
                self._send_json(200, {"status": "success", "settings": payload})
                return

            if parsed.path == "/v1/queue/rest/v1/requests":
                job_id = "job_test_1234"
                job_status = "completed" if state.supabase_healthy else "dead_letter"
                resp_status = 201 if state.supabase_healthy else None
                state.queued_jobs[job_id] = {
                    "id": job_id,
                    "status": job_status,
                    "response_status": resp_status,
                    "error_message": None if state.supabase_healthy else "Supabase unreachable",
                }
                if state.supabase_healthy:
                    state.completed_jobs.append(
                        {
                            "id": job_id,
                            "method": "POST",
                            "path": "/rest/v1/requests",
                            "created_at": 1798018000.0,
                            "status": "completed",
                            "response_status": 201,
                            "body": body_raw,
                        }
                    )
                else:
                    state.dlq_items.append(
                        {
                            "job_id": job_id,
                            "moved_at": 1798018001.0,
                            "reason": "Supabase unreachable",
                            "data": {
                                "id": job_id,
                                "method": "POST",
                                "path": "/rest/v1/requests",
                                "created_at": 1798018000.0,
                                "status": "dead_letter",
                                "body": body_raw,
                            },
                        }
                    )
                self._send_json(202, {"status": "queued", "job_id": job_id})
                return

            self._send_json(404, {"error": "Not found"})

    class ReusableServer(http.server.ThreadingHTTPServer):
        allow_reuse_address = True

    srv = ReusableServer(("127.0.0.1", 0), MockBlastHandler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


@pytest.fixture()
def receiver_env(tmp_path):
    state = MockBlastState()
    blast_srv, blast_url = start_mock_blast(state)
    mod = load_receiver_module()

    orig_blast_url = mod.BLAST_URL
    orig_blast_key = mod.BLAST_KEY
    orig_receiver_key = getattr(mod, "RECEIVER_BLAST_KEY", None)
    orig_archive = getattr(mod, "ARCHIVE_DB_PATH", None)

    mod.BLAST_URL = blast_url
    mod.BLAST_KEY = "blast-secret-key-1"
    mod.RECEIVER_BLAST_KEY = "blast-dev-key"
    mod.ARCHIVE_DB_PATH = str(tmp_path / "receiver_archive.db")
    if hasattr(mod, "init_archive_db"):
        mod.init_archive_db(mod.ARCHIVE_DB_PATH)

    class ReusableReceiverServer(http.server.ThreadingHTTPServer):
        allow_reuse_address = True

    rx_srv = ReusableReceiverServer(("127.0.0.1", 0), mod.ReceiverOutletHandler)
    rx_thread = threading.Thread(target=rx_srv.serve_forever, daemon=True)
    rx_thread.start()
    rx_url = f"http://127.0.0.1:{rx_srv.server_address[1]}"

    try:
        yield {"mod": mod, "state": state, "blast_url": blast_url, "rx_url": rx_url, "tmp_path": tmp_path}
    finally:
        rx_srv.shutdown()
        rx_srv.server_close()
        blast_srv.shutdown()
        blast_srv.server_close()
        mod.BLAST_URL = orig_blast_url
        mod.BLAST_KEY = orig_blast_key
        if orig_receiver_key is not None:
            mod.RECEIVER_BLAST_KEY = orig_receiver_key
        if orig_archive is not None:
            mod.ARCHIVE_DB_PATH = orig_archive


def http_json(url, method="GET", body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=8) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def test_receiver_recovers_dlq_messages_and_avoids_credit_burn_when_supabase_down(receiver_env):
    rx_url = receiver_env["rx_url"]
    state = receiver_env["state"]

    status, payload = http_json(f"{rx_url}/api/received")
    assert status == 200
    assert payload["success"] is True
    assert len(payload["items"]) == 1
    msg = payload["items"][0]
    assert msg["name"] == "rtydrthytdh"
    assert msg["message"] == "gdfgdgdgdg"
    assert msg["delivery_state"] == "dlq_buffered"
    assert msg["job_id"] == "job_9c30053a829f4d47"
    assert payload["diagnostics"]["supabase_healthy"] is False
    assert payload["diagnostics"]["dlq_count"] == 1
    assert state.proxy_calls == 0  # Must NOT waste credits calling /v1/proxy when awake reports Supabase down


def test_receiver_deduplicates_supabase_and_completed_jobs_and_archives_locally(receiver_env):
    rx_url = receiver_env["rx_url"]
    state = receiver_env["state"]
    state.supabase_healthy = True
    state.dlq_items = []
    state.supabase_rows = [
        {
            "id": 42,
            "name": "Alice",
            "email": "alice@example.com",
            "message": "Hello from RayzHub",
            "request_type": "message",
            "is_anonymous": False,
            "status": "delivered",
            "created_at": "2026-12-23T09:30:00Z",
        }
    ]
    state.completed_jobs = [
        {
            "id": "job_dup_alice",
            "method": "POST",
            "path": "/rest/v1/requests",
            "created_at": 1798018200.0,
            "status": "completed",
            "response_status": 201,
            "body": json.dumps(
                {
                    "name": "Alice",
                    "email": "alice@example.com",
                    "message": "Hello from RayzHub",
                    "request_type": "message",
                    "is_anonymous": False,
                }
            ),
        }
    ]

    status, payload = http_json(f"{rx_url}/api/received?force=1")
    assert status == 200
    assert state.proxy_calls == 1
    assert state.proxy_keys_seen == ["blast-dev-key"]
    assert len(payload["items"]) == 1
    assert payload["items"][0]["delivery_state"] == "supabase"

    # Now simulate BLAST completely going offline: local archive must preserve Alice's message!
    state.reachable = False
    status2, payload2 = http_json(f"{rx_url}/api/received")
    assert status2 == 200
    assert payload2["diagnostics"]["from_archive"] is True
    assert any(it["message"] == "Hello from RayzHub" for it in payload2["items"])


def test_receiver_dlq_retry_and_credit_refill_and_transmit_verification(receiver_env):
    rx_url = receiver_env["rx_url"]
    state = receiver_env["state"]

    # Retry DLQ item
    status, res = http_json(f"{rx_url}/api/dlq/retry", method="POST", body={"job_id": "job_9c30053a829f4d47"})
    assert status == 200
    assert "job_9c30053a829f4d47" in state.dlq_retried

    # Refill credits
    status, ref = http_json(f"{rx_url}/api/credits/refill", method="POST", body={"client_id": "client-blast-se", "amount": 500})
    assert status == 200
    assert ref["new_balance"] == 1497

    # Transmit test verifies real job state (not blind success)
    status, tx = http_json(
        f"{rx_url}/api/transmit",
        method="POST",
        body={"name": "Tester", "message": "Pipeline check", "request_type": "message"},
    )
    assert status == 200
    assert tx["job_id"] == "job_test_1234"
    assert tx["job_status"] == "dead_letter"


def test_receiver_ui_renders_dlq_diagnostics_handles_string_ids_and_prevents_xss(receiver_env):
    rx_url = receiver_env["rx_url"]
    state = receiver_env["state"]
    state.dlq_items.append(
        {
            "job_id": "job_xss_test",
            "moved_at": 1798017999.0,
            "reason": "Supabase unreachable",
            "data": {
                "id": "job_xss_test",
                "method": "POST",
                "path": "/rest/v1/requests",
                "created_at": 1798017998.0,
                "status": "dead_letter",
                "body": json.dumps(
                    {
                        "name": "<img src=x onerror=window.__xss=1>",
                        "message": "Check quote ' and <script>window.__xss=2</script>",
                        "request_type": "tip",
                        "amount": "$25",
                        "transaction_id": "tx_'bad'",
                        "photo_path": "javascript:alert(1)",
                        "is_anonymous": False,
                    }
                ),
            },
        }
    )

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1280, "height": 900})
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        page.goto(rx_url, wait_until="domcontentloaded")
        page.wait_for_selector(".msg-card", timeout=8000)

        # Default auto-refresh should NOT be 3000ms (credit burnout trap)
        refresh_val = page.locator("#autoRefreshSelect").input_value()
        assert int(refresh_val) >= 10000

        # Outage diagnostic banner must explain Supabase issue clearly
        banner_text = page.locator("#diagnosticBanner").inner_text()
        assert "Supabase" in banner_text

        # Both DLQ items rendered, XSS did not execute, malicious javascript: link not rendered as clickable img
        assert page.locator(".msg-card").count() == 2
        assert page.evaluate("() => window.__xss || 0") == 0
        assert page.locator("img[src^='javascript:']").count() == 0

        # Clicking Inspect Payload on a string-ID DLQ item must open modal without ReferenceError
        page.locator(".btn-inspect").first.click()
        modal_display = page.locator("#inspectModal").evaluate("el => getComputedStyle(el).display")
        assert modal_display == "flex"
        assert "job_" in page.locator("#rawJsonViewer").inner_text()
        page.locator("#inspectModal .modal-close").click()

        # Switching to Table View must also render cleanly with zero JS errors
        page.locator("#viewModeBtn").click()
        assert page.locator("table.receiver-table tbody tr").count() == 2
        assert page_errors == []

        context.close()
        browser.close()


def test_receiver_supabase_config_probe_and_update(receiver_env):
    rx_url = receiver_env["rx_url"]
    state = receiver_env["state"]

    # Mock a healthy live Supabase server locally
    class MockSupaHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            if self.path == "/auth/v1/health":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"status":"ok"}')
                return
            if self.path.startswith("/rest/v1/requests"):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"[]")
                return
            self.send_response(404)
            self.end_headers()

    supa_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockSupaHandler)
    supa_thread = threading.Thread(target=supa_srv.serve_forever, daemon=True)
    supa_thread.start()
    supa_url = f"http://127.0.0.1:{supa_srv.server_address[1]}"

    try:
        # Invalid URL rejected cleanly
        req_bad = urllib.request.Request(
            f"{rx_url}/api/blast/supabase",
            data=json.dumps({"supabase_url": "not-a-url", "supabase_anon_key": "abc"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req_bad, timeout=5)
        assert exc_info.value.code == 400

        # Valid live Supabase URL probed and pushed to BLAST /v1/settings
        status, res = http_json(
            f"{rx_url}/api/blast/supabase",
            method="POST",
            body={"supabase_url": supa_url, "supabase_anon_key": "sb_publishable_demo"},
        )
        assert status == 200
        assert res["success"] is True
        assert state.settings_updates[-1]["supabase_url"] == supa_url
    finally:
        supa_srv.shutdown()
        supa_srv.server_close()


def test_receive_wrapper_loads_unified_receiver():
    spec = importlib.util.spec_from_file_location("rayzhub_receive_main", str(REPO_ROOT / "receive" / "main.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    loaded = mod._load_receiver_module()
    assert hasattr(loaded, "fetch_from_blast_url")
    assert hasattr(loaded, "ReceiverOutletHandler")
