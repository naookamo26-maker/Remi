"""プロジェクトのニュースの監視と通知(設計書 §5.6)。"""

import re
from pathlib import Path

import pytest

from fake_redmine import ME

from remi.context import AppContext
from remi.store.migrations import MIGRATIONS
from remi.store.news import NewsStore
from remi.store.projects import ROOT_DEFAULTS, SERVER_DEFAULT_KEYS, SETTING_KEYS, ProjectStore
from remi.store.servers import Server, ServerStore
from remi.sync.engine import NEWS_LIMIT, ServerSync

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def setup(db, fake, client):
    fake.add_project(1, "基幹")
    fake.add_project(2, "受注", parent=1)
    fake.add_project(3, "社内")
    server = ServerStore(db).save(Server(name="S", url=fake.base_url, my_user_id=ME), api_key="test-key")
    sync = ServerSync(db, server.server_id, client)
    sync.refresh_metadata()
    return sync, NewsStore(db), server.server_id


# --- 設定の継承: 「継承」が必ずどこかの値に行き着く ------------------------------------------------
def test_every_inheritable_setting_has_a_server_default(db):
    """プロジェクトの設定で「継承」を選べるものは、サーバーの既定(servers の列・⚙ダイアログの項目)を持つ。
    通知だけは、サーバーの「通知する」(notify_enabled)に従う。マイルストーンで、既定を後から足したことの再発防止"""
    server_cols = {r[1] for r in db.query("PRAGMA table_info(servers)")}
    dialog = (ROOT / "src/remi/web/js/dialogs.js").read_text(encoding="utf-8")
    for key in SETTING_KEYS:
        assert key in ROOT_DEFAULTS
        if key == "notify":
            continue
        assert key in SERVER_DEFAULT_KEYS, key
        assert key in server_cols, key
        assert hasattr(Server(name="x", url="http://x"), key), key
        camel = re.sub(r"_(\w)", lambda m: m.group(1).upper(), key)
        assert f"{camel}:" in dialog, f"サーバーの⚙ダイアログに {camel} がない"


def test_watch_news_inherits_server_default(db):
    servers, projects = ServerStore(db), ProjectStore(db)
    sid = servers.save(Server(name="S", url="http://s"), api_key="k").server_id
    projects.replace_all(sid, [{"id": 1, "name": "A"}, {"id": 2, "name": "B", "parent": {"id": 1, "name": "A"}}])
    assert projects.effective_setting(sid, 2, "watch_news") is False  # 初期値はオフ(None にならない)
    servers.update_fields(sid, watch_news=True)
    assert projects.projects_with_setting(sid, "watch_news") == {1, 2}
    projects.set_setting(sid, 1, "watch_news", False)  # 親でオフにすると、子もオフ(サーバーの既定より優先)
    assert projects.projects_with_setting(sid, "watch_news") == set()
    projects.set_setting(sid, 2, "watch_news", True)
    assert projects.projects_with_setting(sid, "watch_news") == {2}


def test_migration_adds_watch_news_off(tmp_path):
    """V11: 既存のサーバーは、ニュースを監視しない(オフ)で始まる。"""
    import sqlite3

    from remi.store.db import open_database

    p = tmp_path / "v10.db"
    c = sqlite3.connect(p)
    for sql in MIGRATIONS[:10]:
        c.executescript(sql)
    c.execute("PRAGMA user_version = 10")
    c.execute("INSERT INTO servers(server_id, name, url) VALUES(1, 'S', 'http://s')")
    c.commit()
    c.close()
    d = open_database(p)
    try:
        assert ServerStore(d).get(1).watch_news is False
        assert ProjectStore(d).get_setting(1, 1, "watch_news") is None
        assert NewsStore(d).list(1) == []
    finally:
        d.close_all()


