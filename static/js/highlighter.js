const HTML_ESCAPE_MAP = {
  "&": "&amp;",
  "<": "&lt;",
  ">": "&gt;",
  '"': "&quot;",
  "'": "&#39;",
};

export function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => HTML_ESCAPE_MAP[ch]);
}

const EXT_TO_LANG = {
  java: "java",
  py: "python",
  cs: "csharp",
  js: "javascript",
  mjs: "javascript",
  cjs: "javascript",
  jsx: "jsx",
  ts: "typescript",
  tsx: "tsx",
  html: "html",
  htm: "html",
  xml: "xml",
  svg: "xml",
  css: "css",
  cpp: "cpp",
  cc: "cpp",
  cxx: "cpp",
  hpp: "cpp",
  c: "c",
  h: "c",
  sql: "sql",
  json: "json",
  md: "markdown",
  markdown: "markdown",
  sh: "bash",
  bash: "bash",
  zsh: "bash",
  yaml: "yaml",
  yml: "yaml",
};

export function detectLanguageFromPath(path) {
  if (!path) return "plaintext";
  const base = String(path).split(/[\\/]/).pop() || "";
  const dotIdx = base.lastIndexOf(".");
  if (dotIdx < 0) return "plaintext";
  const ext = base.slice(dotIdx + 1).toLowerCase();
  return EXT_TO_LANG[ext] || "plaintext";
}

export function normalizeLanguage(lang) {
  if (!lang) return "plaintext";
  const key = String(lang).trim().toLowerCase();
  if (EXT_TO_LANG[key]) return EXT_TO_LANG[key];
  const aliases = {
    python: "python",
    javascript: "javascript",
    typescript: "typescript",
    csharp: "csharp",
    "c#": "csharp",
    "c++": "cpp",
    markdown: "markdown",
    shell: "bash",
    plaintext: "plaintext",
    text: "plaintext",
  };
  return aliases[key] || key;
}

const C_LIKE_KW =
  "abstract|as|async|await|break|case|catch|class|const|continue|default|delete|do|else|enum|export|extends|false|final|finally|for|from|function|goto|if|implements|import|in|instanceof|interface|let|namespace|new|null|override|package|private|protected|public|readonly|return|sealed|sizeof|static|struct|super|switch|this|throw|throws|true|try|typeof|undefined|using|var|virtual|void|volatile|while|yield";

const PY_KW =
  "False|None|True|and|as|assert|async|await|break|class|continue|def|del|elif|else|except|finally|for|from|global|if|import|in|is|lambda|nonlocal|not|or|pass|raise|return|try|while|with|yield";

const SQL_KW =
  "ADD|ALL|ALTER|AND|AS|ASC|BETWEEN|BY|CASE|CHECK|COLUMN|CONSTRAINT|CREATE|DATABASE|DEFAULT|DELETE|DESC|DISTINCT|DROP|ELSE|END|EXISTS|FOREIGN|FROM|FULL|GROUP|HAVING|IF|IN|INDEX|INNER|INSERT|INTO|IS|JOIN|KEY|LEFT|LIKE|LIMIT|NOT|NULL|ON|OR|ORDER|OUTER|PRIMARY|REFERENCES|RIGHT|SELECT|SET|TABLE|THEN|TOP|UNION|UNIQUE|UPDATE|VALUES|VIEW|WHEN|WHERE";

const BASH_KW =
  "case|do|done|elif|else|esac|export|fi|for|function|if|in|local|readonly|return|select|set|shift|then|time|until|while";

const COMMON_TYPES =
  "Array|Boolean|Byte|Char|Date|Dict|Double|Exception|Float|Int|Integer|List|Long|Map|Number|Object|Promise|Record|Set|Short|String|Tuple|bool|byte|char|double|float|int|long|short|size_t|string|uint32_t|uint64_t|void";

