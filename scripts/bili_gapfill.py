#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""bili_gapfill.py —— 音乐补漏：流媒体全源找不到的歌，从 B站 提取音频补入库。

用法:
  python bili_gapfill.py --missing missing.json --dry-run
  python bili_gapfill.py --missing missing.json --nas "/vol2/1000/音乐/曲库" \
        --quarantine "/vol2/1000/音乐/_待处理" --ytdlp /usr/local/bin/yt-dlp

missing.json 格式: ["艺人 - 歌名", "艺人 - 歌名", ...]

纪律:
  * 坏/旧文件绝不删除，一律 shutil.move 到隔离目录（默认 NAS 音乐/_待处理）
  * 只做新增与移动，脚本内无 os.remove / rmdir
  * 音质非无损时在清单里标注（B站普通账号上限 ~113-320kbps AAC）

依赖: 标准库 + yt-dlp 可执行文件（不依赖 requests/aiohttp）
"""
import argparse
import collections
import csv
import http.cookiejar
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import urllib.parse
import urllib.request

UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36')

# 候选过滤词表（实测：不过滤必然下到整轨专辑 / 谱例 / 伴奏）
BAN = ['整轨', '专辑', '合集', '贝斯谱', '谱', '教学', '讲解', '伴奏', '翻唱', 'cover',
       '钢琴', '吉他', '小提琴', '童声', 'DJ', 'Remix', 'remix', '鬼畜', '混剪',
       '剪辑', '串烧', '万人', '车载', '慢摇', '抖音', '反应', 'reaction']
GOOD = ['无损', 'hi-res', 'hires', '高清', '完整版', '原版', '音质', '高品质']
# 期望单曲时长窗口（秒）
MIN_SEC, MAX_SEC = 150, 360

# 繁→简 归一化（B站 上传标题大量使用繁体，不做这一步会使歌名匹配直接失效）
T2S = str.maketrans({
    '媽': '妈', '們': '们', '後': '后', '個': '个', '這': '这', '時': '时', '樂': '乐',
    '團': '团', '愛': '爱', '無': '无', '從': '从', '會': '会', '來': '来', '說': '说',
    '對': '对', '過': '过', '車': '车', '東': '东', '風': '风', '飛': '飞', '書': '书',
    '語': '语', '話': '话', '見': '见', '現': '现', '學': '学', '覺': '觉', '聽': '听',
    '舊': '旧', '雙': '双', '難': '难', '讓': '让', '於': '于', '為': '为', '與': '与',
    '觀': '观', '體': '体', '幾': '几', '麼': '么', '樣': '样', '種': '种', '應': '应',
    '該': '该', '權': '权', '據': '据', '際': '际', '願': '愿', '頭': '头', '長': '长',
    '馬': '马', '魚': '鱼', '鳥': '鸟', '聲': '声', '萬': '万', '億': '亿', '靈': '灵',
    '寶': '宝', '島': '岛', '灣': '湾', '國': '国', '鐵': '铁', '銀': '银', '鋼': '钢',
    '夢': '梦', '誰': '谁', '藍': '蓝', '陽': '阳', '陰': '阴', '場': '场', '開': '开',
    '關': '关', '節': '节', '紀': '纪', '綠': '绿', '紅': '红', '總': '总', '馬': '马',
})


def norm(s):
    """规范化：繁→简 + 去标点/大小写，用于歌名与文件名的鲁棒比对"""
    s = str(s or '').translate(T2S)
    return re.sub(r'[^\w\u4e00-\u9fff]', '', s).lower()


def safe_name(s):
    """Windows / 通用文件系统安全名（去掉非法字符）"""
    return re.sub(r'[\\/:*?"<>|]', '', s).strip()


def dur_sec(text):
    """'4:58' / '1:02:03' -> 秒"""
    try:
        parts = [int(x) for x in str(text).split(':')]
        if len(parts) == 2:
            return parts[0] * 60 + parts[1]
        if len(parts) == 3:
            return parts[0] * 3600 + parts[1] * 60 + parts[2]
    except Exception:
        pass
    return 0


class BiliSearch:
    """B站搜索：必须先用首页种 cookie，再调老接口（wbi 接口返回空）"""

    def __init__(self):
        self.cj = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cj))
        try:
            self.op.open(urllib.request.Request(
                'https://www.bilibili.com/', headers={'User-Agent': UA}), timeout=20).read()
        except Exception as e:
            print('[warn] 首页 cookie 获取失败: %s' % e)

    def search(self, keyword):
        url = ('https://api.bilibili.com/x/web-interface/search/type'
               '?search_type=video&keyword=%s&page=1' % urllib.parse.quote(keyword))
        headers = {
            'User-Agent': UA,
            'Referer': 'https://search.bilibili.com/',
            'Cookie': '; '.join('%s=%s' % (c.name, c.value) for c in self.cj),
        }
        try:
            raw = self.op.open(urllib.request.Request(url, headers=headers), timeout=25).read()
            data = json.loads(raw.decode('utf-8', 'replace'))
            return (data.get('data') or {}).get('result') or []
        except Exception as e:
            print('   [warn] 搜索失败 %s: %s' % (keyword, str(e)[:60]))
            return []

    def cookie_file(self, path):
        with open(path, 'w', encoding='utf-8') as f:
            f.write('# Netscape HTTP Cookie File\n')
            for c in self.cj:
                f.write('.bilibili.com\tTRUE\t/\tFALSE\t0\t%s\t%s\n' % (c.name, c.value))
        return path


def pick(candidates, title, artist, extra_titles=()):
    """按黑名单/时长/加分项挑最佳候选，返回 (score, video, clean_title, seconds)

    extra_titles: 额外参与匹配的名称（如搜索别名「他妈的」——原名含 * 或繁体时主名匹配不上）
    """
    cores = [norm(re.split(r'[(（]', t)[0]) for t in ([title] + list(extra_titles))]
    cores = [c for c in cores if c]
    best = None
    for v in candidates:
        t = re.sub('<[^>]+>', '', v.get('title', '') or '')
        nt = norm(t)
        if cores and not any(c in nt for c in cores):
            continue
        if any(b.lower() in t.lower() for b in BAN):
            continue
        d = dur_sec(v.get('duration'))
        if not (MIN_SEC <= d <= MAX_SEC):
            continue
        sc = 0
        if any(g in t.lower() for g in GOOD):
            sc += 10
        # 目标本身不是 Live 版时，现场/演唱会版本要降权（否则会挑到现场版当录音室版）
        target_live = any(k in title.lower() for k in ('live', '现场', '演唱会'))
        if not target_live and any(k in t.lower() for k in ('live', '现场', '演唱会', '巡演', '音乐节')):
            sc -= 25
        if norm(artist)[:3] and norm(artist)[:3] in norm(t):
            sc += 4
        try:
            sc += min(int(v.get('play') or 0) / 500000.0, 3)
        except Exception:
            pass
        if best is None or sc > best[0]:
            best = (sc, v, t, d)
    return best


def mp4_duration(path):
    """手工解析 moov/mvhd 得时长。返回 (seconds, moov_size)。
    分段 MP4（moov≈780B）返回 (0, size) —— 这类文件 mutagen/mehd 也读不到，改用量级判断。"""
    try:
        size = os.path.getsize(path)
        with open(path, 'rb') as f:
            pos = 0
            while pos < size - 8:
                f.seek(pos)
                hdr = f.read(8)
                if len(hdr) < 8:
                    break
                asz, typ = struct.unpack('>I4s', hdr)
                hlen = 8
                if asz == 1:
                    asz = struct.unpack('>Q', f.read(8))[0]
                    hlen = 16
                elif asz == 0:
                    asz = size - pos
                if typ == b'moov':
                    end, q = pos + asz, pos + hlen
                    while q < end - 8:
                        f.seek(q)
                        h = f.read(8)
                        if len(h) < 8:
                            break
                        s2, t2 = struct.unpack('>I4s', h)
                        if s2 == 0:
                            s2 = end - q
                        if t2 == b'mvhd':
                            f.seek(q + 8)
                            ver = f.read(1)[0]
                            f.read(3)
                            if ver == 1:
                                f.read(16)
                                ts, du = struct.unpack('>IQ', f.read(12))
                            else:
                                f.read(8)
                                ts, du = struct.unpack('>II', f.read(8))
                            return (du / ts if ts else 0), asz
                        q += s2 if s2 >= 8 else 8
                    return 0, asz
                pos += asz if asz >= 8 else 8
    except Exception:
        pass
    return 0, 0


def quarantine(dst, new_src, qdir):
    """把已存在的旧文件移到隔离目录（绝不删除）"""
    if not os.path.exists(dst):
        return None
    os.makedirs(qdir, exist_ok=True)
    target = os.path.join(qdir, os.path.basename(dst))
    if os.path.exists(target):
        target = os.path.join(qdir, '%s_%s' % (time.strftime('%H%M%S'), os.path.basename(dst)))
    shutil.move(dst, target)
    return target


def main():
    ap = argparse.ArgumentParser(description='B站音频补漏（流媒体找不到的中文歌）')
    ap.add_argument('--missing', required=True, help='待补清单 JSON: ["艺人 - 歌名", ...]')
    ap.add_argument('--nas', default='', help='入库目录（留空则只下载到 --stage）')
    ap.add_argument('--quarantine', default='', help='隔离目录（旧/坏文件移动到此，不删除）')
    ap.add_argument('--stage', default='./bili_stage', help='下载暂存目录')
    ap.add_argument('--ytdlp', default='yt-dlp', help='yt-dlp 可执行文件路径')
    ap.add_argument('--manifest', default='bili_gapfill_manifest.csv', help='结果清单 CSV')
    ap.add_argument('--dry-run', action='store_true', help='只搜不下载')
    args = ap.parse_args()

    with open(args.missing, encoding='utf-8') as f:
        missing = json.load(f)
    os.makedirs(args.stage, exist_ok=True)
    searcher = BiliSearch()
    ck = searcher.cookie_file(os.path.join(args.stage, 'bili_cookies.txt'))

    rows = []
    for i, tag in enumerate(missing, 1):
        # 支持搜索别名: "尧十三 - 他*的||尧十三 他妈的"（歌名含 * /（） 等会让搜索失效）
        alias = ''
        if '||' in tag:
            tag, alias = [x.strip() for x in tag.split('||', 1)]
        if ' - ' in tag:
            artist, title = tag.split(' - ', 1)
        else:
            artist, title = tag, ''
        print('\n[%d/%d] %s' % (i, len(missing), tag))
        # 歌名含 * 等特殊字符：清洗后再搜（实测 '*' 会导致搜索无结果）
        kw_title = re.sub(r'[*]', '', title)
        queries = [alias] if alias else []
        queries += ['%s %s' % (artist, kw_title),
                    '%s %s' % (artist, re.sub(r'[（(].*?[)）]', '', kw_title))]
        cands, hit = [], None
        alias_titles = []
        if alias:
            alias_titles = [alias.split(' ', 1)[-1]] if ' ' in alias else [alias]
        for q in [x for x in queries if x.strip()]:
            # 搜索接口偶发返回空（限流/波动）→ 重试一次，避免误判 NO_MATCH
            for attempt in (1, 2):
                cands = searcher.search(q)
                hit = pick(cands, title, artist, extra_titles=alias_titles)
                if hit or cands:
                    break
                time.sleep(1.5)
            if hit:
                break
        if not hit:
            print('   无合适候选（%d 个原始结果均被过滤）' % len(cands))
            rows.append([tag, 'NO_MATCH', '', '', 0, 0])
            continue
        sc, v, vt, vd = hit
        print('   选中 [%s] %s | %s (%ss)' % (sc, v.get('bvid'), vt[:48], vd))
        if args.dry_run:
            rows.append([tag, 'DRY_RUN', v.get('bvid'), vt, 0, 0])
            continue

        before = set(os.listdir(args.stage))
        cmd = [args.ytdlp, '--cookies', ck, '-f', 'bestaudio/best',
               '-o', os.path.join(args.stage, '%(title).70s.%(ext)s'),
               '--no-playlist', '--no-warnings',
               'https://www.bilibili.com/video/' + v['bvid']]
        try:
            subprocess.run(cmd, capture_output=True, timeout=420)
        except subprocess.TimeoutExpired:
            print('   下载超时')
            rows.append([tag, 'TIMEOUT', v.get('bvid'), vt, 0, 0])
            continue

        new = [os.path.join(args.stage, f) for f in os.listdir(args.stage) if f not in before]
        new = [p for p in new if os.path.getsize(p) > 800000]
        if not new:
            print('   下载失败（无有效文件）')
            rows.append([tag, 'DL_FAIL', v.get('bvid'), vt, 0, 0])
            continue

        src = max(new, key=os.path.getsize)
        size = os.path.getsize(src)
        secs, moov = mp4_duration(src)
        kbps = int(size * 8 / (secs or vd) / 1000) if (secs or vd) else 0
        note = 'ok' if secs else 'fragmented-mp4(时长需在播放器确认)'
        print('   下载完成 %.1fMB ~%dkbps %s' % (size / 1048576, kbps, note))

        if args.nas:
            ext = os.path.splitext(src)[1]
            dst = os.path.join(args.nas, '%s - %s%s' % (safe_name(artist), safe_name(title), ext))
            if os.path.exists(dst):
                if args.quarantine:
                    q = quarantine(dst, src, args.quarantine)
                    print('   旧文件已移入隔离区: %s' % os.path.basename(q))
                else:
                    print('   目标已存在且未指定隔离目录 → 跳过（不覆盖）')
                    rows.append([tag, 'EXISTS', v.get('bvid'), vt, size, kbps])
                    continue
            shutil.copy2(src, dst)
            print('   已入库: %s' % os.path.basename(dst))
            rows.append([tag, 'OK', v.get('bvid'), vt, size, kbps])
        else:
            rows.append([tag, 'DOWNLOADED', v.get('bvid'), vt, size, kbps])
        time.sleep(1.0)

    with open(args.manifest, 'w', newline='', encoding='utf-8-sig') as f:
        w = csv.writer(f)
        w.writerow(['tag', 'status', 'bvid', '视频标题', '字节', 'kbps'])
        w.writerows(rows)

    stat = collections.Counter(r[1] for r in rows)
    print('\n=== 完成: %s ===' % dict(stat))
    print('清单: %s' % args.manifest)
    for r in rows:
        if r[1] not in ('OK', 'DRY_RUN', 'DOWNLOADED'):
            print('   %-10s %s' % (r[1], r[0]))
    return 0


if __name__ == '__main__':
    sys.exit(main())