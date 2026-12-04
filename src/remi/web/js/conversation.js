// 右ペイン: 会話ビュー(設計書 §5.2, §6、モック「メインウィンドウ」右)
// ヘッダ(issue-header.js)・会話(timeline.js)・入力欄(composer.js)をまとめ、読み込み・スクロール・送信の流れを受け持つ。
import { call } from "./api.js";
import { Composer } from "./composer.js";
import { clear, h, spinner, toast } from "./dom.js";
import { t } from "./i18n.js";
import { icon } from "./icons.js";
import { IssueHeader } from "./issue-header.js";
import { pendingMessage, renderTimeline } from "./timeline.js";
import { confirmDialog, contextMenu, lightbox } from "./ui.js";
import { renderNews } from "./news-view.js";
import { renderVersion } from "./version-view.js";

/** @typedef {import("./types.js").ConversationData} ConversationData */
/** @typedef {import("./types.js").EditOptions} EditOptions */
/** @typedef {import("./types.js").FieldChange} FieldChange */
/** @typedef {import("./types.js").FieldKey} FieldKey */

const PAGE = 50;
const NEAR_BOTTOM = 40; // px。これより最下部に近ければ「最下部を見ている」とみなす

const issueKey = (d) => (d ? `${d.serverId}:${d.issueId}` : "");

export class Conversation {
  constructor(app) {
    this.app = app;
    /** @type {ConversationData|null} 表示中のチケット */
    this.data = null;
    this.limit = PAGE;
    /** @type {Map<string, string>} 送信中のチケット(issueKey → 送った本文)。別のチケットへ移っても状態が混ざらない */
    this.inFlight = new Map();
    /** @type {Partial<Record<FieldKey, FieldChange>>} ヘッダで選んだ、送信前の変更 */
    this.changes = {};
    /** @type {EditOptions|null} ヘッダの選択肢(Redmineに問い合わせて別に読み込む) */
    this.editOptions = null;
    /**
     * @type {import("./types.js").WritePermissions|null} 書き込めるか(null: まだ分からない)。
     * 選択肢を読み直す間も、同じチケットのあいだは前の値を使う(入力欄が一瞬有効になるのを避ける)
     */
    this.permissions = null;
    /** @type {import("./types.js").IssueDetails|null} 「詳細」の項目(開いたときに読み込む) */
    this.details = null;
    /** 上へスクロールして読んでいる間に届いた、他の人の新着コメントの数(「新着」ボタンに出す) */
    this.newCount = 0;
    this.header = new IssueHeader(this);
    /** @type {Composer|null} */
    this.composer = null;
    this.root = h("section", { class: "pane pane-conv", "aria-label": t("conv.label") });
    this.showEmpty();
  }

  get sending() {
    return this.inFlight.has(issueKey(this.data));
  }

  showEmpty(message = t("conv.selectIssue")) {
    this._loadSeq = (this._loadSeq || 0) + 1; // 読み込み中のチケットの応答・表示のタイマーは、もう使わない
    this.data = null;
    this.version = null;
    this.news = null;
    this._versionToken = null; // 読み込み中のバージョン・ニュースの表示は描かない
    this.composer = null;
    clear(this.root).append(h("div", { class: "welcome" }, h("p", { class: "muted" }, message)));
  }

  /**
   * ニュースの本文を表示する。markRead なら既読にする(設計書 §5.6)
   * @param {number} serverId
   * @param {number} newsId
   * @returns {Promise<import("./types.js").NewsData|null>} 表示したニュース(なくなっていた・別の表示へ移ったときは null)
   */
  async showNews(serverId, newsId, { markRead = true } = {}) {
    const token = Symbol();
    this._versionToken = token;
    this._loadSeq = (this._loadSeq || 0) + 1;
    this.data = null;
    this.composer = null;
    let d;
    try {
      d = await call("getNews", { serverId, newsId, markRead });
    } catch (e) {
      if (this._versionToken === token) this.showEmpty(t("news.select"));
      if (e.code !== "not_found") throw e;
      return null;
    }
    if (this._versionToken !== token) return null;
    this.version = null;
    this.news = { serverId, newsId };
    clear(this.root).append(renderNews(d, this.app));
    return d;
  }

