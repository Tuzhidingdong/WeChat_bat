from __future__ import annotations
import argparse, html, re, sys
from pathlib import Path
try:
    from .collections import build_publication_footer
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from scripts.collections import build_publication_footer

STYLE = {
    "body": "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,'Helvetica Neue',Arial,'PingFang SC','Hiragino Sans GB','Microsoft YaHei',sans-serif;color:#242424;font-size:16px;line-height:1.85;letter-spacing:.2px;word-break:normal;overflow-wrap:break-word;text-align:justify;text-justify:inter-ideograph;line-break:strict;",
    "p": "margin:0 0 18px 0;line-height:1.85;text-align:justify;text-justify:inter-ideograph;",
    "h2": "font-size:20px;line-height:1.5;font-weight:700;color:#202020;margin:30px 0 14px 0;padding-left:10px;border-left:3px solid #218c72;",
    "h3": "font-size:17px;line-height:1.5;font-weight:700;color:#333;margin:22px 0 10px 0;",
    "blockquote": "margin:16px 0;padding:10px 14px;border-left:3px solid #9aa8a2;background:#f6f8f7;color:#555;text-align:justify;text-justify:inter-ideograph;",
    "img": "max-width:100%;height:auto;display:block;margin:18px auto;",
    "li": "margin:0 0 8px 0;text-align:justify;text-justify:inter-ideograph;",
    "table": "width:100%;border-collapse:collapse;margin:18px 0;font-size:14px;",
    "math_block": "margin:18px auto;padding:12px 14px;background:#f8faf9;border-left:3px solid #218c72;border-radius:4px;text-align:center;max-width:100%;box-sizing:border-box;overflow-x:auto;",
    "math_font": "display:inline-block;max-width:100%;font-family:Cambria,'Times New Roman',Georgia,serif;font-size:17px;color:#1c2e2a;letter-spacing:0;line-height:1.8;white-space:normal;overflow-wrap:anywhere;",
    "inline_math": "font-family:Cambria,'Times New Roman',Georgia,serif;font-size:1em;color:#1c2e2a;padding:0 2px;line-height:1.5;white-space:normal;",
    "meta_card": "margin:22px 0;padding:14px 18px;background:#f8faf9;border-left:3px solid #218c72;border-radius:4px;font-size:14.5px;line-height:1.75;color:#333;box-shadow:0 1px 2px rgba(0,0,0,0.02);",
    "byline_box": "margin:28px 0 12px 0;padding:10px 14px;background:#f9faf9;border-radius:4px;text-align:left;font-size:12px;color:#75827c;letter-spacing:0.5px;border:1px solid #edf2ef;",
    "column_pill": "display:inline-block;background:#e8f4f0;color:#1d7a63;font-size:13px;font-weight:600;padding:4px 12px;border-radius:16px;margin:4px 0 16px 0;letter-spacing:0.5px;",
    "code_pre": "background:#f6f8f7;padding:12px 14px;border-radius:6px;overflow-x:auto;font-family:Consolas,Menlo,Monaco,monospace;font-size:13.5px;line-height:1.55;color:#2c3e50;border:1px solid #e8ece9;margin:18px 0;"
}

_GREEK = {
    "alpha": "<i>α</i>", "beta": "<i>β</i>", "gamma": "<i>γ</i>",
    "delta": "<i>δ</i>", "epsilon": "<i>ε</i>", "varepsilon": "<i>ϵ</i>",
    "zeta": "<i>ζ</i>", "eta": "<i>η</i>", "theta": "<i>θ</i>",
    "vartheta": "<i>ϑ</i>", "iota": "<i>ι</i>", "kappa": "<i>κ</i>",
    "lambda": "<i>λ</i>", "mu": "<i>μ</i>", "nu": "<i>ν</i>",
    "xi": "<i>ξ</i>", "omicron": "<i>ο</i>", "pi": "<i>π</i>",
    "varpi": "<i>ϖ</i>", "rho": "<i>ρ</i>", "varrho": "<i>ϱ</i>",
    "sigma": "<i>σ</i>", "varsigma": "<i>ς</i>", "tau": "<i>τ</i>",
    "upsilon": "<i>υ</i>", "phi": "<i>ϕ</i>", "varphi": "<i>φ</i>",
    "chi": "<i>χ</i>", "psi": "<i>ψ</i>", "omega": "<i>ω</i>",
    "Gamma": "Γ", "Delta": "Δ", "Theta": "Θ", "Lambda": "Λ",
    "Xi": "Ξ", "Pi": "Π", "Sigma": "Σ", "Upsilon": "Υ",
    "Phi": "Φ", "Psi": "Ψ", "Omega": "Ω",
}