# --- 同期 -----------------------------------------------------------------------------
def test_first_fetch_is_baseline_and_new_news_are_unread(setup, fake, db):
    sync, news, sid = setup
    fake.add_news(1, 2, "古いお知らせ")
    fake.add_news(2, 3, "監視していないプロジェクト")
    assert sync.sync_news().fetched is False  # 監視していなければ問い合わせない
    assert fake.requests == [] or not any("news" in p for _, p in fake.requests)

    ProjectStore(db).set_setting(sid, 1, "watch_news", True)  # 子プロジェクト(受注)にも効く
    r = sync.sync_news()
    assert r.fetched and r.new_news == []  # 最初の取得は基準にする(通知しない)
    assert [(n.news_id, n.read) for n in news.list(sid)] == [(1, True)]

    fake.add_news(3, 2, "新しいお知らせ", summary="概要", author=8)
    fake.add_news(4, 1, "自分のお知らせ", author=ME)
    r = sync.sync_news()
    assert [x["news_id"] for x in r.new_news] == [3]
    assert r.new_news[0] == {"news_id": 3, "project_id": 2, "title": "新しいお知らせ", "summary": "概要",
                             "author_name": "佐藤 花子"}
    assert {n.news_id: n.read for n in news.list(sid)} == {1: True, 3: False, 4: True}  # 自分の投稿は既読
    assert r.changed_ids == {3, 4}
    assert sync.sync_news().new_news == []  # 同じニュースは二度と通知しない


def test_project_added_later_is_baseline(setup, fake, db):
    """あとから監視を始めたプロジェクトの、いまあるニュースは通知しない。"""
    sync, news, sid = setup
    ProjectStore(db).set_setting(sid, 1, "watch_news", True)
    sync.sync_news()
    fake.add_news(1, 3, "社内の古いお知らせ")
    ProjectStore(db).set_setting(sid, 3, "watch_news", True)
    assert sync.sync_news().new_news == []
    assert news.get(sid, 1).read is True


def test_unwatched_and_deleted_news_are_removed(setup, fake, db):
    sync, news, sid = setup
    fake.add_news(1, 2, "A")
    fake.add_news(2, 3, "B")
    ProjectStore(db).set_setting(sid, 1, "watch_news", True)
    ProjectStore(db).set_setting(sid, 3, "watch_news", True)
    sync.sync_news()
    assert news.ids(sid) == {1, 2}
    del fake.news[1]  # Redmine で削除された
    assert sync.sync_news().changed_ids == {1}
    assert news.ids(sid) == {2}
    ProjectStore(db).set_setting(sid, 3, "watch_news", None)  # 監視をやめた(サーバーの既定はオフ)
    assert sync.sync_news().changed_ids == {2}
    assert news.ids(sid) == set()


def test_only_the_latest_page_is_checked_for_deletion(setup, fake, db):
    """全体の一覧は新しいものから NEWS_LIMIT 件だけ。そこより古いニュースは、消されたとはみなさない。"""
    sync, news, sid = setup
    ProjectStore(db).set_setting(sid, 1, "watch_news", True)
    fake.add_news(1, 2, "とても古い", created_on="2020-01-01T00:00:00Z")
    sync.sync_news()
    for i in range(NEWS_LIMIT):
        fake.add_news(100 + i, 3, f"ほかのプロジェクト {i}")
    sync.sync_news()
    assert 1 in news.ids(sid)


# --- API・ツリー ----------------------------------------------------------------------------
@pytest.fixture
def api(db, fake):
    from remi.server.api import RemiApi

    fake.add_project(1, "基幹")
    fake.add_project(2, "受注", parent=1)
    ctx = AppContext(db)
    sid = ctx.servers.save(Server(name="S", url=fake.base_url, my_user_id=ME), api_key="test-key").server_id
    ctx.projects.replace_all(sid, [{"id": 1, "name": "基幹", "identifier": "kikan"},
                                   {"id": 2, "name": "受注", "identifier": "juchu", "parent": {"id": 1, "name": "基幹"}}])
    ctx.projects.set_setting(sid, 1, "watch_news", True)
    news = ctx.news
    news.upsert(sid, {"id": 5, "project": {"id": 2}, "title": "読んだ", "author": {"id": 7, "name": "田中"},
                      "created_on": "2026-12-01T00:00:00Z"}, read=True)
    news.upsert(sid, {"id": 6, "project": {"id": 2}, "title": "リリース", "summary": "v1.2 の内容",
                      "description": "**太字** と #12", "author": {"id": 8, "name": "佐藤"},
                      "created_on": "2026-12-04T01:00:00Z"}, read=False)
    events = []
    ctx.bus.on(events.append)
    a = RemiApi(ctx, None)
    a.test_events = events
    a.test_sid = sid
    return a


