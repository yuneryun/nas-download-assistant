#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""music_batch_dl.py —— 歌单批量下载 → NAS 曲库（多源搜索 + 无损优先 + 元数据校验 + 断点续跑）

来源：由实测跑通的 `lx_favs_dl.py`（洛雪第二批 898 首实战，97.4% 流媒体覆盖）参数化整理而成。

用法:
  # 计划文件 JSON: {"todo": [{"singer": "万能青年旅店", "name": "山雀"}, ...]}
  python music_batch_dl.py --plan plan.json --nas "/vol2/1000/音乐/曲库"
  python music_batch_dl.py --plan plan.json --nas "\\\\192.168.1.3\\音乐\\曲库" --workers 6 --batch 2

环境变量（等价于参数，便于 crontab/NAS 上跑）:
  MDL_PLAN / MDL_NAS / MDL_STAGE / MDL_BATCH / MDL_WORKERS / MDL_LOG_DIR

要点（踩过的坑都固化在代码里）:
  * 每首歌独立暂存子目录 —— 多 worker 共享一个 stage 会互相看见对方的新文件
  * 取新增文件必须**按音频扩展名过滤 + 取最大者** —— 抓到 .lrc 会让 mutagen 返回 None，整批误报 no-tag
  * 下载后必读音频自身元数据校验（「下A得B」是 musicdl 的常态，不是异常）
  * 目标文件已存在则 SKIP（规范化比对）—— 中断后重跑即可，长任务必须能续
  * 结尾打印 === DONE {统计} ===；日志/清单逐行 flush，供监控脚本判活
