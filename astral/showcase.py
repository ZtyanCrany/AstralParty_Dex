# -*- coding: utf-8 -*-
"""演出中心：皮肤演出素材的发现、索引与本地播放服务。

素材来源（按优先级；**不写死任何绝对路径**）：
  1. `userdata/showcase.json` 里用户选过的目录（界面「选择素材目录」写入）
  2. `userdata/showcase/`
  3. exe 同级的 `showcase/`
  4. exe 同级的 `导出/`（开发/自用布局，打包后通常不存在）

目录内约定（两种命名都认，按顺序探测）：
  `全角色小人动画/<角色>/<皮肤名>-<角色>/GIF/*.gif`   或   `animations/<角色>/<皮肤名>/GIF/*.gif`
  （战斗演出现在由 astral/fight.py 从本机游戏资源包提取，不再读取导出目录）

播放：素材动辄几 MB，不走 base64 塞进 JSON；起一个只监听 127.0.0.1 的
临时 HTTP 服务，路径带随机 token，只允许读到素材根目录内的文件。
"""
from __future__ import annotations

import json
import mimetypes
import re
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, quote, parse_qs

from . import paths

CONF = paths.DATA_DIR / 'showcase.json'

_ANIM_DIRS = ('全角色小人动画', 'animations')

_srv = None
_base = ''
_token = secrets.token_hex(8)
_lock = threading.Lock()


# ── 目录解析 ────────────────────────────────────────────────
def _conf_root():
    try:
        d = json.loads(CONF.read_text(encoding='utf-8'))
        p = Path(str(d.get('root') or '')).expanduser()
        if p.is_dir():
            return p
    except Exception:
        pass
    return None


def root():
    """返回当前可用的素材根目录，找不到返回 None。"""
    p = _conf_root()
    if p:
        return p
    for cand in (paths.DATA_DIR / 'showcase', paths.EXE_DIR / 'showcase', paths.EXE_DIR / '导出'):
        if cand.is_dir():
            return cand
    return None


def candidates():
    return [str(paths.DATA_DIR / 'showcase'), str(paths.EXE_DIR / 'showcase'), str(paths.EXE_DIR / '导出')]


def set_root(folder):
    """记住用户选的目录；传空串 = 清除。"""
    folder = (folder or '').strip()
    CONF.parent.mkdir(parents=True, exist_ok=True)
    if not folder:
        try:
            CONF.unlink()
        except Exception:
            pass
        return None
    p = Path(folder).expanduser()
    if not p.is_dir():
        raise ValueError('目录不存在')
    CONF.write_text(json.dumps({'root': str(p)}, ensure_ascii=False, indent=2), encoding='utf-8')
    return p


def anim_root(r=None):
    r = r or root()
    if not r:
        return None
    for name in _ANIM_DIRS:
        p = r / name
        if p.is_dir():
            return p
    return None


# ── 索引 ────────────────────────────────────────────────────
def _rel(p, r):
    try:
        return p.relative_to(r).as_posix()
    except ValueError:
        return None


def skin_index():
    """{角色名: {皮肤名: {'dir': 相对路径, 'gifs': n}}}"""
    r, ar = root(), anim_root()
    out = {}
    if not r or not ar:
        return out
    for hero_dir in sorted(ar.iterdir(), key=lambda x: x.name):
        if not hero_dir.is_dir():
            continue
        for sk_dir in sorted(hero_dir.iterdir(), key=lambda x: x.name):
            if not sk_dir.is_dir() or not (sk_dir / 'GIF').is_dir():
                continue
            gifs = sorted((sk_dir / 'GIF').glob('*.gif'))
            if not gifs:
                continue
            name = sk_dir.name
            suffix = '-' + hero_dir.name
            if name.endswith(suffix):
                name = name[:-len(suffix)]
            out.setdefault(hero_dir.name, {})[name] = {
                'dir': _rel(sk_dir, r),
                'gifs': len(gifs),
            }
    return out