  /**
   * バージョンの概要と変化の記録を表示する。markRead なら、変化を見たことにする
   * @param {number} serverId
   * @param {number} versionId
   */
  async showVersion(serverId, versionId, { markRead = true } = {}) {
    const token = Symbol();
    this._versionToken = token;
    this._loadSeq = (this._loadSeq || 0) + 1; // 読み込み中のチケットの応答・表示のタイマーは、もう使わない
    this.data = null; // 閉じたチケットの内容は使わない(読み込み中にチケットを開いたら、load が token を消す)
    this.composer = null;
    let d;
    try {
      d = await call("getVersion", { serverId, versionId, markRead });
    } catch (e) {
      if (this._versionToken === token) this.showEmpty();
      if (e.code !== "not_found") throw e;
      return;
    }
    // 読み込みの間に、チケットを開いた・別の項目を選んだときは描かない
    if (this._versionToken !== token) return;
    this.version = { serverId, versionId };
    clear(this.root).append(renderVersion(d, this.app));
  }

  showWelcome() {
    this._loadSeq = (this._loadSeq || 0) + 1; // 読み込み中のチケットの応答・表示のタイマーは、もう使わない
    this.data = null;
    this.version = null;
    this.news = null;
    this.composer = null;
    clear(this.root).append(h("div", { class: "welcome" },
      h("h2", {}, t("welcome.title")),
      h("p", { class: "muted" }, t("welcome.body")),
      h("button", { type: "button", class: "btn primary", onClick: () => this.app.openServerDialog() }, icon("plus"), t("welcome.addServer"))));
  }

  // --- 読み込みと描画 -------------------------------------------------------------
  // 開く(open=true)と既読にする。届いた更新で描き直すときは markRead を app が判断する
  async load(serverId, issueId, { markRead = true, keepScroll = false, resetLimit = false } = {}) {
    if (resetLimit) this.limit = PAGE;
    this._versionToken = null; // 読み込み中のバージョン・ニュースの表示は描かない
    this.version = null;
    this.news = null;
    // 別のチケットを開くとき、少し待っても表示できなければ、読み込み中と出す(前のチケットが残ったままにしない)
    const seq = (this._loadSeq = (this._loadSeq || 0) + 1);
    const loadingTimer = issueKey(this.data) !== `${serverId}:${issueId}`
      ? setTimeout(() => { if (this._loadSeq === seq) this.showLoading(); }, 250) : null;
    let data;
    try {
      data = await call("getConversation", { serverId, issueId, limit: this.limit, markRead });
    } catch (e) {
      clearTimeout(loadingTimer);
      if (this._loadSeq !== seq) return; // 古い読み込みの失敗は、新しい表示に影響させない
      if (e.code === "not_found") {
        // 削除された: 開いていた扱いも外す(残すと、存在しないチケットを同期が確かめ続ける)
        const cur = this.app.current;
        if (cur && cur.serverId === serverId && cur.issueId === issueId) this.app.closeIssue();
        return; // すでに閉じた・別の表示に移っているときは、その表示を変えない
      }
      // 別のチケットを開こうとして失敗した: 読み込み中(または前のチケット)のままにせず、原因と再試行の手段を出す。
      // すでにそのチケットを表示している(更新の失敗)ときは、表示を残して呼び出し側の通知に任せる
      if (issueKey(this.data) !== `${serverId}:${issueId}`) {
        const cur = this.app.current;
        if (cur && cur.serverId === serverId && cur.issueId === issueId) this.showLoadError(serverId, issueId, e.code);
        return;
      }
      throw e;
    }
    clearTimeout(loadingTimer);
    if (this._loadSeq !== seq) return; // もっと新しい読み込みを始めた: 古い応答で新しい表示を上書きしない
    const cur = this.app.current;
    if (!cur || cur.serverId !== serverId || cur.issueId !== issueId) return; // 別のチケットに移った
    const sameIssue = issueKey(this.data) === issueKey(data);
    if (sameIssue && this.data.updatedOn !== data.updatedOn) {
      // チケットが更新された(ほかの人がステータス・担当者などを変えた): ヘッダの選択肢(今の値・移れるステータス)と
      // 「詳細」の値を読み直す。送信前の変更(changes)は残す。権限は、読み直す間も前の値を使う
      this.editOptions = null;
      this.details = null;
    }
    if (!sameIssue) {
      this.changes = {};
      this.editOptions = null;
      this.permissions = null;
      this.details = null;
      this.editingNote = null;
    }
    const prev = this.timeline;
    const atBottom = this.isNearBottom();
    const prevScroll = prev ? prev.scrollTop : 0;
    const prevHeight = prev ? prev.scrollHeight : 0;
    // 上へスクロールして読んでいる間に届いた他の人の新着は、数えて「新着」ボタンに出す(最下部を見ていれば、数えない)
    if (!sameIssue || atBottom) this.newCount = 0;
    else if (!keepScroll) {
      const known = Math.max(0, ...this.data.journals.map((j) => j.journalId));
      this.newCount += data.journals.filter((j) => j.journalId > known && j.html && !j.mine).length;
    }
    this.data = data;
    this.render(sameIssue);
    const tl = this.timeline;
    if (sameIssue && keepScroll) {
      // 過去分を読み込んだ: 表示位置を保つ
      tl.scrollTop = tl.scrollHeight - prevHeight + prevScroll;
    } else if (!sameIssue || atBottom) {
      const firstUnread = tl.querySelector(".unread-sep");
      if (!sameIssue && firstUnread) firstUnread.scrollIntoView({ block: "start" });
      else tl.scrollTop = tl.scrollHeight;
    } else {
      tl.scrollTop = prevScroll;
    }
    this.stickBottom = this.isNearBottom();
    if (!this.editOptions) this.loadEditOptions(serverId, issueId);
    if (!this.details && this.app.settings.issue_details_open) this.loadDetails();
  }

