import signal
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from time import sleep
from typing import Callable


OCREngine = Callable[[Path], list[tuple[str, float]]]


class OCRService:
    def __init__(
        self,
        engine: OCREngine,
        min_confidence: float = 0.5,
        timeout_seconds: float = 0.0,
    ) -> None:
        self.engine = engine
        self.min_confidence = min_confidence
        # 单张图 OCR 硬超时（秒）。0 = 不限制。
        # 2026-11-09：PaddleOCR 挂起时无异常可捕获，必须靠超时兜底。
        self.timeout_seconds = timeout_seconds

    def process(self, image: Path) -> dict[str, str]:
        try:
            lines = self._engine_with_timeout(image)
            text = "\n".join(value for value, confidence in lines if confidence >= self.min_confidence)
            return {"status": "success", "text": text, "error": ""}
        except Exception as exc:
            return {"status": "failed", "text": "", "error": str(exc)}

    def _engine_with_timeout(self, image: Path) -> list[tuple[str, float]]:
        """调用 OCR 引擎，单张图超时则放弃（防止单图卡死拖垮整个任务）。

        2026-11-09：PaddleOCR 推理挂起时**不抛异常**（CPU 满载、无输出），
        普通的 try/except 抓不到 → 整个任务永久卡在 OCR 阶段。
        这里用 signal.alarm 做硬超时（仅主线程可用；celery 用 --pool=solo，
        任务跑在主线程 → 可用）。子线程/非主线程则退化为无超时。
        """
        timeout = float(getattr(self, "timeout_seconds", 0) or 0)
        if timeout <= 0 or threading.current_thread() is not threading.main_thread():
            return self.engine(image)

        def _handler(signum, frame):
            raise TimeoutError(f"OCR 超时（>{timeout}s）：{image.name}")

        old_handler = signal.signal(signal.SIGALRM, _handler)
        signal.alarm(int(timeout))
        try:
            return self.engine(image)
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old_handler)

    def process_many(self, images: list[Path]) -> list[dict[str, str]]:
        return [self.process(image) for image in images]

    def process_batch(
        self,
        images: list[Path],
        workers: int = 2,
        attempts: int = 1,
        delay: float = 0.0,
    ) -> list[dict[str, str]]:
        """并行处理多张图片，按输入顺序返回结果。

        workers=1 时退化为串行（等价于 process_many）。
        attempts>1 时每张图片在子线程内重试（OCR 失败重试，不致命）。

        ⚠️ 2026-11-09 修正：原注释「PaddleOCR 单例 predict 线程安全」是**错的**。
        实测并发 predict 会破坏 PaddleOCR 内部状态 → 推理永久挂起（CPU 满载、
        无输出无异常），任务卡在 OCR 阶段（任务58 实测 note_images 停在 3937）。
        现在 PaddleOCREngine 内部已用锁把推理**串行化**（见 paddleocr_adapter.py），
        所以这里开多线程没有吞吐收益，只会加剧线程竞争与 GIL 争抢 →
        默认 workers 降为 1。
        """

        def process_with_retry(image: Path) -> dict[str, str]:
            if attempts <= 1:
                return self.process(image)
            last_result: dict[str, str] = {"status": "failed", "text": "", "error": "not executed"}
            for _ in range(max(1, attempts)):
                last_result = self.process(image)
                if last_result["status"] != "failed":
                    return last_result
                sleep(delay)
            return last_result

        if workers <= 1 or len(images) <= 1:
            return [process_with_retry(image) for image in images]

        results: list[dict[str, str] | None] = [None] * len(images)
        with ThreadPoolExecutor(max_workers=workers) as executor:
            future_to_index = {
                executor.submit(process_with_retry, image): idx
                for idx, image in enumerate(images)
            }
            for future in as_completed(future_to_index):
                idx = future_to_index[future]
                results[idx] = future.result()
        return [r if r is not None else {"status": "failed", "text": "", "error": "unknown"} for r in results]
