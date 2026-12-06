# -*- coding: utf-8 -*-
"""backend 包：agent 后端归一化接口与注册表（12-06 多后端并存）。

一期（本分支）只接 Claude——把现有 Claude 协议翻译搬进 AgentBackend 实现，
bot 主流程改走接口，行为零变化（全量单测保证）。二期接 DeepSeek Harness
（按其接入形态实现子类后在本包 registry 登记）。
"""
from backend.base import AgentBackend, Event
from backend.registry import available, get_backend, default_name

__all__ = ["AgentBackend", "Event", "available", "get_backend", "default_name"]
