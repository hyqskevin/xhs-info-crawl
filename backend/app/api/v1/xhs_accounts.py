"""多小红书账号配置 CRUD + check-login 端点。

关联 spec:
- docs/superpowers/specs/2026-08-10-multi-xhs-account-design.md
- docs/superpowers/specs/2026-08-12-xhs-account-registration.md
"""
import logging
import re
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import get_db
from app.core.security import require_admin
from app.models.xhs_account import XhsAccount
from app.services.audit import record_audit
from app.services.crawler import AuthenticationRequired, VerificationRequired
from app.services.opencli_adapter import OpenCLIAdapter
from app.services.chrome_pool import ChromePool, ChromeLaunchError, get_global_chrome_pool
from app.services.profile_probe import read_live_context_id
from app.tasks.crawl.accounts import account_profile_alias

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/xhs-accounts", tags=["xhs-accounts"])
Admin = Annotated[dict[str, str], Depends(require_admin)]


# ── 工具函数 ──────────────────────────────────────────────────────────────


_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slugify(name: str) -> str:
    """从 name 派生 session_name 候选：小写 + 仅保留 [a-z0-9] + 折叠连续分隔符 + 去首尾分隔符。

    例: "hanamaki" → "hanamaki"；"测试 账号" → ""；"My Account!" → "my-account"
    """
    slug = _SLUG_RE.sub("-", name.strip().lower()).strip("-")
    return slug


def _next_available_session_name(db: Session, name: str) -> str:
    """根据 name 自动生成不重复的 session_name（xhs-<slug> 或 xhs-<slug>-N）。

    - 第一个同名：xhs-<slug>
    - 重名：xhs-<slug>-2、-3、...
    - 若 name slugify 后为空（纯中文/空格）：使用 xhs-account-<id> 兜底
    """
    base_slug = _slugify(name)
    if not base_slug:
        # name 全部是非 ASCII 字符（中文）→ 取 XhsAccount 表当前最大 id + 1 作为兜底后缀
        max_id = db.scalar(select(XhsAccount.id).order_by(XhsAccount.id.desc())) or 0
        base_slug = f"account-{max_id + 1}"
    candidate = f"xhs-{base_slug}"
    existing = set(
        db.scalars(
            select(XhsAccount.session_name).where(XhsAccount.session_name.like(f"{candidate}%"))
        ).all()
    )
    if candidate not in existing:
        return candidate
    n = 2
    while f"{candidate}-{n}" in existing:
        n += 1
    return f"{candidate}-{n}"
DB = Annotated[Session, Depends(get_db)]


_CDP_PORT_START = 9223
_CDP_PORT_RANGE = 100  # 与 chrome_pool.py 同口径：9223-9322 范围分配


def _next_available_cdp_port(db: Session) -> int:
    """从 9223 开始扫描，跳过已被占用的端口，返回第一个空闲端口。"""
    used = set(
        db.scalars(
            select(XhsAccount.cdp_port).where(XhsAccount.cdp_port.is_not(None))
        ).all()
    )
    for offset in range(_CDP_PORT_RANGE):
        candidate = _CDP_PORT_START + offset
        if candidate not in used:
            return candidate
    raise HTTPException(507, "CDP 端口池（9223-9322）已用尽，请先禁用部分账号")


class XhsAccountIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    remark: str = Field(default="", max_length=256)
    # 可选：不填则按 name 自动生成 xhs-<slug>（重名追加 -2/-3）
    session_name: str | None = Field(default=None, min_length=1, max_length=64)
    # 可选：绑定的 opencli Browser Bridge profile 名（contextId，如 dapsmxcw）；账号一对一
    profile: str | None = Field(default=None, max_length=64)
    # 小红书用户 ID；可手动填，也可由 check-login 调 whoami 自动覆盖
    platform_user_id: str | None = Field(default=None, max_length=64)
    enabled: bool = True
    priority: int = 0
    # 2026-11-05 抖音扩充：账号所属平台（'xhs'|'douyin'）
    platform: str = Field(default="xhs", pattern="^(xhs|douyin)$")


class XhsAccountUpdateIn(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=64)
    remark: str | None = Field(default=None, max_length=256)
    # 允许事后绑定/改绑 opencli profile；空串 = 清除绑定（回退 session_name 别名）
    profile: str | None = Field(default=None, max_length=64)
    # 高级字段：允许用户事后绑定/修改小红书用户 ID
    platform_user_id: str | None = Field(default=None, max_length=64)
    # CDP 端口：9223-9322 范围（与 chrome_pool._CDP_PORT_START/_CDP_PORT_RANGE 同口径）
    cdp_port: int | None = Field(default=None, ge=9223, le=9322)
    enabled: bool | None = None
    priority: int | None = None
    # 2026-11-05 抖音扩充：切换账号所属平台
    platform: str | None = Field(default=None, pattern="^(xhs|douyin)$")


def _ensure_profile_free(db: Session, profile: str | None, exclude_id: int | None = None) -> None:
    """profile 一对一绑定校验：已被其他账号绑定时 409。"""
    if not profile:
        return
    query = select(XhsAccount).where(XhsAccount.profile == profile)
    if exclude_id is not None:
        query = query.where(XhsAccount.id != exclude_id)
    existing = db.scalar(query)
    if existing is not None:
        raise HTTPException(409, f"profile '{profile}' 已绑定到账号 '{existing.name}'")


