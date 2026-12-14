# -*- coding: utf-8 -*-
"""从「本机游戏资源包」实时提取小人（chibi）动画，不再依赖事先导出的 GIF。

原理（实测 Unity 资源结构）：
  · 每个角色皮肤是一个独立 bundle，里面按动作分贴图：
        Texture2D  Idle-001 / Fight-attack-001 …
        Sprite     Idle_00000 / Idle_00001 …（帧号即顺序）
        AnimationClip  Idle / Fight-attack …
  · 只要把某个动作的 Sprite 按名字里的帧号排序，逐帧贴回透明画布，
    就能还原成 GIF —— 不需要 Unity 运行时。

皮肤 → 资源包变体的对应（跟游戏里的槽位一致）：
    槽 1 = 初始皮肤  → 变体 ''
    槽 2 = 羁绊皮肤  → 变体 'Max'
    槽 3 = 第 1 套名皮 → '01'，槽 4 → '02' …
资源包用 `Hero<id>_<变体>_PC` 这种资源名标识，索引缓存在 userdata/chibi_index.json。

**不写死路径**：游戏安装位置与热更新缓存都由 astral/gameart.py 现找。
"""
from __future__ import annotations

import json
import mmap
import re
import threading
import time
from pathlib import Path

from . import gameart, heavy, paths

CACHE = paths.DATA_DIR / 'chibi5'   # v5: 全局调色板，修复逐帧量化造成的颜色闪烁
# 单个动作最多保留多少帧。120 帧能覆盖 4 秒内的 30fps 动作（攻击类常见 107 帧），
# 之前是 32，60 帧的动作会被隔帧抽成 30 帧，播起来只有 15fps。
MAX_FRAMES = 120
# 输出宽度对齐当年导出的 GIF（720 宽）。原生 375px 直接放大显示会有明显
# 阶梯边，先在高分辨率画布上合成再二值化，轮廓会顺很多。
TARGET_W = 720
INDEX = paths.DATA_DIR / 'chibi_index.json'
DEEP = paths.DATA_DIR / 'chibi_deep.json'
# 深度扫描过的候选包清单（含未命中的包）。只扫描新包/变化包，
# 否则每次启动都要把上千个 ≥1.5MB 的包重新 UnityPy 解析一遍。
DEEP_SEEN = paths.DATA_DIR / 'chibi_deep_seen.json'
# 实测完整小人包最小约 20MB；小于 18MB 的多是配置/头像包，深扫它们纯浪费时间。
MIN_DEEP_SIZE = 18_000_000

# 资源包内部的角色标识（实测有四种写法）：
#   Hero101_PC / Hero101_01_PC / Hero101_Max_PC / Hero101_Controller / Hero111（墨影这种裸名）
# 结尾用负向前瞻挡掉 Hero_111P（立绘）、Hero111G 之类的近似名。
_PC_RE = re.compile(rb'Hero_?(\d{3,4})(?:_(Max|\d{2}))?(?:_(?:PC|Controller))?(?![0-9A-Za-z])')
# 这些不是“动作”，是特效/背景，演出中心不列
_SKIP_RE = re.compile(r'(?i)(vfx|effect|_bg$)')

_lock = threading.Lock()
_state = None          # {'files': {path: mtime}, 'entries': [...]}
_idx_map = None        # {(hid, variant): Path}


# ── 皮肤 → 变体 ────────────────────────────────────────────
def variant_of(seq) -> str:
    """槽位号 → 资源包变体后缀。"""
    try:
        s = int(seq or 1)
    except Exception:
        s = 1
    if s <= 1:
        return ''
    if s == 2:
        return 'Max'
    return '%02d' % (s - 2)


def _skins():
    """读取内置皮肤表 {角色名: {皮肤名: 槽位}}。"""
    out = {}
    try:
        d = json.loads(paths.asset('assets', 'data', 'skins_live.json').read_text(encoding='utf-8'))
        for hid, rec in (d.get('chars') or {}).items():
            slots = rec.get('slots') or {}
            out[rec.get('name', '')] = {v: int(k) for k, v in slots.items()}
    except Exception:
        pass
    return out


