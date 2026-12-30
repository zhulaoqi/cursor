"""Cursor 登录态跳到 Grok 看板：先打开 cursor.com/dashboard，等 cookie 链完成。"""

from __future__ import annotations

import re
from urllib.parse import quote

_OPEN_GROK_DASHBOARD = "https://cursor.com/api/dashboard/open-grok-dashboard"
_HOP_WAIT_MS = 400
_HOP_MAX_ROUNDS = 40
_CURSOR_STABLE_ROUNDS = 3
_GROK_STABLE_ROUNDS = 3
_LOGIN_STABLE_ROUNDS = 3
_PAGE_TEXT_JS = "() => (document.body && (document.body.innerText || '')) || ''"


def open_grok_dashboard_url(to: str = "/dashboard/billing") -> str:
    target = to if str(to or "").startswith("/") else f"/{to}"
    return f"{_OPEN_GROK_DASHBOARD}?to={quote(target, safe='')}"


def classify_dashboard_hop(url: str) -> str:
    """判断跳转落点：grok / cursor / login / pending。"""
    current = (url or "").strip().lower()
    if not current:
        return "pending"
    if any(
        token in current
        for token in (
            "check-login",
            "cookie-chain",
            "open-grok-dashboard",
            "/set-cookie",
            "auth.grok.com",
            "auth.grokusercontent.com",
            "auth.cursor.com",
        )
    ):
        return "pending"
    if any(
        token in current
        for token in (
            "sign-in",
            "signin",
            "/login",
            "authenticator.cursor",
            "accounts.spacexsi.com",
        )
    ):
        return "login"
    if "grok.com/dashboard" in current:
        return "grok"
    if "cursor.com/dashboard" in current or "cursor.com/v2/" in current:
        return "cursor"
    return "pending"


def _page_url(page) -> str:
    try:
        return str(page.url or "")
    except Exception:
        return ""


async def _page_text(page) -> str:
    try:
        return str(await page.evaluate(_PAGE_TEXT_JS) or "")
    except Exception:
        return ""


def grok_dashboard_body_ready(text: str) -> bool:
    """Grok 看板 URL 到了还不够，正文出来且不是拦截页才算跳转完成。"""
    compact = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(compact) < 40:
        return False
    low = compact.lower()
    if "sorry, you have been blocked" in low or "attention required" in low:
        return False
    return True


async def follow_cursor_dashboard_hop(
    page,
    *,
    to: str = "/dashboard/billing",
    timeout_ms: int = 45000,
) -> str:
    """带着 Cursor 登录态打开看板，等待跳到 Grok 或停在 Cursor。"""
    # 新账号要从 cursor.com/dashboard 进入，才会走完 cookie-chain。
    # 直接打开 open-grok-dashboard 会落到 Grok 登录页。
    await page.goto(
        "https://cursor.com/dashboard",
        wait_until="domcontentloaded",
        timeout=timeout_ms,
    )
    if not _page_url(page):
        return "pending"

    cursor_stable = 0
    grok_stable = 0
    login_stable = 0
    rounds = max(_HOP_MAX_ROUNDS, timeout_ms // _HOP_WAIT_MS)
    last = "pending"
    for _ in range(rounds):
        last = classify_dashboard_hop(_page_url(page))
        if last == "grok":
            if grok_dashboard_body_ready(await _page_text(page)):
                grok_stable += 1
                if grok_stable >= _GROK_STABLE_ROUNDS:
                    return "grok"
            else:
                grok_stable = 0
            login_stable = 0
            cursor_stable = 0
        elif last == "login":
            login_stable += 1
            grok_stable = 0
            cursor_stable = 0
            if login_stable >= _LOGIN_STABLE_ROUNDS:
                return "login"
        elif last == "cursor":
            if grok_dashboard_body_ready(await _page_text(page)):
                cursor_stable += 1
                if cursor_stable >= _CURSOR_STABLE_ROUNDS:
                    return "cursor"
            else:
                cursor_stable = 0
            grok_stable = 0
            login_stable = 0
        else:
            cursor_stable = 0
            grok_stable = 0
            login_stable = 0
        await page.wait_for_timeout(_HOP_WAIT_MS)
    if last == "grok" and grok_dashboard_body_ready(await _page_text(page)):
        return "grok"
    return last if last != "grok" else "pending"
