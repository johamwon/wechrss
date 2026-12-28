import sqlite3
import xml.etree.ElementTree as ET
from urllib.parse import urlencode

import pytest

from library import Library
from service import AppDB, CredentialStore, Scheduler, SyncService
from test_web import call_wsgi
from web_app import WebApp
from wechat_mp_fetcher import (
    ARTICLE_SCHEMA,
    FetcherError,
    article_url_from_review_id,
    load_articles,
    parse_articles_payload,
    render_rss,
    save_article,
)

BOOK = "MP_WXS_123"
TOKEN = "Ab3~dE-gH1~jKlMn0pQrS~"
REVIEW = BOOK + "_" + TOKEN
DERIVED = "https://mp.weixin.qq.com/s/Ab3_dE-gH1_jKlMn0pQrS_"
REAL = "https://mp.weixin.qq.com/s?__biz=YWJj&mid=1&idx=1&sn=deadbeef"
NEW = "https://mp.weixin.qq.com/s/corrected"


def setup(tmp_path):
    db = AppDB(tmp_path / "test.db")
    source = db.add_source(source_value=BOOK)
    creds = CredentialStore(tmp_path / "credentials.json")
    service = SyncService(db, creds)
    app = WebApp(db, creds, service, Scheduler(db, service))
    return db, source, service, app


def seed(db, *, url=None, original=""):
    item = {"reviewId": REVIEW, "title": "目标文章", "mpInfo": {"originalId": original, "doc_url": url}}
    with db.connect() as conn:
        save_article(conn, parse_articles_payload({"data": [item]}, BOOK)[0])
        conn.commit()


@pytest.mark.parametrize("review,book", [
    (REVIEW, "MP_WXS_12"),
    (REVIEW + "\n", BOOK),
    (BOOK + "_" + "a" * 21, BOOK),
    (BOOK + "_" + "a" * 23, BOOK),
    (BOOK + "_" + "a" * 21 + "/", BOOK),
    ("unknown_" + TOKEN, "unknown"),
])
def test_fallback_rejects_ambiguous_ids(review, book):
    assert article_url_from_review_id(review, book) == ""


def test_inferred_link_rss_and_web_but_not_persisted(tmp_path):
    db, source, _, app = setup(tmp_path)
    seed(db)
    article = db.article_by_review(REVIEW)
    assert article.url == "" and article.url_source == "derived"
    assert article.effective_url == DERIVED
    assert article.needs_url_repair

    _, feed = call_wsgi(app, f"/feeds/{source.id}.xml")
    item = ET.fromstring(feed).find("./channel/item")
    assert item.findtext("link") == DERIVED
    assert item.findtext("guid") == REVIEW
    for path in (f"/articles/{REVIEW}", f"/sources/{source.id}", "/search"):
        meta, page = call_wsgi(app, path, environ_overrides={"QUERY_STRING": "q=" + urlencode({"q":"目标文章"}).split("=",1)[1]} if path == "/search" else {})
        assert meta["status"].startswith("200")
        assert DERIVED.encode() in page
        assert "未确认".encode() in page
        assert "补全原文链接".encode() in page
    assert not db.article_by_review(REVIEW).url
    assert [a.review_id for a in db.missing_url_articles(BOOK)] == [REVIEW]
    assert db.sources_with_missing_urls()[0].id == source.id


def test_direct_link_matching_original_id_is_confirmed_and_not_overwritten(tmp_path):
    db, _, _, _ = setup(tmp_path)
    token = "REAL_TOKEN"
    direct = f"https://mp.weixin.qq.com/s/{token}"
    seed(db, url=direct, original=token)
    assert db.article_by_review(REVIEW).confirmed_url
    # Direct link is explicit even if its text equals a naked originalId guess.
    seed(db, original=token)
    article = db.article_by_review(REVIEW)
    assert article.url_source == "upstream" and article.url == direct
    assert not db.missing_url_articles(BOOK)
    assert db.search_articles("目标")[0].url_source == "upstream"


def test_old_database_unknown_does_not_enter_auto_backfill_and_manual_repair(tmp_path, monkeypatch):
    path = tmp_path / "legacy.sqlite"
    with sqlite3.connect(path) as conn:
        conn.executescript(ARTICLE_SCHEMA.replace(",\n    url_source TEXT NOT NULL DEFAULT 'unknown'", ""))
        conn.execute("INSERT INTO articles(review_id,book_id,title,url,fetched_at) VALUES(?,?,?,?,?)",
                     (REVIEW, BOOK, "legacy", DERIVED, 1))
        conn.execute("CREATE TABLE inbox_articles(id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT NOT NULL, "
                     "url_key TEXT NOT NULL UNIQUE,title TEXT NOT NULL,tags TEXT NOT NULL,note TEXT NOT NULL)")
        conn.execute("INSERT INTO inbox_articles(url,url_key,title,tags,note) VALUES(?,?,?,?,?)",
                     (REAL, REAL.split("&sn=")[0], "saved", "tag", "note"))
    db = AppDB(path)
    db.add_source(source_value=BOOK)
    assert db.article_by_review(REVIEW).url_source == "unknown"
    assert db.article_by_review(REVIEW).url == DERIVED
    assert db.article_by_review(REVIEW).needs_url_repair
    assert not db.sources_with_missing_urls()
    # Legacy bookmarks and their notes survive migration; no forced upstream traffic.
    assert Library(db).bookmarks("")[0]["note"] == "note"
    service = SyncService(db, CredentialStore(tmp_path / "credentials.json"))
    monkeypatch.setattr(service, "_resolve_url_with_auto_refresh", lambda review: REAL)
    assert service.resolve_article_url(REVIEW) == REAL
    assert db.article_by_review(REVIEW).url_source == "backfilled"
    assert not db.article_by_review(REVIEW).needs_url_repair
    assert AppDB(path).article_by_review(REVIEW).url == REAL


