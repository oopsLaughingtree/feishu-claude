# -*- coding: utf-8 -*-
"""拆分重构临时工具（最后收尾时删除）：tokenize 精确改写跨模块裸名 → bot.X。
按 token 列位替换，字符串/注释/属性访问（x.name）不误伤。"""
import io
import sys
import tokenize
from pathlib import Path


def rewrite(path: str, names: set) -> int:
    src = Path(path).read_text(encoding="utf-8")
    toks = list(tokenize.generate_tokens(io.StringIO(src).readline))
    edits = []
    prev = None
    for tok in toks:
        if tok.type == tokenize.NAME and tok.string in names:
            if not (prev is not None and prev.type == tokenize.OP and prev.string == "."):
                edits.append((tok.start[0], tok.start[1], tok.string))
        if tok.type != tokenize.COMMENT:
            prev = tok
    lines = src.splitlines(keepends=True)
    for row, col, name in sorted(edits, reverse=True):
        ln = lines[row - 1]
        assert ln[col:col + len(name)] == name, f"mismatch {path}:{row}:{col}"
        lines[row - 1] = ln[:col] + "bot." + name + ln[col + len(name):]
    Path(path).write_text("".join(lines), encoding="utf-8", newline="")
    return len(edits)


if __name__ == "__main__":
    path = sys.argv[1]
    names = set(sys.argv[2:])
    n = rewrite(path, names)
    print(f"rewrote {n} points in {path}: {sorted(names)}")
