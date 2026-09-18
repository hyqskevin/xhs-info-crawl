"""批量重抓任务 47 中图片为空的笔记（DOWNLOADED 状态）。

用法：.venv/bin/python scripts/redownload_empty_images.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "backend"))

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.models.note import Note
from app.services.opencli_adapter import OpenCLIAdapter
from sqlalchemy import select


def main():
    settings = get_settings()
    with SessionLocal() as db:
        notes = db.scalars(
            select(Note).where(Note.task_id == 47, Note.status == "DOWNLOADED").order_by(Note.id)
        ).all()
        print(f"找到 {len(notes)} 条图片为空的笔记")

        adapter = OpenCLIAdapter(settings, session="xhs-account-1")
        success = 0
        failed = 0

        for note in notes:
            try:
                # 下载图片到临时目录
                download_dir = Path(settings.data_dir) / "tmp" / "redownload" / str(note.id)
                download_dir.mkdir(parents=True, exist_ok=True)
                images = adapter.download(note.source_url, download_dir)
                if images:
                    print(f"  ✓ id={note.id} 下载 {len(images)} 张图片")
                    success += 1
                else:
                    print(f"  ✗ id={note.id} 无图片")
                    failed += 1
            except Exception as e:
                print(f"  ✗ id={note.id} 失败: {e}")
                failed += 1

        print(f"\n完成: {success} 成功, {failed} 失败")


if __name__ == "__main__":
    main()