_MATH_SYMBOLS = {
    "cdots": "⋯", "dots": "…", "ldots": "…", "vdots": "⋮", "ddots": "⋱",
    "times": "×", "otimes": "⊗", "pm": "±", "mp": "∓", "cdot": "·", "bullet": "•",
    "ast": "∗", "star": "⋆", "div": "÷", "degree": "°", "circ": "°", "AA": "Å",
    "approx": "≈", "sim": "∼", "simeq": "≃", "cong": "≅", "equiv": "≡",
    "ne": "≠", "neq": "≠", "le": "≤", "leq": "≤", "ge": "≥", "geq": "≥",
    "lesssim": "≲", "gtrsim": "≳",
    "ll": "≪", "gg": "≫", "infty": "∞", "propto": "∝", "partial": "∂",
    "nabla": "∇", "ell": "ℓ", "hbar": "ℏ", "Re": "ℜ", "Im": "ℑ",
    "dagger": "†", "ddagger": "‡",
    "in": "∈", "notin": "∉", "subset": "⊂", "subseteq": "⊆",
    "supset": "⊃", "supseteq": "⊇", "cap": "∩", "cup": "∪",
    "forall": "∀", "exists": "∃", "emptyset": "∅",
    "rightarrow": "→", "to": "→", "leftarrow": "←", "Rightarrow": "⇒",
    "longrightarrow": "⟶", "longleftarrow": "⟵", "Longrightarrow": "⟹",
    "Leftarrow": "⇐", "Leftrightarrow": "⇔", "leftrightarrow": "↔",
    "rightleftharpoons": "⇌", "leftharpoons": "⇌", "leftrightharpoons": "⇌",
    "uparrow": "↑", "downarrow": "↓", "mapsto": "↦",
    "parallel": "∥", "mid": "∣",
    "{": "{", "}": "}", "|": "|", "%": "%", "_": "_", "#": "#",
    "&": "&", "$": "$",
}

_MATH_OPERATORS = {
    "sum": "∑", "prod": "∏", "coprod": "∐", "int": "∫",
    "iint": "∬", "iiint": "∭", "oint": "∮",
    "min": "min", "max": "max", "inf": "inf", "sup": "sup",
    "lim": "lim", "limsup": "lim sup", "liminf": "lim inf",
    "ln": "ln", "log": "log", "exp": "exp",
    "sin": "sin", "cos": "cos", "tan": "tan", "cot": "cot",
    "sec": "sec", "csc": "csc", "arcsin": "arcsin", "arccos": "arccos",
    "arctan": "arctan", "det": "det", "deg": "deg", "Pr": "Pr",
}

_IGNORED_MATH_COMMANDS = {
    "left", "right", "displaystyle", "textstyle", "scriptstyle",
    "scriptscriptstyle", "limits", "nolimits", "quad", "qquad",
    "enspace", "enskip", "hspace", "!", ",", ";", ":", "big", "Big", "bigg", "Bigg",
}


def _read_command(source: str, index: int) -> tuple[str, int]:
    """Read a TeX command beginning at source[index] == backslash."""
    j = index + 1
    if j < len(source) and source[j].isalpha():
        while j < len(source) and source[j].isalpha():
            j += 1
    elif j < len(source):
        j += 1
    return source[index + 1:j], j


def _extract_group(source: str, index: int, opener: str = "{", closer: str = "}") -> tuple[str, int]:
    """Return a balanced group and the first index after it."""
    while index < len(source) and source[index].isspace():
        index += 1
    if index >= len(source) or source[index] != opener:
        return "", index
    depth = 1
    j = index + 1
    start = j
    while j < len(source):
        if source[j] == "\\":
            # An escaped brace is content, not a group delimiter.
            j += 2
            continue
        if source[j] == opener:
            depth += 1
        elif source[j] == closer:
            depth -= 1
            if depth == 0:
                return source[start:j], j + 1
        j += 1
    # Malformed input: preserve the unmatched opener as escaped literal text.
    literal_opener = r"\{" if opener == "{" else opener
    return literal_opener + source[index + 1:], len(source)


def _fraction_html(numerator: str, denominator: str) -> str:
    # Inline spans are more predictable than HTML tables in the WeChat editor.
    # The underline belongs to the numerator's intrinsic width, never a 100%-wide row.
    return (
        '<span style="display:inline-block;vertical-align:middle;text-align:center;'
        'line-height:1.12;margin:0 3px;max-width:100%;">'
        '<span style="display:block;border-bottom:1px solid #1c2e2a;'
        'padding:0 3px 2px;white-space:nowrap;">'
        f'{numerator}</span>'
        '<span style="display:block;padding:2px 3px 0;white-space:nowrap;">'
        f'{denominator}</span></span>'
    )


def _parse_argument(source: str, index: int, *, radical_context: bool = False) -> tuple[str, int]:
    while index < len(source) and source[index].isspace():
        index += 1
    if index >= len(source):
        return "", index
    if source[index] == "{":
        inner, end = _extract_group(source, index)
        return _parse_latex(inner, radical_context=radical_context), end
    if source[index] == "\\":
        command, cmd_end = _read_command(source, index)
        if command == "bullet" and radical_context:
            return "·", cmd_end
    return _parse_atom(source, index)
    return _parse_atom(source, index)


