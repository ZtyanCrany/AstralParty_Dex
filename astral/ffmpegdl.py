# -*- coding: utf-8 -*-
"""按需下载 ffmpeg（仅 Windows x64），不把 138MB 的静态 exe 塞进安装包。

来源是 npmmirror 的 FFmpeg shared build；下载 55MB 的 tar.xz，只解出
``bin/ffmpeg.exe`` 和它需要的 DLL，放进 ``userdata/ffmpeg/bin``。
下载在后台线程进行，演出中心可以继续浏览；战斗演出准备接口会等待/重试。
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import urllib.request
from pathlib import Path

from . import paths

URL = ('https://registry.npmmirror.com/-/binary/ffmpeg-builds/v8.1.0/'
       'ffmpeg-8.1.0-win32-x64-gpl-shared.tar.xz')
SHA256 = 'c8d1ff91cbd7891e7746de811ae0b530209d7633c2d6c4a13d2dc7c110cdad3c'
ROOT = paths.DATA_DIR / 'ffmpeg'
BIN = ROOT / 'bin'
_EXE = BIN / 'ffmpeg.exe'
_PART = ROOT / 'ffmpeg.tar.xz.part'
_LOCK = threading.Lock()
_VALID = {'path': None, 'mtime': None}

_STATE = {
    'ready': False, 'downloading': False, 'done': 0, 'total': 0,
    'stage': '', 'error': '', 'path': '',
}


def _exists(p):
    try:
        return bool(p and Path(p).is_file())
    except OSError:
        return False


def _bundled():
    base = getattr(sys, '_MEIPASS', None)
    if base:
        p = Path(base) / 'assets' / 'bin' / 'ffmpeg.exe'
        if _exists(p):
            return p
    p = Path(__file__).resolve().parents[1] / 'assets' / 'bin' / 'ffmpeg.exe'
    return p if _exists(p) else None


def _run_ok(p):
    try:
        r = subprocess.run([str(p), '-version'], capture_output=True, text=True,
                           timeout=20,
                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        return r.returncode == 0
    except Exception:
        return False


def _valid(p):
    if not _exists(p):
        return False
    try:
        m = Path(p).stat().st_mtime_ns
    except OSError:
        return False
    if _VALID.get('path') == str(p) and _VALID.get('mtime') == m:
        return True
    ok = _run_ok(p)
    if ok:
        _VALID.update(path=str(p), mtime=m)
    return ok


def find():
    """已就绪的 ffmpeg 路径；没有返回 None。"""
    cands = []
    env = os.environ.get('APDEX_FFMPEG')
    if env:
        cands.append(Path(env))
    b = _bundled()
    if b:
        cands.append(b)
    cands.append(_EXE)
    for p in cands:
        if _valid(p):
            return p
    # PATH 里已有（开发机 / 用户自己安装）也直接复用
    w = shutil.which('ffmpeg')
    if w and _valid(w):
        return Path(w)
    return None


def status():
    p = find()
    with _LOCK:
        st = dict(_STATE)
    st['ready'] = bool(p)
    st['path'] = str(p or '')
    # 任务面板要 i/n；用 MB 计数，避免几千万的字节数字
    st['done_mb'] = round(st.get('done', 0) / 1048576, 1)
    st['total_mb'] = round(st.get('total', 0) / 1048576, 1)
    return st


def _set(**kw):
    with _LOCK:
        _STATE.update(kw)


def _extract(archive, dest):
    dest.mkdir(parents=True, exist_ok=True)
    needed = ('ffmpeg.exe', 'avcodec-', 'avformat-', 'avutil-',
              'swscale-', 'swresample-', 'avfilter-', 'avdevice-')
    count = 0
    with tarfile.open(archive, 'r:xz') as tf:
        for m in tf.getmembers():
            if not m.isfile():
                continue
            name = m.name.replace('\\', '/')
            parts = name.split('/')
            if len(parts) < 2 or parts[-2] != 'bin':
                continue
            base = parts[-1]
            if not (base == 'ffmpeg.exe' or base.endswith('.dll')):
                continue
            if not any(base.startswith(x) for x in needed) and not base.endswith('.dll'):
                continue
            # 只允许 bin 下的普通文件名，避免压缩包路径穿越
            if base in ('', '.', '..') or '/' in base or '\\' in base:
                continue
            out = dest / base
            src = tf.extractfile(m)
            if src is None:
                continue
            with src, out.open('wb') as dst:
                shutil.copyfileobj(src, dst)
            count += 1
    if not (dest / 'ffmpeg.exe').is_file() or count < 3:
        raise RuntimeError('ffmpeg 压缩包结构不正确')
    return count


def _download_worker():
    try:
        ROOT.mkdir(parents=True, exist_ok=True)
        _PART.unlink(missing_ok=True)
        _set(downloading=True, done=0, total=0, stage='download', error='')
        req = urllib.request.Request(URL, headers={
            'User-Agent': 'AstralParty-Dex/%s' % (os.environ.get('APDEX_VERSION') or 'beta'),
        })
        with urllib.request.urlopen(req, timeout=45) as r, _PART.open('wb') as f:
            total = int(r.headers.get('Content-Length') or 0)
            _set(total=total)
            while True:
                chunk = r.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                done = f.tell()
                _set(done=done)
        if _PART.stat().st_size < 1024 * 1024:
            raise RuntimeError('下载文件过小')
        _set(stage='verify')
        h = hashlib.sha256()
        with _PART.open('rb') as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b''):
                h.update(chunk)
        if h.hexdigest().lower() != SHA256:
            raise RuntimeError('ffmpeg 校验失败')
        _set(stage='extract')
        tmp = ROOT / 'bin.new'
        shutil.rmtree(tmp, ignore_errors=True)
        _extract(_PART, tmp)
        _set(stage='verify')
        if not _run_ok(tmp / 'ffmpeg.exe'):
            raise RuntimeError('ffmpeg 无法运行')
        old = ROOT / 'bin.old'
        shutil.rmtree(old, ignore_errors=True)
        if BIN.exists():
            BIN.replace(old)
        tmp.replace(BIN)
        shutil.rmtree(old, ignore_errors=True)
        _set(downloading=False, done=_STATE.get('total', 0), stage='done', error='')
    except Exception as e:
        _set(downloading=False, stage='error', error=str(e)[:200])
    finally:
        try:
            _PART.unlink()
        except OSError:
            pass


def start(force=False):
    """开始后台下载；立即返回，不阻塞调用线程。"""
    if not force and find():
        return status()
    with _LOCK:
        if _STATE.get('downloading'):
            return dict(_STATE)
        _STATE.update(downloading=True, done=0, total=0, stage='queued', error='')
    threading.Thread(target=_download_worker, daemon=True).start()
    return status()
