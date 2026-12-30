// 모델이 쓴 Markdown → 안전한 HTML. 코드 강조(highlight.js)와 수식(KaTeX)을 포함한다.
const { marked, DOMPurify, hljs, katex } = window;

const escapeHtml = (s) => s.replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);

const renderMath = (tex, displayMode) => katex.renderToString(tex.trim(), { displayMode, throwOnError: false, output: "html" });

const math = (name, level, rules, displayMode) => ({
  name, level,
  start: (src) => src.match(level === "block" ? /\$\$|\\\[/ : /\$|\\\(|\\\[/)?.index,
  tokenizer(src) {
    for (const rule of rules) {
      const match = rule.exec(src);
      if (match) return { type: name, raw: match[0], tex: match[1] };
    }
  },
  renderer: (token) => renderMath(token.tex, displayMode) + (level === "block" ? "\n" : ""),
});

marked.use({
  gfm: true,
  breaks: true,
  extensions: [
    math("blockMath", "block", [/^ {0,3}\$\$([\s\S]+?)\$\$[ \t]*(?:\n|$)/, /^ {0,3}\\\[([\s\S]+?)\\\][ \t]*(?:\n|$)/], true),
    math("displayMath", "inline", [/^\$\$([^$]+?)\$\$/, /^\\\[([\s\S]+?)\\\]/], true),
    // "$5에서 $10" 같은 금액은 수식이 아니다: 여는 $ 뒤와 닫는 $ 앞에 공백이 없고, 닫는 $ 뒤에 숫자가 없어야 한다
    math("inlineMath", "inline", [/^\$(?![\s$])((?:\\.|[^\\$\n])*?(?:\\.|[^\\$\s]))\$(?!\d)/, /^\\\(([\s\S]+?)\\\)/], false),
  ],
  renderer: {
    code({ text, lang }) {
      const name = (lang || "").trim().split(/\s+/)[0];
      const html = hljs.getLanguage(name) ? hljs.highlight(text, { language: name, ignoreIllegals: true }).value : escapeHtml(text);
      return `<div class="code"><div class="code-head"><span>${escapeHtml(name || "코드")}</span>` +
        `<button type="button" data-copy-code><svg><use href="#i-copy"></use></svg><span>복사</span></button></div>` +
        `<pre><code>${html}</code></pre></div>`;
    },
    // 외부 이미지는 불러오지 않고 링크로 보여 준다 (주소에 대화 내용을 실어 내보내는 공격을 막기 위해)
    image({ href, text }) {
      return `<a href="${escapeHtml(href)}">${escapeHtml(text || href)}</a>`;
    },
  },
});

DOMPurify.addHook("afterSanitizeAttributes", (node) => {
  if (node.tagName === "A") {
    node.setAttribute("target", "_blank");
    node.setAttribute("rel", "noopener noreferrer");
  }
});

export function renderMarkdown(target, source) {
  // use 태그는 기본 차단 대상이라, 페이지 안의 아이콘(#i-…)을 가리키는 것만 쓰도록 우리가 만든 버튼에 나중에 채운다
  target.innerHTML = DOMPurify.sanitize(marked.parse(source), {
    FORBID_TAGS: ["img", "style", "form", "input", "textarea", "select", "iframe", "video", "audio"],
    ADD_ATTR: ["target"],
  });
  for (const svg of target.querySelectorAll("[data-copy-code] svg")) svg.innerHTML = '<use href="#i-copy"/>';
  for (const table of target.querySelectorAll("table")) {
    const box = document.createElement("div");
    box.className = "table";
    table.replaceWith(box);
    box.append(table);
  }
}
