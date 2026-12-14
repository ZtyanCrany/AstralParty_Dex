"""按游戏里的 Unity Timeline 拼完整战斗动画。

不再靠 GIF 空白段猜：Timeline 的 Animation Track 给出小人片段和总时长，
Play Video Track 给出 VFight 的起点/时长，PlayVideoClip.VideoConfigId 通过
Video 表映射到资源名。
"""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
from pathlib import Path

from PIL import Image

from . import chibi

ROOT = Path(__file__).resolve().parent.parent
TEXTS = ROOT / 'assets' / 'data' / 'game_texts.json'
FIGHT_DIR = ROOT / '导出' / '战斗演出'
COMPLETE_DIR = ROOT / '导出' / '完整战斗'
W, H = 720, 405
FPS = 25


def video_table():
    d = json.load(open(TEXTS, encoding='utf-8'))
    return (d.get('tables') or {}).get('Video') or {}


def video_files():
    """资源名 → 导出目录里的 演出.mp4（说明.txt 里记了键）。"""
    out = {}
    for d in FIGHT_DIR.iterdir() if FIGHT_DIR.is_dir() else []:
        if not d.is_dir():
            continue
        txt = d / '说明.txt'
        mp4 = d / '演出.mp4'
        if not mp4.is_file() or not txt.is_file():
            continue
        try:
            s = txt.read_text(encoding='utf-8', errors='ignore')
        except OSError:
            continue
        m = re.search(r'键[：:]\s*(\S+)', s)
        if m:
            out[m.group(1).strip().lower()] = mp4
    return out


def _resolve(objs, pid):
    return objs.get(pid) or objs.get(pid - (1 << 64)) or objs.get(pid + (1 << 64))


def timelines(bundle_path):
    """读一个 bundle 里所有带 Video 轨的 Timeline。"""
    import UnityPy
    env = UnityPy.load(str(bundle_path))
    objs = {o.path_id: o for o in env.objects}
    out = []
    for o in env.objects:
        try:
            tt = o.read_typetree()
        except Exception:
            continue
        if 'm_Tracks' not in tt:
            continue
        rec = {'name': tt.get('m_Name', ''), 'anim': None, 'anim_start': 0.0,
               'anim_dur': None, 'video_id': None, 'video_start': None,
               'video_dur': None, 'bg_video_id': None, 'bg_video_start': None,
               'bg_video_dur': None, 'tracks': [], 'shows': []}
        for tr in tt.get('m_Tracks') or []:
            t = _resolve(objs, tr.get('m_PathID'))
            if not t:
                continue
            try:
                t2 = t.read_typetree()
            except Exception:
                continue
            tname = t2.get('m_Name', '')
            clips = t2.get('m_Clips') or []
            rec['tracks'].append(tname)
            if tname == 'Animation Track' and clips:
                c = clips[0]
                a = _resolve(objs, (c.get('m_Asset') or {}).get('m_PathID'))
                if a:
                    try:
                        a2 = a.read_typetree()
                        rec['anim'] = (a2.get('m_Name') or '').replace('AnimationPlayableAsset of ', '')
                    except Exception:
                        pass
                rec['anim_start'] = float(c.get('m_Start') or 0)
                rec['anim_dur'] = float(c.get('m_Duration') or 0)
            elif tname in ('Play Video Track', 'Play BG Video Track') and clips:
                c = clips[0]
                a = _resolve(objs, (c.get('m_Asset') or {}).get('m_PathID'))
                is_bg = tname == 'Play BG Video Track'
                if is_bg:
                    rec['bg_video_start'] = float(c.get('m_Start') or 0)
                    rec['bg_video_dur'] = float(c.get('m_Duration') or 0)
                else:
                    rec['video_start'] = float(c.get('m_Start') or 0)
                    rec['video_dur'] = float(c.get('m_Duration') or 0)
                if a:
                    try:
                        a2 = a.read_typetree()
                        vid = (a2.get('template') or {}).get('VideoConfigId')
                        if is_bg:
                            rec['bg_video_id'] = vid
                        else:
                            rec['video_id'] = vid
                    except Exception:
                        pass
            elif tname.startswith('Battle Show Control Track'):
                for c in clips:
                    a = _resolve(objs, (c.get('m_Asset') or {}).get('m_PathID'))
                    if not a:
                        continue
                    try:
                        a2 = a.read_typetree()
                    except Exception:
                        continue
                    pref = _resolve(objs, ((a2.get('template') or {}).get('prefabGameObject') or {}).get('m_PathID'))
                    pname = None
                    if pref:
                        try:
                            pname = pref.read().m_Name
                        except Exception:
                            pname = None
                    rec['shows'].append({'prefab': pname,
                                         'start': float(c.get('m_Start') or 0),
                                         'dur': float(c.get('m_Duration') or 0)})
        if any(rec.get(k) is not None for k in
               ('video_id', 'video_start', 'bg_video_id', 'bg_video_start')):
            out.append(rec)
    return out


