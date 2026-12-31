// static/markdown.js
// Web 页面 Markdown 渲染与严格 HTML 白名单消毒（18.1.6）。
// 同时支持浏览器环境（优先委托 DOMPurify，离线回退内置白名单解析器）与 Node 测试环境。

const ALLOWED_TAGS = new Set([
  "p", "br", "strong", "em", "u", "code", "pre", "blockquote",
  "ul", "ol", "li", "a", "h1", "h2", "h3", "h4", "table", "thead",
  "tbody", "tr", "th", "td", "hr",
]);

const ALLOWED_ATTR = new Set(["href", "title", "class"]);
const VOID_TAGS = new Set(["br", "hr"]);
const DROP_WITH_CONTENT_TAGS = new Set(["script", "style", "iframe", "object", "embed", "svg", "math"]);
const ALLOWED_URI_REGEXP = /^(?:(?:https?|mailto):|[^a-z]|[a-z+.\-]+(?:[^a-z+.\-:]|$))/i;

function escapeHtml(text) {
  return String(text)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function isSafeHref(rawHref) {
  const cleaned = String(rawHref || "").replace(/[\u0000-\u0020]+/g, "");
  if (!cleaned) return false;
  return ALLOWED_URI_REGEXP.test(cleaned);
}

function sanitizeHtml(rawHtml) {
  if (typeof globalThis.DOMPurify !== "undefined" && typeof globalThis.DOMPurify.sanitize === "function") {
    return globalThis.DOMPurify.sanitize(rawHtml, {
      ALLOWED_TAGS: Array.from(ALLOWED_TAGS),
      ALLOWED_ATTR: Array.from(ALLOWED_ATTR),
      ALLOWED_URI_REGEXP,
    });
  }

  // 无外部 CDN 时的零依赖白名单清洗器：先移除带正文的危险容器，再逐标签白名单过滤。
  let html = String(rawHtml || "");
  for (const bad of DROP_WITH_CONTENT_TAGS) {
    const pairRe = new RegExp(`<${bad}\\b[^>]*>[\\s\\S]*?<\\/${bad}\\s*>`, "gi");
    const openRe = new RegExp(`<\\/?${bad}\\b[^>]*>`, "gi");
    html = html.replace(pairRe, "").replace(openRe, "");
  }
  html = html.replace(/<!--[\s\S]*?-->/g, "");

  return html.replace(/<\/?([a-zA-Z][a-zA-Z0-9]*)\b([^>]*)>/g, (full, rawTag, rawAttrs) => {
    const tag = rawTag.toLowerCase();
    const isClosing = full.startsWith("</");
    if (!ALLOWED_TAGS.has(tag)) {
      return "";
    }
    if (isClosing) {
      return VOID_TAGS.has(tag) ? "" : `</${tag}>`;
    }
    const safeAttrs = [];
    const attrRe = /([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*(?:=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?/g;
    let m;
    while ((m = attrRe.exec(rawAttrs)) !== null) {
      const name = m[1].toLowerCase();
      if (name.startsWith("on") || !ALLOWED_ATTR.has(name)) continue;
      const val = m[2] ?? m[3] ?? m[4] ?? "";
      if (name === "href") {
        if ( tag !== "a" || !isSafeHref(val) ) continue;
        safeAttrs.push(`href="${escapeHtml(val)}"`);
        safeAttrs.push('rel="noopener noreferrer"');
      } else if (name === "class") {
        if (/^[a-zA-Z0-9_\-\s]{1,64}$/.test(val)) {
          safeAttrs.push(`class="${escapeHtml(val)}"`);
        }
      } else if (name === "title") {
        safeAttrs.push(`title="${escapeHtml(val)}"`);
      }
    }
    const attrStr = safeAttrs.length ? " " + safeAttrs.join(" ") : "";
    return `<${tag}${attrStr}>`;
  });
}

function minimalMarkdownToHtml(md) {
  // 离线未加载 marked 时的内置 Markdown 渲染器，覆盖代码块、行内代码、标题、表格、列表和链接。
  const blocks = [];
  let text = String(md || "").replace(/\r\n/g, "\n");

  // 1. 提取围栏代码块
  text = text.replace(/```([a-zA-Z0-9_-]*)\n([\s\S]*?)```/g, (_, lang, code) => {
    const idx = blocks.length;
    const cls = lang ? ` class="language-${escapeHtml(lang)}"` : "";
    blocks.push(`<pre><code${cls}>${escapeHtml(code)}</code></pre>`);
    return `\u0000BLOCK_${idx}\u0000`;
  });

  function renderInline(line) {
    const codes = [];
    let s = line.replace(/`([^`\n]+)`/g, (_, c) => {
      const i = codes.length;
      codes.push(`<code>${escapeHtml(c)}</code>`);
      return `\u0000CODE_${i}\u0000`;
    });
    s = sanitizeHtml(s);
    s = s.replace(/\[([^\]]+)\]\(([^)]+)\)/g, (_, label, url) => {
      if (!isSafeHref(url)) return escapeHtml(label);
      return `<a href="${escapeHtml(url)}" rel="noopener noreferrer">${label}</a>`;
    });
    s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/\*([^*]+)\*/g, "<em>$1</em>");
    return s.replace(/\u0000CODE_(\d+)\u0000/g, (_, i) => codes[Number(i)]);
  }

  const lines = text.split("\n");
  const out = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();
    if (!trimmed) {
      i += 1;
      continue;
    }
    const blockMatch = /^\u0000BLOCK_(\d+)\u0000$/.exec(trimmed);
    if (blockMatch) {
      out.push(blocks[Number(blockMatch[1])]);
      i += 1;
      continue;
    }
    const heading = /^(#{1,4})\s+(.+)$/.exec(trimmed);
    if (heading) {
      const level = heading[1].length;
      out.push(`<h${level}>${renderInline(heading[2])}</h${level}>`);
      i += 1;
      continue;
    }
    if (/^---+$/.test(trimmed)) {
      out.push("<hr>");
      i += 1;
      continue;
    }
    // 表格
    if (trimmed.includes("|") && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1])) {
      const splitRow = (r) => r.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
      const headers = splitRow(line);
      i += 2;
      const bodyRows = [];
      while (i < lines.length && lines[i].trim().includes("|")) {
        bodyRows.push(splitRow(lines[i]));
        i += 1;
      }
      const thead = "<thead><tr>" + headers.map((h) => `<th>${renderInline(h)}</th>`).join("") + "</tr></thead>";
      const tbody = "<tbody>" + bodyRows.map((r) => "<tr>" + r.map((c) => `<td>${renderInline(c)}</td>`).join("") + "</tr>").join("") + "</tbody>";
      out.push(`<table>${thead}${tbody}</table>`);
      continue;
    }
    // 无序列表
    if (/^[-*]\s+/.test(trimmed)) {
      const items = [];
      while (i < lines.length && /^[-*]\s+/.test(lines[i].trim())) {
        items.push(`<li>${renderInline(lines[i].trim().replace(/^[-*]\s+/, ""))}</li>`);
        i += 1;
      }
      out.push(`<ul>${items.join("")}</ul>`);
      continue;
    }
    out.push(`<p>${renderInline(line)}</p>`);
    i += 1;
  }

  return out.join("\n").replace(/\u0000BLOCK_(\d+)\u0000/g, (_, idx) => blocks[Number(idx)]);
}

export function renderMarkdown(text) {
  const input = String(text ?? "");
  let rawHtml;
  if (typeof globalThis.marked !== "undefined" && typeof globalThis.marked.parse === "function") {
    rawHtml = globalThis.marked.parse(input, { async: false });
  } else {
    rawHtml = minimalMarkdownToHtml(input);
  }
  return sanitizeHtml(rawHtml);
}

if (typeof window !== "undefined") {
  window.renderSafeMarkdown = renderMarkdown;
  window.sanitizeHtml = sanitizeHtml;
}