def locate(hero, skin):
    """(角色名, 皮肤名) → (hid, 变体)；找不到返回 (0, '')。"""
    try:
        d = json.loads(paths.asset('assets', 'data', 'skins_live.json').read_text(encoding='utf-8'))
        for hid, rec in (d.get('chars') or {}).items():
            if rec.get('name') != hero:
                continue
            for k, v in (rec.get('slots') or {}).items():
                if v == skin:
                    return int(hid), variant_of(int(k))
    except Exception:
        pass
    # 新版本皮肤可能只进了运行时 heroes.json，内置 skins_live 还没跟上。
    # heroes.json 的 skins 是「名皮」顺序：第 1 个 = 槽 3，第 2 个 = 槽 4 …
    for p in (paths.DATA_DIR / 'game_live' / 'heroes.json',
              paths.asset('assets', 'data', 'heroes.json')):
        try:
            data = json.loads(Path(p).read_text(encoding='utf-8'))
        except Exception:
            continue
        for rec in (data if isinstance(data, list) else data.values()):
            if not isinstance(rec, dict) or rec.get('name') != hero:
                continue
            hid = int(rec.get('id') or 0)
            if skin in ('初始皮肤', '初始'):
                return hid, ''
            if skin in ('羁绊皮肤', '羁绊'):
                return hid, 'Max'
            skins = rec.get('skins') or []
            if skin in skins:
                return hid, variant_of(3 + skins.index(skin))
    return 0, ''


# ── 资源包索引 ─────────────────────────────────────────────
def _load_state():
    global _state
    if _state is not None:
        return _state
    try:
        d = json.loads(INDEX.read_text(encoding='utf-8'))
        if isinstance(d, dict) and isinstance(d.get('files'), dict):
            _state = d
        else:
            _state = {'files': {}, 'entries': []}
    except Exception:
        _state = {'files': {}, 'entries': []}
    return _state


def _save_state(st):
    try:
        INDEX.parent.mkdir(parents=True, exist_ok=True)
        INDEX.write_text(json.dumps(st, ensure_ascii=False), encoding='utf-8')
    except Exception:
        pass


def _scan_one(p: Path):
    """返回这篇文章里出现的 [(hid, variant)] —— 用 mmap + 正则，不复制整包。"""
    out = []
    try:
        with open(p, 'rb') as f:
            try:
                mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
            except ValueError:      # 空文件
                return out
            try:
                for m in _PC_RE.finditer(mm):
                    hid = int(m.group(1))
                    var = (m.group(2) or b'').decode()
                    item = (hid, var)
                    if item not in out:
                        out.append(item)
            finally:
                mm.close()
    except OSError:
        pass
    return out


def _catalog_bundle_files():
    """catalog 里的 Hero 键 → 真正需要解析的包，避免每次枚举九千个资源包。

    catalog 的 Hero 键包含 ``Hero123_03_Walk_PC`` 这类资源名；只拿这些键指向的
    包，仍用 _scan_one 读取包内 Hero 名。catalog 不可用时退回旧的全量列表。
    """
    try:
        cat = gameart.catalog_resolve(prefixes=('Hero',))
        by_name = gameart._bundle_path_map()
        seen = {}
        for name, bundle in cat.items():
            if not _PC_RE.search(str(name).encode()):
                continue
            path = by_name.get(str(bundle))
            if not path:
                continue
            q = Path(path)
            try:
                if q.is_file():
                    seen[str(q)] = q.stat().st_mtime
            except OSError:
                pass
        if seen:
            return sorted(((Path(k), mt) for k, mt in seen.items()), key=lambda x: x[1])
    except Exception:
        pass
    return gameart.bundle_files(gameart.find_cache(), gameart.find_installs())


