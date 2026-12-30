"""运行期数据目录（缓存 / 密钥 / 明文库 / 导出产物）的统一配置。

所有运行期数据都落在**项目目录内**的 `.wxdump/`，不再散落到用户主目录：
    <项目根>/.wxdump/
        passphrase.json     数据库 passphrase（抓自微信内存）
        db_keys.json        各库派生密钥
        media_key.json      账号级媒体密钥
        plain/              解密后的明文 SQLite
        snapshot/           加密库只读快照
        exports/            MCP 导出产物
        web-exports/        Web UI 导出产物
        transcripts/        语音转写缓存
        asr-models/         本地语音模型

该目录已在 .gitignore 中排除，**绝不入库**——里面的东西等同于你全部聊天记录的钥匙。

如需改到别处，设环境变量 `WXDUMP_HOME` 即可（优先级最高）。
"""
from __future__ import annotations

import os
from pathlib import Path

#: 项目根目录（wxdump_core/ 的上一级）
PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _resolve_home() -> Path:
    """确定运行期数据目录：环境变量 > 项目内 .wxdump/ > 用户主目录 .wxdump/。

    项目内目录优先（保持项目自包含）；若项目目录不可写则回退到主目录。
    """
    env = os.environ.get("WXDUMP_HOME")
    if env:
        return Path(env).expanduser().resolve()

    local = PROJECT_ROOT / ".wxdump"
    try:
        local.mkdir(parents=True, exist_ok=True)
        probe = local / ".writable"
        probe.write_text("", encoding="utf-8")
        probe.unlink()
        return local
    except OSError:
        # 项目目录只读（如装在 /opt 或 nfs 上）：退回主目录
        return Path.home() / ".wxdump"


#: 运行期数据根目录
WORK_DIR = _resolve_home()

#: 运行期子目录（全部含密钥/明文聊天记录，权限收紧到 700）
PRIVATE_DIRS = ("plain", "snapshot", "locks", "transcripts", "asr-models",
                "exports", "web-exports")


def _harden_work_dir() -> None:
    """把运行期目录权限收紧到 700 —— 里面是解密后的聊天记录与密钥。

    只对目录本身 chmod，不动已有文件的权限（文件各自在写入时设 600）。
    """
    try:
        os.chmod(WORK_DIR, 0o700)
    except OSError:
        pass
    for name in PRIVATE_DIRS:
        base = WORK_DIR / name
        if not base.is_dir():
            continue
        # 递归收紧：导出产物下还有会话目录、images/ 等二级子目录
        for path in (base, *base.rglob("*")):
            if not path.is_dir():
                continue
            try:
                os.chmod(path, 0o700)
            except OSError:
                pass


_harden_work_dir()


def work_path(*parts: str) -> Path:
    """拼接运行期数据目录下的路径。"""
    return WORK_DIR.joinpath(*parts)