  /** 「詳細」の項目(今の値と選択肢)を読み込む。開いたとき・開いたままチケットを開いたときに呼ぶ */
  async loadDetails() {
    const d = this.data;
    if (!d) return;
    const token = Symbol();
    this._detailsToken = token;
    this.header.showDetailsLoading();
    try {
      const details = await call("getIssueDetails", { serverId: d.serverId, issueId: d.issueId });
      if (this._detailsToken !== token || issueKey(this.data) !== issueKey(d)) return;
      this.details = details;
      this.header.fillDetails();
    } catch (e) {
      if (this._detailsToken === token) this.header.showDetailsError(e.code);
    }
  }

  // ヘッダで変更できる項目の選択肢を、表示とは別に読み込む(Redmineへの問い合わせを伴うため)
  async loadEditOptions(serverId, issueId) {
    try {
      const opts = await call("getEditOptions", { serverId, issueId });
      const d = this.data;
      if (!d || d.serverId !== serverId || d.issueId !== issueId) return;
      this.editOptions = opts;
      const before = JSON.stringify(this.permissions);
      this.permissions = opts.permissions;
      this.header.fill();
      this.composer?.update();
      // 権限が分かったら、コメントの「⋯」メニュー・添付の削除ボタンを出すために描き直す
      if (before !== JSON.stringify(opts.permissions)) this.refreshTimeline();
    } catch (e) {
      // 別のチケットに移っていたら、前のチケットの失敗を、いまのチケットのヘッダに出さない
      const d = this.data;
      if (d && d.serverId === serverId && d.issueId === issueId) this.header.showError(e.code);
    }
  }

  /**
   * 送信中のチケットの結果を、バックエンドに問い合わせ直す。SSE の再接続やイベントのあふれで noteFinished を
   * 受け取り損ねると、送信中のまま(送信ボタンを押せないまま)になるため(再接続したときに呼ぶ)。
   */
  async recoverSends() {
    for (const key of [...this.inFlight.keys()]) {
      const [serverId, issueId] = key.split(":").map(Number);
      try {
        const st = await call("getSendResult", { serverId, issueId });
        if (st.pending) continue; // まだ送っている: 結果は noteFinished で届く
        // 結果が残っていなければ(バックエンドが作り直されたなど)、失敗として扱う(本文は下書きに残っている)
        const r = st.result || { error: "connection_failed", detail: "" };
        this.noteFinished({ serverId, issueId, ...r });
      } catch {
        // 問い合わせられない(バックエンドが落ちている)ときは、次の再接続で試す
      }
    }
  }

  isNearBottom() {
    const tl = this.timeline;
    return !!tl && tl.isConnected && tl.scrollHeight - tl.scrollTop - tl.clientHeight < NEAR_BOTTOM;
  }

