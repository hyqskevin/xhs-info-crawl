#!/usr/bin/env python3
"""API-first 改造端到端验证脚本（阶段 0 + 通道冒烟）。

用法（在 backend 目录，uv run 环境下）：
    uv run python scripts/verify_api_channel.py --cdp http://127.0.0.1:9222 [--keyword 编程副业]

验证链路（对齐 2026-10-22 端到端红线）：
  1. CDP 导出 cookie（Storage.getCookies，含 HttpOnly a1/web_session）
  2. 凭据落盘 + 权限检查
  3. xhshow 签名 → 真实请求 selfinfo（登录态自检）
  4. 真实请求 search/notes（1 次搜索，消耗 1 次配额）→ 输出结构化结果与耗时
  5. （可选）--note <url>：真实请求 feed 详情
输出 PASS/FAIL 结论，任何一步失败即 FAIL 并打印原因。
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services import api_credentials
from app.services.xhs_api_client import SORT_TIME_DESC, XhsApiClient


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cdp", default="http://127.0.0.1:9222", help="账号 Chrome CDP 端点")
    ap.add_argument("--session", default="verify-api", help="凭据 session 名")
    ap.add_argument("--keyword", default="编程副业", help="搜索关键词（消耗 1 次搜索配额）")
    ap.add_argument("--note", default="", help="（可选）带 xsec_token 的笔记 URL，验证 feed 详情")
    args = ap.parse_args()

    results: list[tuple[str, bool, str]] = []

    def step(name: str, ok: bool, detail: str = "") -> None:
        results.append((name, ok, detail))
        print(f"{'PASS' if ok else 'FAIL'} | {name}" + (f" | {detail}" if detail else ""))

    # 1. CDP 导出 cookie
    print(f"[1/5] CDP 导出 cookie from {args.cdp}")
    try:
        cookies, ua = api_credentials.export_cookies_via_cdp(args.cdp)
        names = [c["name"] for c in cookies]
        has_a1 = "a1" in names
        has_session = any(n.startswith("web_session") for n in names)
        step("cdp_export", True, f"{len(cookies)} 条 cookie, a1={'有' if has_a1 else '无'}, web_session={'有' if has_session else '无'}")
    except Exception as exc:  # noqa: BLE001
        step("cdp_export", False, str(exc))
        return _summary(results)

    # 2. 凭据落盘
    settings = type("S", (), {"data_dir": Path("./data")})()
    api_credentials.save_credentials(settings, args.session, cookies, ua)
    path = api_credentials.credential_path(settings, args.session)
    import os
    import stat
    mode = stat.S_IMODE(os.stat(path).st_mode)
    step("credential_saved", path.exists() and mode == 0o600, f"{path} mode={oct(mode)}")

    # 3. 登录态自检（selfinfo）
    print("[3/5] xhshow 签名 + selfinfo 自检")
    client = XhsApiClient(cookies=cookies, user_agent=ua)
    t0 = time.time()
    try:
        ok = client.ping()
        step("selfinfo_ping", ok, f"{(time.time() - t0) * 1000:.0f}ms")
    except Exception as exc:  # noqa: BLE001
        step("selfinfo_ping", False, f"{(time.time() - t0) * 1000:.0f}ms {exc}")
        return _summary(results)

    # 4. 真实搜索（消耗 1 次配额）
    print(f"[4/5] search/notes keyword={args.keyword!r}")
    t0 = time.time()
    try:
        items = client.search_notes(keyword=args.keyword, sort=SORT_TIME_DESC, page_size=20)
        rows = [r for r in (XhsApiClient.search_item_to_adapter(i) for i in items) if r]
        with_token = sum(1 for r in rows if "xsec_token=" in r["url"])
        elapsed = (time.time() - t0) * 1000
        ok = len(rows) > 0 and with_token == len(rows)
        step("search_notes", ok, f"{len(rows)} 条 / 全带 token={with_token == len(rows)} / {elapsed:.0f}ms")
        for r in rows[:3]:
            print(f"      · {r['title'][:30]}  {r['published_text']}")
    except Exception as exc:  # noqa: BLE001
        step("search_notes", False, f"{(time.time() - t0) * 1000:.0f}ms {exc}")
        return _summary(results)

    # 5. （可选）feed 详情
    if args.note:
        from app.services.xhs_api_adapter import _parse_xsec_note_id

        parsed = _parse_xsec_note_id(args.note)
        if parsed is None:
            step("note_detail", False, "URL 无法解析 note_id/xsec_token")
        else:
            note_id, token, source = parsed
            print(f"[5/5] feed note_id={note_id[:12]}...")
            t0 = time.time()
            try:
                card = client.get_note_detail(note_id, token, source)
                detail = XhsApiClient.note_card_to_detail(card)
                step(
                    "note_detail",
                    bool(detail.get("content")),
                    f"content={len(detail.get('content', ''))}字 like={detail.get('like_count')} "
                    f"imgs={len(detail.get('image_list', []))} {(time.time() - t0) * 1000:.0f}ms",
                )
            except Exception as exc:  # noqa: BLE001
                step("note_detail", False, f"{(time.time() - t0) * 1000:.0f}ms {exc}")
    else:
        print("[5/5] 跳过 feed 详情（未传 --note）")

    return _summary(results)


def _summary(results: list[tuple[str, bool, str]]) -> int:
    failed = [r for r in results if not r[1]]
    print("\n" + "=" * 50)
    if failed:
        print(f"结论: FAIL（{len(failed)}/{len(results)} 步失败）")
        for name, _ok, detail in failed:
            print(f"  ✗ {name}: {detail}")
        return 1
    print(f"结论: PASS（{len(results)}/{len(results)} 步全部通过）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
