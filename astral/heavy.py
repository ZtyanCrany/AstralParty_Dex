# -*- coding: utf-8 -*-
"""重扫描互斥：立绘 / 头像这类「用户正在等」的任务优先，小人索引遇到就让路。

为什么需要：立绘索引（8 线程）和小人索引（mmap 7520 个包 + UnityPy 深扫）
同时跑会把磁盘打满，界面上表现为「演出中心在扫表时，点立绘一直 0 个包」。
"""
from __future__ import annotations

import threading
import time

_lock = threading.Lock()
_state = {'user': 0, 'what': ''}


def user_begin(what: str = '') -> None:
    with _lock:
        _state['user'] += 1
        _state['what'] = what


def user_end() -> None:
    with _lock:
        _state['user'] = max(0, _state['user'] - 1)
        if _state['user'] == 0:
            _state['what'] = ''


def user_busy() -> bool:
    return _state['user'] > 0


def yield_slice(busy_sleep: float = 0.06) -> None:
    """有用户任务在跑时降速让路（但不完全停住）。

    之前是「一直等」，结果立绘扫 1.4 万个包的两三分钟里，小人索引完全不动，
    用户看到的就是「小人动作初始化没有在进行」。现在改成每个包多睡 60ms，
    进度照走、磁盘也还让得开。
    """
    if user_busy():
        time.sleep(busy_sleep)