  render(sameIssue) {
    const d = this.data;
    const header = this.header.render(d);
    const timeline = h("div", { class: "timeline", role: "log", "aria-label": t("conv.timeline"),
      onClick: (e) => this.onTimelineClick(e),
      onScroll: () => {
        this.stickBottom = this.isNearBottom();
        if (this.stickBottom) {
          this.clearNew();
          this.app.flushRead(); // 最下部まで見たので、待っていた新着を既読にする
        }
      } });
    // 画像の読み込みで高さが変わっても、最下部を見ていたら最下部を保つ
    timeline.addEventListener("load", (e) => {
      if (e.target.tagName === "IMG" && this.stickBottom) timeline.scrollTop = timeline.scrollHeight;
    }, true);
    if (sameIssue && this.composer?.el.isConnected) {
      // 同じチケットの更新では入力欄を作り直さない(入力中のフォーカス・カーソル位置・IMEの変換・
      // 元に戻す履歴・プレビューの状態を保つ)
      this.headerEl.replaceWith(header);
      this.timeline.replaceWith(timeline);
    } else {
      this.composer = new Composer(this, d);
      clear(this.root).append(header, timeline, this.composer.el);
    }
    this.headerEl = header;
    this.timeline = timeline;
    renderTimeline(timeline, d, { actions: this, onLoadMore: () => {
      this.limit += PAGE;
      this.load(d.serverId, d.issueId, { markRead: false, keepScroll: true });
    } });
    if (this.sending) timeline.append(pendingMessage(this.composer.pendingParts()));
    this.updateNewButton();
    this.composer.update();
  }

  /** 読み込み中の表示(別のチケットを開いて、表示まで時間がかかるとき) */
  showLoading() {
    this.data = null;
    this.composer = null;
    this.timeline = null;
    clear(this.root).append(h("div", { class: "welcome" },
      h("p", { class: "muted loading" }, spinner(), t("conv.paneLoading"))));
  }

  /** 読み込みに失敗した(別のチケットを開こうとしたとき): 原因と、もう一度読み込むボタン */
  showLoadError(serverId, issueId, code) {
    this.data = null;
    this.composer = null;
    this.timeline = null;
    clear(this.root).append(h("div", { class: "welcome" }, h("div", { class: "load-error", role: "alert" },
      h("p", { class: "title" }, t("conv.loadFailed")),
      h("p", { class: "muted" }, t(`errors.${code || "connection_failed"}`)),
      h("button", { type: "button", class: "btn primary", onClick: () => this.app.openIssue(serverId, issueId) },
        t("conv.reload")))));
  }

  // --- 新着ボタン(上へスクロールして読んでいる間に新着が届いたとき) -----------------------------
  updateNewButton() {
    this.newButton?.remove();
    this.newButton = null;
    if (!this.newCount || !this.timeline) return;
    // タイムラインの最下部に貼り付く(スクロールしても、見えている範囲の右下に残る)
    this.newButton = h("button", { type: "button", class: "btn primary new-messages",
      onClick: () => this.jumpToNew() }, t("conv.newMessages", { count: this.newCount }));
    this.timeline.append(this.newButton);
  }

  clearNew() {
    if (!this.newCount) return;
    this.newCount = 0;
    this.updateNewButton();
  }

  jumpToNew() {
    if (!this.timeline) return;
    this.timeline.scrollTop = this.timeline.scrollHeight;
    this.clearNew();
    this.app.flushRead();
  }

  /**
   * ヘッダで選んだ変更を記録し、チップと送信ボタンに反映する。change が null なら取り消す。
   * @param {FieldKey} key
   * @param {FieldChange|null} change
   * @param {{refill?: boolean}} [opts] refill: 選択欄も描き直す(チップの×から取り消したとき)
   */
  setChange(key, change, { refill = true } = {}) {
    if (change) this.changes[key] = change;
    else delete this.changes[key];
    if (refill) this.header.fill();
    this.composer?.renderChips();
    this.composer?.update();
  }

  // --- コメントの編集・削除、添付の削除(Redmineと同じ権限で) --------------------------------
  /** 表示中の位置を保って、会話を描き直す */
  refreshTimeline() {
    if (!this.data || !this.timeline) return;
    const top = this.timeline.scrollTop;
    this.render(true);
    this.timeline.scrollTop = top;
  }

  /** このコメントを編集・削除できるか(Redmineの Journal#editable_by? と同じ) @param {import("./types.js").Journal} j */
  canEditNote(j) {
    const p = this.permissions;
    return !!p && !!j.html && (p.editNotes === "all" || (p.editNotes === "own" && j.mine));
  }