def _parse_command(source: str, index: int) -> tuple[str, int]:
    command, j = _read_command(source, index)

    if command == "begin":
        env_name, end = _extract_group(source, j)
        env = env_name.strip()
        end_tag = f"\\end{{{env}}}"
        close_idx = source.find(end_tag, end)
        if env == "cases" and close_idx != -1:
            inner = source[end:close_idx]
            rows_html: list[str] = []
            for raw_row in re.split(r"\\\\", inner):
                row_str = raw_row.strip()
                if not row_str:
                    continue
                cols = [_parse_latex(col.strip()) for col in row_str.split("&")]
                cells_html = "".join(
                    f'<span style="display:table-cell;text-align:left;padding:1px 12px 1px 0;white-space:nowrap;">{c}</span>'
                    if idx == 0
                    else f'<span style="display:table-cell;text-align:left;padding:1px 0;white-space:nowrap;">{c}</span>'
                    for idx, c in enumerate(cols)
                )
                rows_html.append(f'<span style="display:table-row;">{cells_html}</span>')
            brace_size = f"{max(2.0, 1.35 * max(1, len(rows_html))):.2f}em"
            cases_html = (
                '<span style="display:inline-flex;align-items:center;vertical-align:middle;margin:2px 4px;">'
                f'<span style="font-size:{brace_size};line-height:1;font-weight:300;margin-right:4px;'
                'font-family:Cambria,\'Times New Roman\',Georgia,serif;">&#123;</span>'
                '<span style="display:inline-table;border-collapse:collapse;text-align:left;line-height:1.5;">'
                f'{"".join(rows_html)}'
                '</span></span>'
            )
            return cases_html, close_idx + len(end_tag)

    if command in {"frac", "dfrac", "tfrac"}:
        numerator, j = _parse_argument(source, j)
        denominator, j = _parse_argument(source, j)
        return _fraction_html(numerator, denominator), j

    if command == "sqrt":
        root_index = ""
        while j < len(source) and source[j].isspace():
            j += 1
        if j < len(source) and source[j] == "[":
            raw_index, j = _extract_group(source, j, "[", "]")
            root_index = f'<sup style="font-size:.65em;">{_parse_latex(raw_index)}</sup>'
        radicand, j = _parse_argument(source, j)
        return (
            '<span style="display:inline-block;vertical-align:middle;white-space:nowrap;">'
            f'{root_index}√<span style="text-decoration:overline;">{radicand}</span></span>',
            j,
        )

    if command in {"text", "textrm", "mbox"}:
        raw, end = _extract_group(source, j)
        raw = raw.replace(r"\%", "%").replace(r"\AA", "Å").replace(r"\circ", "°").replace(r"\_", "_")
        return html.escape(raw, quote=False), end

    if command == "operatorname":
        if j < len(source) and source[j] == "*":
            j += 1
        op_name, end = _parse_argument(source, j)
        return f'<span style="font-style:normal;">{op_name}</span>', end

    if command == "tag":
        starred = j < len(source) and source[j] == "*"
        if starred:
            j += 1
        label, end = _parse_argument(source, j)
        rendered = label if starred else f"({label})"
        return f' <span style="margin-left:12px;color:#5a6b65;">{rendered}</span>', end

    if command == "xrightarrow":
        label, end = _parse_argument(source, j)
        return f' <span style="white-space:nowrap;">—({label})→</span> ', end

    if command == "mathbb":
        raw, end = _extract_group(source, j)
        double_struck = {"R": "ℝ", "Z": "ℤ", "Q": "ℚ", "C": "ℂ", "N": "ℕ"}
        return html.escape(double_struck.get(raw.strip(), raw), quote=False), end

    wrappers = {
        "mathrm": ('<span style="font-style:normal;">', '</span>'),
        "rm": ('<span style="font-style:normal;">', '</span>'),
        "mathbf": ("<strong>", "</strong>"),
        "boldsymbol": ("<strong>", "</strong>"),
        "mathit": ("<i>", "</i>"),
        "mathcal": ('<span style="font-family:serif;font-style:italic;">', '</span>'),
        "overline": ('<span style="text-decoration:overline;">', '</span>'),
        "underline": ('<span style="text-decoration:underline;">', '</span>'),
        "vec": ('<span style="text-decoration:overline;">', '</span>'),
        "hat": ('<span style="text-decoration:overline;">', '</span>'),
        "bar": ('<span style="text-decoration:overline;">', '</span>'),
        "dot": ('', '&#775;'),
        "ddot": ('', '&#776;'),
        "tilde": ('', '&#771;'),
    }
    if command in wrappers:
        content, end = _parse_argument(source, j)
        before, after = wrappers[command]
        return before + content + after, end

    if command in {" ", "\t", "\n", ",", ";", ":"}:
        return " ", j

    if command in _IGNORED_MATH_COMMANDS:
        if command in {"quad", "qquad", "enspace", "enskip"}:
            return "&nbsp;&nbsp;" if command != "qquad" else "&nbsp;&nbsp;&nbsp;&nbsp;", j
        return "", j

    if command in _GREEK:
        return _GREEK[command], j
    if command in _MATH_SYMBOLS:
        return html.escape(_MATH_SYMBOLS[command], quote=False), j
    if command in _MATH_OPERATORS:
        return f'<span style="font-style:normal;">{_MATH_OPERATORS[command]}</span>', j

    # Preserve unknown commands instead of silently dropping scientific notation,
    # and keep a space before any following group so the command never glues onto variables.
    unknown_html = html.escape("\\" + command, quote=False)
    if j < len(source) and source[j] == "{":
        unknown_html += " "
    return unknown_html, j


def _parse_atom(source: str, index: int) -> tuple[str, int]:
    if index >= len(source):
        return "", index
    char = source[index]
    if char == "\\":
        return _parse_command(source, index)
    if char == "{":
        inner, end = _extract_group(source, index)
        return _parse_latex(inner), end
    return html.escape(char, quote=False), index + 1


def _is_chemical_radical_base(prefix: str) -> bool:
    """Return True when prefix ends with a chemical species token rather than a math variable."""
    if not prefix or prefix[-1].isspace():
        return False
    return bool(
        re.search(
            r'(?:\\(?:mathrm|text)\{[A-Za-z0-9_{}]*[A-Z][A-Za-z0-9_{}]*\}|[A-Z][A-Za-z0-9]*(?:_(?:\d+|\{[^{}]+\}))*|\))$',
            prefix,
        )
    )


def _is_inline_chemical_radical_bullet(source: str, index: int, cmd_end: int) -> bool:
    """Distinguish inline chemical radical dots (e.g. HO\\bullet) from math \\bullet."""
    if index > 0 and _is_chemical_radical_base(source[:index]):
        return True
    if index == 0 or source[index - 1].isspace() or source[index - 1] in "(+=[":
        if source[cmd_end:].startswith(("{", r"\mathrm{", r"\text{")):
            return True
    return False


