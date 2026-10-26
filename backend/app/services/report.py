import logging
import re
import zipfile
from io import BytesIO
from pathlib import Path
from urllib.parse import quote

from openpyxl import Workbook
from openpyxl.drawing.image import Image as XlsxImage

from app.core.config import get_settings
from app.models.activity import Activity
from app.models.note import Note, NoteImage

logger = logging.getLogger(__name__)


CITY_NAMES = {"shanghai": "上海", "beijing": "北京"}

# 匹配周报生成的内联图片行，如：![图片 1](/api/v1/reports/image/xxx.jpg)
_IMAGE_LINE_RE = re.compile(r"^\s*!\[图片 \d+\]\([^)]*\)\s*$")


def _image_markdown_src(image: NoteImage) -> str | None:
    """返回图片在预览里的可访问 URL：优先本地 storage_key，回退 original_url。"""
    if image.storage_key:
        prefix = get_settings().api_v1_prefix
        return f"{prefix}/reports/image/{quote(image.storage_key)}"
    if image.original_url:
        return image.original_url
    return None


def format_activity_markdown(activity: Activity) -> str:
    start = activity.start_time.strftime("%Y-%m-%d %H:%M") if activity.start_time else "待确认"
    end = activity.end_time.strftime("%H:%M") if activity.end_time else ""
    time_text = f"{start} - {end}" if end else start
    return f"#### {activity.name}\n- **时间**：{time_text}\n- **地点**：{activity.location}\n- **费用**：{activity.price}\n- **来源**：[小红书笔记]({activity.source_url})\n- **简介**：{activity.summary}\n"


NoteReportEntry = tuple[Note, list[Activity], list[NoteImage]]


def _activity_lines(activities: list[Activity]) -> str:
    return "\n".join(
        f"{item.name} | {item.start_time.isoformat() if item.start_time else '时间待确认'} | {item.location} | {item.price} | {item.summary}"
        for item in activities
    )


def generate_note_markdown(week: str, cities: list[str], entries: list[NoteReportEntry]) -> str:
    lines = [f"# 本周推文周报（{week}）", "", f"城市：{'、'.join(CITY_NAMES.get(city, city) for city in cities)}", ""]
    for note, activities, images in entries:
        published = note.published_at.isoformat() if note.published_at else f"{note.created_at.isoformat()}（发布时间待确认）"
        image_lines = [f"![图片 {index}]({src})" for index, src in enumerate(
            (s for s in (_image_markdown_src(image) for image in images) if s), 1
        )]
        ocr = "\n\n".join(image.ocr_text for image in images if image.ocr_text)
        lines.extend([
            f"## {note.title}", "",
            f"- 发布时间：{published}",
            f"- 原文链接：{note.source_url}", "",
        ])
        for line in image_lines:
            lines.extend([line, ""])
        lines.extend([
            "### 推文正文", "", note.content or "无", "",
            "### 图片 OCR", "", ocr or "无", "",
            f"### 识别活动（{len(activities)}）", "",
        ])
        if activities:
            for item in activities:
                lines.extend([format_activity_markdown(item), ""])
        else:
            lines.extend(["未识别到活动", ""])
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 周报压缩包（zip）+ xlsx 封面图（2026-08-18 用户反馈）
# 关联 spec: docs/superpowers/specs/2026-08-18-weekly-report-images-and-zip-design.md
# ---------------------------------------------------------------------------


def _sanitize_zip_filename(name: str, max_length: int = 80) -> str:
    """清洗 zip 内的 md 文件名，去掉路径分隔符与控制字符，长度截断到 max_length。"""
    cleaned = re.sub(r"[^\w\u4e00-\u9fff-]", "_", name or "")
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    return (cleaned or "report")[:max_length]


