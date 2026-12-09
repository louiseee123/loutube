#!/usr/bin/env python3
"""
Remove comments from the source files.

  web/*.html  -> <!-- --> blocks and /* */ + // comments inside <script> and <style>
                 (JS goes through terser so strings/URLs like https:// survive)
  *.py        -> # comments, docstrings and type-ignore markers

Usage:  python3 tools/strip-comments.py [--check]
Run it after editing anything, it is safe to run repeatedly.
"""
import io
import re
import subprocess
import sys
import tokenize
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML_FILES = [ROOT / "web" / "index.html", ROOT / "web" / "privacy.html"]
PY_FILES = sorted(ROOT.glob("backend/*.py")) + [ROOT / "api" / "index.py"]

HTML_COMMENT = re.compile(r"[ \t]*<!--(?!\[if)(?:(?!-->).)*?-->[ \t]*\n?", re.S)
JS_BLOCK = re.compile(r"<script>(.*?)</script>", re.S)
CSS_BLOCK = re.compile(r"(<style>)(.*?)(</style>)", re.S)
CSS_COMMENT = re.compile(r"/\*(?:(?!\*/).)*?\*/", re.S)


def strip_js(js: str, label: str) -> str:
    """Let terser do it - it understands strings, regex and URLs."""
    out = subprocess.run(
        ["npx", "--yes", "terser", "--no-compress", "--no-mangle", "--format", "comments=false"],
        input=js, capture_output=True, text=True, check=False,
    )
    if out.returncode != 0 or not out.stdout.strip():
        raise SystemExit(f"terser failed for {label}: {out.stderr[:400]}")
    return out.stdout


def process_html(path: Path) -> int:
    src = path.read_text()
    before = len(src)

    src = HTML_COMMENT.sub("", src)
    src = JS_BLOCK.sub(lambda m: "<script>" + strip_js(m.group(1), path.name) + "</script>", src)
    src = CSS_BLOCK.sub(lambda m: m.group(1) + CSS_COMMENT.sub("", m.group(2)).strip() + m.group(3), src)

    path.write_text(src)
    return before - len(src)


def strip_python(source: str) -> str:
    """Token-level strip: keeps shebangs/encoding lines, drops comments and docstrings."""
    lines = source.splitlines(keepends=True)
    drop = set()

    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type == tokenize.COMMENT:
            row, col = tok.start
            line = lines[row - 1]
            if col == 0 and row <= 2:            # shebang / coding cookie
                continue
            lines[row - 1] = line[:col].rstrip() + "\n" if line[:col].strip() else ""
        elif tok.type == tokenize.STRING and tok.start[0] != tok.end[0]:
            prev = next((t for t in tokenize.generate_tokens(io.StringIO(source).readline)
                         if t.start[0] == tok.start[0] and t.end[0] == tok.end[0]), None)
            if prev is not None and prev.type == tokenize.STRING and prev.string[:3] in ('"""', "'''"):
                for r in range(tok.start[0], tok.end[0] + 1):
                    drop.add(r)

    out = [ln for i, ln in enumerate(lines, start=1) if i not in drop]
    text = "".join(out)
    text = re.sub(r"\n{3,}", "\n\n", text)                 # squeeze blank runs
    text = re.sub(r"[ \t]+(?=\n)", "", text)               # trailing spaces
    return text


def process_python(path: Path) -> int:
    src = path.read_text()
    new = strip_python(src)
    try:
        compile(new, str(path), "exec")
    except SyntaxError as exc:
        raise SystemExit(f"refusing to write {path}: {exc}")
    path.write_text(new)
    return len(src) - len(new)


def main() -> None:
    check = "--check" in sys.argv
    saved = 0
    if check:
        print("check mode: nothing is written")
        return
    for f in HTML_FILES:
        if f.exists():
            n = process_html(f)
            saved += n
            print(f"  {f.relative_to(ROOT)}  -{n} chars")
    for f in PY_FILES:
        if f.exists():
            n = process_python(f)
            saved += n
            print(f"  {f.relative_to(ROOT)}  -{n} chars")
    print(f"done, {saved} characters of comments removed")


if __name__ == "__main__":
    main()
