"""多格式导出：CSV / TXT / DOCX / SQLite .db / Markdown / JSONL（零第三方依赖）。

DOCX 通过 zipfile + 手写最小 OOXML 结构生成，无需 python-docx。
语音导出为可选增强：传入 voice_map 时，type=34 消息导出音频文件并在文本中引用。
图片导出为可选增强：传入 media（MediaLibrary）时，type=3 消息解密落盘到 images/
子目录并在文本中引用；HTML 内嵌 <img>，DOCX 内嵌图片本体。
"""
from __future__ import annotations

import csv
import dataclasses
import json
import re
import sqlite3
import zipfile
from datetime import datetime
from pathlib import Path

from .chat_store import ChatMessage

FORMATS = ("csv", "txt", "docx", "db", "md", "jsonl", "html")


def safe_filename(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|\s]+', "_", name.strip())[:60] or "contact"


def display_name(m: ChatMessage) -> str:
    """发送者的可读名。

    优先 sender_name（群成员/好友昵称），退回 sender。
    agent 读导出结果时需要知道「谁在说话」——裸 wxid 无法判断。
    """
    return m.sender_name or m.sender


def _strip_sender_prefix(text: str, sender: str) -> str:
    """去掉消息体自带的「发送者: 」前缀。

    微信把发送者前缀塞在 content 里，导出时又加了一层显示名，
    结果变成「wxid_x: wxid_x: 内容」。这里剥掉重复的那层。
    """
    if not text:
        return text
    prefix = f"{sender}:"
    if text.startswith(prefix):
        return text[len(prefix):].lstrip("\n")
    return text