def _account_cdp_endpoint(account: XhsAccount) -> str | None:
    """该账号 Chrome 实例的 CDP 地址（未分配端口 → None）。"""
    return f"http://127.0.0.1:{account.cdp_port}" if account.cdp_port is not None else None


def _heal_profile_bindings(db, pairs: list[tuple[XhsAccount, str | None]]) -> None:
    """按「实例实时 contextId」纠正账号的 profile 绑定（两阶段，规避 UNIQUE 约束）。

    2026-11-10：``xhs_accounts.profile`` 上有 UNIQUE 索引。两个账号的 profile 被
    **互换**时（账号1 要 dapsmxcw、账号2 要 u42bcdq6，但当前正好各占着对方的），
    单条 UPDATE 会撞 ``UNIQUE constraint failed: xhs_accounts.profile``。

    → 阶段① 把所有待纠正账号的 profile 置 NULL（腾出唯一键）
    → 阶段② 再逐个写回正确值。

    ``pairs`` = [(账号, 该账号应绑的 contextId), ...]；``None`` 表示**解绑**
    （占用者真实身份未知时，先腾出唯一键，等它自己被探测时再纠正）。
    异常不外抛（自愈失败不应阻断探测结果）。
    """
    if not pairs:
        return
    try:
        for acc, _ctx in pairs:
            acc.profile = None
        db.commit()
        for acc, ctx in pairs:
            acc.profile = ctx
            logger.info("profile 绑定已纠正：%s → %s", acc.name, ctx or "(解绑)")
        db.commit()
    except Exception as exc:  # noqa: BLE001 - 自愈失败不阻断
        db.rollback()
        logger.warning("profile 绑定纠正失败：%s", exc)


def _dump(account: XhsAccount) -> dict[str, Any]:
    return {
        "id": account.id,
        "name": account.name,
        "remark": account.remark,
        "session_name": account.session_name,
        "profile": account.profile,
        "platform_user_id": account.platform_user_id,
        "cdp_port": account.cdp_port,
        "login_status": account.login_status,
        "enabled": account.enabled,
        "priority": account.priority,
        "platform": getattr(account, "platform", "xhs"),
        "created_at": account.created_at,
        "updated_at": account.updated_at,
    }


@router.get("")
def list_xhs_accounts(_: Admin, db: DB) -> dict:
    rows = db.scalars(
        select(XhsAccount).order_by(XhsAccount.priority, XhsAccount.id)
    ).all()
    # 与 /settings/{kind} 口径一致：data 直接返回数组，前端 rows.value = res.data.data
    return {"code": 200, "message": "success", "data": [_dump(r) for r in rows]}


@router.post("", status_code=status.HTTP_201_CREATED)
def create_xhs_account(payload: XhsAccountIn, _: Admin, db: DB) -> dict:
    # session_name 不填 → 自动按 name 生成 xhs-<slug>（重名追加 -2/-3）
    # 显式传入 → 校验唯一性
    if payload.session_name:
        existing = db.scalar(
            select(XhsAccount).where(XhsAccount.session_name == payload.session_name)
        )
        if existing is not None:
            raise HTTPException(409, f"session_name '{payload.session_name}' 已存在")
        session_name = payload.session_name
    else:
        session_name = _next_available_session_name(db, payload.name)
    account = XhsAccount(
        name=payload.name,
        remark=payload.remark,
        session_name=session_name,
        profile=payload.profile or None,
        platform_user_id=payload.platform_user_id,
        enabled=payload.enabled,
        priority=payload.priority,
        platform=payload.platform,
        # 仅启用账号分配端口（画布块1.9）：停用账号不占端口池，启用时再分配
        cdp_port=_next_available_cdp_port(db) if payload.enabled else None,
    )
    _ensure_profile_free(db, account.profile)
    db.add(account)
    db.commit()
    db.refresh(account)
    return {"code": 201, "message": "success", "data": _dump(account)}


@router.put("/{account_id}")
def update_xhs_account(account_id: int, payload: XhsAccountUpdateIn, _: Admin, db: DB) -> dict:
    account = db.get(XhsAccount, account_id)
    if account is None:
        raise HTTPException(404, "账号不存在")
    if payload.name is not None:
        account.name = payload.name
    if payload.remark is not None:
        account.remark = payload.remark
    if payload.profile is not None:
        account.profile = payload.profile or None
        _ensure_profile_free(db, account.profile, exclude_id=account.id)
    if payload.platform_user_id is not None:
        account.platform_user_id = payload.platform_user_id or None
    if payload.platform is not None:
        account.platform = payload.platform
    if payload.enabled is not None and payload.enabled != account.enabled:
        account.enabled = payload.enabled
        if payload.enabled:
            # 启用：补分配端口（画布块1.9）
            account.cdp_port = _next_available_cdp_port(db)
        else:
            # 停用：释放 Chrome 实例 + 归还端口（release 失败不阻断，同端口变更语义）
            try:
                get_global_chrome_pool().release(account.session_name)
            except Exception:  # noqa: BLE001
                pass
            account.cdp_port = None
    if payload.priority is not None:
        account.priority = payload.priority
    # CDP 端口变更：唯一性校验 + release 旧 Chrome 实例（仅启用账号可改，画布块1.9）
    if payload.cdp_port is not None and payload.cdp_port != account.cdp_port:
        if not account.enabled:
            raise HTTPException(409, "账号已停用，启用后才能修改端口")
        existing = db.scalar(
            select(XhsAccount).where(
                XhsAccount.cdp_port == payload.cdp_port,
                XhsAccount.id != account.id,
            )
        )
        if existing is not None:
            raise HTTPException(409, f"端口 {payload.cdp_port} 已被账号「{existing.name}」占用")
        try:
            get_global_chrome_pool().release(account.session_name)
        except Exception:  # noqa: BLE001 - release 失败不阻断配置变更
            pass
        account.cdp_port = payload.cdp_port
    db.commit()
    db.refresh(account)
    return {"code": 200, "message": "success", "data": _dump(account)}


