// 左ペイン: サーバー / プロジェクトのツリー(設計書 §3.2、モック「メインウィンドウ」左)
import { call } from "./api.js";
import { clear, h, toast } from "./dom.js";
import { formatTime, t } from "./i18n.js";
import { icon } from "./icons.js";
import { startReorder } from "./reorder.js";
import { contextMenu } from "./ui.js";

/** 表示するチケットの関係(プロジェクトごとの設定)。src/remi/store/issues.py の RELATIONS と同じ */
export const RELATIONS = ["assigned", "group", "watching", "authored"];
/** 「表示するチケット」の既定。「自分が作成」は含めない(含めたプロジェクトでは、作成したチケットも取得する)。issues.py の DEFAULT_RELATIONS と同じ */
export const DEFAULT_RELATIONS = ["assigned", "group", "watching"];
const sameRelations = (a, b) => a.length === b.length && a.every((r) => b.includes(r));

export function selectionKey(sel) {
  return `${sel.kind}:${sel.serverId ?? ""}:${sel.projectId ?? ""}:${sel.versionId ?? ""}`;
}

export class Tree {
  constructor(app) {
    this.app = app;
    this.data = null;
    /** チケットの取得に失敗したバージョン(「取得中」の表示を止める) */
    this.failedVersions = new Set();
    /** サーバーの並べ替え(ドラッグ中は、すべてのサーバーを折りたたんで描く) */
    this.reorder = null;
    // 再試行までの目安(「約N分後」)を、時間がたったら描き直す
    setInterval(() => { if (this.data?.servers.some((s) => s.error && s.retryAt)) this.render(); }, 30000);
    this.el = h("ul", { class: "tree", role: "tree", "aria-label": t("tree.label"), tabindex: "0",
      onKeydown: (e) => this.onKey(e) });
    this.status = h("div", { class: "sync-status", "aria-live": "polite" });
    // 設定・サーバーの追加・選択の戻る/進む・同期は、ツリーの上にアイコンだけで並べる(アプリ名とバージョンはウィンドウのタイトルに出す)
    const iconButton = (iconName, label, onClick) => h("button", { type: "button", class: "btn icon-only", title: label,
      "aria-label": label, onClick }, icon(iconName));
    this.backButton = iconButton("back", t("tree.navBack"), () => app.navigate(-1));
    this.forwardButton = iconButton("forward", t("tree.navForward"), () => app.navigate(1));
    this.backButton.disabled = this.forwardButton.disabled = true;
    this.root = h("nav", { class: "pane pane-tree", "aria-label": t("tree.label") },
      h("header", { class: "tree-header" },
        iconButton("gear", t("tree.settings"), () => app.openSettings()),
        iconButton("plus", t("tree.addServer"), () => app.openServerDialog()),
        h("span", { class: "spacer" }),
        this.backButton, this.forwardButton,
        this.syncButton = h("button", { type: "button", class: "btn icon-only", title: t("tree.syncNow"),
          "aria-label": t("tree.syncNow"), onClick: () => app.syncNow() }, icon("sync"))),
      this.el,
      h("div", { class: "tree-footer" }, this.status));
  }

  get collapsed() {
    return new Set(this.app.settings.tree_collapsed || []);
  }

  async refresh() {
    // 更新が重なったとき、古い取得結果で新しい表示を上書きしない(一覧の refresh と同じ)
    const token = (this.refreshToken = (this.refreshToken || 0) + 1);
    const data = await call("getTree");
    if (token !== this.refreshToken) return;
    this.data = data;
    this.app.checkSelection();
    this.render();
  }

