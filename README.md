# Save WeChat chat history as common files

把 Linux 微信 4.x 的本地聊天记录解密并导出为通用格式文件（CSV / TXT / Word / SQLite / Markdown / JSONL / HTML），
连同**语音音频**与**图片**一并导出，带 Web 图形界面和 MCP 服务，**零第三方 Python 依赖**
（仅标准库 + 系统 `sqlcipher` / `gdb`）。

> 适用于：把自己电脑上、自己微信账号里的聊天记录导出备份为普通文件（如归档、打印、数据分析、
> 喂给本地大模型）。全程本地处理，不上传任何数据。

## ⚠️ 使用范围（先读这个）

本工具**仅限导出使用者本人设备、本人微信账号的聊天记录**：

- ✅ 你在自己电脑上导出自己的聊天记录
- ✅ 你把本工具发给亲友，他们在**他们自己的电脑**上自行运行、自行导出（工具目录 `./start.sh` 一条命令）
- ❌ 未经他人知情同意，在他人设备上收集、读取、外传他人的聊天记录
- ❌ 收集他人的微信账号密码等凭据（本工具任何功能都不需要、也绝不应索取账号密码）

违反上述范围使用，可能触犯《刑法》第 253 条之一（侵犯公民个人信息罪）、第 285 条
（非法获取计算机信息系统数据罪）等规定。

## 功能

- **解密**：Linux 微信 4.1+ 的 WCDB/SQLCipher4 加密数据库（自动抓取密钥，无需手工逆向）
- **选择**：单个 / 多个 / 全部联系人（好友、群聊、公众号），按名称/备注/wxid 模糊匹配
- **格式**：`.csv`（Excel 友好）、`.txt`、`.docx`（零依赖生成）、`.db`（标准 SQLite）、`.md`、`.jsonl`、`.html`，多联系人可打包 zip
- **界面**：零依赖 Web UI（`./start.sh` 一条命令，浏览器操作：抓密钥向导 → 勾选联系人 → 勾格式 → 下载）
- **MCP**：内置 MCP server，可在支持 MCP 的 AI 客户端中用自然语言调用
  （`wx_status` / `wx_list_contacts` / `wx_export_chats`）
- **语音**：`--with-voice`（或界面勾选「包含语音」）导出真实音频 —— 从 `media_0.db` 提取
  SILK BLOB 转 WAV（实测关联率 100%）；安装 `pip3 install --user --break-system-packages pilk`
  得 `.wav`，未安装则导出规范化 `.silk`（多数播放器可播/经 ffmpeg 转换）。
  语音同时存三处：`voice/` 独立文件 + **SQLite `.db` 的 `voice` BLOB 列** +
  **HTML 格式 base64 内嵌 `<audio>` 播放器**（自包含单文件，双击边看边听；
  语音多的会话 HTML 会较大，建议此类用 `.db` 或 `md + voice/`）
- **语音转文字**：`--transcribe`（或界面勾选「语音转文字」）在每条语音下方附转写文本 ——
  本地 faster-whisper（CPU，不上传音频）；安装：
  `pip3 install --user --break-system-packages faster-whisper 'av<19'`；
  模型默认 small（`--asr-model tiny/base/small/medium/large-v3`，中文口音建议 small 起）；
  首次运行自动下载模型（国内建议 `export HF_ENDPOINT=https://hf-mirror.com`）；
  转写结果缓存于 `<项目>/.wxdump/transcripts/`，重复导出不重复计算
- **图片**：`--with-images`（或界面勾选「包含图片」）导出真实图片 —— 从微信本地
  `msg/attach/<md5(会话)>/<年-月>/Img/` 取加密 `.dat`，用**账号级媒体密钥**离线解密
  （密钥从 `~/.xwechat/net/kvcomm/key_<code>_*.statistic` 派生，无需微信在线）：
  `aes_key = MD5(f"{code}{wxid}")[:16]`（按 ASCII 字节）、`xor_key = code & 0xFF`。
  文件格式 V2：`[15 字节头][AES-128-ECB 密文][中间段][尾部单字节 XOR]`。
  图片同时存三处：`images/` 独立文件 + **HTML 内嵌 `<img>`** + **DOCX 内嵌图片本体**；
  `images` 字段另记入 **SQLite `.db` 的 `images` 列**。
  实测本机 4332 条图片消息 **100% 命中本地文件**，导出图 100% 可正常解码。
  变体：`--image-variants best`（默认，每张图导最优可显示版本）/`all`（高清/原图/缩略图全导）
- **解析**：zstd 压缩消息解压、引用回复、音乐/链接卡片、文件、动画表情、通话时长等常见消息类型

## 简单架构

