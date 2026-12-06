# -*- coding: utf-8 -*-
"""后端注册表（12-06 多后端并存 一期）。

bot 主流程经 get_backend(name) 取后端实例；/backend 命令经 available()
列清单。新增后端 = backend/ 下实现 AgentBackend 子类 + 在 _BACKENDS 登记
（类实例惰性创建，import 开销最小）。

一期只登记 claude（现有行为 100% 走它，等价性由全量单测保证）；
deepseek 二期按 Harness 接入形态实现后登记。
"""
import importlib


_BACKENDS = {
    "claude": ("bot_backend_claude", "ClaudeBackend"),
}


def available() -> list:
    """可用后端名清单（保持登记序）。"""
    return list(_BACKENDS.keys())


def get_backend(name: str):
    """取后端实例（惰性 import + 进程级缓存）。未知后端返回 None。"""
    if name not in _BACKENDS:
        return None
    mod_name, cls_name = _BACKENDS[name]
    mod = importlib.import_module(f"backend.{mod_name}")
    return getattr(mod, cls_name)()


def default_name() -> str:
    return "claude"
