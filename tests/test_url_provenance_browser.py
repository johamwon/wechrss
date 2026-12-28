"""Optional actual-browser regression: set WECHRSS_TEST_CHROMIUM to the browser executable."""
import os
import threading
from pathlib import Path
from wsgiref.simple_server import make_server

import pytest

from service import AppDB, CredentialStore, Scheduler, SyncService
from web_app import QuietHandler, ThreadingWSGIServer, WebApp
from wechat_mp_fetcher import Article, save_article


def test_batch_and_single_repair_refresh_without_navigation(tmp_path, monkeypatch):
    from playwright.sync_api import expect, sync_playwright

    db = AppDB(tmp_path / "ui.sqlite")
    source = db.add_source(source_value="MP_WXS_123", name="Test")
    creds = CredentialStore(tmp_path / "credentials.json")
    service = SyncService(db, creds)
    app = WebApp(db, creds, service, Scheduler(db, service))
    review = source.book_id + "_Ab3~dE-gH1~jKlMn0pQrS~"
    single_review = "single-unknown"
    direct = "https://mp.weixin.qq.com/s/confirmed"
    with db.connect() as conn:
        save_article(conn, Article(review, source.book_id, "Derived"))
        save_article(conn, Article(single_review, source.book_id, "Legacy"))
        conn.execute("UPDATE articles SET url_source='unknown', url=? WHERE review_id=?",
                     ("https://mp.weixin.qq.com/s/unknown", single_review))
        conn.commit()
    monkeypatch.setattr(service, "_resolve_url_with_auto_refresh", lambda _: direct)
    server = make_server("127.0.0.1", 0, app, server_class=ThreadingWSGIServer, handler_class=QuietHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as playwright:
            executable = os.getenv("WECHRSS_TEST_CHROMIUM") or None
            if not executable and not Path(playwright.chromium.executable_path).is_file():
                if os.getenv("WECHRSS_REQUIRE_BROWSER") == "1":
                    pytest.fail("Required Chromium was not installed")
                pytest.skip("Install Playwright Chromium to run browser regression")
            browser = playwright.chromium.launch(executable_path=executable, headless=True)
            page = browser.new_page()
            base = f"http://127.0.0.1:{server.server_port}"
            page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(base + "/") else route.abort())
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            source_url = f"{base}/sources/{source.id}"
            page.goto(source_url)
            expect(page.locator(".article-links").filter(has_text="尝试阅读")).to_have_count(2)
            batch_button = page.locator('[data-resolve-url="batch"] button')
            batch_button.click()
            expect(batch_button).to_have_count(0)
            expect(page.locator(".article-links a[href='" + direct + "']")).to_have_count(1)
            expect(page.locator(".toast")).to_contain_text("成功 1，失败 0")
            assert page.url == source_url
            page.goto(f"{base}/articles/{single_review}")
            expect(page.locator("[data-bookmark-action]")).to_contain_text("尚未确认")
            page.locator('[data-resolve-url="single"] button').click()
            expect(page.locator(".reader-actions a")).to_have_attribute("href", direct)
            expect(page.locator("[data-bookmark-action] a")).to_have_text("收藏这篇")
            expect(page.locator('[data-resolve-url="single"]')).to_have_count(0)
            assert page.url == f"{base}/articles/{single_review}"
            assert not errors
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
