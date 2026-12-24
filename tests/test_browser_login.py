"""Browser regression for issue #4 (no real login, account or external network)."""
import os
import threading
from pathlib import Path
from urllib.parse import urlsplit
from wsgiref.simple_server import make_server

import pytest
from playwright.sync_api import sync_playwright

import web_app
from service import AppDB, CredentialStore, Scheduler, SyncService


def test_login_success_redirects_once_then_settings_stays_put(tmp_path):
    db = AppDB(tmp_path / "db.sqlite")
    creds = CredentialStore(tmp_path / "credentials.json")
    service = SyncService(db, creds)
    scheduler = Scheduler(db, service)
    app = web_app.WebApp(db, creds, service, scheduler)
    # Replace the network login worker with a synthetic lifecycle.
    app.login_manager.start = lambda: app.login_manager._update(status="waiting")
    with make_server("127.0.0.1", 0, app, server_class=web_app.ThreadingWSGIServer) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            with sync_playwright() as pw:
                executable = os.getenv("WECHRSS_TEST_CHROMIUM") or None
                if not executable and not Path(pw.chromium.executable_path).is_file():
                    pytest.skip("Install Playwright Chromium to run browser regression")
                with pw.chromium.launch(executable_path=executable, headless=True) as browser:
                    page = browser.new_page()
                    page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(base + "/") else route.abort())
                    navigations = []
                    page.on("framenavigated", lambda frame: navigations.append(frame.url) if frame == page.main_frame else None)
                    page.goto(base + "/settings")
                    page.locator("#login-start").click()
                    page.wait_for_url("**/settings?login=1#login")
                    assert page.locator("[data-login-panel]").get_attribute("data-login-poll") == "1"
                    app.login_manager._update(status="success", message="模拟登录成功")
                    page.wait_for_url("**/settings?message=*")
                    page.wait_for_timeout(2000)
                    assert len([u for u in navigations if "message=" in u]) == 1
                    assert page.locator("[data-login-panel]").get_attribute("data-login-poll") == "0"
                    page.goto(base + "/settings")
                    page.wait_for_timeout(1800)
                    assert urlsplit(page.url).query == ""
                    assert page.locator("#login-badge").inner_text() == "已登录"
        finally:
            server.shutdown()
            thread.join(timeout=5)


def test_login_poll_disabled_after_success(tmp_path):
    """Always run the server-side regression, even without Chromium."""
    from test_web import call_wsgi

    db = AppDB(tmp_path / "db.sqlite")
    creds = CredentialStore(tmp_path / "credentials.json")
    service = SyncService(db, creds)
    app = web_app.WebApp(db, creds, service, Scheduler(db, service))
    app.login_manager._update(status="waiting")
    _, page = call_wsgi(app, "/settings")
    assert b'data-login-poll="1"' in page
    app.login_manager._update(status="success")
    _, page = call_wsgi(app, "/settings", environ_overrides={"QUERY_STRING": "login=1"})
    assert b'data-login-poll="1"' in page
    _, page = call_wsgi(app, "/settings", environ_overrides={"QUERY_STRING": "message=success"})
    assert b'data-login-poll="0"' in page
    _, page = call_wsgi(app, "/settings")
    assert b'data-login-poll="0"' in page
