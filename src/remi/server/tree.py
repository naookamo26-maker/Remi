"""左ペインのツリーの組み立て(設計書 §3.2)。"""

from __future__ import annotations

from typing import Any

from remi.context import AppContext
from remi.store.issues import DEFAULT_RELATIONS, RELATIONS
from remi.store.projects import PROJECT_STATUS_ACTIVE, Project


def visible_projects(projects: list[Project], monitored_project_ids: set[int], show_all: bool) -> set[int]:
    """表示するプロジェクト: 既定は「監視対象のチケットを含むプロジェクトとその祖先」。"""
    by_id = {p.project_id: p for p in projects}
    base = {p.project_id for p in projects if p.accessible and p.status == PROJECT_STATUS_ACTIVE} if show_all else set()
    base |= {pid for pid in monitored_project_ids if pid in by_id}
    out: set[int] = set()
    for pid in base:
        cur: int | None = pid
        while cur is not None and cur in by_id and cur not in out:
            out.add(cur)
            cur = by_id[cur].parent_id
    return out


def build_tree(ctx: AppContext) -> dict[str, Any]:
    # 件数・未読数は、一覧に出すチケット(プロジェクトごとの表示するチケットと絞り込みボタンの選択)だけを数える
    scope = ctx.relation_scope()  # 一覧の絞り込みボタンの影響は受けない(真ん中の一覧だけに効く)
    servers_out = []
    total_unread = 0
    for s in ctx.servers.list(enabled_only=True):
        sid = s.server_id
        projects = ctx.projects.list(sid)
        by_id = {p.project_id: p for p in projects}
        unread = ctx.issues.unread_by_project(sid, scope)
        counts = ctx.issues.count_by_project(sid, scope)
        relations = ctx.projects.visible_relations_map(sid)
        server_relations = list(DEFAULT_RELATIONS) if s.visible_relations is None else s.visible_relations  # サーバーの既定
        own = ctx.projects.own_visible_relations(sid)
        # 表示するプロジェクトは、プロジェクトごとの「表示するチケット」に合うチケットがあるものと、ロードマップ
        # (バージョン)があるもの。一覧の絞り込みボタンでは変わらない(ボタンを押すたびにツリーの形が変わらないように)。
        # すべての関係を外したプロジェクトは、ここで消える
        monitored = set(ctx.issues.count_by_project(sid, scope))
        # ウォッチしているバージョンは、それを持つプロジェクトの下に出す(チケットがなくてもプロジェクトを出す)
        versions: dict[int, list[dict[str, Any]]] = {}
        progress = ctx.versions.progress(sid)
        version_unread = ctx.versions.unread_counts(sid)
        for v in ctx.versions.list(sid):
            done, total = progress.get(v.version_id, (0, 0))
            versions.setdefault(v.project_id, []).append({
                "versionId": v.version_id, "name": v.name, "status": v.status, "closed": v.closed,
                "dueDate": v.due_date, "done": done, "total": total,
                "changed": version_unread.get(v.version_id, 0) > 0, "synced": v.issues_synced,
            })
        # ロードマップを取得している最中のプロジェクト(画面で回転する印を出す)。バージョンの同期が動いている間だけ、
        # まだ一覧を取っていない・チケットを取っていないバージョンがあるウォッチ中のプロジェクトを数える
        loading_projects: set[int] = set()
        if "versions" in ctx.bus.activity(sid) and not s.last_error:
            watched = ctx.projects.projects_with_setting(sid, "watch_versions")
            seen = set(ctx.settings.get(f"versions_seen_projects:{sid}") or [])
            unsynced = {v.project_id for v in ctx.versions.list(sid) if not v.issues_synced and not v.closed}
            loading_projects = {pid for pid in watched if pid in by_id and by_id[pid].accessible
                                and (pid not in seen or pid in unsynced)}
        # 監視しているニュース(設計書 §5.6)。ニュースがあるプロジェクトは、チケットがなくても出す
        news_watched = ctx.projects.projects_with_setting(sid, "watch_news")
        news_counts = {pid: c for pid, c in ctx.news.count_by_project(sid).items() if pid in news_watched}
        news_unread = ctx.news.unread_by_project(sid)
        shown = monitored | (set(versions) & set(by_id)) | (set(news_counts) & set(by_id))
        visible = visible_projects(projects, shown, s.show_all_projects)
        # 表示するものがなくて、ふだんは隠れているプロジェクトの数(「すべてのプロジェクトを表示」のリンクに出す)
        usual = visible_projects(projects, shown, False)
        hidden = len({p.project_id for p in projects if p.accessible and p.status == PROJECT_STATUS_ACTIVE} - usual)
        children: dict[int | None, list[Project]] = {}
        for pid in visible:
            p = by_id[pid]
            parent = p.parent_id if p.parent_id in visible else None
            children.setdefault(parent, []).append(p)

        def node(p: Project) -> dict[str, Any]:
            kids = [node(c) for c in sorted(children.get(p.project_id, []), key=lambda x: x.name.lower())]
            return {
                "projectId": p.project_id,
                "name": p.name,
                "accessible": p.accessible,
                "active": p.status == PROJECT_STATUS_ACTIVE,
                # 「すべてを表示」にしたときだけ出ているプロジェクト(ふだんは隠れる)。画面では薄い色にする
                "shownOnlyByShowAll": p.project_id not in usual,
                "loadingVersions": p.project_id in loading_projects,
                "unread": unread.get(p.project_id, 0) + sum(k["unread"] for k in kids),
                "count": counts.get(p.project_id, 0) + sum(k["count"] for k in kids),
                # 表示するチケット(継承を解決済み)と、このプロジェクト自身で設定しているか
                "relations": [r for r in RELATIONS if r in relations.get(p.project_id, server_relations)],
                "relationsOwn": p.project_id in own,
                "versions": versions.get(p.project_id, []),
                # ニュース(監視していて、1件以上あるときだけ)。未読は、このプロジェクト自身の分
                "news": ({"count": news_counts[p.project_id], "unread": news_unread.get(p.project_id, 0)}
                         if p.project_id in news_counts else None),
                # 子孫を含む、未読のニュースの数(畳んだ行の印に使う)
                "newsUnread": (news_unread.get(p.project_id, 0) if p.project_id in news_counts else 0)
                + sum(k["newsUnread"] for k in kids),
                "children": kids,
            }

        roots = [node(p) for p in sorted(children.get(None, []), key=lambda x: x.name.lower())]
        s_unread = sum(unread.values())
        s_news_unread = sum(c for pid, c in news_unread.items() if pid in news_counts)
        total_unread += s_unread
        servers_out.append({
            "serverId": sid,
            "name": s.name,
            "url": s.url,
            "status": "error" if s.last_error else ("ok" if s.last_synced_at else "unknown"),
            "error": s.last_error,
            # 次に再試行する目安の時刻(ミリ秒。エラーで待っているときだけ)
            "retryAt": int(ctx.bus.retry_at(sid) * 1000) if s.last_error and ctx.bus.retry_at(sid) else None,
            "lastSyncedAt": s.last_synced_at,
            "unread": s_unread,
            "newsUnread": s_news_unread,
            "syncing": "sync" in ctx.bus.activity(sid),  # 「今すぐ同期」の最中(同期ボタンの回転表示に使う)
            "count": sum(counts.values()),
            "showAllProjects": s.show_all_projects,
            "hiddenProjects": hidden,
            # いま取得している内容(画面の下の状態欄に出す): 最初の取得("initial")・ロードマップ("versions")
            "loading": (None if s.last_error else "initial" if not s.initial_sync_done
                        else "sync" if "sync" in ctx.bus.activity(sid)
                        else "versions" if loading_projects else None),
            # 表示するチケットの既定(プロジェクトで設定していなければこれを使う)と、既定から変えているか
            "relations": [r for r in RELATIONS if r in server_relations],
            "relationsOwn": s.visible_relations is not None,
            "projects": roots,
        })
    # 一覧の絞り込みボタンは、どこかのプロジェクトで表示している関係のものだけを出す
    return {"unread": total_unread, "servers": servers_out, "relationsInUse": list(scope.in_use)}