def _parse_latex(source: str, *, radical_context: bool = False) -> str:
    out: list[str] = []
    i = 0
    while i < len(source):
        char = source[i]
        if char in "^_":
            is_radical_sup = char == "^" and _is_chemical_radical_base(source[:i])
            argument, end = _parse_argument(source, i + 1, radical_context=is_radical_sup)
            tag = "sup" if char == "^" else "sub"
            out.append(f'<{tag} style="font-size:.72em;line-height:0;">{argument}</{tag}>')
            i = max(end, i + 1)
            continue
        if char == "\\":
            command, cmd_end = _read_command(source, i)
            if command == "bullet" and (
                radical_context or _is_inline_chemical_radical_bullet(source, i, cmd_end)
            ):
                out.append("·")
                i = cmd_end
                continue
        atom, end = _parse_atom(source, i)
        out.append(atom)
        i = max(end, i + 1)
    return "".join(out)


def format_math_latex(tex: str) -> str:
    """Render a practical scientific-LaTeX subset to safe, inline HTML."""
    source = tex.strip()
    # Common model shorthand: gamma-star is often written as γ* rather than γ^*.
    source = re.sub(r'(?<=[A-Za-z\u0370-\u03FF0-9])\*(?=\s*=)', '^*', source)
    return _parse_latex(source)


def _consume_command_expression(source: str, index: int) -> int:
    """Find the end of a bare fraction/root command for inline equation recovery."""
    command, j = _read_command(source, index)
    if command == "begin":
        env_name, end = _extract_group(source, j)
        env = env_name.strip()
        end_tag = f"\\end{{{env}}}"
        close_idx = source.find(end_tag, end)
        if env == "cases" and close_idx != -1:
            inner = source[end:close_idx]
            rows_html: list[str] = []
            for raw_row in re.split(r"\\\\", inner):
                row_str = raw_row.strip()
                if not row_str:
                    continue
                cols = [_parse_latex(col.strip()) for col in row_str.split("&")]
                cells_html = "".join(
                    f'<span style="display:table-cell;text-align:left;padding:1px 12px 1px 0;white-space:nowrap;">{c}</span>'
                    if idx == 0
                    else f'<span style="display:table-cell;text-align:left;padding:1px 0;white-space:nowrap;">{c}</span>'
                    for idx, c in enumerate(cols)
                )
                rows_html.append(f'<span style="display:table-row;">{cells_html}</span>')
            brace_size = f"{max(2.0, 1.35 * max(1, len(rows_html))):.2f}em"
            cases_html = (
                '<span style="display:inline-flex;align-items:center;vertical-align:middle;margin:2px 4px;">'
                f'<span style="font-size:{brace_size};line-height:1;font-weight:300;margin-right:4px;'
                'font-family:Cambria,\'Times New Roman\',Georgia,serif;">&#123;</span>'
                '<span style="display:inline-table;border-collapse:collapse;text-align:left;line-height:1.5;">'
                f'{"".join(rows_html)}'
                '</span></span>'
            )
            return cases_html, close_idx + len(end_tag)

    if command in {"frac", "dfrac", "tfrac"}:
        _, j = _extract_group(source, j)
        _, j = _extract_group(source, j)
    elif command == "sqrt":
        while j < len(source) and source[j].isspace():
            j += 1
        if j < len(source) and source[j] == "[":
            _, j = _extract_group(source, j, "[", "]")
        _, j = _extract_group(source, j)
    else:
        return j
    while j < len(source) and source[j] in "^_":
        j += 1
        while j < len(source) and source[j].isspace():
            j += 1
        if j < len(source) and source[j] == "{":
            _, j = _extract_group(source, j)
        elif j < len(source):
            j += 1
    return j


def _is_bare_math_line(line: str) -> bool:
    """Recognize an equation-only line that omitted Markdown math delimiters."""
    value = line.strip()
    if not value or re.search(r'[\u3400-\u9fff]', value):
        return False
    if not re.search(r'\\[A-Za-z]+', value):
        return False
    if not re.search(r'(?:=|≈|≃|≤|≥|→|↔)', value):
        return False
    lhs = r'(?:[A-Za-z\u0370-\u03FF][A-Za-z0-9\u0370-\u03FF_{}^*]*\s*(?:=|≈|≃|≤|≥)\s*)?'
    return bool(re.match(r'^\s*' + lhs + r'\\', value))