def gif_hash(p) -> str:
    import hashlib
    h = hashlib.md5()
    with open(p, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


_SHARED_CACHE = {}


def shared_effects() -> set:
    """跨角色字节完全相同的特效 GIF 的 md5 集合（只扫 effect 类，几十个文件）。

    这类文件是资源包里的通用场景特效，被导出脚本复制进了多个皮肤目录；
    同一份文件出现在两个不同角色下，就不可能是某个角色专属的小人动作。
    """
    ar = anim_root()
    key = str(ar) if ar else ''
    if _SHARED_CACHE.get('key') == key:
        return _SHARED_CACHE.get('set') or set()
    groups = {}
    if ar:
        for g in ar.glob('*/*/GIF/*.gif'):
            if 'effect' not in g.stem.lower():
                continue
            try:
                h = gif_hash(g)
            except OSError:
                continue
            groups.setdefault(h, set()).add(g.parents[2].name)
    out = {h for h, heroes in groups.items() if len(heroes) > 1}
    _SHARED_CACHE.update(key=key, set=out)
    return out


def summary():
    idx = skin_index()
    return {
        'root': str(root()) if root() else '',
        'skins': sum(len(v) for v in idx.values()),
        'heroes': len(idx),
        'candidates': candidates(),
    }


# ── 本地播放服务 ────────────────────────────────────────────
class _Handler(BaseHTTPRequestHandler):
    server_version = 'AstralShowcase/1.0'

    def log_message(self, *a):  # 静音
        pass

    def _send(self, code, body=b'', ctype='text/plain; charset=utf-8', extra=None):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'public, max-age=3600')
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def do_GET(self):
        path = unquote(self.path.split('?', 1)[0]).lstrip('/')
        token, _, rel = path.partition('/')
        if token != _token or not rel:
            return self._send(403, b'forbidden')
        # 实时提取的小人 GIF：按路径现生成（首次慢、之后走缓存）
        if rel.startswith('__chibi__/'):
            from . import chibi
            import re as _re
            m = _re.match(r'^__chibi__/(\d+)_([0-9A-Za-z]*)/(.+)\.gif$', rel)
            if not m:
                return self._send(404, b'bad chibi path')
            hid, variant, anim = int(m.group(1)), m.group(2), m.group(3)
            q = parse_qs(self.path.partition('?')[2])
            force = str((q.get('force') or ['0'])[0]).lower() in ('1', 'true', 'yes')
            out = chibi.ensure_gif(hid, variant, anim, force=force)
            target = out
            if not target or not target.is_file():
                return self._send(404, b'not extracted')
            return self._send(200, target.read_bytes(), 'image/gif')

        if rel.startswith('__fight__/'):
            from . import fight
            m = re.match(r'^__fight__/(.+)\.mp4$', rel)
            if not m:
                return self._send(404, b'bad fight path')
            q = parse_qs(self.path.partition('?')[2])
            force = str((q.get('force') or ['0'])[0]).lower() in ('1', 'true', 'yes')
            out = fight.ensure_mp4(m.group(1), force=force)
            if not out or not out.is_file():
                return self._send(404, b'not extracted')
            size = out.stat().st_size
            rng = self.headers.get('Range')
            if rng and rng.startswith('bytes=') and ',' in rng:
                rng = None  # 多段 Range 直接整段返回，Chromium 媒体请求通常只用单段
            if rng and rng.startswith('bytes='):
                try:
                    s, _, e = rng[6:].partition('-')
                    start = int(s) if s else 0
                    end = int(e) if e else size - 1
                    end = min(end, size - 1)
                    if start > end:
                        raise ValueError
                except ValueError:
                    return self._send(416, b'bad range',
                                      extra={'Content-Range': 'bytes */%d' % size})
                with out.open('rb') as fh:
                    fh.seek(start)
                    data = fh.read(end - start + 1)
                return self._send(206, data, 'video/mp4', {
                    'Content-Range': 'bytes %d-%d/%d' % (start, end, size),
                    'Accept-Ranges': 'bytes',
                    'Cache-Control': 'no-store',
                })
            return self._send(200, out.read_bytes(), 'video/mp4',
                              {'Accept-Ranges': 'bytes', 'Cache-Control': 'no-store'})

        r = root()
        if not r:
            return self._send(404, b'no root')
        target = (r / rel).resolve()
        try:
            target.relative_to(r.resolve())
        except ValueError:
            return self._send(403, b'out of root')
        if not target.is_file():
            return self._send(404, b'not found')
        ctype = mimetypes.guess_type(target.name)[0] or 'application/octet-stream'
        size = target.stat().st_size
        rng = self.headers.get('Range')
        if rng and rng.startswith('bytes='):
            try:
                s, _, e = rng[6:].partition('-')
                start = int(s) if s else 0
                end = int(e) if e else size - 1
                end = min(end, size - 1)
                if start > end:
                    raise ValueError
            except ValueError:
                return self._send(416, b'bad range', extra={'Content-Range': 'bytes */%d' % size})
            data = target.read_bytes()[start:end + 1]
            return self._send(206, data, ctype, {
                'Content-Range': 'bytes %d-%d/%d' % (start, end, size),
                'Accept-Ranges': 'bytes',
            })
        return self._send(200, target.read_bytes(), ctype, {'Accept-Ranges': 'bytes'})


def base_url():
    """确保服务已启动，返回 http://127.0.0.1:port/<token>/"""
    global _srv, _base
    with _lock:
        if _srv is None:
            srv = ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
            srv.daemon_threads = True
            t = threading.Thread(target=srv.serve_forever, name='showcase-http', daemon=True)
            t.start()
            _srv = srv
            _base = 'http://127.0.0.1:%d/%s/' % (srv.server_address[1], _token)
        return _base


def chibi_url(hid, variant, anim):
    """实时提取的 GIF 地址（token 服务 + __chibi__ 前缀）。"""
    return base_url() + quote('__chibi__/%s_%s/%s.gif' % (int(hid), variant or '', anim))


def url(rel):
    if not rel:
        return ''
    return base_url() + quote(rel)