def export_chat(messages: list[ChatMessage], contact_name: str, out_dir: Path,
                formats: list[str], voice_map: dict[int, bytes] | None = None,
                self_wxid: str | None = None, peer_wxid: str | None = None,
                transcripts: dict[int, str] | None = None,
                transcribe: bool = False, asr_model: str = "small",
                media=None, image_variants: str = "best",
                progress=None) -> list[Path]:
    """把一个联系人的消息导出为指定格式，返回生成的文件列表。

    voice_map: {server_id: 语音 silk BLOB}（来自 voice.collect_voices）。
    提供时对语音消息导出音频文件（voice/ 子目录，有 pilk 出 .wav，否则 .silk），
    文本渲染为 [语音 ↓ voice/xxx.wav (12")]。
    self_wxid / peer_wxid: 提供时发送者显示美化（本人→"我"，单聊对方→联系人名，
    群聊成员 wxid 原样保留）。
    transcripts: {server_id: 转写文本}（来自 transcribe.transcribe_voices），
    语音条目下附「↳ 转文字: …」。
    media: MediaLibrary（来自 ChatStore.media_library）。提供时解密导出图片，
    落盘到 images/ 子目录，文本渲染为 [图片 ↓ images/xxx.jpg]。
    image_variants: "best" 只导最优可显示版本，"all" 导出全部变体。
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    base = f"{safe_filename(contact_name)}-聊天记录"
    files: list[Path] = []

    if self_wxid:
        messages = [_pretty_sender(m, self_wxid, peer_wxid, contact_name) for m in messages]


    voice_paths: dict[int, Path] = {}
    if voice_map:
        messages, voice_files, voice_paths = _materialize_voices(
            messages, out_dir, voice_map, transcripts=transcripts)
        files.extend(voice_files)
        if transcribe and voice_paths:
            from .transcribe import has_engine, transcribe_voices
            if not has_engine():
                from .transcribe import TranscribeUnavailable
                raise TranscribeUnavailable(
                    "语音转文字需要 faster-whisper: "
                    "pip3 install --user --break-system-packages faster-whisper 'av<19'")
            fresh = transcribe_voices(voice_paths, asr_model, progress=progress)
            transcripts = {**(transcripts or {}), **fresh}
            messages = [_append_asr(m, transcripts) for m in messages]

    image_paths: dict[int, list[Path]] = {}
    if media is not None:
        messages, image_files, image_paths = _materialize_images(
            messages, out_dir, media, variants=image_variants)
        files.extend(image_files)

    for fmt in formats:
        fmt = fmt.lower().strip(".")
        if fmt == "csv":
            files.append(_export_csv(messages, out_dir / f"{base}.csv", contact_name))
        elif fmt == "txt":
            files.append(_export_txt(messages, out_dir / f"{base}.txt", contact_name))
        elif fmt == "docx" or fmt == "word":
            files.append(_export_docx(messages, out_dir / f"{base}.docx", contact_name,
                                      image_paths=image_paths))
        elif fmt == "db":
            files.append(_export_db(messages, out_dir / f"{base}.db", contact_name,
                                    voice_paths=voice_paths, transcripts=transcripts))
        elif fmt == "md":
            files.append(_export_md(messages, out_dir / f"{base}.md", contact_name))
        elif fmt in ("jsonl", "json"):
            files.append(_export_jsonl(messages, out_dir / f"{base}.jsonl", contact_name))
        elif fmt == "html":
            files.append(_export_html(messages, out_dir / f"{base}.html", contact_name,
                                      voice_paths=voice_paths, transcripts=transcripts))
        else:
            raise ValueError(f"不支持的格式: {fmt}（可选 {', '.join(FORMATS)}）")
    return files


def _append_asr(m: ChatMessage, transcripts: dict[int, str]) -> ChatMessage:
    """转写完成后在语音消息文本下追加转写行。"""
    asr = transcripts.get(m.server_id, "")
    if asr and m.msg_type == 34 and "↳ 转文字" not in m.text:
        return dataclasses.replace(m, text=f"{m.text}\n    ↳ 转文字: {asr}")
    return m


def _pretty_sender(m: ChatMessage, self_wxid: str, peer_wxid: str | None,
                   contact_name: str) -> ChatMessage:
    """发送者显示美化：本人→"我"，单聊对方→联系人名。

    ChatMessage.sender 保持原始 wxid（稳定标识符，程序可引用），
    sender_name 承载可读名（昵称/联系人名/"我"）。
    同时剥掉消息体里自带的「发送者: 」前缀，避免与显示名重复。
    """
    if m.sender == self_wxid:
        shown = "我"
    elif peer_wxid and m.sender == peer_wxid:
        shown = contact_name
    else:
        shown = display_name(m)

    # 消息体自带前缀时剥离（群消息前缀是 wxid，单聊也是 wxid，
    # 昵称可能与 prefix 不一致，故原始 sender 与显示名两种都试）
    text = m.text
    for cand in (m.sender, shown):
        stripped = _strip_sender_prefix(text, cand)
        if stripped != text:
            text = stripped
            break

    return dataclasses.replace(m, sender_name=shown, text=text)


def _materialize_voices(messages: list[ChatMessage], out_dir: Path, voice_map: dict[int, bytes],
                        transcripts: dict[int, str] | None = None
                        ) -> tuple[list[ChatMessage], list[Path], dict[int, Path]]:
    """把语音 BLOB 落盘为音频文件，返回 (文本替换后的消息, 音频文件, {server_id: 音频路径})。"""
    from .voice import export_voice_file, voice_length_ms

    out_files: list[Path] = []
    replaced: list[ChatMessage] = []
    voice_paths: dict[int, Path] = {}
    voice_dir = out_dir / "voice"
    voice_dir.mkdir(parents=True, exist_ok=True)
    for m in messages:
        if m.msg_type == 34 and m.server_id and m.server_id in voice_map:
            stem = f"{datetime.fromtimestamp(m.timestamp).strftime('%Y%m%d_%H%M%S')}_{m.server_id}"
            try:
                path, _ext = export_voice_file(voice_map[m.server_id], voice_dir / stem)
            except Exception:
                replaced.append(m)
                continue
            out_files.append(path)
            voice_paths[m.server_id] = path
            dur_s = voice_length_ms(m.content or "") / 1000
            ref = f"[语音 ↓ voice/{path.name}]"
            text = f"{ref} ({dur_s:.0f}\")" if dur_s >= 1 else ref
            asr = (transcripts or {}).get(m.server_id, "")
            if asr:
                text += f"\n    ↳ 转文字: {asr}"
            m2 = dataclasses.replace(m, text=text)
            replaced.append(m2)
        else:
            replaced.append(m)
    return replaced, out_files, voice_paths


def _materialize_images(messages: list[ChatMessage], out_dir: Path, media,
                        variants: str = "best"
                        ) -> tuple[list[ChatMessage], list[Path], dict[int, list[Path]]]:
    """解密图片并落盘到 images/。

    返回 (文本替换后的消息, 图片文件列表, {消息下标: 图片绝对路径})。
    消息的 images 字段存相对 out_dir 的路径（如 images/xxx.jpg）。
    """
    out_files: list[Path] = []
    replaced: list[ChatMessage] = []
    image_paths: dict[int, list[Path]] = {}
    for idx, m in enumerate(messages):
        if not m.media_stem:
            replaced.append(m)
            continue
        try:
            results = media.extract(m.media_stem, out_dir, m.timestamp, variants=variants)
        except (OSError, ValueError):
            replaced.append(m)
            continue
        if not results:
            replaced.append(m)
            continue
        paths = [p for p, _variant, _ext in results]
        out_files.extend(paths)
        image_paths[idx] = paths
        rels = [str(p.relative_to(out_dir)) for p in paths]
        text = "[图片 ↓ " + "；".join(rels) + "]"
        # 图片元数据：agent 常需要先知道尺寸/类型再决定是否读取图片文件
        meta = []
        for p, (_p, variant, ext) in zip(paths, results):
            item = {"path": str(p.relative_to(out_dir)), "variant": variant, "format": ext,
                    "bytes": p.stat().st_size}
            w, h = _image_size(p)
            if w and h:
                item["width"], item["height"] = w, h
            meta.append(item)
        replaced.append(dataclasses.replace(m, text=text, images=rels, image_meta=meta))
    return replaced, out_files, image_paths


def _image_size(path: Path) -> tuple[int, int]:
    """读取图片尺寸（纯 stdlib 解析文件头，失败返回 (0, 0)）。

    不依赖 Pillow——尺寸对 agent 判断「要不要读这张图」很关键，
    但不值得为此引入依赖或全量解码。
    """
    try:
        data = path.read_bytes()[:32]
        if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
            return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
        if data[:2] == b"\xff\xd8":  # JPEG：扫描 SOF 标记
            raw = path.read_bytes()
            i = 2
            while i < len(raw) - 9:
                if raw[i] != 0xFF:
                    i += 1
                    continue
                marker = raw[i + 1]
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                              0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    h = int.from_bytes(raw[i + 5:i + 7], "big")
                    w = int.from_bytes(raw[i + 7:i + 9], "big")
                    return w, h
                seg = int.from_bytes(raw[i + 2:i + 4], "big")
                i += 2 + seg
        if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
            return int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")
    except (OSError, ValueError, IndexError):
        pass
    return 0, 0


def pack_zip(files: list[Path], zip_path: Path) -> Path:
    """打包导出产物：保留相对目录结构（聊天记录与 images/ 一起进包）。

    保留结构后，HTML 里 images/xxx.jpg 的相对引用在解包后依然有效。
    """
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    root = zip_path.parent
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in files:
            try:
                arcname = f.relative_to(root)
            except ValueError:
                arcname = Path(f.name)
            zf.write(f, str(arcname))
    return zip_path


# ---------- 各格式实现 ----------

def _export_csv(messages: list[ChatMessage], path: Path, name: str) -> Path:
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        # 发送者拆成「昵称」+「wxid」两列：前者可读，后者可程序引用
        writer.writerow(["时间", "发送者", "发送者wxid", "类型", "内容"])
        for m in messages:
            writer.writerow([m.time_str, display_name(m), m.sender, m.type_name, m.text])
    return path


def _export_txt(messages: list[ChatMessage], path: Path, name: str) -> Path:
    lines = [f"与 {name} 的聊天记录（共 {len(messages)} 条）", "=" * 40, ""]
    lines += [f"[{m.time_str}] {display_name(m)}: {m.text}" for m in messages]
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _export_md(messages: list[ChatMessage], path: Path, name: str) -> Path:
    if messages:
        t0, t1 = messages[0].time_str, messages[-1].time_str
        header = f"# 与 {name} 的聊天记录\n\n共 {len(messages)} 条消息 | 时间范围 {t0} ~ {t1}\n\n---\n\n"
    else:
        header = f"# 与 {name} 的聊天记录\n\n（无消息）\n\n"
    body = "".join(f"[{m.time_str}] {display_name(m)}: {m.text}\n" for m in messages)
    path.write_text(header + body, encoding="utf-8")
    return path


def _export_jsonl(messages: list[ChatMessage], path: Path, name: str) -> Path:
    with open(path, "w", encoding="utf-8") as f:
        for m in messages:
            f.write(json.dumps(m.to_dict(), ensure_ascii=False) + "\n")
    return path


def _export_db(messages: list[ChatMessage], path: Path, name: str,
               voice_paths: dict[int, Path] | None = None,
               transcripts: dict[int, str] | None = None) -> Path:
    """语音以 BLOB 存入 voice 列（wav 字节，无 pilk 时为规范化 silk 字节）。"""
    path.unlink(missing_ok=True)
    conn = sqlite3.connect(path)
    # sender = 可读昵称，sender_wxid = 原始 wxid（稳定标识符，可程序引用）
    conn.execute("CREATE TABLE messages ("
                 "id INTEGER PRIMARY KEY, time TEXT, timestamp INTEGER, sender TEXT, "
                 "sender_wxid TEXT, type TEXT, type_code INTEGER, content TEXT, "
                 "voice BLOB, transcript TEXT, images TEXT)")
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO meta VALUES ('contact', ?)", (name,))
    conn.execute("INSERT INTO meta VALUES ('count', ?)", (str(len(messages)),))
    conn.execute("INSERT INTO meta VALUES ('voice_format', ?)",
                 (("wav" if voice_paths and any(p.suffix == ".wav" for p in voice_paths.values())
                   else "silk-norm"),))
    for m in messages:
        blob = None
        if voice_paths and m.server_id in voice_paths:
            blob = voice_paths[m.server_id].read_bytes()
        asr = (transcripts or {}).get(m.server_id)
        conn.execute(
            "INSERT INTO messages (time, timestamp, sender, sender_wxid, type, type_code, "
            "content, voice, transcript, images) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (m.time_str, m.timestamp, display_name(m), m.sender, m.type_name, m.msg_type,
             m.text, blob, asr,
             ";".join(m.images) if m.images else None),
        )
    conn.commit()
    conn.close()
    return path


_HTML_HEAD = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{title}</title>
<style>
 body{{font:14px/1.7 -apple-system,"Noto Sans CJK SC","Microsoft YaHei",sans-serif;background:#f5f6f8;margin:0;padding:24px}}
 .wrap{{max-width:860px;margin:0 auto}}
 h1{{font-size:20px}} .sub{{color:#888;margin-bottom:18px}}
 .m{{background:#fff;border-radius:8px;padding:8px 14px;margin:6px 0;box-shadow:0 1px 2px rgba(0,0,0,.05)}}
 .m.me{{background:#e7f2ff}}
 .t{{color:#999;font-size:12px;margin-right:8px}} .s{{font-weight:600}}
 audio{{height:32px;vertical-align:middle;max-width:260px}}
 .asr{{color:#555;font-size:13px;background:#f0f3f7;border-radius:6px;padding:4px 10px;margin-top:4px}}
 img.chat-img{{max-width:340px;max-height:480px;border-radius:6px;border:1px solid #e6e8eb;display:block;margin-top:6px}}
</style></head><body><div class="wrap">
<h1>{title}</h1>
<p class="sub">{sub}</p>
"""


