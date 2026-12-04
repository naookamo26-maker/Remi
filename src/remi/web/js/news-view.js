// 右ペイン: ニュースを選んだときの表示。題名・投稿者・日時と、概要・本文(設計書 §5.6)
import { h } from "./dom.js";
import { formatDateHeading, formatTime, t } from "./i18n.js";
import { icon } from "./icons.js";

/** @typedef {import("./types.js").NewsData} NewsData */

/**
 * @param {NewsData} d
 * @param {import("./main.js").App} app
 */
export function renderNews(d, app) {
  const openBtn = h("button", { type: "button", class: "btn icon-only", title: t("conv.openRedmineHint"),
    "aria-label": t("conv.openRedmine"), onClick: (e) => app.openRedmine(d.url, { external: e.shiftKey }) }, icon("external"));
  const when = d.createdOn ? `${formatDateHeading(d.createdOn)} ${formatTime(d.createdOn)}` : "";
  const header = h("header", { class: "conv-header" },
    h("div", { class: "top" },
      h("div", { class: "titles" },
        h("div", { class: "crumb" }, [...d.breadcrumb, t("tree.news")].join(" › ")),
        h("h1", {}, icon("news"), " ", d.title)),
      h("div", { class: "actions" }, openBtn)),
    h("div", { class: "fields" },
      d.authorName ? h("span", { class: "static" }, d.authorName) : null,
      when ? h("span", { class: "static" }, when) : null));
  const content = (html) => {
    const el = h("div", { class: "content md" });
    el.innerHTML = html; // バックエンドで、許可したタグだけに絞ってある(render/markup.py)
    return el;
  };
  const body = h("div", { class: "timeline news-body", tabindex: "0", "aria-label": d.title,
    onClick: (e) => onLinkClick(e, d, app) },
    d.summary ? h("div", { class: "msg description" },
      h("div", { class: "body" }, h("div", { class: "who" }, h("b", {}, t("news.summary"))),
        h("div", { class: "bubble" }, h("div", { class: "content" }, d.summary)))) : null,
    d.descriptionHtml ? h("div", { class: "msg" },
      h("div", { class: "body" }, h("div", { class: "bubble" }, content(d.descriptionHtml)))) : null);
  return h("div", { class: "version-view news-view" }, header, body);
}

/** 本文中のリンク: #123 はチケット(持っていなければブラウザ)、ほかは会話と同じ開き方 */
function onLinkClick(e, d, app) {
  const a = e.target.closest("a");
  if (!a) return;
  e.preventDefault();
  const href = a.getAttribute("href") || "";
  const m = href.match(/^remi:\/\/issue\/(\d+)(?:#note-(\d+))?/);
  if (m) {
    app.openIssueOrBrowser(d.serverId, Number(m[1]), m[2] ? Number(m[2]) : null);
  } else if (!href.startsWith("remi://") && !href.startsWith("/attachments/")) {
    app.openLink(href, { serverUrl: d.url.replace(/\/news\/\d+$/, ""), external: e.shiftKey });
  }
}
