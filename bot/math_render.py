"""LaTeX-to-Unicode converter and crisp matplotlib mathtext PNG equation-card renderer."""

from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import threading

logger = logging.getLogger(__name__)
_RENDER_LOCK = threading.Lock()
_PLT = None


def _get_pyplot():
    """Lazy-import matplotlib only when a display equation needs PNG rendering."""
    global _PLT
    if _PLT is not None:
        return _PLT
    if os.getenv("VERCEL") or not os.access(os.path.expanduser("~"), os.W_OK):
        os.environ.setdefault("MPLCONFIGDIR", "/tmp/matplotlib")
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    _PLT = plt
    return _PLT

_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_DISPLAY_MATH_RE = re.compile(r"\$\$([\s\S]+?)\$\$|\\\[([\s\S]+?)\\\]")
_INLINE_PAREN_MATH_RE = re.compile(r"\\\((.+?)\\\)")
# Match inline $...$ only when it looks like math (not currency like $50 or $100)
_INLINE_DOLLAR_MATH_RE = re.compile(r"(?<!\$)\$(?!\d[\d.,]*(?:\s|$))([^$\n]+?)\$(?!\$)")

_SUPERSCRIPTS = str.maketrans("0123456789+-=()ni", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿⁱ")
_SUBSCRIPTS = str.maketrans("0123456789+-=()aeijklmnoprstuvx", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑᵢⱼₖₗₘₙₒₚᵣₛₜᵤᵥₓ")

_LATEX_SYMBOLS = (
    (r"\Leftrightarrow", "⇔"),
    (r"\Rightarrow", "⇒"),
    (r"\rightarrow", "→"),
    (r"\leftarrow", "←"),
    (r"\implies", "⇒"),
    (r"\iff", "⇔"),
    (r"\approx", "≈"),
    (r"\equiv", "≡"),
    (r"\propto", "∝"),
    (r"\times", "×"),
    (r"\cdot", "·"),
    (r"\div", "÷"),
    (r"\pm", "±"),
    (r"\mp", "∓"),
    (r"\leq", "≤"),
    (r"\geq", "≥"),
    (r"\neq", "≠"),
    (r"\le", "≤"),
    (r"\ge", "≥"),
    (r"\ne", "≠"),
    (r"\infty", "∞"),
    (r"\partial", "∂"),
    (r"\nabla", "∇"),
    (r"\forall", "∀"),
    (r"\exists", "∃"),
    (r"\notin", "∉"),
    (r"\subset", "⊂"),
    (r"\subseteq", "⊆"),
    (r"\cup", "∪"),
    (r"\cap", "∩"),
    (r"\in", "∈"),
    (r"\therefore", "∴"),
    (r"\because", "∵"),
    (r"\degree", "°"),
    (r"\circ", "°"),
    (r"\angle", "∠"),
    (r"\triangle", "△"),
    (r"\perp", "⊥"),
    (r"\parallel", "∥"),
    (r"\sum", "∑"),
    (r"\prod", "∏"),
    (r"\int", "∫"),
    (r"\alpha", "α"),
    (r"\beta", "β"),
    (r"\gamma", "γ"),
    (r"\delta", "δ"),
    (r"\Delta", "Δ"),
    (r"\epsilon", "ε"),
    (r"\varepsilon", "ε"),
    (r"\theta", "θ"),
    (r"\Theta", "Θ"),
    (r"\lambda", "λ"),
    (r"\mu", "μ"),
    (r"\pi", "π"),
    (r"\Pi", "Π"),
    (r"\rho", "ρ"),
    (r"\sigma", "σ"),
    (r"\Sigma", "Σ"),
    (r"\tau", "τ"),
    (r"\phi", "φ"),
    (r"\Phi", "Φ"),
    (r"\omega", "ω"),
    (r"\Omega", "Ω"),
    (r"\to", "→"),
)

_SIMPLE_FRACS = {
    ("1", "2"): "½",
    ("1", "3"): "⅓",
    ("2", "3"): "⅔",
    ("1", "4"): "¼",
    ("3", "4"): "¾",
}


def _find_brace_group(s: str, start: int) -> tuple[str, int] | None:
    """Parse a balanced {...} group starting at index `start`."""
    if start >= len(s) or s[start] != "{":
        return None
    depth = 0
    for i in range(start, len(s)):
        if s[i] == "{":
            depth += 1
        elif s[i] == "}":
            depth -= 1
            if depth == 0:
                return s[start + 1 : i], i + 1
    return None


def _replace_fracs(expr: str) -> str:
    """Replace \\frac{A}{B} (including nested braces) with readable Unicode fractions."""
    for cmd in (r"\dfrac", r"\tfrac", r"\frac"):
        while cmd in expr:
            idx = expr.find(cmd)
            pos = idx + len(cmd)
            while pos < len(expr) and expr[pos].isspace():
                pos += 1
            num_grp = _find_brace_group(expr, pos)
            if not num_grp:
                break
            num, pos = num_grp
            while pos < len(expr) and expr[pos].isspace():
                pos += 1
            den_grp = _find_brace_group(expr, pos)
            if not den_grp:
                break
            den, end_pos = den_grp

            num_clean = _replace_fracs(num).strip()
            den_clean = _replace_fracs(den).strip()
            if (num_clean, den_clean) in _SIMPLE_FRACS:
                rep = _SIMPLE_FRACS[(num_clean, den_clean)]
            else:
                n_str = (
                    f"({num_clean})"
                    if any(op in num_clean for op in "+- ")
                    and not (num_clean.startswith("(") and num_clean.endswith(")"))
                    else num_clean
                )
                d_str = (
                    f"({den_clean})"
                    if (
                        any(op in den_clean for op in "+-* ")
                        or (len(den_clean) > 1 and not den_clean.isdigit())
                    )
                    and not (den_clean.startswith("(") and den_clean.endswith(")"))
                    else den_clean
                )
                rep = f"{n_str}/{d_str}"
            expr = expr[:idx] + rep + expr[end_pos:]
    return expr


def _replace_sqrts(expr: str) -> str:
    while r"\sqrt" in expr:
        idx = expr.find(r"\sqrt")
        pos = idx + 5
        root_deg = ""
        if pos < len(expr) and expr[pos] == "[":
            close = expr.find("]", pos)
            if close != -1:
                root_deg = expr[pos + 1 : close].strip()
                pos = close + 1
        while pos < len(expr) and expr[pos].isspace():
            pos += 1
        grp = _find_brace_group(expr, pos)
        if not grp:
            break
        inner, end_pos = grp
        inner_clean = _replace_sqrts(inner).strip()
        prefix = "∛" if root_deg == "3" else ("∜" if root_deg == "4" else "√")
        rep = f"{prefix}{inner_clean}" if len(inner_clean) <= 2 and " " not in inner_clean else f"{prefix}({inner_clean})"
        expr = expr[:idx] + rep + expr[end_pos:]
    return expr


def latex_to_unicode(expr: str) -> str:
    """Convert LaTeX math into clean, readable Unicode text for Telegram messages."""
    s = expr.strip()
    if not s:
        return ""

    s = re.sub(r"\\begin\{(?:aligned|align\*?|equation\*?|gather\*?|cases)\}", "", s)
    s = re.sub(r"\\end\{(?:aligned|align\*?|equation\*?|gather\*?|cases)\}", "", s)
    s = s.replace("&=", "=").replace("&", " ")
    s = re.sub(r"\\\\\s*", "\n", s)
    s = s.replace(r"\displaystyle", "").replace(r"\left", "").replace(r"\right", "")
    s = re.sub(r"\\(?:text|mathrm|mathbf|mathit|operatorname)\{([^}]*)\}", r"\1", s)
    s = re.sub(r"\\(sin|cos|tan|cot|sec|csc|log|ln|exp|lim|max|min|det|gcd)\b", r"\1", s)

    s = _replace_fracs(s)
    s = _replace_sqrts(s)

    for tex, uni in _LATEX_SYMBOLS:
        s = s.replace(tex, uni)

    # Remove remaining spacing commands like \, \; \quad
    s = re.sub(r"\\(?:,|;|!|:|quad|qquad)\b", " ", s)
    s = s.replace(r"\,", " ").replace(r"\;", " ").replace(r"\:", " ")

    # Convert ^{...} and ^x
    def _sup_sub(m: re.Match[str]) -> str:
        raw = m.group(1) or m.group(2)
        if raw == r"\circ" or raw == "°":
            return "°"
        if all(c in "0123456789+-=()ni" for c in raw):
            return raw.translate(_SUPERSCRIPTS)
        return f"^({raw})" if len(raw) > 1 else f"^{raw}"

    s = re.sub(r"\^\{([^}]+)\}|\^([0-9ni])", _sup_sub, s)

    # Convert _{...} and _x
    def _sub_sub(m: re.Match[str]) -> str:
        raw = m.group(1) or m.group(2)
        if all(c in "0123456789+-=()aeijklmnoprstuvx" for c in raw):
            return raw.translate(_SUBSCRIPTS)
        return f"_{raw}"

    s = re.sub(r"_\{([^}]+)\}|_([0-9aeijklmnoprstuvx])", _sub_sub, s)

    # Clean braces & excess spaces
    s = s.replace("{", "").replace("}", "")
    s = "\n".join(" ".join(line.split()) for line in s.splitlines())
    return s.strip()


def convert_latex_in_markdown(text: str) -> str:
    """Replace display & inline LaTeX math outside code blocks with clean Unicode math."""
    if not text:
        return text

    code_stash: dict[str, str] = {}
    idx = 0

    def _stash(m: re.Match[str]) -> str:
        nonlocal idx
        key = f"\x00CODE{idx}\x00"
        idx += 1
        code_stash[key] = m.group(0)
        return key

    working = _FENCED_CODE_RE.sub(_stash, text)
    working = _INLINE_CODE_RE.sub(_stash, working)

    def _display_repl(m: re.Match[str]) -> str:
        raw = (m.group(1) or m.group(2) or "").strip()
        uni = latex_to_unicode(raw)
        if not uni:
            return ""
        # Put each display equation on its own clean bold/indented block
        lines = [f"▸ **{ln}**" for ln in uni.splitlines() if ln.strip()]
        return "\n" + "\n".join(lines) + "\n"

    working = _DISPLAY_MATH_RE.sub(_display_repl, working)
    working = _INLINE_PAREN_MATH_RE.sub(lambda m: latex_to_unicode(m.group(1)), working)
    working = _INLINE_DOLLAR_MATH_RE.sub(lambda m: latex_to_unicode(m.group(1)), working)

    # Also polish standalone x^2 / c^2 exponents in math sentences
    working = re.sub(
        r"(?<=[A-Za-z0-9\)])\^([0-9]+)(?![A-Za-z0-9_])",
        lambda m: m.group(1).translate(_SUPERSCRIPTS),
        working,
    )

    for k, v in code_stash.items():
        working = working.replace(k, v)
    return working


def extract_display_equations(text: str, max_equations: int = 6) -> list[str]:
    """Extract display LaTeX expressions from text, ignoring fenced and inline code."""
    if not text:
        return []
    scrubbed = _FENCED_CODE_RE.sub("", text)
    scrubbed = _INLINE_CODE_RE.sub("", scrubbed)
    found: list[str] = []
    for match in _DISPLAY_MATH_RE.finditer(scrubbed):
        expr = (match.group(1) or match.group(2) or "").strip()
        if expr and len(expr) <= 600:
            found.append(expr)
            if len(found) >= max_equations:
                break
    return found


def _normalize_for_mathtext(expr: str) -> list[str]:
    """Convert common LaTeX display constructs into matplotlib mathtext-compatible lines."""
    cleaned = expr.strip()
    cleaned = re.sub(r"\\begin\{(?:aligned|align\*?|equation\*?|gather\*?)\}", "", cleaned)
    cleaned = re.sub(r"\\end\{(?:aligned|align\*?|equation\*?|gather\*?)\}", "", cleaned)
    cleaned = cleaned.replace("&=", "=").replace("&", " ")
    cleaned = cleaned.replace("\\displaystyle", "")
    cleaned = cleaned.replace("\\dfrac", "\\frac").replace("\\tfrac", "\\frac")
    cleaned = re.sub(r"\\text\{([^}]*)\}", r"\\mathrm{\1}", cleaned)
    cleaned = re.sub(r"\\textbf\{([^}]*)\}", r"\\mathbf{\1}", cleaned)
    cleaned = cleaned.replace("\\implies", "\\Rightarrow").replace("\\iff", "\\Leftrightarrow")
    cleaned = cleaned.replace("\\le", "\\leq").replace("\\ge", "\\geq")

    raw_lines = [ln.strip() for ln in re.split(r"\\\\|\n", cleaned) if ln.strip()]
    return raw_lines or [cleaned]


def _render_equation_sheet_sync(equations: list[str]) -> bytes | None:
    """Render 1 or more display equations onto a single clean high-DPI equation card PNG."""
    rows: list[tuple[str, str]] = []
    for idx, expr in enumerate(equations, start=1):
        lines = _normalize_for_mathtext(expr)
        for line_i, ln in enumerate(lines):
            label = f"({idx})" if (len(equations) > 1 and line_i == 0) else ""
            rows.append((label, f"${ln}$"))

    if not rows:
        return None

    max_len = max(len(r[1]) for r in rows)
    fig_width = min(10.5, max(5.8, 4.2 + max_len * 0.065))
    fig_height = max(1.15, 0.72 * len(rows) + 0.35)

    plt = _get_pyplot()
    with _RENDER_LOCK:
        fig = plt.figure(figsize=(fig_width, fig_height), dpi=220)
        fig.patch.set_facecolor("#F8FAFC")
        ax = fig.add_axes([0, 0, 1, 1])
        ax.set_facecolor("#F8FAFC")
        ax.set_axis_off()
        try:
            n = len(rows)
            for i, (label, math_str) in enumerate(rows):
                y = 0.5 if n == 1 else (1.0 - (i + 0.65) / (n + 0.3))
                if label:
                    ax.text(
                        0.04,
                        y,
                        label,
                        ha="left",
                        va="center",
                        fontsize=12,
                        color="#64748B",
                        fontweight="bold",
                    )
                ax.text(
                    0.52 if len(equations) > 1 else 0.5,
                    y,
                    math_str,
                    ha="center",
                    va="center",
                    fontsize=16,
                    color="#0F172A",
                )

            buf = io.BytesIO()
            fig.savefig(
                buf,
                format="png",
                dpi=220,
                bbox_inches="tight",
                pad_inches=0.25,
                facecolor="#F8FAFC",
            )
            return buf.getvalue()
        except Exception as exc:
            logger.debug("Matplotlib mathtext failed for sheet %r: %s", equations[0][:60], exc)
            return None
        finally:
            plt.close(fig)


async def render_equations_to_pngs(text: str, max_equations: int = 6) -> list[tuple[str, bytes]]:
    """Render display equations into a clean equation-sheet PNG (or per-equation fallback)."""
    equations = extract_display_equations(text, max_equations=max_equations)
    if not equations:
        return []

    sheet_png = await asyncio.to_thread(_render_equation_sheet_sync, equations)
    if sheet_png:
        return [("\n".join(equations), sheet_png)]

    # Fallback: render valid ones individually so one bad LaTeX token doesn't drop all equations
    rendered: list[tuple[str, bytes]] = []
    for eq in equations:
        png = await asyncio.to_thread(_render_equation_sheet_sync, [eq])
        if png:
            rendered.append((eq, png))
    return rendered