  noteTools(j) {
    // 権限が分かるまでは出さない(読み込み後に描き直す)。分かってからは、編集・削除できないコメントでも
    // 「⋯」を出し、項目をグレーアウトして理由を示す
    if (!this.permissions || !j.html || this.editingNote?.journalId === j.journalId) return null;
    return h("button", { type: "button", class: "msg-menu", "aria-label": t("conv.noteActions"), title: t("conv.noteActions"),
      "aria-haspopup": "menu", onClick: (e) => {
        const r = e.currentTarget.getBoundingClientRect();
        const can = this.canEditNote(j);
        contextMenu(r.left, r.bottom + 4, [
          { label: t("conv.editNote"), disabled: !can, onClick: () => this.startEdit(j) },
          { label: t("conv.deleteNote"), disabled: !can, onClick: () => this.deleteNote(j) },
          ...(can ? [] : [{ sep: true }, { label: t("conv.noEditNote"), hint: true }]),
        ]);
      } }, "⋯");
  }

  startEdit(j) {
    this.editingNote = { journalId: j.journalId, text: j.notes, private: j.private, saving: false };
    this.refreshTimeline();
    const area = this.timeline?.querySelector(".note-editor textarea");
    area?.focus();
    area?.setSelectionRange(area.value.length, area.value.length); // 続きから書けるよう、末尾にカーソルを置く
  }

  /** 編集中のコメントの編集欄。描き直しても書きかけの内容が残るよう、入力は editingNote に持つ */
  noteEditor(j) {
    const e = this.editingNote;
    if (!e || e.journalId !== j.journalId) return null;
    const area = h("textarea", { "aria-label": t("conv.editNote"), disabled: e.saving,
      onInput: () => { e.text = area.value; },
      onKeydown: (ev) => {
        if (ev.key === "Enter" && (ev.ctrlKey || ev.metaKey)) { ev.preventDefault(); this.saveEdit(); }
        if (ev.key === "Escape") { ev.preventDefault(); ev.stopPropagation(); this.cancelEdit(); }
      } });
    area.value = e.text; // textarea の中身は value 属性では設定できないので、ここで入れる
    const priv = this.permissions?.privateNotes ? h("label", {},
      h("input", { type: "checkbox", checked: e.private, disabled: e.saving, onChange: (ev) => { e.private = ev.target.checked; } }),
      t("conv.sendPrivate")) : null;
    return h("div", { class: "bubble note-editor" }, area,
      h("div", { class: "actions" }, priv, h("span", { class: "spacer" }),
        h("button", { type: "button", class: "btn", disabled: e.saving, onClick: () => this.cancelEdit() }, t("common.cancel")),
        h("button", { type: "button", class: "btn primary", disabled: e.saving, onClick: () => this.saveEdit() }, t("common.save"))));
  }

  cancelEdit() {
    this.editingNote = null;
    this.refreshTimeline();
  }

  async saveEdit() {
    const e = this.editingNote;
    const d = this.data;
    if (!e || !d || e.saving) return;
    const j = d.journals.find((x) => x.journalId === e.journalId);
    if (!e.text.trim()) {
      // 空にして保存するのは、削除と同じ
      this.cancelEdit();
      if (j) this.deleteNote(j);
      return;
    }
    e.saving = true;
    this.refreshTimeline();
    try {
      await call("editNote", { serverId: d.serverId, issueId: d.issueId, journalId: e.journalId, notes: e.text,
        private: this.permissions?.privateNotes ? e.private : null });
      if (this.editingNote === e) this.editingNote = null; // 新しい内容は dataChanged で届く
      this.refreshTimeline();
    } catch (err) {
      e.saving = false;
      this.refreshTimeline();
      toast(t("conv.editNoteFailed", { reason: t(`errors.${err.code || "connection_failed"}`) }));
    }
  }

  async deleteNote(j) {
    const d = this.data;
    // 項目の変更も行った更新なら、Redmineは本文だけを消す(変更の記録は残る)
    const body = j.details.length ? t("conv.deleteNoteKeepChanges") : t("conv.deleteNoteBody");
    if (!d || !(await confirmDialog(t("conv.deleteNote"), body, t("common.delete"), { danger: true }))) return;
    try {
      await call("editNote", { serverId: d.serverId, issueId: d.issueId, journalId: j.journalId, notes: "" });
    } catch (err) {
      toast(t("conv.editNoteFailed", { reason: t(`errors.${err.code || "connection_failed"}`) }));
    }
  }