def _resolve_local_image(image: NoteImage, data_root: Path) -> Path | None:
    """解析图片本地路径，校验在 data_root 内且存在；不满足返回 None 并记 WARNING。"""
    if not image.storage_key:
        return None
    try:
        target = (data_root / image.storage_key).resolve()
    except (OSError, ValueError):
        logger.warning("storage_key 解析失败 note_id=%s storage_key=%s", image.note_id, image.storage_key)
        return None
    if not target.is_relative_to(data_root) or not target.is_file():
        logger.warning("图片不在 data_dir 内或不存在 note_id=%s storage_key=%s", image.note_id, image.storage_key)
        return None
    return target


def _build_md_for_zip(
    week: str, cities: list[str], entries: list[NoteReportEntry], data_root: Path
) -> tuple[str, list[tuple[Path, str]]]:
    """生成 zip 内 md（图片引用为相对路径 `images/note_<id>/<filename>`）并返回打包文件清单。

    返回 (markdown_text, [(本地绝对路径, zip 内归档路径), ...])。
    """
    lines: list[str] = [f"# 本周推文周报（{week}）", "", f"城市：{'、'.join(CITY_NAMES.get(city, city) for city in cities)}", ""]
    files: list[tuple[Path, str]] = []
    for note, activities, images in entries:
        published = note.published_at.isoformat() if note.published_at else f"{note.created_at.isoformat()}（发布时间待确认）"
        lines.extend([
            f"## {note.title}", "",
            f"- 发布时间：{published}",
            f"- 原文链接：{note.source_url}", "",
        ])
        local_image_index = 0
        for image in images:
            local_path = _resolve_local_image(image, data_root)
            if local_path is None:
                continue
            local_image_index += 1
            archive_name = f"note_{note.id}/{local_path.name}"
            lines.extend([f"![图片 {local_image_index}](images/{archive_name})", ""])
            files.append((local_path, f"images/{archive_name}"))
        if local_image_index == 0:
            # 缺图是抓取侧静默丢图（如未登录），标注让用户能区分数据缺图与导出故障（2026-09-07）
            lines.extend(["> **该推文无本地图片**（可能因抓取时未登录或图片下载失败导致，可重爬补齐）", ""])
        lines.extend([
            "### 推文正文", "", note.content or "无", "",
            "### 图片 OCR", "",
            "\n\n".join(image.ocr_text for image in images if image.ocr_text) or "无", "",
            f"### 识别活动（{len(activities)}）", "",
        ])
        if activities:
            for item in activities:
                lines.extend([format_activity_markdown(item), ""])
        else:
            lines.extend(["未识别到活动", ""])
    return "\n".join(lines), files


def build_report_zip(report_name: str, week: str, cities: list[str], entries: list[NoteReportEntry]) -> bytes:
    """打包周报压缩包：<sanitized_name>.md + images/note_<id>/<filename>。

    zip 文件名 UTF-8 编码（依赖 Python 3.10+ 的 zipfile 默认 ZIP_UTF8 行为）；
    md 内图片引用使用相对路径，方便用户解压后用任意 markdown 阅读器查看。
    """
    data_root = get_settings().data_dir.resolve()
    md_text, files = _build_md_for_zip(week, cities, entries, data_root)
    safe_name = _sanitize_zip_filename(report_name or week)
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{safe_name}.md", md_text)
        for local_path, archive_name in files:
            zf.write(local_path, archive_name)
    return buffer.getvalue()


class _CoverImageUnusable(Exception):
    """封面图无法为 xlsx 嵌入归一化（Pillow 不可用 / 解码失败 / 未知编码）。

    调用方应降级为单元格写"—" + WARNING 日志, **不得**把原字节喂给 openpyxl——
    WebP 等白名单外编码会被 openpyxl `Image._data()` 无差别重编码为 PNG，
    导致 xlsx 体积 6-8x 膨胀 + 生成 12-17s（2026-10-24 report 20 现场）；
    同时在打包版精简 runtime 下 media 扩展名还可能撞 `mimetypes.types_map`
    KeyError（2026-08-22 周报 id=8 现场）。
    """


