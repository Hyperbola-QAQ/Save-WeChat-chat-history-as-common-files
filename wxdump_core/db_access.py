"""sqlcipher 访问封装：快照隔离 + 整库解密为明文 SQLite（供标准库 sqlite3 读取）。

设计：sqlcipher CLI 只用来做一件事——把加密库导出成明文库（sqlcipher_export）。
后续所有查询走 Python sqlite3，避开 CLI 文本输出解析的转义问题。
所有操作都先复制快照（含 -wal/-shm），绝不写原库，避免干扰运行中的微信。
明文库缓存在 <项目>/.wxdump/plain/，源库更新（mtime 变化）时自动重新解密。
"""
from __future__ import annotations

import fcntl
import os
import shutil
import sqlite3
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .key_derive import load_cached_keys
from .paths import WORK_DIR

SNAPSHOT_ROOT = WORK_DIR / "snapshot"
PLAIN_ROOT = WORK_DIR / "plain"
LOCK_ROOT = WORK_DIR / "locks"

#: 快照/明文库目录权限收紧（内含解密后的聊天记录，仅本人可读）
for _d in (SNAPSHOT_ROOT, PLAIN_ROOT, LOCK_ROOT):
    try:
        _d.mkdir(parents=True, exist_ok=True)
        os.chmod(_d, 0o700)
    except OSError:
        pass


def require_sqlcipher() -> str:
    bin_path = shutil.which("sqlcipher")
    if not bin_path:
        raise RuntimeError("未安装 sqlcipher: sudo apt install sqlcipher")
    return bin_path


def _private_dir(path: Path) -> Path:
    """确保目录存在且权限为 700（聊天记录目录仅本人可读）。"""
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def source_stamp(db_path: Path) -> float:
    """源库（含 -wal）的最新 mtime，作为缓存新鲜度基准。

    微信运行中新消息先落 WAL，主库 mtime 可能不变——只看主库会命中过期缓存，
    导致导出的是旧数据。因此必须把 wal 的 mtime 一并纳入。
    （-shm 是可重建的共享内存索引，不参与新鲜度判定，否则微信开着就会反复重解密。）
    """
    stamps = [db_path.stat().st_mtime]
    wal = db_path.with_name(db_path.name + "-wal")
    if wal.exists():
        stamps.append(wal.stat().st_mtime)
    return max(stamps)


def snapshot_db(db_path: Path) -> Path:
    """复制 db（含 -wal/-shm）到快照目录，返回快照路径。"""
    sub = SNAPSHOT_ROOT / db_path.parent.name
    _private_dir(sub)
    _private_dir(SNAPSHOT_ROOT)
    dst = sub / db_path.name
    newest = source_stamp(db_path)
    if not dst.exists() or dst.stat().st_mtime < newest:
        shutil.copy2(db_path, dst)
        for ext in ("-wal", "-shm"):
            src = db_path.with_name(db_path.name + ext)
            target = dst.with_name(dst.name + ext)
            if src.exists():
                shutil.copy2(src, target)
            else:
                target.unlink(missing_ok=True)
        # 快照 mtime 提到源库最新时刻，作为缓存键
        os.utime(dst, (newest, newest))
    return dst


@contextmanager
def _db_lock(db_path: Path):
    """按库粒度的跨进程互斥锁（flock），避免并发解密互相踩踏。"""
    LOCK_ROOT.mkdir(parents=True, exist_ok=True)
    lock_file = LOCK_ROOT / (db_path.parent.name + "__" + db_path.name + ".lock")
    fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def cached_rel_path(db_path: Path) -> str:
    """由库绝对路径反推密钥缓存键（相对 db_storage 的路径，或按文件名匹配）。"""
    keys = load_cached_keys()
    parts = db_path.parts
    for i, part in enumerate(parts):
        if part == "db_storage" and i + 1 < len(parts):
            rel = "/".join(parts[i + 1:])
            if rel in keys:
                return rel
    for rel in keys:
        if rel.endswith("/" + db_path.name) or rel == db_path.name:
            return rel
    raise RuntimeError(f"无缓存密钥: {db_path}（先运行 capture-key 派生密钥）")


def get_enc_key(db_path: Path) -> str:
    entry = load_cached_keys().get(cached_rel_path(db_path))
    if not entry:
        raise RuntimeError(f"无缓存密钥: {db_path}")
    return entry["enc_key"]


def ensure_plain(db_path: Path) -> Path:
    """确保该库有最新的明文解密副本，返回明文库路径（<项目>/.wxdump/plain/<组>/<名>.db）。

    并发安全：按库加 flock 互斥，解密写入唯一临时文件后 os.replace() 原子落位，
    避免多进程同时删/写同一个目标导致的 "readonly database" / "database is locked"。
    """
    out = PLAIN_ROOT / db_path.parent.name / db_path.name
    _private_dir(out.parent)
    stamp = source_stamp(db_path)
    if out.exists() and out.stat().st_mtime >= stamp:
        return out

    with _db_lock(db_path):
        # 拿锁后重新判定：可能已被别的进程解密好了
        stamp = source_stamp(db_path)
        if out.exists() and out.stat().st_mtime >= stamp:
            return out

        snap = snapshot_db(db_path)
        key = get_enc_key(db_path)
        _private_dir(out.parent)

        # 唯一临时路径 → 解密 → os.replace() 原子落位
        tmp_fd, tmp_name = tempfile.mkstemp(
            prefix=out.name + ".", suffix=".tmp", dir=str(out.parent))
        os.close(tmp_fd)
        tmp = Path(tmp_name)
        tmp.unlink(missing_ok=True)  # 交给 sqlcipher 自己创建
        try:
            proc = subprocess.run(
                [require_sqlcipher(), str(snap),
                 f'PRAGMA key="x\'{key}\'"; '
                 f"ATTACH DATABASE '{tmp}' AS plain KEY ''; "
                 "SELECT sqlcipher_export('plain'); DETACH plain;"],
                capture_output=True, text=True,
            )
            if proc.returncode != 0 or not tmp.exists():
                raise RuntimeError(
                    f"解密失败 {db_path.name}: {proc.stderr.strip()[:300]}")
            os.chmod(tmp, 0o600)
            os.replace(tmp, out)   # 原子落位，读方永远看到完整库
        finally:
            tmp.unlink(missing_ok=True)
        os.utime(out, (stamp, stamp))
    return out


def open_plain(db_path: Path) -> sqlite3.Connection:
    """解密（或取缓存）并以只读方式打开，返回 sqlite3.Connection。"""
    plain = ensure_plain(db_path)
    conn = sqlite3.connect(f"file:{plain}?mode=ro", uri=True)
    return conn
