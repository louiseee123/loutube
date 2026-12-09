#!/usr/bin/env python3
"""Remove comments and docstrings from the Python sources (token-based, always re-compiled)."""
import io, re, tokenize
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FILES = sorted(ROOT.glob("backend/*.py")) + [ROOT / "api" / "index.py"]
STATEMENT_END = (tokenize.NEWLINE, tokenize.NL, tokenize.INDENT, tokenize.DEDENT)
TRIPLE = ('"""', "'''")


def strip(source: str) -> str:
    toks = list(tokenize.generate_tokens(io.StringIO(source).readline))
    lines = source.splitlines(keepends=True)
    drop = set()

    for idx, tok in enumerate(toks):
        if tok.type == tokenize.COMMENT:
            row, col = tok.start
            if col == 0 and row <= 2:
                continue
            head = lines[row - 1][:col]
            lines[row - 1] = head + "\n" if head.strip() else ""
        elif tok.type == tokenize.STRING and tok.string.startswith(TRIPLE):
            prev = next((t for t in reversed(toks[:idx]) if t.type not in (tokenize.NL, tokenize.COMMENT)), None)
            if prev is None or prev.type in STATEMENT_END or prev.type == tokenize.OP and prev.string in (":", ";"):
                start_row, start_col = tok.start
                end_row, end_col = tok.end
                before = lines[start_row - 1][:start_col]
                after = lines[end_row - 1][end_col:]
                if not before.strip() and not after.strip():
                    drop.update(range(start_row, end_row + 1))

    text = "".join(l for i, l in enumerate(lines, start=1) if i not in drop)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    return text.lstrip("\n")


total = 0
for f in FILES:
    src = f.read_text()
    out = strip(src)
    try:
        compile(out, str(f), "exec")
    except SyntaxError as exc:
        print(f"  SKIP {f} (would break: {exc})")
        continue
    f.write_text(out)
    total += len(src) - len(out)
    print(f"  {f.relative_to(ROOT)}  -{len(src) - len(out)} chars")
print(f"done, {total} characters removed")