@router.delete("/{account_id}")
def delete_xhs_account(account_id: int, _: Admin, db: DB) -> dict:
    account = db.get(XhsAccount, account_id)
    if account is None:
        # 修复(2026-09-01 P2 #5): 与 batch_delete_xhs_accounts 404 语义对齐,
        # 不存在资源直接 404,避免前端误以为删除成功。
        raise HTTPException(404, "账号不存在")
    db.delete(account)
    db.commit()
    return {"code": 200, "message": "success", "data": {"id": account_id}}


# ── 批量删除 ──────────────────────────────────────────────────────────────


class BatchDeleteIdsIn(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=500)


class BatchDeleteOut(BaseModel):
    deleted_count: int


@router.post("/batch-delete", response_model=BatchDeleteOut)
def batch_delete_xhs_accounts(
    payload: BatchDeleteIdsIn,
    request: Request,
    actor: Admin,
    db: DB,
):
    """批量删除小红书账号配置。

    无关联表清理（XhsAccount 无外键关联）。部分 id 不存在 → 404 整体回滚。

    关联 spec: docs/superpowers/specs/2026-08-13-settings-batch-delete-design.md §2.1
    """
    rows = db.scalars(select(XhsAccount).where(XhsAccount.id.in_(payload.ids))).all()
    if len(rows) != len(set(payload.ids)):
        raise HTTPException(404, "部分账号不存在，已取消")
    deleted_ids = [r.id for r in rows]
    for r in rows:
        db.delete(r)
    db.commit()
    record_audit(
        actor_user_id=None,
        actor_username=actor["username"],
        action="xhs_accounts_batch_deleted",
        resource_type="xhs_account",
        target_label=f"batch of {len(deleted_ids)}",
        method="POST",
        path="/api/v1/xhs-accounts/batch-delete",
        status_code=200,
        client_ip=request.client.host if request.client else "127.0.0.1",
        extra={"deleted_ids": deleted_ids, "deleted_count": len(deleted_ids)},
    )
    return BatchDeleteOut(deleted_count=len(rows))


def _account_platform(account: XhsAccount) -> str:
    """账号所属平台（2026-11-06 抖音扩充；历史行默认 xhs）。"""
    return getattr(account, "platform", "xhs") or "xhs"


