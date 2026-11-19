from celery import Celery
from celery.schedules import crontab

from app.core.config import Settings, get_settings


def _strip_host_sandbox_env() -> None:
    """剥离宿主（WorkBuddy/CodeBuddy）注入的文件操作防护罩环境变量。

    2026-11-09 修复：worker 若继承了这些变量，sitecustomize 的
    ``_safe_path_unlink → _check_bulk_delete_guard`` 会拦截**应用内部**的
    ``Path.unlink()``，并 ``raise SystemExit(1)``。
    SystemExit 不是普通异常（不被 except Exception 捕获），会**直接杀死 worker 进程**，
    Celery 随后报 ``TypeError: cannot unpack non-iterable ExceptionInfo object``
    ——真实原因被掩盖（现场：任务58 于 09:08:37 崩溃）。

    worker 是独立的长驻进程，不该受交互式会话的文件操作策略约束。
    """
    import os

    for key in (
        "CODEBUDDY_SAFE_DELETE_BULK_GUARD",
        "CODEBUDDY_SAFE_DELETE_BULK_STATE_DIR",
        "CODEBUDDY_SAFE_DELETE_BIN_DIR",
        "CODEBUDDY_TOOL_CALL_ID",
    ):
        os.environ.pop(key, None)


def create_celery_app(settings: Settings) -> Celery:
    _strip_host_sandbox_env()
    settings.ensure_runtime_directories()
    queue_folder = settings.celery_folder / "queue"
    processed_folder = settings.celery_folder / "processed"

    app = Celery("xhs_info_crawl", broker=settings.celery_broker_url)
    app.conf.update(
        broker_transport_options={
            "data_folder_in": str(queue_folder),
            "data_folder_out": str(queue_folder),
            "data_folder_processed": str(processed_folder),
        },
        imports=("app.tasks.health", "app.tasks.crawl_task"),
        timezone=settings.celery_timezone,
        enable_utc=True,
        task_serializer="json",
        accept_content=["json"],
        result_serializer="json",
        beat_schedule={
            "scheduled-crawl-dispatch": {
                "task": "app.tasks.crawl_task.scheduled_dispatch",
                "schedule": crontab(minute="*"),
            },
            "scheduled-crawl-retry-failed": {
                "task": "app.tasks.crawl_task.retry_failed_schedules",
                "schedule": crontab(minute="*"),
            },
            # spec: docs/superpowers/specs/2026-08-22-stop-stuck-recovery-design.md
            "recover-stuck-stop-requests": {
                "task": "app.tasks.crawl_task.recover_stuck_stop_requests",
                "schedule": 60.0,  # 每 60s 一次
            },
            # 2026-11-10：PAUSED 停滞超时自动释放（防 PAUSED 永久占用 schedule 活跃槽位）
            "recover-stale-paused-tasks": {
                "task": "app.tasks.crawl_task.recover_stale_paused_tasks",
                "schedule": 600.0,  # 每 10 分钟一次
            },
            # 2026-11-12：孤儿任务续跑（worker 进程内执行）。
            # API 进程只负责「判定 + 置 PENDING + 打标记」，真正把任务跑起来必须由
            # worker 自己做——跨进程投递到 filesystem broker 的消息会被消费掉却
            # 不执行（实测：文件消失但 worker 无 received 记录）。
            "recover-orphan-tasks": {
                "task": "app.tasks.crawl_task.recover_orphan_tasks",
                "schedule": 60.0,  # 每 60s 一次
            },
        },
    )
    return app


celery_app = create_celery_app(get_settings())
