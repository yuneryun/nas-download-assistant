# musicdl 核心工作流（音乐下载唯一真相源）

> 本节合并自原 `music-dl-lossless` / `musicdl-music-download` / `music-download` / `music-downloading` 四个 skill。
> 配套：坑库 `musicdl-quirks.md`｜批量运维 `music-batch-ops.md`｜找不到歌的补漏 `music-gapfill.md`｜进阶优化 `music-optimization.md`

## 一句话原则

**搜索结果的歌名不可信 —— 只有音频文件自己的元数据说了算。** 下载 ≠ 完成，校验通过才算完成。

## 1. 安装与入口

```bash
# Windows（用户本机现成环境）
C:\Users\35342\Desktop\musicdl-master\.venv\Scripts\musicdl.exe   # 2.13.6
# Linux/NAS
pip install musicdl mutagen                                        # 2.13.8, API 相同

# 从零装（隔离 venv，绝不要污染应用自身 venv）
uv venv .venv --python 3.11
uv pip install --python .venv/Scripts/python.exe -r requirements.txt
uv pip install --python .venv/Scripts/python.exe -e .   # 生成 console_script musicdl.exe
```

- 入口是 console_script `musicdl = musicdl.musicdl:MusicClientCMD`。
- **`python -m musicdl.musicdl` 会崩**（包内 `from __init__ import __version__`）。
- **绝不用 CLI 交互模式**：每首歌会留下 `时间戳 歌名/` 空目录 + `search_results.pkl`（pickle 缓存，不是音频），手选还容易选到翻唱。一律写脚本调 Python API。

## 2. Python API（实测签名）

```python
from musicdl.musicdl import MusicClient      # 不是 from musicdl import musicdl
client = MusicClient()
results = client.search('歌手 歌名')          # 只收 keyword 一个参数；返回 {源名: [SongInfo, ...]}
client.download([song_info])                 # 必须传 LIST，传单个会报 'SongInfo' object has no attribute 'values'
song_info.work_dir = tmpdir                  # 下载前指定目录；文件名 = song_name - identifier.ext
```

SongInfo 字段：`song_name`（**不是** songname）/ `singers`（字符串）/ `ext`（带点 `.flac`）/ `file_size_bytes`（或 `file_size`，形如 `'92.9MB'`）/ `source`。

另一种初始化方式（限定源 + 统一输出目录，模板写法）：

```python
cfg = {s: {'work_dir': OUTDIR} for s in SOURCES}
mc = MusicClient(music_sources=SOURCES, init_music_clients_cfg=cfg)
```

搜索很慢（逐源走网络，几秒~几十秒/首）→ **批量任务必须后台跑并写日志**。

## 3. 候选挑选与校验（核心管线）

每个 (歌手, 歌名)：

1. `search('歌手 歌名')` → 收集全部源的候选
2. **按 singers 字段过滤**（搜「歌手 歌名」会返回大量他人翻唱）+ 坏词黑名单
3. 排序优先级：`歌手匹配的无损 > 歌手匹配的有损 > 不匹配的无损`，同级取大文件
4. **逐候选重试**：按序下载 → 校验 → 通过即停，**最多试前 6 个**（单选一个就放弃会被「下A得B」废掉整首）
5. **校验 = 读音频自身元数据**：`mutagen.File(path, easy=True)` 读 title/artist，歌名匹配 + 歌手匹配 + 无坏词
6. 无内嵌标签的源（部分 FLAC 无 tag）→ 用文件名主段兜底匹配（musicdl 按 `歌名 - 歌曲id.ext` 命名），歌名不符仍拒
7. 通过 → `shutil.move` 到目标库，扁平命名 `歌手 - 歌名.ext`；不通过 → 该候选作废换下一个

```python
LOSSLESS = {'flac','wav','ape','alac','wv','tta','dsf','dff'}
BAD = ['Montagem','Remix','Cover','翻唱','合唱','串烧','DJ','伴奏','纯音乐','Live','童声',
       '吉他','钢琴','小提琴','万人','蒙太奇','band','对唱版','慢摇','车载','抖音','现场','radio']
# 排序（注意 ext 带点！）
cands.sort(key=lambda s: (0 if s.ext.lstrip('.') in LOSSLESS else 1, -size))
# 无损判定必须 lstrip('.')，否则每个 flac 都被判成有损
```

**音源可靠性排序（内容正确率）**：`Netease > Kugou > Kuwo > QQ`。某些歌只在某一个源正确（如《稻香》只有酷我给对），所以**必须逐源迭代到校验通过为止**，不能单选。

## 4. 音质保底规则（用户定死，与电影规则同源）

**保证能下到** —— 无损没有就逐级降：

```
FLAC/WAV/APE → 320k MP3 → 192k → 任意可听版本
```

- **绝不因无无损而放弃**；降级后在交付清单里**标注实际音质**
- 边界：**音质可降，内容不妥协** —— 翻唱/串烧/伴奏仍然拒收，宁可换源或换歌补数
- 极端情况（全网无原版，如崔健《一无所有》、部分华语老歌）：记入 manifest 缺失清单，**不强凑**
- B站等有损补漏路线的音质标注见 `music-gapfill.md`

## 5. 交付校验（下完不算完）

- `mutagen.flac.FLAC(path).info` 读 `bits_per_sample` / `sample_rate` / 码率（= size*8/duration）
  - 16bit/44.1kHz ≈ CD 级；24bit/192kHz = Hi-Res
  - FLAC 真实码率区间 600–5000 kbps；贴标假无损要重点看流参数
- 与目标清单逐条比对，列出缺失/多余
- 最终库里只留 `歌手 - 歌名.ext`，清掉 `.pkl`、空子目录、`musicdl_outputs/` 残留

## 6. 用户硬偏好（每次执行默认遵守）

- **交付落点**：NAS `\\192.168.1.3\音乐\曲库`（扁平 `歌手 - 歌名.ext`）。用户说"下载到 NAS"即指这里。
- **开工先去重**，比对三处：NAS 曲库 + `\\192.168.1.3\文件\音乐` + 本地 `Music\musicdl_downloads`；已存在 SKIP，本地已下过的直接拷过去，只下真正差额。
- **批量按歌手时每人 2-4 首主流代表作**，不要每人只下 1 首（2026-09 华语摇滚 50 人任务用户明确纠正）。
- 音乐类型：流行/摇滚/民谣经典代表作（周杰伦、孙燕姿、陈奕迅、王菲、许巍、Beyond、赵雷、朴树、李健、痛仰、万青、草东等）。
- 行动导向：直接批量执行不反复确认；交付时给歌单表 + 逐首结果（歌名/格式/来源/是否无损）+ 总大小。

## 7. 批量任务怎么做

见 `music-batch-ops.md`（断点续跑、manifest、多并发、长任务监控与卡死救援）。
现成脚本：`scripts/music_batch_dl.py`（洛雪歌单批量→NAS 全管线）、`scripts/check_dl_health.py`（体检）。