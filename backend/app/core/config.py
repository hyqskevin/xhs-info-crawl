import os
from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic import Field, computed_field, model_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict


class _DataDirEnvSource(PydanticBaseSettingsSource):
    """读 <DATA_DIR>/.env 作为补充源,优先级低于 cwd/.env。

    解决 dev 模式下项目根 `.env` 里的用户配置(如 MINIMAX_API_KEY)不被
    `data/.env` 空值覆盖的问题;同时为打包版保留 fallback 能力:
    当 cwd/.env(通常是 .app/.env) 没写用户配置 key 时,从 DATA_DIR/.env 读。

    优先级(从高到低):init_settings > env_settings > dotenv_settings(cwd/.env)
    > _DataDirEnvSource(data/.env) > file_secret_settings

    关联 spec: docs/superpowers/specs/2026-08-23-settings-load-data-dir-env-design.md
    关联 spec: docs/superpowers/specs/2026-09-02-env-loading-priority-design.md
    """

    def __init__(self, settings_cls: type[BaseSettings]) -> None:
        super().__init__(settings_cls)
        # 读 cwd 下 .env 拿到 DATA_DIR(还没被 Settings 解析过,只能手解)
        cwd_env_path = Path.cwd() / ".env"
        data_dir: Path | None = None
        if cwd_env_path.exists():
            for line in cwd_env_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                if k.strip() == "DATA_DIR":
                    raw = v.strip()
                    if raw:
                        candidate = Path(raw).expanduser()
                        if candidate.is_absolute():
                            data_dir = candidate.resolve()
                        else:
                            data_dir = (Path.cwd() / candidate).resolve()
                    break
        self._path = data_dir / ".env" if data_dir else None

    def get_field_value(
        self, field: Any, field_name: str
    ) -> tuple[Any, str, bool]:
        if self._path is None or not self._path.exists():
            return None, field_name, False
        for line in self._path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            if k.strip().upper() == field_name.upper():
                return v.strip(), field_name, False
        return None, field_name, False

    def __call__(self) -> dict[str, Any]:
        """返回 DATA_DIR/.env 的全部 {key: value}。

        同时提供原 KEY 大写 + 小写字段名,因为 Settings 字段名是 snake_case 小写
        (无 validation_alias),需要用小写键才能匹配上。dotenv_settings 内部会
        对环境变量名做 case-insensitive 匹配,但 custom source 不会 — 我们手动
        两份都写,保证任意字段定义都能命中。
        """
        if self._path is None or not self._path.exists():
            return {}
        result: dict[str, Any] = {}
        for line in self._path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            raw_key = k.strip()
            value = v.strip()
            result[raw_key] = value
            result[raw_key.lower()] = value
        return result

    def prepare_field_value(
        self, field: Any, value: Any, value_is_complex: bool
    ) -> Any:
        return value


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # pydantic_settings._settings_build_values 用 state = deep_update(source_state, state)
        # 即累积 state 覆盖新 source_state — **先** 处理的 source 永远赢(不被后处理覆盖)。
        # 想要:init(代码 init) > env(进程环境) > cwd/.env > DATA_DIR/.env > file_secret
        # 即按优先级从高到低排列 sources。
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            _DataDirEnvSource(settings_cls),
            file_secret_settings,
        )

    app_name: str = "小红书本地活动信息抓取系统"
    app_env: str = "development"
    api_v1_prefix: str = "/api/v1"
    api_host: str = "127.0.0.1"
    api_port: int = 8000
    web_host: str = "127.0.0.1"
    web_port: int = 5173
    # CORS origin 列表(逗号分隔)。默认包含 5173-5199 范围内所有 host。
    # 启动器启动后会通过 .env 注入 WEB_PORT,即使端口被推到范围外也能命中。
    # 关联 spec: docs/superpowers/specs/2026-08-16-packaged-frontend-static-serving-design.md
    cors_origins: str = (
        "http://localhost:5173,http://127.0.0.1:5173,"
        "http://localhost:5174,http://127.0.0.1:5174,"
        "http://localhost:5175,http://127.0.0.1:5175,"
        "http://localhost:5176,http://127.0.0.1:5176,"
        "http://localhost:5177,http://127.0.0.1:5177,"
        "http://localhost:5178,http://127.0.0.1:5178,"
        "http://localhost:5179,http://127.0.0.1:5179,"
        "http://localhost:5180,http://127.0.0.1:5180,"
        "http://localhost:5181,http://127.0.0.1:5181,"
        "http://localhost:5182,http://127.0.0.1:5182,"
        "http://localhost:5183,http://127.0.0.1:5183,"
        "http://localhost:5184,http://127.0.0.1:5184,"
        "http://localhost:5185,http://127.0.0.1:5185,"
        "http://localhost:5186,http://127.0.0.1:5186,"
        "http://localhost:5187,http://127.0.0.1:5187,"
        "http://localhost:5188,http://127.0.0.1:5188,"
        "http://localhost:5189,http://127.0.0.1:5189,"
        "http://localhost:5190,http://127.0.0.1:5190,"
        "http://localhost:5191,http://127.0.0.1:5191,"
        "http://localhost:5192,http://127.0.0.1:5192,"
        "http://localhost:5193,http://127.0.0.1:5193,"
        "http://localhost:5194,http://127.0.0.1:5194,"
        "http://localhost:5195,http://127.0.0.1:5195,"
        "http://localhost:5196,http://127.0.0.1:5196,"
        "http://localhost:5197,http://127.0.0.1:5197,"
        "http://localhost:5198,http://127.0.0.1:5198,"
        "http://localhost:5199,http://127.0.0.1:5199"
    )
    # TrustedHost 白名单(逗号分隔)——防 DNS rebinding。
    # 2026-11-19 安全加固：只监听回环挡不住「恶意域名解析到 127.0.0.1」，
    # 同源后恶意 JS 可读 localStorage 的 JWT 并接管本地 API。
    # **不要填 "*"**。局域网访问需显式加本机 IP。
    trusted_hosts: str = Field(
        default="localhost,127.0.0.1,testserver",
        validation_alias="TRUSTED_HOSTS",
    )
    secret_key: str = "change-me-in-local-env"
    jwt_expire_hours: int = 24
    project_root: Path = Path(__file__).resolve().parents[3]
    # base dir 模式: DATABASE_URL 留空时自动从 DATA_DIR 拼 sqlite:///$DATA_DIR/app.db
    # 关联 spec: docs/superpowers/specs/2026-08-17-launcher-storage-base-dir-design.md
    database_url: str | None = Field(default=None, validation_alias="DATABASE_URL")
    celery_broker_url: str = "filesystem://"
    celery_timezone: str = "Asia/Shanghai"
    celery_worker_pool: str = "solo"
    celery_worker_concurrency: int = 1
    celery_log_level: str = "INFO"
    weekly_crawl_day_of_week: int = 1
    weekly_crawl_hour: int = 2
    weekly_crawl_minute: int = 0
    opencli_cdp_endpoint: str = "http://localhost:9222"
    opencli_bin: str = "opencli"
    # 默认 opencli profile alias（2026-08-24 加入）。OpenCLIAdapter 构造时不传
    # profile_alias 时,会用这个值作为 --profile <alias> 注入到所有 opencli 子进程。
    # 可被 XhsAccount.session_name 覆盖（每个账号独立 profile）。
    # None = 不注入 --profile,沿用默认 Browser Bridge profile（向后兼容）。
    opencli_default_profile: str | None = Field(default=None, validation_alias="OPENCLI_DEFAULT_PROFILE")
    xhs_login_url: str = "https://www.xiaohongshu.com/explore"
    # 抖音登录页（2026-11-06 抖音账号登录流程）：账号 Chrome 实例里打开让用户扫码
    douyin_login_url: str = "https://www.douyin.com/"
    xhs_login_browser: str = "Google Chrome"
    search_interval_min: int = 10
    search_interval_max: int = 15
    search_limit: int = 50
    weekly_search_limit: int = 500
    consecutive_note_failure_limit: int = 2  # 2026-08-22 task28 反馈改为 2：SECURITY_BLOCK 连续 2 次即熔断
    # 连续 N 篇 note.content 为空触发 PAUSED；默认 5（防小红书风控静默失败）
    crawl_empty_detail_threshold: int = 5
    # 每抓 N 条调一次 adapter.close_session() 重建 CDP 连接；0 表示禁用
    crawl_session_reset_interval: int = 30
    minimax_api_key: str = ""
    minimax_base_url: str = "https://api.openai.com/v1"
    minimax_model: str = ""
    minimax_vision_model: str = ""
    minimax_chat_path: str = "/chat/completions"
    minimax_timeout_seconds: int = 180
    ocr_enabled: bool = False
    ocr_language: str = "ch"
    ocr_min_confidence: float = 0.5
    ocr_use_doc_orientation_classify: bool = False
    ocr_use_doc_unwarping: bool = False
    ocr_use_textline_orientation: bool = False
    # 笔记内图片并行 OCR 线程数（1-4，本地 PaddleOCR 模型，不占网络带宽）
    # 2026-11-09：PaddleOCR 推理非线程安全（并发 predict 会挂起），
    # PaddleOCREngine 内部已串行化 → 并行无吞吐收益，只会加剧 GIL 争抢 → 默认降为 1。
    ocr_parallel_workers: int = 1
    # 单张图 OCR 硬超时（秒）。PaddleOCR 挂起时无异常可捕获 → 必须靠超时兜底。
    ocr_image_timeout_seconds: int = 120
    # MiniMax API 并发调用数（1-4，默认 1 向后兼容，小范围并行避免 529 限流）
    minimax_concurrency: int = 1
    # LLM 提取并行线程数（process_batch_parallel 用，1-8）。
    # 2026-11-10 修复：此前 Settings 无此字段，但 notes.py:723 读取它 +
    # .env 配了 LLM_PARALLEL_WORKERS=4（被 extra="ignore" 静默丢弃）→
    # /tasks/{id}/ocr-now 端点走到 LLM 阶段必 AttributeError 500。
    llm_parallel_workers: int = 4
    # ─── 流式 OCR（2026-11-10 新增）─────────────────────────────────
    # 旧行为：阶段 1 下载全部 → 阶段 1.5 集中 OCR（串行等待，浏览器空闲）。
    # 新行为：下载循环内每累积 N 篇（ocr_stream_batch_size）就把这批
    # 「已下载未 OCR」的笔记流式 OCR 掉，与下一批下载时间重叠，缩短总时长。
    # 0 = 关闭流式（回退集中 OCR）。PaddleOCR 引擎内部有锁保证串行安全。
    ocr_stream_batch_size: int = 5
    # 前端构建产物目录(打包版用,开发模式不存在则跳过挂载)
    frontend_dist_path: Path = Field(
        Path("./frontend/dist"),
        validation_alias="FRONTEND_DIST_PATH",
    )
    xhs_search_target_count: int = 50
    xhs_search_scroll_max_rounds: int = 8
    xhs_detail_scroll_max_rounds: int = 8
    xhs_scroll_pixels: int = 800
    xhs_scroll_stagnant_rounds: int = 2
    # ─── 滚动随机化（2026-11-10 新增，模拟人操作）────────────────────
    # 每轮下拉的间隔与高度都在 [min, max] 内随机取值，避免固定节奏被风控识别。
    # 旧行为是固定 `--amount 800` + `wait time 1`，纯机械节奏。
    xhs_scroll_delay_min_seconds: float = 0.6
    xhs_scroll_delay_max_seconds: float = 2.5
    xhs_scroll_pixels_min: int = 400
    xhs_scroll_pixels_max: int = 1200
    pipeline_stage_max_retries: int = 2
    pipeline_stage_retry_delay_seconds: float = 2
    # ─── 孤儿任务 watchdog（2026-11-12 新增）──────────────────────────
    # 背景：celery worker 重启/崩溃后，crawl_tasks 里残留 status='RUNNING' 的
    # 孤儿任务，既不能重启（restart API 只接受 FAILED/STOPPED/STOP_REQUESTED/PAUSED）
    # 也不能恢复（watchdog 只管 STOP_REQUESTED/PAUSED），永久占着 schedule 活跃槽位。
    # 判定依据：执行期心跳（crawl_task_heartbeats）超时。
    # 心跳间隔 30s；孤儿阈值 600s（心跳连续 20 个周期没更新才判定）。
    # 阈值必须 > 单次最长阻塞调用耗时（OCR 120s / MiniMax 180s / opencli 180s）
    # 否则会把正在跑的任务误判成孤儿。
    orphan_heartbeat_interval_seconds: float = 30.0
    orphan_task_timeout_seconds: float = 600.0
    # watchdog 自身扫描周期（秒）
    orphan_watchdog_scan_interval_seconds: float = 60.0
    # ─── 下载阶段频次控制（2026-11-09 新增）─────────────────────────
    # 背景：原先只有「搜索阶段」做了频次控制（search_interval_min/max），
    # 下载阶段（每篇 note 详情 + 每篇图片）**完全没有节流** → 连续高频打小红书
    # → 账号被降权（API 返回 code=-104「您当前登录的账号没有权限访问」）。
    # 下面两项给下载阶段加最小间隔 + 每账号连续请求上限。
    note_detail_interval_seconds: float = 2.0
    note_detail_interval_jitter_seconds: float = 1.5
    # 单账号连续下载多少篇后强制冷却（0 = 不限制）
    # 2026-11-10：由 0（关闭）改为 12 —— 原先冷却机制代码写好但默认关闭，
    # 一轮里单账号连打几十篇不停歇，正是 -104「账号被限权」的成因。
    # 12 篇 × 60s 冷却：足够让小红书侧的风控窗口过去，又不至于拖垮总时长。
    account_cooldown_after_notes: int = 12
    account_cooldown_seconds: float = 60.0
    # ─── 自适应退避（2026-11-10 新增）────────────────────────────────
    # 背景：原先间隔是「固定区间随机」，不看风控信号 —— 账号刚被 461 拦，
    # 下一次请求照常发 → 继续撞风控。退避倍率按**账号**维度维护：
    # 收到风控信号 → 该账号间隔 ×factor（≤max_factor）；连续成功 recover_after
    # 次 → 倍率回落。换账号时重置（登出=新 cookie=新风险状态）。
    rate_limit_backoff_factor: float = 1.5
    rate_limit_backoff_max_factor: float = 8.0
    # ─── 全局出站节拍器（2026-11-19 新增）─────────────────────────────
    # 背景：11-17 任务 74 被小红书风控（success=0 / 160 篇一篇没抓到）。
    # 现场日志：20:09:21~20:09:25 五秒内连发 18 个 user_posted，间隔 0~1 秒。
    # 根因是**限速覆盖不全** —— 原有三套节流器都挂在具体调用点上，
    # 存在三个漏口：
    #   ① 博主遍历路径（user_posted）完全没有节流（只有关键词搜索有限速）
    #   ② 限速器是 per-account 维度 → 多账号时总速率 = 账号数 × 单账号速率
    #   ③ CompositeAdapter 双通道并行 → 同一次请求被放大成两次
    # 本节配置的是**进程级全局**节拍器：API 通道与 DOM 通道共享同一条速率线，
    # 从物理上消除上面三个漏口。
    global_pacer_min_interval_seconds: float = 2.5
    global_pacer_max_interval_seconds: float = 6.0
    global_pacer_jitter_seconds: float = 1.0
    rate_limit_backoff_recover_after: int = 3
    # ─── 图片下载节流（2026-11-10 新增）──────────────────────────────
    # 背景：原先只有「笔记详情」有节流，一篇 20 图的笔记会把 20 个图片请求
    # 在同一瞬间打出去（篇数 × (1 + 图片数)）。这里给图片请求单独加间隔。
    note_image_interval_seconds: float = 0.8
    note_image_interval_jitter_seconds: float = 0.4
    activity_future_window_days: int = 60
    # 多账号轮询：每个账号连续抓 N 篇后主动切换到下一个账号（避免触发频率限制）
    # 仅当配置了 ≥2 个已启用账号时生效；=1 时不切换
    account_rotation_notes: int = 25
    # ─── API-first 采集通道（2026-11-05 改造；2026-11-29 默认关闭） ───
    # True = 搜索/详情/博主笔记优先走 xhshow 签名 API（edith.xiaohongshu.com），
    #        失败自动回退 OpenCLI DOM 通道；False = 纯 OpenCLI（旧行为）。
    # 2026-11-29 默认 False：账号被平台打上风控标签后 API 直连被软封
    # （code:0 但返回空数据，xyw 探测 461「当前账号存在异常」），
    # 浏览器 DOM 通道不受影响。API 直连代码保留（api_first_enabled=True 可恢复），
    # 但默认不再发起任何 edith API 请求，避免持续消耗账号信用。
    api_first_enabled: bool = Field(False, validation_alias="API_FIRST_ENABLED")
    # 双通道并行抓取（2026-11-06）：True = API 与 DOM 通道同时发起，
    # 先返回者先用、另一路后台跑完把新增结果合并进来（补漏）；
    # False = 串行（API 失败才回退 DOM，等于旧行为）。
    # 注：只有 DOM 通道启 opencli 子进程，API 通道是纯 httpx，
    # 不存在两个 opencli 并发抢 npm symlink 的竞态（实测会 EEXIST 失败）。
    #
    # 2026-11-19：**默认改为 False**。
    # 起因：11-17 任务 74 被风控 —— 每次业务请求被双通道并发放大成两次，
    # 与「per-account 限速器叠加」共同把实际速率推到风控阈值之上。
    # 全局节拍器已让两条通道共享同一条速率线，但双通道并发仍会多发
    # 一倍请求量，且 DOM 通道的浏览器行为（滚动/下拉）本身也计入风控画像。
    # 串行模式：API 成功就不跑 DOM，失败才回退 —— 请求量减半。
    parallel_channels_enabled: bool = Field(False, validation_alias="PARALLEL_CHANNELS_ENABLED")
    # 定时任务触发抖动（2026-11-27）：每天同一分同一秒触发 = 机器人作息。
    # 开启后实际触发时刻 = 设定时间 + 0~14 分钟确定性抖动（由 schedule.id+日期派生，
    # 同一天内固定保证 slot 幂等，跨天变化避免固定作息）。测试默认关闭（conftest）。
    schedule_jitter_enabled: bool = Field(True, validation_alias="SCHEDULE_JITTER_ENABLED")
    # 图片下载通道："adapter" = 跟随当前适配器（API 优先，回退 opencli）；"opencli" = 强制 opencli
    image_download_channel: str = Field("adapter", validation_alias="IMAGE_DOWNLOAD_CHANNEL")
    # ─── 抖音采集（2026-11-05 扩充） ───
    # opencli 浏览器命令超时（秒）：抖音页 JS 渲染慢，默认 30s 会报
    # "did not render result cards"，抖音通道统一提到 120s
    douyin_browser_command_timeout: int = Field(120, validation_alias="DOUYIN_BROWSER_COMMAND_TIMEOUT")
    # 抖音 user-videos 等接口需要 sec_uid（抖音用户主页 ID 尾段）
    douyin_sec_uid: str = Field("", validation_alias="DOUYIN_SEC_UID")
    # 账号切换-自动登录：切换目标账号后等待扫码完成 的轮询间隔(秒)与总超时(秒)
    xhs_account_login_wait_interval: int = 5
    xhs_account_login_wait_timeout: int = 120
    # 定时任务多运行连续失败熔断（跨运行级）：阈值与冷却后自动重启间隔(分钟)
    # ScheduledCrawl 行内同名字段为空时回退到这两个全局默认
    schedule_consecutive_fail_limit: int = 3
    schedule_retry_interval_minutes: int = 60
    # ─── 存储路径(用户只设 DATA_DIR,其他自动从 DATA_DIR 推导) ───
    # 关联: docs/superpowers/specs/2026-08-17-launcher-storage-base-dir-design.md
    data_dir_setting: Path = Field(Path("./data"), validation_alias="DATA_DIR")
    # 子目录 *_DIR 默认从 DATA_DIR 拼,但如果用户在 .env 明确设了 *_DIR,
    # 就用用户值(向后兼容 + 高级用户可单独覆盖)
    image_dir_setting: Path | None = Field(default=None, validation_alias="IMAGE_DIR")
    export_dir_setting: Path | None = Field(default=None, validation_alias="EXPORT_DIR")
    archive_dir_setting: Path | None = Field(default=None, validation_alias="ARCHIVE_DIR")
    celery_folder_setting: Path | None = Field(default=None, validation_alias="CELERY_FOLDER")
    tmp_dir_setting: Path | None = Field(default=None, validation_alias="TMP_DIR")
    paddle_pdx_cache_home: Path | None = Field(default=None, validation_alias="PADDLE_PDX_CACHE_HOME")
    huggingface_cache_home: Path | None = Field(default=None, validation_alias="HF_HOME")
    # 任务子进程注册表路径（跨 API 与 worker 进程共享）
    task_registry_path: Path | None = Field(
        default=None, validation_alias="TASK_REGISTRY_PATH"
    )
    # ChromePool 启动的多 Chrome 实例的 user-data-dir 根目录
    chrome_user_data_dir: Path | None = Field(
        default=None, validation_alias="CHROME_USER_DATA_DIR"
    )
    # Chrome 二进制路径（ChromePool 启动用）
    chrome_bin: str = Field(
        "google-chrome",
        validation_alias="CHROME_BIN",
    )
    # opencli Browser Bridge 扩展解压目录（ChromePool 启动实例时 --load-extension）。
    # 配置后实例以非 headless 启动（扩展需真实窗口连接 opencli daemon）；
    # None = 保持 headless、不加载扩展（向后兼容）。
    opencli_extension_path: Path | None = Field(
        default=None, validation_alias="OPENCLI_EXTENSION_PATH"
    )

    @model_validator(mode="after")
    def _sync_storage_subdirs_from_data_dir(self) -> "Settings":
        """从 DATA_DIR 推导所有子目录,除非用户在 .env 明确设了。

        用户体验:只设一个 DATA_DIR=~/xhs-info-crawl,
        子目录自动 ~/xhs-info-crawl/{images,exports,archive,logs,paddlex,huggingface,celery,tmp,run}
        关联 spec: docs/superpowers/specs/2026-08-17-launcher-storage-base-dir-design.md
        """
        data_dir = self.data_dir_setting
        # 把 ~ 展开
        if str(data_dir).startswith("~"):
            data_dir = Path(os.path.expanduser(str(data_dir)))
            self.data_dir_setting = data_dir

        defaults = {
            "image_dir_setting": data_dir / "images",
            "export_dir_setting": data_dir / "exports",
            "archive_dir_setting": data_dir / "archive",
            "celery_folder_setting": data_dir / "celery",
            "tmp_dir_setting": data_dir / "tmp",
            "paddle_pdx_cache_home": data_dir / "paddlex",
            "huggingface_cache_home": data_dir / "huggingface",
            "task_registry_path": data_dir / "run" / "task_registry.json",
            "chrome_user_data_dir": data_dir / "chrome-pool",
        }
        for attr, default_path in defaults.items():
            if getattr(self, attr) is None:
                setattr(self, attr, default_path)

        # 路径锚定治理（2026-09-12）：所有路径字段统一归一化为绝对路径（锚定项目根），
        # 与进程 CWD 无关——消费方即使忘调 resolve_project_path 也不会解析到
        # CWD 相对位置（曾因此把 Chrome user-data-dir 落到 backend/data/ 空目录）
        for attr in (
            "data_dir_setting",
            "image_dir_setting",
            "export_dir_setting",
            "archive_dir_setting",
            "celery_folder_setting",
            "tmp_dir_setting",
            "paddle_pdx_cache_home",
            "huggingface_cache_home",
            "task_registry_path",
            "chrome_user_data_dir",
            "opencli_extension_path",
            "frontend_dist_path",
        ):
            val = getattr(self, attr)
            if val is not None and not Path(val).is_absolute():
                setattr(self, attr, self.project_root / val)
        return self

    def resolve_project_path(self, path: Path) -> Path:
        return path if path.is_absolute() else self.project_root / path

    @computed_field
    @property
    def data_dir(self) -> Path:
        return self.resolve_project_path(self.data_dir_setting)

    @computed_field
    @property
    def sqlite_path(self) -> Path:
        return self.data_dir / "app.db"

    @computed_field
    @property
    def image_dir(self) -> Path:
        return self.resolve_project_path(self.image_dir_setting) if self.image_dir_setting else self.data_dir / "images"

    @computed_field
    @property
    def export_dir(self) -> Path:
        return self.resolve_project_path(self.export_dir_setting) if self.export_dir_setting else self.data_dir / "exports"

    @computed_field
    @property
    def archive_dir(self) -> Path:
        return self.resolve_project_path(self.archive_dir_setting) if self.archive_dir_setting else self.data_dir / "archive"

    @computed_field
    @property
    def celery_folder(self) -> Path:
        return self.resolve_project_path(self.celery_folder_setting) if self.celery_folder_setting else self.data_dir / "celery"

    @computed_field
    @property
    def task_registry_file(self) -> Path:
        """解析后的任务注册表文件路径（绝对路径，在项目内）。"""
        path = self.task_registry_path or self.data_dir / "run" / "task_registry.json"
        return self.resolve_project_path(path)

    @computed_field
    @property
    def tmp_dir(self) -> Path:
        """解析后的临时文件目录（绝对路径，在项目内）。"""
        path = self.tmp_dir_setting or self.data_dir / "tmp"
        return self.resolve_project_path(path)

    @computed_field
    @property
    def opencli_extension_dir(self) -> Path | None:
        """解析后的 opencli Browser Bridge 扩展目录（绝对路径）；未配置返回 None。"""
        if self.opencli_extension_path is None:
            return None
        return self.resolve_project_path(self.opencli_extension_path)

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def trusted_host_list(self) -> list[str]:
        """TrustedHostMiddleware 白名单（防 DNS rebinding）。

        2026-11-19 安全加固：服务只监听 127.0.0.1，但「只监听回环」挡不住
        DNS rebinding —— 攻击者把 evil.com 解析到 127.0.0.1，浏览器即认为同源，
        恶意 JS 能读 localStorage 里的 JWT 并完全接管本地 API。

        默认白名单覆盖本机的四种访问写法（localhost / 127.0.0.1 / 打包版
        随机端口 / 局域网 IP 需显式配置）。**不要加 "*"**。
        """
        hosts = [h.strip() for h in self.trusted_hosts.split(",") if h.strip()]
        return hosts or ["localhost", "127.0.0.1", "testserver"]

    @property
    def effective_database_url(self) -> str:
        """DATABASE_URL 缺省时自动从 DATA_DIR 拼 sqlite:///$DATA_DIR/app.db,
        保证 db 跟随 DATA_DIR(用户只设一个 base 目录即可)。
        关联 spec: docs/superpowers/specs/2026-08-17-launcher-storage-base-dir-design.md
        """
        if self.database_url and self.database_url.startswith("sqlite:///./"):
            # 老式 dev 相对路径 → 用 DATA_DIR 重写
            return f"sqlite:///{self.sqlite_path}"
        if self.database_url and self.database_url.startswith("sqlite:///"):
            # 已经是绝对路径(用户自配),保留
            return self.database_url
        # 完全缺省 → 自动从 DATA_DIR 拼
        return f"sqlite:///{self.sqlite_path}"

    def ensure_runtime_directories(self) -> None:
        for path in (
            self.sqlite_path.parent,
            self.image_dir,
            self.export_dir,
            self.archive_dir,
            self.celery_folder / "queue",
            self.celery_folder / "processed",
            self.task_registry_file.parent,
            self.tmp_dir,
            self.resolve_project_path(self.paddle_pdx_cache_home),
            self.resolve_project_path(self.huggingface_cache_home),
        ):
            path.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    # 关键:在 Python 进程启动时设置环境变量,确保 paddleocr/huggingface 不污染用户 home
    # 之前只靠 scripts/dev-worker.sh 的 export,直接跑 uvicorn/celery 时会缺失
    cache_home = str(settings.paddle_pdx_cache_home.resolve())
    hf_home = str(settings.huggingface_cache_home.resolve())
    os.environ.setdefault("PADDLE_PDX_CACHE_HOME", cache_home)
    os.environ.setdefault("HF_HOME", hf_home)
    # 确保目录存在
    settings.paddle_pdx_cache_home.mkdir(parents=True, exist_ok=True)
    settings.huggingface_cache_home.mkdir(parents=True, exist_ok=True)
    return settings