def build_index(progress=None, budget_s=None):
    """从 catalog 的 Hero 候选包建 (hid, 变体) → 包 的映射（增量：只扫新包）。"""
    global _idx_map
    st = _load_state()
    if st.get('v') != 4:        # 规则升级：旧索引重扫一遍
        st = {'v': 4, 'files': {}, 'entries': []}
    files = _catalog_bundle_files()
    t0 = time.time()
    changed = False
    for i, (p, mt) in enumerate(files):
        heavy.yield_slice()         # 立绘/头像在扫时降速让路，但别停下
        key = str(p)
        if st['files'].get(key) == mt:
            continue
        if budget_s and time.time() - t0 > budget_s:
            break
        found = _scan_one(p)
        st['entries'] = [e for e in st['entries'] if e.get('path') != key]
        for hid, var in found:
            st['entries'].append({'path': key, 'mtime': mt, 'hid': hid, 'variant': var})
        st['files'][key] = mt
        changed = True
        if progress and i % 25 == 0:
            try:
                progress(i, len(files))
            except Exception:
                pass
    # 清掉已不存在的包
    alive = {str(p) for p, _ in files}
    dead = [k for k in st['files'] if k not in alive]
    for k in dead:
        st['files'].pop(k, None)
        st['entries'] = [e for e in st['entries'] if e.get('path') != k]
        changed = True
    if changed:
        _save_state(st)
    # 同一个 (角色, 皮肤) 可能命中多个包（预置包 / 热更包 / prefab 包），全部留下按体积降序
    m = {}
    for e in st['entries']:
        if not e.get('path'):
            continue
        p = Path(e['path'])
        if not p.is_file():
            continue
        key = (int(e['hid']), e.get('variant') or '')
        m.setdefault(key, []).append(p)
    for key in m:
        m[key].sort(key=lambda q: q.stat().st_size if q.is_file() else 0, reverse=True)
    # 深度索引（真解析出来的）优先，裸字节命中的当备选
    for key, dp in _load_deep().items():
        m[key] = [dp] + [q for q in m.get(key, []) if q != dp]
    _idx_map = m
    return m


# ── 深度索引：冷包名字被压缩时，裸字节搜不到，只能真解析 ──────────
_HERO_NAME_RE = re.compile(r'^Hero_?(\d{3,4})(?:_(Max|\d{2}))?(?:_(?:PC|Controller))?$')


def _load_deep():
    try:
        data = json.loads(DEEP.read_text(encoding='utf-8'))
    except Exception:
        return {}
    out = {}
    for d in data:
        p = Path(d.get('path') or '')
        if p.is_file():
            out[(int(d['hid']), d.get('variant') or '')] = p
    return out


def _deep_seen():
    """已深度扫描过的候选包：{path: [size, mtime]} + 当时的安装指纹。"""
    try:
        d = json.loads(DEEP_SEEN.read_text(encoding='utf-8'))
        if isinstance(d, dict) and isinstance(d.get('files'), dict):
            return d
    except Exception:
        pass
    return {'sig': '', 'files': {}}


def _deep_stale():
    """DEEP 不存在、或客户端资源包集合变化时，需要补做深度扫描。"""
    if not DEEP.exists() or not DEEP_SEEN.exists():
        return True
    try:
        sig = gameart.install_sig()
    except Exception:
        return True
    prev = _deep_seen().get('sig') or []
    return tuple(prev) != tuple(sig)


