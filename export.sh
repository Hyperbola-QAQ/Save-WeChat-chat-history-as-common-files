#!/usr/bin/env bash
# =============================================================
# export.sh —— 一键导出全部微信聊天记录（复用已缓存密钥，全程离线）
#
#   ./export.sh              导出全部会话（全部格式 + 图片）到 ./export/
#   ./export.sh --help       查看全部选项
#
# 与 start.sh 的区别：
#   start.sh  = 抓密钥 + 起 Web 界面（首次使用，需要微信在线 + gdb）
#   export.sh = 已有密钥后，一键把「现在的」全部聊天记录导成通用文件
#                （不需要微信在线、不需要 gdb、不联网）
# =============================================================
set -euo pipefail
cd "$(dirname "$0")"

# ---------- 输出样式 ----------
if [ -t 1 ]; then
    C_B=$'\033[1m'; C_C=$'\033[36m'; C_G=$'\033[32m'; C_Y=$'\033[33m'; C_R=$'\033[31m'; C_0=$'\033[0m'
else
    C_B=""; C_C=""; C_G=""; C_Y=""; C_R=""; C_0=""
fi
say()  { printf '%s== %s%s\n' "$C_C" "$*" "$C_0"; }
ok()   { printf '%s[OK]%s %s\n' "$C_G" "$C_0" "$*"; }
warn() { printf '%s[!]%s %s\n' "$C_Y" "$C_0" "$*"; }
bad()  { printf '%s[!!]%s %s\n' "$C_R" "$C_0" "$*"; }
die()  { bad "$*"; exit 1; }

usage() {
cat <<'USAGE'
用法: ./export.sh [选项]

  --out DIR          输出目录（默认 ./export）
  --formats LIST     导出格式，逗号分隔
                     可选 csv,txt,docx,db,md,jsonl,html
                     默认 csv,txt,md,html,docx,db,jsonl（全部）
  --no-images        不导出图片（默认导出）
  --all-variants     图片导出全部变体（高清/原图/缩略图），默认每张只导最优版本
  --with-voice       导出语音为音频文件（voice/ 子目录）
  --zip              额外打包一个 zip
  --clean            导出前清空输出目录（需二次确认）
  --prune            清理输出目录残留：源库已不存在的会话目录、改名后的旧产物、
                     以及没有被任何记录引用的孤儿图片
  --root DIR         微信数据目录（xwechat_files 父目录，默认自动发现）
  --check            只做体检，不导出
  -h, --help         本帮助

说明:
  * 复用 .wxdump/ 下已缓存的密钥（passphrase / db_keys / media_key），
    不会重新抓密钥，因此不需要微信在线、不需要 gdb、不需要 sudo。
  * 微信正在运行时可拿到最新数据（脚本会先刷新明文缓存再导出）。
  * 导出是「全量重新生成 + 同名覆盖」，不是增量追加：
    每个会话的 txt/csv/html/docx/db/jsonl 都会按当前源库数据重写，
    新消息自动出现，旧消息若在微信里被删除也会随之消失。
  * 唯一不会自动清理的是「源库中已不存在的会话」和「上一轮导出遗留的孤儿图片」
    （例如微信补齐原图后，旧缩略图文件会失去引用），需要时用 --prune 清理。
USAGE
}

# ---------- 默认参数 ----------
OUT="./export"
FORMATS="csv,txt,md,html,docx,db,jsonl"
WITH_IMAGES=1
ALL_VARIANTS=0
WITH_VOICE=0
MAKE_ZIP=0
DO_CLEAN=0
DO_PRUNE=0
CHECK_ONLY=0
ROOT=""

while [ $# -gt 0 ]; do
    case "$1" in
        --out)         OUT="${2:?--out 需要参数}"; shift 2 ;;
        --formats)     FORMATS="${2:?--formats 需要参数}"; shift 2 ;;
        --root)        ROOT="${2:?--root 需要参数}"; shift 2 ;;
        --no-images)   WITH_IMAGES=0; shift ;;
        --all-variants) ALL_VARIANTS=1; shift ;;
        --with-voice)  WITH_VOICE=1; shift ;;
        --zip)         MAKE_ZIP=1; shift ;;
        --clean)       DO_CLEAN=1; shift ;;
        --prune)       DO_PRUNE=1; shift ;;
        --check)       CHECK_ONLY=1; shift ;;
        -h|--help)     usage; exit 0 ;;
        *)             bad "未知选项: $1"; usage; exit 1 ;;
    esac