@router.post("/{account_id}/check-login")
def check_login(account_id: int, _: Admin, db: DB) -> dict:
    """检查指定账号的登录状态（2026-08-24 改用 profile_alias 走 opencli --profile 通道）。

    流程：
    1. 设 login_status='logging_in'（中间态,前端可轮询显示「正在检查」）
    2. 构造 OpenCLIAdapter: session=account.session_name, profile_alias=account.session_name
       （session_name 直接作为 opencli profile 别名;零 schema 改动）
    3. 调 adapter.check_login() —— 经 browser <session> eval 读 RWP_LOGIN_TOKEN.uid
       （不再依赖 xiaohongshu whoami,实测后者返回硬编码假账号）
    4. 成功：login_status='logged_in' + 自动落库 platform_user_id
       未登录：login_status='logged_out'
       其他异常：503

    cdp_endpoint / ChromePool 仍保留作为向后兼容 fallback —— 当 profile_alias 通道
    失败或 ChromePool 路线被强制启用时,cdp_endpoint 仍可用。
    """
    account = db.get(XhsAccount, account_id)
    if account is None:
        raise HTTPException(404, "账号不存在")
    if not account.enabled:
        raise HTTPException(409, "账号已停用，请先启用账号（启用时自动分配端口）")
    settings = get_settings()

    # 2. profile_alias 通道:绑定 profile 优先，否则 session_name 别名
    # （spec 2026-09-12-account-profile-binding §3）
    profile_alias = account_profile_alias(account)
    # 向后兼容:如有 cdp_port 也仍可走 CDP 通道作为兜底（不影响主路径）
    cdp_endpoint = (
        f"http://127.0.0.1:{account.cdp_port}"
        if account.cdp_port is not None
        else None
    )
    if account.cdp_port is not None:
        # 探测只读：用 .get()（不启动 Chrome）。没实例时先探测 DB 端口——
        # 后端重启会清 pool 内存态，但账号的 Chrome 可能还活着（持久化登录态仍在），
        # 此时 adopt 复用后走真实探测；端口确实无活 Chrome → not_started。
        # 用户主动「扫码登录」才走 acquire() 启动 Chrome。
        chrome_pool = get_global_chrome_pool()
        existing = chrome_pool.get(account.session_name)
        if existing is None or not existing.alive():
            from app.services.opencli_extension import cdp_version_ok
            if cdp_version_ok(account.cdp_port):
                chrome_pool.adopt_existing(account.session_name, account.cdp_port)
            else:
                # not_started ≠ 未登录：Chrome 关了不代表登录态丢了（profile 持久）。
                # 已有 logged_in 时不覆盖，避免"明明登录了却显示未登录"
                if account.login_status != "logged_in":
                    account.login_status = "not_started"
                    db.commit()
                    db.refresh(account)
                return {
                    "code": 200, "message": "success",
                    "data": {
                        **_dump(account),
                        "logged_in": False,
                        "reason": "not_started",
                    },
                }
    try:
        # 走真实探测才设 logging_in 中间态（not_started 快路径不碰登录态）
        account.login_status = "logging_in"
        db.commit()
        db.refresh(account)
        platform = _account_platform(account)
        if platform == "douyin":
            from app.services.douyin_adapter import DouyinAdapter

            adapter = DouyinAdapter(
                settings,
                session=account.session_name,
                cdp_endpoint=cdp_endpoint,
                profile_alias=profile_alias,
            )
        else:
            adapter = OpenCLIAdapter(
                settings,
                session=account.session_name,
                profile_alias=profile_alias,
            )
        raw = adapter.check_login(foreground=True, timeout=8)
        account.login_status = "logged_in"
        # check_login 现在返 {logged_in, uid, user_id, ...} —— user_id 由实现映射自 uid
        user_id = (raw or {}).get("user_id") or (raw or {}).get("uid")
        if user_id and not account.platform_user_id:
            account.platform_user_id = str(user_id)
        db.commit()
        db.refresh(account)
        return {
            "code": 200, "message": "success",
            "data": {**_dump(account), "logged_in": True, "raw": raw},
        }
    except (AuthenticationRequired, VerificationRequired) as exc:
        account.login_status = "logged_out"
        db.commit()
        db.refresh(account)
        return {
            "code": 200, "message": "success",
            "data": {**_dump(account), "logged_in": False, "error": str(exc)},
        }
    except Exception as exc:
        # 异常时不改 login_status（保留 logging_in 让前端继续轮询?或者改回 unknown）
        # 这里改回 unknown — 用户下次手动重试
        account.login_status = "unknown"
        db.commit()
        db.refresh(account)
        raise HTTPException(503, f"登录检查失败：{exc}") from exc