def deep_scan(progress=None):
    """解析 catalog Hero 候选里 ≥18MB 的资源包，找真正的 chibi 包（含 3 个以上 AnimationClip）。

    为什么需要：Steam 冷包是压缩的，`Hero111` 这类资源名在裸字节里看不见；
    只有加载后读对象名才认得出。实测 857 个包约 4 分钟，结果落盘复用。
    小于 18MB 的包只记 seen、不做 UnityPy 解析（实测完整小人包最小约 20MB）。

    现在是增量式的：`chibi_deep_seen.json` 记录每个候选包的 (size, mtime)，
    只解析新包/变化包；游戏更新后新增的压缩包也能自动补进来。
    """
    try:
        import UnityPy
    except Exception:
        return {}
    files = []
    dedupe = set()
    # 只深扫 catalog 里 Hero 键指向的候选包；旧版会枚举九千多个包，冷启动很慢。
    for p, _mt in _catalog_bundle_files():
        try:
            st = p.stat()
        except OSError:
            continue
        k = (p.name, st.st_size)
        if k in dedupe:
            continue
        dedupe.add(k)
        if st.st_size >= 1_500_000:
            files.append((p, st.st_size, st.st_mtime))
    # 先收集已有深度结果；未变化的包直接复用，不再 UnityPy.load
    out = {}
    try:
        for d in json.loads(DEEP.read_text(encoding='utf-8')):
            p = Path(d.get('path') or '')
            if p.is_file():
                out[(int(d['hid']), d.get('variant') or '')] = d
    except Exception:
        pass
    meta = _deep_seen()
    seen = meta.get('files') or {}
    for i, (p, sz, mt) in enumerate(files, 1):
        heavy.yield_slice()         # 同上：用户任务优先，但保持推进
        key = str(p)
        if seen.get(key) == [sz, mt]:
            continue
        # 小包不可能是完整小人包：直接记 seen，避免首次启动深扫上千个配置包。
        if sz < MIN_DEEP_SIZE:
            seen[key] = [sz, mt]
            continue
        # 这个包以前命中过、但内容变了：旧结果先删掉
        for k, v in list(out.items()):
            if str(v.get('path') or '') == key:
                out.pop(k, None)
        try:
            env = UnityPy.load(str(p))
            clips = 0
            ids = set()
            for o in env.objects:
                if o.type.name == 'AnimationClip':
                    clips += 1
                try:
                    nm = o.peek_name()
                except Exception:
                    continue
                if nm:
                    mm = _HERO_NAME_RE.match(nm.strip())
                    if mm:
                        ids.add((int(mm.group(1)), mm.group(2) or ''))
            if clips >= 3:
                for sk in ids:
                    cur = out.get(sk)
                    if not cur or sz > cur['size']:
                        out[sk] = {'hid': sk[0], 'variant': sk[1],
                                   'path': str(p), 'size': sz, 'clips': clips}
        except Exception:
            pass
        seen[key] = [sz, mt]
        if progress and i % 20 == 0:
            try:
                progress(i, len(files))
            except Exception:
                pass
    # 清掉已经不存在的包，避免索引指向旧缓存
    alive = {str(p) for p, _, _ in files}
    for k in list(seen):
        if k not in alive:
            seen.pop(k, None)
    for k, v in list(out.items()):
        if not Path(v.get('path') or '').is_file():
            out.pop(k, None)
    try:
        DEEP.write_text(json.dumps(list(out.values()), ensure_ascii=False, indent=1), encoding='utf-8')
        DEEP_SEEN.write_text(json.dumps({'sig': gameart.install_sig(), 'files': seen},
                                        ensure_ascii=False), encoding='utf-8')
    except OSError:
        pass
    return {(k[0], k[1]): Path(v['path']) for k, v in out.items()}


def index():
    if _idx_map is None:
        build_index()
    return _idx_map


def cached_index():
    """只读磁盘上已有的索引（不扫包、不阻塞请求）。没有/版本旧就返回 None。"""
    global _idx_map
    if _idx_map is not None:
        return _idx_map
    _load_state()
    st = _state or {}
    if st.get('v') != 4:
        return None
    m = {}
    for e in st.get('entries') or []:
        pth = e.get('path')
        if pth and Path(pth).is_file():
            m.setdefault((int(e['hid']), e.get('variant') or ''), []).append(Path(pth))
    for key in m:
        m[key].sort(key=lambda q: q.stat().st_size if q.is_file() else 0, reverse=True)
    for key, dp in _load_deep().items():
        m[key] = [dp] + [q for q in m.get(key, []) if q != dp]
    if m:
        _idx_map = m
    return m or None


def bundle_for(hid, variant=''):
    """返回这套皮肤真正带动作的包：同键可能有多个候选，挑第一个含 AnimationClip 的。"""
    key = (int(hid), variant or '')
    v = index().get(key)
    if not v:
        return None
    if isinstance(v, Path):
        return v
    try:
        import UnityPy
    except Exception:
        return v[0]
    for p in v:
        try:
            env = UnityPy.load(str(p))
            if any(o.type.name == 'AnimationClip' for o in env.objects):
                _idx_map[key] = p          # 记住命中，后面不再试
                return p
        except Exception:
            continue
    return v[0]


def has_any(hid):
    pre = {}
    for (h, v) in index():
        if h == int(hid):
            pre[v] = True
    return pre