def format_scientific_symbols(text: str) -> str:
    """Format plain-text chemical formulas, ion valences, unit exponents, and
    selected kinetic symbols into HTML <sub>/<sup> tags while preserving
    existing HTML tags, <code>/<sub>/<sup> blocks, and math tokens."""
    if not text:
        return text

    protected: list[str] = []

    def _protect(m: re.Match) -> str:
        protected.append(m.group(0))
        return f"__SCI_PROT_{len(protected) - 1}__"

    # Protect code blocks, existing sub/sup, HTML tags, DOIs, and math tokens.
    s = re.sub(
        r'<code\b[^>]*>.*?</code>|<sub\b[^>]*>.*?</sub>|<sup\b[^>]*>.*?</sup>|<[^>]+>|10\.\d{4,9}/[^\s<>"\'()]+|__MATH_TOKEN_\d+__',
        _protect,
        text,
        flags=re.DOTALL | re.IGNORECASE,
    )

    # 1. Bracketed or plain ion charges: [Fe3+], [Fe(OH)(H2O)5]2+, Fe3+, OH−, SO42-
    #    Do not match H-bond (hyphen followed by letter) or ranges.
    #    Use (?<![A-Za-z0-9]) instead of \b so Chinese-adjacent tokens like 监测Fe3+浓度 match.
    s = re.sub(
        r'(\]|(?<![A-Za-z0-9])[A-Z][a-z]?(?:\([^)]+\)\d*)*)(\d*[+−-])(?![A-Za-z0-9])',
        lambda m: f"{m.group(1)}<sup>{m.group(2)}</sup>",
        s,
    )

    # 2. Chemical formulas (including decimal stoichiometry & confirmed O16/O18 isotopes):
    #    (a) Confirmed oxygen isotope pattern: SrTi (O16 0 . 67 O18 0 . 33 ) 3 -> SrTi(<sup>16</sup>O<sub>0.67</sub><sup>18</sup>O<sub>0.33</sub>)<sub>3</sub>
    s = re.sub(
        r'SrTi\s*\(\s*O16\s+(\d+)\s*\.\s*(\d+)\s+O18\s+(\d+)\s*\.\s*(\d+)\s*\)\s*(\d+)',
        r'SrTi(<sup>16</sup>O<sub>\1.\2</sub><sup>18</sup>O<sub>\3.\4</sub>)<sub>\5</sub>',
        s,
    )
    #    (b) Closing paren followed by count: (H2O)5 -> (H2O)<sub>5</sub>
    s = re.sub(r'(\))(\d+(?:\.\d+)?)(?![A-Za-z0-9])', r'\1<sub>\2</sub>', s)
    #    (c) Space-separated decimal stoichiometry in multi-element formulas: Ba0.77 Ca0.23 TiO3 -> Ba0.77Ca0.23TiO3
    s = re.sub(
        r'(?<![A-Za-z])([A-Z][a-z]?\d+\.\d+)\s+(?=[A-Z][a-z]?)',
        r'\1',
        s,
    )
    #    (d) Multi-element or element+digit+element formulas (supports decimal stoichiometry):
    #        Require at least two element-like segments so Figure 3 / Fig. 3 / C1 / 2024 are untouched.
    s = re.sub(
        r'(?<![A-Za-z0-9])((?:[A-Z][a-z]?(?:\d+(?:\.\d+)?)?){2,})(?![A-Za-z0-9])',
        lambda m: re.sub(r'([A-Za-z])(\d+(?:\.\d+)?)', r'\1<sub>\2</sub>', m.group(1)),
        s,
    )
    #    (e) Common homonuclear diatomic/triatomic molecules: H2, O2, N2, Cl2, Br2, I2, F2, O3
    s = re.sub(r'(?<![A-Za-z0-9])(H|O|N|Cl|Br|I|F)(2|3)(?![A-Za-z0-9])', r'\1<sub>\2</sub>', s)

    # 3. Kinetic / electrochemical / electro-optic subscripted symbols: kobs, kapp, r51
    s = re.sub(r'(?<![A-Za-z0-9])k(obs|app)(?![A-Za-z0-9])', r'k<sub>\1</sub>', s)
    s = re.sub(r'(?<![A-Za-z0-9])r(51)(?![A-Za-z0-9])', r'r<sub>\1</sub>', s)

    # 4. Unit exponents: cm−2, cm-2, cm−1, cm2, cm3, s−1, mV dec−1, mA cm−2, etc.
    s = re.sub(
        r'(?<![A-Za-z])(cm|mm|nm|μm|um|mA|mV|mol|min|sec|m|s|h|g|L|K)([−-]?\d+)(?![A-Za-z0-9])',
        r'\1<sup>\2</sup>',
        s,
    )

    for idx, tok in enumerate(protected):
        s = s.replace(f"__SCI_PROT_{idx}__", tok)
    return s


RENDERER_VERSION = "render_wechat-v4"


_CHINESE_CHAR = r'[\u4e00-\u9fff]'
_CHINESE_PUNCT = r'[，。；：！？、（）《》【】“”‘’]'


def _clean_inline_typography(text: str) -> str:
    """Remove accidental ASCII spaces between Chinese chars/punctuation and
    residual LaTeX spacing backslashes (e.g. '4.75\\ pm' -> '4.75 pm'),
    while preserving HTML tags, <code>/<pre>, URLs, and math tokens."""
    protected_re = re.compile(
        r'(<(?:code|pre)\b[^>]*>.*?</(?:code|pre)>|<[^>]+>|__MATH_TOKEN_\d+__|https?://[^\s<>"\']+)',
        re.DOTALL | re.IGNORECASE,
    )
    parts = protected_re.split(text)
    for idx in range(0, len(parts), 2):
        seg = parts[idx]
        if not seg:
            continue
        # Clean residual LaTeX spacing escapes like "4.75\ pm" or "1\ ppm"
        seg = re.sub(r'(?<![\\A-Za-z])\\[ \t]+', ' ', seg)
        # Clean extra spaces inside numeric citation brackets: [ 10, 11 ] -> [10, 11], [ 13 ] -> [13]
        seg = re.sub(
            r'\[\s*(\d+(?:\s*[-–,]\s*\d+)*)\s*\]',
            lambda m: "[" + re.sub(r'\s*,\s*', ', ', m.group(1).strip()) + "]",
            seg,
        )
        # Remove accidental ASCII spaces/tabs between Chinese characters
        seg = re.sub(rf'(?<={_CHINESE_CHAR})[ \t]+(?={_CHINESE_CHAR})', '', seg)
        # Remove accidental ASCII spaces/tabs between Chinese char and Chinese punctuation
        seg = re.sub(rf'(?<={_CHINESE_CHAR})[ \t]+(?={_CHINESE_PUNCT})', '', seg)
        seg = re.sub(rf'(?<={_CHINESE_PUNCT})[ \t]+(?={_CHINESE_CHAR})', '', seg)
        parts[idx] = seg
    return ''.join(parts)


