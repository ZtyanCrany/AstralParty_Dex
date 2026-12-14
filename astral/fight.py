# -*- coding: utf-8 -*-
"""从本机游戏资源提取战斗演出（CriWare USM）。

资源包里每个 VFight 是一个 MonoBehaviour，`references.RefIds[*].data.data`
里就是完整 USM 字节。这里把对象名建成索引，再用 ffmpeg 转成 MP4 缓存；
不依赖开发机的 `导出/战斗演出` 目录，也不写死游戏安装路径。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path

from . import gameart, paths

CACHE = paths.DATA_DIR / 'fight5'
INDEX = paths.DATA_DIR / 'fight_index.json'
INDEX_VERSION = 6
_NAME_RE = re.compile(
    r'(?i)^vfight(?P<bg>bg)?_(?:'
    r'(?P<hid>\d{3,4})(?:_(?P<suffix>[0-9a-z_]+))?'
    r'|(?P<chid>\d{3})(?P<csuffix>\d{2})'
    r')$'
)

_lock = threading.Lock()
_state = None
_building = False
_thread = None
_skins_cache = None
_progress = {'done': 0, 'total': 0}


def _load_state():
    global _state
    if _state is not None:
        return _state
    try:
        d = json.loads(INDEX.read_text(encoding='utf-8'))
        if isinstance(d, dict) and isinstance(d.get('names'), dict):
            _state = d
        else:
            _state = {'v': 1, 'files': {}, 'names': {}}
    except Exception:
        _state = {'v': 1, 'files': {}, 'names': {}}
    return _state


def _save_state(st):
    try:
        INDEX.parent.mkdir(parents=True, exist_ok=True)
        INDEX.write_text(json.dumps(st, ensure_ascii=False), encoding='utf-8')
    except OSError:
        pass


def _catalog_sig():
    try:
        cats = sorted((gameart.find_cache() or Path('.')).glob('catalog_*.json'))
        if not cats:
            return []
        p = cats[-1]
        s = p.stat()
        return [p.name, int(s.st_mtime_ns), int(s.st_size)]
    except Exception:
        return []


def _install_sig():
    try:
        return list(gameart.install_sig())
    except Exception:
        return []


def _catalog_paths():
    """catalog 已经能给出 VFight 名称和包名；只按这些包名定位文件，不枚举全库。"""
    cat = gameart.catalog_resolve(prefixes=('VFight', 'Vfight'))
    installs = gameart.all_installs()
    caches = gameart.install_caches(installs)
    found_paths = {}
    missing = set()
    for name, bundle in cat.items():
        if not _NAME_RE.match(str(name or '')):
            continue
        bundle = str(bundle or '')
        p = None
        for d in installs:
            q = Path(d) / bundle
            if q.is_file():
                p = str(q)
                break
        if not p:
            stem = bundle[:-7] if bundle.endswith('.bundle') else bundle
            for root in caches:
                for q in (Path(root) / bundle, Path(root) / stem / stem / '__data',
                          Path(root) / stem / '__data'):
                    if q.is_file():
                        p = str(q)
                        break
                if p:
                    break
        if p:
            found_paths[name] = p
        else:
            missing.add(bundle)
    # 少数热更包只在 LocalLow 缓存里；只有缺失时才读一次路径表，不做内容扫描。
    if missing:
        try:
            by_name = gameart._bundle_path_map()
        except Exception:
            by_name = {}
        for name, bundle in cat.items():
            if (name not in found_paths and _NAME_RE.match(str(name or '')) and
                    by_name.get(str(bundle))):
                found_paths[name] = by_name[str(bundle)]
    return found_paths, len(cat)


def build_index(progress=None):
    """用 Addressables catalog 建「VFight 名称 → 包路径」索引。

    其它美术资源已经走 `gameart.catalog_resolve()`；这里沿用同一份 catalog，
    只拿 VFight 的五十来个键和它们指向的包，不再把九千个包逐个 mmap。
    catalog 完全不可用时保留旧索引里仍然存在的条目，不会退化成全量扫描。
    """
    global _state
    st = _load_state()
    try:
        found, total = _catalog_paths()
    except Exception:
        found, total = {}, 0
    _progress['total'] = total
    _progress['done'] = 0
    names = {}
    for i, (name, path) in enumerate(found.items()):
        names[name] = path
        _progress['done'] = i + 1
        if progress:
            try:
                progress(i + 1, total)
            except Exception:
                pass
    # catalog 暂时没覆盖到的旧条目（例如热更里保留的旧资源）继续保留。
    for name, path in (st.get('names') or {}).items():
        if name not in names and _NAME_RE.match(name) and Path(path).exists():
            names[name] = path
    st['v'] = INDEX_VERSION
    st['catalog'] = gameart._current_catalog()
    st['catalog_sig'] = _catalog_sig()
    st['install_sig'] = _install_sig()
    st['files'] = {}
    st['names'] = names
    _save_state(st)
    _state = st
    return st


def start_index():
    """后台建索引；catalog 和缓存都没变时直接复用。"""
    global _building, _thread, _state
    if _building:
        return
    st = _load_state()
    cat = gameart._current_catalog()
    cat_sig = _catalog_sig()
    install_sig = _install_sig()
    if (st.get('v') == INDEX_VERSION and st.get('names') and
            (not cat or st.get('catalog') == cat) and
            st.get('catalog_sig') == cat_sig and
            st.get('install_sig') == install_sig):
        _state = st
        _progress['total'] = len(st.get('names') or {})
        _progress['done'] = _progress['total']
        return
    _state = None
    _building = True

    def run():
        global _building
        try:
            build_index()
        except Exception:
            pass
        finally:
            _building = False

    _thread = threading.Thread(target=run, name='fight-index', daemon=True)
    _thread.start()


def status():
    st = _state or {}
    return {'building': _building, 'names': len(st.get('names') or {}),
            'ready': bool(_state is not None),
            'done': _progress.get('done', 0), 'total': _progress.get('total', 0)}


def _skins():
    global _skins_cache
    if _skins_cache is not None:
        return _skins_cache
    out = {}
    # 运行时表优先，内置表只补缺：新角色（307/308）和新皮肤只会在运行时表里。
    for p in (paths.asset('assets', 'data', 'skins_live.json'),
              paths.data_file('skins_live.json')):
        try:
            d = json.loads(Path(p).read_text(encoding='utf-8'))
        except Exception:
            continue
        for hid, rec in (d.get('chars') or {}).items():
            try:
                hid = int(hid)
            except Exception:
                continue
            cur = out.setdefault(hid, {'name': rec.get('name') or '', 'slots': {}})
            cur['name'] = rec.get('name') or cur['name']
            cur['slots'].update({str(k): v for k, v in (rec.get('slots') or {}).items()})
    _skins_cache = out
    return out


def _variant(slot):
    slot = int(slot)
    if slot <= 1:
        return ''
    if slot == 2:
        return 'Max'
    return '%02d' % (slot - 2)


def owner(name):
    """VFight 资源名 → (角色名, 皮肤名)，无法归属返回 None。"""
    m = _NAME_RE.match(str(name or ''))
    if not m:
        return None
    hid = int(m.group('hid') or m.group('chid'))
    rec = _skins().get(hid)
    if not rec:
        return None
    suffix = (m.group('suffix') or m.group('csuffix') or '').lower()
    if hid == 301 and not suffix:
        variant = ''
    elif not suffix:
        return None
    # 301/302/305/307/308 的演示资源经常带动作后缀；这些都归初始皮肤。
    elif hid in (301, 302, 305, 307, 308) and (suffix.startswith('00') or
                                               suffix.startswith(('01', 'atk', 'cheer', 'idle', 'move', 'fanfare'))):
        variant = ''
    elif suffix == 'max':
        variant = 'Max'
    elif suffix == 'speedline':
        variant = '01'  # 茉莉节日盛装
    else:
        first = suffix.split('_', 1)[0]
        if not first.isdigit():
            return None
        variant = _variant(int(first) + 2)
    for slot, skin in (rec.get('slots') or {}).items():
        if _variant(slot) == variant:
            return rec.get('name') or '', skin
    # 只有初始皮肤的联动角色，资源后缀可能是 01；退回初始。
    if hid in (301, 302, 305):
        skin = (rec.get('slots') or {}).get('1')
        if skin:
            return rec.get('name') or '', skin
    return None


def items_for(hero, skin):
    """某角色/皮肤在本机资源里的战斗演出名称列表。"""
    st = _load_state()
    names = []
    for name in st.get('names') or {}:
        if owner(name) == (str(hero), str(skin)):
            names.append(name)
    names.sort(key=lambda x: x.lower())
    return names


def _extract_usm(name):
    st = _load_state()
    path = st.get('names', {}).get(name)
    if not path:
        return None
    try:
        import UnityPy
        env = UnityPy.load(str(path))
        for o in env.objects:
            if o.type.name != 'MonoBehaviour':
                continue
            try:
                tt = o.read_typetree()
            except Exception:
                continue
            if str(tt.get('m_Name') or '').lower() != str(name).lower():
                continue
            refs = (tt.get('references') or {}).get('RefIds') or []
            for ref in refs:
                data = (ref.get('data') or {}).get('data')
                if data and bytes(data[:4]) == b'CRID':
                    return bytes(data)
    except Exception:
        return None
    return None


_MP4_LOCKS = {}
_MP4_LOCKS_GUARD = threading.Lock()


def _mp4_lock(name):
    with _MP4_LOCKS_GUARD:
        return _MP4_LOCKS.setdefault(str(name), threading.Lock())


def _ffmpeg():
    """优先用按需下载/包内自带的 ffmpeg，其次用环境变量/PATH。"""
    try:
        from . import ffmpegdl
        p = ffmpegdl.find()
        if p:
            return str(p)
    except Exception:
        pass
    cands = []
    base = getattr(sys, '_MEIPASS', None)
    if base:
        cands.append(Path(base) / 'assets' / 'bin' / 'ffmpeg.exe')
    cands.append(Path(__file__).resolve().parents[1] / 'assets' / 'bin' / 'ffmpeg.exe')
    env = os.environ.get('APDEX_FFMPEG')
    if env:
        cands.insert(0, Path(env))
    for p in cands:
        try:
            if p.is_file():
                return str(p)
        except OSError:
            pass
    return shutil.which('ffmpeg') or 'ffmpeg'


def _mp4_ok(path, src):
    """缓存文件必须是完整的 faststart MP4，不能只按 mtime 复用半截文件。"""
    try:
        if not path.is_file() or path.stat().st_mtime < Path(src).stat().st_mtime:
            return False
        if path.stat().st_size < 1024:
            return False
        with path.open('rb') as fh:
            head = fh.read(12)
        return len(head) == 12 and head[4:8] == b'ftyp'
    except OSError:
        return False


def ensure_mp4(name, force=False):
    """把某个 VFight 转成 MP4；同一资源只允许一个线程转，避免并发写坏缓存。"""
    with _mp4_lock(name):
        return _ensure_mp4(name, force)


def _ensure_mp4(name, force=False):
    st = _load_state()
    src = st.get('names', {}).get(name)
    if not src:
        return None
    safe = re.sub(r'[^0-9A-Za-z_.-]+', '_', str(name)) or 'fight'
    out = CACHE / (safe + '.mp4')
    if not force and _mp4_ok(out, src):
        return out
    data = _extract_usm(name)
    if not data:
        return None
    CACHE.mkdir(parents=True, exist_ok=True)
    usm = CACHE / (safe + '.usm')
    tmp = CACHE / (safe + '.tmp.mp4')
    try:
        usm.write_bytes(data)
        cmd = [_ffmpeg(), '-y', '-v', 'error', '-i', str(usm),
               '-vf', 'scale=1280:-2', '-c:v', 'libx264', '-preset', 'veryfast',
               '-crf', '20', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '128k',
               '-movflags', '+faststart', str(tmp)]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=180,
                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if r.returncode != 0 or not tmp.is_file():
            return None
        tmp.replace(out)
        return out
    except Exception:
        return None
    finally:
        for extra in (usm, tmp):
            try:
                extra.unlink()
            except OSError:
                pass


def url(name):
    from . import showcase
    from urllib.parse import quote
    return showcase.base_url() + quote('__fight__/%s.mp4' % name)
