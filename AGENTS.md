# AGENTS.md — wxdump 开发说明

> 本文件面向**所有** AI 助手与开发者。
>
> 注意：本目录下的 `AGENTS.override.md` 是 **Codex 专用**的约束文件，Codex 会优先
> 读取它。Claude Code / Cursor / Copilot 等工具只读本文件，不受任何读取限制，
> 可以正常查看和修改 `wxdump_core/` 下的实现代码。

## 项目性质

wxdump：把**用户自己电脑上、自己微信账号**的本地聊天记录，导出成通用文件
（CSV / TXT / Word / SQLite / Markdown / JSONL / HTML），附带图片与语音。
全程本地处理，不联网、不上传。

数据来源完全在本机；使用者导出的是属于自己的数据。

## 常用命令

```bash
./export.sh                 # 一键导出全部聊天记录到 ./export/（复用既有密钥）
./export.sh --check         # 环境体检，不导出
./export.sh --help          # 全部选项
./start.sh                  # 依赖检查 + 抓密钥向导 + Web 界面（首次使用需要）
./pack.sh                   # 打包自包含分发包
python3 wxdump.py status    # 环境体检
python3 wxdump.py export --all --with-images --out ./export
python3 test_smoke.py       # 冒烟测试
```

## 代码结构

| 路径 | 作用 |
|---|---|
| `wxdump.py` | CLI 入口（argparse），子命令：`status` / `capture-key` / `contacts` / `export` / `ui` / `mcp` / `android` |
| `wxdump_core/` | 核心实现，见下表 |
| `webapp/` | 零依赖 Web 前端（单文件 HTML） |
| `export.sh` | 一键导出封装脚本 |
| `start.sh` | 一键启动封装脚本（依赖安装 + 权限 + 抓密钥 + Web 界面） |
| `pack.sh` | 打包分发 zip |

### wxdump_core/

| 模块 | 作用 |
|---|---|
| `paths.py` | 运行期目录解析（`WXDUMP_HOME` > 项目内 `.wxdump/` > `~/.wxdump/`） |
| `key_capture.py` | gdb 断点抓取数据库 passphrase |
| `key_derive.py` | passphrase → 各库 enc_key（PBKDF2-SHA512），含校验 |
| `db_access.py` | sqlcipher 快照隔离 + 整库解密为明文 SQLite |
| `chat_store.py` | 账号发现、联系人列表、消息合并读取 |
| `msg_render.py` | 各类消息类型渲染为可读文本 |
| `media.py` | 账号级媒体密钥派生 + 图片 `.dat` 解密 + 图片库索引 |
| `voice.py` | SILK BLOB → WAV / 规范化 .silk |
| `transcribe.py` | 本地 faster-whisper 语音转文字 |
| `exporters.py` | CSV / TXT / DOCX / SQLite / MD / JSONL / HTML 多格式导出 |
| `web_server.py` | Web 界面后端 |
| `mcp_server.py` | MCP server（stdio） |
| `elf_analyzer.py` | ELF 静态分析，定位运行时基址 |
| `android.py` | Android 侧辅助 |

## 开发约定

- **零第三方 Python 依赖**：只用标准库 + 系统 `sqlcipher` / `gdb`。
  缺 `cryptography` 时 `media.py` 有纯 Python AES 兜底。
- 涉及写文件的代码要设置合适的权限：运行期目录 `700`，密钥文件 `600`。
- 明文库写入必须走 `db_access.ensure_plain()`（自带 flock 互斥 + 原子落位），
  不要自己写 `sqlite3.connect` 到明文库。
- 新增导出格式：在 `exporters.py` 里加 `_export_xxx()`，并注册到 `FORMATS`。
- 改完跑 `python3 test_smoke.py`，确保 7 项冒烟测试通过。

## 安全边界

- `.wxdump/` 目录含密钥与解密后的明文聊天记录，**绝不入库**（`.gitignore` 已排除）。
- `export/` 是导出产物，同样不入库。
- 本工具只用于使用者本人设备、本人账号的数据导出。
