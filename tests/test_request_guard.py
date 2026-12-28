import json
import time
from types import SimpleNamespace

import pytest

import request_guard
from request_guard import RISK_SETTING, RequestGuard, RiskPausedError
from service import AppDB, CredentialStore, Scheduler, SyncService, _PartialBackfillError
from test_experience import call_wsgi, post, wait_idle
from web_app import WebApp
from wechat_mp_fetcher import Article, RiskControlError, save_article
from weread_auth import WeReadAuthClient, WeReadCredentials, WeReadRiskError

HOUR = 3600
ARTICLES = {"data": [{"reviewId": "new", "title": "标题", "createTime": 1}]}


class Response:
    def __init__(self, payload=None, status=200):
        self.payload, self.status_code, self.ok, self.text = payload, status, status < 400, ""

    def json(self):
        if self.payload is None:
            raise ValueError
        return self.payload


@pytest.fixture
def env(tmp_path, monkeypatch):
    for key in ("WEREAD_ACCESS_TOKEN", "WEREAD_VID", "ADMIN_PASSWORD"):
        monkeypatch.delenv(key, raising=False)
    db = AppDB(tmp_path / "db.sqlite")
    creds = CredentialStore(tmp_path / "credentials.json")
    creds.save_record(WeReadCredentials(vid="1", accessToken="t", refreshToken="r", deviceId="d"))
    service = SyncService(db, creds)
    sent, sleeps = [], []
    state = SimpleNamespace(db=db, creds=creds, service=service, sent=sent, sleeps=sleeps,
                            response=Response(ARTICLES), refresh=Response({"accessToken": "t2", "vid": "1"}))
    monkeypatch.setattr("requests.Session.get", lambda *a, **k: (sent.append("get"), state.response)[1])
    monkeypatch.setattr("requests.Session.post", lambda *a, **k: (sent.append("post"), state.refresh)[1])
    monkeypatch.setattr("wechat_mp_fetcher.time.sleep", sleeps.append)
    state.sources = [db.add_source(source_value=str(i)) for i in (1, 2, 3)]
    state.app = WebApp(db, creds, service, Scheduler(db, service))
    return state


def expire_cooldown(env):
    risk = json.loads(env.db.get_setting(RISK_SETTING))
    risk["until"] = int(time.time()) - 1
    env.db.set_setting(RISK_SETTING, json.dumps(risk))


def add_missing_links(env, count=3):
    with env.db.connect() as conn:
        for i in range(count):
            save_article(conn, Article(f"m{i}", env.sources[0].book_id, f"t{i}"))
        conn.commit()


def test_pacing_is_shared_across_sources_links_and_refresh(env):
    env.service.sync_source(env.sources[0].id)
    env.service.sync_source(env.sources[1].id)
    env.service.refresh_credentials()
    add_missing_links(env, 1)
    env.response = Response({"review": {"mpInfo": {"doc_url": "https://mp.weixin.qq.com/s/x"}}})
    env.service.resolve_article_url("m0")
    assert env.sent == ["get", "get", "post", "get"]
    assert len(env.sleeps) == 3
    assert all(1.5 < delay <= 2 for delay in env.sleeps)


@pytest.mark.parametrize("ready", [False, True])
def test_risk_pause_blocks_automatic_and_link_requests(env, ready):
    add_missing_links(env)
    env.service.guard.trip()
    if ready:
        expire_cooldown(env)
    for action in (lambda: env.service.backfill_source_urls(env.sources[0].id),
                   lambda: env.service.resolve_article_url("m0"),
                   lambda: env.service.guard.wait()):
        with pytest.raises(RiskPausedError):
            action()
    assert env.sent == []


def test_cooldown_blocks_manual_sync_and_refresh(env):
    env.service.guard.trip()
    for action in (lambda: env.service.queue_sync(env.sources[0].id),
                   lambda: env.service.sync_source(env.sources[0].id),
                   env.service.refresh_credentials):
        with pytest.raises(RiskPausedError):
            action()
    assert env.sent == []
    assert env.db.recent_runs() == []


def test_new_credentials_and_restart_do_not_lift_pause(env):
    env.response = Response({"errcode": -2041})
    env.service.sync_source(env.sources[0].id)
    env.service.save_credentials(WeReadCredentials(vid="2", accessToken="other"))
    until = env.service.guard.state().until
    restarted = SyncService(AppDB(env.db.path), env.creds)
    assert restarted.account_issue() == "risk_control"
    assert restarted.guard.state().until == until


def test_successful_probe_resumes_with_one_request(env):
    env.service.guard.trip()
    expire_cooldown(env)
    env.service.queue_sync(env.sources[0].id)
    wait_idle(env.service)
    assert env.sent == ["get"]
    assert env.service.account_issue() == ""


@pytest.mark.parametrize("payload", [{"data": []}, {"unexpected": 1}])
def test_probe_without_articles_keeps_pause(env, payload):
    env.service.guard.trip()
    expire_cooldown(env)
    env.response = Response(payload)
    env.service.sync_source(env.sources[0].id)
    assert env.service.account_issue() == "risk_control"


def test_expired_login_during_probe_needs_manual_refresh_then_recovers(env):
    env.service.guard.trip()
    expire_cooldown(env)
    env.response = Response({"errcode": -2012})
    assert env.service.sync_source(env.sources[0].id).status == "auth_expired"
    assert env.sent == ["get"]
    assert env.service.account_issue() == "auth_expired"
    env.service.refresh_credentials()
    assert env.service.account_issue() == "risk_control"
    env.response = Response(ARTICLES)
    env.service.sync_source(env.sources[0].id)
    assert env.service.account_issue() == ""


