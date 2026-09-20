# 从抖音盘点视频提取歌单并批量下载

任务形态：用户丢来一个抖音盘点视频（如"2000-2009 华语乐坛前 100 名"），要求把视频里涉及的歌全部下载。
**歌名只存在于旁白/画面，网页文本拿不到。**

## 流程总览

```
获取视频 → 抽音轨 → 分段语音转写 → 从文稿提取歌单 → 对照已存量去重 → musicdl 批量下载
```

## 1. 获取视频直链

- `yt-dlp` 直接下抖音需要**新鲜 cookie**（不必登录），但 `--cookies-from-browser chrome/edge` 在浏览器运行时因 cookie 库被锁失败，firefox 无 profile 也失败。
- **绕过法**：用 Hermes 内置预览打开抖音视频页（预览有完整访问态，页面能正常播放），然后在预览里同源打开 API 地址：
  ```
  https://www.douyin.com/aweme/v1/web/aweme/detail/?aweme_id=<视频ID>&aid=6383&version_code=170400&device_platform=webapp
  ```
  分页读返回 JSON（可 13 万+ 字符，分多次 start/count 读），在 `bit_rate[]` 里找 `play_addr.url_list` 的 `douyin.com/aweme/v1/play/` 直链（免 cookie 直连有效，HEAD 验 200 即可）。
- `iesdouyin.com/share/video/<id>` 分享页已改版，`_ROUTER_DATA` 里没有视频数据 —— 不要再走这条路。
- 直链有时效（签名时间戳），拿到后立即 `curl -L -H "Referer: https://www.douyin.com/"` 下载。
- ⚠️ 抖音音频是 **HE-AAC 64k**，只够转文字用，**不是收听用的无损来源** —— 无损仍靠 musicdl。

## 2. 抽音轨 + 分段

```bash
ffmpeg -i video.mp4 -vn -ac 1 -ar 16000 -b:a 64k audio.mp3     # 63 分钟 → 约 30MB
# 按 ~385s 一段切（SiliconFlow 单文件时长限制），用 -acodec copy 不重编码
ffmpeg -ss $((i*380)) -t 385 -i audio.mp3 -acodec copy chunk_$i.mp3
```

## 3. 语音转写（SiliconFlow SenseVoice）

- key 在 `~/.hermes/.env` 的 `SILICONFLOW_API_KEY`（**不是** hermes 主目录那份 .env）；提取方式：
  `grep -E '^SILICONFLOW_API_KEY=' ~/.hermes/.env | cut -d= -f2- | tr -d '"'`
- 端点：`POST https://api.siliconflow.cn/v1/audio/transcriptions`，model `FunAudioLLM/SenseVoiceSmall`，multipart 上传
- **服务不稳定，500/503 频发**：每段重试 5-6 次、指数退避（5s/8s 起步），跑完一轮后对缺段再来一轮，基本能补齐；合并时按 chunk 序号填回原位

## 4. 从文稿提取歌单（关键：ASR 错字）

SenseVoice 会把 "top100" 转成各种噪声：`top破/错/泡/p/托话/拓话/托跋/厚时/特不/破帕/破花是`；歌名也有同音字错误。

实测错字修正：

| ASR | 实际 | ASR | 实际 |
|---|---|---|---|
| 心强一个人 | 心墙（郭静） | 泡马杆 | 套马杆 |
| 中国画 | 中国话 | 小情哥 | 小情歌 |
| 破花是自 | 2002 年的第一场雪 | 破83 | top23（数字也可能错） |

- 先用宽松正则抓 `(top|破|错|泡|托…)NN + 歌名` 得初稿，再**通读全文逐条核对修正**（LLM 读文稿即可，不必依赖本地 Ollama）
- 对唱/群星歌单用**歌手别名列表**：`(rank, 歌名, [别名...])`，任一别名匹配即可；群星歌传空列表只按歌名匹配

## 5. 去重 + 下载

- 对比磁盘已有文件（`歌手 - 歌名` 规范化集合）跳过已下载
- 下载走 `musicdl-core.md` 的多源 + 无损优先 + mutagen 校验管线
- 量级参考：63 分钟盘点视频 ≈ 100 首歌单，通常 1/3 已在库中；68 首新歌约需 1~1.5 小时后台跑完