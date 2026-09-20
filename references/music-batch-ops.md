# 批量运维：长任务监控、卡死救援、歌单来源、跨机交接

> 音乐批量任务（几百首、跑几小时到几天）真正会翻车的地方不在下载逻辑，而在**没人看管**。这份是被坑出来的运维手册。

## 一、任务结构（脚本级）

`scripts/music_batch_dl.py` 具备：

- **断点续跑**：目标文件 `{歌手} - {歌名}.*` 已存在则 SKIP（规范化比对，忽略标点大小写），中断后直接重跑，已完成的秒跳
- **manifest CSV 逐行 flush**：`OK / SKIP / FAIL / MISS / BAD` 全量留痕，任务结束用它统计覆盖率
- **每歌独立暂存子目录**：多 worker 不互相看见对方的新文件
- **结尾 `=== DONE {统计} ===`** + FAIL/MISS 点名清单
- 用环境变量区分批次：`LX_BATCH`（日志/清单/plan 后缀）、`LX_WORKERS`（并发数）

```bash
# 典型启动（后台 + 完成通知）
LX_BATCH=2 LX_WORKERS=6 python music_batch_dl.py
```

## 二、监控铁律：判活必须三步，缺一即误判

| 步骤 | 做法 | 只做这一步的后果 |
|---|---|---|
| ① 进程存在 | 按 **CommandLine** 过滤脚本名（`Get-CimInstance Win32_Process`），不要只数 python.exe | 会把已死任务当在跑 |
| ② 日志新鲜度 | 最后一行时间戳超 **30 分钟**没动即可疑 | — |
| ③ **CPU 增量** | 同一 PID 隔 5 秒取两次 `TotalProcessorTime`，增量 = 0 → **卡死** | 会把卡死进程当"正在下载" |

### 为什么会有这种卡死（实测根因）

往 **SMB 共享（NAS 曲库）** 写文件时，若共享短暂失联，阻塞式写调用会**无限等待**：进程不报错、不退出、CPU 归零、日志定格 —— 看起来一切正常。
实测案例：洛雪第二批 898 首，13:38 卡死，17:05 才被人发现，**静默躺了 3.5 小时**（按当时速率本该多下 100+ 首）。

### 恢复动作（顺序不能错）

1. `Get-CimInstance Win32_Process` 按 CommandLine 过滤拿到 PID
2. **`Stop-Process -Id <PID> -Force` 精确终止**
3. ⚠️ **绝不 `taskkill /IM python.exe`** —— 同机还跑着 ComfyUI / Hermes 网关等 python 进程，会被一起杀掉
4. 原命令重启（**保持断点续跑，不要清空 stage 或 manifest**）
5. 补一个新的监控 cron

### 监控 cron 的预算陷阱

`once` / `repeat:N` 的监控任务**跑满次数后静默失效**，之后任务彻底无人看管。
→ **每次重启下载任务都要顺手补一个新监控 cron**（或一开始就把 repeat 给足）。监控 prompt 里必须写清三步判活 + 精确终止 + 断点续跑重启的完整动作。

现成体检脚本：`scripts/check_dl_health.py <日志> <脚本名关键字> [NAS目录]`
→ 一条命令输出进度统计 / 日志新鲜度 / 进程与 CPU 增量 / 判定 `DONE|DEAD|HUNG|RUNNING` / NAS 文件数。

## 三、歌单来源一：洛雪（LX Music）收藏/歌单

洛雪开放 API（`127.0.0.1:23330`）**只有播放器控制/状态接口，没有列收藏的端点**。真相源是本地 SQLite：
`%APPDATA%\lx-music-desktop\LxDatas\lx.data.db`

- **就地只读打开**：`sqlite3.connect('file:...?mode=ro', uri=True)`
- ⚠️ **不要把 db + wal 复制到别处再打开** —— 复制的 WAL 与主库对不上时会被整段丢弃，只能看到旧快照，用户新收藏的歌单会"查无此单"
- 表结构：
  - `my_list`（歌单 id / name / sourceListId）
  - `my_list_music_info`（listId / name / singer / source / meta，meta JSON 含 songId 与 `_qualitys.flac.size`）
  - `my_list_music_info_order`（歌单内排序；列名 `"order"` 是 SQL 保留字，**必须加引号**）
- **多歌单必查重叠**（同一首歌常同时进摇滚榜/民谣榜）：先按 `norm(歌手,歌名)` 全局去重，再比对 NAS 存量，得差额清单再起下载
- `/status` 接口可顺带确认播放器存活

## 四、歌单来源二：抖音盘点视频

歌名只存在于旁白/画面，网页文本拿不到。完整流程（视频直链获取 → 抽音轨 → SenseVoice 分段转写 → ASR 错字修正 → 去重下载）见 `douyin-video-songlist.md`。

## 五、跨机交接（NAS / 别人的 agent）

- **用户偏好**：要在远程机器跑时，**别隔着 SSH 逐条命令摆弄** —— 直接给一个**自包含单文件脚本**，用户自己转发给对方执行。
  脚本要求：只依赖 `pip install musicdl mutagen`；断点续跑；输出到指定目录；结尾打印汇总。
- **NAS 环境坑**：musicdl 导入时 platformdirs 会在 `~/` 下建日志目录，家目录不存在/不可写 → 直接 `PermissionError` 崩（飞牛OS 的 `Hermes` 账户 `/home/Hermes` 不存在）。
  → 运行前 `export HOME=<可写目录>`。
- Linux 端 musicdl 是 2.13.8，API 与 2.13.6 相同。
- 远程 SSH 细节（公钥为何失败、paramiko 模式、GitHub→NAS 传包）见 `faq-troubleshooting.md` 的「远程执行」节。

## 六、覆盖率怎么算（别自欺）

- **不要只看下载日志**：日志 `OK` ≠ 文件在库里（可能被后续操作挪走/覆盖）
- 复核方法：用管线同款规范化函数，把目标清单**逐条比对 NAS 实际文件名**
- 分母定义要写清楚：本次批次总量 / 去重后总量 / 含历史批次累计，三者别混

```text
洛克第二批实测：流媒体 875/898（97.4%）→ B站补漏 23 首 → 100%
```