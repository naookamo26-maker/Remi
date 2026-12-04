"""プロジェクトのニュースの監視: 取得したニュースと、既読・通知の状態(設計書 §5.6)。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from remi.store.db import Database


@dataclass(frozen=True)
class News:
    server_id: int
    news_id: int
    project_id: int
    title: str
    summary: str | None
    description: str | None
    author_id: int | None
    author_name: str | None
    created_on: str | None
    read: bool


def _news(r) -> News:
    return News(r["server_id"], r["news_id"], r["project_id"], r["title"], r["summary"], r["description"],
                r["author_id"], r["author_name"], r["created_on"], bool(r["read"]))


class NewsStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    def list(self, server_id: int, project_ids: set[int] | None = None) -> list[News]:
        """新しいものから。project_ids を渡すと、そのプロジェクトのものだけ。"""
        rows = self.db.query("SELECT * FROM news WHERE server_id = ? ORDER BY created_on DESC, news_id DESC",
                             (server_id,))
        return [n for n in map(_news, rows) if project_ids is None or n.project_id in project_ids]

    def get(self, server_id: int, news_id: int) -> News | None:
        r = self.db.query_one("SELECT * FROM news WHERE server_id = ? AND news_id = ?", (server_id, news_id))
        return _news(r) if r else None

    def ids(self, server_id: int) -> set[int]:
        return {r[0] for r in self.db.query("SELECT news_id FROM news WHERE server_id = ?", (server_id,))}

    def upsert(self, server_id: int, data: dict[str, Any], *, read: bool) -> bool:
        """REST APIのニュース(JSON)を保存する。新しく加わったら True。既読の状態は、新しいときだけ入れる
        (取り直しても、読んだ状態は変えない)。"""
        author = data.get("author") or {}
        values = (data.get("title") or "", data.get("summary"), data.get("description"),
                  author.get("id"), author.get("name"), data.get("created_on"))
        with self.db.tx() as c:
            cur = c.execute(
                """UPDATE news SET project_id = ?, title = ?, summary = ?, description = ?, author_id = ?,
                   author_name = ?, created_on = ? WHERE server_id = ? AND news_id = ?""",
                (int(data["project"]["id"]), *values, server_id, int(data["id"])))
            if cur.rowcount:
                return False
            c.execute(
                """INSERT INTO news(server_id, news_id, project_id, title, summary, description, author_id,
                   author_name, created_on, read) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (server_id, int(data["id"]), int(data["project"]["id"]), *values, int(read)))
        return True

    def delete(self, server_id: int, news_ids: set[int]) -> None:
        with self.db.tx() as c:
            c.executemany("DELETE FROM news WHERE server_id = ? AND news_id = ?",
                          [(server_id, nid) for nid in news_ids])

    def delete_projects(self, server_id: int, keep: set[int]) -> set[int]:
        """監視をやめたプロジェクト(keep にないもの)のニュースを消す。消したニュースのIDを返す。"""
        gone = {n.news_id for n in self.list(server_id) if n.project_id not in keep}
        if gone:
            self.delete(server_id, gone)
        return gone

    def mark_read(self, server_id: int, news_ids: list[int] | set[int] | None = None,
                  project_ids: set[int] | None = None) -> list[int]:
        """既読にする。news_ids も project_ids もなければ、そのサーバーのすべて。既読にしたIDを返す。"""
        unread = [n.news_id for n in self.list(server_id, project_ids) if not n.read
                  and (news_ids is None or n.news_id in set(news_ids))]
        with self.db.tx() as c:
            c.executemany("UPDATE news SET read = 1 WHERE server_id = ? AND news_id = ?",
                          [(server_id, nid) for nid in unread])
        return unread

    def unread_by_project(self, server_id: int) -> dict[int, int]:
        return {r[0]: r[1] for r in self.db.query(
            "SELECT project_id, COUNT(*) FROM news WHERE server_id = ? AND read = 0 GROUP BY project_id",
            (server_id,))}

    def count_by_project(self, server_id: int) -> dict[int, int]:
        return {r[0]: r[1] for r in self.db.query(
            "SELECT project_id, COUNT(*) FROM news WHERE server_id = ? GROUP BY project_id", (server_id,))}
