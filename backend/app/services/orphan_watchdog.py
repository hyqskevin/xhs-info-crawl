"""孤儿任务 watchdog：回收「DB 显示 RUNNING 但实际无人执行」的抓取任务。

为什么需要（2026-11-12 真实故障修复）：
    celery worker 被重启 / 崩溃时，在途任务被杀，但 ``crawl_tasks.status`` 仍是
    ``RUNNING``。系统此前**没有任何回收机制**：

    - restart API（``api/v1/tasks.py``）只接受 FAILED / STOPPED / STOP_REQUESTED / PAUSED，
      孤儿 RUNNING 直接 409 拒绝 → 用户点「继续抓取」也没用；
    - ``recover_stuck_stop_requests`` 只管 STOP_REQUESTED；
    - ``recover_stale_paused_tasks`` 只管 PAUSED。

    → 孤儿任务永久占着 schedule 的活跃槽位（partial unique index 0028），
      后续所有定时触发都被静默挡掉，用户只看到「定时任务再没触发过」。

判定孤儿的依据（三个候选里只有心跳可靠）：
    - **不能靠 broker**：worker 是 solo 单线程，长任务会独占 20+ 分钟
      （实测 1380s），期间消息堆在队列里 ≠ 有人在执行；反过来，
      filesystem broker 的文件名用 ``monotonic()*1000`` 前缀，跨进程排序失效，
      外部进程投递的消息可能被排在后面压很久。
    - **不能靠 task_registry**：它只登记 opencli 子进程 PID，
      OCR / MiniMax / HTTP 阻塞期没有任何子进程。
    - **只能靠执行期心跳**：任务执行期间由独立守护线程周期写
      ``crawl_task_heartbeats``；``RUNNING`` 且心跳超时 → 判定孤儿。

恢复策略：
    把孤儿任务置为 FAILED（保留全部历史与日志），再用**同一个 run_token** 重新入队
    ``run_crawl``。run_token 不变是关键——``_run_crawl_impl`` 的 claim 要求
    status=='PENDING' 且 run_token 匹配，而断点续跑（``_rebuild_staged_from_db``）
    按 ``task_id + platform_note_id`` 复用已下载的笔记，不会重复下载。
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta
from typing import Callable

from sqlalchemy import select

from app.core.database import SessionLocal
from app.core.timeutil import now_cn, to_cn_naive
from app.models.task import CrawlTask, CrawlTaskHeartbeat, TaskLog


logger = logging.getLogger(__name__)

# 处于这些状态的任务算「在跑」，需要心跳维持
_RUNNING_STATUSES = ("RUNNING",)


def _normalize(value: datetime | None) -> datetime | None:
    """把 aware/naive datetime 统一成北京墙钟 naive，便于比较。"""
    if value is None:
        return None
    if value.tzinfo is not None:
        return to_cn_naive(value)
    return value


def _recovery_rounds(task: CrawlTask) -> int:
    """该任务已被自动续跑过几轮（熔断计数，存 resume_state）。"""
    state = task.resume_state if isinstance(task.resume_state, dict) else {}
    try:
        return int(state.get("orphan_recovery_count") or 0)
    except (TypeError, ValueError):
        return 0


# ============================================================
# 心跳写入
# ============================================================

def write_heartbeat(
    task_id: int,
    run_token: str | None,
    session_factory: Callable | None = None,
    retries: int = 3,
) -> bool:
    """写一条任务心跳（upsert）。

    返回 True 表示写入成功。心跳写入失败**绝不能**影响任务本身执行，
    因此内部吞掉所有异常，只记录日志。

    2026-11-19：加重试。心跳是 watchdog 判定孤儿的唯一依据 —— 一次写入
    失败就会让心跳断档 30s（若连续失败则超过 orphan 阈值 600s），导致
    **正在正常跑的任务被误判为孤儿并被回收重跑**（2026-11-14 实测：
    worker 日志 40 次「写心跳失败: database is locked」，任务 67 被反复回收）。
    SQLite 已开 WAL + busy_timeout=30s，这里再加应用层重试兜底。
    """
    factory = session_factory or SessionLocal
    last_exc: Exception | None = None
    for attempt in range(1, max(1, retries) + 1):
        db = factory()
        try:
            now = now_cn()
            existing = db.get(CrawlTaskHeartbeat, task_id)
            if existing is None:
                db.add(
                    CrawlTaskHeartbeat(
                        task_id=task_id,
                        run_token=run_token,
                        beat_at=now,
                        updated_at=now,
                    )
                )
            else:
                # run_token 变了 → 说明是另一次执行接管，刷新归属
                existing.run_token = run_token
                existing.beat_at = now
                existing.updated_at = now
            db.commit()
            return True
        except Exception as exc:  # noqa: BLE001 - 心跳失败不能影响抓取
            last_exc = exc
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass
            if attempt < retries:
                # 指数退避：0.2s / 0.4s
                time.sleep(0.2 * attempt)

    logger.warning("写心跳失败 task_id=%s: %s", task_id, last_exc)
    return False


def clear_heartbeat(
    task_id: int,
    session_factory: Callable | None = None,
) -> None:
    """删除任务心跳（任务结束时调用）。"""
    factory = session_factory or SessionLocal
    db = factory()
    try:
        row = db.get(CrawlTaskHeartbeat, task_id)
        if row is not None:
            db.delete(row)
            db.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("清理心跳失败 task_id=%s: %s", task_id, exc)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
    finally:
        db.close()


class HeartbeatThread:
    """任务执行期心跳守护线程。

    独立于任务主线程：主线程卡在 PaddleOCR / MiniMax HTTP / opencli 子进程时
    不会调用任何钩子，但心跳线程照常写 DB，watchdog 就能知道任务还活着。

    ``session_factory`` 必须由调用方显式传入（通常从任务自身的 Session 派生），
    不可退化成全局 ``SessionLocal``——测试里调用方用的是临时 DB，
    心跳若写到全局库会污染生产数据。
    """

    def __init__(
        self,
        task_id: int,
        run_token: str | None,
        interval_seconds: float = 30.0,
        session_factory: Callable | None = None,
    ) -> None:
        self.task_id = task_id
        self.run_token = run_token
        self.interval_seconds = max(1.0, float(interval_seconds))
        self._session_factory = session_factory or SessionLocal
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @staticmethod
    def factory_from_session(session) -> Callable:
        """从任务正在使用的 Session 派生 sessionmaker。

        这样心跳与任务写同一个库（生产同库，测试同临时库），不会串库。
        """
        from sqlalchemy.orm import sessionmaker

        bind = session.get_bind()
        return sessionmaker(bind=bind, autoflush=False, expire_on_commit=False)

    def start(self) -> None:
        if self._thread is not None:
            return
        # 先立刻写一次，避免启动窗口内被误判
        write_heartbeat(self.task_id, self.run_token, self._session_factory)
        self._thread = threading.Thread(
            target=self._loop,
            name=f"task-heartbeat-{self.task_id}",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
        self._thread = None

    def _loop(self) -> None:
        while not self._stop.wait(timeout=self.interval_seconds):
            write_heartbeat(self.task_id, self.run_token, self._session_factory)


# ============================================================
# 孤儿判定与回收
# ============================================================

def find_orphan_tasks(
    timeout_seconds: float = 600.0,
    session_factory: Callable | None = None,
) -> list[int]:
    """找出心跳超时的 RUNNING 任务 id。

    判定规则：
        status in RUNNING，且（没有心跳记录 且 启动超过 timeout）
                      或（有心跳记录 但 心跳早于 now - timeout）

    「没有心跳记录」这一支覆盖老数据（watchdog 上线前遗留的 RUNNING 孤儿）：
    以 ``started_at`` 为锚点，同样要求超过 timeout，避免误杀刚启动的任务。
    """
    factory = session_factory or SessionLocal
    db = factory()
    try:
        cutoff = now_cn() - timedelta(seconds=max(0.0, timeout_seconds))
        running = db.scalars(
            select(CrawlTask).where(CrawlTask.status.in_(_RUNNING_STATUSES))
        ).all()
        orphans: list[int] = []
        for task in running:
            beat = db.get(CrawlTaskHeartbeat, task.id)
            if beat is not None:
                anchor = _normalize(beat.beat_at)
            else:
                anchor = _normalize(task.started_at) or _normalize(task.created_at)
            if anchor is None:
                continue
            if anchor > cutoff:
                continue
            orphans.append(task.id)
        return orphans
    finally:
        db.close()


def recover_orphan_tasks(
    timeout_seconds: float = 600.0,
    session_factory: Callable | None = None,
    requeue: bool = True,
    max_recovery_rounds: int = 3,
) -> list[int]:
    """回收孤儿 RUNNING 任务：置 PENDING（可选）+ 标记待续跑。

    Args:
        timeout_seconds: 心跳超时阈值（秒）
        session_factory: 测试可注入；生产默认 SessionLocal
        requeue: 是否由本函数直接触发执行。
            **生产默认 False** —— 跨进程往 filesystem broker 投递的消息会被 worker
            消费掉却不执行（实测：文件 250ms 内消失，worker 日志无 received 记录），
            所以真正「把任务跑起来」的动作改由 **worker 内的 beat 任务**执行
            （``app.tasks.crawl_task.recover_orphan_tasks``），
            那条路径与常规定时抓取同源，实测 100% 被执行。
            置 True 时本函数直接调用 ``run_crawl.apply()``（同进程执行）。
        max_recovery_rounds: 单个任务最多自动续跑几轮（熔断）。超过则只置 FAILED，
            避免「worker 反复被杀死 → 任务反复被拉起」的死循环。

    返回被回收的 task id 列表。
    """
    factory = session_factory or SessionLocal
    db = factory()
    recovered: list[int] = []
    try:
        running = db.scalars(
            select(CrawlTask).where(CrawlTask.status.in_(_RUNNING_STATUSES))
        ).all()
        cutoff = now_cn() - timedelta(seconds=max(0.0, timeout_seconds))
        now = now_cn()
        to_execute: list[tuple[int, str]] = []

        for task in running:
            beat = db.get(CrawlTaskHeartbeat, task.id)
            if beat is not None:
                anchor = _normalize(beat.beat_at)
            else:
                anchor = _normalize(task.started_at) or _normalize(task.created_at)
            if anchor is None or anchor > cutoff:
                continue

            rounds = _recovery_rounds(task)
            can_requeue = rounds < max_recovery_rounds
            old_token = task.run_token

            task.current_stage = None
            task.current_note = None
            task.finished_at = None
            task.error_message = (
                f"孤儿任务回收：任务已 RUNNING 超过 {timeout_seconds:g}s 且无心跳更新"
                "（worker 重启或崩溃导致在途执行被杀），已自动回收。"
            )
            if can_requeue:
                # 关键：**直接置 PENDING**，不经过 FAILED 中间态。
                # crawl_tasks 上有 partial unique index（按 schedule_id 唯一化活跃任务），
                # 先落 FAILED 再落 PENDING 会**短暂释放活跃槽位**，
                # 那个窗口里 beat 可能为同一 schedule 新建一条任务 → 重复抓取。
                task.status = "PENDING"
                state = dict(task.resume_state) if isinstance(task.resume_state, dict) else {}
                state["orphan_recovery_count"] = rounds + 1
                # 标记「待续跑」：worker 内的 beat 恢复任务据此捞起来跑
                state["orphan_pending_resume"] = True
                task.resume_state = state
                to_execute.append((task.id, old_token))
            else:
                task.status = "FAILED"
                if rounds >= max_recovery_rounds:
                    task.error_message += (
                        f" 已自动续跑 {rounds} 轮仍未正常结束，停止自动续跑，请人工检查。"
                    )
            db.add(
                TaskLog(
                    task_id=task.id,
                    level="WARNING",
                    message=(
                        f"orphan_watchdog: 判定为孤儿任务并回收"
                        f"（last_beat/started_at={anchor.isoformat()}, "
                        f"timeout={timeout_seconds:g}s, run_token={old_token}, "
                        f"round={rounds + 1 if can_requeue else rounds}）"
                    ),
                    created_at=now,
                )
            )
            recovered.append(task.id)

        if recovered:
            db.commit()

        # 直接执行（仅 requeue=True 时；生产默认交给 worker 内的 beat 恢复任务）
        if to_execute and requeue:
            from app.tasks.crawl_task import run_crawl

            for task_id, token in to_execute:
                try:
                    run_crawl.apply(args=(task_id, token))
                    logger.info(
                        "orphan_watchdog: task id=%s 已在本进程续跑（run_token=%s）",
                        task_id,
                        token,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "orphan_watchdog: task id=%s 续跑失败: %s", task_id, exc
                    )
        return recovered
    except Exception as exc:  # noqa: BLE001 - watchdog 失败不应打断主流程
        logger.warning("recover_orphan_tasks 失败: %s", exc)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return []
    finally:
        db.close()


def find_pending_resume_tasks(
    session_factory: Callable | None = None,
) -> list[tuple[int, str]]:
    """找出被标记为「待续跑」的 PENDING 任务（task_id, run_token）。

    这些任务是孤儿任务被回收后等待重新执行的，由 **worker 内的 beat 任务**捞起。
    """
    factory = session_factory or SessionLocal
    db = factory()
    try:
        rows = db.scalars(
            select(CrawlTask).where(CrawlTask.status == "PENDING")
        ).all()
        pending: list[tuple[int, str]] = []
        for task in rows:
            state = task.resume_state if isinstance(task.resume_state, dict) else {}
            if state.get("orphan_pending_resume"):
                pending.append((task.id, task.run_token))
        return pending
    finally:
        db.close()


def clear_pending_resume_flag(
    task_id: int,
    session_factory: Callable | None = None,
) -> None:
    """清掉「待续跑」标记（续跑已被接管时调用）。"""
    factory = session_factory or SessionLocal
    db = factory()
    try:
        task = db.get(CrawlTask, task_id)
        if task is None:
            return
        state = dict(task.resume_state) if isinstance(task.resume_state, dict) else {}
        if state.pop("orphan_pending_resume", None) is not None:
            task.resume_state = state
            db.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("清待续跑标记失败 task_id=%s: %s", task_id, exc)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
    finally:
        db.close()


class OrphanWatchdog:
    """后台线程：周期扫描并回收孤儿任务。

    挂在 **API 进程**（uvicorn）而非 celery beat——因为 worker 挂掉时
    beat 投递的任务同样没人执行，看门狗必须活在另一个进程里才有意义。
    """

    def __init__(
        self,
        timeout_seconds: float = 600.0,
        scan_interval_seconds: float = 60.0,
        session_factory: Callable | None = None,
        requeue: bool = False,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.scan_interval_seconds = max(5.0, float(scan_interval_seconds))
        self._session_factory = session_factory
        self._requeue = requeue
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name="orphan-watchdog",
            daemon=True,
        )
        self._thread.start()
        logger.info(
            "orphan_watchdog 已启动（timeout=%ss, scan_interval=%ss）",
            self.timeout_seconds,
            self.scan_interval_seconds,
        )

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
        self._thread = None

    def _loop(self) -> None:
        while not self._stop.wait(timeout=self.scan_interval_seconds):
            try:
                recovered = recover_orphan_tasks(
                    timeout_seconds=self.timeout_seconds,
                    session_factory=self._session_factory,
                    requeue=self._requeue,
                )
                if recovered:
                    logger.info(
                        "orphan_watchdog: 回收孤儿任务 %s", recovered
                    )
            except Exception as exc:  # noqa: BLE001 - 守护线程不能死
                logger.warning("orphan_watchdog 扫描异常: %s", exc)
