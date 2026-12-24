"""No real account or network required: exercise sync, backfill, and pause behavior."""
import json
import threading
import time
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

import wechat_mp_fetcher as fetcher
import web_app
from service import AppDB, CredentialStore, Scheduler, SyncService
from test_web import call_wsgi
from wechat_mp_fetcher import Article, FetcherError, RiskControlError, save_article
from weread_auth import WeReadCredentials


def make_service(tmp_path):
    db = AppDB(tmp_path / "db.sqlite")
    creds = CredentialStore(tmp_path / "credentials.json")
    creds.save_record(WeReadCredentials(vid="123", accessToken="synthetic-test-token"))
    return db, creds, SyncService(db, creds, request_interval=2)


def add_articles(db, source, *review_ids):
    with db.connect() as conn:
        for n, review_id in enumerate(review_ids):
            save_article(conn, Article(review_id, source.book_id, "测试文章", publish_at=1700000000 + n))
        conn.commit()


def wait_idle(service):
    deadline = time.monotonic() + 3
    while service.has_pending_sync() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not service.has_pending_sync()


def test_shared_interval_across_new_clients_and_operations(tmp_path, monkeypatch):
    db, _, service = make_service(tmp_path)
    first = db.add_source(source_value="MP_WXS_501")
    second = db.add_source(source_value="MP_WXS_502")
    add_articles(db, first, "single", "batch-a", "batch-b")
    clock = [0.0]
    calls = []

    def sleep(seconds):
        clock[0] += seconds

    monkeypatch.setattr(fetcher, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep, time=time.time))

    class Response:
        status_code = 200
        ok = True

        def __init__(self, payload):
            self.payload = payload

        def json(self):
            return self.payload

    def upstream(_session, url, params, **_kwargs):
        calls.append((clock[0], url.rsplit("/", 1)[-1]))
        if url.endswith("/mp/chapters"):
            return Response({"data": []})
        assert url.endswith("/review/single")
        return Response({"review": {"mpInfo": {"doc_url": "https://mp.weixin.qq.com/s/" + params["reviewId"]}}})

    monkeypatch.setattr(fetcher.requests.Session, "get", upstream)
    assert service.sync_source(first.id).status == "ok"
    assert service.sync_source(second.id).status == "ok"
    assert service.resolve_article_url("single").endswith("/single")
    assert service.backfill_source_urls(first.id) == (2, 0)
    assert calls == [(0, "chapters"), (2, "chapters"), (4, "single"), (6, "single"), (8, "single")]


@pytest.mark.parametrize("status_code,payload", [(429, {}), (200, {"errcode": -2041})])
def test_risk_response_persists_pause_and_blocks_further_backfill(tmp_path, monkeypatch, status_code, payload):
    db, _, service = make_service(tmp_path)
    source = db.add_source(source_value="MP_WXS_503")
    add_articles(db, source, "missing")
    calls = []

    class Response:
        def __init__(self):
            self.status_code = status_code
            self.ok = status_code == 200

        def json(self):
            return payload

    def upstream(*args, **kwargs):
        calls.append(1)
        return Response()

    monkeypatch.setattr(fetcher.requests.Session, "get", upstream)
    assert service.sync_source(source.id).status == "risk_control"
    assert db.get_setting("account_issue") == "risk_control"
    with pytest.raises(FetcherError, match="账号需要处理"):
        service.resolve_article_url("missing")
    with pytest.raises(FetcherError, match="账号需要处理"):
        service.backfill_source_urls(source.id)
    with pytest.raises(FetcherError, match="账号需要处理"):
        service.queue_sync(source.id)
    assert calls == [1]


def test_single_backfill_serialized_and_waiting_automatic_sync_stops_on_risk(tmp_path, monkeypatch):
    db, _, service = make_service(tmp_path)
    source = db.add_source(source_value="MP_WXS_504")
    add_articles(db, source, "missing", "other")
    started, release = threading.Event(), threading.Event()
    calls = []
    outcomes = []

    def fail_resolve(review_id):
        # Inject failure via the real client method so service persists the pause.
        if review_id == "missing":
            started.set()
            assert release.wait(2)
        raise RiskControlError("-2041")

    def fake_client(_record):
        return SimpleNamespace(resolve_article_url=fail_resolve)

    def no_sync(_source):
        calls.append("sync")
        return []

    monkeypatch.setattr(service, "_client_for", fake_client)
    monkeypatch.setattr(service, "_get_articles_with_auto_refresh", no_sync)

    def worker():
        try:
            service.resolve_article_url("missing")
        except FetcherError as exc:
            outcomes.append(type(exc))

    thread = threading.Thread(target=worker)
    thread.start()
    try:
        assert started.wait(1)
        with pytest.raises(FetcherError, match="已有同步任务"):
            service.resolve_article_url("other")
        service.queue_sync(source.id)
    finally:
        release.set()
        thread.join(3)
    wait_idle(service)
    assert outcomes == [RiskControlError]
    assert calls == []
    assert service.account_issue() == "risk_control"
    # One explicit check after the operator handles platform verification can clear pause.
    service.queue_sync(source.id, manual=True)
    wait_idle(service)
    assert calls == ["sync"]
    assert service.account_issue() == ""