def test_tree_shows_news_under_project(api):
    from test_types_doc import check

    tree = api.getTree()
    [root] = tree["servers"][0]["projects"]
    [child] = root["children"]
    assert root["news"] is None and root["newsUnread"] == 1  # 基幹にはニュースがない。畳んだときの印には、子の分も
    assert child["news"] == {"count": 2, "unread": 1}
    assert tree["servers"][0]["newsUnread"] == 1
    check("TreeNews", child["news"])
    check("TreeProject", child)
    check("TreeServer", tree["servers"][0])


def test_list_and_open_news(api):
    from test_types_doc import check

    sid = api.test_sid
    items = api.listNews(sid, 2)["news"]
    assert [(n["newsId"], n["unread"]) for n in items] == [(6, True), (5, False)]  # 新しいものから
    check("NewsSummary", items[0])
    assert [n["newsId"] for n in api.listNews(sid, 2, search="V1.2")["news"]] == [6]  # 概要も探す。大小を区別しない
    d = api.getNews(sid, 6)
    check("NewsData", d)
    assert d["breadcrumb"] == ["基幹", "受注"]
    assert d["url"].endswith("/news/6")
    assert "<strong>太字</strong>" in d["descriptionHtml"]
    assert api.ctx.news.get(sid, 6).read is True
    assert {"type": "newsChanged", "serverId": sid, "newsIds": [6], "source": "read"}.items() <= api.test_events[-1].items()


def test_mark_all_read_includes_news(api):
    sid = api.test_sid
    api.markAllRead(sid, 1)
    assert api.ctx.news.get(sid, 6).read is True


def test_mark_news_read_only_touches_news(api):
    sid = api.test_sid
    api.markNewsRead(sid, 2)
    assert api.ctx.news.get(sid, 6).read is True
    assert not any(e["type"] == "dataChanged" for e in api.test_events)


def test_server_dialog_saves_watch_news(api):
    sid = api.test_sid
    s = api.ctx.servers.get(sid)
    assert api._server_dict(s)["watchNews"] is False
    api.saveServer({"serverId": sid, "name": "S", "url": s.url, "textFormat": "common_mark", "pollInterval": 180,
                    "watchNews": True})
    assert api.ctx.servers.get(sid).watch_news is True
    assert api.getProjectSettings(sid, 2)["watch_news"] == {"value": None, "effective": True}


def test_take_pending_open_news(api):
    api.pending_open = [("open_news", 1, 6)]
    assert api.takePendingOpen() == {"serverId": 1, "newsId": 6}
    api.pending_open = [("open", 1, 3)]
    assert api.takePendingOpen() == {"serverId": 1, "issueId": 3}


# --- 通知 ----------------------------------------------------------------------------------
class FakeBackend:
    def __init__(self):
        self.shown = []
        self.removed_news = []

    def show(self, n, on_click):
        self.shown.append(n)
        self.on_click = on_click

    def remove_news(self, server_id, news_id):
        self.removed_news.append((server_id, news_id))


class FakeApi:
    open_issue = None
    open_news = None
    active = False


def item(nid, title="お知らせ", project=2):
    return {"news_id": nid, "project_id": project, "title": title, "summary": "概要です", "author_name": "佐藤"}