```
┌─────────────────────────────────────────────────────────────┐
│ ELF 静态分析     在微信二进制中定位 WCDB Cipher 配置函数        │
│      ↓                                                       │
│ gdb 断点抓取     微信「退出账号→重新登录」瞬间读寄存器           │
│                 得 32 字节 passphrase（4.1+ 仅登录时经过内存）  │
│      ↓                                                       │
│ PBKDF2 派生      passphrase + 各库 salt → enc_key             │
│                 HMAC-SHA512 逐库验证（SQLCipher4 参数）         │
│      ↓                                                       │
│ sqlcipher 解密   只读快照 → 明文 SQLite（缓存于 .wxdump/plain）    │
│      ↓                                                       │
│ 消息解析         三库合并 / server_id 去重 / zstd 解压 /        │
│                 local_type 低32位 / appmsg 子类型渲染           │
│      ↓                                                       │
│ 媒体解密         账号级媒体密钥（kvcomm code 派生）→ AES-ECB +  │
│                 单字节 XOR 还原图片 .dat → images/              │
│      ↓                                                       │
│ 多格式导出       CSV TXT DOCX SQLite MD JSONL + zip            │
└─────────────────────────────────────────────────────────────┘

入口层（CLI / Web UI / MCP）共用同一核心 wxdump_core/：
  elf_analyzer  key_capture  key_derive  db_access
  chat_store    msg_render   media        exporters
  web_server    mcp_server   android
```

## 快速开始

**一键方式（推荐）：**

```bash
./start.sh        # 依赖检查+自动安装、权限放行、启动界面并自动打开浏览器
```

**抓完密钥后，日常导出只需一条命令：**

```bash
./export.sh       # 用既有密钥导出全部聊天记录（全部格式 + 图片）到 ./export/
```

`export.sh` **不需要微信在线、不需要 gdb、不需要 sudo**——它复用 `.wxdump/` 下已缓存的密钥，
全程离线解密本地数据库。产物含 `export/index.html` 索引页（人看）和
`export/manifest.json`（机器读），浏览器打开索引页即可逐个会话查看。

常用选项：

```bash
./export.sh --check                     # 只体检，不导出
./export.sh --formats csv,txt,md        # 指定格式
./export.sh --out ~/备份/聊天记录        # 指定输出目录
./export.sh --no-images                 # 不导图片
./export.sh --all-variants              # 图片导全部变体（高清/原图/缩略图）
./export.sh --with-voice                # 同时导出语音音频
./export.sh --zip                       # 额外打包 zip
./export.sh --prune                     # 清理会话残留目录 + 孤儿图片文件
./export.sh --clean                     # 导出前清空输出目录（需确认）
```

**导出语义**：全量重新生成 + 同名覆盖，**不是增量追加**。每个会话的
txt/csv/html/docx/db/jsonl 都按当前源库数据重写——新消息自动出现，微信里删掉的
消息随之消失。唯一不自动清理的是「源库中已不存在的会话」目录，以及上一轮导出
遗留的**孤儿图片**（例如微信事后补齐了原图、文件从 `xxx_t.jpg` 改名为 `xxx.jpg`，
旧缩略图就失去了引用），用 `--prune` 一并清理。

### 给 AI / 脚本消费的产物

| 产物 | 用途 |
|---|---|
| `manifest.json` | 全局总索引：会话清单、消息数、图片数、字段 schema |
| `<会话>.jsonl` | 每行一条 JSON，**推荐给 agent** |
| `<会话>.db` | SQLite，做筛选/聚合用 |
| `<会话>.csv` | 表格工具（注意内容含换行，物理行数≠消息数） |
| `<会话>.html` / `.docx` | 给人看，**不要**用于程序化分析 |

JSONL 每条消息的字段：

```json
{
  "time": "2026-12-07 11:41:47", "timestamp": 1796614877,
  "server_id": 2376032954354790321,
  "sender": "wxid_4hq2ws9ytv7v22", "sender_name": "sting",
  "type": "文本", "type_code": 1, "content": "消息正文",
  "images": ["images/xxx.jpg"],
  "image_meta": [{"path": "images/xxx.jpg", "variant": "thumb",
                  "format": "jpg", "bytes": 22605, "width": 210, "height": 280}]
}
```

- `sender` 是原始 wxid（稳定标识符，可程序引用），`sender_name` 是可读昵称。
  群成员昵称从 `contact.db` 关联解析（`chat_room.id → chatroom_member → contact`），
  覆盖率 100%。**判断「谁在说话」用 `sender_name`。**
- `server_id` 是微信侧稳定消息 ID，可用于去重、增量更新、跨会话引用。
- `image_meta` 带尺寸与字节数——先看尺寸再决定要不要读图，
  缩略图（`_t` 后缀）通常无阅读价值。

**手动方式：**