def test_only_one_probe_can_be_queued(env, monkeypatch):
    env.service.guard.trip()
    expire_cooldown(env)
    monkeypatch.setattr(env.service, "_drain_queue", lambda: None)
    env.service.queue_sync(env.sources[0].id)
    with pytest.raises(RiskPausedError):
        env.service.queue_sync(env.sources[1].id)


def test_repeat_trigger_gets_longer_cooldown_and_ongoing_one_is_not_extended(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=1_000_000)
    monkeypatch.setattr(request_guard.time, "time", lambda: clock.now)
    guard = RequestGuard(AppDB(tmp_path / "db.sqlite"), 0)
    first = guard.trip()
    assert first.until - clock.now == 24 * HOUR
    clock.now += HOUR
    assert guard.trip() == first
    clock.now = first.until + 1
    guard.resolve()
    clock.now += 24 * HOUR
    assert guard.trip().until - clock.now == 72 * HOUR
    clock.now += (72 + 8 * 24) * HOUR
    assert guard.trip().until - clock.now == 24 * HOUR


@pytest.mark.parametrize("response, status, sent", [
    (Response({}, 403), "risk_control", ["get"]),
    (Response(None, 403), "risk_control", ["get"]),
    (Response({"errcode": -2041}, 401), "risk_control", ["get"]),
    (Response(None, 429), "risk_control", ["get"]),
    (Response({"errcode": -2012}, 403), "auth_expired", ["get", "post"]),
    (Response(None, 401), "auth_expired", ["get", "post"]),
])
def test_http_status_classification(env, response, status, sent):
    env.response = response
    env.refresh = Response({"errcode": -1})
    assert env.service.sync_source(env.sources[0].id).status == status
    assert env.sent == sent


@pytest.mark.parametrize("response", [Response(None, 429), Response(None, 403), Response({"errcode": -2041})])
def test_refresh_risk_response_starts_cooldown(env, response):
    env.refresh = response
    with pytest.raises(WeReadRiskError):
        WeReadAuthClient().refresh(env.creds.get_record())
    with pytest.raises(RiskControlError):
        env.service.refresh_credentials()
    assert env.service.guard.state().cooling()
    assert env.db.get_setting("account_issue") == ""


def test_link_backfill_stops_at_risk_and_reports_progress(env):
    add_missing_links(env)
    env.response = Response({"errcode": -2041})
    with pytest.raises(_PartialBackfillError):
        env.service.backfill_source_urls(env.sources[0].id)
    assert env.sent == ["get"]
    assert env.service.guard.state().cooling()


def test_link_backfill_interruption_is_not_a_server_error(env):
    add_missing_links(env)
    env.response = Response({"errcode": -2041})
    meta, _ = post(env.app, f"/sources/{env.sources[0].id}/resolve-urls")
    assert meta["status"].startswith("303")


def test_legacy_risk_issue_is_migrated_once(tmp_path):
    path = tmp_path / "db.sqlite"
    db = AppDB(path)
    db.set_setting("account_issue", "risk_control")
    db = AppDB(path)
    state = RequestGuard(db, 0).state()
    assert state.cooling()
    assert db.get_setting("account_issue") == ""
    AppDB(path)
    assert RequestGuard(db, 0).state() == state


def test_pages_explain_cooldown_then_offer_probe(env):
    page = f"/sources/{env.sources[0].id}"
    env.service.guard.trip()
    _, body = call_wsgi(env.app, page)
    assert "风控冷却中" in body.decode()
    assert env.app._onboarding()["step"] == 1
    expire_cooldown(env)
    _, body = call_wsgi(env.app, page)
    assert "重新检查一次" in body.decode()
    assert env.app._onboarding()["step"] == 3
    _, body = call_wsgi(env.app, "/api/experience")
    assert json.loads(body)["alerts"][0]["key"] == "risk_control:ready"


def test_open_pages_can_refresh_risk_dependent_controls(env):
    page = f"/sources/{env.sources[0].id}"
    env.service.guard.trip()
    until = env.service.guard.state().until
    _, body = call_wsgi(env.app, page)
    assert f'data-account-state="risk_control:{until}"' in body.decode()
    assert 'data-live="sync-button" disabled' in body.decode()
    _, body = call_wsgi(env.app, "/settings")
    assert 'data-live="refresh-button" disabled' in body.decode()
    expire_cooldown(env)
    _, body = call_wsgi(env.app, page)
    assert 'data-account-state="risk_control:0"' in body.decode()
    assert 'data-live="sync-button" disabled' not in body.decode()
    _, body = call_wsgi(env.app, "/")
    assert 'href="/#subscriptions"' in body.decode()
    assert 'id="subscriptions"' in body.decode()


def test_expired_login_during_probe_suggests_refresh_first(env):
    env.service.guard.trip()
    expire_cooldown(env)
    env.response = Response({"errcode": -2012})
    env.service.sync_source(env.sources[0].id)
    _, body = call_wsgi(env.app, f"/sources/{env.sources[0].id}")
    assert "立即续期" in body.decode()
    assert "自动续期未能恢复连接" not in body.decode()