def _html_escape(text: str) -> str:
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _export_html(messages: list[ChatMessage], path: Path, name: str,
                 voice_paths: dict[int, Path] | None = None,
                 transcripts: dict[int, str] | None = None) -> Path:
    """自包含单文件 HTML：语音内嵌 base64 <audio>（wav 可播；silk 显示为附件链接）。"""
    import base64

    if messages:
        sub = f"共 {len(messages)} 条消息 | {messages[0].time_str} ~ {messages[-1].time_str}"
    else:
        sub = "（无消息）"
    parts = [_HTML_HEAD.format(title=_html_escape(f"与 {name} 的聊天记录"), sub=sub)]
    for m in messages:
        voice_html = ""
        asr_html = ""
        vpath = voice_paths.get(m.server_id) if voice_paths else None
        if vpath is not None and m.msg_type == 34:
            dur_m = re.search(r'\((\d+)"\)$', m.text.split("\n")[0])
            label = "[语音]" + (f" ({dur_m.group(1)}\")" if dur_m else "")
            if vpath.suffix == ".wav":
                b64 = base64.b64encode(vpath.read_bytes()).decode()
                voice_html = (f'<br><audio controls preload="none" '
                              f'src="data:audio/wav;base64,{b64}"></audio>')
            else:  # 无 pilk 降级：浏览器不能直接播 silk，给保存提示
                voice_html = f'<br><span class="t">[语音文件 {_html_escape(vpath.name)}，需转换后播放]</span>'
            asr = (transcripts or {}).get(m.server_id, "")
            if asr:
                asr_html = f'<div class="asr">↳ 转文字: {_html_escape(asr)}</div>'
            text = label
        else:
            text = _html_escape(m.text)
        img_html = ""
        if m.images:
            img_html = "".join(
                f'<img class="chat-img" src="{_html_escape(p)}" alt="图片" loading="lazy">'
                for p in m.images)
            if m.msg_type == 3:
                text = "[图片]"
        parts.append(
            f'<div class="m{" me" if display_name(m) == "我" else ""}">'
            f'<span class="t">[{_html_escape(m.time_str)}]</span>'
            f'<span class="s">{_html_escape(display_name(m))}:</span> {text}{voice_html}{asr_html}{img_html}</div>\n')
    parts.append("</div></body></html>\n")
    path.write_text("".join(parts), encoding="utf-8")
    return path