  render() {
    const data = this.data;
    if (!data) return;
    clear(this.el);
    const sel = selectionKey(this.app.selection);
    const collapsed = this.collapsed;
    const node = (label, sel_, opts = {}) => {
      const key = selectionKey(sel_);
      const hasKids = opts.children && opts.children.length > 0;
      const token = opts.token;
      // 既定で畳んでおく項目(終了したバージョン)は、開いたときだけ token を覚える
      // サーバーを並べ替えている間は、すべてのサーバーを折りたたむ(保存している開閉の状態は変えないので、終われば元に戻る)
      const isCollapsed = token && ((this.reorder?.active() && token.startsWith("s:"))
        || (opts.collapsedByDefault ? !collapsed.has(token) : collapsed.has(token)));
      // 変化の印(青い丸)。dotCollapsed / dotExpanded は、畳んでいるとき・開いているときに出すか
      const dot = opts.dot ? opts.dot
        : (hasKids && isCollapsed ? opts.dotCollapsed : opts.dotExpanded) || null;
      const row = h("div", {
        class: ["node", opts.cls, key === sel && !opts.header ? "selected" : ""].filter(Boolean).join(" "),
        style: { paddingLeft: `${8 + (opts.depth || 0) * 16}px` },
        title: opts.title || null,
        // 見出しだけの行(ロードマップ・終了したバージョン)は、押すと開閉する
        onClick: () => (opts.onClick ? opts.onClick() : opts.toggleOnly ? this.toggle(token) : this.app.select(sel_)),
        onContextmenu: (e) => { e.preventDefault(); if (!opts.toggleOnly && !opts.onClick) this.menu(e, sel_); },
      },
        // 開閉の ▼ ▶ の場所には、開閉できない行ではアイコン(バージョンの旗)を置く
        h("span", { class: "twisty", onClick: hasKids ? (e) => { e.stopPropagation(); this.toggle(token); } : null },
          hasKids ? (isCollapsed ? "▶" : "▼") : opts.twistyIcon ? icon(opts.twistyIcon) : ""),
        opts.icon ? icon(opts.icon) : null,
        h("span", { class: "name" }, label),
        // ロードマップを取得している最中は、名前の横に小さな回転する印を出す
        opts.loading ? h("span", { class: "spin", role: "progressbar", title: opts.loading, "aria-label": opts.loading }) : null,
        // 件数は名前のすぐ右に、(5) のように控えめに出す(バージョンは 完了/全体)
        opts.count ? h("span", { class: "count-inline" }, `(${opts.count})`) : null,
        // 変化の印は青い丸だけ。親(畳んでいる行)では、中の変化も拾う。開いている行は、自分の分だけ
        dot ? h("span", { class: `dot ${dot.kind}`, title: dot.label, "aria-label": dot.label }) : null,
        // 右端は、歯車とフィルタだけ(ふだんは行にマウスを乗せたときだけ見える)
        opts.gear || opts.filter ? h("span", { class: "node-tools" }, opts.gear, opts.filter) : null);
      const li = h("li", { role: "treeitem", "aria-selected": String(key === sel && !opts.header),
        dataset: { key: opts.header ? "" : key, token: hasKids ? token : "" },
        "aria-expanded": hasKids ? String(!isCollapsed) : null }, row);
      if (hasKids && !isCollapsed) li.append(h("ul", { role: "group" }, opts.children));
      return li;
    };

    if (data.servers.length !== 1) {
      this.el.append(node(t("tree.allServers"), { kind: "all" }, { icon: "menu", cls: "all",
        dot: data.unread ? { kind: "changed", label: t("tree.unreadCount", { count: data.unread }) } : null }));
    }
    for (const s of data.servers) {
      // バージョン: 変化があれば青い丸を付け、(完了数/全体) を名前の右に出す。旗は ▼ の場所に置く。
      // 終了したものは、畳んだ「終了したバージョン」の下に出す
      const version = (p, v, depth) => node(v.name, { kind: "version", serverId: s.serverId, versionId: v.versionId }, {
        depth, noTools: true, twistyIcon: "flag", cls: ["version", v.closed ? "closed" : ""].filter(Boolean).join(" "),
        title: [v.dueDate ? t("tree.versionDue", { date: v.dueDate }) : "",
          v.synced ? "" : t(v.closed ? "tree.versionNotFetched" : "tree.versionLoading")]
          .filter(Boolean).join("\n") || null,
        dot: v.changed ? { kind: "changed", label: t("tree.versionChanged") } : null,
        // 取得している最中(未完了のバージョンは同期中、終了したものは開いたとき)は、回転する印を出す
        loading: !v.synced && !this.failedVersions.has(v.versionId)
          && (!v.closed || selectionKey({ kind: "version", serverId: s.serverId, versionId: v.versionId }) === sel)
          ? t("tree.versionLoading") : null,
        // チケットをまだ取得していないバージョンは 0/0 ではなく「…」にする(空のバージョンと見分ける)
        count: v.synced ? `${v.done}/${v.total}` : "…",
      });
      // バージョンの並び(終了したものは、畳んだ「終了したバージョン」にまとめる)。depth は並べる階層
      const versionNodes = (p, depth) => {
        const kids = p.versions.filter((v) => !v.closed).map((v) => version(p, v, depth));
        const closed = p.versions.filter((v) => v.closed);
        if (closed.length) {
          const closedChanged = closed.some((v) => v.changed);
          kids.push(node(t("tree.closedVersions", { count: closed.length }), { kind: "closedVersions", serverId: s.serverId,
            projectId: p.projectId }, { depth, header: true, toggleOnly: true, collapsedByDefault: true, noTools: true,
            cls: "version-group", token: `vc:${s.serverId}:${p.projectId}`,
            dotCollapsed: closedChanged ? { kind: "changed", label: t("tree.versionChanged") } : null,
            children: closed.map((v) => version(p, v, depth + 1)) }));
        }
        return kids;
      };
      // 子プロジェクトがあるプロジェクトだけ、「ロードマップ」の見出しでバージョンをまとめる
      // (子プロジェクトと並んで混ざらないように)。子がなければ、バージョンをプロジェクトの直下に並べる
      const roadmap = (p, depth) => {
        if (!p.versions.length) return [];
        if (!p.children.length) return versionNodes(p, depth);
        // 畳んでいても気づけるよう、中のバージョンに変化があればロードマップにも印を付ける
        const changed = p.versions.some((v) => v.changed);
        return [node(t("tree.roadmap"), { kind: "roadmap", serverId: s.serverId, projectId: p.projectId }, {
          depth, header: true, toggleOnly: true, noTools: true, cls: "roadmap",
          token: `rm:${s.serverId}:${p.projectId}`,
          dotCollapsed: changed ? { kind: "changed", label: t("tree.versionChanged") } : null,
          children: versionNodes(p, depth + 1) })];
      };
      // ニュース(監視していて、1件以上あるとき)。ロードマップ・子プロジェクトより上に置く。旗と同じく、▼ の場所にアイコン
      const newsNode = (p, depth) => (p.news ? [node(t("tree.news"), { kind: "news", serverId: s.serverId, projectId: p.projectId }, {
        depth, noTools: true, twistyIcon: "news", cls: "news", count: String(p.news.count),
        dot: p.news.unread ? { kind: "changed", label: t("tree.newsUnread", { count: p.news.unread }) } : null,
      })] : []);
      // 中(子プロジェクト・バージョン・ニュース)に、未読のコメント・ニュースやバージョンの変化があるか
      const changedBelow = (p) => p.unread > 0 || p.newsUnread > 0 || p.versions.some((v) => v.changed) || p.children.some(changedBelow);
      const project = (p, depth) => {
        // 開いているときは自分の未読だけ(子の分は、子の行に出る)。畳んでいるときは中の変化も含める
        const own = p.unread - p.children.reduce((sum, c) => sum + c.unread, 0);
        return node(p.name, { kind: "project", serverId: s.serverId, projectId: p.projectId }, {
          depth, count: p.count || null, token: `p:${s.serverId}:${p.projectId}`,
          loading: p.loadingVersions ? t("tree.loadingVersions") : null,
          cls: [!p.accessible ? "inaccessible" : "", !p.active ? "inactive" : "", p.shownOnlyByShowAll ? "dim" : ""].join(" "),
          title: !p.accessible ? t("tree.noAccess") : null,
          dotExpanded: own > 0 ? { kind: "changed", label: t("tree.unreadCount", { count: own }) } : null,
          dotCollapsed: changedBelow(p) ? { kind: "changed", label: p.unread > 0 && !p.versions.some((v) => v.changed) && !p.newsUnread
            ? t("tree.unreadCount", { count: p.unread }) : t("tree.changedInside") } : null,
          filter: this.relationsButton(s, p, depth),
          gear: this.settingsButton(s, p),
          children: [...newsNode(p, depth + 1), ...roadmap(p, depth + 1), ...p.children.map((c) => project(c, depth + 1))],
        });
      };
      // 表示するチケットがない(プロジェクトが1つもない・すべてのフィルタを外した)サーバーには、「すべて」「未読のみ」も出さない
      const kids = s.projects.length && s.count > 0 ? [
        node(t("tree.all"), { kind: "server", serverId: s.serverId }, { depth: 1, count: s.count || null }),
        node(t("tree.unreadOnly"), { kind: "unread", serverId: s.serverId }, { depth: 1, count: s.unread || null,
          dot: s.unread ? { kind: "changed", label: t("tree.unreadCount", { count: s.unread }) } : null }),
        ...s.projects.map((p) => project(p, 1)),
      ] : s.projects.map((p) => project(p, 1));
      // Teams の「非表示のチャネル」のように、プロジェクトの下に、隠れているプロジェクトを出す・隠すリンクを置く
      if (s.showAllProjects || s.hiddenProjects) {
        kids.push(node(s.showAllProjects ? t("tree.hideEmptyProjects") : t("tree.showAllProjects"),
          { kind: "toggleProjects", serverId: s.serverId }, {
            depth: 1, header: true, noTools: true, cls: "link-row",
            title: t("tree.showAllProjectsHint"),
            onClick: () => call("setServerSetting", { serverId: s.serverId, key: "show_all_projects",
              value: !s.showAllProjects }).then(() => this.refresh()) }));
      }
      const dotLabel = s.status === "error" ? t("tree.statusError") : s.status === "ok" ? t("tree.statusOk") : null;
      const server = node(s.name, { kind: "server", serverId: s.serverId }, {
        icon: "server", cls: "server", header: true, token: `s:${s.serverId}`, children: kids,
        filter: this.relationsButton(s),
        gear: this.serverSettingsButton(s),
        dot: dotLabel ? { kind: s.status, label: dotLabel } : null, title: s.url,
      });
      this.el.append(server);
      if (data.servers.length > 1) {
        // サーバーの行をドラッグして、並べ替える(ボタンを押したときは除く)
        server.dataset.serverId = String(s.serverId);
        const row = server.querySelector(":scope > .node");
        row.classList.add("draggable");
        row.addEventListener("pointerdown", (e) => this.onServerPointerDown(e, s));
      }
      if (s.error) {
        // 原因と、次に再試行する目安。キーの誤り・権限がないときだけ、サーバー設定を開くボタンを出す
        const wait = s.retryAt ? Math.round((s.retryAt - Date.now()) / 60000) : null;
        const retry = wait === null ? "" : wait >= 1 ? t("tree.retryIn", { count: wait, minutes: wait }) : t("tree.retrySoon");
        const fix = ["unauthorized", "forbidden"].includes(s.error)
          ? h("div", {}, h("button", { type: "button", class: "btn", onClick: () => this.openServerSettings(s.serverId) },
            t("tree.openServerSettings"))) : null;
        server.querySelector(":scope > .node").after(
          h("div", { class: "node-error" }, t("tree.cannotSync"), " ", t(`errors.${s.error}`), retry ? h("div", {}, retry) : null, fix));
      }
    }
    if (!data.servers.length) {
      this.el.append(h("li", { class: "empty" }, t("tree.noServers")));
    }
    this.reorder?.repaint();
    // 同期ボタン: 「今すぐ同期」の最中は、回転する印にする
    const syncing = data.servers.some((s) => s.syncing);
    this.syncButton.replaceChildren(syncing ? h("span", { class: "spin", "aria-hidden": "true" }) : icon("sync"));
    this.syncButton.title = syncing ? t("tree.syncRunning") : t("tree.syncNow");
    this.syncButton.setAttribute("aria-busy", String(syncing));
    // 下の状態欄: 取得している最中は回転する印と内容を、ふだんは最後に同期した時刻を出す
    const loading = data.servers.map((s) => s.loading).find(Boolean);
    const times = data.servers.map((s) => s.lastSyncedAt).filter(Boolean).sort();
    if (loading) {
      this.status.replaceChildren(h("span", { class: "spin" }),
        h("span", {}, t({ initial: "tree.loadingInitial", sync: "tree.syncStarted" }[loading] || "tree.loadingVersions")));
      this.status.classList.add("loading");
    } else {
      this.status.textContent = times.length ? t("tree.lastSynced", { time: formatTime(times.at(-1)) }) : "";
      this.status.classList.remove("loading");
    }
  }