@pytest.fixture
def notifier(db):
    from remi.system.notifier import Notifier

    ctx = AppContext(db)
    ctx.settings.set("language", "ja")
    sid = ctx.servers.save(Server(name="S", url="http://s"), api_key="k").server_id
    ctx.projects.replace_all(sid, [{"id": 1, "name": "基幹"}, {"id": 2, "name": "受注", "parent": {"id": 1, "name": "基幹"}}])
    for nid in (1, 2, 3):
        ctx.news.upsert(sid, {"id": nid, "project": {"id": 2 if nid != 2 else 1}, "title": f"t{nid}"}, read=False)
    opened = []
    backend = FakeBackend()
    api = FakeApi()
    Notifier(ctx, api, lambda s, i: None, backend=backend, on_open_news=lambda s, n: opened.append((s, n)))
    return ctx, sid, backend, api, opened


def test_notifies_one_news_and_opens_it(notifier):
    ctx, sid, backend, api, opened = notifier
    ctx.bus.publish("newNews", serverId=sid, news=[item(1, "リリースのお知らせ")])
    [n] = backend.shown
    assert n.title == "📢 リリースのお知らせ"
    assert n.body == "受注のニュース · 佐藤\n概要です"
    assert n.news_id == 1 and n.tag() == ("1-n1", "s1") and n.url() == "remi://open?server=1&news=1"
    backend.on_click()
    assert opened == [(sid, 1)]


def test_aggregates_many_news(notifier):
    ctx, sid, backend, api, opened = notifier
    ctx.bus.publish("newNews", serverId=sid, news=[item(1, "A"), item(2, "B", project=1), item(3, "C")])
    [n] = backend.shown
    assert n.title == "📢 新しいニュース 3件"
    assert n.body.splitlines() == ["受注 · 基幹", "・C", "・B", "・A"]
    assert n.news_id == 3  # 押すと、いちばん新しいものを開く


def test_news_notification_respects_settings(notifier):
    ctx, sid, backend, api, opened = notifier
    ctx.projects.set_setting(sid, 1, "notify", False)  # プロジェクトの通知をオフ(子にも効く)
    ctx.bus.publish("newNews", serverId=sid, news=[item(1)])
    assert backend.shown == []
    ctx.projects.set_setting(sid, 1, "notify", None)
    api.active, api.open_news = True, (sid, 1)  # 表示中のニュース
    ctx.bus.publish("newNews", serverId=sid, news=[item(1)])
    assert backend.shown == []
    ctx.news.mark_read(sid, [3])  # すでに読んだ
    ctx.bus.publish("newNews", serverId=sid, news=[item(3)])
    assert backend.shown == []


def test_reading_news_removes_its_notification(notifier):
    ctx, sid, backend, api, opened = notifier
    ctx.bus.publish("newsChanged", serverId=sid, newsIds=[1, 3], source="read")
    assert backend.removed_news == [(sid, 1), (sid, 3)]


def test_open_url_for_news():
    from remi.system.notifier import open_news_url, open_url, parse_open_target, parse_open_url

    assert parse_open_target(open_news_url(1, 23)) == ("open_news", 1, 23)
    assert parse_open_target(open_url(1, 23)) == ("open", 1, 23)
    assert parse_open_url(open_news_url(1, 23)) is None  # チケットとしては開かない
    assert parse_open_target("remi://open?server=1&news=x") is None


def test_single_instance_accepts_open_news():
    from remi.system.single_instance import _valid

    assert _valid(("open_news", 1, 2))
    assert not _valid(("open_news", 0, 2)) and not _valid(("other", 1, 2))


def test_tray_counts_unread_news(db):
    from remi.system.tray import Tray

    ctx = AppContext(db)
    sid = ctx.servers.save(Server(name="S", url="http://s"), api_key="k").server_id
    ctx.projects.replace_all(sid, [{"id": 1, "name": "A"}])
    ctx.news.upsert(sid, {"id": 1, "project": {"id": 1}, "title": "t"}, read=False)
    tray = Tray(ctx, on_open=lambda: None, on_sync=lambda: None, on_quit=lambda: None, on_settings=lambda: None)
    assert tray.unread_total() == 0  # 監視していないプロジェクトのニュースは数えない
    ctx.projects.set_setting(sid, 1, "watch_news", True)
    assert tray.unread_total() == 1
