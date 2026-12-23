import base64
import json
import pathlib
import pytest
from playwright.sync_api import sync_playwright

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
HTML_PAGES = ["index.html", "ref.html"]
BLAST_QUEUE_PREFIX = "https://sas-the-treasure-grape-xr-prototype.onrender.com/v1/queue/rest/v1/requests"
BLAST_JOBS_PREFIX = "https://sas-the-treasure-grape-xr-prototype.onrender.com/v1/jobs/"


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        try:
            yield b
        finally:
            b.close()


def open_gh_pages_mock(browser, page_name, queue_handler, job_handler=None):
    context = browser.new_context(viewport={"width": 1280, "height": 900})
    page = context.new_page()
    html_text = (REPO_ROOT / page_name).read_text(encoding="utf-8")
    api_404_hits = []
    page_errors = []
    page.on("pageerror", lambda e: page_errors.append(str(e)))

    def handle_route(route):
        url = route.request.url
        if url == f"https://rayzien.github.io/rayzhub/{page_name}" or url == "https://rayzien.github.io/rayzhub/":
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html_text)
            return
        if url.startswith("https://rayzien.github.io/api/"):
            api_404_hits.append(url)
            route.fulfill(status=404, content_type="application/json", body='{"detail":"Not Found"}')
            return
        if url.startswith("https://rayzien.github.io/rayzhub/"):
            rel = url.replace("https://rayzien.github.io/rayzhub/", "")
            local_file = REPO_ROOT / rel
            if rel in ("yt.json", "yt/info.json"):
                route.fulfill(status=200, content_type="application/json", body='{"enabled": false}')
                return
            if rel == "background/images.json":
                route.fulfill(status=200, content_type="application/json", body="[]")
                return
            if rel == "ltc/ltc.txt":
                route.fulfill(status=200, content_type="text/plain", body="ltc1qtestaddress")
                return
            if local_file.is_file():
                route.fulfill(status=200, body=local_file.read_bytes())
                return
            route.fulfill(status=404, body="")
            return
        if url.startswith(BLAST_QUEUE_PREFIX):
            queue_handler(route)
            return
        if url.startswith(BLAST_JOBS_PREFIX):
            if job_handler:
                job_handler(route)
            else:
                route.fulfill(status=200, content_type="application/json", body='{"id":"job_ok","status":"completed","response_status":201}')
            return
        if url.startswith("https://api.github.com/"):
            route.fulfill(status=200, content_type="application/json", body="{}")
            return
        if any(url.startswith(p) for p in ("https://fonts.googleapis.com", "https://fonts.gstatic.com", "https://images.unsplash.com", "https://avatars.githubusercontent.com")):
            route.abort()
            return
        route.continue_()

    page.route("**/*", handle_route)
    target = "https://rayzien.github.io/rayzhub/" if page_name == "index.html" else f"https://rayzien.github.io/rayzhub/{page_name}"
    page.goto(target, wait_until="domcontentloaded")
    page.wait_for_timeout(400)
    return context, page, api_404_hits, page_errors


@pytest.mark.parametrize("page_name", HTML_PAGES)
def test_gh_pages_no_local_api_404_and_escape_html_defined(browser, page_name):
    ctx, page, api_404_hits, page_errors = open_gh_pages_mock(browser, page_name, lambda r: r.fulfill(status=202, body="{}"))
    try:
        assert api_404_hits == []
        assert page_errors == []
        assert page.evaluate("() => typeof escapeHtml === 'function'") is True
    finally:
        ctx.close()


@pytest.mark.parametrize("page_name", HTML_PAGES)
def test_send_message_verifies_delivery_with_single_post(browser, page_name):
    post_requests = []

    def on_queue(route):
        post_requests.append((route.request.headers.get("content-type"), route.request.post_data))
        route.fulfill(
            status=202,
            content_type="application/json",
            body=json.dumps({"status": "queued", "job_id": "job_confirmed_1"}),
        )

    def on_job(route):
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"id": "job_confirmed_1", "status": "completed", "response_status": 201}),
        )

    ctx, page, _, page_errors = open_gh_pages_mock(browser, page_name, on_queue, on_job)
    try:
        page.fill("#msgName", "RayzTester")
        page.fill("#msgBody", "Testing verified pipeline")
        page.click("#btnSendMsg")
        page.wait_for_function("() => document.getElementById('msgStatus').style.display === 'block' && !document.getElementById('btnSendMsg').disabled")

        assert len(post_requests) == 1
        status_text = page.locator("#msgStatus").inner_text()
        assert "DELIVERED" in status_text or "CONFIRMED" in status_text
        assert "job_confirmed_1" in status_text
        assert page.locator("#msgBody").input_value() == ""
        assert page_errors == []
    finally:
        ctx.close()