  // --- サーバーの並べ替え(ドラッグ&ドロップ。設計書 §3.2) -------------------------------------
  onServerPointerDown(e, server) {
    if (e.target.closest(".node-tool") || this.reorder?.active()) return;
    this.reorder = startReorder(e, {
      ids: this.data.servers.map((s) => s.serverId),
      sourceId: server.serverId,
      rows: () => [...this.el.querySelectorAll(":scope > li[data-server-id]")].map((li) => [Number(li.dataset.serverId), li]),
      area: () => this.root,
      label: [icon("server"), h("span", {}, server.name)],
      onBegin: () => this.render(),
      onEnd: (order) => {
        this.reorder = null;
        if (order) this.saveOrder(order);
        else this.render(); // 取り消した: 元の開閉の状態で描き直す
      },
    });
  }

  /** ツリーの並び(有効なサーバーだけ)を保存する。無効なサーバーは、今の位置のまま残す */
  async saveOrder(order) {
    const byId = new Map(this.data.servers.map((s) => [s.serverId, s]));
    this.data = { ...this.data, servers: order.map((id) => byId.get(id)) };
    this.render(); // 保存を待たずに表示へ反映する(保存したら serversChanged で読み直す)
    try {
      const all = (await call("listServers")).map((s) => s.serverId);
      const shown = new Set(order);
      let k = 0;
      await call("reorderServers", { serverIds: all.map((id) => (shown.has(id) ? order[k++] : id)) });
    } catch (err) {
      toast(t(`errors.${err.code || "connection_failed"}`));
      this.refresh().catch(() => {});
    }
  }

