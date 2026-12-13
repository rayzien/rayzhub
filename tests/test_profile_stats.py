import functools
import http.server
import json
import pathlib
import socketserver
import threading
import pytest
from playwright.sync_api import sync_playwright

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
HTML_PAGES = ["index.html", "ref.html"]

EXPECTED_STATIC_STATS = {
    "rayzien": {"Followers": "831", "Repositories": "39", "Following": "1,984"},
    "pheonix14": {"Followers": "1,238", "Repositories": "74", "Following": "247"},
}


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


class ReusableThreadingHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True


@pytest.fixture(scope="module")
def static_server_url():
    handler = functools.partial(QuietHandler, directory=str(REPO_ROOT))
    server = ReusableThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as playwright:
        instance = playwright.chromium.launch(headless=True)
        try:
            yield instance
        finally:
            instance.close()


def read_profile_stats(page, username):
    return page.evaluate(
        """(user) => {
            const section = document.getElementById('profiles');
            if (!section) return null;
            const anchor = section.querySelector(`a[href="https://github.com/${user}"]`);
            if (!anchor) return null;
            let card = anchor.parentElement;
            while (card && card.parentElement && !card.parentElement.style.gridTemplateColumns.includes('minmax')) {
                card = card.parentElement;
            }
            if (!card) return null;
            const stats = {};
            const labels = new Set(['Followers', 'Repositories', 'Following']);
            for (const div of card.querySelectorAll('div')) {
                const label = div.textContent.trim();
                if (labels.has(label) && div.previousElementSibling) {
                    stats[label] = div.previousElementSibling.textContent.trim();
                }
            }
            return stats;
        }""",
        username,
    )


def install_github_mock(page, users_payloads, default_status=200):
    def handle_route(route):
        url = route.request.url
        if url.startswith("https://api.github.com/users/"):
            user = url.rsplit("/", 1)[-1].split("?")[0]
            payload = users_payloads.get(user)
            if payload is None:
                route.fulfill(status=default_status, content_type="application/json", body="{}")
                return
            if payload.get("_abort"):
                route.abort("failed")
                return
            status = payload.get("_status", 200)
            if "_raw_body" in payload:
                route.fulfill(status=status, content_type="application/json", body=payload["_raw_body"])
                return
            body = {k: v for k, v in payload.items() if k != "_status"}
            route.fulfill(
                status=status,
                content_type="application/json",
                body=json.dumps(body),
            )
            return
        if url.startswith("https://api.github.com/"):
            route.fulfill(status=200, content_type="application/json", body="{}")
            return
        if url.startswith("https://fonts.googleapis.com") or url.startswith("https://fonts.gstatic.com") or url.startswith("https://avatars.githubusercontent.com") or url.startswith("https://images.unsplash.com"):
            route.abort()
            return
        route.continue_()

    page.route("**/*", handle_route)


@pytest.mark.parametrize("page_name", HTML_PAGES)
@pytest.mark.parametrize(
    "failure_mode",
    [
        {"rayzien": {"_status": 403}, "pheonix14": {"_status": 403}},
        {"rayzien": {"_status": 429}, "pheonix14": {"_status": 429}},
        {"rayzien": {"_abort": True}, "pheonix14": {"_abort": True}},
        {"rayzien": {"_raw_body": "{not-json"}, "pheonix14": {"_raw_body": "null"}},
    ],
)
def test_static_profile_stats_are_current_when_api_unavailable(static_server_url, browser, page_name, failure_mode):
    context = browser.new_context(viewport={"width": 1280, "height": 800})
    try:
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        install_github_mock(page, failure_mode)

        page.goto(f"{static_server_url}/{page_name}", wait_until="domcontentloaded")
        page.wait_for_load_state("networkidle")

        for user, expected in EXPECTED_STATIC_STATS.items():
            assert read_profile_stats(page, user) == expected

        assert page_errors == []
    finally:
        context.close()


@pytest.mark.parametrize("page_name", HTML_PAGES)
def test_live_profile_stats_refresh_from_github_api(static_server_url, browser, page_name):
    context = browser.new_context(viewport={"width": 1280, "height": 800})
    page = context.new_page()
    page_errors = []
    page.on("pageerror", lambda err: page_errors.append(str(err)))
    requested_users = []

    install_github_mock(
        page,
        {
            "rayzien": {"followers": 912, "public_repos": 41, "following": 2050},
            "pheonix14": {"followers": 1345, "public_repos": 77, "following": 305},
        },
    )
    page.on("request", lambda req: requested_users.append(req.url.rsplit("/", 1)[-1].split("?")[0]) if req.url.startswith("https://api.github.com/users/") else None)

    page.goto(f"{static_server_url}/{page_name}", wait_until="domcontentloaded")
    page.wait_for_load_state("networkidle")

    assert "rayzien" in requested_users
    assert "pheonix14" in requested_users
    assert read_profile_stats(page, "rayzien") == {
        "Followers": "912",
        "Repositories": "41",
        "Following": "2,050",
    }
    assert read_profile_stats(page, "pheonix14") == {
        "Followers": "1,345",
        "Repositories": "77",
        "Following": "305",
    }
    assert page_errors == []
    context.close()


@pytest.mark.parametrize("page_name", HTML_PAGES)
def test_live_profile_stats_handles_zero_values_and_partial_api_failures(static_server_url, browser, page_name):
    context = browser.new_context(viewport={"width": 1280, "height": 800})
    try:
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        install_github_mock(
            page,
            {
                "rayzien": {"followers": None, "public_repos": -1, "following": "abc"},
                "pheonix14": {"followers": 0, "public_repos": 0, "following": 0},
            },
        )

        page.goto(f"{static_server_url}/{page_name}", wait_until="domcontentloaded")
        page.wait_for_load_state("networkidle")

        assert read_profile_stats(page, "rayzien") == EXPECTED_STATIC_STATS["rayzien"]
        assert read_profile_stats(page, "pheonix14") == {
            "Followers": "0",
            "Repositories": "0",
            "Following": "0",
        }
        assert page_errors == []
    finally:
        context.close()


@pytest.mark.parametrize("page_name", HTML_PAGES)
@pytest.mark.parametrize("viewport", [{"width": 1280, "height": 800}, {"width": 375, "height": 812}])
def test_profile_section_renders_cleanly_across_viewports(static_server_url, browser, page_name, viewport):
    context = browser.new_context(viewport=viewport)
    try:
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        install_github_mock(
            page,
            {
                "rayzien": {"followers": 831, "public_repos": 39, "following": 1984},
                "pheonix14": {"followers": 1238, "public_repos": 74, "following": 247},
            },
        )

        page.goto(f"{static_server_url}/{page_name}", wait_until="domcontentloaded")
        page.wait_for_load_state("networkidle")

        profiles = page.locator("#profiles")
        profiles.scroll_into_view_if_needed()
        layout_ok = page.evaluate(
            """() => {
                const section = document.getElementById('profiles');
                if (!section) return false;
                const vw = window.innerWidth;
                if (document.documentElement.scrollWidth > vw + 1) return false;
                for (const user of ['rayzien', 'pheonix14']) {
                    for (const metric of ['followers', 'repos', 'following']) {
                        const stat = document.getElementById(`stat-${user}-${metric}`);
                        if (!stat) return false;
                        const box = stat.getBoundingClientRect();
                        if (box.width <= 0 || box.height <= 0 || box.left < 0 || box.right > vw + 1) return false;
                    }
                }
                return true;
            }"""
        )
        assert layout_ok
        assert page_errors == []
    finally:
        context.close()
