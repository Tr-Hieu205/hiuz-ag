import { highlightCode, normalizeLanguage } from "./highlighter.js";
import { copyTextWithFeedback } from "./explorer.js";

function appendInlineFormatted(container, text) {
  const tokenRe = /(`[^`\n]+`|\*\*[^*\n]+\*\*|\*[^*\n]+\*)/g;
  let lastIndex = 0;
  let match;

  while ((match = tokenRe.exec(text)) !== null) {
    if (match.index > lastIndex) {
      container.appendChild(document.createTextNode(text.slice(lastIndex, match.index)));
    }
    const token = match[0];
    if (token.startsWith("`") && token.endsWith("`")) {
      const code = document.createElement("code");
      code.className = "md-inline-code";
      code.textContent = token.slice(1, -1);
      container.appendChild(code);
    } else if (token.startsWith("**") && token.endsWith("**")) {
      const strong = document.createElement("strong");
      strong.textContent = token.slice(2, -2);
      container.appendChild(strong);
    } else if (token.startsWith("*") && token.endsWith("*")) {
      const em = document.createElement("em");
      em.textContent = token.slice(1, -1);
      container.appendChild(em);
    } else {
      container.appendChild(document.createTextNode(token));
    }
    lastIndex = match.index + token.length;
  }

  if (lastIndex < text.length) {
    container.appendChild(document.createTextNode(text.slice(lastIndex)));
  }
}

function renderTextBlocks(container, rawText) {
  const lines = rawText.replace(/\r\n/g, "\n").split("\n");
  let idx = 0;

  while (idx < lines.length) {
    const line = lines[idx];
    if (!line.trim()) {
      idx += 1;
      continue;
    }

    // Headings (#, ##, ###)
    const headingMatch = /^(#{1,3})\s+(.+)$/.exec(line.trim());
    if (headingMatch) {
      const level = headingMatch[1].length;
      const tag = level === 1 ? "h3" : level === 2 ? "h4" : "h5";
      const h = document.createElement(tag);
      h.className = `md-heading md-h${level}`;
      appendInlineFormatted(h, headingMatch[2].trim());
      container.appendChild(h);
      idx += 1;
      continue;
    }

    // Blockquote
    if (line.trim().startsWith("> ")) {
      const bq = document.createElement("blockquote");
      bq.className = "md-quote";
      const quoteLines = [];
      while (idx < lines.length && lines[idx].trim().startsWith(">")) {
        quoteLines.push(lines[idx].trim().replace(/^>\s?/, ""));
        idx += 1;
      }
      appendInlineFormatted(bq, quoteLines.join(" "));
      container.appendChild(bq);
      continue;
    }

    // Unordered list
    if (/^\s*[-*+]\s+/.test(line)) {
      const ul = document.createElement("ul");
      ul.className = "md-list";
      while (idx < lines.length && /^\s*[-*+]\s+/.test(lines[idx])) {
        const li = document.createElement("li");
        appendInlineFormatted(li, lines[idx].replace(/^\s*[-*+]\s+/, ""));
        ul.appendChild(li);
        idx += 1;
      }
      container.appendChild(ul);
      continue;
    }

    // Ordered list
    if (/^\s*\d+\.\s+/.test(line)) {
      const ol = document.createElement("ol");
      ol.className = "md-list md-list-ordered";
      while (idx < lines.length && /^\s*\d+\.\s+/.test(lines[idx])) {
        const li = document.createElement("li");
        appendInlineFormatted(li, lines[idx].replace(/^\s*\d+\.\s+/, ""));
        ol.appendChild(li);
        idx += 1;
      }
      container.appendChild(ol);
      continue;
    }

    // Paragraph (group consecutive plain lines)
    const paraLines = [];
    while (
      idx < lines.length &&
      lines[idx].trim() &&
      !/^(#{1,3})\s+/.test(lines[idx].trim()) &&
      !lines[idx].trim().startsWith("> ") &&
      !/^\s*[-*+]\s+/.test(lines[idx]) &&
      !/^\s*\d+\.\s+/.test(lines[idx])
    ) {
      paraLines.push(lines[idx]);
      idx += 1;
    }
    const p = document.createElement("p");
    p.className = "md-paragraph";
    paraLines.forEach((pLine, i) => {
      if (i > 0) p.appendChild(document.createElement("br"));
      appendInlineFormatted(p, pLine);
    });
    container.appendChild(p);
  }
}

function buildCodeBlock(codeText, rawLang) {
  const lang = normalizeLanguage(rawLang || "plaintext");

  const card = document.createElement("div");
  card.className = "snippet-card md-code-block";

  const header = document.createElement("div");
  header.className = "snippet-card-header";

  const langChip = document.createElement("span");
  langChip.className = "type-badge";
  langChip.textContent = lang;

  const copyBtn = document.createElement("button");
  copyBtn.type = "button";
  copyBtn.className = "btn btn-secondary btn-sm copy-ai-code-btn";
  copyBtn.textContent = "Copy";
  copyBtn.addEventListener("click", () => copyTextWithFeedback(codeText, copyBtn, "Copy"));

  header.append(langChip, copyBtn);

  const pre = document.createElement("pre");
  pre.className = "snippet-pre";
  const codeEl = document.createElement("code");
  codeEl.innerHTML = highlightCode(codeText, lang);
  pre.appendChild(codeEl);

  card.append(header, pre);
  return card;
}

export function renderMarkdown(markdownText) {
  const root = document.createElement("div");
  root.className = "md-content";

  const text = String(markdownText || "").replace(/\r\n/g, "\n");
  const fenceRe = /```([a-zA-Z0-9_+#.-]*)[ \t]*\n([\s\S]*?)```/g;
  let lastIndex = 0;
  let match;

  while ((match = fenceRe.exec(text)) !== null) {
    if (match.index > lastIndex) {
      renderTextBlocks(root, text.slice(lastIndex, match.index));
    }
    const lang = match[1] || "plaintext";
    const codeBody = match[2].replace(/\n$/, "");
    root.appendChild(buildCodeBlock(codeBody, lang));
    lastIndex = match.index + match[0].length;
  }

  if (lastIndex < text.length) {
    renderTextBlocks(root, text.slice(lastIndex));
  }

  return root;
}