@pytest.mark.parametrize("page_name", HTML_PAGES)
def test_send_message_does_not_lie_or_retry_on_400_or_402(browser, page_name):
    post_requests = []

    def on_queue(route):
        post_requests.append(route.request.post_data)
        route.fulfill(
            status=402,
            content_type="application/json",
            body=json.dumps({"error": "Payment Required - Insufficient Credits", "code": "INSUFFICIENT_CREDITS"}),
        )

    ctx, page, _, page_errors = open_gh_pages_mock(browser, page_name, on_queue)
    try:
        page.fill("#msgBody", "Should fail honestly on 402")
        page.click("#btnSendMsg")
        page.wait_for_function("() => document.getElementById('msgStatus').style.display === 'block' && !document.getElementById('btnSendMsg').disabled")

        # Must NOT retry text/plain or no-cors after a real HTTP 402 response!
        assert len(post_requests) == 1
        status_text = page.locator("#msgStatus").inner_text()
        assert "SUCCESS" not in status_text
        assert "402" in status_text or "Credits" in status_text or "error" in status_text.lower()
        assert page_errors == []
    finally:
        ctx.close()


@pytest.mark.parametrize("page_name", HTML_PAGES)
def test_send_message_does_not_fake_success_when_network_down(browser, page_name):
    def on_queue(route):
        route.abort("failed")

    ctx, page, _, page_errors = open_gh_pages_mock(browser, page_name, on_queue)
    try:
        page.fill("#msgBody", "Should report unreachable")
        page.click("#btnSendMsg")
        page.wait_for_function("() => document.getElementById('msgStatus').style.display === 'block' && !document.getElementById('btnSendMsg').disabled")

        status_text = page.locator("#msgStatus").inner_text()
        assert "SUCCESS" not in status_text
        assert "error" in status_text.lower() or "failed" in status_text.lower()
        assert page_errors == []
    finally:
        ctx.close()


@pytest.mark.parametrize("page_name", HTML_PAGES)
def test_send_message_reports_dlq_queued_honestly(browser, page_name):
    job_polls = []

    def on_queue(route):
        route.fulfill(status=202, content_type="application/json", body='{"status":"queued","job_id":"job_dlq_99"}')

    def on_job(route):
        job_polls.append(route.request.url)
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"id": "job_dlq_99", "status": "dead_letter", "error_message": "Supabase DNS failed"}),
        )

    ctx, page, _, page_errors = open_gh_pages_mock(browser, page_name, on_queue, on_job)
    try:
        page.fill("#msgBody", "Message buffered while Supabase offline")
        page.click("#btnSendMsg")
        page.wait_for_function("() => document.getElementById('msgStatus').style.display === 'block' && !document.getElementById('btnSendMsg').disabled")

        assert len(job_polls) == 1
        status_text = page.locator("#msgStatus").inner_text()
        assert "job_dlq_99" in status_text
        assert "QUEUED IN BLAST" in status_text
        assert page_errors == []
    finally:
        ctx.close()


@pytest.mark.parametrize("page_name", HTML_PAGES)
def test_donation_proof_includes_compressed_image_on_gh_pages(browser, page_name, tmp_path):
    captured = []
    # Minimal valid 1x1 PNG
    png_bytes = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
    )
    img_path = tmp_path / "proof.png"
    img_path.write_bytes(png_bytes)

    def on_queue(route):
        captured.append(json.loads(route.request.post_data))
        route.fulfill(status=202, content_type="application/json", body='{"status":"queued","job_id":"job_tip_1"}')

    def on_job(route):
        route.fulfill(status=200, content_type="application/json", body='{"id":"job_tip_1","status":"completed","response_status":201}')

    ctx, page, _, page_errors = open_gh_pages_mock(browser, page_name, on_queue, on_job)
    try:
        page.fill("#tipName", "Supporter")
        page.set_input_files("#tipProofImage", str(img_path))
        page.click("#btnSendTip")
        page.wait_for_function("() => document.getElementById('tipStatus').style.display === 'block' && !document.getElementById('btnSendTip').disabled")

        assert len(captured) == 1
        assert captured[0]["request_type"] == "tip"
        assert str(captured[0].get("photo_path", "")).startswith("data:image/jpeg;base64,")
        assert page_errors == []
    finally:
        ctx.close()
