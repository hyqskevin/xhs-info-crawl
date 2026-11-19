from pathlib import Path
from threading import Lock
from app.core.config import Settings


class PaddleOCREngine:
    """PaddleOCR 引擎（进程内单例）。

    2026-11-09 修复：``ocr.predict()`` **不是线程安全的** —— OCRService.process_batch
    用 ThreadPoolExecutor 并行处理同一篇笔记的所有图片，多线程并发 predict 会破坏
    PaddleOCR 内部状态，表现为推理永久挂起（无输出、无异常、CPU 却满载）。
    实测：任务58 卡在 OCR 阶段，note_images 停在 3937 不动，worker 主线程
    阻塞在 ``_PyMutex_LockTimed``（等 GIL，被持有 GIL 的推理线程拖住）。
    修：推理调用加锁**串行化**（同一时刻只有一个 predict 在跑）。
    """

    _instance = None
    _lock = Lock()

    def __new__(cls, settings: Settings):
        with cls._lock:
            if cls._instance is None:
                obj = super().__new__(cls)
                obj._init(settings)
                cls._instance = obj
        return cls._instance

    def _init(self, settings):
        try:
            from paddleocr import PaddleOCR
        except ImportError as exc:
            raise RuntimeError('Install PaddleOCR using docs/paddleocr-setup.md') from exc
        self.ocr = PaddleOCR(
            lang=settings.ocr_language,
            use_doc_orientation_classify=settings.ocr_use_doc_orientation_classify,
            use_doc_unwarping=settings.ocr_use_doc_unwarping,
            use_textline_orientation=settings.ocr_use_textline_orientation,
        )
        # 推理串行化锁（实例级，与类级单例锁区分开）
        self._infer_lock = Lock()

    def __call__(self, path: Path) -> list[tuple[str, float]]:
        # ⚠️ 必须串行：PaddleOCR 的 predict 并发调用会挂起（2026-11-09 实测）
        with self._infer_lock:
            results = self.ocr.predict(str(path))
        lines = []
        for result in results:
            data = getattr(result, 'json', result)
            if callable(data):
                data = data()
            payload = data.get('res', data) if isinstance(data, dict) else {}
            lines.extend(zip(payload.get('rec_texts', []), payload.get('rec_scores', [])))
        return [(str(t), float(s)) for t, s in lines]
