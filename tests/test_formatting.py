"""Tests for Telegram HTML formatting, 4096 splitting, code-as-file, and math PNGs."""

from __future__ import annotations

import pytest

from bot.formatting import (
    extract_large_code_attachments,
    markdown_to_telegram_html,
    split_telegram_message,
)
from bot.math_render import extract_display_equations, render_equations_to_pngs


def test_markdown_to_telegram_html_escapes_and_formats() -> None:
    md = (
        "# Title\n"
        "Use `x < y & z > 0` and **bold** or *italic* with <b>raw</b>.\n"
        "```python\nif a < b and c > d:\n    print('ok')\n```"
    )
    out = markdown_to_telegram_html(md)
    assert "&lt;b&gt;raw&lt;/b&gt;" in out
    assert "<b>Title</b>" in out
    assert "<b>bold</b>" in out
    assert "<i>italic</i>" in out
    assert "<code>x &lt; y &amp; z &gt; 0</code>" in out
    assert '<pre><code class="language-python">if a &lt; b and c &gt; d:' in out


def test_split_telegram_message_preserves_pre_balance() -> None:
    long_code = "<pre><code>" + ("print('hello')\n" * 400) + "</code></pre>"
    chunks = split_telegram_message(long_code, max_len=1000)
    assert len(chunks) > 1
    for c in chunks:
        assert len(c) <= 1000
        assert c.count("<pre>") == c.count("</pre>")


def test_extract_large_code_attachments() -> None:
    big_code = "def f():\n" + ("    x = 1\n" * 300)
    md = f"Here is the code:\n```python\n{big_code}```\nDone."
    shortened, attachments = extract_large_code_attachments(md, threshold_chars=500)
    assert len(attachments) == 1
    assert attachments[0].filename == "snippet_1.py"
    assert b"def f():" in attachments[0].content
    assert "snippet_1.py" in shortened


@pytest.mark.asyncio
async def test_math_png_rendering() -> None:
    text = (
        "Here is the quadratic formula:\n"
        "$$x = \\frac{-b \\pm \\sqrt{b^2 - 4ac}}{2a}$$\n"
        "And Pythagoras:\n"
        "$$a^2 + b^2 = c^2$$\n"
        "And ignore `$$not_math$$` inside code:\n"
        "```tex\n$$x = 1$$\n```"
    )
    eqs = extract_display_equations(text)
    assert len(eqs) == 2
    pngs = await render_equations_to_pngs(text)
    assert len(pngs) == 1
    _expr, png_bytes = pngs[0]
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")


def test_unstructured_latex_and_markdown_cleanup() -> None:
    raw = (
        "The theorem states that:\n"
        "$$a^2 + b^2 = c^2$$\n"
        "---\n"
        "* `a` and `b` are legs\n"
        "* Quadratic: $\\frac{-b \\pm \\sqrt{b^2 - 4ac}}{2a}$\n"
        "And price is $50 to $100."
    )
    html_out = markdown_to_telegram_html(raw)
    assert "$$" not in html_out
    assert "---" not in html_out
    assert "▸ <b>a² + b² = c²</b>" in html_out
    assert "• a and b are legs" in html_out
    assert "(-b ± √(b² - 4ac))/(2a)" in html_out
    assert "$50 to $100" in html_out
