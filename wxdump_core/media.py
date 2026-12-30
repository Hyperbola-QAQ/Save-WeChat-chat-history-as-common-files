"""微信 4.x 媒体（图片）解密与导出。

## 文件格式

微信 4.x 把图片落盘为加密的 `.dat`，主流格式是 **V2**::

    [15 字节头][AES-128-ECB 密文 a+16 字节][中间段（原样）][尾部 x 字节单字节 XOR]

头部布局::

    [0:6]   魔数 07 08 56 32 08 07
    [6:10]  a = AES 明文长度（小端 u32，通常 1024）
    [10:14] x = XOR 区长度（小端 u32）
    [14]    标志字节 0x01

`a+16` 的密文解密后是 `a` 字节明文 + 一个 16 字节 PKCS#7 填充块（0x10 × 16）。
`x` 之后的字节是整个文件里**最后** x 字节（中间段不加密，仅尾部做单字节 XOR 混淆）。
小文件（无中间段）总长 = 15 + a + 16 + x。

## 密钥

密钥是**账号级**的（同一账号所有图片共用一把），可从本机离线派生，无需微信进程在线::

    code    ← ~/.xwechat/net/kvcomm/key_<code>_*.statistic 的文件名
    aes_key = MD5(f"{code}{wxid}") 的前 16 个十六进制字符（按 ASCII 字节当密钥用）
    xor_key = code & 0xFF

注意 aes_key 是 hex 字符串的**前 16 个 ASCII 字节**，不是 hex 解码后的 8 字节。

## 消息 ↔ 文件

消息行的 `packed_info_data`（protobuf）里内嵌一段 32 位 hex，就是本地文件名主干::

    msg/attach/<md5(会话 wxid)>/<年-月>/Img/<32位hex>.dat
    msg/attach/<md5(会话 wxid)>/<年-月>/Img/<32位hex>_t.dat   缩略图
    msg/attach/<md5(会话 wxid)>/<年-月>/Img/<32位hex>_h.dat   高清原图

## 已知边界

- **wxgf**：微信自研动图封装（头 `wxgf` + 内嵌 ICC + 自有帧格式），无法转成标准图片，
  本工具原样导出为 `.wxgf`；这类图片通常同时有 JPEG 缩略图可用。
- 未下载过原图的消息本地只有缩略图，无法凭空还原高清版。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .paths import WORK_DIR

# ---------- AES-128-ECB 解密（优先用 cryptography，缺失时回退纯 Python） ----------

try:  # pragma: no cover - 取决于环境
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    _HAVE_CRYPTOGRAPHY = True
except ImportError:  # pragma: no cover
    _HAVE_CRYPTOGRAPHY = False


def _build_sbox() -> list[int]:
    """按 AES 规范推导 S 盒（避免硬编码 256 项表）。"""
    sbox = [0] * 256
    p = q = 1
    while True:
        p = (p ^ ((p << 1) & 0xFF) ^ (0x1B if p & 0x80 else 0)) & 0xFF
        q ^= (q << 1) & 0xFF
        q ^= (q << 2) & 0xFF
        q ^= (q << 4) & 0xFF
        if q & 0x80:
            q ^= 0x09
        q &= 0xFF
        x = q ^ ((q << 1) | (q >> 7)) ^ ((q << 2) | (q >> 6)) ^ ((q << 3) | (q >> 5)) ^ ((q << 4) | (q >> 4))
        sbox[p] = (x ^ 0x63) & 0xFF
        if p == 1:
            break
    sbox[0] = 0x63
    return sbox


_SBOX = _build_sbox()
_INV_SBOX = [0] * 256
for _i, _v in enumerate(_SBOX):
    _INV_SBOX[_v] = _i


def _xtime(a: int) -> int:
    a <<= 1
    if a & 0x100:
        a = (a ^ 0x1B) & 0xFF
    return a


def _gmul(a: int, b: int) -> int:
    p = 0
    for _ in range(8):
        if b & 1:
            p ^= a
        a = _xtime(a)
        b >>= 1
    return p


def _expand_key(key: bytes) -> list[list[int]]:
    """AES-128 密钥扩展 → 11 个 16 字节轮密钥。"""
    nk, nr = 4, 10
    w = [list(key[4 * i:4 * i + 4]) for i in range(nk)]
    rcon = 1
    for i in range(nk, 4 * (nr + 1)):
        t = list(w[i - 1])
        if i % nk == 0:
            t = t[1:] + t[:1]                      # RotWord
            t = [_SBOX[b] for b in t]              # SubWord
            t[0] ^= rcon
            rcon = _xtime(rcon)
        w.append([w[i - nk][j] ^ t[j] for j in range(4)])
    return [sum(w[4 * r:4 * r + 4], []) for r in range(nr + 1)]


def _aes128_ecb_decrypt_py(key: bytes, data: bytes) -> bytes:
    """纯 Python AES-128-ECB 解密（cryptography 缺失时的兜底）。"""
    round_keys = _expand_key(key)
    out = bytearray()
    for base in range(0, len(data), 16):
        block = list(data[base:base + 16])
        if len(block) < 16:
            break
        state = [block[i] ^ round_keys[10][i] for i in range(16)]
        for rnd in range(9, 0, -1):
            # InvShiftRows：第 r 行右移 r 位（状态按列主序，索引 = 4*col + row）
            shifted = [0] * 16
            for col in range(4):
                for row in range(4):
                    shifted[4 * col + row] = state[4 * ((col - row) % 4) + row]
            # InvSubBytes
            state = [_INV_SBOX[b] for b in shifted]
            # AddRoundKey
            state = [state[i] ^ round_keys[rnd][i] for i in range(16)]
            # InvMixColumns
            mixed = [0] * 16
            for col in range(4):
                a0, a1, a2, a3 = state[4 * col:4 * col + 4]
                mixed[4 * col + 0] = _gmul(a0, 14) ^ _gmul(a1, 11) ^ _gmul(a2, 13) ^ _gmul(a3, 9)
                mixed[4 * col + 1] = _gmul(a0, 9) ^ _gmul(a1, 14) ^ _gmul(a2, 11) ^ _gmul(a3, 13)
                mixed[4 * col + 2] = _gmul(a0, 13) ^ _gmul(a1, 9) ^ _gmul(a2, 14) ^ _gmul(a3, 11)
                mixed[4 * col + 3] = _gmul(a0, 11) ^ _gmul(a1, 13) ^ _gmul(a2, 9) ^ _gmul(a3, 14)
            state = mixed
        # 最后一轮：InvShiftRows + InvSubBytes + AddRoundKey（无 InvMixColumns）
        shifted = [0] * 16
        for col in range(4):
            for row in range(4):
                shifted[4 * col + row] = state[4 * ((col - row) % 4) + row]
        state = [_INV_SBOX[b] for b in shifted]
        state = [state[i] ^ round_keys[0][i] for i in range(16)]
        out.extend(state)
    return bytes(out)


def aes_ecb_decrypt(key: bytes, data: bytes) -> bytes:
    """AES-128-ECB 解密（无填充处理）。"""
    if _HAVE_CRYPTOGRAPHY:
        dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
        return dec.update(data) + dec.finalize()
    return _aes128_ecb_decrypt_py(key, data)


# ---------- 密钥 ----------

CACHE_DIR = WORK_DIR
MEDIA_KEY_FILE = CACHE_DIR / "media_key.json"

KVCOMM_GLOBS = (
    ".xwechat/net/kvcomm/key_*_*.statistic",
    ".xwechat/ilink/kvcomm/key_*_*.statistic",
    ".xwechat/radium/ilink/*/kvcomm/key_*_*.statistic",
    "Library/Containers/com.tencent.xinWeChat/Data/.xwechat/net/kvcomm/key_*_*.statistic",
)

_STEM_RE = re.compile(rb"[0-9a-f]{32}")


@dataclass(frozen=True)
class MediaKey:
    """账号级媒体密钥。"""
    aes_key: bytes   # 16 字节（hex 串的前 16 个 ASCII 字符）
    xor_key: int     # 单字节 XOR
    code: int
    source: str = ""

    def describe(self) -> str:
        return (f"code={self.code} aes_key={self.aes_key.decode('ascii', 'replace')} "
                f"xor_key=0x{self.xor_key:02x}")


def clean_wxid(wxid: str) -> str:
    """去掉账号目录名的后缀：wxid_xxx_f122 → wxid_xxx。"""
    parts = wxid.split("_")
    if wxid.startswith("wxid_") and len(parts) >= 3:
        return "_".join(parts[:2])
    return wxid


def find_kvcomm_codes() -> list[tuple[int, Path]]:
    """在微信配置目录里找 MMKV 统计文件，返回 [(code, 路径)]。"""
    home = Path.home()
    found: list[tuple[int, Path]] = []
    seen: set[int] = set()
    for pattern in KVCOMM_GLOBS:
        for path in sorted(home.glob(pattern)):
            m = re.search(r"key_(\d+)_", path.name)
            if not m:
                continue
            code = int(m.group(1))
            if code not in seen:
                seen.add(code)
                found.append((code, path))
    return found


def derive_media_key(code: int, wxid: str, source: str = "") -> MediaKey:
    """由 kvcomm 的 code 与账号 wxid 派生账号级媒体密钥。"""
    clean = clean_wxid(wxid)
    aes_key = hashlib.md5(f"{code}{clean}".encode()).hexdigest()[:16].encode("ascii")
    return MediaKey(aes_key=aes_key, xor_key=code & 0xFF, code=code, source=source)


def load_media_key(wxid: str, account_dir: Path | None = None,
                   cache_dir: Path | None = None) -> MediaKey | None:
    """取得账号媒体密钥：先查缓存，再从 kvcomm 派生并验真。

    account_dir 给出时，会拿本地样本 .dat 验真（解密后须命中图片魔数）。
    """
    cache_dir = cache_dir or CACHE_DIR
    cache_file = cache_dir / MEDIA_KEY_FILE.name
    clean = clean_wxid(wxid)
    try:
        cached = json.loads(cache_file.read_text())
        entry = cached.get(clean)
        if entry:
            key = MediaKey(aes_key=entry["aes_key"].encode("ascii"),
                           xor_key=int(entry["xor_key"]),
                           code=int(entry["code"]),
                           source=entry.get("source", "cache"))
            if account_dir is None or _key_looks_right(key, account_dir):
                return key
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
        pass

    for code, path in find_kvcomm_codes():
        key = derive_media_key(code, clean, source=str(path))
        if account_dir is None or _key_looks_right(key, account_dir):
            _save_media_key(cache_dir, clean, key)
            return key
    return None


def _sample_media_files(account_dir: Path, limit: int = 12) -> list[Path]:
    """取几张本地 .dat 作为验真样本。"""
    attach = Path(account_dir) / "msg" / "attach"
    if not attach.is_dir():
        return []
    out: list[Path] = []
    for path in sorted(attach.rglob("*.dat")):
        out.append(path)
        if len(out) >= limit:
            break
    return out


def _key_looks_right(key: MediaKey, account_dir: Path) -> bool:
    """用本地样本验真：解密后应命中已知图片魔数。"""
    for path in _sample_media_files(account_dir):
        try:
            data = decrypt_media(path.read_bytes(), key)
        except (OSError, ValueError):
            continue
        if detect_ext(data) in ("jpg", "png", "gif", "webp", "wxgf"):
            return True
    return False


def _save_media_key(cache_dir: Path, wxid: str, key: MediaKey) -> None:
    cache_file = cache_dir / MEDIA_KEY_FILE.name
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        data: dict = {}
        if cache_file.exists():
            data = json.loads(cache_file.read_text())
        data[wxid] = {
            "aes_key": key.aes_key.decode("ascii"),
            "xor_key": key.xor_key,
            "code": key.code,
            "source": key.source,
        }
        cache_file.write_text(json.dumps(data, ensure_ascii=False, indent=1))
        cache_file.chmod(0o600)
    except OSError:
        pass


# ---------- 解密 ----------

MAGIC_JPEG = b"\xff\xd8\xff"
MAGIC_PNG = b"\x89PNG"
MAGIC_GIF = b"GIF8"
MAGIC_RIFF = b"RIFF"
MAGIC_WXGF = b"wxgf"


def detect_ext(data: bytes) -> str:
    """按魔数判断图片格式，返回扩展名（不含点）。"""
    if data.startswith(MAGIC_JPEG):
        return "jpg"
    if data.startswith(MAGIC_PNG):
        return "png"
    if data.startswith(MAGIC_GIF):
        return "gif"
    if data.startswith(MAGIC_RIFF):
        return "webp"
    if data.startswith(MAGIC_WXGF):
        return "wxgf"
    return "bin"


def image_size(data: bytes) -> tuple[int, int] | None:
    """零依赖读取图片像素尺寸（支持 JPEG / PNG / GIF），读不出返回 None。"""
    if data.startswith(MAGIC_PNG) and len(data) >= 24 and data[12:16] == b"IHDR":
        return (int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big"))
    if data.startswith(MAGIC_JPEG):
        off = 2
        sof = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
               0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
        while off + 9 < len(data):
            if data[off] != 0xFF:
                off += 1
                continue
            marker = data[off + 1]
            if marker == 0xFF:
                off += 1
                continue
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                off += 2
                continue
            seg = int.from_bytes(data[off + 2:off + 4], "big")
            if marker in sof:
                return (int.from_bytes(data[off + 7:off + 9], "big"),
                        int.from_bytes(data[off + 5:off + 7], "big"))
            if marker == 0xDA:
                break
            off += 2 + seg
        return None
    if data.startswith(MAGIC_GIF) and len(data) >= 10:
        return (int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little"))
    return None


def decrypt_media(data: bytes, key: MediaKey) -> bytes:
    """解密一个 V2 媒体文件，返回明文字节。"""
    if len(data) < 15 or data[:4] != b"\x07\x08V2":
        raise ValueError("不是微信 V2 媒体文件")
    a = int.from_bytes(data[6:10], "little")   # AES 明文长度
    x = int.from_bytes(data[10:14], "little")   # 尾部 XOR 区长度
    end = 15 + a + 16
    if end > len(data):
        raise ValueError("媒体文件长度不足")
    plain = aes_ecb_decrypt(key.aes_key, data[15:end])[:a]
    rest = data[end:]
    if x:
        if len(rest) < x:
            raise ValueError("XOR 区长度异常")
        middle, tail = rest[:-x], rest[-x:]
    else:
        middle, tail = rest, b""
    return plain + middle + bytes(b ^ key.xor_key for b in tail)


def extract_media_stem(packed_info_data: bytes | None) -> str:
    """从 packed_info_data（protobuf）里取出 32 位 hex 文件名主干。"""
    if not packed_info_data:
        return ""
    if isinstance(packed_info_data, str):
        packed_info_data = packed_info_data.encode("utf-8", "replace")
    m = _STEM_RE.search(packed_info_data)
    return m.group(0).decode("ascii") if m else ""


# ---------- 图片库 ----------

VARIANT_ORDER = ("hd", "normal", "thumb")
VARIANT_SUFFIX = {"normal": "", "thumb": "_t", "hd": "_h"}
VARIANT_LABEL = {"hd": "高清", "normal": "原图", "thumb": "缩略图"}
# 文件名后缀匹配顺序：先匹配具体后缀，最后才是无后缀的「原图」
_VARIANT_MATCH = (("thumb", "_t"), ("hd", "_h"), ("normal", ""))


class MediaLibrary:
    """某个会话的本地图片库：索引 + 解密 + 落盘。"""

    def __init__(self, account_dir: Path, session_wxid: str, key: MediaKey):
        self.account_dir = Path(account_dir)
        self.session_wxid = session_wxid
        self.key = key
        self._index: dict[str, dict[str, Path]] | None = None

    @property
    def attach_root(self) -> Path:
        """会话对应的图片目录（目录名 = md5(会话 wxid)）。"""
        digest = hashlib.md5(self.session_wxid.encode()).hexdigest()
        return self.account_dir / "msg" / "attach" / digest

    def index(self) -> dict[str, dict[str, Path]]:
        """索引本会话全部图片文件：{stem: {变体: 路径}}。"""
        if self._index is not None:
            return self._index
        index: dict[str, dict[str, Path]] = {}
        root = self.attach_root
        if root.is_dir():
            for path in root.rglob("*.dat"):
                name = path.name[:-4]
                for variant, suffix in _VARIANT_MATCH:
                    if name.endswith(suffix):
                        stem = name[:-len(suffix)] if suffix else name
                        index.setdefault(stem, {})[variant] = path
                        break
        self._index = index
        return index

    def variants_of(self, stem: str) -> dict[str, Path]:
        return self.index().get(stem, {})

    def decrypt(self, path: Path) -> bytes:
        return decrypt_media(path.read_bytes(), self.key)

    def extract(self, stem: str, out_dir: Path, timestamp: int,
                variants: str = "best") -> list[tuple[Path, str, str]]:
        """解密并落盘一张图片的所有（或最佳）变体。

        返回 [(落盘路径, 变体名, 扩展名)]。
        variants="best" 只导出一份最优且可直接显示的版本；"all" 导出全部变体。
        wxgf 是微信自研动图，无法直接显示：有缩略图替代时优先用缩略图。
        """
        avail = self.variants_of(stem)
        if not avail:
            return []
        order = [v for v in VARIANT_ORDER if v in avail]
        img_dir = out_dir / "images"
        results: list[tuple[Path, str, str]] = []
        for variant in order:
            src = avail[variant]
            try:
                data = self.decrypt(src)
            except (OSError, ValueError):
                continue
            ext = detect_ext(data)
            if variants != "all" and ext == "wxgf" and "thumb" in avail and variant != "thumb":
                continue  # 换成可显示的缩略图
            img_dir.mkdir(parents=True, exist_ok=True)
            name = f"{_stamp(timestamp)}_{stem}"
            if variant != "normal":
                name += VARIANT_SUFFIX[variant]
            name += f".{ext}"
            dst = img_dir / name
            dst.write_bytes(data)
            results.append((dst, variant, ext))
            if variants != "all":
                break
        return results


def _stamp(timestamp: int) -> str:
    try:
        return datetime.fromtimestamp(timestamp).strftime("%Y%m%d_%H%M%S")
    except (OSError, OverflowError, ValueError):
        return "00000000_000000"