def _normalize_figure_caption(cap: str) -> tuple[str | None, str]:
    """Extract a single canonical figure label ('图 N', 'Figure N', or 'Fig. N')
    and strip duplicate leading prefixes without splitting on decimal points."""
    text = cap.strip()
    m = re.match(r'^(图\s*\d+|Figure\s*\d+|Fig\.?\s*\d+)\s*(?:[｜|：:]\s*|(?:\.\s+|\s+))(.*)$', text, re.DOTALL | re.IGNORECASE)
    if not m:
        return None, text
    raw_label = re.sub(r'\s+', ' ', m.group(1).strip())
    rest = m.group(2).strip()
    dup_prefix_re = re.compile(
        r'^(?:图\s*\d+|(?:Figure|Fig\.?)\s*\d+)\s*(?:[｜|：:.、]\s*|\s+)',
        re.IGNORECASE,
    )
    while rest:
        m_dup = dup_prefix_re.match(rest)
        if not m_dup:
            break
        rest = rest[m_dup.end():].strip()
    return raw_label, rest


def inline(text: str) -> str:
    math_tokens: list[str] = []

    def save_math(tex: str) -> str:
        formatted = format_math_latex(tex)
        math_tokens.append(f'<span style="{STYLE["inline_math"]}">{formatted}</span>')
        return f"__MATH_TOKEN_{len(math_tokens)-1}__"

    # Explicit Markdown / LaTeX inline delimiters.
    text_sub = re.sub(r'\$([^$]+)\$', lambda m: save_math(m.group(1)), text)
    text_sub = re.sub(r'\\\((.+?)\\\)', lambda m: save_math(m.group(1)), text_sub)

    # Recover the common bare form gamma-star = fraction when a writer omitted $...$.
    bare_eq = re.compile(
        r'(?<![A-Za-z0-9_])(?P<lhs>[A-Za-z\u0370-\u03FF][A-Za-z0-9\u0370-\u03FF_{}^*]*'
        r'\s*(?:=|≈|≃|≤|≥)\s*)?(?P<command>\\(?:frac|dfrac|tfrac|sqrt))'
    )
    pieces: list[str] = []
    cursor = 0
    for match in bare_eq.finditer(text_sub):
        if match.start() < cursor:
            continue
        command_start = match.start("command")
        expression_end = _consume_command_expression(text_sub, command_start)
        if expression_end <= command_start:
            continue
        expression_start = match.start("lhs") if match.group("lhs") else command_start
        pieces.append(text_sub[cursor:expression_start])
        pieces.append(save_math(text_sub[expression_start:expression_end]))
        cursor = expression_end
    if cursor:
        pieces.append(text_sub[cursor:])
        text_sub = "".join(pieces)

    s = html.escape(text_sub, quote=False)
    s = re.sub(r'\x60([^\x60]+)\x60', r'<code style="background:#f3f4f4;padding:2px 4px;border-radius:3px;font-family:Consolas,monospace;">\1</code>', s)
    s = re.sub(r'\*\*([^*]+?)\*\*[:：]', r'<strong>\1：</strong>', s)
    s = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', s)
    s = re.sub(
        r'(?<![A-Za-z0-9\u0370-\u03FF*])\*(?!\s)([^*\n\u4e00-\u9fff]+?)(?<!\s)\*(?![A-Za-z0-9\u0370-\u03FF*])',
        r'<em>\1</em>',
        s,
    )
    s = re.sub(r'\[([^\]]+)\]\((https?://[^\s)]+)\)', r'<a href="\2" style="color:#1677a8;text-decoration:none;">\1</a>', s)

    def render_img_match(m):
        cap = m.group(1).strip()
        u = m.group(2).strip()
        img_src = u if u.startswith(('http://', 'https://', '//')) else ''
        local_attr = f' data-local-path="{html.escape(u, quote=True)}"' if not img_src else ''
        base_style = STYLE["img"]
        img_tag = f'<img alt="{html.escape(cap, quote=True)}" src="{img_src}"{local_attr} style="{base_style}border-radius:6px;box-shadow:0 2px 5px rgba(0,0,0,0.03);"/>'
        if cap:
            return f'<section style="margin:22px 0;text-align:center;">{img_tag}<div style="font-size:13.5px;line-height:1.65;color:#666;margin:8px auto 0 auto;padding:0 8px;text-align:justify;background:#fafbfa;border-radius:4px;padding:6px 12px;border:1px solid #f0f2f0;">{inline(cap)}</div></section>'
        return img_tag

    s = re.sub(r'!\[([^\]]*)\]\(([^)]+)\)', render_img_match, s)

    s = _clean_inline_typography(s)
    s = format_scientific_symbols(s)

    # Restore protected formula HTML after Markdown emphasis parsing.
    for idx, token in enumerate(math_tokens):
        s = s.replace(f"__MATH_TOKEN_{idx}__", token)
    return s


def _render_math_block(tex: str) -> str:
    return (
        '<section style="' + STYLE["math_block"] + '"><div style="' +
        STYLE["math_font"] + '">' + format_math_latex(tex) + '</div></section>'
    )