# ── 读包：动作清单 ─────────────────────────────────────────
def _action_aliases(name):
    """动作名规范化 + 官方资源里的拼写别名。"""
    t = (name or '').replace('-', '').replace('_', '').lower()
    out = {t}
    # 官方资源里同一动作存在英式/美式拼写：Fight-idle-defense / Fight-idle-defence
    if 'defense' in t:
        out.add(t.replace('defense', 'defence'))
    if 'defence' in t:
        out.add(t.replace('defence', 'defense'))
    if t == 'electricshock':
        out.add('elecitricshock')
        out.add('elecitricshoc')      # 部分皮肤 Sprite 少了末尾 k：Elecitricshoc
    # 官方有些动作带两位编号、Sprite 却写单位数：Idle-02 / Idle2、Talent-02 / Talent2。
    m = re.search(r'0(\d)$', t)
    if m:
        out.add(t[:m.start()] + m.group(1))
    # 少数皮肤的展示动作只有 Show2 的 Sprite。
    if t == 'show':
        out.add('show2')
    return out


def anims(hid, variant=''):
    """这套皮肤有哪些动作（来自包里的 AnimationClip 名）。"""
    p = bundle_for(hid, variant)
    if not p:
        return []
    try:
        import UnityPy
    except Exception:
        return []
    clips, sprite_bases = [], {}
    try:
        env = UnityPy.load(str(p))
        for o in env.objects:
            try:
                if o.type.name == 'Sprite':
                    nm = o.read().m_Name or ''
                    base, sep, tail = nm.rpartition('_')
                    if sep and tail.isdigit():
                        key = base.replace('-', '').replace('_', '').lower()
                        sprite_bases.setdefault(key, base)
                elif o.type.name == 'AnimationClip':
                    nm = o.read().m_Name
                    if nm and not _SKIP_RE.search(nm):
                        clips.append(nm)
            except Exception:
                continue
    except Exception:
        return []
    names, covered = [], set()
    for nm in clips:
        # 只列真的能从 Sprite 生成帧的动作；没有 Sprite 的 clip 点了也只会一直失败。
        aliases = _action_aliases(nm)
        if aliases.isdisjoint(sprite_bases):
            continue
        if nm not in names:
            names.append(nm)
        covered |= aliases
    # 有些动作只有 Sprite、没有同名 AnimationClip（例如 115_02 的 Fight-attack2、
    # 114_02 的 Fight-attack / Fight-attack-b，以及只能由 Talent/Talent-03 生成的表演动作）。
    # 以前按 clip 反查 Sprite 会把它们全部漏掉；这里把没被命中的 Sprite 动作补回来。
    for key, base in sorted(sprite_bases.items()):
        if key in covered or _SKIP_RE.search(base):
            continue
        names.append(base)
    return names


# ── 渲染一帧序列 → GIF ────────────────────────────────────
def _cache_dir(hid, variant):
    return CACHE / ('%s_%s' % (hid, variant or 'base'))


def gif_path(hid, variant, anim):
    return _cache_dir(hid, variant) / (anim + '.gif')


def _frames(p, anim, progress=None):
    """把某个动作的 Sprite 切出来，按帧号排序；按 pivot 对齐到同一张画布。"""
    import UnityPy
    env = UnityPy.load(str(p))
    # 新皮肤的 Sprite 名不一定和 AnimationClip 完全同名：
    #   动画 Fight-idle-attack → Sprite Fight-Idle-Attack
    #   动画 Electricshock    → Sprite Elecitricshock（官方拼写错误）
    # 先按规范化后的动作名匹配，再保留原始帧号。
    target = (anim or '').replace('-', '').replace('_', '').lower()
    aliases = _action_aliases(anim)
    pref = anim + '_'
    sprites = []
    for o in env.objects:
        if o.type.name != 'Sprite':
            continue
        try:
            d = o.read()
        except Exception:
            continue
        nm = d.m_Name or ''
        base, sep, tail = nm.rpartition('_')
        if not sep or not tail.isdigit():
            continue
        norm = base.replace('-', '').replace('_', '').lower()
        if nm.startswith(pref) or norm in aliases:
            sprites.append((int(tail), d))
    if not sprites:
        return [], 1, 0.0
    sprites.sort(key=lambda x: x[0])
    # 源帧率：抽帧后每一帧要按 step 拉长停留时间，否则 GIF 会「快进」
    rate = 0.0
    try:
        for o in env.objects:
            if o.type.name != 'AnimationClip':
                continue
            d = o.read()
            if (getattr(d, 'm_Name', '') or '') == anim:
                rate = float(getattr(d, 'm_SampleRate', 0) or 0)
                break
    except Exception:
        rate = 0.0
    if not (rate and 0 < rate <= 120):
        rate = 30.0
    # 抽帧：GIF 是循环播放的，帧太多只是拖慢生成；最多取 MAX_FRAMES 帧
    step = 1
    if len(sprites) > MAX_FRAMES:
        step = (len(sprites) + MAX_FRAMES - 1) // MAX_FRAMES
        sprites = sprites[::step]
    total = len(sprites)
    if progress:
        progress('decode', 0, total)
    out = []
    for idx, (no, d) in enumerate(sprites):
        try:
            im = d.image
        except Exception:
            im = None
        if im is not None:
            piv = getattr(d, 'm_Pivot', None)
            px = float(getattr(piv, 'x', 0.5)) if piv is not None else 0.5
            py = float(getattr(piv, 'y', 0.0)) if piv is not None else 0.0
            out.append((im.convert('RGBA'), px, py, no))
        if progress:
            progress('decode', idx + 1, total)
    return out, step, rate