  /** 添付の「⋯」メニュー(削除)。Redmineでは、チケットを編集できる人だけが削除できる。できないときはグレーアウトする */
  attachmentTools(det) {
    if (!this.permissions || det.kind !== "attachment" || !det.url || !det.attachmentId) return null;
    return h("button", { type: "button", class: "msg-menu", "aria-label": t("conv.fileActions"), title: t("conv.fileActions"),
      "aria-haspopup": "menu", onClick: (e) => {
        const r = e.currentTarget.getBoundingClientRect();
        const can = !!this.permissions.editFields;
        contextMenu(r.left, r.bottom + 4, [
          { label: t("conv.deleteFile"), disabled: !can, onClick: () => this.deleteAttachment(det) },
          ...(can ? [] : [{ sep: true }, { label: t("conv.noDeleteFile"), hint: true }]),
        ]);
      } }, "⋯");
  }

  async deleteAttachment(det) {
    const d = this.data;
    if (!d || !(await confirmDialog(t("conv.deleteFile"), t("conv.deleteFileBody", { name: det.filename }),
      t("common.delete"), { danger: true }))) return;
    try {
      await call("deleteAttachment", { serverId: d.serverId, issueId: d.issueId, attachmentId: det.attachmentId });
    } catch (err) {
      toast(t("conv.deleteFileFailed", { reason: t(`errors.${err.code || "connection_failed"}`) }));
    }
  }

  // --- 本文中のリンク ---------------------------------------------------------------
  onTimelineClick(e) {
    const a = e.target.closest("a");
    if (!a) return;
    e.preventDefault();
    const href = a.getAttribute("href") || "";
    const d = this.data;
    let m;
    if ((m = href.match(/^remi:\/\/issue\/(\d+)(?:#note-(\d+))?/))) {
      this.app.openIssueOrBrowser(d.serverId, Number(m[1]), m[2] ? Number(m[2]) : null);
    } else if ((m = href.match(/^remi:\/\/note\/(\d+)/))) {
      this.scrollToNote(Number(m[1]));
    } else if (href.startsWith("/attachments/")) {
      const img = a.querySelector("img");
      if (img) lightbox(href, img.getAttribute("alt"));
      else call("openAttachment", { serverId: d.serverId, attachmentId: Number(href.split("/").pop()) });
    } else {
      // http(s)・自動リンクにしたスキーム・mailto
      this.app.openLink(href, { serverUrl: d.url.replace(/\/issues\/\d+$/, ""), external: e.shiftKey });
    }
  }

  scrollToNote(n) {
    const el = this.timeline?.querySelector(`#note-${n}`);
    if (!el) return toast(t("conv.noteNotLoaded"));
    el.scrollIntoView({ block: "center", behavior: "smooth" });
    el.classList.add("highlight");
    setTimeout(() => el.classList.remove("highlight"), 2000);
  }

  // --- 送信 -------------------------------------------------------------------
  async send() {
    const d = this.data;
    const c = this.composer;
    if (!d || !c || c.sendButton.disabled) return;
    const { body, private: isPrivate, uploads } = c.payload();
    const changes = Object.fromEntries(Object.entries(this.changes).map(([k, ch]) => [k, ch.value]));
    this.inFlight.set(issueKey(d), body);
    c.beginSend();
    this.timeline.append(pendingMessage(c.pendingParts()));
    this.timeline.scrollTop = this.timeline.scrollHeight;
    try {
      await call("postNote", { serverId: d.serverId, issueId: d.issueId, body, private: isPrivate, changes, uploads });
    } catch (e) {
      this.noteFinished({ serverId: d.serverId, issueId: d.issueId, error: e.code, detail: e.detail });
    }
  }

  // バックエンドから送信結果が届いた(noteFinished イベント、または送信の受付に失敗した)
  noteFinished(ev) {
    const key = issueKey(ev);
    if (!this.inFlight.has(key)) return;
    const sent = this.inFlight.get(key);
    this.inFlight.delete(key);
    const d = this.data;
    const c = this.composer;
    if (!d || !c || issueKey(d) !== key) return; // 別のチケットを表示中: 開き直したときに下書きから復元される
    this.timeline.querySelector(".msg.pending")?.remove();
    if (ev.error) {
      c.showFailed(ev.error, ev.detail);
    } else {
      c.finishSent(sent);
      this.changes = {};
      this.editOptions = null; // ステータスが変わると遷移できる先も変わるので読み直す
      this.details = null; // 「詳細」の値も読み直す(開いていれば、次に描くときに読み込む)
      c.renderChips();
    }
    c.update();
  }
}