done

echo "${C_B}──────────────────────────────────────────────${C_0}"
echo "${C_B}  wxdump 一键导出（复用既有密钥 · 全程离线）${C_0}"
echo "${C_B}──────────────────────────────────────────────${C_0}"

# ---------- 1) 依赖检查 ----------
say "检查依赖"
command -v python3 >/dev/null 2>&1 || die "未安装 python3（Arch: sudo pacman -S python）"
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' \
    || die "需要 Python 3.10+（当前 $(python3 -V 2>&1)）"
command -v sqlcipher >/dev/null 2>&1 \
    || die "未安装 sqlcipher（Arch: sudo pacman -S sqlcipher）——解密数据库必需"
ok "python3 $(python3 -V 2>&1 | cut -d' ' -f2) / sqlcipher 就绪"

# ---------- 2) 既有密钥检查 ----------
say "检查已缓存密钥"
KEYS=".wxdump/db_keys.json"
PASS=".wxdump/passphrase.json"
MEDIA=".wxdump/media_key.json"

if [ -f "$KEYS" ] && [ -s "$KEYS" ]; then
    ok "数据库密钥已缓存: $KEYS"
elif [ -f "$PASS" ] && [ -s "$PASS" ]; then
    ok "passphrase 已缓存（将自动派生各库密钥）: $PASS"
else
    bad "没有可用密钥。首次使用请先运行: ./start.sh"
    echo "    （start.sh 会引导你抓取密钥并打开导出界面；抓完密钥后本脚本即可反复使用）"
    exit 1
fi

if [ -f "$MEDIA" ] && [ -s "$MEDIA" ]; then
    ok "媒体密钥已缓存（图片可解密）: $MEDIA"
elif [ "$WITH_IMAGES" = "1" ]; then
    warn "未找到媒体密钥缓存；若本机有 kvcomm 统计文件会自动派生，否则图片将被跳过"
fi

# ---------- 3) 账号与数据量 ----------
say "检查微信数据"
if [ -n "$ROOT" ]; then
    ROOT_ARG=(--root "$ROOT")
else
    ROOT_ARG=()
fi

ACCOUNT_INFO=$(python3 - "${ROOT_ARG[@]}" <<'PYEOF' 2>/dev/null || true
import sys
sys.path.insert(0, ".")
from pathlib import Path
from wxdump_core.chat_store import ChatStore
root = None
if "--root" in sys.argv:
    root = Path(sys.argv[sys.argv.index("--root") + 1]).expanduser()
s = ChatStore(custom_root=root)
s.ensure_ready()
cs = [c for c in s.list_contacts() if c["msg_count"] > 0]
print(f"{s.account.name}\t{len(cs)}\t{sum(c['msg_count'] for c in cs)}")
PYEOF
)
if [ -z "$ACCOUNT_INFO" ]; then
    die "未找到可用的微信账号目录。请确认微信 4.x 已在本机登录过；非默认位置用 --root 指定"
fi
ACC_NAME=$(printf '%s' "$ACCOUNT_INFO" | cut -f1)
CHAT_COUNT=$(printf '%s' "$ACCOUNT_INFO" | cut -f2)
MSG_COUNT=$(printf '%s' "$ACCOUNT_INFO" | cut -f3)
ok "账号 $ACC_NAME：$CHAT_COUNT 个会话 / $MSG_COUNT 条消息"

if [ "$CHECK_ONLY" = "1" ]; then
    ok "体检通过（--check 模式，未导出）"
    exit 0
fi

# ---------- 4) 清理输出目录 ----------
if [ "$DO_CLEAN" = "1" ]; then
    if [ -d "$OUT" ] && [ -n "$(ls -A "$OUT" 2>/dev/null)" ]; then
        SIZE=$(du -sh "$OUT" 2>/dev/null | cut -f1)
        warn "将清空输出目录: $OUT（当前占用 $SIZE）"
        if [ -t 0 ]; then
            printf '确认清空? [y/N] '
            read -r ans
            case "$ans" in y|Y|yes|YES) ;; *) say "已取消"; exit 0 ;; esac
        else
            die "非交互终端下 --clean 需要显式确认，请手动清空后再执行"
        fi
        python3 - "$OUT" <<'PYEOF'