"""
import argparse
import csv
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

# ---------------- 配置 ----------------
TMP = tempfile.gettempdir()
NAS = os.environ.get('MDL_NAS', r'\\192.168.1.3\音乐\曲库')
STAGE = os.environ.get('MDL_STAGE', os.path.join(TMP, 'music_stage'))
BATCH = os.environ.get('MDL_BATCH', '1')
WORKERS = int(os.environ.get('MDL_WORKERS', '5'))
LOG = os.environ.get('MDL_LOG') or os.path.join(TMP, 'music_dl_b%s.log' % BATCH)
MANI = os.environ.get('MDL_MANI') or os.path.join(TMP, 'music_manifest_b%s.csv' % BATCH)
PLAN = os.environ.get('MDL_PLAN') or os.path.join(TMP, 'music_plan_%s.json' % BATCH)

LOSSLESS = {'.flac', '.wav', '.ape', '.wv', '.tta', '.dsf', '.dff', '.alac'}
AUDIO_EXT = ('.flac', '.mp3', '.wav', '.m4a', '.ape', '.wv', '.ogg')
BAD = ['Montagem', 'Remix', 'Cover', '翻唱', '合唱', '串烧', 'DJ', '伴奏', '纯音乐',
       'live', '童声', '吉他', '钢琴', '小提琴', '万人', '蒙太奇', 'band', '张韶涵',
       '对唱版', '慢摇', '车载', '抖音', '现场', 'radio']
SOURCES = ['NeteaseMusicClient', 'KugouMusicClient', 'QQMusicClient', 'KuwoMusicClient']

_lock = threading.Lock()
_tls = threading.local()
_done = [0]
_total = [0]


def log(msg):
    line = '[%s] %s | %s' % (time.strftime('%H:%M:%S'), threading.current_thread().name[:12], msg)
    with _lock:
        with open(LOG, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
        print(line, flush=True)


def norm(s):
    s = unicodedata.normalize('NFKC', s or '')
    s = re.sub(r'\(?\s*(remaster(?:ed)?|hq|无损|完整版|official|mv)\s*\)?', '', s, flags=re.I)
    return re.sub(r'[^\w\u4e00-\u9fff]', '', s).lower()


def clean(s):
    return not any(b.lower() in (s or '').lower() for b in BAD)


def client():
    if getattr(_tls, 'c', None) is None:
        from musicdl.musicdl import MusicClient
        _tls.c = MusicClient()
    return _tls.c


def verify(path, artist, song):
    """读音频自身元数据，防「下A得B」。返回 (是否通过, 原因)"""
    try:
        import mutagen
        m = mutagen.File(path, easy=True)
        if m is None:
            return False, 'no-tag'
        t = (m.get('title') or [''])[0] if m and m.tags else ''
        a = ' '.join(m.get('artist') or []) if m and m.tags else ''
        if os.path.getsize(path) < 700_000:
            return False, 'too-small'
        if not t:
            # 部分源 FLAC 无内嵌标签 → 文件名兜底（musicdl 命名 = 搜索结果歌名-歌id）
            stem = os.path.splitext(os.path.basename(path))[0]
            t = stem.split(' - ')[0]
            if norm(song) and (norm(song) in norm(t) or norm(t) in norm(song)):
                return True, 'filename-match: %s' % stem[:40]
            return False, 'no tag & filename mismatch: %s' % stem[:40]
        nt, na = norm(song), norm(artist)
        if nt not in norm(t) and norm(t) not in nt:
            return False, 'title mismatch: %r' % t
        for part in re.split(r'[/&,、]', artist):
            if norm(part) and (norm(part) in norm(a) or norm(a) in norm(part)):
                if clean(a):
                    return True, '%s | %s' % (t, a[:40])
                return False, 'bad word in artist'
        return False, 'artist mismatch: %r' % a
    except Exception as e:
        return False, 'verify err %s' % e


def target_exists(song):
    """断点续跑：目标库或暂存区已有同名（规范化）文件则视为已完成"""
    tn = norm(song['name'])
    for d in (NAS, STAGE):
        try:
            for f in os.listdir(d):
                stem = os.path.splitext(f)[0]
                if ' - ' not in stem:
                    continue
                a, t = stem.split(' - ', 1)
                if (norm(t) == tn or tn in norm(t) or norm(t) in tn) and \
                   any(norm(p) and norm(p) in norm(a) for p in re.split(r'[/&,、]', song['singer'])):
                    return os.path.join(d, f)
        except Exception:
            pass
    return None


def handle(song):
    artist, title = song['singer'], song['name']
    tag = '%s - %s' % (artist, title)
    got = target_exists(song)
    if got:
        log('SKIP  %-40s (%s)' % (tag, os.path.basename(got)))
        return ('SKIP', tag, os.path.basename(got))

    song_dir = os.path.join(STAGE, '%03d_%s_%s' % (song.get('_i', 0), norm(artist)[:10], norm(title)[:12]))
    shutil.rmtree(song_dir, ignore_errors=True)
    os.makedirs(song_dir, exist_ok=True)
    try:
        res = client().search('%s %s' % (artist, title))
    except Exception as e:
        log('ERR   %s search: %s' % (tag, e))
        return ('FAIL', tag, 'search error')

    cands = []
    for src in SOURCES:
        for s in (res.get(src) or []):
            sn = (s.singers or '')
            if not clean(sn) or not clean(s.song_name or ''):
                continue
            ll = 0 if (s.ext or '').lower() in [e.lstrip('.') for e in LOSSLESS] else 1
            match = any(norm(p) and norm(p) in norm(sn) for p in re.split(r'[/&,、]', artist))
            try:
                sz = float(str(getattr(s, 'file_size', '') or '').replace(' MB', '').replace(' ', '') or 0)
            except Exception:
                sz = 0
            cands.append((not match, ll, -sz, src, s))
    cands.sort(key=lambda x: x[:3])
    if not cands:
        log('MISS  %s 无候选' % tag)
        return ('MISS', tag, 'no candidate')

    for rank, (_, _, _, src, s) in enumerate(cands[:6]):
        try:
            s.work_dir = song_dir
            before = set(os.listdir(song_dir))
            client().download([s])
            new = [f for f in os.listdir(song_dir) if f not in before]
            # 关键：按音频扩展名过滤 + 取最大者（否则抓到 .lrc 会让校验整批误报）
            audio = [f for f in new if os.path.splitext(f)[1].lower() in AUDIO_EXT]
            if not audio:
                continue
            path = os.path.join(song_dir, max(audio, key=lambda f: os.path.getsize(os.path.join(song_dir, f))))
            ok, why = verify(path, artist, title)
            ext = os.path.splitext(path)[1].lower()
            if ok:
                dst = os.path.join(NAS, '%s - %s%s' % (artist, title, ext))
                shutil.move(path, dst)
                mb = os.path.getsize(dst) / 1048576
                with _lock:
                    _done[0] += 1
                    n = _done[0]
                log('OK %d/%d %-34s %s %.1fMB %s (%s)' % (
                    n, _total[0], tag[:34], '无损' if ext in LOSSLESS else '有损', mb, why, src))
                return ('OK', tag, os.path.basename(dst))
            os.remove(path)   # 只删刚下的错文件（自带暂存目录内），不动库里任何东西
            log('BAD   %-34s #%d %s -> %s' % (tag[:34], rank, src, why))
        except Exception as e:
            log('EXC   %s #%d %s' % (tag[:34], rank, e))
    return ('FAIL', tag, 'all candidates failed')


def cleanup_stage():
    """清 musicdl 搜索垃圾（.pkl + 空目录）。stage 与 manifest 保留，断点续跑要用。"""
    for root, dirs, files in os.walk(STAGE, topdown=False):
        for f in files:
            if f.endswith('.pkl'):
                try:
                    os.remove(os.path.join(root, f))
                except Exception:
                    pass
        for d in dirs:
            p = os.path.join(root, d)
            try:
                if not os.listdir(p):
                    os.rmdir(p)
            except Exception:
                pass


def main():
    global NAS, STAGE, LOG, MANI, WORKERS, BATCH
    ap = argparse.ArgumentParser(description='歌单批量下载 → NAS 曲库')
    ap.add_argument('--plan', default=PLAN, help='计划 JSON: {"todo":[{"singer":..,"name":..}]}')
    ap.add_argument('--nas', default=NAS, help='目标库目录（扁平 歌手 - 歌名.ext）')
    ap.add_argument('--stage', default=STAGE, help='暂存目录（断点续跑保留）')
    ap.add_argument('--workers', type=int, default=WORKERS)
    ap.add_argument('--batch', default=BATCH, help='批次号，用于日志/清单命名')
    ap.add_argument('--limit', type=int, default=0, help='只处理前 N 首（调试用）')
    a = ap.parse_args()

    NAS, STAGE, WORKERS, BATCH = a.nas, a.stage, a.workers, str(a.batch)
    LOG = os.environ.get('MDL_LOG') or os.path.join(TMP, 'music_dl_b%s.log' % BATCH)
    MANI = os.environ.get('MDL_MANI') or os.path.join(TMP, 'music_manifest_b%s.csv' % BATCH)

    os.makedirs(STAGE, exist_ok=True)
    plan = json.load(open(a.plan, encoding='utf-8'))
    todo = plan['todo'] if isinstance(plan, dict) else plan
    if a.limit:
        todo = todo[:a.limit]
    for i, s in enumerate(todo):
        s['_i'] = i
    _total[0] = len(todo)

    if not os.path.exists(MANI):
        with open(MANI, 'w', newline='', encoding='utf-8-sig') as f:
            csv.writer(f).writerow(['status', '曲目', '文件'])

    log('=== START %d 首, %d 并发, 目标 %s ===' % (len(todo), WORKERS, NAS))
    rows = []
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        for r in ex.map(handle, todo):
            rows.append(r)
            with _lock:
                with open(MANI, 'a', newline='', encoding='utf-8-sig') as f:
                    csv.writer(f).writerow(list(r))

    c = Counter(r[0] for r in rows)
    log('=== DONE %s ===' % dict(c))
    for st in ('FAIL', 'MISS'):
        bad = [r[1] for r in rows if r[0] == st]
        if bad:
            log('%s(%d): %s' % (st, len(bad), '; '.join(bad)))

    cleanup_stage()
    print('\n完成: %s\n日志: %s\n清单: %s' % (dict(c), LOG, MANI))
    print('（FAIL/MISS 的补漏路线见 references/music-gapfill.md）')


if __name__ == '__main__':
    main()