"""搜索阶段：搜索 + 博主发现。

- ``throttled_search`` 单次搜索的频率与周配额闸门；
- ``_collect_crawl_results`` 执行 SEARCHING 阶段，遍历城市/关键词/博主；
- ``_collect_cities_from_groups`` / ``_expand_blogger_groups`` 城市/博主组展开。
"""
from __future__ import annotations

from collections.abc import Callable

from sqlalchemy import select, update

from app.models.blogger_city import BloggerCity
from app.models.blogger_group import BloggerGroup, BloggerGroupMember
from app.models.config import Blogger, City
from app.models.keyword_group import KeywordGroupCity
from app.models.task import CrawlTask
from app.services.crawler import AuthenticationRequired, CrawlHalted
from app.services.crawl_scope import resolve_crawl_scope
from app.services.engagement import parse_count
from app.services.opencli_adapter import OpenCLIAdapter
from app.services.search_rate_limit import (
    SearchRateLimiter,
    increment_weekly_search,
    iso_week_key,
    weekly_search_count,
)

from app.tasks.crawl.runtime import (
    ExecutionStopped,
    ExecutionSuperseded,
    assert_execution_active,
    log,
    rate_limit_sleep,
)


def _collect_cities_from_groups(db, task_params: dict) -> list[str]:
    """不限城市（city 为空）时，从博主组/关键词组挂的城市合并出抓取城市列表。

    - 博主组 → 从 BloggerCity 取组内博主挂的城市（去重保留顺序）
    - 关键词组 → 从 KeywordGroupCity 取组挂的城市
    """
    city_codes: list[str] = []
    seen: set[str] = set()

    # 博主组：组内所有博主挂的城市
    blogger_group_ids = task_params.get("blogger_group_ids") or []
    if blogger_group_ids:
        stmt = (
            select(BloggerCity.city_code)
            .join(BloggerGroupMember, BloggerGroupMember.blogger_id == BloggerCity.blogger_id)
            .where(
                BloggerGroupMember.group_id.in_(blogger_group_ids),
                BloggerCity.enabled.is_(True),
            )
            .distinct()
        )
        for code in db.scalars(stmt).all():
            if code not in seen:
                seen.add(code)
                city_codes.append(code)

    # 关键词组：组挂的城市
    keyword_group_ids = task_params.get("keyword_group_ids") or []
    if keyword_group_ids:
        stmt = (
            select(KeywordGroupCity.city_code)
            .where(
                KeywordGroupCity.keyword_group_id.in_(keyword_group_ids),
                KeywordGroupCity.enabled.is_(True),
            )
            .distinct()
        )
        for code in db.scalars(stmt).all():
            if code not in seen:
                seen.add(code)
                city_codes.append(code)

    return city_codes


def _expand_blogger_groups(db, city_code: str | None, group_ids: list[int]) -> list[int]:
    """博主组展开。

    - city_code 给出：组内 enabled 博主 ∩ 该城市 blogger_cities.enabled 博主
    - city_code=None：组内 enabled 博主（不限城市）
    """
    if not group_ids:
        return []
    stmt = (
        select(Blogger.id)
        .join(BloggerGroupMember, BloggerGroupMember.blogger_id == Blogger.id)
        .join(BloggerGroup, BloggerGroup.id == BloggerGroupMember.group_id)
        .where(
            BloggerGroupMember.group_id.in_(group_ids),
            BloggerGroup.enabled.is_(True),
            Blogger.enabled.is_(True),
        )
    )
    if city_code:
        stmt = stmt.join(
            BloggerCity, BloggerCity.blogger_id == Blogger.id
        ).where(
            BloggerCity.city_code == city_code,
            BloggerCity.enabled.is_(True),
        )
    stmt = stmt.order_by(Blogger.id)
    return list(dict.fromkeys(db.scalars(stmt).all()))