def open_account_login_page(settings, db: Session, account: XhsAccount) -> dict[str, Any]:
    """打开账号绑定的 Chrome 实例并前台导航到 explore 页。

    供 open-login 端点与 tasks.restart PAUSED 分支复用（画布块5.1）：
    adopt/acquire → 扩展就绪门闩 → CDP 直连导航 → opencli fallback → 自动建档。
    返回 {"url", "session", "port"}；Chrome 启动失败/扩展未连接抛 HTTPException。
    """
    from app.services.opencli_extension import cdp_version_ok, wait_browser_session_ready

    cdp_endpoint = (
        f"http://127.0.0.1:{account.cdp_port}"
        if account.cdp_port is not None
        else None
    )
    chrome_pool = get_global_chrome_pool()
    if account.cdp_port is not None and cdp_version_ok(account.cdp_port):
        # DB 记录端口上有活 Chrome（后端重启后 pool 内存态丢失的常见场景）→ adopt 复用，
        # 避免 acquire 重分配端口与 DB cdp_port 错位（UNIQUE 冲突 500）
        instance = chrome_pool.adopt_existing(account.session_name, account.cdp_port)
        # adopt 的实例可能不健康（所有 tab 已关 → No current window）：
        # 短超时健康检查不过 → release 后重启全新实例
        if not wait_browser_session_ready(settings, account.session_name, timeout_s=5.0, cdp_endpoint=cdp_endpoint):
            chrome_pool.release(account.session_name)
            instance = chrome_pool.acquire(account.session_name, preferred_port=account.cdp_port)
    else:
        try:
            # preferred_port = 账号自己的 DB 端口：空闲时优先复用，
            # 写回 DB 不会撞其他账号的 cdp_port UNIQUE 约束；None（未分配）由 pool 挑选
            instance = chrome_pool.acquire(account.session_name, preferred_port=account.cdp_port)
        except ChromeLaunchError as exc:
            raise HTTPException(503, f"Chrome 实例启动失败：{exc}") from exc
    # 同步端口回 DB（覆盖启用后首次打开、cdp_port=None 的场景）
    if instance.port != account.cdp_port:
        account.cdp_port = instance.port
        db.commit()
    # pool 实际分配端口可能与 DB 记录不同（跨进程端口冲突后重分配）——
    # 必须在 acquire 之后按实例动态端口解析，用旧端口会打开错误的 Chrome 实例
    cdp_endpoint = f"http://127.0.0.1:{instance.port}"
    # Chrome 新启动后 Browser Bridge 扩展连接 daemon 有几秒延迟——
    # 必须等扩展就绪再 open，否则命令落在 about:blank（2026-09-03 现场根因）
    # 门闩（2026-09-12）：用 --profile 探测直到不再报 not connected，
    # 未连接超时 → 503 绝不发 open（封死静默回退默认 profile 路径）
    profile_alias = account_profile_alias(account)
    # 门闩（2026-09-12）：用 --profile 探测直到不再报 not connected，
    # 未连接超时 → 503 绝不发 open（封死静默回退默认 profile 路径）。
    # ⚠️ 2026-11-06：API 优先模式下**不需要扩展**（API 只用 CDP 导 cookie），
    # 且 CDP 直连导航登录页也不依赖扩展 → 扩展未就绪时不再阻断，
    # 走下面的 CDP 直连路径即可完成扫码登录。
    api_first = bool(getattr(settings, "api_first_enabled", False))
    extension_ready = wait_browser_session_ready(
        settings, account.session_name, timeout_s=15.0, cdp_endpoint=cdp_endpoint, profile_alias=profile_alias
    )
    if not extension_ready and not api_first:
        raise HTTPException(503, "浏览器扩展尚未连接 daemon，请稍后重试（Chrome 刚启动需要几秒完成扩展连接）")
    # 打开小红书登录页（在 Chrome 实例中打开，前台）
    # 路由（2026-09-12 收紧）：只走 CDP 直连。账号实例的 CDP 端口是确定性路由，
    # 不再 fallback 到 opencli open——daemon 未连该账号 profile 时 opencli 会
    # 静默回退默认 profile（用户实测每次都开进默认 Chrome 的根因）。
    # CDP 失败 = 实例异常，直接 503 让用户重试，绝不静默换道。
    try:
        import json
        import urllib.request
        import websockets.sync.client as ws_client
        # 1. 找已有的小红书 tab 直接激活；没有则复用 blank 启动页导航（画布：
        # 只打开一个 explore 页——新实例启动自带 about:blank，复用它而非新建 tab，
        # 避免"一堆 blank + explore"堆积）
        with urllib.request.urlopen(f"http://127.0.0.1:{account.cdp_port}/json/list", timeout=5) as resp:
            tabs = json.loads(resp.read().decode())
        pages = [t for t in tabs if t.get("type") == "page"]
        target = next((t for t in pages if "xiaohongshu" in t.get("url", "")), None)
        if target is None:
            # 优先复用空白启动页（about:blank / 新标签页），都没有才新建 tab
            target = next(
                (t for t in pages if t.get("url", "").startswith(("about:blank", "chrome://newtab"))),
                None,
            )
        if target is None:
            # 创建新 tab（/json/new 只创建不导航，需 websocket 发 Page.navigate）。
            # Chrome 111+ 对 /json/new 强制 PUT，GET 一律 405 —— 必须用 Request(method="PUT")，
            # 传字符串 URL 默认 GET，CDP 直连永远失败跌进 opencli fallback（2026-09-12 现场根因）
            req = urllib.request.Request(
                f"http://127.0.0.1:{account.cdp_port}/json/new", method="PUT"
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                target = json.loads(resp.read().decode())
        # 导航到登录页（复用的 blank 页或新建 tab 都需要 navigate；已是 xiaohongshu 的 tab 跳过）
        if "xiaohongshu" not in target.get("url", ""):
            with ws_client.connect(target["webSocketDebuggerUrl"], timeout=5) as ws:
                ws.send(json.dumps({
                    "id": 1, "method": "Page.navigate",
                    # 2026-11-06：按账号平台选登录页（抖音账号导航到 douyin.com）
                    "params": {"url": (
                        settings.douyin_login_url
                        if (_account_platform(account) == "douyin")
                        else settings.xhs_login_url
                    )}
                }))
                ws.recv()
        # 2. 激活 tab（拉前台）
        urllib.request.urlopen(
            f"http://127.0.0.1:{account.cdp_port}/json/activate/{target['id']}", timeout=5
        )
    except Exception as cdp_exc:
        logger.warning("CDP 直连打开登录页失败（账号 %s，端口 %s）：%s", account.session_name, account.cdp_port, cdp_exc)
        raise HTTPException(
            503,
            f"CDP 直连打开登录页失败：{cdp_exc}。不再回退 opencli（会静默开到默认 profile），请重试或点「检测环境」排查",
        ) from cdp_exc
    # 自动建档（2026-09-12）：池实例扩展首次连上 daemon 时，把未命名 contextId
    # rename 成账号别名并回填 profile；失败仅日志不阻断
    try:
        from app.services.profile_binding import ensure_profile_binding
        bound_ctx = ensure_profile_binding(settings, account)
        if bound_ctx and not account.profile:
            account.profile = bound_ctx
            db.commit()
    except Exception as exc:
        logger.warning("profile 自动建档失败（不影响登录页打开）：%s", exc)
    # 返回与实际导航一致的登录页 URL（抖音账号此前误报小红书 URL）
    login_url = (
        settings.douyin_login_url if _account_platform(account) == "douyin" else settings.xhs_login_url
    )
    return {"url": login_url, "session": account.session_name, "port": instance.port}


@router.post("/{account_id}/open-login")
def open_login(account_id: int, _: Admin, db: DB) -> dict:
    """打开小红书登录页（让用户扫码登录该账号）。

    强制路由到该账号的独立 Chrome 实例（ChromePool）——保证扫码后 cookie
    写入该账号对应的 user-data-dir，下次抓取自动使用。
    """
    account = db.get(XhsAccount, account_id)
    if account is None:
        raise HTTPException(404, "账号不存在")
    if not account.enabled:
        raise HTTPException(409, "账号已停用，请先启用账号（启用时自动分配端口）")
    data = open_account_login_page(get_settings(), db, account)
    # 抖音账号：登录页换抖音首页（open_account_login_page 内部按 platform 选 URL）
    return {"code": 200, "message": "success", "data": data}


@router.get("/profile-probe/all")
def profile_probe_all(_: Admin, db: DB) -> dict:
    """一次性无副作用扫描**所有启用账号**的 Chrome profile 登录态。

    2026-11-10（花卷需求）：仪表盘首页自动检测，不必去账号管理页手动点 CDP。
    每个账号走纯 CDP 只读探测（不开页面/不新建 tab/不拉前台）。

    返回 ``{accounts: [...], summary: {total, logged_in, not_logged, blank_tabs}}``。
    """
    from app.services.profile_probe import probe_profile_login

    accounts = list(db.scalars(
        select(XhsAccount).where(XhsAccount.enabled.is_(True)).order_by(XhsAccount.priority, XhsAccount.id)
    ).all())
    rows = []
    # 待自愈的 (账号, 正确的 live contextId) 收集对，循环结束后统一落地
    # （两阶段处理，避免 profile **互换**时撞 UNIQUE 约束）
    heal_pairs: list[tuple[XhsAccount, str]] = []
    for acc in accounts:
        cdp_endpoint = (
            f"http://127.0.0.1:{acc.cdp_port}" if acc.cdp_port is not None else None
        )
        result = probe_profile_login(cdp_endpoint)
        result.update({
            "account_id": acc.id,
            "account_name": acc.name,
            "session_name": acc.session_name,
            "cdp_port": acc.cdp_port,
            "db_login_status": acc.login_status,
            # DB 里绑的 profile + 实例实时登记的真实 contextId（两者不一致 = 绑反了）
            "bound_profile": acc.profile,
        })
        # 2026-11-10：读该实例实时登记的 contextId（权威），并在与 DB 绑定不一致时自动纠正。
        # 避免 opencli alias 注册表过期导致「自动识别」把 profile 绑反。
        try:
            live_ctx = read_live_context_id(cdp_endpoint)
        except Exception as exc:  # noqa: BLE001 - 探测失败不阻断
            live_ctx = None
            logger.info("live_context_id 读取失败（%s）：%s", acc.name, exc)
        result["live_context_id"] = live_ctx
        if live_ctx and acc.profile and live_ctx != acc.profile:
            logger.info(
                "profile 待自愈纠正：%s 的 profile %s → %s（按实例实时 contextId）",
                acc.name, acc.profile, live_ctx,
            )
            heal_pairs.append((acc, live_ctx))
            result["bound_profile"] = live_ctx
        rows.append(result)
        # 同步 DB 缓存（2026-11-10：uid 空串也算未回填）
        uid = result.get("uid")
        if (not uid) and result["logged_in"] and acc.cdp_port is not None:
            try:
                from app.services.opencli_adapter import OpenCLIAdapter
                adapter = OpenCLIAdapter(
                    get_settings(),
                    session=acc.session_name,
                    cdp_endpoint=f"http://127.0.0.1:{acc.cdp_port}",
                )
                uid = adapter.fetch_my_user_id()
                result["uid"] = uid
            except Exception as exc:  # noqa: BLE001
                logger.info("profile-probe/all uid 兜底失败（%s）: %s", acc.name, exc)
        if result["logged_in"]:
            if acc.login_status != "logged_in":
                acc.login_status = "logged_in"
            if uid and not (acc.platform_user_id or "").strip():
                acc.platform_user_id = str(uid)
            db.commit()

    # ── profile 自愈落地（两阶段，规避 UNIQUE 约束）────────────────────────
    _heal_profile_bindings(db, heal_pairs)

    summary = {
        "total": len(rows),
        "logged_in": sum(1 for r in rows if r["logged_in"]),
        "not_logged": sum(1 for r in rows if not r["logged_in"]),
        "blank_tabs": sum(int(r.get("blank_tabs") or 0) for r in rows),
    }
    return {"code": 200, "message": "success", "data": {"accounts": rows, "summary": summary}}


@router.get("/{account_id}/profile-probe")
def profile_probe(account_id: int, _: Admin, db: DB) -> dict:
    """**无副作用**探测账号 Chrome profile 的登录态（2026-11-10 新增）。

    与 ``check-login`` 的关键差异：
    - ``check-login`` 走 ``adapter.check_login(foreground=True)`` → 拉前台窗口，
      且 eval 在 about:blank 上失败时会 ``_open_page_and_wait()`` **再开一个新 tab**
      （按 2026-09-04 设计「保留不关」）→ 每次探测都留下空白页，累积成 6-8 个。
    - 本端点走**纯 CDP 只读**：``/json/list`` + ``Runtime.evaluate`` 读现有 tab 的
      localStorage，**不开页面 / 不新建 tab / 不拉前台 / 不关 tab**。

    用于仪表盘首页自动扫描（花卷 2026-11-10 需求：不必去账号管理页手动点 CDP）。

    返回 ``{logged_in, reason, uid, tabs, blank_tabs, xiaohongshu_tabs, cdp_port}``。
    """
    from app.services.profile_probe import probe_profile_login

    account = db.get(XhsAccount, account_id)
    if account is None:
        raise HTTPException(404, "账号不存在")
    cdp_endpoint = (
        f"http://127.0.0.1:{account.cdp_port}" if account.cdp_port is not None else None
    )
    result = probe_profile_login(cdp_endpoint)
    result["cdp_port"] = account.cdp_port
    result["account_name"] = account.name
    result["session_name"] = account.session_name
    # 2026-11-10：透出该实例**实时**登记的 contextId（权威），便于人工核对
    # DB 里绑的 profile 是否与实际 Chrome 实例一致（曾发生绑反）。
    result["live_context_id"] = read_live_context_id(cdp_endpoint)
    # 同步 DB 缓存（不改变「未启动」语义）
    # 2026-11-10：uid 回填条件放宽 —— platform_user_id 为空串也算未回填
    # （此前 `not account.platform_user_id` 对空串为 True，但 probe 未拿到 uid 时
    #   就永远不回填 → 配置中心「账号 id 没有自动识别」）。
    # probe 拿不到 uid 时（SPA 未加载），走 opencli eval 兜底一次。
    uid = result.get("uid")
    if (not uid) and result["logged_in"] and account.cdp_port is not None:
        try:
            from app.services.opencli_adapter import OpenCLIAdapter
            adapter = OpenCLIAdapter(
                get_settings(),
                session=account.session_name,
                cdp_endpoint=f"http://127.0.0.1:{account.cdp_port}",
            )
            uid = adapter.fetch_my_user_id()
        except Exception as exc:  # noqa: BLE001 - uid 兜底失败不影响探测
            logger.info("profile-probe uid 兜底失败: %s", exc)
    if result["logged_in"]:
        if account.login_status != "logged_in":
            account.login_status = "logged_in"
        if uid and not (account.platform_user_id or "").strip():
            account.platform_user_id = str(uid)
        db.commit()
    return {"code": 200, "message": "success", "data": result}


@router.post("/{account_id}/profile-probe/cleanup")
def profile_probe_cleanup(account_id: int, _: Admin, db: DB) -> dict:
    """清理该账号 Chrome 实例里的 about:blank 垃圾页（只关空白页，不碰小红书页）。

    2026-11-10：探测遗留的空白页会堆积（实测单实例 8 个 tab 里 6 个是空白），
    既干扰 check_login 的 eval 命中，也让用户看到一堆无用窗口。
    """
    from app.services.profile_probe import close_blank_tabs

    account = db.get(XhsAccount, account_id)
    if account is None:
        raise HTTPException(404, "账号不存在")
    cdp_endpoint = (
        f"http://127.0.0.1:{account.cdp_port}" if account.cdp_port is not None else None
    )
    return {"code": 200, "message": "success", "data": close_blank_tabs(cdp_endpoint)}


@router.get("/{account_id}/extension-status")
def extension_status(account_id: int, _: Admin, db: DB) -> dict:
    """检测账号 Chrome 实例运行状态与 opencli Browser Bridge 扩展加载状态。

    - chrome_running：ChromePool 中实例存活 或 CDP /json/version 可达
    - extension_installed：CDP /json/list 存在该扩展的 chrome-extension:// 条目
      （Chrome 未运行时为 False）

    关联 spec: docs/superpowers/specs/2026-09-02-extension-autodiscovery-bind-flow-design.md
    """
    from app.services import opencli_extension
    from app.services.chrome_pool import get_global_chrome_pool

    account = db.get(XhsAccount, account_id)
    if account is None:
        raise HTTPException(404, "账号不存在")

    chrome_running = False
    instance = None
    if account.cdp_port is not None:
        try:
            instance = get_global_chrome_pool().get(account.session_name)
        except Exception:  # noqa: BLE001 - pool 不可用时退回 CDP 探测
            instance = None
        chrome_running = bool(instance is not None and instance.alive()) or (
            instance is None and opencli_extension.cdp_version_ok(account.cdp_port)
        )
        extension_installed = (
            opencli_extension.cdp_has_extension(account.cdp_port)
            if chrome_running
            else False
        )
    else:
        extension_installed = False

    # opencli 插件连接检测 + 自动建档（画布块3.2/3.3）：
    # profile_alias = 显式绑定优先，回退 session_name；Chrome 未运行时 context
    # 不可能 connected，跳过探测。未绑定 profile 时顺带 ensure_profile_binding
    # （rename + 回填 DB，与 open-login 尾部一致）；失败仅日志不阻断。
    profile_alias = account_profile_alias(account)
    profile_connected = False
    if chrome_running:
        from app.services import profile_binding
        try:
            profiles = profile_binding.parse_profile_list(
                profile_binding.list_opencli_profiles(get_settings())
            )
            # 2026-11-10 修复「profile 没自动识别」：
            # 按 alias==session_name 无条件解析该账号应绑定的 profile，
            # 与 DB 现有值不一致则自动修正（容错：手动填错 / 改绑后未同步）。
            # 这覆盖了两种场景：
            #   - account.profile 为空 → 自动建档
            #   - account.profile 已填但填反/填错 → 自动纠偏
            #
            # 2026-11-10 二次修复（用户指出绑反了 dapsmxcw/u42bcdq6）：
            #   上面这条 alias 路径**不可信** —— opencli 的 alias 来自本地注册表
            #   ~/.opencli/browser-profiles.json，是历史/手工写入的映射，可能与
            #   实际运行的 Chrome 实例脱节（实测注册表里 dapsmxcw 顶着
            #   xhs-account-2 别名，但它实际连的是 xhs-account-1 的实例）。
            #   → 改成**优先读该 Chrome 实例里扩展登记的真实 contextId**
            #     （chrome.storage.local 的 opencli_context_id_v1），这是权威来源。
            resolved = None
            _alias_resolved_ctx = None
            live_ctx = read_live_context_id(_account_cdp_endpoint(account))
            if live_ctx:
                # 权威来源：实例实时登记的 contextId → 可**纠正**已有绑定
                resolved = live_ctx
            elif not account.profile:
                # 实时读不到（Chrome 未运行/扩展未加载）且未绑定 → 回退 alias 解析，
                # 但**只用于判断 connected**（别名 == session_name 的 context 就是它），
                # 不写回 DB（alias 注册表可能过期，写错代价 > 收益）。
                _alias_resolved_ctx = profile_binding.resolve_profile_by_session(
                    profiles, account.session_name
                )
                if _alias_resolved_ctx:
                    profile_connected = any(
                        p.context_id == _alias_resolved_ctx and p.connected for p in profiles
                    )
            if resolved and resolved != account.profile:
                logger.info(
                    "profile 自动识别/修正：%s → %s（session=%s，live=%s）",
                    account.profile, resolved, account.session_name, bool(live_ctx),
                )
                # 目标 profile 可能正被**另一个**账号占用（互换场景）→ 收集成对，
                # 统一走两阶段纠正（先清空所有相关行，再写回），规避 UNIQUE 约束。
                heal_pairs: list[tuple[XhsAccount, str]] = [(account, resolved)]
                holder = db.scalar(
                    select(XhsAccount).where(
                        XhsAccount.profile == resolved, XhsAccount.id != account.id
                    )
                )
                if holder is not None:
                    logger.info(
                        "profile %s 当前被账号 %s 占用（互换场景），一并纠正",
                        resolved, holder.name,
                    )
                    holder_live = read_live_context_id(_account_cdp_endpoint(holder))
                    if holder_live:
                        heal_pairs.append((holder, holder_live))
                    else:
                        # 占用者的真实身份未知 → 先解绑，等它自己被探测时再纠正
                        heal_pairs.append((holder, holder_live or None))
                _heal_profile_bindings(db, heal_pairs)
                profile_alias = account_profile_alias(account)
            elif not account.profile:
                # 回退到未命名候选（首次 open-login、profile 尚未 rename 的场景）。
                # ⚠️ ensure_profile_binding 返回的可能是「按 alias 命中的已有 context」
                #    ——那同样可能来自过期的 alias 注册表 → **不写 DB**，
                #    只有真正「未命名候选被 rename 成 session_name」的结果才可信。
                bound_ctx = profile_binding.ensure_profile_binding(
                    get_settings(), account, discover_timeout_s=0
                )
                if bound_ctx and bound_ctx != _alias_resolved_ctx:
                    account.profile = bound_ctx
                    db.commit()
                    profile_alias = account_profile_alias(account)
            profile_connected = any(
                p.context_id == profile_alias or p.alias == profile_alias
                for p in profiles
                if p.connected
            )
        except Exception as exc:  # noqa: BLE001 - 探测失败不抬高端点错误
            logger.warning("opencli 插件连接检测失败（%s）：%s", profile_alias, exc)

    return {
        "code": 200,
        "message": "success",
        "data": {
            "chrome_running": chrome_running,
            "extension_installed": extension_installed,
            "profile_alias": profile_alias,
            "profile_connected": profile_connected,
            "cdp_port": account.cdp_port,
            "session_name": account.session_name,
            **_dump(account),
        },
    }


@router.post("/{account_id}/logout")
def logout_account(account_id: int, _: Admin, db: DB) -> dict:
    """手动登出指定账号：清 cookie + 释放其 Chrome 实例，login_status='logged_out'。

    幂等友好：opencli/CDP 不可用时仍返回成功并标记状态（登出失败不阻断）。
    前端账号配置页也可由该端点在抓取前主动登出并换绑下一账号。
    """
    account = db.get(XhsAccount, account_id)
    if account is None:
        raise HTTPException(404, "账号不存在")
    settings = get_settings()
    cdp_endpoint = (
        f"http://127.0.0.1:{account.cdp_port}"
        if account.cdp_port is not None
        else None
    )
    adapter = OpenCLIAdapter(
        settings,
        session=account.session_name,
        profile_alias=account_profile_alias(account),
    )
    adapter.logout()
    try:
        get_global_chrome_pool().release(account.session_name)
    except Exception:  # noqa: BLE001 - 释放实例失败不影响登出状态
        pass
    account.login_status = "logged_out"
    db.commit()
    db.refresh(account)
    return {"code": 200, "message": "success", "data": _dump(account)}
