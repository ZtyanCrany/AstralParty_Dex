#!/usr/bin/env python3
"""按 Unity Timeline 生成完整战斗动画（GIF/MP4）。

用法：
  python tools/build_full_battle.py --list 美咲 真龙御礼
  python tools/build_full_battle.py 美咲 真龙御礼
  python tools/build_full_battle.py --all
"""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from astral import fullbattle as F  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('hero', nargs='?')
    ap.add_argument('skin', nargs='?')
    ap.add_argument('--list', action='store_true', help='只打印 Timeline，不生成')
    ap.add_argument('--out', help='输出目录（默认 导出/完整战斗/<角色>-<皮肤>）')
    ap.add_argument('--all', action='store_true', help='遍历 导出/战斗演出 里所有皮肤')
    a = ap.parse_args()

    if a.all:
        pairs = []
        for d in sorted(F.FIGHT_DIR.iterdir()):
            if d.is_dir() and '-' in d.name and (d / '演出.mp4').is_file():
                h, s = d.name.split('-', 1)
                pairs.append((h, s))
        ok = bad = 0
        for h, s in pairs:
            try:
                r = F.render(h, s, None if not a.out else Path(a.out) / ('%s-%s' % (h, s)))
                print('OK  %s/%s  %s  %.2fs' % (h, s, r['timeline'], r['duration']))
                ok += 1
            except Exception as e:
                print('SKIP %s/%s  %s' % (h, s, e))
                bad += 1
        print('完成：%d 套，跳过 %d 套' % (ok, bad))
        return 0

    if not a.hero or not a.skin:
        ap.error('需要角色和皮肤，或使用 --all')
    if a.list:
        for r in F.list_timelines(a.hero, a.skin):
            vkey = r.get('video_key') or r.get('bg_video_key')
            t0 = r.get('video_start') if r.get('video_key') else r.get('bg_video_start')
            t1 = r.get('video_dur') if r.get('video_key') else r.get('bg_video_dur')
            print('%-30s anim=%-20s %5.2fs  video=%s @%.2f+%.2fs' % (
                r['name'], r['anim'], r['anim_dur'] or 0, vkey,
                t0 or 0, t1 or 0))
        return 0

    r = F.render(a.hero, a.skin, a.out)
    print('Timeline:', r['timeline'])
    print('动作:', r['anim'], ' 总长: %.2fs / %d 帧' % (r['duration'], r['frames']))
    print('VFight:', r['video'], '@%.2f+%.2fs' % (r['video_start'], r['video_dur']))
    print('GIF:', r['gif'])
    print('MP4:', r['mp4'])
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
