#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""check_dl_health.py —— 批量下载长任务体检（跨平台，无第三方依赖）

用法:
    python check_dl_health.py <日志文件> [脚本名关键字] [目标库目录]
例:
    python check_dl_health.py "%TEMP%/music_dl_b2.log" music_batch_dl "//192.168.1.3/音乐/曲库"
    python check_dl_health.py /tmp/music_dl_b2.log music_batch_dl /vol2/1000/音乐/曲库

判定:
    DONE    日志里有 === DONE
    DEAD    找不到匹配进程
    HUNG    有进程，但 CPU 增量为 0 且日志超过 STALE_MIN 分钟未更新   ← 必须能识别这个
    RUNNING 其余情况

为什么要查「卡死」而不只是「进程在不在」:
    往 SMB 共享（NAS 库）写文件时若共享短暂失联，阻塞式写会无限等待 ——
    进程不报错、不退出、CPU 归零、日志定格，看起来一切正常。
    实测曾静默停摆 3.5 小时无人发现。只查进程存在会把 HUNG 误判成 RUNNING。
"""
import os
import re
import subprocess
import sys
import time

STALE_MIN = 30          # 日志超过这么多分钟未更新即可疑
CPU_SAMPLE_SEC = 5      # CPU 增量采样窗口
AUDIO_EXT = ('.flac', '.wav', '.ape', '.alac', '.wv', '.tta', '.mp3', '.m4a', '.ogg')
IS_WIN = os.name == 'nt'


def sh(cmd):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, errors='replace')
        return (r.stdout or '').strip()
    except Exception:
        return ''


def find_procs(keyword):
    """按 CommandLine/命令行过滤，返回 PID 列表。绝不要只数 python 进程数。"""
    if IS_WIN:
        # 注意: WQL 里的 % 通配符必须写成 %% —— 这行同时走 % 字符串格式化
        cmd = ("Get-CimInstance Win32_Process -Filter \"name like 'python%%'\" | "
               "Where-Object { $_.CommandLine -like '*%s*' } | "
               "ForEach-Object { $_.ProcessId }" % keyword)
        out = sh(['powershell', '-NoProfile', '-Command', cmd])
    else:
        out = sh(['pgrep', '-f', keyword])
    return [int(x) for x in re.findall(r'\d+', out)]


def cpu_delta(pid):
    """同一 PID 隔 CPU_SAMPLE_SEC 秒采两次 CPU 时间，返回增量（秒）；取不到返回 None。"""
    if IS_WIN:
        cmd = ("$p=Get-Process -Id %d -ErrorAction SilentlyContinue; if($p){"
               "$t1=$p.TotalProcessorTime.TotalSeconds; Start-Sleep -Seconds %d; $p.Refresh(); "
               "[math]::Round($p.TotalProcessorTime.TotalSeconds-$t1,2)}" % (pid, CPU_SAMPLE_SEC))
        out = sh(['powershell', '-NoProfile', '-Command', cmd])
    else:
        def ticks():
            try:
                with open('/proc/%d/stat' % pid) as f:
                    p = f.read().split()
                return int(p[13]) + int(p[14])   # utime + stime
            except Exception:
                return None
        t1 = ticks()
        if t1 is None:
            return None
        time.sleep(CPU_SAMPLE_SEC)
        t2 = ticks()
        if t2 is None:
            return None
        return round((t2 - t1) / os.sysconf('SC_CLK_TCK'), 2)
    try:
        return float(out.splitlines()[-1].strip())
    except Exception:
        return None


def log_progress(logfile):
    counts, last, done = {}, '', False
    with open(logfile, encoding='utf-8', errors='replace') as f:
        for line in f:
            m = re.search(r'\|\s+(OK|SKIP|FAIL|MISS|BAD|EXC|ERR)\s+', line)
            if m:
                counts[m.group(1)] = counts.get(m.group(1), 0) + 1
            if '=== DONE' in line:
                done = True
            if line.strip():
                last = line.rstrip()
    return counts, last, done


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 2
    logfile = argv[1]
    keyword = argv[2] if len(argv) > 2 else ''
    library = argv[3] if len(argv) > 3 else ''

    if not os.path.exists(logfile):
        print('日志不存在: %s' % logfile)
        return 1

    age_min = (time.time() - os.path.getmtime(logfile)) / 60.0
    counts, last, done = log_progress(logfile)

    print('== 进度 ==')
    print('   ' + ' '.join('%s=%d' % (k, v) for k, v in sorted(counts.items())))
    print('   最后一行: %s' % last[:150])
    print('   日志新鲜度: %.1f 分钟前更新' % age_min)

    procs = find_procs(keyword) if keyword else []
    delta = None
    if procs:
        delta = cpu_delta(procs[0])
    print('== 进程 ==')
    print('   匹配 PID: %s' % (procs or '无'))

    if done:
        verdict = 'DONE'
    elif keyword and not procs:
        verdict = 'DEAD'
    elif procs and delta == 0 and age_min > STALE_MIN:
        verdict = 'HUNG'
    else:
        verdict = 'RUNNING'
    print('   CPU 增量(%ds): %s' % (CPU_SAMPLE_SEC, delta))
    print('== 判定: %s ==' % verdict)

    if library and os.path.isdir(library):
        try:
            fs = os.listdir(library)
            audio = [f for f in fs if os.path.splitext(f)[1].lower() in AUDIO_EXT]
            lossless = [f for f in audio if os.path.splitext(f)[1].lower() in
                        ('.flac', '.wav', '.ape', '.alac', '.wv', '.tta', '.dsf', '.dff')]
            print('== 目标库 ==')
            print('   文件总数 %d（其中音频 %d，无损 %d）' % (len(fs), len(audio), len(lossless)))
        except Exception as e:
            print('   目标库读取失败: %s' % e)

    if verdict == 'HUNG':
        print('\n⚠️ 卡死救援：')
        print('   1) 精确终止: Windows  Stop-Process -Id %s -Force   | Linux  kill %s'
              % (procs[0], procs[0]))
        print('   2) 重跑原命令（断点续跑会自动跳过已完成的，不要清 stage/manifest）')
        print('   3) 补一个新的监控 cron（once/repeat 用满会静默失效）')
        print('   4) 绝不 taskkill /IM python.exe —— 会连 ComfyUI/Hermes 一起杀掉')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))