def throttled_search(db, settings, task, adapter, query, recent, run_token=None, rate_limiter=None) -> list[dict] | None:
    """模块级 throttled_search：搜索的频率与周配额闸门；返回 None 表示本周超限。

    注：原位于 run_crawl 闭包内，提取为模块级以便测试 monkeypatch；行为完全等价。
    rate_limiter 必须由调用方复用同一个实例，否则 monkeypatch 不生效。

    2026-11-10：限流器接账号维度 —— 被风控的账号其搜索间隔被自适应退避放大。
    账号键取 adapter.session（与下载阶段的 account_key 同一命名空间）。
    """
    week_key = iso_week_key()
    if weekly_search_count(db, week_key) >= settings.weekly_search_limit:
        log(db, task.id, "WARNING", f"本周搜索量已达上限（{settings.weekly_search_limit}），跳过 {query!r} 及后续关键词搜索")
        return None
    if rate_limiter is None:
        rate_limiter = SearchRateLimiter(settings.search_interval_min, settings.search_interval_max)
    account_key = getattr(adapter, "session", None)
    delay = rate_limiter.next_delay(account=account_key)
    if delay and run_token is not None:
        rate_limit_sleep(delay, guard=lambda: assert_execution_active(db, task.id, run_token))
    found = adapter.search_recent(query, recent)
    increment_weekly_search(db, week_key)
    return found


def resume_search_results(task: CrawlTask) -> list[tuple[str, dict]] | None:
    """从 task.resume_state 恢复搜索阶段的发现结果。

    返回 None 表示**没有可用的断点**（无 resume_state / 版本不匹配 / 搜索未完成），
    调用方应重新执行搜索阶段。

    spec: 2026-09-12-crawl-resume-checkpoint §2.2
    """
    state = task.resume_state if isinstance(task.resume_state, dict) else None
    if not state or state.get("version") != 1 or not state.get("search_completed"):
        return None
    return [(r[0], r[1]) for r in (state.get("search_results") or [])]


def _resolve_min_likes(db, task_params: dict) -> int:
    """本次任务的点赞阈值（组阈值 ∪ 任务级阈值，取 max）。

    与 crawl_task.py 里 `resolve_crawl_scope(db, None, task.params)` 的口径一致
    （组阈值与城市无关，故此处传 city=None 即可）。
    """
    scope = resolve_crawl_scope(db, None, task_params)
    return scope.min_likes


def _passes_min_likes(item: dict, min_likes: int) -> bool:
    """搜索阶段点赞前置过滤。

    - min_likes == 0 → 不过滤
    - 拿不到点赞数（无 likes_raw / 解析失败）→ 放行（未知不误杀）
    - 有点赞数且低于阈值 → 不通过
    """
    if min_likes <= 0:
        return True
    likes = parse_count(item.get("likes_raw"))
    if likes is None:
        return True
    return likes >= min_likes