function buildSpec(lang) {
  switch (lang) {
    case "python":
      return [
        { cls: "tok-com", re: /#[^\n]*/ },
        { cls: "tok-str", re: /(?:[rfbuRFBU]{0,2})(?:"""[\s\S]*?"""|'''[\s\S]*?'''|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*')/ },
        { cls: "tok-type", re: /@[A-Za-z_][A-Za-z0-9_.]*/ },
        { cls: "tok-kw", re: new RegExp(`\\b(?:${PY_KW})\\b`) },
        { cls: "tok-num", re: /\b(?:0[xXbBoO][0-9a-fA-F_]+|\d+(?:_\d+)*(?:\.\d+(?:_\d+)*)?(?:[eE][+-]?\d+)?j?)\b/ },
        { cls: "tok-fn", re: /\b[A-Za-z_][A-Za-z0-9_]*(?=\s*\()/ },
      ];
    case "sql":
      return [
        { cls: "tok-com", re: /--[^\n]*|\/\*[\s\S]*?\*\// },
        { cls: "tok-str", re: /'(?:''|\\.|[^'\\])*'|"(?:\\.|[^"\\])*"/ },
        { cls: "tok-kw", re: new RegExp(`\\b(?:${SQL_KW})\\b`, "i") },
        { cls: "tok-num", re: /\b\d+(?:\.\d+)?\b/ },
        { cls: "tok-fn", re: /\b[A-Za-z_][A-Za-z0-9_]*(?=\s*\()/ },
      ];
    case "json":
      return [
        { cls: "tok-key", re: /"(?:\\.|[^"\\])*"(?=\s*:)/ },
        { cls: "tok-str", re: /"(?:\\.|[^"\\])*"/ },
        { cls: "tok-kw", re: /\b(?:true|false|null)\b/ },
        { cls: "tok-num", re: /-?\b\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\b/ },
      ];
    case "yaml":
      return [
        { cls: "tok-com", re: /#[^\n]*/ },
        { cls: "tok-str", re: /"(?:\\.|[^"\\])*"|'(?:''|[^'])*'/ },
        { cls: "tok-key", re: /^[ \t-]*[A-Za-z0-9_.-]+(?=\s*:)/m },
        { cls: "tok-kw", re: /\b(?:true|false|null|yes|no|on|off)\b/i },
        { cls: "tok-num", re: /\b-?\d+(?:\.\d+)?\b/ },
      ];
    case "html":
    case "xml":
      return [
        { cls: "tok-com", re: /<!--[\s\S]*?-->/ },
        { cls: "tok-tag", re: /<\/?[A-Za-z][A-Za-z0-9:-]*|\/?>/ },
        { cls: "tok-str", re: /"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'/ },
        { cls: "tok-attr", re: /\b[A-Za-z_:][A-Za-z0-9_.:-]*(?=\s*=)/ },
      ];
    case "css":
      return [
        { cls: "tok-com", re: /\/\*[\s\S]*?\*\// },
        { cls: "tok-str", re: /"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'/ },
        { cls: "tok-kw", re: /@[A-Za-z-]+|\!important\b/ },
        { cls: "tok-attr", re: /[A-Za-z-]+(?=\s*:)/ },
        { cls: "tok-num", re: /#[0-9a-fA-F]{3,8}\b|-?\b\d+(?:\.\d+)?(?:px|rem|em|vh|vw|%|s|ms|deg)?\b/ },
      ];
    case "markdown":
      return [
        { cls: "tok-kw", re: /^#{1,6}[^\n]*/m },
        { cls: "tok-str", re: /`[^`\n]+`/ },
        { cls: "tok-com", re: /^>[^\n]*/m },
        { cls: "tok-fn", re: /\[[^\]]+\]\([^)]+\)/ },
      ];
    case "bash":
      return [
        { cls: "tok-com", re: /#[^\n]*/ },
        { cls: "tok-str", re: /"(?:\\.|[^"\\])*"|'[^']*'/ },
        { cls: "tok-type", re: /\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|\$[0-9@*#?$!]/ },
        { cls: "tok-kw", re: new RegExp(`\\b(?:${BASH_KW})\\b`) },
        { cls: "tok-num", re: /\b\d+\b/ },
      ];
    case "java":
    case "csharp":
    case "javascript":
    case "typescript":
    case "jsx":
    case "tsx":
    case "cpp":
    case "c":
      return [
        { cls: "tok-com", re: /\/\/[^\n]*|\/\*[\s\S]*?\*\// },
        { cls: "tok-str", re: /`(?:\\.|[^`\\])*`|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'/ },
        { cls: "tok-type", re: /^\s*#\s*[A-Za-z_]+[^\n]*|@[A-Za-z_][A-Za-z0-9_.]*/m },
        { cls: "tok-kw", re: new RegExp(`\\b(?:${C_LIKE_KW})\\b`) },
        { cls: "tok-type", re: new RegExp(`\\b(?:${COMMON_TYPES})\\b`) },
        { cls: "tok-num", re: /\b(?:0[xXbBoO][0-9a-fA-F_]+|\d+(?:\.\d+)?(?:[eE][+-]?\d+)?[fFdDlLuU]*)\b/ },
        { cls: "tok-fn", re: /\b[A-Za-z_][A-Za-z0-9_]*(?=\s*\()/ },
      ];
    default:
      return [];
  }
}

export function tokenizeCode(code, lang) {
  const normalized = normalizeLanguage(lang);
  const text = String(code ?? "");
  const rules = buildSpec(normalized);
  if (rules.length === 0) {
    return [{ cls: null, text }];
  }

  const combined = new RegExp(
    rules.map((r, idx) => `(?<g${idx}>${r.re.source})`).join("|"),
    rules.some((r) => r.re.flags.includes("i")) ? "gmi" : "gm"
  );

  const tokens = [];
  let lastIndex = 0;

  for (const match of text.matchAll(combined)) {
    const start = match.index ?? 0;
    if (start > lastIndex) {
      tokens.push({ cls: null, text: text.slice(lastIndex, start) });
    }
    let matchedCls = null;
    if (match.groups) {
      for (let i = 0; i < rules.length; i += 1) {
        if (match.groups[`g${i}`] !== undefined) {
          matchedCls = rules[i].cls;
          break;
        }
      }
    }
    tokens.push({ cls: matchedCls, text: match[0] });
    lastIndex = start + match[0].length;
  }

  if (lastIndex < text.length) {
    tokens.push({ cls: null, text: text.slice(lastIndex) });
  }
  return tokens;
}

function renderTokenHtml(cls, text) {
  const escaped = escapeHtml(text);
  return cls ? `<span class="${cls}">${escaped}</span>` : escaped;
}

export function highlightCode(code, lang) {
  return tokenizeCode(code, lang)
    .map((tok) => renderTokenHtml(tok.cls, tok.text))
    .join("");
}

export function highlightLines(code, lang) {
  const tokens = tokenizeCode(code, lang);
  const lines = [""];

  for (const tok of tokens) {
    const parts = tok.text.split("\n");
    for (let i = 0; i < parts.length; i += 1) {
      if (i > 0) {
        lines.push("");
      }
      if (parts[i].length > 0) {
        lines[lines.length - 1] += renderTokenHtml(tok.cls, parts[i]);
      }
    }
  }
  return lines;
}