def render(md: str, metadata: dict | None = None, collections_config: str | Path | None = None) -> str:
    # Deterministically strip any stray internal workflow markers (inline or escaped)
    # so they never appear as visible text in WeChat HTML and never halt the pipeline.
    md = re.sub(
        r"(?:<!--|&lt;!--)\s*(?:FIGURE_CAPTION_SLOT|COLLECTION_PILLAR_ID)\b.*?(?:-->|--&gt;)",
        "",
        md or "",
        flags=re.IGNORECASE | re.DOTALL,
    )
    lines = md.splitlines()
    out = []
    i = 0
    first_h1 = True
    while i < len(lines):
        line = lines[i].strip()
        if not line or line.startswith('<!--'):
            i += 1
            continue
            
        # Top-of-file YAML or thematic breaks
        if line.startswith('---'):
            if i == 0:
                i += 1
                while i < len(lines) and not lines[i].strip().startswith('---'):
                    i += 1
                i += 1
                continue
            else:
                out.append('<hr style="border:none;border-top:1px solid #e2eae5;margin:28px 0;"/>')
                i += 1
                continue

        # Column pill tag
        if line.startswith('🏷️') or '专栏：' in line:
            out.append(f'<div style="{STYLE["column_pill"]}">{inline(line)}</div>')
            i += 1
            continue

        # Byline box (撰文 / 审核 / 编辑)
        if (line.startswith('撰文：') or line.startswith('文 /') or line.startswith('整理：') or line.startswith('编译：')) and ('审核' in line or '编辑' in line or '校订' in line):
            byline_text = re.sub(r'(?<!^)\s*(?=(?:审核|编辑|校订)[：:])', '\u3000', line)
            out.append(f'<section style="{STYLE["byline_box"]}">{inline(byline_text)}</section>')
            i += 1
            continue

        # Metadata cards: 文献信息：/ 项目信息：/ 文件信息：
        if line.startswith('文献信息：') or line.startswith('项目信息：') or line.startswith('文件信息：'):
            card_lines = [f'<strong>{inline(line)}</strong>']
            i += 1
            while i < len(lines) and lines[i].strip() and not lines[i].strip().startswith('#') and not lines[i].strip().startswith('---') and not (lines[i].strip().startswith('撰文：') or lines[i].strip().startswith('整理：')):
                sub_l = lines[i].strip()
                card_lines.append(f'<div style="margin:4px 0;">{inline(sub_l)}</div>')
                i += 1
            out.append(f'<section style="{STYLE["meta_card"]}">' + ''.join(card_lines) + '</section>')
            continue

        # Code blocks: ``` ... ```
        if line.startswith('```'):
            code_lines = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith('```'):
                code_lines.append(html.escape(lines[i]))
                i += 1
            if i < len(lines):
                i += 1
            code_str = "\n".join(code_lines)
            out.append(f'<pre style="{STYLE["code_pre"]}"><code>{code_str}</code></pre>')
            continue

        # Math block: $$ ... $$
        if line.startswith('$$'):
            buf = [line.lstrip('$').rstrip('$')]
            if not line.endswith('$$') or line == '$$':
                i += 1
                while i < len(lines) and not lines[i].strip().endswith('$$'):
                    buf.append(lines[i].strip())
                    i += 1
                if i < len(lines):
                    buf.append(lines[i].strip().rstrip('$'))
            formula_tex = " ".join(b for b in buf if b).strip()
            formatted = format_math_latex(formula_tex)
            out.append(f'<section style="{STYLE["math_block"]}"><div style="{STYLE["math_font"]}">{formatted}</div></section>')
            i += 1
            continue

        # Display math: \[ ... \] (single-line or multi-line).
        if line.startswith(r"\["):
            first = line[2:]
            if first.rstrip().endswith(r"\]"):
                formula_tex = first.rstrip()[:-2].strip()
                i += 1
            else:
                parts = [first] if first.strip() else []
                i += 1
                while i < len(lines) and not lines[i].strip().endswith(r"\]"):
                    parts.append(lines[i].strip())
                    i += 1
                if i < len(lines):
                    parts.append(lines[i].strip()[:-2].strip())
                    i += 1
                formula_tex = " ".join(part for part in parts if part).strip()
            out.append(_render_math_block(formula_tex))
            continue

        # Recover an equation-only line that omitted math delimiters.
        if _is_bare_math_line(line):
            out.append(_render_math_block(line))
            i += 1
            continue

        # Headers
        if line.startswith('# '):
            if first_h1:
                first_h1 = False
            else:
                out.append(f'<h2 style="{STYLE["h2"]}">{inline(line[2:].strip())}</h2>')
            i += 1
            continue
        if line.startswith('## '):
            out.append(f'<h2 style="{STYLE["h2"]}">{inline(line[3:])}</h2>')
            i += 1
            continue
        if line.startswith('### '):
            out.append(f'<h3 style="{STYLE["h3"]}">{inline(line[4:])}</h3>')
            i += 1
            continue

        # Blockquote
        if line.startswith('> '):
            buf = []
            while i < len(lines) and lines[i].strip().startswith('> '):
                buf.append(lines[i].strip()[2:])
                i += 1
            out.append(f'<blockquote style="{STYLE["blockquote"]}"><p style="{STYLE["p"]}">{inline(" ".join(buf))}</p></blockquote>')
            continue

        # Tables
        if line.startswith('|'):
            rows = []
            while i < len(lines) and lines[i].strip().startswith('|'):
                cells = [c.strip() for c in lines[i].strip().strip('|').split('|')]
                if not all(re.fullmatch(r'[-: ]+', c or ' ') for c in cells):
                    rows.append(cells)
                i += 1
            if rows:
                table = ['<table style="' + STYLE['table'] + '">']
                for ri, row in enumerate(rows):
                    tag = 'th' if ri == 0 else 'td'
                    table.append('<tr>')
                    for cell in row:
                        table.append(f'<{tag} style="border:1px solid #d9dfdc;padding:7px 8px;text-align:left;">{inline(cell)}</{tag}>')
                    table.append('</tr>')
                table.append('</table>')
                out.append(''.join(table))
            continue

        # Lists
        if re.match(r'^[-*+] ', line) or re.match(r'^\d+[.)] ', line):
            ordered = bool(re.match(r'^\d+[.)] ', line))
            tag = 'ol' if ordered else 'ul'
            items = []
            while i < len(lines) and (re.match(r'^\s*[-*+] ', lines[i]) or re.match(r'^\s*\d+[.)] ', lines[i])):
                val = re.sub(r'^\s*(?:[-*+] |\d+[.)] )', '', lines[i].strip())
                items.append(f'<li style="{STYLE["li"]}">{inline(val)}</li>')
                i += 1
            out.append(f'<{tag} style="padding-left:24px;margin:0 0 18px 0;">' + ''.join(items) + f'</{tag}>')
            continue

        # Image block: ![caption](url)
        if line.startswith('!['):
            m_img = re.match(r'^!\[(.*)\]\((https?://[^\)\s]+|[^)]+)\)\s*$', line)
            if m_img:
                cap = m_img.group(1).strip()
                u = m_img.group(2).strip()
                img_src = u if u.startswith(('http://', 'https://', '//')) else ''
                img_p = f'<p style="text-align:center;margin:22px 0 6px 0;"><img data-src="{img_src}" src="{img_src}" style="max-width:100%;height:auto;display:block;margin:0 auto;border-radius:6px;box-shadow:0 2px 6px rgba(0,0,0,0.06);"/></p>'
                if cap:
                    fig_label, fig_body = _normalize_figure_caption(cap)
                    if fig_label is not None:
                        body_html_part = f' {inline(fig_body)}' if fig_body else ''
                        cap_inner = f'<p style="margin:0;font-size:13px;line-height:1.7;color:#475569;text-align:justify;text-justify:inter-ideograph;"><strong style="color:#1e293b;">{inline(fig_label)}</strong>{body_html_part}</p>'
                    else:
                        cap_inner = f'<p style="margin:0;font-size:13px;line-height:1.7;color:#475569;text-align:justify;text-justify:inter-ideograph;">{inline(cap)}</p>'
                    cap_p = f'<div style="max-width:100%;margin:0 auto 22px auto;padding:10px 14px;background:#f8fafc;border-radius:6px;border:1px solid #e2e8f0;box-sizing:border-box;">{cap_inner}</div>'
                    out.append(img_p + cap_p)
                else:
                    out.append(img_p)
                i += 1
                continue

        # Paragraph
        buf = [line]
        i += 1
        while i < len(lines) and lines[i].strip() and not re.match(r'^(#{1,3} |>|\| |[-*+] |\d+[.)] |\$\$|```|---|!\[)', lines[i].strip()) and not (lines[i].strip().startswith('文献信息：') or lines[i].strip().startswith('项目信息：') or lines[i].strip().startswith('文件信息：') or lines[i].strip().startswith('🏷️')):
            buf.append(lines[i].strip())
            i += 1
        out.append(f'<p style="{STYLE["p"]}">{inline(" ".join(buf))}</p>')
        
    body_html = '<section style="' + STYLE['body'] + 'max-width:720px;margin:0 auto;padding:12px 16px;">' + ''.join(out) + '</section>'
    meta = metadata or {}
    account_key = str(meta.get("account_key") or "").strip()
    pillar_id = str(meta.get("pillar_id") or "").strip()
    if account_key or pillar_id:
        if not account_key or not pillar_id:
            raise ValueError("metadata.json must provide both account_key and pillar_id to add the account-specific footer")
        try:
            from .collections import load_native_profile_card, build_collection_link_footer
        except ImportError:
            from scripts.collections import load_native_profile_card, build_collection_link_footer
        card_html = ""
        try:
            card_html, _ = load_native_profile_card(account_key, collections_config)
        except Exception:
            card_html = ""
        link_html, _ = build_collection_link_footer(account_key, pillar_id, collections_config)
        
        # Place collection link and native profile card at the end of the article (card after collection)
        body_html = (
            '<section style="' + STYLE['body'] + 'max-width:720px;margin:0 auto;padding:12px 16px;">'
            + ''.join(out)
            + link_html
            + (card_html if card_html else '')
            + '</section>'
        )
    return body_html

def main() -> int:
    p = argparse.ArgumentParser(description="Render Markdown to WeChat-safe HTML with inline styles")
    p.add_argument("article")
    p.add_argument("--output")
    p.add_argument("--metadata", help="Article metadata JSON; defaults to metadata.json beside the article")
    p.add_argument("--account", help="Override metadata.account_key")
    p.add_argument("--pillar-id", help="Override metadata.pillar_id")
    p.add_argument("--collections-config", default=str(Path(__file__).resolve().parents[1] / "config" / "collections.json"))
    a = p.parse_args()
    src = Path(a.article).resolve()
    metadata_path = Path(a.metadata).resolve() if a.metadata else src.with_name("metadata.json")
    metadata = {}
    if metadata_path.is_file():
        import json
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    if a.account:
        metadata["account_key"] = a.account
    if a.pillar_id:
        metadata["pillar_id"] = a.pillar_id
    body = render(src.read_text(encoding="utf-8"), metadata=metadata, collections_config=a.collections_config)
    dest = Path(a.output).resolve() if a.output else src.with_suffix(".html")
    dest.write_text('<!doctype html><html><head><meta charset="utf-8"></head><body>' + body + '</body></html>', encoding="utf-8")
    print(f"Rendered: {dest}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
