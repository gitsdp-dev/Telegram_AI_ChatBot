"""Safe Telegram HTML formatting, 4096-char splitting, and code-as-file extraction."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass

from bot.math_render import convert_latex_in_markdown


_FENCED_BLOCK_RE = re.compile(r"```([a-zA-Z0-9_+\-#.]*)\n([\s\S]*?)```")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^\s)]+)\)")
_HEADING_RE = re.compile(r"(?m)^#{1,6}\s+(.+)$")
_HRULE_RE = re.compile(r"(?m)^[ \t]*(?:-{3,}|\*{3,}|_{3,})[ \t]*$")
_BULLET_RE = re.compile(r"(?m)^([ \t]*)[*-]\s+(.+)$")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*|__(.+?)__")
_ITALIC_STAR_RE = re.compile(r"(?<!\*)\*([^\s*](?:[^*]*?[^\s*])?)\*(?!\*)")
_STRIKE_RE = re.compile(r"~~(.+?)~~")

_LANG_EXT = {
    "python": "py",
    "py": "py",
    "javascript": "js",
    "js": "js",
    "typescript": "ts",
    "ts": "ts",
    "tsx": "tsx",
    "jsx": "jsx",
    "html": "html",
    "css": "css",
    "sql": "sql",
    "json": "json",
    "yaml": "yaml",
    "yml": "yml",
    "bash": "sh",
    "sh": "sh",
    "powershell": "ps1",
    "ps1": "ps1",
    "cpp": "cpp",
    "c++": "cpp",
    "c": "c",
    "java": "java",
    "go": "go",
    "rust": "rs",
    "rs": "rs",
    "markdown": "md",
    "md": "md",
}


@dataclass(frozen=True)
class CodeAttachment:
    filename: str
    content: bytes


def extract_large_code_attachments(
    markdown_text: str, *, threshold_chars: int = 3500
) -> tuple[str, list[CodeAttachment]]:
    """If code blocks make the response too large, move large code blocks to file attachments."""
    if len(markdown_text) <= threshold_chars:
        return markdown_text, []

    attachments: list[CodeAttachment] = []
    idx = 0

    def _repl(match: re.Match[str]) -> str:
        nonlocal idx
        lang = (match.group(1) or "").strip().lower()
        code = match.group(2)
        if len(code) < 1200:
            return match.group(0)
        idx += 1
        ext = _LANG_EXT.get(lang, "txt")
        filename = f"snippet_{idx}.{ext}"
        attachments.append(CodeAttachment(filename=filename, content=code.encode("utf-8")))
        return f"_(Code attached as `{filename}`)_"

    shortened = _FENCED_BLOCK_RE.sub(_repl, markdown_text)
    return shortened, attachments


def markdown_to_telegram_html(text: str) -> str:
    """Convert Markdown + LaTeX text into clean Telegram-safe HTML."""
    if not text:
        return ""

    # First convert any display/inline LaTeX math to clean Unicode outside code blocks
    working = convert_latex_in_markdown(text)

    placeholders: dict[str, str] = {}
    counter = 0

    def _stash(html_fragment: str) -> str:
        nonlocal counter
        key = f"\x00PH{counter}\x00"
        counter += 1
        placeholders[key] = html_fragment
        return key

    def _fenced_sub(m: re.Match[str]) -> str:
        lang = html.escape((m.group(1) or "").strip(), quote=True)
        code = html.escape(m.group(2).rstrip("\n"))
        if lang:
            return _stash(f'<pre><code class="language-{lang}">{code}</code></pre>')
        return _stash(f"<pre>{code}</pre>")

    working = _FENCED_BLOCK_RE.sub(_fenced_sub, working)

    def _inline_sub(m: re.Match[str]) -> str:
        inner = m.group(1)
        # If the model mistakenly put short single-letter math vars like `a` or `a + b` in backticks,
        # keep real code/paths in <code>, otherwise render clean non-monospace text
        if re.fullmatch(r"[a-zA-Z](?:\s*[+\-*/=]\s*[a-zA-Z0-9])*", inner.strip()):
            return html.escape(inner.strip())
        return _stash(f"<code>{html.escape(inner)}</code>")

    working = _INLINE_CODE_RE.sub(_inline_sub, working)

    # Stash links before escaping so href isn't double-escaped
    def _link_sub(m: re.Match[str]) -> str:
        label = html.escape(m.group(1))
        url = html.escape(m.group(2), quote=True)
        return _stash(f'<a href="{url}">{label}</a>')

    working = _LINK_RE.sub(_link_sub, working)

    # Escape remaining raw HTML characters safely
    working = html.escape(working)

    # Clean horizontal rules & bullet lists
    working = _HRULE_RE.sub("", working)
    working = _BULLET_RE.sub(lambda m: f"{m.group(1)}• {m.group(2)}", working)

    # Headings -> bold
    working = _HEADING_RE.sub(r"<b>\1</b>", working)
    # Bold
    working = _BOLD_RE.sub(lambda m: f"<b>{m.group(1) or m.group(2)}</b>", working)
    # Italic (*text*)
    working = _ITALIC_STAR_RE.sub(r"<i>\1</i>", working)
    # Strikethrough
    working = _STRIKE_RE.sub(r"<s>\1</s>", working)

    # Collapse 3+ consecutive blank lines caused by stripped rules
    working = re.sub(r"\n{3,}", "\n\n", working).strip()

    # Restore placeholders
    for key, val in placeholders.items():
        working = working.replace(key, val)

    return working


def split_telegram_message(text: str, max_len: int = 4096) -> list[str]:
    """Split a long message cleanly at <= max_len characters without breaking <pre> blocks."""
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    remaining = text
    # Reserve space in case we must close/reopen <pre><code>
    safe_limit = max(256, max_len - 40)

    while remaining:
        if len(remaining) <= max_len:
            chunks.append(remaining)
            break

        cut = remaining.rfind("\n\n", 0, safe_limit)
        if cut < safe_limit // 3:
            cut = remaining.rfind("\n", 0, safe_limit)
        if cut < safe_limit // 3:
            cut = remaining.rfind(" ", 0, safe_limit)
        if cut <= 0:
            cut = safe_limit

        part = remaining[:cut].rstrip()
        rest = remaining[cut:].lstrip("\n")

        # Keep <pre> / <code> balanced across split boundaries
        open_pre = part.count("<pre>") - part.count("</pre>")
        open_code = part.count("<code") - part.count("</code>")
        if open_pre > 0:
            if open_code > 0:
                part += "</code></pre>"
                rest = "<pre><code>" + rest
            else:
                part += "</pre>"
                rest = "<pre>" + rest

        if part:
            chunks.append(part)
        remaining = rest

    return chunks or [""]