def test_independent_auto_switch_with_legacy_master_pause(tmp_path, monkeypatch):
    db, creds, service = make_service(tmp_path)
    db.add_source(source_value="MP_WXS_505")
    db.set_setting("scheduler_enabled", "0")  # previous version's master switch
    db.set_setting("backfill_enabled", "1")
    scheduler = Scheduler(db, service)
    queued = []
    backfills = []
    monkeypatch.setattr(service, "queue_sync", queued.append)
    monkeypatch.setattr(service, "auto_backfill_once", lambda: backfills.append(True) or {"status": "empty"})
    monkeypatch.setattr(scheduler._stop, "wait", lambda _: scheduler._stop.set())

    assert scheduler.maybe_backfill() is None
    scheduler._run()
    assert not queued and not backfills

    scheduler.enabled = True
    scheduler._stop.clear()
    scheduler.set_auto_sync_enabled(False)
    scheduler._run()
    assert not queued and backfills == [True]
    restarted = Scheduler(db, SyncService(db, creds))
    assert restarted.auto_sync_enabled is False
    assert restarted.backfill_enabled is True


def test_manual_settings_backfill_writes_result_and_honors_pause(tmp_path, monkeypatch):
    db, creds, service = make_service(tmp_path)
    scheduler = Scheduler(db, service)
    scheduler.enabled = False  # explicit manual actions do not need background scheduler
    app = web_app.WebApp(db, creds, service, scheduler)
    calls = []
    monkeypatch.setattr(service, "auto_backfill_once", lambda: calls.append(True) or {
        "status": "partial", "resolved": 1, "failed": 1,
    })
    body = urlencode({"csrf": app.csrf_token}).encode()
    meta, _ = call_wsgi(app, "/settings/backfill/run", method="POST", body=body)
    assert meta["status"].startswith("303")
    assert "#backfill" in meta["headers"]["Location"]
    assert json.loads(scheduler.backfill_last_result)["status"] == "partial"
    meta, data = call_wsgi(app, "/settings")
    assert meta["status"].startswith("200")
    assert "部分失败：1 篇成功，1 篇失败" in data.decode()
    db.set_setting("account_issue", "risk_control")
    meta, _ = call_wsgi(app, "/settings/backfill/run", method="POST", body=body)
    assert meta["status"].startswith("303")
    assert "error=" in meta["headers"]["Location"]
    assert calls == [True]


def test_multiple_explicit_checks_stop_queue_and_restart_preserves_pause(tmp_path, monkeypatch):
    db, creds, service = make_service(tmp_path)
    first = db.add_source(source_value="MP_WXS_506")
    second = db.add_source(source_value="MP_WXS_507")
    started, release = threading.Event(), threading.Event()
    calls = []

    def fail(source):
        calls.append(source.id)
        started.set()
        assert release.wait(2)
        raise RiskControlError("-2041")

    monkeypatch.setattr(service, "_get_articles_with_auto_refresh", fail)
    try:
        service.queue_sync(first.id, manual=True)
        assert started.wait(1)
        service.queue_sync(second.id, manual=True)
    finally:
        release.set()
    wait_idle(service)
    assert calls == [first.id]
    assert db.get_source(second.id).last_status == "never"

    restarted = SyncService(AppDB(db.path), creds)
    assert restarted.account_issue() == "risk_control"
    scheduler = Scheduler(restarted.db, restarted)
    scheduler.set_backfill_enabled(True)
    assert scheduler.maybe_backfill() is None
    with pytest.raises(FetcherError, match="账号需要处理"):
        restarted.queue_sync(second.id)

    started.clear()
    release.clear()

    def successful_check(source):
        calls.append(source.id)
        started.set()
        assert release.wait(2)
        return []

    monkeypatch.setattr(restarted, "_get_articles_with_auto_refresh", successful_check)
    try:
        restarted.queue_sync(first.id, manual=True)
        assert started.wait(1)
        with pytest.raises(FetcherError, match="账号需要处理"):
            restarted.queue_sync(second.id, manual=True)
    finally:
        release.set()
    wait_idle(restarted)
    assert calls == [first.id, first.id]
    assert restarted.account_issue() == ""
