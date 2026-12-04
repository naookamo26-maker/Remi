"""画面(JavaScript)から呼べるAPI(設計書 §2.6)。

画面から呼べるのは @rpc を付けたメソッドだけ。引数と戻り値はJSONで表せる値にする。
エラーは RpcError(コード) で返し、文言は画面側で翻訳する。
主な戻り値の形は src/remi/web/js/types.js に書いてある。項目を変えたら types.js も直すこと
(tests/test_types_doc.py で一致を確認する)。
"""

from __future__ import annotations

import functools
import logging
import os
import re
import shutil
import sys
import threading
import time
import webbrowser
from collections.abc import Callable
from datetime import date
from typing import Any, Protocol

from remi import __version__
from remi.api.client import RedmineClient, interactive, normalize_url, same_server
from remi.api.errors import ErrorCode, RedmineError
from remi.api.probe import find_redmine_root, probe_server
from remi.context import AppContext
from remi.i18n import SUPPORTED_LANGUAGES, catalog, resolve_language
from remi.paths import attachment_cache_dir
from remi.render.details import DetailNames, describe_detail
from remi.render.markup import TEXT_FORMATS, RenderContext, render
from remi.render.schemes import link_schemes, scheme_of
from remi.server import issue_list
from remi.server.tree import build_tree
from remi.store.issues import DEFAULT_RELATIONS, REL_ASSIGNED, REL_AUTHORED, REL_GROUP, REL_WATCHING, RELATIONS
from remi.store.projects import PROJECT_STATUS_ACTIVE, SETTING_KEYS
from remi.store.servers import POLL_INTERVALS, Server
from remi.system.tabs import TabController

log = logging.getLogger(__name__)

PAGE_SIZE = 50
# 画面から変更できるグローバル設定と、その値の検証
SETTABLE: dict[str, Callable[[Any], bool]] = {
    "theme": lambda v: v in ("system", "light", "dark"),
    "language": lambda v: v == "system" or v in SUPPORTED_LANGUAGES,
    "notify_enabled": lambda v: isinstance(v, bool),
    "autostart": lambda v: isinstance(v, bool),
    "list_search": lambda v: isinstance(v, str) and len(v) <= 200,
    "list_status": lambda v: _valid_status_filter(v),
    "version_status": lambda v: _valid_status_filter(v),
    "list_filter": lambda v: _valid_list_filter(v),
    "list_sort": lambda v: _valid_sort(v),
    "list_presets": lambda v: issue_list.valid_presets(v),
    "unread_first": lambda v: isinstance(v, bool),
    "list_density": lambda v: v in ("standard", "compact"),
    "allow_external_images": lambda v: isinstance(v, bool),
    "mine_side": lambda v: v in ("right", "left"),
    "pane_sizes": lambda v: isinstance(v, list) and len(v) <= 3 and all(isinstance(x, int | float) for x in v),
    "tree_collapsed": lambda v: isinstance(v, list) and all(isinstance(x, str) for x in v),
    "redmine_open_in": lambda v: v in ("app", "browser", "tab"),  # app は別ウィンドウ
    "relation_filter": lambda v: v in RELATION_FILTERS,
    "issue_details_open": lambda v: isinstance(v, bool),
}
# 一覧の絞り込み(設計書 §5.1)
RELATION_FILTERS = {"all": 0, "assigned": REL_ASSIGNED, "watching": REL_WATCHING, "authored": REL_AUTHORED}
# 画面から変更できる項目(設計書 §6.2)。ヘッダの3項目と、「詳細」で出す項目。カスタムフィールドは "cf:<ID>"
EDITABLE = ("status_id", "assigned_to_id", "priority_id", "tracker_id", "category_id", "fixed_version_id",
            "parent_issue_id", "start_date", "due_date", "done_ratio", "estimated_hours")
_ID_FIELDS = ("status_id", "assigned_to_id", "priority_id", "tracker_id", "category_id", "fixed_version_id",
              "parent_issue_id")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# カスタムフィールドの定義を覚えておく時間
CUSTOM_FIELDS_TTL = 600
# トラッカーで使える標準項目(Redmine 側で非表示にした項目を出さないために使う)を覚えておく時間
TRACKER_FIELDS_TTL = 600
# 「詳細」で編集できるカスタムフィールドの形式。ほか(長文・リンク・添付など)は表示だけにする
CF_EDITABLE_FORMATS = ("string", "int", "float", "date", "bool", "list", "enumeration", "user", "version")
MEMBERS_TTL = 600
# 自分のロールと、ロールの権限を覚えておく時間(書き込みできるかの判定に使う)
PERMISSIONS_TTL = 600
# サーバーから取得したデータ(認証ユーザーの権限で見えるもの)と、その利用者の状態を持つテーブル。
# 接続先のURLや認証ユーザーが変わったら捨てる。project_settings は利用者の好みなので残す。
# 通知したコメントの記録(notified)も、別のサーバーの同じ番号のチケットの新着を通知しなくなるので捨てる。
SERVER_CACHE_TABLES = ("issues", "journals", "attachments", "read_state", "drafts", "projects", "masters",
                       "versions", "version_issues", "version_events", "notified", "news")
# サーバーごとに settings に持つ取得状況の記録(キーは「名前:サーバーID」)
SERVER_SETTING_KEYS = ("versions_seen_projects", "news_seen_projects", "last_metadata", "last_delete_check")
# 初期化の前に同期スレッドを止めるときの待ち時間。取得の通信は止めればすぐ終わる。
# 変更を送っている途中なら、その応答(読み取りのタイムアウトは30秒)を待つ
SYNC_STOP_TIMEOUT = 40.0
# 画面から添付できるファイルの大きさの上限(ローカルサーバーが受け取る上限。src/remi/server/http.py の UPLOAD_MAX と同じ)
UPLOAD_MAX = 50 * 1024 * 1024


def open_with_os(url: str) -> None:
    """URIを、OSでそのスキームに関連付けられたアプリで開く(Windows: ShellExecute)。"""
    if sys.platform == "win32":
        os.startfile(url)  # noqa: S606 - 開けるのは指定したスキームだけ(openUri で確かめる)
    else:
        webbrowser.open(url)


def _valid_change(key: str, v: Any) -> bool:
    """送信前の変更の値を確かめる(Redmineでも検証されるが、明らかにおかしいものはここで断る)。"""
    if key.startswith("cf:"):
        return key[3:].isdigit() and (v is None or isinstance(v, str)
                                      or (isinstance(v, list) and all(isinstance(x, str) for x in v)))
    if key not in EDITABLE:
        return False
    if key in _ID_FIELDS:
        return v is None or (isinstance(v, int) and not isinstance(v, bool) and v > 0)
    if key in ("start_date", "due_date"):
        return v is None or (isinstance(v, str) and bool(_DATE.match(v)))
    if key == "done_ratio":
        return isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 100
    if key == "estimated_hours":
        return v is None or (isinstance(v, int | float) and not isinstance(v, bool) and 0 <= v < 100000)
    return False


def _valid_status_filter(v: Any) -> bool:
    return issue_list.valid_status_filter(v)


def _valid_list_filter(v: Any) -> bool:
    return issue_list.valid_list_filter(v)


def _valid_sort(v: Any) -> bool:
    return issue_list.valid_sort(v)


def _valid_relations(v: Any) -> bool:
    """表示するチケット(プロジェクトごと)の値: 関係の重複のないリスト。空なら、何も表示しない。"""
    return isinstance(v, list) and len(set(v)) == len(v) and all(x in RELATIONS for x in v)


class RpcError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


class WindowController(Protocol):
    # Redmineをタブで開く窓口。タブにできない環境(Windows 以外・部品を作れなかったとき)は None
    tabs: TabController | None

    def show(self) -> None: ...
    def hide(self) -> None: ...
    def open_redmine(self, url: str) -> bool: ...
    def open_detached(self, url: str) -> bool: ...
    def window_action(self, window_id: int, action: str) -> None: ...
    def window_state(self, window_id: int) -> dict[str, Any] | None: ...
    def quit(self) -> None: ...
    def apply_theme(self, theme: str) -> None: ...


class NullWindow:
    """ウィンドウがない場合(ブラウザでの開発モード、テスト)。

    simulate_tabs なら、Redmineのタブをモデルだけで動かす(ページは表示しない。画面の操作の確認用)。
    """

    def __init__(self, simulate_tabs: bool = False) -> None:
        self.tabs: TabController | None = TabController() if simulate_tabs else None
        self.detached: list[str] = []
        self.window_states: dict[int, dict[str, Any]] = {}  # 切り離したウィンドウの操作行の状態(確認用)
        self.window_actions: list[tuple[int, str]] = []

    def window_action(self, window_id: int, action: str) -> None:
        self.window_actions.append((window_id, action))

    def window_state(self, window_id: int) -> dict[str, Any] | None:
        return self.window_states.get(window_id)

    def open_redmine(self, url: str) -> bool:
        return False

    def open_detached(self, url: str) -> bool:
        if self.tabs is None:
            return False
        self.detached.append(url)
        return True

    def show(self) -> None:
        pass

    def hide(self) -> None:
        pass

    def quit(self) -> None:
        pass

    def apply_theme(self, theme: str) -> None:
        pass


def rpc(fn: Callable) -> Callable:
    """画面から呼べる処理。Redmineへの通信は、人が待っているので、最小間隔を空けず背景の同期に先んじる(設計書 §2.4)。"""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        with interactive():
            return fn(*args, **kwargs)

    wrapper._rpc = True  # type: ignore[attr-defined]
    return wrapper


def _flags(flags: int) -> list[str]:
    out = []
    if flags & REL_ASSIGNED:
        out.append("group" if flags & REL_GROUP else "assigned")
    if flags & REL_WATCHING:
        out.append("watching")
    if flags & REL_AUTHORED:
        out.append("authored")
    return out