def pick_sprite_anim(hid, variant, clip, dur):
    """Timeline 的片段名不一定等于 Sprite 前缀（Fight-attack-hard → Fight-attack2）。"""
    base = ['Fight-attack', 'Fight-attack2', 'Fight-attack-b',
            'Fight-attack-hard', 'Fight-attack-lite']
    cands = []
    if clip:
        cands.append(clip)
        if clip.endswith('-hard'):
            cands.append(clip[:-5] + '2')
            cands.append(clip[:-5] + '-b')
            cands.append(clip[:-5])
        if clip.endswith('-lite'):
            cands.append(clip[:-5])
            cands.append(clip[:-5] + '-b')
            cands.append(clip[:-5] + '2')
        cands.append(clip + '2')
        cands.append(clip + '-b')
    # 兜底：片段名和 Sprite 前缀完全对不上时，按总时长找最接近的动作
    cands.extend(base)
    seen = set()
    best = None
    for name in cands:
        if not name or name in seen:
            continue
        seen.add(name)
        try:
            raw, step, rate = chibi._frames(chibi.bundle_for(hid, variant), name)
        except Exception:
            continue
        if not raw:
            continue
        span = (raw[-1][3] + 1) / max(1.0, rate)
        err = abs(span - (dur or span))
        if best is None or err < best[0]:
            best = (err, name, raw, step, rate, span)
    return best


def _show_action(prefab):
    if not prefab:
        return None
    low = prefab.lower()
    if low.endswith('_bg'):
        return 'Fight-attack-bg'
    if 'vfx' in low or 'effect' in low:
        return 'Fight-attack-effect'
    return None


def _video_frames(mp4, tmpdir):
    tmp = Path(tmpdir)
    subprocess.run(['ffmpeg', '-y', '-v', 'error', '-i', str(mp4),
                    '-vf', 'scale=%d:%d' % (W, H), '-fps_mode', 'passthrough',
                    str(tmp / '%04d.png')], check=True)
    return sorted(tmp.glob('*.png'))


def _intro(frames):
    import numpy as np
    for i, p in enumerate(frames):
        a = np.asarray(Image.open(p).convert('L'))
        if float(a.std()) > 10.0:
            return i
    return 0


