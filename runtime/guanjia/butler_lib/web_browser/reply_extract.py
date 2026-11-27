"""Extract one reply's HTML without deleting mathematics to remove duplicates.

No browser, third-party DOM package or model is required. extract_reply takes the
bound reply container (the adapter already selected the last real message node);
extract_last_reply selects the LAST real message node from a transcript itself.
Both recursively strip interleaved thinking blocks + step markers (element/text
double clean), report residualThinking/noiseStripped, and fail honestly when the
strip leaves nothing — NEVER a longest-string fallback. Raw HTML is returned
unchanged for audit. Slash class names (group/message) use the zero-escape
attribute selector [class*="group/message"]."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser

from .identity import sha256_text

@dataclass
class Node:
    tag: str
    attrs: dict = field(default_factory=dict)
    children: list = field(default_factory=list)

class Tree(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("root")
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = Node(tag, dict(attrs))
        self.stack[-1].children.append(node)
        if tag not in {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if self.stack[-1].tag == tag:
            self.stack.pop()

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        self.stack[-1].children.append(data)

def descendants(node):
    for child in node.children:
        if isinstance(child, Node):
            yield child
            yield from descendants(child)

def plain(node):
    return node if isinstance(node, str) else "".join(plain(c) for c in node.children)

def _class_tokens(node):
    return set((node.attrs.get("class", "") or "").split())

# --- recursive thinking/step noise stripping ---
# Site-specific patterns are parameters (shared mechanism, not erased site
# differences); defaults cover common reasoning and step controls.
DEFAULT_THINKING_CLASS_HINTS = ("think", "reasoning", "ds-think-content", "deep-search-agent__think")
DEFAULT_STEP_CLASS_HINTS = ("process-list", "hyc-card-box-process", "step-marker", "step-list")
DEFAULT_THINKING_TEXT_MARKERS = ("深度思考", "已深度思考", "思考中", "正在思考", "已思考",
                                 "思考过程", "Thinking", "Thought for")
DEFAULT_STEP_TEXT_MARKERS = ("步骤", "Step")

def _dominated_by(text, markers, max_len=40):
    """True only when text IS essentially a marker (short / marker-dominated).

    A long answer merely mentioning the word is NOT noise — substring matching
    anywhere would delete legitimate content.
    """
    t = (text or "").strip()
    if not t or len(t) > max_len:
        return False
    return any(t == m or t.startswith(m) or (m in t and len(t) <= len(m) + 8) for m in markers)

def _strip_noise(root, *, thinking_class_hints, step_class_hints,
                 thinking_text_markers, step_text_markers):
    """Element + text double clean, looped until no thinking/step control remains.

    Thinking blocks / step markers interleave many times inside ONE message; a
    single block-level pass is not enough. Removes matching element subtrees and
    stray marker text nodes, recording a noise signature for each removal
    (noiseStripped). raw_html is never mutated — only the extraction tree.
    """
    stripped = []

    def noise_signature(node):
        tokens = _class_tokens(node)
        for hint in thinking_class_hints:
            if any(hint in tok for tok in tokens):
                return "thinking:class:" + hint
        for hint in step_class_hints:
            if any(hint in tok for tok in tokens):
                return "step:class:" + hint
        return None

  # Element pass: repeat until a pass removes nothing (reveals nested/interleaved
  # controls — the innermost thinking control is removed recursively to none).
    while True:
        removed = False
        for parent in [root, *descendants(root)]:
            keep = []
            for child in parent.children:
                sig = noise_signature(child) if isinstance(child, Node) else None
                if sig:
                    stripped.append(sig)
                    removed = True
                else:
                    keep.append(child)
            parent.children = keep
        if not removed:
            break

  # Text pass: clean stray marker text nodes not wrapped in a removable element.
    for parent in [root, *descendants(root)]:
        keep = []
        for child in parent.children:
            if isinstance(child, str):
                if _dominated_by(child, thinking_text_markers):
                    stripped.append("thinking:text")
                    continue
                if _dominated_by(child, step_text_markers):
                    stripped.append("step:text")
                    continue
            keep.append(child)
        parent.children = keep
    return stripped

def _residual_thinking(text, markers):
    """Self-check: does a thinking marker still dominate a rendered line?"""
    return any(_dominated_by(line, markers) for line in text.splitlines())

@dataclass(frozen=True)
class Extraction:
    text: str
    raw_html: str
    sha256: str
    math_blocks: int
    issues: tuple[str, ...]
    residual_thinking: bool = False
    noise_stripped: tuple[str, ...] = ()

    @property
    def content_preserved(self):
        return not self.issues

def _render_tree(root, ui_classes):
    """Render a (noise-stripped) node tree to markdown-ish text.

    Returns (text, math_count, issues). Mathematics is preserved via TeX source /
    MathML — never deleted to remove duplicates. Non-text content (img/svg/canvas)
    is flagged for separate capture, not pretended complete.
    """
    issues = []
    math_count = 0
    ui_classes = set(ui_classes)

    def mathml(node):
        if isinstance(node, str):
            return node
        children = [c for c in node.children if isinstance(c, Node) or c.strip()]
        parts = [mathml(c) for c in children]
        if node.tag == "annotation":
            return ""
        known_tags = {"math", "semantics", "mrow", "mi", "mn", "mo", "mtext", "mfrac", "msup", "msub", "msubsup", "msqrt", "mroot"}
        if node.tag not in known_tags:
            issues.append("unsupported_mathml_structure:" + node.tag)
        expected = {"mfrac": 2, "msup": 2, "msub": 2, "msubsup": 3, "mroot": 2}
        if node.tag in expected and len(parts) != expected[node.tag]:
            issues.append("malformed_mathml:" + node.tag)
        if node.attrs.get("mathvariant") not in {None, "normal", "italic"}:
            issues.append("unsupported_mathml_variant:" + node.attrs["mathvariant"])
        if node.tag == "mfrac" and len(parts) == 2:
            return "\\frac{" + parts[0] + "}{" + parts[1] + "}"
        if node.tag in {"msup", "msub"} and len(parts) == 2:
            op = "^" if node.tag == "msup" else "_"
            return "{" + parts[0] + "}" + op + "{" + parts[1] + "}"
        if node.tag == "msubsup" and len(parts) == 3:
            return "{" + parts[0] + "}_{" + parts[1] + "}^{" + parts[2] + "}"
        if node.tag == "msqrt":
            return "\\sqrt{" + "".join(parts) + "}"
        if node.tag == "mroot" and len(parts) == 2:
            return "\\sqrt[" + parts[1] + "]{" + parts[0] + "}"
        return "".join(parts)

    def render(node):
        nonlocal math_count
        if isinstance(node, str):
            return node
        classes = set(node.attrs.get("class", "").split())
        if node.tag in {"script", "style", "template"} or classes & ui_classes:
            return ""
        is_math = node.tag == "math" or bool(classes & {"katex", "katex-display", "MathJax", "math-inline", "math-display"})
        if is_math:
            math_count += 1
            nodes = [node, *descendants(node)]
            annotations = [n for n in nodes if n.tag == "annotation" and n.attrs.get("encoding", "").lower() in {"application/x-tex", "application/x-latex"}]
            if annotations:
                value = plain(annotations[0]).strip()
            else:
                math_nodes = [n for n in nodes if n.tag == "math"]
                if math_nodes:
                    value = mathml(math_nodes[0]).strip()
                else:
  # KaTeX sometimes renders table-cell math without <math>/<annotation>:
  # the source lives on the outer span's data-math attribute instead.
  # Walk up via the node's own attrs first, then any descendant math-inline span.
                    value = node.attrs.get("data-math", "")
                    if not value:
                        for n in nodes:
                            v = n.attrs.get("data-math")
                            if v:
                                value = v
                                break
                    value = (value or "").strip()
            if not value:
                issues.append("unextractable_math")
                return "[公式未提取；原始HTML已保留]"
            display = "katex-display" in classes or "math-display" in classes or node.attrs.get("display") == "block"
            return ("\n$$" + value + "$$\n") if display else ("$" + value + "$")
        if node.tag == "pre":
            code = plain(node)
            longest = max((len(x) for x in re.findall(r"`+", code)), default=0)
            fence = "`" * max(3, longest + 1)
            return "\n" + fence + "\n" + code.rstrip("\n") + "\n" + fence + "\n"
        if node.tag == "code":
            code = plain(node)
            longest = max((len(x) for x in re.findall(r"`+", code)), default=0)
            fence = "`" * max(1, longest + 1)
            return fence + code + fence
        if node.tag == "img":
            alt = node.attrs.get("alt", "")
            issues.append("image_requires_separate_capture")
            return "[图片：" + (alt or "无替代文本") + "]"
        if node.tag in {"svg", "canvas", "video", "audio", "iframe"}:
            issues.append("nontext_content_requires_separate_capture:" + node.tag)
            return "[" + node.tag + "内容需另行回收]"
        if node.tag == "br":
            return "\n"
        value = "".join(render(c) for c in node.children)
        if node.tag in {"p", "div", "section", "article", "blockquote", "ul", "ol", "table"}:
            return "\n" + value + "\n"
        if re.fullmatch(r"h[1-6]", node.tag):
            return "\n" + "#" * int(node.tag[1]) + " " + value.strip() + "\n"
        if node.tag == "li":
            return "\n- " + value.strip() + "\n"
        if node.tag in {"th", "td"}:
            return value.strip().replace("|", "\\|") + " | "
        if node.tag == "tr":
            return "\n| " + value.rstrip() + "\n"
        if node.tag == "a":
            href = node.attrs.get("href", "")
            if href.startswith(("https://", "http://", "#")):
                return "[" + value + "](" + href + ")"
        return value

    return render(root).strip(), math_count, issues

def _finish_extraction(text, raw_html, math_count, issues, *, strip_noise,
                       thinking_text_markers, noise):
    """Shared post-render honesty checks + Extraction assembly (no longest-string
    fallback anywhere: an empty strip is an honest failure, not a page-wide grab)."""
    residual = _residual_thinking(text, thinking_text_markers) if strip_noise else False
    if residual:
        issues.append("residual_thinking")
    if any(0xD800 <= ord(c) <= 0xDFFF for c in text):
        issues.append("invalid_unicode_surrogate")
    if not text:
        issues.append("empty_extracted_text")
    return Extraction(text, raw_html,
                      sha256_text(raw_html),
                      math_count, tuple(dict.fromkeys(issues)),
                      residual_thinking=residual, noise_stripped=tuple(noise))

def extract_reply(raw_html, *, ui_classes=(), strip_noise=True,
                  thinking_class_hints=DEFAULT_THINKING_CLASS_HINTS,
                  step_class_hints=DEFAULT_STEP_CLASS_HINTS,
                  thinking_text_markers=DEFAULT_THINKING_TEXT_MARKERS,
                  step_text_markers=DEFAULT_STEP_TEXT_MARKERS):
    """Extract ONE bound reply container's HTML (the adapter already selected the
    last real message node). Recursively strips interleaved thinking blocks + step
    markers (element/text double clean), preserves math/code/tables, and reports
    residualThinking/noiseStripped. Raw HTML is returned unchanged for audit.
    """
    if not isinstance(raw_html, str):
        raise TypeError("raw_html must be a string")
    tree = Tree()
    tree.feed(raw_html)
    tree.close()
    issues = []
    if not raw_html.strip():
        issues.append("empty_reply_html")
    noise = []
    if strip_noise:
        noise = _strip_noise(tree.root, thinking_class_hints=thinking_class_hints,
                             step_class_hints=step_class_hints,
                             thinking_text_markers=thinking_text_markers,
                             step_text_markers=step_text_markers)
    text, math_count, render_issues = _render_tree(tree.root, ui_classes)
    issues.extend(render_issues)
    return _finish_extraction(text, raw_html, math_count, issues, strip_noise=strip_noise,
                              thinking_text_markers=thinking_text_markers, noise=noise)