# ---------- 零依赖 DOCX ----------

_DOC_CT = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/word/document.xml"
 ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>"""

_DOC_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>"""

_DOC_IMAGE_CT = {
    "png": '<Default Extension="png" ContentType="image/png"/>',
    "jpeg": '<Default Extension="jpeg" ContentType="image/jpeg"/>',
    "jpg": '<Default Extension="jpg" ContentType="image/jpeg"/>',
    "gif": '<Default Extension="gif" ContentType="image/gif"/>',
    "webp": '<Default Extension="webp" ContentType="image/webp"/>',
}

_DOC_NS = (
    'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
    'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
    'xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture"'
)

EMU_PER_INCH = 914400
MAX_IMAGE_INCH = 5.0


def _xml_escape(text: str) -> str:
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def _para(text: str, bold: bool = False, size: int = 21) -> str:
    rpr = f'<w:rPr><w:b/><w:sz w:val="{size}"/></w:rPr>' if bold else f'<w:rPr><w:sz w:val="{size}"/></w:rPr>'
    return (f'<w:p><w:pPr><w:spacing w:after="60"/></w:pPr>'
            f'<w:r>{rpr}<w:t xml:space="preserve">{_xml_escape(text)}</w:t></w:r></w:p>')


def _emu_size(data: bytes) -> tuple[int, int]:
    """按像素尺寸算 EMU（1 英寸 = 914400 EMU），宽度上限 MAX_IMAGE_INCH。"""
    from .media import image_size
    max_cx = int(MAX_IMAGE_INCH * EMU_PER_INCH)
    size = image_size(data)
    if not size:
        return max_cx, int(max_cx * 0.75)
    w, h = size
    if w <= 0 or h <= 0:
        return max_cx, int(max_cx * 0.75)
    cx = min(max_cx, int(w * EMU_PER_INCH / 96))
    return cx, max(1, int(cx * h / w))