def render(hero, skin, out_dir=None, fps=FPS):
    """生成一套皮肤的完整战斗 GIF/MP4，返回信息 dict。"""
    hid, variant = chibi.locate(hero, skin)
    if not hid:
        raise RuntimeError('找不到皮肤资源：%s / %s' % (hero, skin))
    bundle = chibi.bundle_for(hid, variant)
    if not bundle:
        raise RuntimeError('找不到 bundle：%s / %s' % (hero, skin))
    vmap = video_table()
    files = video_files()
    recs = timelines(bundle)
    if not recs:
        raise RuntimeError('这套皮肤没有带 Video 轨的 Timeline')

    rec = None
    picked = None
    best_err = None
    for r in recs:
        vid = (vmap.get(str(r.get('video_id'))) if r.get('video_id') is not None else None)
        if not vid:
            vid = (vmap.get(str(r.get('bg_video_id'))) if r.get('bg_video_id') is not None else None)
        if not vid or vid.lower() not in files:
            continue
        p = pick_sprite_anim(hid, variant, r.get('anim'), r.get('anim_dur'))
        if not p:
            continue
        if best_err is None or p[0] < best_err:
            rec, picked, best_err = r, p, p[0]
    if not rec:
        raise RuntimeError('Timeline 里没有可用的 VFight / 小人片段')
    err, anim, raw, step, rate, span = picked
    fg_vid = (vmap.get(str(rec.get('video_id'))) if rec.get('video_id') is not None else None)
    bg_vid = (vmap.get(str(rec.get('bg_video_id'))) if rec.get('bg_video_id') is not None else None)
    is_bg_video = not fg_vid and bool(bg_vid)
    vid = fg_vid or bg_vid
    mp4 = files[vid.lower()]
    dur = rec.get('anim_dur') or span
    if is_bg_video:
        video_start = rec.get('bg_video_start') or 0.0
        video_dur = rec.get('bg_video_dur') or 0.0
    else:
        video_start = rec.get('video_start') or 0.0
        video_dur = rec.get('video_dur') or 0.0

    frames = chibi._compose(raw)
    by_no = {no: im for im, no in frames}
    nos = sorted(by_no)
    first = frames[0][0]
    bb = first.getbbox() or (0, 0, first.width, first.height)
    sc = H / first.height
    cw, ch = round(first.width * sc), round(first.height * sc)
    # 美咲导出成品的角色中心在画面 60.5% 处；先按这个基准，后续可按角色校准
    ox = round(W * 0.605 - ((bb[0] + bb[2]) / 2) * sc)
    n = max(1, round(dur * fps))

    # Timeline 里的 Battle Show Control Track：vfx = 特效层，_bg = 背景层。
    # 背景一旦出现就保持到结尾，特效按轨道时长播放。
    show_layers = []
    for s in rec.get('shows') or []:
        act = _show_action(s.get('prefab'))
        if not act:
            continue
        try:
            raw_l, _, rate_l = chibi._frames(bundle, act)
            pairs_l = chibi._compose(raw_l)
        except Exception:
            continue
        if not pairs_l:
            continue
        is_bg = act.endswith('-bg')
        start = float(s.get('start') or 0)
        length = float(s.get('dur') or 0)
        if is_bg:
            length = max(length, dur - start)
        show_layers.append({
            'name': act, 'bg': is_bg, 'start': start, 'dur': length, 'rate': rate_l,
            'by': {no: im for im, no in pairs_l}, 'nos': sorted(no for _, no in pairs_l),
        })

    def layer_at(layer, t):
        if t < layer['start'] or (not layer['bg'] and t >= layer['start'] + layer['dur']):
            return None
        if layer['bg']:
            pick = layer['nos'][0]
        else:
            src = (t - layer['start']) * layer['rate']
            pick = layer['nos'][0]
            for x in layer['nos']:
                if x <= src:
                    pick = x
                else:
                    break
        im = layer['by'][pick]
        if im.width != W:
            im = im.resize((W, round(im.height * W / im.width)), Image.LANCZOS)
        return im

    with tempfile.TemporaryDirectory(prefix='vf_') as td:
        vfiles = _video_frames(mp4, td)
        vframes = [Image.open(p).convert('RGBA') for p in vfiles]
        intro = _intro(vfiles)

        def chibi_at(t):
            src = t * rate
            pick = nos[0]
            for x in nos:
                if x <= src:
                    pick = x
                else:
                    break
            return by_no[pick].resize((cw, ch), Image.LANCZOS)

        ims = []
        for i in range(n):
            t = i / fps
            c = Image.new('RGBA', (W, H), (0, 0, 0, 0))
            vi = None
            if video_dur > 0 and video_start <= t < video_start + video_dur:
                vi = int((t - video_start) * 30) - intro
                vi = max(0, min(len(vframes) - 1, vi))
            if is_bg_video and vi is not None:
                c.alpha_composite(vframes[vi].resize((W, H), Image.LANCZOS))
            for layer in show_layers:
                if not layer['bg']:
                    continue
                im = layer_at(layer, t)
                if im is not None:
                    c.alpha_composite(im, (0, (H - im.height) // 2))
            c.alpha_composite(chibi_at(t), (ox, 0))
            if not is_bg_video and vi is not None:
                c.alpha_composite(vframes[vi].resize((W, H), Image.LANCZOS))
            for layer in show_layers:
                if layer['bg']:
                    continue
                im = layer_at(layer, t)
                if im is not None:
                    c.alpha_composite(im, (0, (H - im.height) // 2))
            ims.append(c)

    out_dir = Path(out_dir) if out_dir else (COMPLETE_DIR / ('%s-%s' % (hero, skin)))
    out_dir.mkdir(parents=True, exist_ok=True)
    gif = out_dir / ('%s-%s-完整战斗.gif' % (hero, skin))
    # GIF 编码器会把相邻相同帧合并；这里自己合并并把停留时间加上，
    # 否则总时长会缩短（MP4 仍保留全部帧）。
    import numpy as np
    step_ms = round(1000 / fps)
    uf, ud = [ims[0]], [step_ms]
    for im in ims[1:]:
        if np.array_equal(np.asarray(im), np.asarray(uf[-1])):
            ud[-1] += step_ms
        else:
            uf.append(im)
            ud.append(step_ms)
    uf[0].save(gif, save_all=True, append_images=uf[1:], duration=ud,
               loop=0, disposal=2, optimize=False)

    # MP4 给 2 倍尺寸、黑底
    mp4_out = out_dir / ('%s-%s-完整战斗.mp4' % (hero, skin))
    with tempfile.TemporaryDirectory(prefix='mp4_') as td:
        for i, im in enumerate(ims):
            bg = Image.new('RGB', (W * 2, H * 2), (0, 0, 0))
            bg.paste(im.convert('RGB').resize((W * 2, H * 2), Image.LANCZOS), (0, 0))
            bg.save(Path(td) / ('%04d.png' % i))
        subprocess.run(['ffmpeg', '-y', '-v', 'error', '-framerate', str(fps),
                        '-i', str(Path(td) / '%04d.png'), '-c:v', 'libx264',
                        '-pix_fmt', 'yuv420p', '-crf', '18', str(mp4_out)], check=True)

    txt = out_dir / ('%s-%s-完整战斗.txt' % (hero, skin))
    layer_desc = ', '.join(('背景:' if l['bg'] else '特效:') + l['name']
                           for l in show_layers) or '无'
    txt.write_text(
        'Timeline：%s\n小人片段：%s（%s 帧 / 源 %sfps）\n总时长：%.2f 秒 / %d 帧 @%dfps\n'
        '%s：%s\n视频窗口：%.2f ~ %.2f 秒（跳过片头 %d 帧黑场）\n图层：%s\n'
        % (rec['name'], anim, len(frames), rate, dur, n, fps,
           '背景视频' if is_bg_video else 'VFight', vid,
           video_start, video_start + video_dur, intro, layer_desc),
        encoding='utf-8')
    return {'timeline': rec['name'], 'anim': anim, 'duration': dur, 'frames': n,
            'video': vid, 'video_start': video_start, 'video_dur': video_dur,
            'gif': str(gif), 'mp4': str(mp4_out), 'txt': str(txt)}


def list_timelines(hero, skin):
    hid, variant = chibi.locate(hero, skin)
    if not hid:
        return []
    vmap = video_table()
    out = []
    for r in timelines(chibi.bundle_for(hid, variant)):
        out.append(dict(r,
                        video_key=vmap.get(str(r.get('video_id'))) if r.get('video_id') is not None else None,
                        bg_video_key=vmap.get(str(r.get('bg_video_id'))) if r.get('bg_video_id') is not None else None))
    return out