import shutil, sys
shutil.rmtree(sys.argv[1], ignore_errors=True)
PYEOF
        ok "已清空 $OUT"
    fi
fi

# ---------- 5) 导出 ----------
say "开始导出 → $OUT"
say "格式: $FORMATS"
[ "$WITH_IMAGES" = "1" ] && say "图片: 开启$([ "$ALL_VARIANTS" = "1" ] && echo '（全部变体）' || echo '（每张最优版本）')"
[ "$WITH_VOICE" = "1" ] && say "语音: 开启"

EXPORT_ARGS=(--all --formats "$FORMATS" --out "$OUT")
[ "$WITH_IMAGES" = "1" ] && EXPORT_ARGS+=(--with-images)
[ "$ALL_VARIANTS" = "1" ] && EXPORT_ARGS+=(--image-variants all)
[ "$WITH_VOICE" = "1" ] && EXPORT_ARGS+=(--with-voice)
[ "$MAKE_ZIP" = "1" ] && EXPORT_ARGS+=(--zip)
[ -n "$ROOT" ] && EXPORT_ARGS+=(--root "$ROOT")

python3 wxdump.py export "${EXPORT_ARGS[@]}"
rc=$?
[ $rc -ne 0 ] && die "导出失败（退出码 $rc）"

# ---------- 6) 清理源库中已不存在的会话残留 ----------
if [ "$DO_PRUNE" = "1" ]; then
    say "清理会话残留与孤儿图片"
    python3 - "$OUT" "${ROOT_ARG[@]}" <<'PYEOF'
import json as _json
import shutil
import sqlite3 as _sqlite3
import sys
from pathlib import Path

out = Path(sys.argv[1]).resolve()
root = None
if "--root" in sys.argv:
    root = Path(sys.argv[sys.argv.index("--root") + 1]).expanduser()

sys.path.insert(0, ".")
live = {}
try:
    from wxdump_core.chat_store import ChatStore
    s = ChatStore(custom_root=root)
    live = {c["wxid"]: c["name"] for c in s.list_contacts()}
except Exception as e:
    print(f"[!] 无法读取当前会话列表，跳过清理: {e}")
    sys.exit(0)

import re as _re

def _safe(name: str) -> str:
    return _re.sub(r'[\\/:*?"<>|\s]+', "_", name.strip())[:60] or "contact"

# ---------- 图片级清理：删掉「没有任何记录引用」的孤儿图片 ----------
# 产生原因：某一轮导出时微信本地只有缩略图（文件名为 xxx_t.jpg），
# 下一轮补齐原图后改名为 xxx.jpg，旧的缩略图就变成了没人引用的孤儿。
_IMG_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".wxgf"}


