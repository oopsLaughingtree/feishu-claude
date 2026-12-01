#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""路径锚点（拆分自 bot.py）：BASE_DIR / STATE_DIR / LOGS_DIR 是全项目共享的
目录常量。独立成模块的原因：bot.py 拆分后各 bot_* 子模块顶部 `import bot`
（延迟访问共享态），而 bot 届时可能还没执行到路径定义——模块级要用
STATE_DIR 的子模块会拿不到。常量本身不可变，from import 复制绑定没有
打桩语义问题（没人会给路径常量打桩）。
"""
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
STATE_DIR = BASE_DIR / "data"
LOGS_DIR = BASE_DIR / "logs"
STATE_DIR.mkdir(exist_ok=True)
LOGS_DIR.mkdir(exist_ok=True)