def _compose(frames, progress=None):
    """所有帧按 pivot 对齐，裁到同一画布。"""
    if not frames:
        return []
    w0, h0 = frames[0][0].size
    ax, ay = w0 * frames[0][1], h0 * (1.0 - frames[0][2])
    placed = []
    minx = miny = 10 ** 9
    maxx = maxy = -10 ** 9
    for im, px, py, no in frames:
        x = int(round(ax - im.width * px))
        y = int(round(ay - im.height * (1.0 - py)))
        placed.append((im, x, y, no))
        minx, miny = min(minx, x), min(miny, y)
        maxx, maxy = max(maxx, x + im.width), max(maxy, y + im.height)
    # 先在原生画布上对齐，再统一缩放到 720 宽：导出素材就是这个宽度，
    # 直接放大原生小图会有明显阶梯边，先放大再二值化轮廓更顺。
    cw0, ch0 = maxx - minx, maxy - miny
    scale = max(0.01, float(TARGET_W) / max(1, cw0))
    cw, ch = max(1, int(round(cw0 * scale))), max(1, int(round(ch0 * scale)))
    out = []
    from PIL import Image
    total = len(placed)
    if progress:
        progress('compose', 0, total)
    for idx, (im, x, y, no) in enumerate(placed):
        canvas = Image.new('RGBA', (cw0, ch0), (0, 0, 0, 0))
        canvas.alpha_composite(im, (x - minx, y - miny))
        if (cw, ch) != (cw0, ch0):
            # 预乘 Alpha 缩放，避免透明区 RGB 在边缘拖出黑边/白边
            canvas = canvas.convert('RGBa').resize((cw, ch), Image.LANCZOS).convert('RGBA')
        # 边缘二值化：GIF 没有半透明，缩放产生的 alpha 1~90 的杂边会被量化成脏色块
        a = canvas.getchannel('A').point(lambda v: 255 if v >= 110 else 0)
        canvas.putalpha(a)
        out.append((canvas, no))
        if progress:
            progress('compose', idx + 1, total)
    return out


_GEN = {}


def _gen_note(key, phase, done=0, total=1):
    if phase == 'decode':
        pct = 5 + 45.0 * done / max(1, total)
    elif phase == 'compose':
        pct = 50 + 40.0 * done / max(1, total)
    elif phase == 'save':
        pct = 95
    elif phase == 'done':
        pct = 100
    else:
        pct = 0
    _GEN[key] = {'active': phase not in ('done', 'error'), 'phase': phase,
                 'done': int(done), 'total': int(total), 'pct': int(round(pct))}


def gen_status(hid, variant, anim):
    """某个动作当前的生成进度；已缓存时直接返回 100%。"""
    key = (int(hid), variant or '', anim)
    st = _GEN.get(key)
    if st:
        return dict(st)
    try:
        if gif_path(hid, variant, anim).is_file():
            return {'active': False, 'phase': 'done', 'done': 1, 'total': 1, 'pct': 100}
    except OSError:
        pass
    return {'active': False, 'phase': 'idle', 'done': 0, 'total': 0, 'pct': 0}