```bash
sudo apt install sqlcipher gdb            # 系统依赖
sudo sysctl kernel.yama.ptrace_scope=0    # 抓密钥期间放开（之后可改回 1）

python3 wxdump.py status                  # 环境体检
python3 wxdump.py capture-key             # 首次：按提示在微信中退出账号并重新登录
python3 wxdump.py contacts                # 列出联系人及消息数
python3 wxdump.py export --contacts "张三" --formats csv,txt,docx,db,md,jsonl --out ./exports
python3 wxdump.py export --all --formats txt,md --zip
python3 wxdump.py export --contacts "张三" --with-voice --out ./exports   # 含语音音频
python3 wxdump.py export --all --with-images --out ./exports   # 含图片
python3 wxdump.py export --contacts "张三" --with-images --image-variants all --formats html,docx
python3 wxdump.py ui --port 8765          # Web 界面
python3 wxdump.py mcp                     # MCP server（stdio）
```

要求：Linux x64、Python ≥ 3.10（3.14 最佳）、微信 4.x 已登录。分发包：`./pack.sh`
生成 `dist/wxdump-linux-x64.zip`，发给对方解压 `./start.sh` 即用。

## 使用限制

| 平台 | 支持情况 |
|---|---|
| Linux 微信 4.x（x64） | ✅ 完整支持（已在微信 4.1.13.9 实测） |
| Windows | ❌ 不支持（密钥提取机制不同：PE/内存扫描，需另行移植，本工具不含） |
| macOS | ❌ 不支持（LLDB/ Mach-O 路径未实现） |
| Android | ⚠️ 引擎复用型：`android scan/pull/key` 支持 root 拉库与密钥导入；微信 8.0+ 密钥需自行用 Frida 等工具提取后导入；解析器当前面向 Linux 库结构 |

其他限制：
- 微信 4.1+ 密钥函数仅在登录时被调用，因此**首次抓取密钥必须配合一次「退出账号 → 重新登录」**（工具会引导）
- 视频仅导出占位符（本地 `msg/video` 的 mp4 未接入）；`wxgf`（微信自研动图）原样导出为 `.wxgf`，
  需微信客户端才能播放，这类图片通常同时有 JPEG 缩略图可用（`--image-variants all` 可一并导出）
- 未在微信里点开过的原图，本地只有缩略图，无法凭空还原高清版
- 微信版本大更新可能改变挂点/库结构，需等待适配

## 免责声明

1. 本项目仅供**使用者本人设备、本人微信账号**的数据导出与备份之用。使用者对自身使用行为的合法性负责。
2. 本项目与腾讯无关，未获得腾讯授权，不修改微信程序本体、不接触微信网络协议；密钥抓取仅在
   登录瞬间于本机内存短暂读取（<2 秒）即释放。但无法保证使用方式符合《微信个人帐号使用规范》，
   由此产生的账号风险（如功能限制）由使用者自行承担。
3. 密钥缓存于项目目录下的 `.wxdump/`（权限 0600，已在 `.gitignore` 中排除），
   **等同于你全部聊天记录的钥匙**，请妥善保管、不需要时删除；
   Web UI 仅绑定 127.0.0.1 本机回环。
4. 作者不对任何人使用本工具造成的任何直接或间接后果（包括数据丢失、账号异常、法律风险）不承担责任。
5. 如你所在司法辖区禁止此类工具，请勿下载或使用。

## 二次开发

- 许可证：**MIT**（见 [LICENSE](LICENSE)，附使用范围附加条款），允许自由修改、再分发、二次开发、
  商用；**前提是保留版权与许可声明，并遵守上述使用范围**。
- 代码结构（全部标准库，无第三方依赖，便于阅读改造）：
  - `wxdump_core/elf_analyzer.py` — 挂点定位（锚字符串交叉引用算法，可扩展 PE/Mach-O）
  - `wxdump_core/key_capture.py` — gdb 断点抓取（两种寄存器布局）
  - `wxdump_core/key_derive.py` — PBKDF2 派生 + HMAC 验证（注意 pgno 为小端）
  - `wxdump_core/db_access.py` — 只读快照 + sqlcipher 明文导出
  - `wxdump_core/chat_store.py` / `msg_render.py` — 联系人/消息模型与渲染
  - `wxdump_core/media.py` — 账号级媒体密钥派生 + 图片 V2 格式解密（AES-ECB + 单字节 XOR，
    纯 Python AES 兜底，不强制依赖 cryptography）
  - `wxdump_core/exporters.py` — 七格式导出（DOCX 为 zipfile+OOXML 零依赖实现，图片内嵌）
  - `wxdump_core/web_server.py` / `mcp_server.py` — 两个入口层
- 欢迎提交 Issue / PR（新格式、新消息类型渲染、新平台适配等）。**不接受任何以读取他人数据为目的的功能请求。**
- 致谢：密钥挂点定位思路参考了 [wxchat-export](https://github.com/lopleec/wxchat-export) 与
  [wcdb-key-tool](https://github.com/TANGandXUE/wcdb-key-tool) 的公开研究。
