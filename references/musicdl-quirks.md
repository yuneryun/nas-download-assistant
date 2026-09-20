# musicdl 坑库（实测记录，v2.13.6 / 2.13.8）

> 合并自原 `music-download/references/musicdl-quirks.md` 与各音乐 skill 的踩坑记录。每条都是真实翻车，附修法。

## 1. 最严重：「下 A 得 B」——下载内容 ≠ 返回标题

- **QQ 源**：歌曲 ID 映射错位。搜《青花瓷》下到《晴天》、搜《遇见》下到《我怀念的》、搜《认真的雪》下到《演员》，还会产出多个重名文件。
- **网易源**：某些热门歌只返回**翻唱/改编**（周杰伦《稻香》→ `周杰伦-, Montagem` 外国 remix），或低码率 mp3、Live 版。
- musicdl **日志照样报 Success**（字节确实下下来了，只是歌不对）。

→ **修法**：永不信任 `song_info.song_name` 与文件名；下载后读音频自身元数据校验，不匹配就作废换下一源。

## 2. 无损标签 bug：`.flac` vs `flac`

`SongInfo.ext` 是不带点的 `'flac'`，而文件扩展名是带点的 `.flac`。用 `ext in LOSSLESS` 会把**每个 FLAC 都判成有损**。

→ 修法：统一 `ext.lstrip('.') in LOSSLESS`。

## 3. 入口/调用方式

- console_script：`musicdl = musicdl.musicdl:MusicClientCMD`
- `python -m musicdl.musicdl` 失败：`ModuleNotFoundError: No module named '__init__'`（包内 `from __init__ import __version__`）
- 必须 editable 安装才会生成 venv 里的 `musicdl.exe`：`uv pip install --python .venv/Scripts/python.exe -e .`

## 4. 重客户端需要外部二进制

Apple / MOOV / SoundCloud / TIDAL 需要 `ffmpeg`、`N_m3u8DL-RE`、Bento4、amdecrypt；YouTube 需要 Node。
**纯华语曲库用国内源（网易/QQ/酷狗/酷我/咪咕/千千）不需要任何额外依赖**，优先。

## 5. 残留垃圾：`search_results.pkl` + `时间戳 歌名/` 空目录

每次搜索都写 `search_results.pkl`（Python pickle 缓存，**不是音频、播放器打不开**），每次下载建 `时间戳 歌名/` 子目录和按源的目录（`NeteaseMusicClient/` 等）。

→ 收尾清理：删 `.pkl`（被占用就 try/except 跳过）+ 删**不含音频**的空目录；下载还在写的目录别动。默认 `work_dir` 没设时还会在仓库旁留 `musicdl_outputs/`，确认音频已在别处后一并清掉。

## 6. 单首搜索很慢 → 必须后台

一次关键词搜索要打所有源；前台 240s 超时只够跑 ~2 首。
→ 批量一律 `background=true, notify_on_complete=true`。

## 7. 两个任务不能共享同一输出目录

`find_latest_audio()` 取的是目录下"最近修改的音频"，两个并发任务会互相偷文件、互相校验错配。
→ 批次串行化；多 worker 时**每首歌用独立暂存子目录**（`{序号}_{歌手}_{歌名}`），且取新增文件时**按音频扩展名过滤并取最大者**（取 `new[0]` 会抓到 `.lrc`，让 mutagen 返回 None，整批误报 `no-tag` 全军覆没）。

## 8. 同名歌跨歌手碰撞

《是否我真的一无所有》(王杰) vs《一无所有》(崔健) 这类大量存在。
→ 要求歌手出现在 singers 字段里 + 过滤坏词 + 仍然校验。部分经典全网没有正确无损 → **换一首同风格经典补数，绝不用翻唱顶替**，并记录替换了什么。

## 9. 版权黑洞歌单（客观存在，重试救不了）

崔健《一无所有》、宋冬野《斑马斑马》等：每次命中都是别人同名的歌或翻唱。
→ 记入 manifest 缺失清单，换歌补数，不强下。

## 10. 翻唱过滤是概率战

黑名单能挡 ~90%，剩下的靠元数据校验兜底，**仍会漏网 1-2%**（尤其"同名不同人"和冷门翻唱）。
→ 交付前抽样人工确认；用户听得出来的翻唱比漏下更糟。

## 11. 并发改造的红线

多线程只并发**搜索**是安全的；**下载阶段共享 work_dir 会踩第 7 条**。当前 `music_batch_dl.py` 的做法：搜索+下载都在 worker 里，但每首歌有独立暂存子目录，互不干扰。

## 12. 别删自己的临时脚本

批量任务里 `_*.py` 采集脚本、`manifest.csv`、stage 目录都是断点续跑的凭据，任务跑完前不要清理。
（注意与第 5 条的边界：清的是 musicdl 生成的 `.pkl`/空目录，不是你的 stage 或 manifest。）