def _referenced_images(d: Path) -> tuple[set[str], bool]:
    """收集该会话产物中真正被引用的图片文件名。

    返回 (引用集合, 是否拿到可信来源)。可信来源 = 至少成功解析了一个
    jsonl 记录，或成功查询了一次 db。没有可信来源时调用方必须跳过删除。
    """
    refs: set[str] = set()
    trusted = False

    for jf in sorted(d.glob("*-聊天记录.jsonl")):
        parsed = 0
        try:
            with jf.open(encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = _json.loads(line)
                    except ValueError:
                        continue
                    parsed += 1
                    for p in rec.get("images") or []:
                        refs.add(Path(p).name)
                    for m in rec.get("image_meta") or []:
                        p = m.get("path")
                        if p:
                            refs.add(Path(p).name)
        except OSError:
            continue
        if parsed:
            trusted = True

    for dbf in sorted(d.glob("*-聊天记录.db")):
        try:
            con = _sqlite3.connect(f"file:{dbf}?mode=ro", uri=True)
            for (col,) in con.execute("SELECT images FROM messages WHERE images IS NOT NULL"):
                if not col:
                    continue
                try:
                    items = _json.loads(col)
                except ValueError:
                    continue
                for p in items or []:
                    refs.add(Path(p).name)
            con.close()
            trusted = True
        except Exception:
            continue

    return refs, trusted


def _prune_orphan_images(d: Path) -> int:
    """删除会话 images/ 下未被任何记录引用的图片文件。返回删除数量。"""
    img_dir = d / "images"
    if not img_dir.is_dir():
        return 0
    refs, trusted = _referenced_images(d)
    if not trusted:
        print(f"    跳过 {d.name} 的图片清理：没有可读的 jsonl/db 引用来源")
        return 0
    n = 0
    for f in sorted(img_dir.iterdir()):
        if not f.is_file() or f.name in refs:
            continue
        if f.suffix.lower() not in _IMG_EXT:
            continue      # 不碰非图片文件
        f.unlink(missing_ok=True)
        print(f"    已删除孤儿图片: {f.relative_to(out)}")
        n += 1
    return n


removed = 0
orphan_imgs = 0
for d in sorted(out.iterdir() if out.is_dir() else []):
    if not d.is_dir():
        continue
    if d.name not in live:
        # 源库中已不存在的会话 → 整个目录都是残留
        if not any(d.glob("*.html")):
            continue      # 不是本工具生成的会话目录，保守起见不动
        shutil.rmtree(d, ignore_errors=True)
        print(f"    已删除残留会话目录: {d.name}")
        removed += 1
        continue

    # 会话还在，但群/好友改过名 → 目录里留着旧文件名前缀的旧产物。
    # 只保留当前会话名对应的那一套，其余按旧名删除。
    cur = f"{_safe(live[d.name])}-聊天记录"
    for f in list(d.glob("*")):
        if f.is_dir():
            continue
        stem = f.name.rsplit(".", 1)[0]
        if stem == cur:
            continue
        if stem.endswith("-聊天记录"):   # 只动本工具生成的文件，不碰用户自放的文件
            f.unlink(missing_ok=True)
            print(f"    已删除改名残留: {f.relative_to(out)}")
            removed += 1

    # 图片级孤儿清理（在改名残留清理之后做，避免旧 jsonl 的引用把孤儿留住）
    orphan_imgs += _prune_orphan_images(d)

print(f"    共清理 {removed} 个残留，{orphan_imgs} 个孤儿图片")
PYEOF
fi

# ---------- 7) 统计 + 生成索引页 ----------
say "生成索引页"
python3 - "$OUT" "${ROOT_ARG[@]}" <<'PYEOF'
import html, sys
from pathlib import Path

out = Path(sys.argv[1]).resolve()
root = None
if "--root" in sys.argv:
    root = Path(sys.argv[sys.argv.index("--root") + 1]).expanduser()

sys.path.insert(0, ".")
names, counts = {}, {}
account_name = ""
try:
    from wxdump_core.chat_store import ChatStore
    s = ChatStore(custom_root=root)
    account_name = s.account.name
    for c in s.list_contacts():
        names[c["wxid"]] = c["name"]
        counts[c["wxid"]] = c["msg_count"]
except Exception:
    pass

sessions = []
for d in sorted(out.iterdir() if out.is_dir() else []):
    if not d.is_dir():
        continue
    htmls = sorted(d.glob("*.html"))
    if not htmls:
        continue
    wxid = d.name
    img_dir = d / "images"
    imgs = sorted(p.name for p in img_dir.glob("*")) if img_dir.is_dir() else []
    formats = {}
    for ext in ("csv", "txt", "md", "html", "docx", "db", "jsonl"):
        hit = sorted(d.glob(f"*.{ext}"))
        if hit:
            formats[ext] = hit[0].name
    sessions.append({
        "name": names.get(wxid, wxid),
        "wxid": wxid,
        "count": counts.get(wxid, 0),
        "html": htmls[0].name,
        "imgs": len(imgs),
        "formats": formats,
    })

# ---------- manifest.json（机器可读，供 agent 直接消费）----------
import json
from datetime import datetime

manifest = {
    "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    "account": account_name,
    "session_count": len(sessions),
    "message_count": sum(x["count"] for x in sessions),
    "image_count": sum(x["imgs"] for x in sessions),
    "schema": {
        "jsonl": {
            "time": "本地时间 YYYY-MM-DD HH:MM:SS",
            "timestamp": "Unix 秒级时间戳",
            "server_id": "微信侧稳定消息 ID（可用于去重/增量更新）",
            "sender": "发送者原始 wxid（稳定标识符）",
            "sender_name": "发送者可读昵称",
            "type": "消息类型名",
            "type_code": "微信内部类型码",
            "content": "消息正文（图片消息为 [图片 ↓ 相对路径]）",
            "images": "图片相对路径数组",
            "image_meta": "图片元数据：path/variant/format/bytes/width/height",
        },
        "csv": {"columns": ["时间", "发送者", "发送者wxid", "类型", "内容"]},
        "db": {"table": "messages",
               "columns": ["time", "timestamp", "sender", "sender_wxid", "type",
                           "type_code", "content", "voice", "transcript", "images"]},
    },
    "sessions": [
        {
            "name": x["name"],
            "wxid": x["wxid"],
            "message_count": x["count"],
            "image_count": x["imgs"],
            "dir": x["wxid"],
            "files": x["formats"],
        }
        for x in sessions
    ],
}
(out / "manifest.json").write_text(
    json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
print(f"[+] 机器可读索引: {out / 'manifest.json'}")

rows = "\n".join(
    f'<tr><td class="n">{html.escape(x["name"])}</td>'
    f'<td class="c">{x["count"]}</td>'
    f'<td class="c">{x["imgs"]}</td>'
    f'<td><a href="{html.escape(x["wxid"])}/{html.escape(x["html"])}">打开 →</a></td></tr>'
    for x in sessions
)

page = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>微信聊天记录导出索引</title>
<style>
 body{{font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;
      max-width:960px;margin:40px auto;padding:0 20px;color:#1a1a1a;background:#fafafa}}
 h1{{font-size:22px;margin-bottom:6px}}
 p.sub{{color:#666;margin:0 0 24px;font-size:13px}}
 table{{width:100%;border-collapse:collapse;background:#fff;
        border:1px solid #e3e3e3;border-radius:8px;overflow:hidden}}
 th,td{{padding:9px 14px;border-bottom:1px solid #eee;font-size:14px;text-align:left}}
 th{{background:#f2f2f2;font-weight:600;color:#333}}
 tr:last-child td{{border-bottom:none}}
 td.c{{text-align:right;font-variant-numeric:tabular-nums;color:#666;width:90px}}
 td.n{{font-weight:500}}
 a{{color:#0b6bcb;text-decoration:none}} a:hover{{text-decoration:underline}}
</style></head><body>
<h1>微信聊天记录导出索引</h1>
<p class="sub">共 {len(sessions)} 个会话 · 点击「打开」查看该会话的完整聊天记录（含内嵌图片）</p>
<table><thead><tr><th>会话</th><th style="text-align:right">消息数</th>
<th style="text-align:right">图片数</th><th>查看</th></tr></thead>
<tbody>{rows}</tbody></table>
</body></html>
"""

(out / "index.html").write_text(page, encoding="utf-8")
print(f"[+] 索引页: {out / 'index.html'}")
PYEOF

# ---------- 8) 汇总 ----------
say "导出完成"
python3 - "$OUT" <<'PYEOF'
import sys
from pathlib import Path

out = Path(sys.argv[1])
files = [p for p in out.rglob("*") if p.is_file()]
by_ext = {}
for p in files:
    by_ext.setdefault(p.suffix.lower() or "(无扩展名)", 0)
    by_ext[p.suffix.lower() or "(无扩展名)"] += 1
total = sum(p.stat().st_size for p in files)

imgs = sum(v for k, v in by_ext.items() if k in (".jpg", ".png", ".gif", ".webp", ".wxgf"))
print(f"    会话目录: {sum(1 for p in out.iterdir() if p.is_dir())}")
print(f"    文件总数: {len(files)}")
print(f"    其中图片: {imgs}")
for ext in sorted(by_ext):
    if ext not in (".jpg", ".png", ".gif", ".webp", ".wxgf"):
        print(f"    {ext:<14}{by_ext[ext]}")
print(f"    总体积  : {total / 1024 / 1024:.1f} MB")
PYEOF

echo
ok "全部完成 —— 在浏览器打开索引页即可逐个查看:"
echo "    ${C_C}$(pwd)/$OUT/index.html${C_0}"