class RemiApi:
    def __init__(self, ctx: AppContext, sync=None, window: WindowController | None = None,
                 autostart: Callable[[bool], None] | None = None) -> None:
        self.ctx = ctx
        self.sync = sync
        self.window: WindowController = window or NullWindow()
        self.autostart = autostart
        # タブの変化を画面に知らせる(WebviewWindow は、自分で作る窓口に同じ通知をつなぐ)
        tabs = getattr(self.window, "tabs", None)
        if tabs is not None and tabs.on_changed is None:
            tabs.on_changed = lambda: self.ctx.bus.publish("tabsChanged", **tabs.snapshot())
        # 通知の判定に使う: 画面で開いているチケットと、ウィンドウがアクティブか
        self.open_issue: tuple[int, int] | None = None
        self.open_news: tuple[int, int] | None = None  # 画面で開いているニュース
        self.active = True
        # 通知を押して起動されたときに開くチケット・ニュース(画面が起動時に takePendingOpen で受け取る)。
        # ("open", サーバー, チケット) か ("open_news", サーバー, ニュース)
        self.pending_open: list[tuple[str, int, int]] = []
        self._flights: dict[tuple, threading.Lock] = {}  # 同じものを同時に取りに行かないための鍵(_once)
        self._members: dict[tuple[int, int], tuple[float, list[dict[str, Any]]]] = {}
        # server_id → (取得した時刻, 管理者か, project_id → ロールID)
        self._my_roles: dict[int, tuple[float, bool, dict[int, set[int]]]] = {}
        # (server_id, role_id) → (取得した時刻, 権限)
        self._role_perms: dict[tuple[int, int], tuple[float, set[str]]] = {}
        self._members_lock = threading.Lock()
        # server_id → (取得した時刻, カスタムフィールドの定義。管理者でなく取得できなければ None)
        self._custom_fields: dict[int, tuple[float, list[dict[str, Any]] | None]] = {}
        self._tracker_fields: dict[int, tuple[float, dict[int, set[str] | None]]] = {}
        # 送信の結果((server_id, issue_id) → 結果。送信中は None)。画面がイベント(noteFinished)を受け取り損ねた
        # (再接続・イベントのあふれ)ときに、getSendResult で問い合わせ直せるようにする
        self._sends: dict[tuple[int, int], dict[str, Any] | None] = {}
        self._sends_lock = threading.Lock()
        ctx.bus.on(self._on_event)
        # 更新の確認(Remi.exe のフォルダの SVN・Git。設計書 §2.5)。app.py が設定する。なければ確かめない
        self.updates = None

    def _on_event(self, event: dict[str, Any]) -> None:
        if event.get("type") == "noteFinished":
            key = (event.get("serverId"), event.get("issueId"))
            with self._sends_lock:
                if key in self._sends:
                    self._sends[key] = {"error": event.get("error"), "detail": event.get("detail") or "",
                                        "uploadTokens": list(event.get("uploadTokens") or [])}

    def methods(self) -> dict[str, Callable]:
        return {name: getattr(self, name) for name in dir(self)
                if not name.startswith("_") and getattr(getattr(self, name), "_rpc", False)}

    @property
    def lang(self) -> str:
        return resolve_language(self.ctx.settings.get("language"))

    # --- 起動 -------------------------------------------------------------------
    @rpc
    def bootstrap(self) -> dict[str, Any]:
        lang = self.lang
        return {
            "version": __version__,
            "lang": lang,
            "languages": SUPPORTED_LANGUAGES,
            "catalog": catalog(lang),
            "fallbackCatalog": catalog("en") if lang != "en" else {},
            "settings": self.getSettings(),
            "hasServers": bool(self.ctx.servers.list()),
            # 本文で自動リンクにするスキーム(src/remi/link_schemes.json)。画面は開く前の確認に使う
            "linkSchemes": [{"scheme": x.scheme, "confirm": x.confirm, "slashes": x.slashes}
                            for x in link_schemes()],
            # Redmineをタブで開けるか(設定の選択肢に出す)
            "tabsSupported": getattr(self.window, "tabs", None) is not None,
            # タブを使えなかった理由(Windows でタブにできなかったとき。設定の画面に出す)
            "tabsError": getattr(self.window, "tabs_error", None),
            # 添付できるファイルの大きさの上限(バイト。超えるものは、送る前に断る)
            "uploadMax": UPLOAD_MAX,
            # 更新があるか(画面の上部に帯を出す)
            "update": self.getUpdateState(),
        }

    # --- 設定 -------------------------------------------------------------------
    @rpc
    def getSettings(self) -> dict[str, Any]:  # noqa: N802
        return {k: self.ctx.settings.get(k) for k in SETTABLE}

    @rpc
    def setSetting(self, key: str, value: Any) -> dict[str, Any]:  # noqa: N802
        check = SETTABLE.get(key)
        if check is None or not check(value):
            raise RpcError("invalid_setting", key)
        self.ctx.settings.set(key, value)
        if key == "theme":
            self.window.apply_theme(value)
        elif key == "autostart" and self.autostart is not None:
            self.autostart(value)
        self.ctx.bus.publish("settingsChanged", key=key)
        return self.getSettings()

    # --- サーバー -----------------------------------------------------------------
    @staticmethod
    def _server_dict(s: Server) -> dict[str, Any]:
        return {
            "serverId": s.server_id, "name": s.name, "url": s.url, "enabled": s.enabled,
            "pollInterval": s.poll_interval, "notifyEnabled": s.notify_enabled, "textFormat": s.text_format,
            "proxyMode": s.proxy_mode, "proxyUrl": s.proxy_url, "myUserId": s.my_user_id, "myLogin": s.my_login,
            "myName": s.my_name, "lastError": s.last_error, "lastSyncedAt": s.last_synced_at,
            "watchVersions": s.watch_versions, "watchNews": s.watch_news,
        }

    @rpc
    def listServers(self) -> list[dict[str, Any]]:  # noqa: N802
        return [self._server_dict(s) for s in self.ctx.servers.list()]

    @rpc
    def testConnection(self, url: str, apiKey: str = "", proxyMode: str = "system",  # noqa: N802,N803
                       proxyUrl: str | None = None, serverId: int | None = None) -> dict[str, Any]:  # noqa: N803
        """接続テスト。編集時にキーを入力し直さなかった場合は、保存済みのキーを使う。"""
        if not apiKey and serverId:
            # 保存済みのキーは、登録したRedmineと同じ接続先にだけ送る(URLの打ち間違いで、別のサーバーへ送らない)
            existing = self.ctx.servers.get(serverId)
            try:
                same = existing is not None and same_server(existing.url, normalize_url(url))
            except RedmineError as e:
                raise RpcError(e.code.value) from e
            if not same:
                raise RpcError("key_required")
        key = apiKey or (self.ctx.servers.api_key(serverId) if serverId else None) or ""
        if not key:
            raise RpcError("unauthorized")
        try:
            # プロジェクトのURLなどが入力されたときは、Redmine のトップのアドレスを探す(見つかれば、url に入れて返す)
            root = find_redmine_root(url, key, proxy_mode=proxyMode, proxy_url=proxyUrl or None)
            client = RedmineClient(root, key, proxy_mode=proxyMode, proxy_url=proxyUrl or None)
        except RedmineError as e:
            raise RpcError(e.code.value, e.detail) from e
        try:
            r = probe_server(client)
        except RedmineError as e:
            raise RpcError(e.code.value, e.detail) from e
        finally:
            client.close()
        g = r.format_guess
        return {
            "url": client.base_url, "userId": r.user_id, "login": r.login, "name": r.name,
            "groupIds": r.group_ids, "assignedCount": r.assigned_count, "watchedCount": r.watched_count,
            "formatGuess": {"textFormat": g.text_format, "samples": g.samples} if g else None,
        }

    @rpc
    def saveServer(self, data: dict[str, Any]) -> dict[str, Any]:  # noqa: N802
        sid = data.get("serverId")
        existing = self.ctx.servers.get(sid) if sid else None
        if sid and existing is None:
            raise RpcError("not_found")
        name = str(data.get("name", "")).strip()
        try:
            url = normalize_url(str(data.get("url", "")))
        except RedmineError as e:
            raise RpcError(e.code.value) from e
        fmt = data.get("textFormat", "common_mark")
        try:
            poll = int(data.get("pollInterval", 180))
        except (TypeError, ValueError) as e:
            raise RpcError("invalid_input") from e
        proxy_mode = data.get("proxyMode", "system")
        if not name or fmt not in TEXT_FORMATS or poll not in POLL_INTERVALS or proxy_mode not in ("system", "manual"):
            raise RpcError("invalid_input")
        api_key = str(data.get("apiKey") or "").strip() or None
        if existing is None and not api_key:
            raise RpcError("unauthorized")
        if existing is not None and not api_key and not same_server(existing.url, url):
            # 接続先を別のサーバーに変えたら、キーも入れ直してもらう(前のサーバーのキーを、新しい接続先へ送らない)
            raise RpcError("key_required")
        if data.get("userId") is None and (existing is None or api_key):
            # 新しいキーは、接続テストで誰のキーかを確かめてから保存する(ユーザーの変更を見逃さないため)
            raise RpcError("not_tested")

        s = existing or Server(name=name, url=url, sort_order=self.ctx.servers.next_sort_order())
        user_id = int(data["userId"]) if data.get("userId") is not None else None
        url_changed = existing is not None and existing.url != url
        # 同じURLでも、別のユーザーのAPIキーに替えたら前のユーザーのデータ(プライベートノートなど)を見せない。
        # 同じユーザーのキーを替えただけなら残す。ユーザーIDは接続テストに成功したときだけ届く
        user_changed = existing is not None and user_id is not None and existing.my_user_id != user_id
        reset = url_changed or user_changed
        if reset and self.sync is not None:
            # 初期化の後に、動いている同期スレッドが前のデータを書き戻さないよう、先に止める。
            # 止まりきらなければ(書き込みの途中で時間がかかっている)、キャッシュを消さずに切り替えをやめる
            if not self.sync.stop_all(SYNC_STOP_TIMEOUT):
                self._servers_changed()
                raise RpcError("sync_busy")
        s.name, s.url, s.text_format, s.poll_interval = name, url, fmt, poll
        s.notify_enabled = bool(data.get("notifyEnabled", True))
        versions_changed = existing is not None and s.watch_versions != bool(data.get("watchVersions", False))
        s.watch_versions = bool(data.get("watchVersions", False))
        news_changed = existing is not None and s.watch_news != bool(data.get("watchNews", False))
        s.watch_news = bool(data.get("watchNews", False))
        s.enabled = bool(data.get("enabled", True))
        s.proxy_mode, s.proxy_url = proxy_mode, (data.get("proxyUrl") or None)
        if user_id is not None:
            s.my_user_id = user_id
            s.my_login = data.get("login")
            s.my_name = data.get("userName")
            s.my_group_ids = [int(x) for x in data.get("groupIds", [])]
        if reset:
            # 別のサーバー・別のユーザーになった: キャッシュを捨てて初回同期からやり直す
            s.initial_sync_done, s.last_sync_cursor, s.last_error, s.last_synced_at = False, None, None, None
        try:
            self.ctx.servers.save(s, api_key=api_key)
            if reset:
                self._clear_server_cache(s.server_id)
        finally:
            self._servers_changed()  # 止めた同期スレッドは、失敗しても必ず動かし直す
        if versions_changed and self.sync is not None:
            self.sync.sync_versions_now(s.server_id)  # マイルストーンの既定を変えたら、すぐ取得する(やめたときは、ツリーから消す)
            self.ctx.bus.publish("projectSettingsChanged", serverId=s.server_id)
        if news_changed and self.sync is not None:
            self.sync.sync_news_now(s.server_id)  # ニュースの監視の既定を変えたら、すぐ取得する(やめたときは消す)
            self.ctx.bus.publish("projectSettingsChanged", serverId=s.server_id)
        return self._server_dict(s)

    def _clear_server_cache(self, server_id: int) -> None:
        """サーバーから取得したデータを、データベース・画像キャッシュ・メモリから消す。"""
        with self.ctx.db.tx() as c:
            for table in SERVER_CACHE_TABLES:
                c.execute(f"DELETE FROM {table} WHERE server_id = ?", (server_id,))
            # このサーバーの取得状況の記録も捨てる(残すと、取り直したバージョンがすべて「作成」の変化になる)
            c.execute(f"DELETE FROM settings WHERE key IN ({', '.join('?' for _ in SERVER_SETTING_KEYS)})",
                      tuple(f"{k}:{server_id}" for k in SERVER_SETTING_KEYS))
        shutil.rmtree(attachment_cache_dir(server_id), ignore_errors=True)
        with self._members_lock:
            for key in [k for k in self._members if k[0] == server_id]:
                del self._members[key]
            for key in [k for k in self._role_perms if k[0] == server_id]:
                del self._role_perms[key]
            self._my_roles.pop(server_id, None)
            self._tracker_fields.pop(server_id, None)
            self._custom_fields.pop(server_id, None)  # 前のユーザー(管理者など)の権限で取得した定義
        if self.open_issue is not None and self.open_issue[0] == server_id:
            # 同期を動かし直したときに、前のユーザーで開いていたチケットを取りに行かない
            self.setOpenIssue(None, None)
        if self.open_news is not None and self.open_news[0] == server_id:
            self.open_news = None
        # 送信前の添付(LocalServer)と、開いている会話(画面)にも捨てさせる
        self.ctx.bus.publish("serverCacheCleared", serverId=server_id)

    @rpc
    def deleteServer(self, serverId: int) -> None:  # noqa: N802,N803
        if self.ctx.servers.get(serverId) is None:
            raise RpcError("not_found")
        self.ctx.servers.delete(serverId)
        self._servers_changed()

    @rpc
    def reorderServers(self, serverIds: list[int]) -> list[dict[str, Any]]:  # noqa: N802,N803
        """サーバーの並び順を変える(ツリー・設定のサーバー一覧のドラッグ&ドロップ)。serverIds は、すべてのサーバー
        (無効のものを含む)を新しい順に並べたもの。同期は止めない(並びだけの変更なので)。"""
        if not isinstance(serverIds, list) or not all(isinstance(x, int) and not isinstance(x, bool) for x in serverIds):
            raise RpcError("invalid_input", "serverIds")
        current = [s.server_id for s in self.ctx.servers.list()]
        if len(serverIds) != len(set(serverIds)) or set(serverIds) != set(current):
            # 並べ替えている間に、サーバーが追加・削除された: 画面に読み直させる
            raise RpcError("invalid_input", "serverIds")
        if serverIds != current:
            self.ctx.servers.reorder(serverIds)
            self.ctx.bus.publish("serversChanged")
        return self.listServers()

    def _servers_changed(self) -> None:
        if self.sync is not None:
            self.sync.restart()
        self.ctx.bus.publish("serversChanged")

    # --- ツリー・プロジェクト設定 -----------------------------------------------------
    @rpc
    def getTree(self) -> dict[str, Any]:  # noqa: N802
        return build_tree(self.ctx)

    @rpc
    def getProjectSettings(self, serverId: int, projectId: int) -> dict[str, Any]:  # noqa: N802,N803
        out = {}
        server = self.ctx.servers.get(serverId)
        for key in SETTING_KEYS:
            eff = self.ctx.projects.effective_setting(serverId, projectId, key)
            if eff is None and key == "notify":
                eff = bool(server and server.notify_enabled)
            out[key] = {"value": self.ctx.projects.get_setting(serverId, projectId, key), "effective": bool(eff)}
        own = self.ctx.projects.get_visible_relations(serverId, projectId)
        eff_rel = self.ctx.projects.visible_relations_map(serverId).get(
            projectId, server.visible_relations if server and server.visible_relations is not None else list(DEFAULT_RELATIONS))
        out["visible_relations"] = {"value": own, "effective": [r for r in RELATIONS if r in eff_rel]}
        p = self.ctx.projects.get(serverId, projectId)
        out["url"] = f"{server.url}/projects/{p.identifier or p.project_id}" if server and p else None
        return out

    @rpc
    def setProjectSetting(self, serverId: int, projectId: int, key: str, value: Any) -> dict[str, Any]:  # noqa: N802,N803
        """プロジェクト単位の設定。None は親から継承する。visible_relations は関係のリスト、ほかは真偽値。"""
        if key == "visible_relations":
            if value is not None and not _valid_relations(value):
                raise RpcError("invalid_setting", key)
            before = self._authored_projects(serverId)
            self.ctx.projects.set_visible_relations(
                serverId, projectId, None if value is None else [r for r in RELATIONS if r in value])
            self._refetch_if_authored_gained(serverId, before)
            self.ctx.bus.publish("projectSettingsChanged", serverId=serverId)
            return self.getProjectSettings(serverId, projectId)
        if key not in SETTING_KEYS or value not in (None, True, False):
            raise RpcError("invalid_setting", key)
        self.ctx.projects.set_setting(serverId, projectId, key, value)
        if key == "watch_versions" and self.sync is not None:
            self.sync.sync_versions_now(serverId)  # バージョンをすぐ取得する(やめたときは、ツリーから消す)
        if key == "watch_news" and self.sync is not None:
            self.sync.sync_news_now(serverId)  # ニュースをすぐ取得する(やめたときは、ツリーから消す)
        self.ctx.bus.publish("projectSettingsChanged", serverId=serverId)
        return self.getProjectSettings(serverId, projectId)

    def _authored_projects(self, server_id: int) -> set[int]:
        """「表示するチケット」に「自分が作成」を含む(作成したチケットを取得する)プロジェクトのID。"""
        server = self.ctx.servers.get(server_id)
        return self.ctx.projects.projects_showing(server_id, "authored", server.visible_relations if server else None)

    def _refetch_if_authored_gained(self, server_id: int, before: set[int]) -> None:
        """「自分が作成」を表示するプロジェクトが増えたら、作成したチケットを取得するため、初回同期からやり直す。"""
        if self.sync is not None and self._authored_projects(server_id) - before:
            self.ctx.servers.update_fields(server_id, initial_sync_done=False)
            self.sync.restart()

    @rpc
    def setServerSetting(self, serverId: int, key: str, value: Any) -> None:  # noqa: N802,N803
        """サーバーごとの表示の設定。show_all_projects: チケットのないプロジェクトもツリーに表示するか。
        visible_relations: 表示するチケットの既定(None はすべて。プロジェクトで設定していなければこれを使う)。
        """
        if self.ctx.servers.get(serverId) is None:
            raise RpcError("not_found")
        if key == "show_all_projects" and isinstance(value, bool):
            self.ctx.servers.update_fields(serverId, show_all_projects=value)
        elif key == "visible_relations" and (value is None or _valid_relations(value)):
            before = self._authored_projects(serverId)
            self.ctx.servers.update_fields(
                serverId, visible_relations=None if value is None else [r for r in RELATIONS if r in value])
            self._refetch_if_authored_gained(serverId, before)
        else:
            raise RpcError("invalid_setting", key)
        self.ctx.bus.publish("projectSettingsChanged", serverId=serverId)

    # --- 一覧 ---------------------------------------------------------------------
    @rpc
    def listIssues(self, serverId: int | None = None, projectId: int | None = None,  # noqa: N802,N803
                   unreadOnly: bool = False, search: str = "", relation: str = "all",  # noqa: N803
                   versionId: int | None = None,  # noqa: N803
                   statusMode: str | None = None, statuses: list[str] | None = None,  # noqa: N803
                   trackers: list[str] | None = None, priorities: list[str] | None = None,
                   assignees: list[str] | None = None, due: list[str] | None = None,
                   sort: str = "updated", desc: bool = True) -> dict[str, Any]:
        """一覧。versionId を渡すと、そのバージョンのチケットをすべて出す(表示するチケット・関係の絞り込みは使わない)。

        statusMode(open=未完了 / closed=クローズ済み / all)・statuses(個別のステータス名。あれば statusMode は使わない)・
        trackers・priorities・assignees(自分は "@me"、未割り当ては "@none")・due(overdue / week / none)で絞り込み、
        sort(updated / number / subject / status / tracker / priority / due)と desc で並べ替える。
        statusMode を省くと、チケット一覧は open、バージョンは all。
        返す値: issues・total(件数)・facets(絞り込みの選択肢と件数)・scopeTotal(0件のとき、条件を当てる前の件数)。
        """
        version = versionId is not None
        cond = issue_list.Conditions(
            status_mode=statusMode or ("all" if version else "open"), statuses=list(statuses or []),
            trackers=list(trackers or []), priorities=list(priorities or []), assignees=list(assignees or []),
            due=list(due or []), sort=sort, desc=bool(desc))
        if (cond.status_mode not in issue_list.STATUS_MODES or sort not in issue_list.SORT_KEYS
                or not all(isinstance(x, str) for x in (*cond.statuses, *cond.trackers, *cond.priorities, *cond.assignees))
                or any(x not in issue_list.DUE_KEYS for x in cond.due)):
            raise RpcError("invalid_input", "conditions")
        if version:
            if serverId is None or self.ctx.versions.get(serverId, versionId) is None:
                raise RpcError("not_found")
            rows = self.ctx.issues.list_issues([serverId], search=search, version_id=versionId)
            res = self._issue_summaries(rows, cond, version=True)
            if not res["issues"]:
                res["scopeTotal"] = len(self.ctx.issues.list_issues([serverId], version_id=versionId))
            return res
        server_ids = [serverId] if serverId else [s.server_id for s in self.ctx.servers.list(enabled_only=True)]
        project_ids = None
        if serverId and projectId:
            project_ids = {projectId} | self.ctx.projects.descendants(serverId, projectId)
        if relation not in RELATION_FILTERS:
            raise RpcError("invalid_input", "relation")
        # プロジェクトごとの表示するチケットと、絞り込みボタンの選択。ツリーの件数・未読数とトレイの未読数も
        # 同じもので数える。クローズ済み(監視対象外)も取り出して、ステータスの絞り込みで出し分ける
        scope = self.ctx.relation_scope(relation)
        rows = self.ctx.issues.list_issues(server_ids, project_ids, include_unmonitored=True,
                                           unread_only=unreadOnly, search=search, relations=scope)
        res = self._issue_summaries(rows, cond, unread_only=unreadOnly)
        if not res["issues"]:
            # 検索・関係・ステータス・属性を当てる前に、表示できるチケットがあるか(「条件に一致するものがない」の判定)
            every = self.ctx.issues.list_issues(server_ids, project_ids, include_unmonitored=True,
                                                unread_only=unreadOnly, relations=self.ctx.relation_scope("all"))
            res["scopeTotal"] = len(self._issue_summaries(every, issue_list.Conditions(status_mode="all"),
                                                          unread_only=unreadOnly)["issues"])
        return res

    def _issue_summaries(self, rows, cond: issue_list.Conditions, version: bool = False,
                         unread_only: bool = False) -> dict[str, Any]:
        names: dict[int, dict[str, Any]] = {}
        base = []
        today = date.today()
        for r in rows:
            n = names.get(r.server_id)
            if n is None:
                masters = self.ctx.masters
                n = names[r.server_id] = {
                    "status": masters.names(r.server_id, "status"),
                    "tracker": masters.names(r.server_id, "tracker"),
                    "priority": masters.names(r.server_id, "priority"),
                    "pos": {k: {i: e.get("position", issue_list.POSITION_UNKNOWN)
                                for i, e in masters.extras(r.server_id, k).items()}
                            for k in ("status", "tracker", "priority")},
                    "closed": masters.closed_status_ids(r.server_id),
                    "server": (self.ctx.servers.get(r.server_id) or Server(name="", url="")).name,
                }
            closed = r.status_id in n["closed"]
            if not version and (not r.relation_flags or (not r.monitored and not closed)):
                continue  # 自分と関係ない(バージョンで見ているだけの)チケットと、関係が外れた未完了チケットは出さない
            # クローズ済み(監視対象外)は、未読数の対象外(ツリー・トレイ・「すべて既読にする」と同じ)。
            # 自分と関係ないチケット(バージョンで見ているもの)も、未読として数えない
            unread = r.unread if r.relation_flags and r.monitored else 0
            if unread_only and not unread:
                continue
            state = issue_list.due_state(r.due_date, closed, today)
            base.append({
                "serverId": r.server_id, "serverName": n["server"], "issueId": r.issue_id,
                "projectId": r.project_id, "subject": r.subject,
                "status": n["status"].get(r.status_id, ""), "closed": closed,
                "tracker": n["tracker"].get(r.tracker_id, ""), "priority": n["priority"].get(r.priority_id, ""),
                "dueDate": r.due_date, "overdue": state == "overdue", "dueState": state,
                "assignee": r.assigned_to_name, "updatedOn": r.updated_on,
                "unread": unread,
                # 「未読に戻す」ができるか: 未読として数えるチケットで、自分以外のコメントがあり、いま未読でない
                "canMarkUnread": bool(r.relation_flags and r.monitored and r.others_note and not unread),
                "relations": _flags(r.relation_flags), "monitored": r.monitored,
                "lastNoteUser": r.last_note_user, "lastNote": (r.last_note or "")[:120].replace("\n", " "),
                "_pos": {"status": n["pos"]["status"].get(r.status_id, issue_list.POSITION_UNKNOWN),
                         "tracker": n["pos"]["tracker"].get(r.tracker_id, issue_list.POSITION_UNKNOWN),
                         "priority": n["pos"]["priority"].get(r.priority_id, issue_list.POSITION_UNKNOWN)},
            })
        facets = issue_list.facets(base, cond)
        out = issue_list.sort_items([i for i in base if issue_list.matches(i, cond)], cond)
        # バージョンのチケットは自分と関係ないものも含み、未読として数えないので、未読を上にしない
        if not version and self.ctx.settings.get("unread_first"):
            out.sort(key=lambda x: 0 if x["unread"] else 1)  # 安定ソートなので、選んだ並びは保たれる
        for i in out:
            del i["_pos"]
        return {"issues": out, "total": len(out), "facets": facets}

    # --- ロードマップ(バージョン) ---------------------------------------------------
    @rpc
    def getVersion(self, serverId: int, versionId: int, markRead: bool = True) -> dict[str, Any]:  # noqa: N802,N803
        """バージョンの概要と変化の記録。markRead なら、変化を見たことにする(ツリーの印を消す)。"""
        server = self.ctx.servers.get(serverId)
        v = self.ctx.versions.get(serverId, versionId)
        if server is None or v is None:
            raise RpcError("not_found")
        read_before = v.read_event_id
        done, total = self.ctx.versions.progress(serverId).get(versionId, (0, 0))
        crumbs = [p.name for p in (self.ctx.projects.get(serverId, pid) for pid in
                  reversed([v.project_id, *self.ctx.projects.ancestors(serverId, v.project_id)])) if p]
        events = [{
            "eventId": e.event_id, "kind": e.kind, "issueId": e.issue_id, "subject": e.subject,
            "oldValue": e.old_value, "newValue": e.new_value, "createdAt": e.created_at,
            "unread": e.event_id > read_before,
        } for e in self.ctx.versions.events(serverId, versionId)]
        if markRead and any(e["unread"] for e in events):
            self.ctx.versions.mark_read(serverId, versionId)
            self.ctx.bus.publish("versionsChanged", serverId=serverId, versionIds=[versionId], source="read")
        return {
            "serverId": serverId, "versionId": versionId, "name": v.name, "status": v.status,
            "dueDate": v.due_date, "description": v.description or "", "projectId": v.project_id,
            "breadcrumb": crumbs, "done": done, "total": total,
            "url": f"{server.url}/versions/{versionId}", "events": events, "synced": v.issues_synced,
        }

    @rpc
    def fetchVersion(self, serverId: int, versionId: int) -> dict[str, Any]:  # noqa: N802,N803
        """画面で開いたバージョンのチケットを取得する(終了したバージョンは、開いたときに初めて取得する)。
        まだ取得していないものと終了したものだけを取りに行く(未完了で取得済みのものは定期的な確認に任せる)。"""
        v = self.ctx.versions.get(serverId, versionId)
        if v is None:
            raise RpcError("not_found")
        started = False
        if (v.closed or not v.issues_synced) and self.sync is not None:
            started = self.sync.fetch_version(serverId, versionId)
        return {"started": started}

    # --- 会話 ---------------------------------------------------------------------
    def _render_ctx(self, server: Server, issue_id: int) -> RenderContext:
        atts = {a.filename.lower(): a.attachment_id for a in self.ctx.issues.attachments(server.server_id, issue_id)}
        row = self.ctx.issues.get(server.server_id, issue_id)
        proj = self.ctx.projects.get(server.server_id, row.project_id) if row else None
        return RenderContext(
            server_id=server.server_id, server_url=server.url, text_format=server.text_format, attachments=atts,
            my_login=server.my_login, project_identifier=proj.identifier if proj else None,
            allow_external_images=bool(self.ctx.settings.get("allow_external_images")),
            user_names=self.ctx.masters.names(server.server_id, "user"),
        )

    def _detail_names(self, server_id: int) -> DetailNames:
        m = self.ctx.masters
        return DetailNames(
            status=m.names(server_id, "status"), user=m.names(server_id, "user"),
            priority=m.names(server_id, "priority"), tracker=m.names(server_id, "tracker"),
            project={p.project_id: p.name for p in self.ctx.projects.list(server_id)},
            # ウォッチしているバージョンの名前を優先する(名前が変わっていれば新しい名前)
            version={**m.names(server_id, "version"),
                     **{v.version_id: v.name for v in self.ctx.versions.list(server_id)}},
            category=m.names(server_id, "category"),
            custom_field=m.names(server_id, "custom_field"),
            custom_field_defs={cid: e for cid, e in m.extras(server_id, "custom_field").items() if e.get("field_format")},
        )

    @rpc
    def getConversation(self, serverId: int, issueId: int, limit: int = PAGE_SIZE,  # noqa: N802,N803
                        markRead: bool = True) -> dict[str, Any]:  # noqa: N803
        server = self.ctx.servers.get(serverId)
        row = self.ctx.issues.get(serverId, issueId)
        if server is None or row is None:
            raise RpcError("not_found")
        lang = self.lang
        rctx = self._render_ctx(server, issueId)
        names = self._detail_names(serverId)
        last_read = self.ctx.issues.last_read(serverId, issueId)
        total = self.ctx.issues.journal_count(serverId, issueId)
        journals = self.ctx.issues.journals(serverId, issueId, limit=max(1, min(int(limit), 1000)))
        atts = {a.attachment_id: a for a in self.ctx.issues.attachments(serverId, issueId)}
        items = []
        for j in journals:
            details = [describe_detail(d, names, lang) for d in j.details]
            for d in details:
                a = atts.get(d.get("attachmentId") or -1)
                if a is not None:
                    d["url"] = f"/attachments/{serverId}/{a.attachment_id}"
                    d["isImage"] = (a.content_type or "").startswith("image/") and a.content_type != "image/svg+xml"
                    d["filesize"] = a.filesize
            items.append({
                "journalId": j.journal_id, "userId": j.user_id, "userName": j.user_name, "notes": j.notes,
                "mine": j.user_id is not None and j.user_id == server.my_user_id,
                "private": j.private_notes, "createdOn": j.created_on,
                "html": render(j.notes, rctx) if j.notes else "", "details": details,
                "unread": bool(j.notes) and j.journal_id > last_read and j.user_id != server.my_user_id,
            })
        project = self.ctx.projects.get(serverId, row.project_id)
        crumbs = []
        if project:
            for pid in reversed([project.project_id, *self.ctx.projects.ancestors(serverId, project.project_id)]):
                p = self.ctx.projects.get(serverId, pid)
                if p:
                    crumbs.append(p.name)
        draft, draft_private, draft_failed = self.ctx.issues.get_draft(serverId, issueId)
        m = self.ctx.masters
        result = {
            "serverId": serverId, "serverName": server.name, "issueId": issueId, "subject": row.subject,
            "projectId": row.project_id,
            "url": server.issue_url(issueId), "breadcrumb": crumbs,
            "tracker": m.names(serverId, "tracker").get(row.tracker_id or -1, ""),
            "status": m.names(serverId, "status").get(row.status_id or -1, ""),
            "closed": row.status_id in m.closed_status_ids(serverId),
            "priority": m.names(serverId, "priority").get(row.priority_id or -1, ""),
            "assignee": row.assigned_to_name, "author": row.author_name, "authorId": row.author_id,
            "statusId": row.status_id, "priorityId": row.priority_id, "assignedToId": row.assigned_to_id,
            "relations": _flags(row.relation_flags), "watching": bool(row.relation_flags & REL_WATCHING),
            "createdOn": row.created_on, "updatedOn": row.updated_on,
            "descriptionHtml": render(row.description, rctx) if row.description else "",
            "journals": items, "total": total, "hasMore": total > len(journals),
            "lastReadJournalId": last_read, "journalsSynced": bool(row.journals_synced_on),
            "textFormat": server.text_format, "myUserId": server.my_user_id,
            "draft": {"body": draft, "private": draft_private, "failed": draft_failed is not None},
        }
        if markRead:
            self.ctx.issues.mark_opened(serverId, issueId)
            if self.ctx.issues.unread_count(serverId, issueId):
                self.ctx.issues.mark_read(serverId, issueId)
                self.ctx.bus.publish("dataChanged", serverId=serverId, issueIds=[issueId], source="read")
        return result

    @rpc
    def checkIssueExists(self, serverId: int, issueId: int) -> dict[str, bool]:  # noqa: N802,N803
        """Redmineにそのチケットがあるか。404(削除された・存在しない)だけ False にする。
        権限がない(403)・つながらないなど、分からないときは True(呼び出し側は、Redmineのページを開いて確かめてもらう)。"""
        try:
            self._client(serverId).issue(int(issueId))
        except RedmineError as e:
            return {"exists": e.code != ErrorCode.NOT_FOUND}
        except RpcError:
            raise
        except Exception:  # noqa: BLE001 - 確かめられなければ、あるものとして扱う
            log.info("checkIssueExists failed for %s/%s", serverId, issueId, exc_info=True)
        return {"exists": True}

    @rpc
    def takePendingOpen(self) -> dict[str, int] | None:  # noqa: N802
        """通知を押して起動されたときに開くチケット({serverId, issueId})かニュース({serverId, newsId})。
        画面が起動時に1回だけ受け取る。"""
        if not self.pending_open:
            return None
        kind, server_id, target_id = self.pending_open[-1]
        self.pending_open.clear()
        return {"serverId": server_id, "issueId" if kind == "open" else "newsId": target_id}

    @rpc
    def setOpenIssue(self, serverId: int | None, issueId: int | None) -> None:  # noqa: N802,N803
        self.open_issue = (serverId, issueId) if serverId and issueId else None
        if self.sync is not None:
            self.sync.set_open_issue(serverId, issueId)

    @rpc
    def markRead(self, serverId: int, issueId: int) -> None:  # noqa: N802,N803
        self.ctx.issues.mark_read(serverId, issueId)
        self.ctx.bus.publish("dataChanged", serverId=serverId, issueIds=[issueId], source="read")

    @rpc
    def markUnread(self, serverId: int, issueId: int) -> bool:  # noqa: N802,N803
        """自分以外の最後のコメントから未読にする。戻せなかった(自分以外のコメントがない)ら False。"""
        if not self.ctx.issues.mark_unread(serverId, issueId):
            return False
        self.ctx.bus.publish("dataChanged", serverId=serverId, issueIds=[issueId], source="read")
        return True

    @rpc
    def markAllRead(self, serverId: int | None = None, projectId: int | None = None) -> None:  # noqa: N802,N803
        """すべて既読にする。チケットのコメントと、同じ範囲のニュース。"""
        sids = [serverId] if serverId else [s.server_id for s in self.ctx.servers.list(enabled_only=True)]
        for sid in sids:
            ids = None
            if projectId:
                ids = {projectId} | self.ctx.projects.descendants(sid, projectId)
            self.ctx.issues.mark_all_read(sid, ids)
            self.ctx.bus.publish("dataChanged", serverId=sid, issueIds=[], source="read")
            read = self.ctx.news.mark_read(sid, project_ids=ids)
            if read:
                self.ctx.bus.publish("newsChanged", serverId=sid, newsIds=read, source="read")

    # --- ニュース(設計書 §5.6) ----------------------------------------------------------
    def _crumbs(self, server_id: int, project_id: int) -> list[str]:
        """プロジェクトの階層の名前(上から)。"""
        return [p.name for p in (self.ctx.projects.get(server_id, pid) for pid in
                reversed([project_id, *self.ctx.projects.ancestors(server_id, project_id)])) if p]

    @rpc
    def listNews(self, serverId: int, projectId: int, search: str = "") -> dict[str, Any]:  # noqa: N802,N803
        """プロジェクトのニュース(新しいものから)。検索語は、題名・概要に含むもの(大文字・小文字を区別しない)。"""
        q = (search or "").strip().casefold()
        items = [{
            "serverId": serverId, "newsId": n.news_id, "projectId": n.project_id, "title": n.title,
            "summary": n.summary or "", "authorName": n.author_name or "", "createdOn": n.created_on,
            "unread": not n.read,
        } for n in self.ctx.news.list(serverId, {projectId})
            if not q or q in n.title.casefold() or q in (n.summary or "").casefold()]
        return {"news": items, "total": len(items)}

    @rpc
    def getNews(self, serverId: int, newsId: int, markRead: bool = True) -> dict[str, Any]:  # noqa: N802,N803
        """ニュースの本文。markRead なら既読にする(ツリーの印・通知を消す)。"""
        server = self.ctx.servers.get(serverId)
        n = self.ctx.news.get(serverId, newsId)
        if server is None or n is None:
            raise RpcError("not_found")
        p = self.ctx.projects.get(serverId, n.project_id)
        rctx = RenderContext(
            server_id=serverId, server_url=server.url, text_format=server.text_format,
            my_login=server.my_login, project_identifier=p.identifier if p else None,
            allow_external_images=bool(self.ctx.settings.get("allow_external_images")),
            user_names=self.ctx.masters.names(serverId, "user"))
        if markRead and not n.read:
            self.ctx.news.mark_read(serverId, [newsId])
            self.ctx.bus.publish("newsChanged", serverId=serverId, newsIds=[newsId], source="read")
        return {
            "serverId": serverId, "newsId": newsId, "projectId": n.project_id, "title": n.title,
            "summary": n.summary or "", "authorName": n.author_name or "", "createdOn": n.created_on,
            "descriptionHtml": render(n.description, rctx) if n.description else "",
            "breadcrumb": self._crumbs(serverId, n.project_id), "url": f"{server.url}/news/{newsId}",
            "unread": not n.read,
        }

    @rpc
    def markNewsRead(self, serverId: int, projectId: int) -> None:  # noqa: N802,N803
        """プロジェクトのニュースを、すべて既読にする(ツリーの「ニュース」の右クリック。チケットは変えない)。"""
        read = self.ctx.news.mark_read(serverId, project_ids={projectId})
        if read:
            self.ctx.bus.publish("newsChanged", serverId=serverId, newsIds=read, source="read")

    @rpc
    def setOpenNews(self, serverId: int | None, newsId: int | None) -> None:  # noqa: N802,N803
        """画面で開いているニュース(表示中のニュースは通知しない)。"""
        self.open_news = (serverId, newsId) if serverId and newsId else None

    # --- 投稿・下書き ------------------------------------------------------------------
    @rpc
    def preview(self, serverId: int, issueId: int, text: str,  # noqa: N803
                pending: list[dict[str, Any]] | None = None) -> str:
        """入力中の本文のプレビュー。pending は送信前の添付 [{filename, id}](画像を表示するため)。"""
        server = self.ctx.servers.get(serverId)
        if server is None:
            raise RpcError("not_found")
        rctx = self._render_ctx(server, issueId)
        rctx.pending = {str(p["filename"]).lower(): f"/pending/{int(p['id'])}" for p in (pending or [])}
        return render(text, rctx)

    @rpc
    def saveDraft(self, serverId: int, issueId: int, body: str, private: bool = False) -> None:  # noqa: N802,N803
        self.ctx.issues.save_draft(serverId, issueId, body, private)

    @rpc
    def postNote(self, serverId: int, issueId: int, body: str = "", private: bool = False,  # noqa: N802,N803
                 changes: dict[str, Any] | None = None, uploads: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """コメント・項目の変更・添付をまとめて送る。結果は noteFinished イベントで届く。

        失敗してもコメントは下書きとして残る(設計書 §6)。
        """
        changes = dict(changes or {})
        if any(not _valid_change(k, v) for k, v in changes.items()):
            raise RpcError("invalid_input", "changes")
        ups = []
        for u in uploads or []:
            if not isinstance(u, dict) or not u.get("token") or not u.get("filename"):
                raise RpcError("invalid_input", "uploads")
            ups.append({"token": str(u["token"]), "filename": str(u["filename"]),
                        "content_type": u.get("contentType") or u.get("content_type")})
        if not body.strip() and not changes and not ups:
            raise RpcError("unprocessable", "empty")
        if body.strip():
            self.ctx.issues.save_draft(serverId, issueId, body, private)
        with self._sends_lock:
            self._sends[(serverId, issueId)] = None  # 送信中(結果は noteFinished で届く)
        if self.sync is None or not self.sync.post_note(serverId, issueId, body if body.strip() else "",
                                                        private, changes, ups):
            if body.strip():
                self.ctx.issues.save_draft(serverId, issueId, body, private, failed=True, error="connection_failed")
            with self._sends_lock:
                self._sends.pop((serverId, issueId), None)
            raise RpcError("connection_failed")
        return {"accepted": True}

    @rpc
    def getSendResult(self, serverId: int, issueId: int) -> dict[str, Any]:  # noqa: N802,N803
        """送信の状態。pending: まだ送っている。result: 終わった送信の結果(noteFinished と同じ error・detail・uploadTokens)。
        画面がイベントを受け取り損ねた(再接続など)ときに、送信中の表示を終わらせるために使う。"""
        with self._sends_lock:
            key = (serverId, issueId)
            if key not in self._sends:
                return {"pending": False, "result": None}
            result = self._sends[key]
            if result is not None:
                del self._sends[key]  # 受け取ったら、もう要らない
        return {"pending": result is None, "result": result}

    @rpc
    def editNote(self, serverId: int, issueId: int, journalId: int, notes: str,  # noqa: N802,N803
                 private: bool | None = None) -> None:
        """コメントを書き換える。notes を空にすると削除する(項目の変更も行った更新なら、本文だけが消える)。
        できるかはRedmineが判断する(権限がなければ forbidden)。終わったら、チケットを取り直す。
        """
        if not isinstance(notes, str) or (private is not None and not isinstance(private, bool)):
            raise RpcError("invalid_input")
        if not any(j.journal_id == journalId for j in self.ctx.issues.journals(serverId, issueId)):
            raise RpcError("not_found")
        try:
            self._client(serverId).update_journal(journalId, notes, private)
        except RedmineError as e:
            raise RpcError(e.code.value, e.detail) from e
        self._refetch(serverId, issueId)

    @rpc
    def deleteAttachment(self, serverId: int, issueId: int, attachmentId: int) -> None:  # noqa: N802,N803
        """添付ファイルを削除する(Redmineでは、チケットを編集できる人だけが削除できる)。"""
        a = self.ctx.issues.get_attachment(serverId, attachmentId)
        if a is None or a.issue_id != issueId:
            raise RpcError("not_found")
        try:
            self._client(serverId).delete_attachment(attachmentId)
        except RedmineError as e:
            raise RpcError(e.code.value, e.detail) from e
        self._refetch(serverId, issueId)

    def _refetch(self, server_id: int, issue_id: int) -> None:
        """変更したチケットを、同期スレッドに(コメントごと)取り直させる。結果は dataChanged で画面に届く。"""
        if self.sync is not None:
            self.sync.refetch_issue(server_id, issue_id)

    # --- 編集(設計書 §6.2) -------------------------------------------------------------
    def _client(self, server_id: int):
        client = self.sync.client(server_id) if self.sync is not None else None
        if client is None:
            raise RpcError("connection_failed")
        return client

    def _cache_get(self, cache: dict, key: Any, ttl: float) -> tuple | None:
        """キャッシュ(先頭が取得時刻のタプル)に、有効期間内のものがあれば返す。"""
        with self._members_lock:
            hit = cache.get(key)
        return hit if hit and time.monotonic() - hit[0] < ttl else None

    def _once(self, *key: Any) -> threading.Lock:
        """同じものを同時に取りに行かないための鍵。画面が同時に呼ぶ処理(「詳細」と編集の選択肢)が、
        同じ定義を2回ずつ取得しないようにする。取りに行く前に、取り終わっていないか(キャッシュ)を確かめ直すこと。"""
        with self._members_lock:
            return self._flights.setdefault(key, threading.Lock())

    def _members_of(self, server_id: int, project_id: int) -> list[dict[str, Any]]:
        key = (server_id, project_id)
        hit = self._cache_get(self._members, key, MEMBERS_TTL)
        if hit:
            return hit[1]
        with self._once("members", key):
            hit = self._cache_get(self._members, key, MEMBERS_TTL)
            if hit:
                return hit[1]
            return self._load_members(server_id, project_id, key)

    def _load_members(self, server_id: int, project_id: int, key: tuple[int, int]) -> list[dict[str, Any]]:
        out: dict[int, dict[str, Any]] = {}
        for m in self._client(server_id).memberships(project_id):
            ref = m.get("user") or m.get("group")
            if ref and ref.get("id") is not None:
                out[int(ref["id"])] = {"id": int(ref["id"]), "name": ref.get("name", ""), "group": "group" in m}
                self.ctx.masters.remember(server_id, "user", ref.get("id"), ref.get("name"))
        members = sorted(out.values(), key=lambda x: (x["group"], x["name"]))
        with self._members_lock:
            self._members[key] = (time.monotonic(), members)
        return members

    def _my_project_roles(self, server_id: int) -> tuple[bool, dict[int, set[int]]]:
        """自分が管理者か と、プロジェクトごとの自分のロール(グループ経由を含む)。"""
        hit = self._cache_get(self._my_roles, server_id, PERMISSIONS_TTL)
        if hit:
            return hit[1], hit[2]
        with self._once("my_roles", server_id):
            hit = self._cache_get(self._my_roles, server_id, PERMISSIONS_TTL)
            if hit:
                return hit[1], hit[2]
            return self._load_my_roles(server_id)

    def _load_my_roles(self, server_id: int) -> tuple[bool, dict[int, set[int]]]:
        u = self._client(server_id).current_user()
        roles: dict[int, set[int]] = {}
        for m in u.get("memberships") or []:
            pid = (m.get("project") or {}).get("id")
            if pid is not None:
                roles.setdefault(int(pid), set()).update(int(r["id"]) for r in m.get("roles") or [] if "id" in r)
        admin = bool(u.get("admin"))
        with self._members_lock:
            self._my_roles[server_id] = (time.monotonic(), admin, roles)
        return admin, roles

    def _permissions_of(self, server_id: int, role_id: int) -> set[str]:
        key = (server_id, role_id)
        hit = self._cache_get(self._role_perms, key, PERMISSIONS_TTL)
        if hit:
            return hit[1]
        with self._once("role_perms", key):
            hit = self._cache_get(self._role_perms, key, PERMISSIONS_TTL)
            if hit:
                return hit[1]
            perms = {str(p) for p in self._client(server_id).role(role_id).get("permissions") or []}
            with self._members_lock:
                self._role_perms[key] = (time.monotonic(), perms)
            return perms

    def _project_permissions(self, server_id: int, project_id: int) -> set[str] | None:
        """このプロジェクトでの自分の権限。管理者なら {"admin"}。分からなければ None。

        分からないのは、メンバーでないプロジェクト(公開プロジェクトの非メンバー、親プロジェクトからの
        メンバーの継承)、古いRedmine、問い合わせに失敗したとき。そのときは書き込みを制限しない
        (できなければ送信時にRedmineが拒否する)。
        """
        try:
            admin, roles = self._my_project_roles(server_id)
            if admin:
                return {"admin"}
            role_ids = roles.get(project_id)
            if not role_ids:
                return None
            perms: set[str] = set()
            for rid in role_ids:
                perms |= self._permissions_of(server_id, rid)
            return perms
        except (RedmineError, RpcError, KeyError, TypeError, ValueError) as e:
            log.info("permissions unavailable for server %s project %s: %s", server_id, project_id, e)
            return None

    def _enabled_fields(self, server_id: int, tracker_id: int | None) -> set[str] | None:
        """トラッカーで使える標準項目(Redmineのトラッカーの設定「標準項目」)。分からなければ None(制限しない)。

        Redmine 5.0 以降は trackers.json の enabled_standard_fields で分かる。古いRedmineでは None。
        """
        if tracker_id is None:
            return None
        hit = self._cache_get(self._tracker_fields, server_id, TRACKER_FIELDS_TTL)
        if hit is None:
            with self._once("tracker_fields", server_id):
                hit = self._cache_get(self._tracker_fields, server_id, TRACKER_FIELDS_TTL)
                if hit is None:
                    table = {}
                    try:
                        for t in self._client(server_id).trackers():
                            fields = t.get("enabled_standard_fields")
                            table[int(t["id"])] = {str(x) for x in fields} if isinstance(fields, list) else None
                    except (RedmineError, RpcError, KeyError, TypeError, ValueError) as e:
                        log.info("tracker fields unavailable for server %s: %s", server_id, e)
                    with self._members_lock:
                        self._tracker_fields[server_id] = hit = (time.monotonic(), table)
        return hit[1].get(int(tracker_id))

    def _write_permissions(self, server: Server, row, allowed: list[dict[str, Any]] | None) -> dict[str, Any]:
        """このチケットに書き込めるか(設計書 §6.2)。画面は、できない操作の入力欄を無効にする。

        Redmineの判定(Issue#attributes_editable? / notes_addable?)に合わせる:
        項目(ステータス・担当者・優先度)の変更は edit_issues(自分が作成したチケットなら edit_own_issues)、
        コメントは add_issue_notes、プライベートコメントは set_notes_private が要る。
        終了したプロジェクトのチケットには書き込めない。
        """
        project = self.ctx.projects.get(server.server_id, row.project_id)
        if project is not None and project.status != PROJECT_STATUS_ACTIVE:
            return {"editFields": False, "changeStatus": False, "comment": False, "privateNotes": False,
                    "attach": False, "editNotes": "none", "assignee": False, "subtasks": False,
                    "watchAdd": False, "watchRemove": False, "reason": "project_closed"}
        perms = self._project_permissions(server.server_id, row.project_id)
        if perms is None or "admin" in perms:
            edit = comment = private = subtasks = watch_add = watch_remove = True
            # 管理者なら、すべてのコメントを編集できる。権限が分からないときは、自分のコメントだけを出す
            edit_notes = "all" if perms is not None else "own"
        else:
            own = row.author_id is not None and row.author_id == server.my_user_id
            edit = "edit_issues" in perms or ("edit_own_issues" in perms and own)
            comment = "add_issue_notes" in perms
            private = "set_notes_private" in perms
            subtasks = "manage_subtasks" in perms  # 親チケットを変えるのに要る(Issue の safe_attributes)
            watch_add = "add_issue_watchers" in perms
            watch_remove = "delete_issue_watchers" in perms
            # コメントの編集・削除(Redmineの Journal#editable_by? と同じ): すべて / 自分のものだけ / できない
            edit_notes = "all" if "edit_issue_notes" in perms else "own" if "edit_own_issue_notes" in perms else "none"
        # ワークフロー上、今のステータスから移れる先がなければ、ステータスは変えられない(Redmine 5.0 以降)
        transitions = allowed is None or any(int(x["id"]) != row.status_id for x in allowed)
        # トラッカーの設定で担当者を使わない(非表示にしている)ときは、担当者を変えられない
        enabled = self._enabled_fields(server.server_id, row.tracker_id)
        return {
            "assignee": enabled is None or "assigned_to_id" in enabled, "subtasks": edit and subtasks,
            "watchAdd": watch_add, "watchRemove": watch_remove,
            "editFields": edit, "changeStatus": edit and transitions, "comment": comment,
            "privateNotes": comment and private, "attach": edit or comment, "editNotes": edit_notes,
            "reason": None if (edit or comment) else "no_permission",
        }

    @rpc
    def getEditOptions(self, serverId: int, issueId: int) -> dict[str, Any]:  # noqa: N802,N803
        """ヘッダで変更できる項目の選択肢と、書き込めるか。ステータスはワークフロー上遷移できるものだけにする。"""
        row = self.ctx.issues.get(serverId, issueId)
        server = self.ctx.servers.get(serverId)
        if row is None or server is None:
            raise RpcError("not_found")
        try:
            allowed = self._client(serverId).allowed_statuses(issueId)
            members = self._members_of(serverId, row.project_id)
        except RedmineError as e:
            raise RpcError(e.code.value, e.detail) from e
        permissions = self._write_permissions(server, row, allowed)
        closed = self.ctx.masters.closed_status_ids(serverId)
        status_names = self.ctx.masters.names(serverId, "status")
        if allowed is None:  # Redmine 5.0 より前: すべてのステータスを出し、だめならサーバーが拒否する
            statuses = [{"id": k, "name": v} for k, v in status_names.items()]
        else:
            statuses = [{"id": int(x["id"]), "name": x.get("name", "")} for x in allowed]
        if row.status_id is not None and all(x["id"] != row.status_id for x in statuses):
            statuses.insert(0, {"id": row.status_id, "name": status_names.get(row.status_id, f"#{row.status_id}")})
        for x in statuses:
            x["closed"] = x["id"] in closed
        if row.assigned_to_id is not None and all(m["id"] != row.assigned_to_id for m in members):
            members = [{"id": row.assigned_to_id, "name": row.assigned_to_name or f"#{row.assigned_to_id}",
                        "group": False}, *members]
        priorities = [{"id": k, "name": v} for k, v in self.ctx.masters.names(serverId, "priority").items()]
        return {
            "statuses": statuses, "statusesExact": allowed is not None,
            "assignees": members, "priorities": priorities, "me": server.my_user_id, "meName": server.my_name,
            "current": {"status_id": row.status_id, "assigned_to_id": row.assigned_to_id,
                        "priority_id": row.priority_id},
            "permissions": permissions,
        }

    def _custom_field_defs(self, server_id: int) -> dict[int, dict[str, Any]] | None:
        """カスタムフィールドの定義(ID → 定義)。管理者でなければ取得できないので None。"""
        hit = self._cache_get(self._custom_fields, server_id, CUSTOM_FIELDS_TTL)
        if hit is None:
            with self._once("custom_fields", server_id):
                hit = self._cache_get(self._custom_fields, server_id, CUSTOM_FIELDS_TTL)
                if hit is None:
                    try:
                        defs = self._client(server_id).custom_fields()
                    except RedmineError as e:
                        if e.code not in (ErrorCode.FORBIDDEN, ErrorCode.NOT_FOUND):
                            raise
                        defs = None
                    with self._members_lock:
                        self._custom_fields[server_id] = hit = (time.monotonic(), defs)
        defs = hit[1]
        return None if defs is None else {int(d["id"]): d for d in defs}

    @rpc
    def getIssueDetails(self, serverId: int, issueId: int) -> dict[str, Any]:  # noqa: N802,N803
        """「詳細」で表示・編集する項目(トラッカー・カテゴリ・対象バージョン・日付・工数・カスタムフィールドなど)の
        今の値と選択肢。書き込めるかは getEditOptions の permissions で判断する。
        """
        row = self.ctx.issues.get(serverId, issueId)
        server = self.ctx.servers.get(serverId)
        if row is None or server is None:
            raise RpcError("not_found")
        client = self._client(serverId)
        try:
            data = client.issue(issueId)
            pid = int(data["project"]["id"])
            project = client.project(pid, include="trackers,issue_categories")
            versions = client.versions(pid)
            # 変更履歴の値(ID)を名前にするため、取得したバージョン・カテゴリの名前を覚える
            for kind, items in (("version", versions), ("category", project.get("issue_categories") or [])):
                for it in items:
                    self.ctx.masters.remember(serverId, kind, it.get("id"), it.get("name"))
            members = self._members_of(serverId, pid)
            defs = self._custom_field_defs(serverId)
        except RedmineError as e:
            raise RpcError(e.code.value, e.detail) from e

        def ref(key: str) -> tuple[int | None, str]:
            r = data.get(key) or {}
            return (int(r["id"]) if r.get("id") is not None else None), r.get("name") or ""

        def options(items, current: tuple[int | None, str], none: bool) -> list[dict[str, Any]]:
            out = [{"value": None, "label": ""}] if none else []
            out += [{"value": int(x["id"]), "label": x.get("name", "")} for x in items]
            if current[0] is not None and all(o["value"] != current[0] for o in out):
                out.insert(1 if none else 0, {"value": current[0], "label": current[1] or f"#{current[0]}"})
            return out

        tracker, category, version = ref("tracker"), ref("category"), ref("fixed_version")
        parent = (data.get("parent") or {}).get("id")
        # 対象バージョンに選べるのは、未完了(ロックされていない)のもの
        open_versions = [v for v in versions if (v.get("status") or "open") == "open"]
        fields: list[dict[str, Any]] = [
            {"key": "tracker_id", "type": "select", "value": tracker[0], "display": tracker[1],
             "options": options(project.get("trackers") or [], tracker, False), "editable": True},
            {"key": "category_id", "type": "select", "value": category[0], "display": category[1],
             "options": options(project.get("issue_categories") or [], category, True), "editable": True},
            {"key": "fixed_version_id", "type": "select", "value": version[0], "display": version[1],
             "options": options(open_versions, version, True), "editable": True},
            {"key": "parent_issue_id", "type": "issue", "value": parent,
             "display": f"#{parent}" if parent else "", "editable": True},
            {"key": "start_date", "type": "date", "value": data.get("start_date"),
             "display": data.get("start_date") or "", "editable": True},
            {"key": "due_date", "type": "date", "value": data.get("due_date"),
             "display": data.get("due_date") or "", "editable": True},
            {"key": "done_ratio", "type": "select", "value": int(data.get("done_ratio") or 0),
             "display": f"{int(data.get('done_ratio') or 0)}%",
             "options": [{"value": n, "label": f"{n}%"} for n in range(0, 101, 10)], "editable": True},
            {"key": "estimated_hours", "type": "float", "value": data.get("estimated_hours"),
             "display": "" if data.get("estimated_hours") is None else str(data["estimated_hours"]),
             "editable": True},
        ]
        # トラッカーの設定で使わない(Redmineで非表示にしている)標準項目は出さない。分からなければ、すべて出す
        enabled = self._enabled_fields(serverId, tracker[0])
        if enabled is not None:
            fields = [f for f in fields if f["key"] == "tracker_id" or f["key"] in enabled]
        for cf in data.get("custom_fields") or []:
            fields.append(self._custom_field(cf, (defs or {}).get(int(cf["id"])), defs is not None,
                                             members, versions))
        return {"fields": fields, "customFieldsKnown": defs is not None}

    @staticmethod
    def _custom_field(cf: dict[str, Any], d: dict[str, Any] | None, known: bool,
                      members: list[dict[str, Any]], versions: list[dict[str, Any]]) -> dict[str, Any]:
        """カスタムフィールド1つ。値は文字列(複数選択なら文字列のリスト)で扱う。"""
        multiple = bool(cf.get("multiple") or (d or {}).get("multiple"))
        raw = cf.get("value")
        value: Any = ([str(x) for x in raw] if isinstance(raw, list) else ([str(raw)] if raw not in (None, "") else [])) \
            if multiple else (None if raw in (None, "") else str(raw))
        fmt = (d or {}).get("field_format")
        out: dict[str, Any] = {"key": f"cf:{int(cf['id'])}", "label": cf.get("name", ""), "multiple": multiple,
                               "value": value, "editable": False, "type": "text"}
        opts: list[dict[str, Any]] | None = None
        if fmt in ("list", "enumeration"):
            opts = [{"value": str(pv.get("value")), "label": str(pv.get("label") or pv.get("value"))}
                    for pv in (d or {}).get("possible_values") or []]
        elif fmt == "user":
            opts = [{"value": str(m["id"]), "label": m["name"]} for m in members if not m.get("group")]
        elif fmt == "version":
            opts = [{"value": str(v["id"]), "label": v.get("name", "")} for v in versions]
        elif fmt == "bool":
            opts = [{"value": "1", "label": "1"}, {"value": "0", "label": "0"}]  # 表示名は画面で翻訳する
        if opts is not None:
            out["type"] = "multiselect" if multiple else "select"
            known_values = {o["value"] for o in opts}
            for v in (value if multiple else [value] if value is not None else []):
                if v not in known_values:
                    opts.append({"value": v, "label": v})
            if not multiple:
                opts.insert(0, {"value": None, "label": ""})
            out["options"] = opts
        elif fmt in ("int", "float", "date", "string"):
            out["type"] = {"int": "int", "float": "float", "date": "date", "string": "text"}[fmt]
        labels = {o["value"]: o["label"] for o in opts or []}
        shown = value if multiple else ([value] if value is not None else [])
        out["display"] = ", ".join(labels.get(v, v) for v in shown)
        out["format"] = fmt
        if fmt in CF_EDITABLE_FORMATS:
            out["editable"] = True
        else:
            # 形式が分からない(管理者でない)・長文などは、表示だけにする。理由は画面で示す
            out["reason"] = "custom_field_unknown" if not known or d is None else "custom_field_unsupported"
        return out

    @rpc
    def setWatching(self, serverId: int, issueId: int, watching: bool) -> None:  # noqa: N802,N803
        """自分をウォッチャーに追加・削除する。結果は watchFinished イベントで届く。"""
        if self.sync is None or not self.sync.set_watching(serverId, issueId, bool(watching)):
            raise RpcError("connection_failed")

    # --- 同期・ウィンドウ ----------------------------------------------------------------
    @rpc
    def syncNow(self, serverId: int | None = None, issueId: int | None = None) -> dict[str, bool]:  # noqa: N802,N803
        """今すぐ同期する(F5・同期ボタン)。開いているチケットを渡すと、そのコメントも取り直す。
        前の「今すぐ同期」がまだ終わっていなければ受け付けない(started が False)。
        ツールの更新も一緒に確かめる(待たずに裏で行い、あれば updateAvailable で届く。設計書 §2.5)。"""
        if self.updates is not None:
            self.updates.check_in_background()
        if self.sync is None:
            return {"started": False}
        started = self.sync.sync_now()
        if serverId and issueId:
            self.setOpenIssue(serverId, issueId)  # 開き直すと、同期スレッドがコメントごと取り直す
        return {"started": started}

    @rpc
    def setActive(self, active: bool) -> None:  # noqa: N802
        self.active = bool(active)
        if self.sync is not None:
            self.sync.set_active(bool(active))

    @rpc
    def setVisible(self, visible: bool) -> None:  # noqa: N802
        """画面が見えているか(トレイに格納・最小化していないか)。見えていない間は、開いているチケットの確認を止める。"""
        if self.sync is not None:
            self.sync.set_visible(bool(visible))

    @rpc
    def openExternal(self, url: str) -> None:  # noqa: N802
        if not isinstance(url, str) or not url.lower().startswith(("http://", "https://")):
            raise RpcError("invalid_url")
        webbrowser.open(url)

    @rpc
    def openUri(self, url: str) -> None:  # noqa: N802
        """本文の自動リンク(link_schemes.json で指定したスキーム、mailto)を、OSで関連付けられたアプリで開く。"""
        if not isinstance(url, str) or any(c in url for c in "\r\n\0") or (
                scheme_of(url) is None and not url.lower().startswith("mailto:")):
            raise RpcError("invalid_url")
        open_with_os(url)

    @rpc
    def openRedmine(self, url: str, external: bool = False) -> str:  # noqa: N802
        """Redmineのページを開く。設定に従ってRemi(タブ・別ウィンドウ)か外部ブラウザで開く(設計書 §5.4)。"""
        if not isinstance(url, str) or not url.lower().startswith(("http://", "https://")):
            raise RpcError("invalid_url")
        mode = self.ctx.settings.get("redmine_open_in")
        if not external:
            if mode == "tab":
                tabs = getattr(self.window, "tabs", None)
                if tabs is not None and tabs.open(url):
                    return "tab"
                # タブにできなければ、別ウィンドウで開く。理由を画面に知らせる(原因を調べられるように)
                reason = (tabs.last_error if tabs is not None else None) or getattr(self.window, "tabs_error", None)
                if reason:  # Windows 以外など、そもそもタブを使えない環境では、知らせない
                    self.ctx.bus.publish("tabsUnavailable", reason=reason)
                mode = "app"
            if mode == "app" and self.window.open_redmine(url):
                return "app"
        webbrowser.open(url)
        return "browser"

    # --- Redmineのタブ(設計書 §5.4) ----------------------------------------------------
    def _tabs(self) -> TabController:
        tabs = getattr(self.window, "tabs", None)
        if tabs is None:
            raise RpcError("not_supported")
        return tabs

    @rpc
    def getTabs(self) -> dict[str, Any]:  # noqa: N802
        """Redmineのタブの一覧と、選んでいるタブ(active が None なら、固定の「Remi」のタブ)。"""
        tabs = getattr(self.window, "tabs", None)
        return tabs.snapshot() if tabs is not None else {"tabs": [], "active": None}

    @rpc
    def activateTab(self, tabId: int | None) -> None:  # noqa: N802,N803
        if tabId is not None and (isinstance(tabId, bool) or not isinstance(tabId, int)):
            raise RpcError("invalid_input", "tabId")
        self._tabs().activate(tabId)

    @rpc
    def closeTab(self, tabId: int) -> None:  # noqa: N802,N803
        if isinstance(tabId, bool) or not isinstance(tabId, int):
            raise RpcError("invalid_input", "tabId")
        self._tabs().close(tabId)

    @rpc
    def tabAction(self, tabId: int, action: str) -> None:  # noqa: N802,N803
        """タブのページの、戻る(back)・進む(forward)・再読み込み(reload)。"""
        if isinstance(tabId, bool) or not isinstance(tabId, int) or action not in ("back", "forward", "reload"):
            raise RpcError("invalid_input")
        self._tabs().action(tabId, action)

    @rpc
    def detachTab(self, tabId: int) -> None:  # noqa: N802,N803
        """タブを閉じて、同じページを別ウィンドウで開く。開けなければ、タブのまま残す。"""
        if isinstance(tabId, bool) or not isinstance(tabId, int):
            raise RpcError("invalid_input", "tabId")
        tabs = self._tabs()
        tab = tabs.model.get(tabId)
        if tab is None:
            return
        url = tab.url
        if not self.window.open_detached(url):
            raise RpcError("not_supported")
        tabs.close(tabId)

    @rpc
    def getWindowState(self, windowId: int) -> dict[str, Any]:  # noqa: N802,N803
        """切り離したRedmineのウィンドウの、ページの状態(URL・戻る/進む・読み込み中)。操作行の画面が使う。"""
        if isinstance(windowId, bool) or not isinstance(windowId, int):
            raise RpcError("invalid_input", "windowId")
        return self.window.window_state(windowId) or {}

    @rpc
    def windowAction(self, windowId: int, action: str) -> None:  # noqa: N802,N803
        """切り離したウィンドウの操作行のボタン: back / forward / reload / attach(タブに戻す)。"""
        if isinstance(windowId, bool) or not isinstance(windowId, int) or action not in ("back", "forward", "reload", "attach"):
            raise RpcError("invalid_input")
        self.window.window_action(windowId, action)

    @rpc
    def setTabChromeHeight(self, height: float) -> None:  # noqa: N802
        """画面の上のタブの列・操作行の高さ(CSSのpx)。Redmineのタブを選んでいる間、本体の画面をこの高さだけにする。"""
        if isinstance(height, bool) or not isinstance(height, int | float) or not 0 < height < 400:
            raise RpcError("invalid_input", "height")
        tabs = getattr(self.window, "tabs", None)
        if tabs is not None:
            tabs.set_chrome_height(float(height))

    @rpc
    def openAttachment(self, serverId: int, attachmentId: int) -> None:  # noqa: N802,N803
        """画像以外の添付は、Redmineのページをブラウザで開く。"""
        a = self.ctx.issues.get_attachment(serverId, attachmentId)
        server = self.ctx.servers.get(serverId)
        if a is None or server is None:
            raise RpcError("not_found")
        self.openRedmine(f"{server.url}/attachments/{attachmentId}")

    # --- 更新(設計書 §2.5) ----------------------------------------------------------------
    @rpc
    def getUpdateState(self) -> dict[str, bool]:  # noqa: N802
        """available: 取り込んでいない更新がある(「あとで」を押したら、次の起動まで False)。
        canUpdate: 更新して再起動できる(Remi.exe の横に Remi-update.bat がある)。"""
        if self.updates is None:
            return {"available": False, "canUpdate": False}
        return self.updates.state()

    @rpc
    def dismissUpdate(self) -> None:  # noqa: N802
        """「あとで」: 次の起動までは、更新を知らせない。"""
        if self.updates is not None:
            self.updates.dismiss()

    @rpc
    def startUpdate(self) -> None:  # noqa: N802
        """「更新して再起動」: Remi-update.bat を起動する。バッチが Remi を終了し、取り込み、起動し直す。"""
        if self.updates is None:
            raise RpcError("update_unavailable")
        try:
            self.updates.launch_update()
        except FileNotFoundError as e:
            raise RpcError("update_unavailable") from e
        except OSError as e:
            log.warning("could not start the update batch: %s", e)
            raise RpcError("update_failed") from e

    @rpc
    def hideWindow(self) -> None:  # noqa: N802
        self.window.hide()

    @rpc
    def quit(self) -> None:
        self.window.quit()