def _collect_crawl_results(
    db,
    settings,
    task: CrawlTask,
    adapter: OpenCLIAdapter,
    throttled_search: Callable[[str, str], list[dict] | None],
    run_token: str,
) -> tuple[list[tuple[str, dict]], int]:
    """执行搜索/博主发现阶段，返回 (results, discovery_failures)。

    - results: list of (city_code, item)；item 含 _matched_keywords 字段
    - discovery_failures: 博主层失败计数（连续失败熔断在调用方处理）
    - CrawlHalted 由博主层连续失败触发，由调用方捕获

    注：签名保持 6 个位置参数不变 —— 测试桩（_stub_collect_results）
    是固定签名，加参数会让所有桩调用崩溃。
    2026-11-19 的博主路径节流改由传输层全局节拍器承担（见下方注释）。
    """
    results: list[tuple[str, dict]] = []
    discovery_failures = 0
    consecutive_failures = 0
    # city/cities 优先级：city 优先；若 city 为 ''（不限城市）→ 视为未指定，按 keyword_group_ids/blogger_group_ids 各自挂的城市展开
    requested_cities: list[str] = []
    if task.params.get("city"):
        requested_cities = [task.params["city"]]
    elif task.params.get("cities"):
        requested_cities = task.params["cities"]
    else:
        # city='' 或未设置：从博主组挂的城市 / 关键词组挂的城市合并
        group_cities = _collect_cities_from_groups(db, task.params)
        if group_cities:
            requested_cities = group_cities
    city_query = select(City).where(City.enabled.is_(True))
    if requested_cities:
        city_query = city_query.where(City.code.in_(requested_cities))
    cities = list(db.scalars(city_query.order_by(City.id)).all())
    # 2026-11-10：搜索阶段点赞前置过滤。
    # opencli search / user 返回里已带 likes（DOM 文本），在这里就能判掉低赞笔记，
    # 省掉「详情 + 图片」两波请求 —— 这些请求正是账号被风控的主要来源。
    # 收藏数只有详情页才有，仍在下载后过滤。
    # 阈值与城市无关（组阈值按组 ID + 任务级阈值），提到城市循环外算一次。
    min_likes = _resolve_min_likes(db, task.params)
    if cities:
        for city in cities:
            scope = resolve_crawl_scope(db, city, task.params)
            override = "任务参数" if ("keywords" in task.params or "blogger_ids" in task.params) else "配置默认"
            log(db, task.id, "INFO", f"抓取范围生效：keywords={len(scope.keywords)} bloggers={len(scope.bloggers)} (override={override})")
            # 博主挂在 blogger_cities 多对多表，按当前 scope 里的 blogger.id 批量反查 enabled 城市。
            # 避免 N+1 查询；也不依赖 Blogger.cities 这个 relationship（模型没定义）。
            blogger_id_to_cities: dict[int, list[str]] = {}
            if scope.bloggers:
                from collections import defaultdict
                rows = db.execute(
                    select(BloggerCity.blogger_id, BloggerCity.city_code)
                    .where(
                        BloggerCity.blogger_id.in_([b.id for b in scope.bloggers]),
                        BloggerCity.enabled.is_(True),
                    )
                ).all()
                bucket: dict[int, list[str]] = defaultdict(list)
                for row in rows:
                    bucket[row.blogger_id].append(row.city_code)
                blogger_id_to_cities = dict(bucket)
            recent_filter = task.params.get("recent_filter") or city.recent_filter
            prefiltered = 0
            for keyword in scope.keywords:
                found = throttled_search(f"{city.name} {keyword}", recent_filter)
                if found is None:
                    break
                for item in found:
                    if not _passes_min_likes(item, min_likes):
                        prefiltered += 1
                        continue
                    tagged = dict(item)
                    tagged["_matched_keywords"] = [keyword]
                    results.append((city.code, tagged))
                assert_execution_active(db, task.id, run_token)
            if min_likes > 0 and prefiltered:
                log(
                    db, task.id, "INFO",
                    f"搜索阶段点赞过滤：跳过 {prefiltered} 篇（likes < {min_likes}），"
                    f"剩余 {len(results)} 篇进入下载阶段",
                )
            for blogger in scope.bloggers:
                username = (blogger.username or "").strip()
                if not username:
                    log(db, task.id, "WARNING", f"跳过博主：username 为空 id={blogger.id}")
                    continue
                # 2026-11-19：博主遍历路径的节流**不在这里做**。
                # 现场（11-17 任务 74）：5 秒内连发 18 个 user_posted，间隔 0~1 秒 →
                # 账号被降权，160 篇一篇没抓到。根因是限速覆盖不全 ——
                # 此前 throttled_search 的限速只覆盖关键词搜索分支，
                # 博主分支（每个 user_id 一次 user_posted）完全裸奔。
                #
                # 现在由**全局节拍器**在传输层统一设闸：
                #   XhsApiClient._request  → get_pacer().acquire()   （API 通道）
                #   OpenCLIAdapter.run     → get_pacer().wait_interruptible()（DOM 通道）
                # 博主请求必然经过其中之一，因此自动被节流。
                #
                # 刻意**不在此处再睡一次** —— 双重等待会让总时长翻倍，
                # 且会让「限速在哪生效」变得不可推理。一处机制即可覆盖所有路径。
                #
                try:
                    items = adapter.blogger_notes(username, blogger.profile_url or "")
                except (AuthenticationRequired, ExecutionStopped, ExecutionSuperseded, CrawlHalted):
                    # 2026-11-10：CrawlHalted（搜索阶段所有账号均被风控）必须直通，
                    # 不能被下面的通用 except 吞成「博主抓取失败」——那会让
                    # 任务继续空跑而不是停在 PAUSED 让人处理验证码。
                    raise
                except Exception as exc:
                    discovery_failures += 1
                    message = f"博主 {username!r} 抓取失败：{exc}"
                    # 2026-11-10：改用 UPDATE 直写，不依赖 ORM 对象是否还 attached。
                    # 背景：task 对象可能在执行过程中被 session.close() 脱管
                    # （_threadsafe_assert_active 用独立 Session，测试里 monkeypatch
                    # 成同一个 Session → close() 会 expunge 全部对象），
                    # 此时 `task.error_message = ...` 是静默失效的 no-op，
                    # 报错信息写不进 DB，任务状态变成 COMPLETED_WITH_ERRORS 但无原因。
                    db.execute(
                        update(CrawlTask)
                        .where(CrawlTask.id == task.id)
                        .values(error_message=message[:500])
                    )
                    db.commit()
                    log(db, task.id, "ERROR", message)
                    consecutive_failures += 1
                    if consecutive_failures >= settings.consecutive_note_failure_limit:
                        raise CrawlHalted(
                            f"已连续 {consecutive_failures} 次抓取失败（最近一次：博主 {username!r}）。"
                            f"CDP session / 浏览器标签页可能已过期，请在 Chrome 重新打开小红书后"
                            f"点击「检测登录并继续」，或「结束抓取」。最后一次错误：{exc}"
                        )
                    continue
                consecutive_failures = 0
                assert_execution_active(db, task.id, run_token)
                log(db, task.id, "INFO", f"博主 {username!r} 命中 {len(items)} 篇（带 xsec_token 的）")
                if blogger.max_notes_per_crawl and blogger.max_notes_per_crawl > 0 and len(items) > blogger.max_notes_per_crawl:
                    log(db, task.id, "INFO", f"博主 {username!r} 抓取上限 {blogger.max_notes_per_crawl}，截断至 {blogger.max_notes_per_crawl} 篇")
                    items = items[:blogger.max_notes_per_crawl]
                for item in items:
                    # 2026-11-10：博主笔记同样走点赞前置过滤
                    if not _passes_min_likes(item, min_likes):
                        prefiltered += 1
                        continue
                    tagged = dict(item)
                    tagged["_matched_blogger_id"] = blogger.id
                    tagged["_matched_blogger_username"] = blogger.username
                    # 多城市博主：博主可能挂 nb + hz 两个城市，但当前任务是 nb 调度；
                    # city.code 直接写 nb 会让 hz 笔记误归 nb。这里用任务城市标注，
                    # 把"博主挂的真实城市列表"一起带上，方便下游重新核对或纠正。
                    tagged["_matched_blogger_cities"] = sorted(
                        blogger_id_to_cities.get(blogger.id, [])
                    )
                    results.append((city.code, tagged))
                # 断点续跑检查点：每博主完成即记录（spec: 2026-09-12-crawl-resume-checkpoint §3.3）
                _checkpoint_search_progress(db, task, results,
                    blogger_entry={"blogger_id": blogger.id, "username": username, "status": "completed", "notes_found": len(items)})
    else:
        for city_code in requested_cities:
            quota_exceeded = False
            for keyword in task.params.get("keywords", []):
                found = throttled_search(f"{city_code} {keyword}", "一周内")
                if found is None:
                    quota_exceeded = True
                    break
                for item in found:
                    # 2026-11-10：不限城市路径同样走点赞前置过滤
                    if not _passes_min_likes(item, min_likes):
                        continue
                    tagged = dict(item)
                    tagged["_matched_keywords"] = [keyword]
                    results.append((city_code, tagged))
                _checkpoint_search_progress(db, task, results,
                    keyword_entry={"keyword": keyword, "city_code": city_code, "status": "completed"})
                assert_execution_active(db, task.id, run_token)
            if quota_exceeded:
                break
    # 搜索全部完成：序列化 results，restart 时跳过搜索阶段
    _checkpoint_search_progress(db, task, results,
        search_completed=True, current_phase="download")
    return results, discovery_failures


def _checkpoint_search_progress(db, task: CrawlTask, results: list, **patch) -> None:
    """更新 task.resume_state 搜索检查点。JSON 列原地修改不被追踪，整体重赋值。"""
    state = dict(task.resume_state) if isinstance(task.resume_state, dict) else {
        "version": 1,
        "search_completed": False,
        "bloggers": [],
        "keywords": [],
    }
    for key in ("bloggers", "keywords"):
        state[key] = list(state.get(key) or [])
    if "blogger_entry" in patch:
        state["bloggers"].append(patch.pop("blogger_entry"))
    if "keyword_entry" in patch:
        state["keywords"].append(patch.pop("keyword_entry"))
    state.update(patch)
    if "search_results" in patch or patch.get("search_completed"):
        state["search_results"] = [[city_code, dict(item)] for city_code, item in results]
    task.resume_state = state
    db.commit()