# openpyxl `Image._data()` 白名单：这三者的字节会原样透传，不再内部 →PNG 重编码。
# 分派信号来自 magic bytes（不看文件名，小红书 CDN 常把 WebP 存成 .jpg）。
_PASSTHROUGH_ENCODINGS: frozenset[str] = frozenset({"jpeg", "png", "gif"})


def _sniff_image_format(buf: bytes) -> str | None:
    """按前 12 字节判断真实编码（不看文件名扩展）。

    openpyxl 用 PIL 从字节流探测格式；只看扩展会误判 WebP-in-.jpg → 直通
    → openpyxl 内部 `→PNG` 重编码 → 体积爆炸。
    """
    if buf[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if buf[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if buf[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if buf[:4] == b"RIFF" and buf[8:12] == b"WEBP":
        return "webp"
    if buf[:2] == b"BM":
        return "bmp"
    return None


def _maybe_resize_cover_image(local_path: Path, max_bytes: int = 2 * 1024 * 1024) -> bytes:
    """按 magic bytes 分派封面图归一化，避免 openpyxl 内部 `→PNG` 重编码。

    关联 spec: docs/superpowers/specs/2026-10-24-weekly-report-xlsx-passthrough-design.md

    分派规则：
    - 分支 A（直通）：sniffed ∈ {jpeg, png, gif} 且 ≤2MB → 原字节返回。openpyxl
      拿到后 PIL 探测的 format 也在它内部白名单，走 raw 路径不重编码。
    - 分支 B（归一化 / 缩放）：其他（webp / bmp / 未知 / 无 magic 命中 / 白名单超大）：
      - 仅当 `len(raw) > max_bytes` 且 longest > 1024 时 LANCZOS 缩放到最长边 ≤1024
        （小尺寸大 pixel 的 WebP 走这条会白花时间，profile 显示 LANCZOS 是主要开销）
      - `has_alpha and sniffed == "png"` → 保存 PNG（保留透明）
      - 其他 → **保存 JPEG quality=85**（WebP/BMP/未知一律转 JPEG，不是 PNG，
        避免 openpyxl 内部 `→PNG` 造成 6-8x 膨胀）
    - PIL 缺失 / 解码失败：
      - 白名单编码（超大件）降级透传 raw（体积偏大但格式合法）+ WARNING
      - 非白名单编码 → 抛 `_CoverImageUnusable`，caller 写"—"
        （严禁透传 raw WebP bytes，否则 openpyxl 撞内部 `→PNG` + 打包版 mimetypes KeyError）

    历史根因：
    - 2026-08-22 修复过度泛化：所有格式一律 PNG 重编码，照片类内容膨胀 6-8x，
      report 20 5.8MB → 41.2MB，编码 12.5s，前端 15s timeout 挂。
    - 2026-10-24 初版本 spec 按 `local_path.suffix` 分派：磁盘 `.jpg` 实装 WebP bytes
      （CDN 按 `Accept: image/webp` 返回，落盘保留原 URL 名），直通后 openpyxl 从
      字节探测到 webp → 走它内部 `→PNG` 分支 → 膨胀未解决。信号必须来自 magic bytes。
    """
    raw = local_path.read_bytes()
    sniffed = _sniff_image_format(raw)
    is_passthrough_encoding = sniffed in _PASSTHROUGH_ENCODINGS

    if is_passthrough_encoding and len(raw) <= max_bytes:
        return raw

    try:
        from PIL import Image  # type: ignore[import-not-found]
    except ImportError as exc:
        if is_passthrough_encoding:
            logger.warning(
                "Pillow 未安装，封面图 %s 跳过缩放直通 raw bytes (%d KB)",
                local_path, len(raw) // 1024,
            )
            return raw
        logger.warning("Pillow 未安装, 封面图 %s 降级写「—」: %s", local_path, exc)
        raise _CoverImageUnusable("Pillow not installed") from exc

    try:
        with Image.open(BytesIO(raw)) as img:
            has_alpha = img.mode in ("RGBA", "LA") or (
                img.mode == "P" and "transparency" in img.info
            )
            # 保留 alpha 的 PNG → PNG；其他（含 RGBA WebP/BMP）→ RGB → JPEG（丢 alpha 换体积）。
            # 直接对 RGBA save("JPEG") 会被 PIL 拒 "cannot write mode RGBA as JPEG"。
            preserve_alpha = has_alpha and sniffed == "png"
            working = img.convert("RGBA" if preserve_alpha else "RGB")
            # 只有 >2MB 才 LANCZOS 缩放；小尺寸大 pixel 的 WebP（≤2MB）
            # 直接 re-encode 到 JPEG 已足够小，跳过缩放省 40%+ 时间。
            if len(raw) > max_bytes:
                longest = max(working.size)
                if longest > 1024:
                    scale = 1024 / longest
                    new_size = (
                        max(1, int(working.size[0] * scale)),
                        max(1, int(working.size[1] * scale)),
                    )
                    working = working.resize(new_size, Image.LANCZOS)
            out = BytesIO()
            if preserve_alpha:
                working.save(out, format="PNG")
            else:
                working.save(out, format="JPEG", quality=85)
            return out.getvalue()
    except Exception as exc:
        if is_passthrough_encoding:
            logger.warning(
                "封面图缩放失败 %s: %s — 直通 raw bytes",
                local_path, exc,
            )
            return raw
        logger.warning("封面图归一化失败 %s: %s — 该列降级写「—」", local_path, exc)
        raise _CoverImageUnusable(str(exc)) from exc


def generate_note_xlsx_with_cover(entries: list[NoteReportEntry], data_root: Path) -> bytes:
    """xlsx 末尾新增「封面图」列，嵌入每条 note 第一张本地图片。

    缺图时该列写 "—"；图片 > 2MB 自动 PIL 缩放到最长边 ≤ 1024px；
    行高固定 96px（适配大多数缩略图）。
    """
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "本周推文"
    sheet.append(["推文标题", "发布时间", "城市", "原文链接", "正文", "OCR", "活动数", "活动详情", "封面图"])
    for row_index, (note, activities, images) in enumerate(entries, start=2):
        published = note.published_at.isoformat() if note.published_at else f"{note.created_at.isoformat()}（待确认）"
        ocr = "\n".join(image.ocr_text for image in images if image.ocr_text)
        sheet.append([note.title, published, CITY_NAMES.get(note.city_code, note.city_code), note.source_url, note.content, ocr, len(activities), _activity_lines(activities), "—"])
        sheet.row_dimensions[row_index].height = 96
        # 找第一张能解析到本地的图
        for image in images:
            local_path = _resolve_local_image(image, data_root)
            if local_path is None:
                continue
            try:
                img_bytes = _maybe_resize_cover_image(local_path)
            except _CoverImageUnusable as exc:
                # 关联 spec: docs/superpowers/specs/2026-08-22-weekly-report-xlsx-webp-design.md
                # PIL 不可用 / 图片解码失败 / 文件失踪 → 该列降级写「—」,
                # 不可把原字节(含 .webp) 喂给 openpyxl —— 否则打包版精简
                # runtime 会触发 mimetypes.types_map[True][ext] KeyError → 500
                logger.warning(
                    "封面图不可用 note_id=%s path=%s reason=%s — 该列写「—」",
                    note.id, local_path, exc,
                )
                break
            cover_cell = sheet.cell(row=row_index, column=9)
            try:
                xlsx_image = XlsxImage(BytesIO(img_bytes))
                sheet.add_image(xlsx_image, cover_cell.coordinate)
            except Exception as exc:  # pragma: no cover - 解码失败
                logger.warning("封面图嵌入失败 note_id=%s path=%s: %s", note.id, local_path, exc)
            break
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