def test_article_bookmark_tracks_correction_and_preserves_notes(tmp_path):
    db, _, _, app = setup(tmp_path)
    seed(db)
    library = app.library
    with pytest.raises(FetcherError):
        library.save_bookmark(DERIVED, "article", "", "", REVIEW)
    db.set_article_url(REVIEW, REAL)
    # Legacy manually saved exact URL can be adopted without changing its note/tags.
    assert library.save_bookmark(REAL, "saved", "old-tags", "old-note")
    assert not library.save_bookmark(REAL, "new", "new-tags", "new-note", REVIEW)
    assert library.bookmarks("")[0]["review_id"] == REVIEW
    db.set_article_url(REVIEW, NEW)
    assert not library.save_bookmark(NEW, "again", "", "", REVIEW)
    assert not library.save_bookmark(NEW, "manually pasted", "", "")
    items = library.bookmarks("")
    assert len(items) == 1
    assert (items[0]["url"], items[0]["tags"], items[0]["note"]) == (NEW, "old-tags", "old-note")
    _, page = call_wsgi(app, f"/articles/{REVIEW}")
    assert "review_id=".encode() in page and NEW.encode() in page
    _, inbox = call_wsgi(app, "/inbox")
    assert NEW.encode() in inbox and b"old-note" in inbox


def test_backfill_accepts_only_explicit_wechat_url(tmp_path):
    db, _, _, _ = setup(tmp_path)
    seed(db)
    with pytest.raises(FetcherError):
        db.set_article_url(REVIEW, "https://evil.example/s/not-an-article")
    assert not db.article_by_review(REVIEW).url
    assert db.article_by_review(REVIEW).needs_url_repair


def test_group_rss_keeps_guid_after_confirmation(tmp_path):
    db, source, _, app = setup(tmp_path)
    seed(db)
    group_id = app.library.save_group(None, "test", [source.id])
    path = f"/group-feeds/{group_id}.xml"
    before = ET.fromstring(call_wsgi(app, path)[1]).find("./channel/item")
    db.set_article_url(REVIEW, REAL)
    after = ET.fromstring(call_wsgi(app, path)[1]).find("./channel/item")
    assert before.findtext("link") == DERIVED and after.findtext("link") == REAL
    assert before.findtext("guid") == after.findtext("guid") == REVIEW
    with db.connect() as conn:
        cli_xml = ET.fromstring(render_rss(load_articles(conn, BOOK), feed_title="CLI"))
        assert cli_xml.findtext("./channel/item/link") == REAL


def test_batch_reports_actual_counts_and_partial_progress(tmp_path, monkeypatch):
    from service import _PartialBackfillError

    db, source, service, app = setup(tmp_path)
    seed(db)
    def partial(source_id, limit=5):
        db.set_article_url(REVIEW, REAL)
        service.guard.trip()
        raise _PartialBackfillError(1, 0)
    monkeypatch.setattr(service, "backfill_source_urls", partial)
    import json
    meta, raw = call_wsgi(app, f"/sources/{source.id}/resolve-urls", method="POST",
                          body=urlencode({"csrf": app.csrf_token}).encode(),
                          environ_overrides={"HTTP_ACCEPT": "application/json"})
    assert meta["status"].startswith("200")
    payload = json.loads(raw)
    assert {k: payload[k] for k in ("success", "resolved", "failed", "interrupted")} == {
        "success": True, "resolved": 1, "failed": 0, "interrupted": True}
    assert service.guard.state().cooling()
    assert db.article_by_review(REVIEW).url == REAL


def test_batch_button_checks_all_history_not_visible_page(tmp_path):
    from wechat_mp_fetcher import Article

    db, source, _, app = setup(tmp_path)
    with db.connect() as conn:
        save_article(conn, Article("old", BOOK, "old missing", publish_at=1))
        for i in range(51):
            save_article(conn, Article(f"new-{i}", BOOK, f"new {i}",
                                       url=f"https://mp.weixin.qq.com/s/new-{i}", publish_at=i + 2))
        conn.commit()
    _, page = call_wsgi(app, f"/sources/{source.id}")
    assert b"old missing" not in page
    assert "补全缺失原文链接".encode() in page
    assert db.missing_url_articles(BOOK)[0].review_id == "old"


@pytest.mark.parametrize("expired", [False, True])
def test_inferred_and_legacy_links_cannot_bypass_risk_guard(tmp_path, monkeypatch, expired):
    import json
    import time

    from request_guard import RISK_SETTING, RiskPausedError

    db, source, service, app = setup(tmp_path)
    seed(db)
    with db.connect() as conn:
        conn.execute("UPDATE articles SET url=?, url_source='unknown' WHERE review_id=?", (DERIVED, REVIEW))
        conn.commit()
    service.guard.trip()
    if expired:
        state = json.loads(db.get_setting(RISK_SETTING))
        state["until"] = int(time.time()) - 1
        db.set_setting(RISK_SETTING, json.dumps(state))
    saved_state = db.get_setting(RISK_SETTING)
    monkeypatch.setattr(service, "_resolve_url_with_auto_refresh", lambda *_: pytest.fail("unexpected upstream request"))
    _, page = call_wsgi(app, f"/articles/{REVIEW}")
    assert DERIVED.encode() in page and "未确认".encode() in page
    with pytest.raises(RiskPausedError):
        service.resolve_article_url(REVIEW)
    with pytest.raises(RiskPausedError):
        service.backfill_source_urls(source.id)
    assert db.get_setting(RISK_SETTING) == saved_state
    assert AppDB(db.path).get_setting(RISK_SETTING) == saved_state
