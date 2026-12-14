# -*- coding: utf-8 -*-
"""运行时从「本机游戏资源包」提取美术：角色头像 + 角色立绘头像。

════════ 为什么是运行时提取，而不是打包进 exe ════════
① 游戏出新角色 / 新皮肤后，打包进去的图会立刻过时 → 运行时扫描本机资源包，始终与游戏版本一致；
② 游戏美术资源的版权属官方 → 发行包本身不分发这些图，分发更合规。
（本工具的运行前提是本机已安装游戏。）

════════ 存哪 / 怎么做到「第二次启动瞬间完成」 ════════
· 提取结果 → userdata/assets/{avatars,photos}/<tag>.png
· 扫描进度 → userdata/assets/_scan.json 里的「已扫到哪个 mtime」水位线。
  资源包不会原地改内容（更新=新文件），所以 mtime ≤ 水位线的包一律跳过；
  扫描按 mtime **升序**推进并随时落盘 → 被中断也能续扫，不重复扫描。
  首次全量约 1 分钟；此后每次启动几乎 0 秒；游戏更新后只扫新增的包。

════════ 资源位置 ════════
    热更新缓存  %USERPROFILE%\\AppData\\LocalLow\\feimo\\AstralParty_{CN,INT}\\
                com.unity.addressables\\AssetBundles\\<哈希>\\<哈希>\\__data
    安装基础包  <Steam 库>\\steamapps\\common\\Astral Party\\<分支>\\AstralParty_{CN,INT}_Data\\
                StreamingAssets\\aa\\StandaloneWindows64\\*.bundle

找不到游戏 / 提不出图 → 一律不报错、静默跳过，界面用占位头像兜底（见 ui/app.html 的 phAv）。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path

from . import paths
from .paths import data_file

PREFIX_AV = 'UT_Platform_'                  # 角色头像（注意同前缀还有地图图标：Start/Shop/...）
PREFIX_PH = 'UT_Hero_ProfilePhoto_'         # 角色立绘头像（含皮肤）
STATE_NAME = '_scan.json'
AV_SIZE = 260                               # 角色头像原图边长（读的时候再裁内容边界）
PH_SIZE = 160                               # 立绘头像：提取时即裁成方形 160


# ══════════════════ 路径 ══════════════════

def avatars_dir() -> Path:
    return paths.DATA_DIR / 'assets' / 'avatars'


def photos_dir() -> Path:
    return paths.DATA_DIR / 'assets' / 'photos'


def _state_path() -> Path:
    return paths.DATA_DIR / 'assets' / STATE_NAME


def _load_state() -> dict:
    try:
        d = json.loads(_state_path().read_text(encoding='utf-8'))
        if isinstance(d, dict):
            d.setdefault('watermark', 0.0)
            d.setdefault('extracted', {})
            d.setdefault('scanned_at', 0)
            d.setdefault('catalog', '')
            return d
    except Exception:
        pass
    return {'watermark': 0.0, 'extracted': {}, 'scanned_at': 0, 'catalog': ''}


def _save_state(st: dict) -> None:
    p = _state_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(st, ensure_ascii=False), encoding='utf-8')
    except Exception:
        pass


# ══════════════════ 定位游戏 ══════════════════

def _region_pref() -> str:
    """当前登录区服（'intl' / 'cn'）。只读 main 写下的那份记录，不反向 import。"""
    try:
        p = paths.DATA_DIR / 'last_region.json'
        return (json.loads(p.read_text(encoding='utf-8')) or {}).get('region') or 'cn'
    except Exception:
        return 'cn'


def find_cache(prefer: str = ''):
    """游戏热更新缓存目录（catalog_*.json 与 AssetBundles 所在处）。找不到返回 None。

    三个产品名各有一份缓存，内容并不相同，所以优先取 prefer 指定的，
    默认取当前登录区服；指定的没有就按 国服 → 国际服 → 渠道 依次退回
    —— 机器上只装了其中一版时同样可用。

        AstralParty_CN   Steam 国服
        AstralParty_INT  Steam 国际服
        吉星派对          B站 / TapTap 等国内渠道客户端（产物名是中文）

    最后还有一层兜底：`feimo/*/com.unity.addressables` 里挑一个带 catalog 的，
    这样以后新增渠道不改代码也能认到。
    """
    bases = []
    up = os.environ.get('USERPROFILE')
    if up:
        bases.append(Path(up) / 'AppData/LocalLow')
    la = os.environ.get('LOCALAPPDATA')
    if la:
        bases.append(Path(la).parent / 'LocalLow')
    got = {}
    seen = set()
    for who, name in (('cn', 'AstralParty_CN'), ('intl', 'AstralParty_INT'), ('chan', '吉星派对')):
        for b in bases:
            c = b / 'feimo' / name / 'com.unity.addressables'
            try:
                if (c / 'AssetBundles').is_dir() or next(c.glob('catalog_*.json'), None):
                    got[who] = c
                    try:
                        seen.add(os.path.normcase(os.path.abspath(str(c))))
                    except Exception:
                        pass
                    break
            except Exception:
                continue
    # 兜底：任意产品名（新渠道 / 改名）
    for b in bases:
        try:
            for c in (b / 'feimo').glob('*/com.unity.addressables'):
                k = os.path.normcase(os.path.abspath(str(c)))
                if k in seen:
                    continue
                if (c / 'AssetBundles').is_dir() or next(c.glob('catalog_*.json'), None):
                    got.setdefault('other', c)
                    seen.add(k)
                    break
        except Exception:
            continue
    want = prefer or _region_pref()
    order = (want, 'cn', 'intl', 'chan', 'other')
    for k in order:
        if got.get(k):
            return got[k]
    return None


# ══════════════════ 皮肤立绘变体（用于判定「有没有羁绊皮肤」）══════════════════
#
# catalog 里的资源名本身带着皮肤结构：
#     UT_Hero_ProfilePhoto_<角色ID>              初始立绘
#     UT_Hero_ProfilePhoto_<角色ID>_Max          羁绊（满羁绊）立绘
#     UT_Hero_ProfilePhoto_<角色ID>_01 / _02 …   第 1/2… 套名皮
# 35 个角色里，没有 _Max 立绘的恰是六个联动角色，因此以本机立绘为准比人工维护名单可靠。
# 读不到 catalog（没装游戏 / 没启动过）就返回空，由调用方兜底，绝不报错。

_VARIANT_CACHE = {}                     # (catalog 路径, mtime) → 结果


def skin_variants(cache=None):
    """{角色ID: {'base': bool, 'max': bool, 'named': ['01', ...]}}；取不到返回 {}。"""
    cache = cache or find_cache()
    if not cache:
        return {}
    try:
        cats = sorted(cache.glob('catalog_*.json'))
    except Exception:
        return {}
    if not cats:
        return {}
    cat = cats[-1]
    try:
        key = (str(cat), cat.stat().st_mtime)
    except OSError:
        return {}
    hit = _VARIANT_CACHE.get(key)
    if hit is not None:
        return hit

    out = {}
    try:
        data = json.loads(cat.read_text(encoding='utf-8-sig'))
        raw = base64.b64decode(data['m_KeyDataString'])
    except Exception:
        _VARIANT_CACHE[key] = {}
        return {}
    pat = re.compile(r'UT_Hero_ProfilePhoto_(\d{3})(?:_(.+))?')
    for run in re.findall(rb'[\x20-\x7e]{6,}', raw):
        for m in pat.finditer(run.decode('ascii', 'ignore')):
            e = out.setdefault(int(m.group(1)), {'base': False, 'max': False, 'named': []})
            suf = m.group(2)
            if suf is None:
                e['base'] = True
            elif suf == 'Max':
                e['max'] = True
            elif re.fullmatch(r'\d{2}', suf) and suf not in e['named']:
                e['named'].append(suf)
    for e in out.values():
        e['named'].sort()
    _VARIANT_CACHE[key] = out
    return out


def bondless_ids(cache=None):
    """没有羁绊立绘的角色编号（= 联动角色）。取不到本机游戏资源时返回空集合。"""
    try:
        # 只认 101 起的正式角色编号（资源里的 100 是一张 UI 立绘，不是角色）
        return {hid for hid, e in skin_variants(cache).items() if not e['max'] and hid >= 101}
    except Exception:
        return set()


def _steam_roots():
    """Steam 库根目录：注册表里的 SteamPath + libraryfolders.vdf 里登记的库。"""
    roots = []
    try:
        import winreg
        for hive, key in ((winreg.HKEY_CURRENT_USER, r'Software\Valve\Steam'),
                          (winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\WOW6432Node\Valve\Steam')):
            try:
                with winreg.OpenKey(hive, key) as k:
                    for name in ('SteamPath', 'InstallPath'):
                        try:
                            roots.append(Path(winreg.QueryValueEx(k, name)[0]))
                        except OSError:
                            pass
            except OSError:
                pass
    except Exception:
        pass
    # 旧的固定盘符兜底改成环境变量 + 动态盘符探测，避免把开发机路径带给别人。
    for env_name in ('ProgramFiles(x86)', 'ProgramFiles'):
        base = os.environ.get(env_name)
        if base:
            roots.append(Path(base) / 'Steam')
    try:
        for drive in os.listdrives():
            roots.append(Path(drive) / 'Steam')
    except Exception:
        pass
    # libraryfolders.vdf 里还有别的库（装在别的盘）
    extra = []
    for r in list(roots):
        vdf = r / 'steamapps' / 'libraryfolders.vdf'
        try:
            if vdf.is_file():
                for m in re.finditer(r'"path"\s+"([^"]+)"',
                                     vdf.read_text(encoding='utf-8', errors='ignore')):
                    extra.append(Path(m.group(1).replace('\\\\', '/')))
        except Exception:
            pass
    for r in extra:
        if r not in roots:
            roots.append(r)
    return roots


_LOG_RE = re.compile(r'Loading player data from (.+?)/data\.unity3d')


def _installs_from_logs():
    """从各客户端的 Player.log 反查真实安装目录。

    Unity 启动必写一行：
        Loading player data from <安装目录>/吉星派对_Data/data.unity3d
    取这一行的父目录（= `<安装>/<产物名>_Data`），再拼 StreamingAssets/aa/StandaloneWindows64。
    好处：不管装在哪个盘、是不是 Steam 库、渠道客户端叫什么名字，只要启动过一次就能认到。
    """
    out = []
    bases = []
    up = os.environ.get('USERPROFILE')
    if up:
        bases.append(Path(up) / 'AppData/LocalLow')
    la = os.environ.get('LOCALAPPDATA')
    if la:
        bases.append(Path(la).parent / 'LocalLow')
    prods, seen_prod = [], set()
    for b in bases:                      # 两个 LocalLow 基路径可能指向同一处 → 去重
        try:
            for x in (b / 'feimo').iterdir():
                k = os.path.normcase(os.path.abspath(str(x)))
                if x.is_dir() and k not in seen_prod:
                    seen_prod.add(k)
                    prods.append(x)
        except Exception:
            continue
    seen_dir = set()
    for d in prods:
        got = None
        for name in ('Player.log', 'Player-prev.log'):
            log = d / name
            try:
                if not log.is_file():
                    continue
                txt = log.read_text(encoding='utf-8', errors='ignore')
            except Exception:
                continue
            for m in _LOG_RE.finditer(txt):
                aa = Path(m.group(1)) / 'StreamingAssets' / 'aa' / 'StandaloneWindows64'
                if aa.is_dir():
                    got = aa
                    break
            if got:
                break
        if got:
            k = os.path.normcase(os.path.abspath(str(got)))
            if k not in seen_dir:
                seen_dir.add(k)
                out.append(got)
    return out


def find_installs(hint=None):
    r"""安装目录里的基础资源包目录（StandaloneWindows64）。找不到返回 []。

    三条来源，合起来去重：
      ① Steam 库：`<库>/steamapps/common/Astral Party/*/*_Data/StreamingAssets/aa/StandaloneWindows64`
         （注册表 SteamPath + libraryfolders.vdf 里登记的库）
      ② 各客户端 Player.log 反查（**B站 / TapTap 这类渠道客户端只能靠这条**，
         它们装在 `.../bilibili Game/AstralParty/AstralParty Game/吉星派对_Data/...` 这种非 Steam 路径）
      ③ 手写兜底 `userdata/assets/_gamepath.txt`：第一行写 Steam 库根目录，
         或**直接写含 *.bundle 的那层目录**（绿色版 / 装在奇怪位置的人用）

    两点注意：
      · 同一目录会以不同大小写出现（注册表与 libraryfolders 给出的大小写可能不一致）
        → 不按大小写归一会把同一个库扫描两遍，耗时翻倍；
      · 机器上可能同时装着国服 / 国际服 / 渠道版 → 优先取当前登录区服那份，
        没有就退回全部，保证「只装了一个版本」的机器也能扫到。
    """
    if not hint:
        hp = paths.DATA_DIR / 'assets' / '_gamepath.txt'
        if hp.is_file():
            try:
                hint = hp.read_text(encoding='utf-8').strip().splitlines()[0].strip()
            except Exception:
                hint = None
    if hint:
        hp = Path(hint)
        if hp.is_dir() and next(hp.glob('*.bundle'), None) is not None:
            return [hp]                                       # 直接给的是资源包目录
    roots = [Path(hint)] if hint else []
    roots += _steam_roots()
    all_dirs, seen = [], set()

    def _add(d):
        try:
            key = os.path.normcase(os.path.abspath(str(d)))
        except Exception:
            return
        if d.is_dir() and key not in seen:
            seen.add(key)
            all_dirs.append(d)

    for r in roots:
        try:
            for aa in r.glob('steamapps/common/Astral Party/*/*_Data/StreamingAssets/aa/StandaloneWindows64'):
                _add(aa)
        except Exception:
            continue
    for aa in _installs_from_logs():
        _add(aa)
    want = 'AstralParty_INT_Data' if _region_pref() == 'intl' else 'AstralParty_CN_Data'
    mine = [d for d in all_dirs if d.parents[2].name.endswith(want)]
    return mine or all_dirs


def all_installs():
    """**所有**客户端的资源包目录（去重；当前区服那份排最前）。

    与 find_installs() 的区别：后者按当前区服选择一份，本函数返回全部。
    立绘索引必须覆盖全部客户端：不同客户端的包文件名是不同哈希（Steam 索引中约
    四成的包名在渠道客户端里不存在），只建一份会导致换客户端后取不到图。
    """
    dirs, seen = [], set()

    def add(d):
        try:
            k = os.path.normcase(os.path.abspath(str(d)))
        except Exception:
            return
        if d.is_dir() and k not in seen:
            seen.add(k)
            dirs.append(d)

    for d in find_installs():                     # 当前区服优先
        add(d)
    for d in _installs_from_logs():               # 渠道 / 非注册表 Steam 库
        add(d)
    for r in _steam_roots():
        try:
            for aa in r.glob('steamapps/common/Astral Party/*/*_Data/StreamingAssets/aa/StandaloneWindows64'):
                add(aa)
        except Exception:
            continue
    return dirs

def install_caches(installs=None):
    r"""安装目录内的 Addressables 缓存（与 StreamingAssets 并列的 com.unity.addressables）。

    真实布局：
        <安装>/<产物>_Data/com.unity.addressables/AssetBundles/<hash>/<bundle-hash>/__data
    新版本会把新增立绘、卡面、甚至部分小人资源先放进这里；只扫 StreamingAssets
    和 LocalLow 热更缓存会漏掉它们。返回的是 AssetBundles 根目录。
    """
    out, seen = [], set()
    for d in (installs if installs is not None else all_installs()):
        try:
            root = Path(d).parents[2] / 'com.unity.addressables' / 'AssetBundles'
            key = os.path.normcase(os.path.abspath(str(root)))
        except Exception:
            continue
        if root.is_dir() and key not in seen:
            seen.add(key)
            out.append(root)
    return out


_SIG_CACHE = {}


def install_sig():
    """当前机器「有哪些资源包」的指纹：(sha1 前16位, 包数)。

    作用：索引里存一份，加载时比对。装了新客户端、游戏更新加了包、换了安装位置，
    指纹就变 → 判定索引过期并重建。单客户端机器只多花 ~0.2 秒算指纹。
    """
    if _SIG_CACHE.get('v'):
        return _SIG_CACHE['v']
    names = []
    for d in all_installs():
        try:
            names += [f.name for f in d.glob('*.bundle')]
        except Exception:
            continue
        try:
            names += [f.name for f in d.rglob('__data')]
        except Exception:
            continue
    for root in install_caches():
        try:
            names += [f.parent.name for f in root.rglob('__data')]
        except Exception:
            continue
    names.sort()
    v = (hashlib.sha1('\n'.join(names).encode('utf-8')).hexdigest()[:16], len(names))
    _SIG_CACHE['v'] = v
    return v


def bundle_files(cache=None, installs=None):
    """全部资源包（热更新 __data + 安装基础包），按 mtime 升序（利于断点续扫）。"""
    out = []
    if cache and (cache / 'AssetBundles').is_dir():
        out += list((cache / 'AssetBundles').rglob('__data'))
    for d in (installs or []):
        try:
            out += list(d.glob('*.bundle'))
        except Exception:
            pass
    for root in install_caches(installs):
        try:
            out += list(root.rglob('__data'))
        except Exception:
            pass
    keep = []
    for p in out:
        try:
            keep.append((p.stat().st_mtime, p))
        except OSError:
            pass
    keep.sort(key=lambda x: x[0])
    return [(p, mt) for mt, p in keep]


# ══════════════════ 资源清单 ══════════════════

def catalog_keys(cache, prefixes=(PREFIX_AV, PREFIX_PH)):
    """从最新 catalog_*.json 的 m_KeyDataString 里取全部匹配前缀的资源名。"""
    if not cache:
        return '', []
    cats = sorted(cache.glob('catalog_*.json'))
    if not cats:
        return '', []
    cat = cats[-1]
    try:
        data = json.loads(cat.read_text(encoding='utf-8-sig'))
        raw = base64.b64decode(data['m_KeyDataString'])
    except Exception:
        return cat.name, []
    keys = set()
    pat = '|'.join(re.escape(p) for p in prefixes)
    for run in re.findall(rb'[\x20-\x7e]{6,}', raw):
        s = run.decode('ascii', 'ignore')
        for part in re.split(r'(?=(?:%s))' % pat, s):
            for p in prefixes:
                if part.startswith(p):
                    m = re.match(re.escape(p) + r'([0-9A-Za-z_]{1,16})', part)
                    if m:
                        keys.add(p + m.group(1).rstrip('_'))
                    break
    return cat.name, sorted(keys)


def all_caches():
    """所有已安装客户端的 com.unity.addressables 目录（当前区服排最前）。"""
    out, seen = [], set()
    bases = []
    up = os.environ.get('USERPROFILE')
    if up:
        bases.append(Path(up) / 'AppData/LocalLow')
    la = os.environ.get('LOCALAPPDATA')
    if la:
        bases.append(Path(la).parent / 'LocalLow')
    first = find_cache()
    cands = [first] if first else []
    for b in bases:
        try:
            cands.extend(sorted((b / 'feimo').glob('*/com.unity.addressables')))
        except Exception:
            continue
    for c in cands:
        try:
            k = os.path.normcase(os.path.abspath(str(c)))
        except Exception:
            continue
        if k in seen or not c.is_dir():
            continue
        seen.add(k)
        if next(c.glob('catalog_*.json'), None):
            out.append(c)
    return out


_CATALOG_MAP: dict = {}
_CATALOG_PREFIXES = (PREFIX_AV, PREFIX_PH, 'UT_Hero_Bust', 'UT_Hero_Card')


def catalog_resolve(cache=None, prefixes=None) -> dict:
    """全部已装客户端的 catalog 合并表（当前区服优先），单客户端时等价于只读一份。

    prefixes 用来复用同一份 catalog 解析：战斗演出传 `('VFight_', 'Vfight_')`，
    不传时保持原来的头像/立绘/卡面前缀，避免把整张表塞给每次调用。
    """
    if cache is not None:
        return _catalog_map_one(cache, prefixes)
    merged = {}
    for c in all_caches():
        for k, v in _catalog_map_one(c, prefixes).items():
            merged.setdefault(k, v)
    return merged


def _catalog_map_one(cache=None, prefixes=None) -> dict:
    """从最新 catalog_*.json 解出「资源名 → 包文件名」。

    地址表里每个 key 的 bucket → entry → dependencyKey 就是承载它的 bundle，
    比扫包快几个数量级。解析失败就返回空 dict，调用方回退到扫描。
    """
    cache = cache or find_cache()
    if not cache:
        return {}
    cats = sorted(Path(cache).glob('catalog_*.json'))
    if not cats:
        return {}
    cat = cats[-1]
    try:
        _stat = cat.stat()
        cat_sig = (int(_stat.st_mtime_ns), int(_stat.st_size))
    except OSError:
        cat_sig = 0
    prefixes = tuple(prefixes or _CATALOG_PREFIXES)
    key = (str(cat), cat_sig, prefixes)
    if key in _CATALOG_MAP:
        return _CATALOG_MAP[key]
    try:
        data = json.loads(cat.read_text(encoding='utf-8-sig'))
        kb = base64.b64decode(data['m_KeyDataString'])
        bb = base64.b64decode(data['m_BucketDataString'])
        eb = base64.b64decode(data['m_EntryDataString'])

        import struct
        n = struct.unpack_from('<i', kb, 0)[0]
        off, keys = 4, []
        for _ in range(n):
            typ = kb[off]
            off += 1
            ln = struct.unpack_from('<i', kb, off)[0]
            off += 4
            keys.append(kb[off:off + ln].decode('utf-8', 'ignore') if typ == 0 else '')
            off += ln

        ec = struct.unpack_from('<i', eb, 0)[0]
        entries = [struct.unpack_from('<7i', eb, 4 + i * 28) for i in range(ec)]

        nb = struct.unpack_from('<i', bb, 0)[0]
        off, out = 4, {}
        buckets = {}
        for _ in range(nb):
            koff, cnt = struct.unpack_from('<2i', bb, off)
            off += 8
            eidx = struct.unpack_from('<%di' % cnt, bb, off)
            off += 4 * cnt
            ln = struct.unpack_from('<i', kb, koff + 1)[0]
            name = kb[koff + 5:koff + 5 + ln].decode('utf-8', 'ignore')
            buckets[name] = eidx

        ids = data.get('m_InternalIds') or []

        def _bundle_of(dep_name):
            """key → bundle 文件名；VFight 的 dependencyKey 还隔着一层 key。"""
            dep_name = str(dep_name or '')
            base = dep_name.replace('\\', '/').rsplit('/', 1)[-1]
            if base.endswith('.bundle'):
                return base
            eidx = buckets.get(dep_name)
            if not eidx:
                return ''
            e = entries[eidx[0]]
            iid = e[0]
            if 0 <= iid < len(ids):
                base = str(ids[iid]).replace('\\', '/').rsplit('/', 1)[-1]
                if base.endswith('.bundle'):
                    return base
            return ''

        for name in buckets:
            if not any(name.startswith(p) for p in prefixes):
                continue
            eidx = buckets[name]
            if not eidx:
                continue
            dep = entries[eidx[0]][2]
            bundle = _bundle_of(keys[dep] if 0 <= dep < len(keys) else '')
            if bundle:
                out[name] = bundle
        _CATALOG_MAP[key] = out
        return out
    except Exception:
        _CATALOG_MAP[key] = {}
        return {}


def wanted(hero_ids, cache):
    """算出「需要的资源名 → 落盘 tag」。只认角色编号型，避开地图图标等同前缀资源。"""
    ids = {str(int(h)) for h in hero_ids if h}
    _cat, keys = catalog_keys(cache)
    out = {}                                            # key → (子目录, tag)
    for k in keys:
        if k.startswith(PREFIX_AV):
            tail = k[len(PREFIX_AV):]
            if tail in ids:                             # 只有 101/102…/306 这类角色号
                out[k] = ('avatars', tail)
        elif k.startswith(PREFIX_PH):
            tail = k[len(PREFIX_PH):]
            m = re.match(r'^(\d{3})(?:_(\d{2})|_(Max))?$', tail)
            if m and m.group(1) in ids:
                out[k] = ('photos', tail)
    return out


# ══════════════════ 图像处理 ══════════════════

def trim_and_resize(im, size, margin=0.12):
    """找内容边界 → 以内容为中心的**正方形**裁切（外扩 margin）→ 缩放到 size×size。

    必须裁成正方形：圆形头像框里用 object-fit:cover 时，非正方形图会被二次裁切
    （会切掉头发/耳朵）。方框一律以内容为中心、**不许往画布内塞**
    （塞=平移=吃掉余量=实心内容被切），越界交给 PIL 补透明。
    """
    from PIL import Image
    im = im.convert('RGBA')
    bg = im.getpixel((0, 0))
    w, h = im.size
    px = im.load()
    x0, y0, x1, y1 = w, h, -1, -1
    step = max(1, min(w, h) // 200)
    for y in range(0, h, step):
        for x in range(0, w, step):
            p = px[x, y]
            if p[3] <= 12:
                continue
            if abs(p[0] - bg[0]) + abs(p[1] - bg[1]) + abs(p[2] - bg[2]) > 24:
                if x < x0: x0 = x
                if y < y0: y0 = y
                if x > x1: x1 = x
                if y > y1: y1 = y
    if x1 > x0 and y1 > y0:
        cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        side = max(4, int(max(x1 - x0, y1 - y0) * (1 + 2 * margin)))
        a0 = int(round(cx - side / 2.0))
        b0 = int(round(cy - side / 2.0))
        im = im.crop((a0, b0, a0 + side, b0 + side))
    return im.resize((size, size), Image.LANCZOS)


# ══════════════════ 并行扫描 ══════════════════
#   扫一个资源包 = 读文件 + 解压（UnityPy）。单包约 12ms，全量 6661 个包串行需约
#   75 秒 —— 光靠去重不够，因此按 CPU 核数并行。子进程负责「扫 + 命中就落盘」，
#   只把命中的资源名回传（省 IPC）；水位线按块推进（块内并行、块间串行）→ 可断点续扫。
WORKERS_MAX = 8
CHUNK = 400                 # 每块的包数：中断最多白扫 1 块（几秒）

_W = {}                     # 子进程里的工作上下文（由 _init_worker 注入）


def _init_worker(want, dirs, av_size, ph_size):
    _W['want'] = want
    _W['dirs'] = dirs
    _W['av'] = av_size
    _W['ph'] = ph_size


# ══════════════════ 资源包读取 ══════════════════

def bundle_textures(env):
    """遍历已加载的资源包，逐个产出 (资源名, 数据对象)。

    只取 Texture2D / Sprite；对象读取失败的条目跳过。
    离线工具与运行时提取共用这一份遍历，避免两处实现各自演化。
    """
    for o in env.objects:
        if o.type.name not in ('Texture2D', 'Sprite'):
            continue
        try:
            d = o.read()
            name = getattr(d, 'm_Name', '') or ''
        except Exception:
            continue
        yield name, d


def _scan_one(path):
    """子进程入口：扫一个资源包，命中就裁好落盘，返回命中的资源名。

    必须是模块级函数 —— 多进程在 Windows 上需要能重新 import 到它。
    """
    hits = []
    want = _W.get('want') or {}
    if not want:
        return hits
    try:
        import UnityPy
    except Exception:
        return hits
    try:
        env = UnityPy.load(path)
    except Exception:
        return hits
    for name, d in bundle_textures(env):
        info = want.get(name)
        if not info:
            continue
        try:
            im = d.image
            if im is None:
                continue
            sub, tag = info
            if sub == 'photos':
                im = trim_and_resize(im, _W['ph'])
            elif max(im.size) > _W['av']:
                im = im.resize((_W['av'], _W['av']), 1)
            # 先写 .tmp 再原子替换：主线程可能同时在读这些 png（我的信息首屏优先提取），
            #   直接 save 会让读到半张图 / 两个线程互相踩。
            out = Path(_W['dirs'][sub]) / (tag + '.png')
            tmp = out.with_name(out.name + '.tmp%d' % os.getpid())
            # ★ 必须显式 format='PNG'：PIL 是按扩展名猜格式的，.tmpNNN 这种后缀会直接抛
            #   「unknown file extension」，而这个异常被外层 except 吞掉 —— 表现就是「一张都提不出来」。
            im.convert('RGBA').save(tmp, format='PNG')
            os.replace(tmp, out)
            hits.append(name)
        except Exception:
            continue
    return hits


# ══════════════════ 主流程 ══════════════════

def _art_probe(path: str) -> bool:
    """包头 8KB 里有没有头像/立绘资源名（名字都在 ~2.4KB 内）。"""
    try:
        with open(path, 'rb') as f:
            head = f.read(8192)
        return (b'UT_Platform_' in head) or (b'UT_Hero_ProfilePhoto' in head)
    except Exception:
        return False


def _art_probe_file():
    from . import paths
    return paths.DATA_DIR / 'art_probe.json'


def _load_art_probe(catalog: str) -> dict:
    try:
        d = json.loads(_art_probe_file().read_text(encoding='utf-8'))
        if d.get('catalog') == catalog and isinstance(d.get('files'), dict):
            return d
    except Exception:
        pass
    return {'catalog': catalog, 'files': {}}


def ensure(hero_ids, progress=None, force=False, budget_s=None, av_size=AV_SIZE, ph_size=PH_SIZE,
           workers=None, save_state=True, ignore_watermark=False, order='mtime'):
    """确保 userdata/assets 里备齐 hero_ids 的角色头像与立绘头像。

    progress(阶段文字, 已完成, 总数) —— 会在扫描过程中被调用（可能很密集，调用方自行节流）。
    budget_s —— 单次最多跑多少秒（到点就停，下次启动接着扫）；None=不限。
    workers —— 并行进程数（None=按 CPU 自动）。首屏优先提取要用小值，别和全量扫描抢满 CPU。
    order —— 'mtime' = 按更新时间（默认，配合水位线）；'size' = 按体积从小到大。
             头像图很小（几十 KB），首屏优先用 size 能在很小的读取量内就撞上，几秒出图。
             注意：顺序一变水位线就失去意义了，所以 order='size' 时务必 save_state=False。
    ignore_watermark —— 无视水位线，从头找（首屏优先用：文件被删过 / 换了游戏版本时也能补上；
                       因为找到就停，代价是有界的）。
    save_state —— 是否更新扫描水位线。并发跑两套扫描时必须关掉，否则水位线会被推到
                  另一套还没扫到的位置，以后启动就会漏扫（这是真正会留坑的地方）。
    返回统计 dict（ok / game / found / missing / scanned / seconds / done）。
    """
    t0 = time.time()
    st = _load_state()
    if force:
        st = {'watermark': 0.0, 'extracted': {}, 'scanned_at': 0, 'catalog': ''}
    cache = find_cache()
    installs = find_installs()
    game = bool(cache or installs)

    def say(text, i=0, n=0):
        if progress:
            try:
                progress(text, i, n)
            except Exception:
                pass

    if not game:
        say('没找到本机游戏，头像将用占位图', 0, 0)
        if save_state:
            _save_state(st)
        return {'ok': False, 'game': False, 'reason': 'no_game', 'found': 0, 'missing': 0,
                'seconds': round(time.time() - t0, 1), 'done': True}

    catname, _keys = catalog_keys(cache)
    need = wanted(hero_ids, cache)
    if not need:
        say('游戏资源清单里没有可用项', 0, 0)
        return {'ok': False, 'game': True, 'reason': 'no_keys', 'found': 0, 'missing': 0,
                'seconds': round(time.time() - t0, 1), 'done': True}

    for d in (avatars_dir(), photos_dir()):
        try:
            d.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass

    def out_of(sub, tag):
        return (avatars_dir() if sub == 'avatars' else photos_dir()) / (tag + '.png')

    todo = {k: v for k, v in need.items() if not out_of(v[0], v[1]).exists()}
    if not todo:
        st['scanned_at'] = time.time()
        st['catalog'] = catname
        if save_state:
            _save_state(st)
        say('头像资源已就绪（%d 项）' % len(need), len(need), len(need))
        return {'ok': True, 'game': True, 'reason': 'cached', 'found': 0,
                'missing': 0, 'total': len(need),
                'seconds': round(time.time() - t0, 1), 'done': True}

    try:
        import UnityPy
    except Exception:
        say('缺少 UnityPy，跳过资源提取', 0, 0)
        return {'ok': False, 'game': True, 'reason': 'no_unitypy', 'found': 0,
                'missing': len(todo), 'seconds': round(time.time() - t0, 1), 'done': True}

    files = bundle_files(cache, installs)
    wm = float(st.get('watermark') or 0)
    fresh = list(files) if ignore_watermark else [(p, mt) for p, mt in files if mt > wm]
    if order == 'size':
        fresh.sort(key=lambda it: it[0].stat().st_size if hasattr(it[0], 'stat') else 0)

    # ── ① catalog 直接查「资源名 → 包」：命中就只解析这几个包 ──
    cat_map = catalog_resolve(cache)
    bpaths = _bundle_path_map()
    direct, unresolved = [], []
    for key in todo:
        pth = bpaths.get(cat_map.get(key) or '')
        if pth and Path(pth).is_file():
            direct.append(Path(pth))
        else:
            unresolved.append(key)
    uniq, seen_names = [], set()
    for pth in direct:
        sig = (pth.name, pth.stat().st_size)
        if sig in seen_names:
            continue
        seen_names.add(sig)
        uniq.append(pth)
    direct = uniq

    # ── ② catalog 没覆盖到的键，才回退扫描 ──
    extra, skipped = [], 0
    if unresolved:
        if cat_map and any(k.startswith(PREFIX_AV) for k in cat_map):
            # 有 catalog 兜底：包头预筛只用来找明文立绘，头像反正已经定位过了
            probe = _load_art_probe(catname)
            probe_changed = False
            for pth, mt in fresh:
                try:
                    sz = pth.stat().st_size
                except OSError:
                    continue
                sig = (pth.name, sz)
                if sig in seen_names:
                    continue
                rec = probe['files'].get(pth.name)
                if rec and rec[0] == sz and abs(rec[1] - mt) < 1e-6:
                    hit = bool(rec[2])
                else:
                    hit = _art_probe(str(pth))
                    probe['files'][pth.name] = [sz, mt, hit]
                    probe_changed = True
                if hit:
                    extra.append((pth, mt))
            if probe_changed:
                try:
                    f = _art_probe_file()
                    f.parent.mkdir(parents=True, exist_ok=True)
                    f.write_text(json.dumps(probe, ensure_ascii=False), encoding='utf-8')
                except Exception:
                    pass
            skipped = len(fresh) - len(extra)
        else:
            # catalog 完全解不出来：头像资源名在冷包里是压缩的，预筛会漏，
            # 这种情况宁可慢也不能少图，直接全量扫。
            extra = list(fresh)

    fresh = [(pth, pth.stat().st_mtime) for pth in direct] + extra
    n_total = len(fresh)
    say('准备提取头像资源…（catalog 定位 %d 个包%s）'
        % (len(direct), ('，预筛掉 %d 个无关包' % skipped) if skipped else ''), 0, n_total)

    found, stopped, done_n = 0, False, 0

    def absorb(names):
        nonlocal found
        for k in names:
            if k in todo:
                del todo[k]
                found += 1

    dirs = {'avatars': str(avatars_dir()), 'photos': str(photos_dir())}
    # 父进程也初始化一份工作上下文：并行不可用时走的就是同一套代码
    _init_worker(dict(todo), dirs, av_size, ph_size)

    pool = None
    try:
        from concurrent.futures import ProcessPoolExecutor
        workers = int(workers) if workers else max(1, min(WORKERS_MAX, (os.cpu_count() or 4) - 1))
        # catalog 定位后通常只剩几十个包，开进程池的启动开销比扫描本身还大
        if n_total >= 64:
            pool = ProcessPoolExecutor(max_workers=workers, initializer=_init_worker,
                                       initargs=(dict(todo), dirs, av_size, ph_size))
            say('正在从本机游戏提取头像资源…（%d 进程并行，共 %d 个资源包）' % (workers, n_total), 0, n_total)
        else:
            say('正在从本机游戏提取头像资源…（%d 个资源包）' % n_total, 0, n_total)
    except Exception:
        pool = None
        say('并行不可用，改用单进程扫描…', 0, n_total)

    for i in range(0, n_total, CHUNK):
        if not todo:
            break
        if budget_s and (time.time() - t0) > budget_s:
            stopped = True
            break
        chunk = fresh[i:i + CHUNK]
        if pool is not None:
            try:
                for hits in pool.map(_scan_one, [str(p) for p, _ in chunk]):
                    absorb(hits)
            except Exception:
                pool.shutdown(wait=False)
                pool = None
                say('并行扫描异常，改用单进程继续…', done_n, n_total)
                for p, _mt in chunk:
                    absorb(_scan_one(str(p)))
        else:
            for p, _mt in chunk:
                absorb(_scan_one(str(p)))
        done_n = min(i + len(chunk), n_total)
        st['watermark'] = max(wm, chunk[-1][1])          # 只把「整块扫完」的进度落盘
        wm = st['watermark']
        _save_state(st)
        say('正在从本机游戏提取头像资源… %d/%d（已找到 %d 张）'
            % (done_n, n_total, found), done_n, n_total)
    if pool is not None:
        try:
            pool.shutdown(wait=False)
        except Exception:
            pass
    _save_state(st)

    secs = round(time.time() - t0, 1)
    say('头像资源：新增 %d 张，剩余 %d 张待补' % (found, len(todo)), n_total, n_total)
    return {'ok': True, 'game': True, 'reason': 'scanned', 'found': found,
            'missing': len(todo), 'total': len(need), 'scanned': n_total,
            'seconds': secs, 'done': (not todo) and (not stopped),
            'stopped': stopped}


# ══════════════════ 诊断（打包后 --windowed 没有控制台，异常只能落盘） ══════════════════
def log(msg):
    """往 userdata/log.txt 追加一行。失败就算了，绝不抛（日志不能反过来搞挂程序）。"""
    try:
        d = paths.DATA_DIR
        d.mkdir(parents=True, exist_ok=True)
        with open(d / 'log.txt', 'a', encoding='utf-8') as f:
            f.write('[%s] %s\n' % (time.strftime('%H:%M:%S'), msg))
    except Exception:
        pass


def _probe(n):
    """多进程探针 —— 必须是模块级函数（Windows spawn 要能 import 到它）。"""
    return n * 2


def selftest():
    """逐项检查运行环境与提取能力，写进 userdata/log.txt，返回问题清单。

    用法（打包后排查，没有控制台）：
        dist\\星趴档案\\星趴档案.exe --selftest   →  看 dist\\星趴档案\\userdata\\log.txt
    """
    import sys
    import traceback
    log('=== selftest ===')
    log('frozen=%s  exe=%s' % (getattr(sys, 'frozen', False), sys.executable))
    log('EXE_DIR=%s' % paths.EXE_DIR)
    log('DATA_DIR=%s' % paths.DATA_DIR)
    bad = []
    for mod in ('numpy', 'PIL', 'lz4', 'etcpak', 'texture2ddecoder', 'UnityPy', 'astral.gameart'):
        try:
            m = __import__(mod, fromlist=['x'])
            log('  导入 %-18s OK   %s' % (mod, getattr(m, '__file__', '')))
        except Exception as e:
            bad.append('import:' + mod)
            log('  导入 %-18s 失败 %r' % (mod, e))
            log(traceback.format_exc())
    try:
        from concurrent.futures import ProcessPoolExecutor
        with ProcessPoolExecutor(max_workers=2) as ex:
            log('  多进程探针: %s' % list(ex.map(_probe, [1, 2])))
    except Exception:
        bad.append('multiprocessing')
        log('  多进程探针 失败\n' + traceback.format_exc())
    try:
        c = find_cache()
        ins = find_installs()
        files = bundle_files(c, ins)
        cat, keys = catalog_keys(c, (PREFIX_AV, PREFIX_PH))
        log('  缓存目录 = %s' % c)
        log('  安装目录 = %s' % (ins,))
        log('  资源包数 = %d' % len(files))
        log('  catalog  = %s   keys=%d' % (cat, len(keys)))
        ok, dec, dec_err = 0, None, None
        for f, _mt in files[:3]:
            try:
                import UnityPy
                env = UnityPy.load(str(f))
                n = sum(1 for o in env.objects if o.type.name in ('Texture2D', 'Sprite'))
                log('    试扫 %-26s → %d 个贴图对象' % (f.name[:26], n))
                ok += 1
                if dec is None:
                    # 只有真正取 image 才会解压贴图 —— 这一步才会用到
                    #   texture2ddecoder / etcpak / lz4，仅 import UnityPy 无法覆盖
                    for o in env.objects:
                        if o.type.name != 'Texture2D':
                            continue
                        try:
                            d = o.read()
                            im = d.image
                            dec = '%s %s' % (getattr(d, 'm_Name', ''), (im.size if im is not None else None))
                        except Exception as e:
                            dec_err = traceback.format_exc()
                            dec = None
                            log('    首图解码失败: %r' % e)
                        break
            except Exception:
                log('    试扫 %-26s 失败\n%s' % (f.name[:26], traceback.format_exc()))
        log('  试扫成功 %d/3 ｜ 首图解码 = %s' % (ok, dec if dec else '✗ 失败'))
        if dec_err:
            log(dec_err)
        if ok == 0:
            bad.append('scan')
        if dec_err:
            bad.append('decode')
    except Exception:
        bad.append('scan-env')
        log('  扫描环境 失败\n' + traceback.format_exc())
    log('=== selftest 结束 ｜ 问题: %s ===' % (bad or '无'))
    return bad


# ══════════════════ 皮肤立绘（Bust 1568×900）══════════════════
#   资源名规律（客户端 3.3.0 实测）：
#     UT_Hero_Bust_<角色ID>_0        初始皮肤（另有 _1 差分）
#     UT_Hero_Bust_<角色ID>_Max_0    羁绊皮肤
#     UT_Hero_Bust_<角色ID>_01_0     名皮 1（_02_0 = 名皮 2 …）
#   这些图只存在于安装目录的冷包（数千个 .bundle），热更包里没有。
#   全量扫一次约 2~3 分钟，所以建一份「资源名 → 包路径」的索引缓存，
#   之后按需只读那一个包（几十毫秒）。索引随 catalog 版本失效重建。
BUST_PREFIX = 'UT_Hero_Bust_'
CARD_PREFIX = 'UT_Hero_Card'   # 角色卡面立绘（含 Card2 变体）
BUST_INDEX_VERSION = 3         # 索引结构/生成逻辑变更时 +1（旧索引自动重建）
BUST_WIDTH = 1100
CARD_WIDTH = 820                   # 预览宽度（原生 1568×900，缩到 1280 约 400KB）


def busts_dir() -> Path:
    return paths.DATA_DIR / 'assets' / 'busts'


def _bust_index_file() -> Path:
    return paths.DATA_DIR / 'assets' / 'bust_index.json'


def _load_bust_index() -> dict:
    """索引：{资源名: 资源包文件名}。只存文件名，换机器也能用。"""
    for p in (_bust_index_file(), None):
        path = p or data_file('bust_index.json')
        try:
            d = json.loads(Path(path).read_text(encoding='utf-8'))
            if isinstance(d, dict) and isinstance(d.get('map'), dict) and d['map']:
                return d
        except Exception:
            continue
    return {'catalog': '', 'map': {}}


def bust_index_ready() -> bool:
    return bool(_load_bust_index().get('map'))


def _current_catalog() -> str:
    try:
        cats = sorted((find_cache() or Path('.')).glob('catalog_*.json'))
        return cats[-1].name if cats else ''
    except Exception:
        return ''


def bust_index_stale() -> bool:
    """索引还能不能用。三种情况要重建：

      ① catalog 版本变了（游戏更新）；
      ② 机器上的包集合变了（新装了另一个客户端 / 换安装位置 / 更新后新增包）——
         包名是内容哈希，不同客户端并不通用，所以必须按「本机现有包」重建；
      ③ 老索引没有指纹（包括早期随包发出去的那份）→ 按本机情况重扫一次。
    """
    idx = _load_bust_index()
    if idx.get('v') != BUST_INDEX_VERSION:
        return True
    cat = _current_catalog()
    if cat and idx.get('catalog') and idx['catalog'] != cat:
        return True
    sig = idx.get('sig')
    if not sig:
        return True
    try:
        return sig != install_sig()[0]
    except Exception:
        return False


_BUNDLE_PATHS: dict = {}


def _bundle_path_map() -> dict:
    """资源包文件名 → 绝对路径（安装目录里的 .bundle，按名字索引）。"""
    global _BUNDLE_PATHS
    if _BUNDLE_PATHS:
        return _BUNDLE_PATHS
    out = {}
    for d in all_installs() or []:                 # 索引按全部客户端建立，路径表需同样覆盖
        try:
            for f in Path(d).glob('*.bundle'):
                out.setdefault(f.name, str(f))
        except Exception:
            continue
    # 安装目录内 Addressables 缓存：catalog 给的是 <hash>.bundle，
    # 实际文件是 .../<hash>/__data；按父目录 hash 建立映射。
    for root in install_caches():
        try:
            for f in root.rglob('__data'):
                out.setdefault(f.parent.name, str(f))
                out.setdefault(f.parent.name + '.bundle', str(f))
        except Exception:
            continue
    _BUNDLE_PATHS = out
    return out


def _bust_scan_one(path: str) -> dict:
    """子进程入口：一个包里所有 Bust 资源名 → 包文件名（必须是模块级函数）。"""
    out = {}
    try:
        import UnityPy
        env = UnityPy.load(path)
    except Exception:
        return out
    name = Path(path).name
    for k, _d in bundle_textures(env):
        if k.startswith(BUST_PREFIX) or k.startswith(CARD_PREFIX):
            out[k] = name
    return out


def _bust_probe(path: str) -> bool:
    """只看包头 8KB：立绘/卡面资源名就在 2.4KB 内，没必要把 57GB 全读一遍。"""
    try:
        with open(path, 'rb') as f:
            head = f.read(8192)
        return (b'UT_Hero_Bust' in head) or (b'UT_Hero_Card' in head)
    except Exception:
        return False


def _probe_cache_file():
    from . import paths
    return paths.DATA_DIR / 'bust_probe.json'


def _load_probe_cache(catalog: str) -> dict:
    try:
        p = _probe_cache_file()
        d = json.loads(p.read_text(encoding='utf-8'))
        if d.get('catalog') == catalog and isinstance(d.get('files'), dict):
            return d
    except Exception:
        pass
    return {'catalog': catalog, 'files': {}}


_TARGET_LOCK = threading.Lock()
_TARGET_JOBS: dict = {}


def _target_bundle_files():
    """按需补扫用的包列表：安装包 + 所有客户端热更缓存，按 (文件名, 大小) 去重。"""
    files, seen = [], set()
    for c in [find_cache()] + list(all_caches()):
        if not c:
            continue
        for p, _mt in bundle_files(c, []):
            try:
                st = p.stat()
                k = (p.name, st.st_size)
            except OSError:
                continue
            if k not in seen:
                seen.add(k)
                files.append(str(p))
    for d in all_installs() or []:
        try:
            for p in Path(d).glob('*.bundle'):
                st = p.stat()
                k = (p.name, st.st_size)
                if k not in seen:
                    seen.add(k)
                    files.append(str(p))
        except Exception:
            continue
    for root in install_caches():
        try:
            for p in root.rglob('__data'):
                st = p.stat()
                k = (p.name, st.st_size)
                if k not in seen:
                    seen.add(k)
                    files.append(str(p))
        except Exception:
            continue
    return files


def _scan_for_targets(keys):
    """只找指定的几个资源名，找到就停；不重建整张索引。"""
    remaining = set(keys)
    found = {}
    candidates = [path for path in _target_bundle_files() if _bust_probe(path)]
    if not candidates:
        return found
    try:
        from concurrent.futures import ProcessPoolExecutor, as_completed
        workers = min(8, max(1, len(candidates)))
        with ProcessPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(_bust_scan_one, path) for path in candidates]
            for fut in as_completed(futs):
                try:
                    res = fut.result()
                except Exception:
                    continue
                for k in list(remaining):
                    if k in res:
                        found[k] = res[k]
                        remaining.discard(k)
                if not remaining:
                    for f in futs:
                        f.cancel()
                    break
    except Exception:
        # 进程池不可用时退回单进程；只在极端环境发生
        for path in candidates:
            if not remaining:
                break
            try:
                res = _bust_scan_one(path)
            except Exception:
                continue
            for k in list(remaining):
                if k in res:
                    found[k] = res[k]
                    remaining.discard(k)
    return found


def ensure_bust_keys(keys):
    """为缺失的立绘键启动一次后台补扫；同一组键只扫一次。"""
    keys = tuple(sorted({str(k) for k in (keys or []) if k}))
    if not keys:
        return {'running': False, 'done': True, 'found': {}}
    with _TARGET_LOCK:
        job = _TARGET_JOBS.get(keys)
        if job:
            return dict(job)
        job = {'running': True, 'done': False, 'found': {}}
        _TARGET_JOBS[keys] = job

    def work():
        found = {}
        try:
            found = _scan_for_targets(keys)
        except Exception:
            found = {}
        if found:
            try:
                idx = _load_bust_index()
                mp = dict(idx.get('map') or {})
                mp.update(found)
                idx['map'] = mp
                idx['v'] = BUST_INDEX_VERSION
                idx['targeted_at'] = time.strftime('%Y-%m-%d %H:%M:%S')
                f = _bust_index_file()
                f.parent.mkdir(parents=True, exist_ok=True)
                tmp = f.with_name(f.name + '.tmp')
                tmp.write_text(json.dumps(idx, ensure_ascii=False), encoding='utf-8')
                os.replace(tmp, f)
            except Exception:
                pass
        with _TARGET_LOCK:
            job.update(running=False, done=True, found=found)

    threading.Thread(target=work, daemon=True).start()
    return dict(job)


def pending_bust_keys(keys):
    keys = tuple(sorted({str(k) for k in (keys or []) if k}))
    with _TARGET_LOCK:
        job = _TARGET_JOBS.get(keys)
        return bool(job and job.get('running'))


def build_bust_index(on_progress=None, workers: int = 8) -> dict:
    """建「立绘/卡面资源名 → 包文件名」索引，只解析真正含立绘的包。

    以前是 14k 个包全部 UnityPy.load（2~3 分钟）。实测资源名在包头 2KB 左右，
    所以先读 8KB 预筛（约 10 秒），再只解析命中的几百个包；
    跨安装目录的重复包按文件名去重，预筛结果按 mtime 缓存，第二次起几乎瞬间完成。
    """
    cache = find_cache()
    installs = all_installs()
    raw = [p for p, _ in bundle_files(cache, installs)]
    uniq = {}
    for p in raw:                      # 同名同大小视为同一份内容；大小不同则都保留
        try:
            st = p.stat()
        except OSError:
            continue
        uniq.setdefault((p.name, st.st_size), p)
    files = list(uniq.values())
    catalog = _current_catalog()

    # ① 先看 catalog 能不能直接给出「资源名 → 包」：能就完全不用扫
    def _rep(v):
        if not on_progress:
            return
        try:
            on_progress(int(v), 100)
        except Exception:
            pass

    _rep(5)
    cat_map = catalog_resolve(cache)
    _rep(25)
    bpaths = _bundle_path_map()
    _rep(40)
    keys = [k for k in cat_map if k.startswith(BUST_PREFIX) or k.startswith(CARD_PREFIX)]
    direct = {}
    step = max(1, len(keys) // 30)
    for i, key in enumerate(keys):
        bn = cat_map[key]
        pth = bpaths.get(bn)
        if pth and Path(pth).is_file():
            direct[key] = bn
        if i % step == 0:
            _rep(40 + 45 * i / max(1, len(keys)))
    # ① catalog 能直接给出「资源名 → 包」时先返回这份快速索引。
    #    即使只覆盖一部分键，也不在这里全量扫包；缺的键由 skin_art() 按需补扫，
    #    否则一张钢羽森姬的 CG 会把所有立绘的首次打开都拖慢十几秒。
    if direct:
        sig, n = install_sig()
        data = {'v': BUST_INDEX_VERSION, 'catalog': catalog, 'map': direct, 'sig': sig, 'packs': n,
                'built_at': time.strftime('%Y-%m-%d %H:%M:%S'),
                'source': 'catalog-fast', 'partial': len(direct) < len(keys)}
        try:
            f = _bust_index_file()
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
        except Exception:
            pass
        _rep(100)
        return data

    probe = _load_probe_cache(catalog)

    cand, changed = [], False
    for p in files:
        try:
            st = p.stat()
        except OSError:
            continue
        rec = probe['files'].get(p.name)
        if rec and rec[0] == st.st_size and abs(rec[1] - st.st_mtime) < 1e-6:
            hit = bool(rec[2])
        else:
            hit = _bust_probe(str(p))
            probe['files'][p.name] = [st.st_size, st.st_mtime, hit]
            changed = True
        if hit:
            cand.append(str(p))

    if changed:
        try:
            f = _probe_cache_file()
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps(probe, ensure_ascii=False), encoding='utf-8')
        except Exception:
            pass

    total = len(files) + len(cand)
    hits: dict = dict(direct)          # 保留 catalog 已验证到的条目，再补扫包结果
    done = 0
    if on_progress:
        try:
            on_progress(len(files), total)     # 预筛完成，开始解析命中包
        except Exception:
            pass

    from concurrent.futures import ProcessPoolExecutor
    if cand:
        with ProcessPoolExecutor(max_workers=workers) as ex:
            for res in ex.map(_bust_scan_one, cand, chunksize=4):
                done += 1
                if res:
                    hits.update(res)
                if on_progress and (done % 50 == 0 or done == len(cand)):
                    try:
                        on_progress(len(files) + done, total)
                    except Exception:
                        pass

    sig, n = install_sig()
    data = {'v': BUST_INDEX_VERSION, 'catalog': catalog, 'map': hits, 'sig': sig, 'packs': n,
            'built_at': time.strftime('%Y-%m-%d %H:%M:%S')}
    try:
        f = _bust_index_file()
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    except Exception:
        pass
    return data


def bust_key(hero_id, seq: int = 1, has_bond: bool = True) -> str:
    """皮肤槽位 → 资源名。

    seq：1 = 初始皮肤，2 = 羁绊（只有带 _Max 立绘的角色才有），3+ = 名皮。
    联动角色没有羁绊立绘，名皮从 2 起 —— 调用方用 has_bond 告诉这里。
    """
    hid = int(hero_id or 0)
    s = int(seq or 1)
    if s <= 1:
        return '%s%d_0' % (BUST_PREFIX, hid)
    if s == 2 and has_bond:
        return '%s%d_Max_0' % (BUST_PREFIX, hid)
    named = s - (2 if has_bond else 1)
    return '%s%d_%02d_0' % (BUST_PREFIX, hid, max(named, 1))


def card_key(hero_id, seq: int = 1, has_bond: bool = True) -> str:
    """卡面立绘资源名：UT_Hero_Card_<角色ID>[ _Max | _01 | _02 ... ]。"""
    hid = int(hero_id or 0)
    s = int(seq or 1)
    if s <= 1:
        return '%s_%d' % (CARD_PREFIX, hid)
    if s == 2 and has_bond:
        return '%s_%d_Max' % (CARD_PREFIX, hid)
    return '%s_%d_%02d' % (CARD_PREFIX, hid, max(s - (2 if has_bond else 1), 1))


def _render(key: str, bundle: str, width: int):
    """从一个资源包里取出指定名字的贴图 → PNG（按 key 缓存）。"""
    out = busts_dir() / (key + '.png')
    try:
        if out.exists() and out.stat().st_size > 0:
            return out
    except OSError:
        pass
    path = _bundle_path_map().get(Path(bundle).name)
    if not path:
        return None
    try:
        import UnityPy
        from PIL import Image
        env = UnityPy.load(path)
        for name, d in bundle_textures(env):
            if name != key:
                continue
            im = d.image
            if im is None:
                continue
            if im.width > width:
                im = im.resize((width, round(im.height * width / im.width)), Image.LANCZOS)
            out.parent.mkdir(parents=True, exist_ok=True)
            tmp = out.with_name(out.name + '.tmp')
            im.save(tmp, format='PNG')
            os.replace(tmp, out)
            return out
    except Exception:
        pass
    return None


def _pick(m, key, *fallbacks):
    """在索引里挑一个存在的键（先精确，再回退）。"""
    for k in (key, *fallbacks):
        if k and k in m:
            return k
    return None


def _bonded(m, prefix, hid) -> bool:
    """索引里有没有这一档变体（_Max / _Max_0 / _Max_1 / _Max_2 …）。

    实测命名并不统一：ProfilePhoto 是 `_Max`，Bust 是 `_Max_0/_1`，
    Card 在 Z3000 这一类上是 `_Max_2`。只认精确 `_Max` 会漏判，
    漏判会让「羁绊」错拿到 `_01`（名皮）、后面的名皮再整体错位。
    """
    head = '%s_%d_Max' % (prefix.rstrip('_'), int(hid or 0))
    if any(k == head or k.startswith(head + '_') for k in m):
        return True
    # 快速索引可能是部分的（例如某个 CG 包名对不上 catalog），
    # 此时不能因为 map 里暂时没有 _Max 就把整只角色的槽位算错。
    try:
        cat = catalog_resolve(find_cache())
        if any(k == head or k.startswith(head + '_') for k in cat):
            return True
    except Exception:
        pass
    return False


def bust_png(hero_id, seq: int = 1, width: int = BUST_WIDTH, variant: int = 0):
    """进战 CG：每个皮肤两张（_0 / _1），variant 选哪张。

    只有在「初始皮肤」才允许回退到初始 bust；名皮/羁绊缺图时返回 None，
    否则会把初始皮肤的 CG 当成这套皮肤的 CG（117_04 就是这样重复显示了两张初始图）。
    """
    m = (_load_bust_index().get('map') or {})
    hid = int(hero_id or 0)
    has_bond = _bonded(m, BUST_PREFIX, hid)
    base = bust_key(hid, seq, has_bond)
    stem, _, tail = base.rpartition('_')          # ..._01 + '0'
    alt = stem + '_1'
    order = (base, alt) if variant == 0 else (alt, base)
    key = _pick(m, *order)
    if not key and int(seq or 1) <= 1:
        key = _pick(m, '%s%d_0' % (BUST_PREFIX, hid))
    if not key:
        return None
    return _render(key, m[key], width)


def card_png(hero_id, seq: int = 1, width: int = CARD_WIDTH):
    """角色卡面立绘：优先精确的皮肤卡，再回退初始卡。"""
    m = (_load_bust_index().get('map') or {})
    hid = int(hero_id or 0)
    has_bond = _bonded(m, CARD_PREFIX, hid)
    base = '%s_%d' % (CARD_PREFIX, hid)
    s_ = max(int(seq or 1), 1)
    if s_ <= 1:
        cands = [base]
    elif s_ == 2 and has_bond:
        cands = [base + '_Max', base + '_Max_0', base + '_Max_1',
                 base + '_Max_2', base + '_Max_3']
    else:
        n = max(s_ - (2 if has_bond else 1), 1)
        cands = ['%s_%02d' % (base, n), '%s_%d' % (base, n)]
    key = _pick(m, *cands, base)                   # 都找不到才退初始卡面
    if not key:
        return None
    return _render(key, m[key], width)


def skin_keys(hero_id, seq: int = 1) -> dict:
    """这套皮肤对应的三个资源名（用于按需补扫缺失资源）。"""
    m = (_load_bust_index().get('map') or {})
    hid = int(hero_id or 0)
    card_has = _bonded(m, CARD_PREFIX, hid)
    bust_has = _bonded(m, BUST_PREFIX, hid)
    base = bust_key(hid, seq, bust_has)
    return {'card': card_key(hid, seq, card_has),
            'cg0': base,
            'cg1': base.rpartition('_')[0] + '_1'}


def skin_art(hero_id, seq: int = 1) -> dict:
    """一套皮肤的完整物料：左立绘 + 右两张进战 CG。返回 {card, cg0, cg1}（路径）。

    名皮缺 bust 时 cg0/cg1 为 None（不再回退成初始皮肤的图）；
    同一套皮肤只有一张变体时 cg1 置 None，避免界面里出现两张一模一样的 CG。
    """
    card = card_png(hero_id, seq)
    cg0 = bust_png(hero_id, seq, variant=0)
    cg1 = bust_png(hero_id, seq, variant=1)
    if cg1 and cg0 and cg1 == cg0:
        cg1 = None
    return {'card': card, 'cg0': cg0, 'cg1': cg1}