def _gif_ok(path):
    """缓存文件是否真的是一个可读 GIF；残缺文件不能因为 mtime 新就一直复用。"""
    try:
        from PIL import Image
        with Image.open(path) as im:
            return int(getattr(im, 'n_frames', 1) or 1) > 0
    except Exception:
        return False


def _global_palette_frames(frames):
    """把所有帧量化到同一张全局调色板，避免逐帧调色板造成颜色闪烁。

    Pillow 直接 save 多帧 RGBA 时，各帧可能各自量化；静止皮肤的同一像素会在
    两三个相近颜色之间跳（白发/浅色衣服上尤其像雪花）。这里先把所有帧的
    不透明像素拼成样本，生成一张 255 色全局表，第 255 号索引专用于透明。
    """
    from PIL import Image
    if not frames:
        return []
    w, h = frames[0].size
    # 取缩略图拼样，避免 120 帧 × 720 宽把内存和时间放大到不可接受；
    # 色表只需要颜色分布，不需要原始分辨率。
    scale = min(1.0, 360.0 / max(1, w))
    tw, th = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
    sample = Image.new('RGB', (tw, th * len(frames)), (0, 0, 0))
    for i, fr in enumerate(frames):
        rgb = fr.convert('RGB').resize((tw, th), Image.Resampling.BOX)
        alpha = fr.getchannel('A').resize((tw, th), Image.Resampling.BOX)
        sample.paste(rgb, (0, i * th), alpha)
    pal_img = sample.quantize(colors=255, method=Image.Quantize.MEDIANCUT,
                              dither=Image.Dither.NONE)
    raw_pal = pal_img.getpalette() or []
    palette = (raw_pal[:255 * 3] + [0, 0, 0] * 768)[:768]
    out = []
    for fr in frames:
        q = fr.convert('RGB').quantize(palette=pal_img, dither=Image.Dither.NONE)
        q.putpalette(palette)
        transparent = fr.getchannel('A').point(lambda v: 255 if v < 128 else 0)
        q.paste(255, mask=transparent)
        q.info['transparency'] = 255
        out.append(q)
    return out


