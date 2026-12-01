#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""拆分结构静态名字检查（12-01 拆分重构起用）。

背景：bot.py 拆成主模块 + bot_* 子模块后，子模块顶部 `import bot`、函数体
`bot.X` 延迟访问共享态。漏改一个跨模块裸名是 NameError——运行时才炸，
py_compile / import 冒烟都抓不到（模块级不执行函数体）。本工具用纯 ast
静态扫描把两类错当场抓住：

① 裸名未解析：任何函数/方法体内 Load 的名字必须在本模块可见
   （顶层定义/顶层与函数内 import/参数/局部赋值/嵌套函数名/内置）；
② bot.X 拼错或没 re-export：子模块里 `bot.X` 的 X 必须是 bot.py 顶层
   赋过/导入过/定义过的名字。

用法：python tests/reflint.py   （退出码 0=干净，1=有问题）
"""
import ast
import builtins
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILTINS = set(dir(builtins))


def _arg_names(a) -> set:
    out = set()
    for arg in list(a.args) + list(a.kwonlyargs) + list(a.posonlyargs):
        out.add(arg.arg)
    if a.vararg:
        out.add(a.vararg.arg)
    if a.kwarg:
        out.add(a.kwarg.arg)
    return out


def _import_names(node) -> set:
    return {(a.asname or a.name).split(".")[0] for a in node.names}


def toplevel_names(tree) -> set:
    """模块级可见名（含 If/Try 状态加载块里的赋值；跳过函数体）。"""
    names = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
            continue
        for sub in ast.walk(node):
            if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda,
                                ast.ClassDef)):
                continue
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                names.add(sub.id)
            elif isinstance(sub, (ast.Import, ast.ImportFrom)):
                names |= _import_names(sub)
    return names


def local_scan(fn) -> set:
    """函数局部名：参数/赋值/嵌套函数名/函数内 import/comprehension/except。"""
    local = _arg_names(fn.args)
    for node in ast.walk(fn):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            local.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            local.add(node.name)
            local |= _arg_names(node.args)
        elif isinstance(node, ast.Lambda):
            local |= _arg_names(node.args)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            local |= _import_names(node)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            local.add(node.name)
        elif isinstance(node, ast.comprehension):
            for t in ast.walk(node.target):
                if isinstance(t, ast.Name):
                    local.add(t.id)
    return local


def check_file(path: Path, bot_names) -> list:
    src = path.read_text(encoding="utf-8")
    tree = ast.parse(src)
    mod_names = toplevel_names(tree)
    errors = []

    def scan_fn(fn, label):
        loc = local_scan(fn)
        for n in ast.walk(fn):
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) \
                    and n.id not in loc and n.id not in mod_names and n.id not in BUILTINS:
                errors.append(f"{path.name} {label}: 裸名 {n.id} 未解析 (line {n.lineno})")

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scan_fn(node, node.name)
        elif isinstance(node, ast.ClassDef):
            for m in node.body:
                if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    scan_fn(m, f"{node.name}.{m.name}")
    if bot_names is not None:
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) \
                    and node.value.id == "bot" and node.attr not in bot_names:
                errors.append(f"{path.name}: bot.{node.attr} 不在 bot.py 顶层名集合 "
                              f"(line {node.lineno})")
    return errors


def main() -> int:
    bot_path = ROOT / "bot.py"
    bot_names = toplevel_names(ast.parse(bot_path.read_text(encoding="utf-8")))
    errors = check_file(bot_path, None)  # bot.py 自身只做裸名检查
    for p in sorted(ROOT.glob("bot_*.py")):
        if p.name == "bot_paths.py":
            continue  # 无 bot 依赖的纯常量模块，仍查裸名
        errors += check_file(p, bot_names)
    errors += check_file(ROOT / "bot_paths.py", None)
    for e in errors:
        print(f"[FAIL] {e}")
    print(f"\n{'=' * 46}\n{'干净：全部名字可解析' if not errors else '失败 ' + str(len(errors)) + ' 项'}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