def _image_para(rid: str, idx: int, cx: int, cy: int) -> str:
    """生成内嵌图片的 w:p 段落。"""
    return (
        '<w:p><w:pPr><w:spacing w:after="60"/></w:pPr><w:r><w:drawing>'
        '<wp:inline distT="0" distB="0" distL="0" distR="0">'
        f'<wp:extent cx="{cx}" cy="{cy}"/>'
        '<wp:effectExtent l="0" t="0" r="0" b="0"/>'
        f'<wp:docPr id="{idx}" name="图片{idx}"/>'
        '<wp:cNvGraphicFramePr><a:graphicFrameLocks noChangeAspect="1"/></wp:cNvGraphicFramePr>'
        '<a:graphic><a:graphicData '
        'uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
        '<pic:pic>'
        f'<pic:nvPicPr><pic:cNvPr id="{idx}" name="图片{idx}"/><pic:cNvPicPr/></pic:nvPicPr>'
        f'<pic:blipFill><a:blip r:embed="{rid}"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
        f'<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr>'
        '</pic:pic></a:graphicData></a:graphic>'
        '</wp:inline></w:drawing></w:r></w:p>'
    )


def _export_docx(messages: list[ChatMessage], path: Path, name: str,
                 image_paths: dict[int, list[Path]] | None = None) -> Path:
    body = [_para(f"与 {name} 的聊天记录", bold=True, size=36),
            _para(f"共 {len(messages)} 条消息", size=20)]
    if messages:
        body.append(_para(f"{messages[0].time_str} ~ {messages[-1].time_str}", size=20))
    media: list[tuple[str, bytes]] = []      # (扩展名, 图片字节)
    rels: list[str] = []                      # document.xml.rels 条目
    for idx, m in enumerate(messages):
        body.append(_para(f"[{m.time_str}] {display_name(m)}: {m.text}"))
        for p in (image_paths or {}).get(idx, []):
            try:
                data = p.read_bytes()
            except OSError:
                continue
            ext = p.suffix.lstrip(".").lower() or "png"
            if ext == "jpg":
                ext = "jpeg"          # 统一用标准扩展名，避免阅读器对 jpg 兼容性差异
            if ext not in _DOC_IMAGE_CT:
                continue
            name_ = f"image{len(media) + 1}.{ext}"
            rid = f"rIdImg{len(media) + 1}"
            media.append((ext, data))
            rels.append(f'<Relationship Id="{rid}" Type="http://schemas.openxmlformats.org'
                        f'/officeDocument/2006/relationships/image" Target="media/{name_}"/>')
            cx, cy = _emu_size(data)
            body.append(_image_para(rid, len(media), cx, cy))

    document = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<w:document {_DOC_NS}>'
                f'<w:body>{"".join(body)}<w:sectPr/></w:body></w:document>')
    content_types = _DOC_CT
    if media:
        exts = {ext for ext, _ in media}
        defaults = "".join(_DOC_IMAGE_CT[e] for e in sorted(exts))
        content_types = content_types.replace(
            '<Default Extension="xml" ContentType="application/xml"/>',
            '<Default Extension="xml" ContentType="application/xml"/>' + defaults)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", _DOC_RELS)
        zf.writestr("word/document.xml", document)
        if rels:
            doc_rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                        + "".join(rels) + '</Relationships>')
            zf.writestr("word/_rels/document.xml.rels", doc_rels)
        for i, (ext, data) in enumerate(media, 1):
            zf.writestr(f"word/media/image{i}.{ext}", data)
    return path
