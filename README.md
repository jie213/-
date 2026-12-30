# 有赞课程离线下载器

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
![DSH](https://img.shields.io/badge/DeepSeek%20Harness-%5E0.3.0--rc.4-4A65E8)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB)

把微信里**已经购买**的有赞（Youzan）知识店铺课程保存到本地，方便离线复习。

这是一个 **DeepSeek Harness（DSH）Host 插件**，同时也是一套可以单独使用的 Python 命令行工具：

- `youzan_course_list` / `list`：解析从微信复制的课程链接，列出条目编号、标题、时长、文件大小和**已购状态**；
- `youzan_course_download` / `download`：下载已购的 HLS 视频并无损封装为 MP4，同时保存 PDF 等课程讲义。

> 只用于你本人已购内容的个人离线学习。请勿转发、公开传播，也不要用于绕过付费或访问权限。本项目不绕过任何付费墙；未检测到已购权限时会直接拒绝下载。

---

## 目录

- [功能](#功能)
- [环境要求](#环境要求)
- [安装](#安装)
- [获取课程链接](#获取课程链接)
- [使用](#使用)
- [工作原理](#工作原理)
- [安全与隐私](#安全与隐私)
- [已知限制](#已知限制)
- [开发与测试](#开发与测试)
- [许可证](#许可证)

## 功能

- **已购权限确认**：通过你本机微信里已登录的购买账号确认 `isOwnAsset`，没有已购权限的条目不会被下载。
- **课程目录**：标题自然排序（`0、数学基础` → `1、…上` → `1、…下` → …），返回稳定的 `number`，供后续按编号选择。
- **视频下载**：下载课程页面实际使用的未加密 HLS 流，`.ts` 分段并发下载、支持断点续传，最后用 ffmpeg **无损**封装为 MP4（H.264 + AAC），并校验时长与音视频轨。
- **讲义下载**：自动识别课程里的 PDF 等文档附件。
- **两种入口**：
  - DSH 对话中直接调用两个模型工具；
  - 终端里运行 `python youzan_course_dl.py list|download`。
- **不依赖 npm 包**：Host 入口只用 Node 内置模块，Python 核心只用 `requests`、`cryptography`，ffmpeg 可来自 `imageio-ffmpeg`。

已在一门含有 8 段 HLS 视频（1280×720，约 5 小时 8 分）和 1 份 60 页 PDF 讲义的已购课程上实际验证。

## 环境要求

| 组件 | 要求 |
| --- | --- |
| 操作系统 | Windows 10/11（自动读取微信 Cookie 仅 Windows 支持；其他系统可用 `--cookie-file`） |
| 微信 | Windows 版微信 4.x，已登录**购买课程**的账号，并已在微信内打开过该课程 |
| Python | 3.10+，已安装 `requests`、`cryptography` |
| ffmpeg | 系统 `ffmpeg`，或安装 `imageio-ffmpeg`（推荐，随 requirements 一起安装） |
| DSH | `0.3.0-rc.4`，`engines.dsh: ^0.3.0-rc.4` |

## 安装

先准备 Python 依赖：

```powershell
git clone https://github.com/<your-name>/youzan-course-downloader.git
cd youzan-course-downloader
python -m pip install -r requirements.txt
```

### 作为 DSH 插件

1. 在 DeepSeek Harness 的 **「插件」→「添加插件」** 中选择本目录（也可以让当前 agent 用 `plugin_manager` 的 `install_bundle` 安装本目录的绝对路径）。
2. 插件安装后新增两个 Host 工具，重启或新开一个会话即可在模型工具列表中看到：

   | 工具 | 作用 |
   | --- | --- |
   | `youzan_course_list` | 列出一个已购课程的条目，返回 `number`、标题、时长、文档、已购状态 |
   | `youzan_course_download` | 按 `lessons` 编号下载视频 / 文档到 `outputDir` |

3. 在对话里直接说：**「用有赞课程下载器把这个课程的目录列一下：<课程链接>」**，再说 **「下载第 1、2、9 条到 D:\课程」** 即可。也可以直接给出工具参数，例如：

   ```json
   { "url": "https://shop123.youzan.com/wscvis/knowledge/index?kdt_id=123456&p=columnshow&alias=xxxxxxxx", "lessons": [1, 2, 9], "outputDir": "D:\\课程" }
   ```

DSH 工具定义位于 [`index.js`](index.js)，Host 入口会调用本目录的 [`python/youzan_course_dl.py`](python/youzan_course_dl.py)。

### 作为 CLI 使用

```powershell
# 1) 查看目录（会自动读取本机微信里已登录的账号）
python python/youzan_course_dl.py list "<从微信复制的课程链接>"

# 2) 下载全部已购的可下载条目
python python/youzan_course_dl.py download "<从微信复制的课程链接>" --out "D:\课程"

# 3) 只下载部分条目（编号来自 list 输出的 number）
python python/youzan_course_dl.py download "<从微信复制的课程链接>" --out "D:\课程" --only 1-3,8

# 4) 给程序看的机器可读 JSON
python python/youzan_course_dl.py --json list "<从微信复制的课程链接>"
```

`download` 的命名规则：视频是 `01_<标题>.mp4`、`02_<标题>.mp4`……；文档是 `09_<讲义名>.pdf`。已存在且通过校验的文件会跳过（返回 `skipped`）。

## 获取课程链接

在微信里打开课程页面，点右上角 **「…」→「复制链接」**，会得到形如下的有赞 H5 链接：

```text
https://shopXXXX.youzan.com/wscvis/knowledge/index?kdt_id=XXXX&p=columnshow&alias=XXXXXXXX
```

也支持 `https://shopXXXX.youzan.com/wscvis/course/detail/<alias>?kdt_id=...` 形式的单集链接（需要正常打开过该课程）。**请使用能打开课程的微信账号购买并登录**；如果登录态失效，先在微信里重新打开一次课程。

## 使用

### DSH 工具参数

`youzan_course_list`

| 参数 | 必填 | 说明 |
| --- | --- | --- |
| `url` | 是 | 从微信课程页复制的完整有赞课程链接 |
| `cookieFile` | 否 | 高级用途：JSON 文件提供的 Cookie，不使用本机微信会话 |

`youzan_course_download`

| 参数 | 必填 | 说明 |
| --- | --- | --- |
| `url` | 是 | 课程链接 |
| `outputDir` | 否 | 输出目录的绝对路径；省略时为 `./youzan-course-downloads/<课程名>` |
| `lessons` | 否 | 条目编号数组（来自 `youzan_course_list` 的 `number`），如 `[1,2,3]`；省略则下载全部已购的可下载条目 |
| `cookieFile` | 否 | 备用 Cookie JSON（格式见下） |

如果 `lessons` 中混入了未购条目，工具会报错并拒绝下载。一次工具调用最多可运行 30 分钟；下载中途失败后再次调用会复用已下载的分段。

### 高级选项（CLI）

```text
python python/youzan_course_dl.py download URL
    --out DIR             输出目录
    --only 1,2,5-6        只下载这些 number（也支持区间）
    --concurrency 8       HLS 分段并发数
    --ffmpeg PATH         ffmpeg 可执行文件
    --no-documents        不下载 PDF 等文档附件
    --cookie-file FILE    使用 Cookie JSON 而不是本机微信会话
    --web-root PATH       指定微信 radium/web 目录（排错用）
```

### Cookie JSON 备用格式

自动读取失败（非 Windows、非微信 4.x、未知 Cookie 加密版本等）时，可以在浏览器中导出 `youzan.com` 的 Cookie，保存为 JSON（已写入 `.gitignore`，**切勿上传**）：

```json
{
  "cookies": [
    { "domain": ".youzan.com", "name": "KDTSESSIONID", "value": "<从浏览器导出>", "path": "/" }
  ]
}
```

格式也接受数组 `[{ "domain": "...", "name": "...", "value": "..." }]`。`domain` 可写成 `host_key` 或 `host`，所有 `youzan.com` 域的 Cookie 都会使用。程序不会打印 Cookie 值。
建议导出该域的全部 Cookie（至少要有能代表登录态的会话 Cookie）；只填一条示例往往不足以登录。

## 工作原理

1. **解析链接**：取出 `host`、`kdt_id`、`alias` / `fromColumn`。
2. **确认会话**：从微信 4 的 Chromium 数据目录读写 Cookie（见下节）。
3. **列目录**：调用有赞 H5 的 `contentAndLive.json` 获取栏目全部条目，再对每个条目调用 `goods.json` 得到标题、已购状态、`videoContentDTO.videoUrl`、时长、大小及 `documents`。
4. **获取视频**：`videoUrl` 是带 24 小时签名、`multi_trans_hls_hd` 的 HLS 媒体列表（`.m3u8`）。程序解析 `#EXTINF` 和相对路径，并发下载 `.ts`。
5. **封装 MP4**：这些 TS 的 PTS 是绝对时间轴（首段从约 1.4 秒起），直接用 ffmpeg concat demuxer 会把时长多算约 17 秒。因此程序按字节顺序先拼成 `combined.ts`，再 `ffmpeg -c copy -movflags +faststart` 无损转封装；最后用 ffmpeg 读取时长、视频轨和音频轨做校验。
6. **清理**：成功后删掉分段；失败时保留暂存分段落以支持断点续传。

### 自动读取微信 4 Cookie

Windows 版微信 4 的内置浏览器基于 Chromium，数据在：

```text
%APPDATA%\Tencent\xwechat\radium\web\
├── Local State                          # os_crypt.encrypted_key（DPAPI 保护）
└── profiles\multitab_<id>\Network\Cookies   # SQLite Cookie 数据库
```

微信运行时这个 SQLite 文件被独占打开，普通读取会失败。`python/wechat_cookies.py` 因此：

- 用 Windows DPAPI 解开 `Local State` 中的 32 字节 Cookie 主密钥；
- 通过 `NtQuerySystemInformation(SystemExtendedHandleInformation)` 找到微信进程里已打开的 `Network\Cookies` 文件句柄，用 `DuplicateHandle` 复制到本进程读取（**不需要关闭微信、不修改微信数据**）；
- 使用 AES-256-GCM 解密 Chromium `v10` Cookie（明文前 32 字节是 `SHA-256(host_key)`）；
- 只保留 `youzan.com` 域的 Cookie，选择最近使用且含 `KDTSESSIONID` 的配置。

已在 **WeChat for Windows 4.1.9.55**、Cookie DB schema 24、`v10` 加密上实测。其他版本若加密方式不同会给出明确错误，此时用 `--cookie-file`。

## 安全与隐私

- 所有读取都在本机进行：不会上传 Cookie 和课程信息，只向 `*.youzan.com` 的课程 API 和 `*.yzcdn.cn` 的视频 / 文档 CDN 发起请求（与微信内打开课程时同一来源）。
- 不读取聊天记录；只读取上述 Chromium 目录中的 `Local State` 和 `Network\Cookies`。
- 解密后的 Cookie 仅存在于进程内存；复制出的临时 SQLite 副本和下载临时文件都会在结束时删除。下载失败时，`.youzan_download_tmp` 里只保留加密 Cookie 无关的 TS 分段。
- 不修改微信、课程或账号设置；不打印 Cookie 值。
- 未检测到 `isOwnAsset=true` 时拒绝下载。若链接指向免费预览接口，程序也不会用匿名方式绕过。

## 已知限制

- 自动 Cookie 读取仅支持 **Windows + 微信 4.x**（已测 4.1.9.55）。macOS / Linux 请用 `--cookie-file`。
- 仅支持未加密的 VOD HLS 流；遇到 `#EXT-X-KEY` 加密列表会明确拒绝，不尝试破解。
- 有赞 H5 的接口不是公开文档 API，未来可能变化导致失效；签名视频地址约 24 小时过期，重新运行会获取新地址。
- 需要本机安装 Python 3.10+ 和 ffmpeg（或 `imageio-ffmpeg`）。DSH 插件通过子进程调用 Python；可用 `YOUZAN_DOWNLOADER_PYTHON` 指定 Python 路径。
- 本工具只处理课程条目里的视频和文档；图文正文、直播、评论区等不在范围内。

## 开发与测试

```powershell
# 纯 Python 单元测试（不联网、不需要微信）
python -m unittest discover -s tests -v
```

仓库结构：

```text
.
├── .github/workflows/ci.yml      # GitHub Actions：运行离线单元测试
├── .gitignore
├── CHANGELOG.md
├── LICENSE                        # MIT
├── README.md
├── SECURITY.md
├── package.json                   # DSH 插件包元数据（engines.dsh、files、exports）
├── cordis.patch.yml               # DSH bundle 插入的 Host 插件行
├── index.js                       # DSH Host 插件：youzan_course_list / youzan_course_download
├── icon.svg                       # 36×36 插件图标
├── locale/
│   ├── en.json
│   └── zh.json
├── requirements.txt
├── python/
│   ├── youzan_course_dl.py        # CLI 与核心下载逻辑
│   └── wechat_cookies.py          # Windows 微信 4 Cookie 读取
└── tests/
    └── test_core.py
```

## 许可证

[MIT](LICENSE) © 2026 youzan-course-downloader contributors

本项目与腾讯微信、有赞（Youzan）官方无关联，也未获得其认可。`WeChat`、`有赞` 等名称仅用于说明兼容对象。