def ensure_gif(hid, variant, anim, fps=24, force=False):
    """确保某动作的 GIF 已生成，返回路径；失败返回 None。

    force 只表示“这是重试”；现有 GIF 只要可读就复用，避免 Windows 上
    浏览器/播放器占用目标文件时 replace 失败。只有缺失或坏文件才重建。
    """
    p = bundle_for(hid, variant)
    if not p:
        return None
    out = gif_path(hid, variant, anim)
    key = (int(hid), variant or '', anim)
    try:
        if out.is_file() and out.stat().st_mtime >= p.stat().st_mtime and _gif_ok(out):
            _gen_note(key, 'done', 1, 1)
            return out
    except OSError:
        pass
    _gen_note(key, 'queued', 0, 1)
    try:
        with _lock:
            try:
                if out.is_file() and out.stat().st_mtime >= p.stat().st_mtime and _gif_ok(out):
                    _gen_note(key, 'done', 1, 1)
                    return out
            except OSError:
                pass
            raw, step, rate = _frames(p, anim, lambda ph, d, n: _gen_note(key, ph, d, n))
            pairs = _compose(raw, lambda ph, d, n: _gen_note(key, ph, d, n))
            if not pairs:
                _gen_note(key, 'error', 0, 1)
                return None
            frames = [c for c, _ in pairs]
            nos = [n for _, n in pairs]
            # 每帧按「帧号差值」算停留时间：动作帧号会断档（断档=保持上一帧），
            # 只按张数平均会让这类动作整体偏快。GIF 单位是 10ms，先取整。
            deltas = [max(1, nos[i + 1] - nos[i]) for i in range(len(nos) - 1)]
            if not deltas:
                deltas = [max(1, step)]
            tail = sorted(deltas)[len(deltas) // 2]
            deltas.append(tail)
            # 10ms 是 GIF 的最小单位：30fps 的 33.3ms 如果直接取整成 30ms，
            # 整段就会快 10%。用累计误差分配 30/40ms，长期平均才对得上。
            durs, target, emitted = [], 0.0, 0
            for d in deltas:
                target += 1000.0 * d / max(1.0, rate)
                q = max(20, int(round((target - emitted) / 10.0)) * 10)
                durs.append(q)
                emitted += q
            # Pillow 存 GIF 时会把「完全相同」的相邻帧合并，但不累加时长，
            # 结果就是有的动作播起来像被加速。这里先自己合并，并把时长加起来。
            try:
                import numpy as _np
                uframes, udurs = [], []
                for fr, du in zip(frames, durs):
                    arr = _np.asarray(fr)
                    if uframes and _np.array_equal(arr, _np.asarray(uframes[-1])):
                        udurs[-1] += du
                    else:
                        uframes.append(fr)
                        udurs.append(du)
                frames, durs = uframes, udurs
            except Exception:
                pass
            _gen_note(key, 'save', 0, 1)
            out.parent.mkdir(parents=True, exist_ok=True)
            tmp = out.with_suffix('.tmp.gif')
            gif_frames = _global_palette_frames(frames)
            gif_frames[0].save(str(tmp), save_all=True, append_images=gif_frames[1:],
                               duration=durs, loop=0, disposal=2, optimize=False,
                               transparency=255)
            tmp.replace(out)
        _gen_note(key, 'done', 1, 1)
    except Exception:
        _gen_note(key, 'error', 0, 1)
        raise
    return out


def ready(hid, variant=''):
    return bundle_for(hid, variant) is not None


# ── 后台：建索引 + 预生成（方案 2）────────────────────────
import queue as _queue

_ANIM_CACHE = {}
_pre_q = _queue.Queue()
_pre_thread = None
_idx_thread = None
_status = {'building': False, 'done': 0, 'total': 0, 'phase': ''}
_last_sig = None


def status():
    return {
        'ready': _idx_map is not None,
        'building': _status['building'],
        'done': _status['done'],
        'total': _status['total'],
        'cached': len(list(CACHE.glob('*/*.gif'))) if CACHE.is_dir() else 0,
        'started': bool(_idx_map is not None or _idx_thread is not None),
        'phase': _status.get('phase') or '',
    }


def start_index():
    """后台建索引（只扫 catalog Hero 候选包，别卡住界面）。

    每次启动/进入演出中心都会做一次增量检查：旧索引已存在也要看客户端是否
    新增了资源包，否则新皮肤、新角色会永远停在「没找到」。
    """
    global _idx_thread, _last_sig
    if _idx_thread and _idx_thread.is_alive():
        return
    try:
        sig = gameart.install_sig()
    except Exception:
        sig = None
    # 索引已就绪、客户端指纹没变、深度索引也没过期才跳过。
    if _idx_map is not None and sig is not None and _last_sig == sig and not _deep_stale():
        return

    def run():
        _status['building'] = True
        _status['phase'] = 'deep'
        try:
            if _deep_stale():
                deep_scan(progress=lambda i, n: _status.update(done=i, total=n))
            _status['phase'] = 'index'
            build_index(progress=lambda i, n: _status.update(done=i, total=n))
            _last_sig = sig
        except Exception:
            pass
        finally:
            _status['building'] = False
            _status['done'] = _status['total']
            _status['phase'] = ''
    _idx_thread = threading.Thread(target=run, name='chibi-index', daemon=True)
    _idx_thread.start()


def anims_cached(hid, variant=''):
    p = bundle_for(hid, variant)
    if not p:
        return []
    key = (int(hid), variant or '', p.stat().st_mtime)
    if key not in _ANIM_CACHE:
        _ANIM_CACHE[key] = anims(hid, variant)
    return _ANIM_CACHE[key]


def _pre_worker():
    while True:
        hid, variant, anim = _pre_q.get()
        try:
            ensure_gif(hid, variant, anim)
        except Exception:
            pass
        finally:
            _pre_q.task_done()


def prefetch(hid, variant, names):
    """把整套动作排队生成；已经有的会直接跳过。"""
    global _pre_thread
    if _pre_thread is None or not _pre_thread.is_alive():
        _pre_thread = threading.Thread(target=_pre_worker, name='chibi-prefetch', daemon=True)
        _pre_thread.start()
    for n in names:
        out = gif_path(hid, variant, n)
        try:
            p = bundle_for(hid, variant)
            if out.is_file() and p and out.stat().st_mtime >= p.stat().st_mtime:
                continue
        except OSError:
            pass
        _pre_q.put((hid, variant, n))