  /** 戻る・進むボタンの押せる状態 */
  setNav({ canBack, canForward }) {
    this.backButton.disabled = !canBack;
    this.forwardButton.disabled = !canForward;
  }

  /** そのプロジェクトが見えるように、畳んでいるサーバー・親プロジェクトを開く(開閉の保存も更新する) */
  revealProject(serverId, projectId) {
    const server = this.data?.servers.find((s) => s.serverId === serverId);
    if (!server) return;
    const path = (nodes) => {
      for (const n of nodes) {
        if (n.projectId === projectId) return [n];
        const r = path(n.children);
        if (r) return [n, ...r];
      }
      return null;
    };
    const chain = path(server.projects);
    if (!chain) return;
    const set = this.collapsed;
    const before = set.size;
    set.delete(`s:${serverId}`);
    for (const n of chain.slice(0, -1)) set.delete(`p:${serverId}:${n.projectId}`);
    if (set.size === before) return;
    this.app.settings = { ...this.app.settings, tree_collapsed: [...set] };
    this.app.saveSetting("tree_collapsed", [...set]);
  }

  toggle(token) {
    const set = this.collapsed;
    if (set.has(token)) set.delete(token);
    else set.add(token);
    // 保存の完了を待たずに表示へ反映する(render は app.settings を見るので先に書き換える)
    this.app.settings = { ...this.app.settings, tree_collapsed: [...set] };
    this.render();
    this.app.saveSetting("tree_collapsed", [...set]);
  }

  // ↑↓: 選択を移動(サーバーの見出し行は「すべて」と同じ選択なので飛ばす)、←→: 折りたたみ・展開
  onKey(e) {
    const rows = [...this.el.querySelectorAll("[role=treeitem]")].filter((li) => li.dataset.key);
    const idx = rows.findIndex((li) => li.dataset.key === selectionKey(this.app.selection));
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      const next = rows[Math.max(0, Math.min(rows.length - 1, idx + (e.key === "ArrowDown" ? 1 : -1)))];
      next?.querySelector(".node")?.click();
    } else if ((e.key === "ArrowLeft" || e.key === "ArrowRight") && idx >= 0) {
      const token = rows[idx].dataset.token;
      if (!token) return;
      e.preventDefault();
      if (this.collapsed.has(token) === (e.key === "ArrowRight")) this.toggle(token);
    }
  }

  // サーバー・プロジェクトの横の「表示するチケット」ボタン。絞っているものでは常に表示し、
  // 自分で設定したものは強調する(継承しているものは控えめに)。ほかは行にマウスを乗せたときだけ表示する。
  // p を省略するとサーバー(既定)のボタン
  relationsButton(server, p = null, depth = 0) {
    const target = p || server;
    const restricted = !sameRelations(target.relations, DEFAULT_RELATIONS);
    const list = target.relations.length ? target.relations.map((r) => t(`tree.relation.${r}`)).join("、") : t("tree.relationsNone");
    const summary = t("tree.relationsSummary", { list });
    const from = depth === 1 ? "tree.relationsFromServer" : "tree.relationsInherited";
    const title = !restricted ? t("tree.visibleRelations") : (target.relationsOwn || !p ? summary : t(from, { summary }));
    const state = !restricted ? "" : (target.relationsOwn ? "own" : "inherited");
    return h("button", { type: "button", class: `node-tool node-filter ${state}`.trim(), title,
      "aria-label": `${t("tree.visibleRelations")}: ${target.name}`, "aria-haspopup": "menu",
      onClick: (e) => {
        e.stopPropagation();
        const r = e.currentTarget.getBoundingClientRect();
        this.relationsMenu(r.right + 4, r.top, server.serverId, p?.projectId ?? null, depth === 1);
      } }, icon("filter"));
  }

  // サーバーの名前の横の歯車ボタン: そのサーバーの設定(名前・URL・APIキーなど)を開く
  serverSettingsButton(server) {
    return h("button", { type: "button", class: "node-tool node-gear", title: t("tree.serverSettingsShort"),
      "aria-label": t("tree.serverSettings", { name: server.name }),
      onClick: (e) => {
        e.stopPropagation();
        this.openServerSettings(server.serverId);
      } }, icon("gear"));
  }

  async openServerSettings(serverId) {
    try {
      const sv = (await call("listServers")).find((x) => x.serverId === serverId);
      if (sv) this.app.openServerDialog(sv);
    } catch (err) {
      toast(t(`errors.${err.code || "connection_failed"}`));
    }
  }

  // プロジェクトの横の歯車ボタン: 通知・マイルストーンの表示の設定を開く
  settingsButton(server, p) {
    return h("button", { type: "button", class: "node-tool node-gear", title: t("tree.projectSettingsShort"),
      "aria-label": t("tree.projectSettings", { name: p.name }), "aria-haspopup": "menu",
      onClick: (e) => {
        e.stopPropagation();
        const r = e.currentTarget.getBoundingClientRect();
        this.projectSettingsMenu(r.right + 4, r.top, server.serverId, p.projectId);
      } }, icon("gear"));
  }

  // プロジェクトの設定(継承あり)。変えるたびに開き直して、今の値を描き直す
  async projectSettingsMenu(x, y, serverId, projectId, focusLabel = null) {
    const ps = await call("getProjectSettings", { serverId, projectId });
    const options = [
      { label: t("menu.inherit"), value: null }, { label: t("menu.on"), value: true }, { label: t("menu.off"), value: false },
    ];
    const seg = (key, label, extra) => ({
      segmented: {
        label, options, value: ps[key].value,
        onChange: (value) => call("setProjectSetting", { serverId, projectId, key, value })
          .then(() => this.refresh())
          .then(() => this.projectSettingsMenu(x, y, serverId, projectId, label)),
      },
      hint: [t("menu.currently", { value: ps[key].effective ? t("menu.on") : t("menu.off") }), extra].filter(Boolean).join(" · "),
    });
    const target = this.findProject(serverId, projectId);
    contextMenu(x, y, [
      { label: t("tree.projectSettings", { name: target?.name ?? "" }), hint: true },
      { sep: true },
      seg("notify", t("menu.notifications")),
      seg("watch_versions", t("menu.showVersions"), t("menu.appliesToSubprojects")),
      seg("watch_news", t("menu.watchNews"), t("menu.appliesToSubprojects")),
    ], { focusLabel });
  }

  findVersion(serverId, versionId) {
    const server = this.data?.servers.find((s) => s.serverId === serverId);
    const find = (nodes) => {
      for (const n of nodes) {
        const v = n.versions.find((x) => x.versionId === versionId) || find(n.children);
        if (v) return v;
      }
      return null;
    };
    return server ? find(server.projects) : null;
  }

  findProject(serverId, projectId) {
    const server = this.data?.servers.find((s) => s.serverId === serverId);
    const find = (nodes) => {
      for (const n of nodes) {
        if (n.projectId === projectId) return n;
        const r = find(n.children);
        if (r) return r;
      }
      return null;
    };
    return server ? find(server.projects) : null;
  }

  // 「表示するチケット」を選ぶメニュー。プロジェクトでは、上で[親と同じ|独自]を切り替え、独自のときだけ
  // 下のチェックを変えられる。サーバー(projectId が null)では既定を選ぶ。変えるたびに開き直して描き直す
  relationsMenu(x, y, serverId, projectId, isRoot, focusLabel = null) {
    const server = this.data?.servers.find((s) => s.serverId === serverId);
    const target = projectId === null ? server : this.findProject(serverId, projectId);
    if (!target) return;
    const reopen = (label) => this.relationsMenu(x, y, serverId, projectId, isRoot, label);
    const save = async (value, label) => {
      if (projectId === null) {
        // サーバーの既定: 標準の既定(担当・グループ・ウォッチ)にしたら「既定から変えていない」として保存する
        await call("setServerSetting", { serverId, key: "visible_relations",
          value: value && sameRelations(value, DEFAULT_RELATIONS) ? null : value });
      } else {
        await call("setProjectSetting", { serverId, projectId, key: "visible_relations", value });
      }
      await Promise.all([this.refresh(), this.app.list.refresh()]);
      reopen(label);
    };
    const own = projectId === null || target.relationsOwn;
    const title = t("tree.visibleRelationsFor", { name: target.name });
    const items = [];
    if (projectId === null) {
      items.push({ label: title, hint: true });
    } else {
      // 最上位のプロジェクトはサーバーの既定を、ほかは親プロジェクトの設定を引き継ぐ。
      // 独自にしたときは、引き継いでいた値から始める
      const inheritLabel = isRoot ? t("tree.relationsServer") : t("tree.relationsInherit");
      const ownLabel = t("tree.relationsOwnMode");
      items.push({ segmented: { label: title, value: own,
        options: [{ label: inheritLabel, value: false }, { label: ownLabel, value: true }],
        onChange: (v) => {
          if (v === own) return reopen(v ? ownLabel : inheritLabel);
          save(v ? [...target.relations] : null, v ? ownLabel : inheritLabel);
        } } });
    }
    items.push({ sep: true });
    for (const rel of RELATIONS) {
      const label = t(`tree.relation.${rel}`);
      items.push({
        label, checked: target.relations.includes(rel), disabled: !own,
        onClick: () => {
          const next = target.relations.includes(rel) ? target.relations.filter((r) => r !== rel)
            : RELATIONS.filter((r) => r === rel || target.relations.includes(r));
          // すべて外してもよい(表示するものがないプロジェクトはツリーから消える。戻すには、サーバーの下の
          // 「すべてのプロジェクトを表示」のリンクを使う)
          save(next, label);
        },
      });
    }
    items.push({ sep: true },
      { label: projectId === null ? t("tree.visibleRelationsServerHint") : t("tree.visibleRelationsHint"), hint: true });
    contextMenu(x, y, items, { focusLabel });
  }

  async menu(e, sel) {
    if (sel.kind === "news") {
      // ニュース: Redmine のプロジェクトのニュースのページを開く
      const ps = await call("getProjectSettings", { serverId: sel.serverId, projectId: sel.projectId });
      contextMenu(e.clientX, e.clientY, [
        { label: t("menu.markAllRead"), onClick: () => call("markNewsRead", { serverId: sel.serverId, projectId: sel.projectId }) },
        ...(ps.url ? this.app.openMenuItems(() => `${ps.url}/news`) : []),
      ]);
      return;
    }
    if (sel.kind === "version") {
      const server = this.data.servers.find((x) => x.serverId === sel.serverId);
      const url = `${server?.url}/versions/${sel.versionId}`;
      contextMenu(e.clientX, e.clientY, this.app.openMenuItems(() => url));
      return;
    }
    const items = [{ label: t("menu.markAllRead"), onClick: () => call("markAllRead", { serverId: sel.serverId ?? null, projectId: sel.projectId ?? null }) }];
    const server = this.data.servers.find((s) => s.serverId === sel.serverId);
    // 開き方は、ほかのメニューと同じく「Remiで開く」「外部ブラウザで開く」(開く場所の設定に従う)
    let url = null;
    if (sel.kind === "project") {
      // 設定は行の右端のボタン(フィルタ・歯車)から開く。右クリックは操作だけにする
      const ps = await call("getProjectSettings", { serverId: sel.serverId, projectId: sel.projectId });
      url = ps.url;
    } else if (server) {
      url = server.url;
    }
    if (url) items.push(...this.app.openMenuItems(() => url));
    contextMenu(e.clientX, e.clientY, items);
  }
}
