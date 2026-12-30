"""导出 AccountSnapshot → JSON / CSV / XLSX / PDF(发票)。"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import re
import zipfile
from urllib.parse import urlsplit, urlunsplit
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from .config import SETTINGS
from .dashboard_hop import follow_cursor_dashboard_hop
from .logger import get
from .models import Account, AccountSnapshot
from .token_manager import TokenManager, get_default_manager

log = get("export")


def _log_prefix(account_label: str = "") -> str:
    return f"[{account_label}] " if account_label else ""


def _session_cookies(cookie_val: str) -> list[dict[str, object]]:
    """旧页在 cursor.com，新套餐账单在 grok.com，两边都带上同一会话。"""
    base = {
        "name": "WorkosCursorSessionToken",
        "value": cookie_val,
        "path": "/",
        "httpOnly": True,
        "secure": True,
    }
    return [
        {**base, "domain": "cursor.com"},
        {**base, "domain": "grok.com"},
    ]


def _parse_usage_csv(csv_text: str) -> tuple[list[str], list[list[str]]]:
    """解析使用明细 CSV，返回 (headers, rows)。
    headers：原始列名，原样保留。
    rows：每行的字段值列表。
    """
    reader = csv.reader(io.StringIO(csv_text.strip()))
    raw_rows = list(reader)
    if not raw_rows:
        return [], []
    headers = raw_rows[0]
    data_rows = raw_rows[1:]
    return headers, data_rows


# ═══════════════════════════════════════════════════════════════════
# 工具函数
# ═══════════════════════════════════════════════════════════════════

def _fmt_ts_ms(v: Any) -> str:
    """毫秒时间戳 → 'YYYY-MM-DD HH:MM:SS'；非法返回原值。"""
    if v in (None, "", 0):
        return ""
    try:
        ms = int(v)
        if ms > 10**12:  # 毫秒
            return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M:%S")
        if ms > 10**9:   # 秒
            return datetime.fromtimestamp(ms).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        pass
    return str(v)


def _cents_to_usd(v: Any) -> Any:
    try:
        return round(float(v) / 100.0, 4)
    except (TypeError, ValueError):
        return v


def _dig(d: dict, *path, default=None):
    cur: Any = d
    for k in path:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(k)
        if cur is None:
            return default
    return cur


def _safe_filename(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._@-]+", "_", s)


def export_json(snapshots: Iterable[AccountSnapshot], out_dir: Path) -> list[Path]:
    """每账号写一份 JSON 到 out_dir/{email}.json。"""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for snap in snapshots:
        p = out_dir / f"{_safe_filename(snap.email)}.json"
        p.write_text(
            json.dumps(asdict(snap), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        paths.append(p)
    log.info(f"JSON 已写入 {out_dir}（{len(paths)} 个账号）")
    return paths


def _plan_name(plan: dict) -> str:
    if not isinstance(plan, dict):
        return ""
    for key in ("name", "planName", "plan", "subscription"):
        v = plan.get(key)
        if isinstance(v, str):
            return v
        if isinstance(v, dict):
            for k2 in ("name", "planName"):
                if v.get(k2):
                    return str(v[k2])
    return ""


def _usage_summary(usage: dict) -> dict[str, Any]:
    """从 GetCurrentPeriodUsage 里提取常用字段（结构可能变，尽量多拿）。"""
    if not isinstance(usage, dict):
        return {}
    flat: dict[str, Any] = {}
    for k in ("periodStart", "periodEnd", "startDate", "endDate"):
        if k in usage:
            flat[k] = usage[k]
    for k, v in usage.items():
        if isinstance(v, (int, float, str, bool)):
            flat[k] = v
    return flat


def export_csv(snapshots: list[AccountSnapshot], out_path: Path) -> Path:
    """
    汇总每账号一行：email, plan, period, 各项配额 / 用量 / 错误摘要。
    列是动态的（按 usage / plan 里出现的标量字段并集），但固定几列在前。
    """
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    rows: list[dict[str, Any]] = []
    for snap in snapshots:
        row: dict[str, Any] = {
            "email": snap.email,
            "fetched_at": snap.fetched_at,
            "plan": _plan_name(snap.plan),
            "errors": ",".join(snap.errors.keys()) if snap.errors else "",
        }
        for k, v in _usage_summary(snap.usage).items():
            row[f"usage.{k}"] = v
        # usage_limit 顶层标量
        if isinstance(snap.usage_limit, dict):
            for k, v in snap.usage_limit.items():
                if isinstance(v, (int, float, str, bool)):
                    row[f"limit.{k}"] = v
        # stripe 订阅状态
        if isinstance(snap.stripe, dict):
            for k, v in snap.stripe.items():
                if isinstance(v, (int, float, str, bool)):
                    row[f"stripe.{k}"] = v
        row["invoice_count"] = len(snap.invoices) if snap.invoices else 0
        rows.append(row)

    all_keys: list[str] = []
    seen = set()
    preferred = ["email", "fetched_at", "plan", "invoice_count", "errors"]
    for k in preferred:
        if k not in seen:
            all_keys.append(k); seen.add(k)
    for row in rows:
        for k in row.keys():
            if k not in seen:
                all_keys.append(k); seen.add(k)

    with out_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=all_keys)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in all_keys})

    log.info(f"CSV 汇总已写入 {out_path}（{len(rows)} 行，{len(all_keys)} 列）")
    return out_path


# ═══════════════════════════════════════════════════════════════════
# XLSX 导出（多 sheet：概览 / 使用明细 / 发票）
# ═══════════════════════════════════════════════════════════════════

# 账号概览 sheet 固定列顺序
_OVERVIEW_COLUMNS: list[tuple[str, str]] = [
    ("email",                          "邮箱"),
    ("plan",                           "套餐"),
    ("fetched_at_str",                 "抓取时间"),
    ("stripe.membershipType",          "会员类型"),
    ("stripe.subscriptionStatus",      "订阅状态"),
    ("stripe.isYearlyPlan",            "是否年付"),
    ("stripe.trialEligible",           "试用资格"),
    ("stripe.lastPaymentFailed",       "上次付款失败"),
    ("stripe.pendingCancellationDate", "待取消日期"),
    ("stripe.paymentId",               "Stripe Customer"),
    ("usage.billingCycleStart_str",    "计费周期开始"),
    ("usage.billingCycleEnd_str",      "计费周期结束"),
    ("usage.totalSpend_usd",           "已用 (USD)"),
    ("usage.includedSpend_usd",        "套餐内已用 (USD)"),
    ("usage.remaining_usd",            "剩余 (USD)"),
    ("usage.limit_usd",                "套餐额度 (USD)"),
    ("usage.totalPercentUsed",         "总使用率 %"),
    ("usage.autoPercentUsed",          "Auto 使用率 %"),
    ("usage.apiPercentUsed",           "API 使用率 %"),
    ("usage_events_count",             "使用事件数"),
    ("invoice_count",                  "发票数"),
    ("errors",                         "错误字段"),
]

_EVENT_COLUMNS: list[tuple[str, str]] = [
    ("timestamp_str",      "时间"),
    ("model",              "模型"),
    ("kind",               "类型"),
    ("requestsCosts",      "请求数"),
    ("usageBasedCosts",    "按量计费"),
    ("isTokenBasedCall",   "Token计费"),
    ("isChargeable",       "计费"),
    ("isHeadless",         "Headless"),
    ("inputTokens",        "输入Tokens"),
    ("outputTokens",       "输出Tokens"),
    ("cacheWriteTokens",   "缓存写入Tokens"),
    ("cacheReadTokens",    "缓存读取Tokens"),
    ("totalCents_usd",     "总成本(USD)"),
    ("chargedCents_usd",   "扣费(USD)"),
    ("discountPercentOff", "折扣%"),
    ("cursorTokenFee",     "CursorTokenFee"),
    ("owningUser",         "所属用户"),
]

_INVOICE_COLUMNS: list[tuple[str, str]] = [
    ("email",       "邮箱"),
    ("number",      "账单号"),
    ("id",          "账单ID"),
    ("status",      "状态"),
    ("created_str", "账单日期"),
    ("period_str",  "账期"),
    ("total_usd",   "金额(USD)"),
    ("currency",    "币种"),
    ("pdf_file",    "PDF文件"),
    ("pdf_url",     "PDF链接"),
    ("hosted_url",  "在线查看"),
]


def _overview_row(snap: AccountSnapshot) -> dict[str, Any]:
    usage = snap.usage or {}
    pu = usage.get("planUsage") or {}
    stripe = snap.stripe or {}
    row = {
        "email": snap.email,
        "plan": _plan_name(snap.plan) or stripe.get("individualMembershipType") or "",
        "fetched_at_str": _fmt_ts_ms(snap.fetched_at * 1000) if snap.fetched_at else "",
        "stripe.membershipType":        stripe.get("membershipType", ""),
        "stripe.subscriptionStatus":    stripe.get("subscriptionStatus", ""),
        "stripe.isYearlyPlan":          stripe.get("isYearlyPlan", ""),
        "stripe.trialEligible":         stripe.get("trialEligible", ""),
        "stripe.lastPaymentFailed":     stripe.get("lastPaymentFailed", ""),
        "stripe.pendingCancellationDate": stripe.get("pendingCancellationDate", ""),
        "stripe.paymentId":             stripe.get("paymentId", ""),
        "usage.billingCycleStart_str":  _fmt_ts_ms(usage.get("billingCycleStart")),
        "usage.billingCycleEnd_str":    _fmt_ts_ms(usage.get("billingCycleEnd")),
        "usage.totalSpend_usd":         _cents_to_usd(pu.get("totalSpend")),
        "usage.includedSpend_usd":      _cents_to_usd(pu.get("includedSpend")),
        "usage.remaining_usd":          _cents_to_usd(pu.get("remaining")),
        "usage.limit_usd":              _cents_to_usd(pu.get("limit")),
        "usage.totalPercentUsed":       pu.get("totalPercentUsed"),
        "usage.autoPercentUsed":        pu.get("autoPercentUsed"),
        "usage.apiPercentUsed":         pu.get("apiPercentUsed"),
        "usage_events_count":           len(snap.usage_events or []),
        "invoice_count":                len(snap.invoices or []),
        "errors":                       ",".join(sorted(snap.errors.keys())) if snap.errors else "",
    }
    return row


def _event_rows(snap: AccountSnapshot) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for ev in snap.usage_events or []:
        if not isinstance(ev, dict):
            continue
        tu = ev.get("tokenUsage") or {}
        rows.append({
            "email":             snap.email,
            "timestamp_str":     _fmt_ts_ms(ev.get("timestamp")),
            "model":             ev.get("model", ""),
            "kind":              ev.get("kind", ""),
            "requestsCosts":     ev.get("requestsCosts"),
            "usageBasedCosts":   ev.get("usageBasedCosts"),
            "isTokenBasedCall":  ev.get("isTokenBasedCall"),
            "isChargeable":      ev.get("isChargeable"),
            "isHeadless":        ev.get("isHeadless"),
            "inputTokens":       tu.get("inputTokens"),
            "outputTokens":      tu.get("outputTokens"),
            "cacheWriteTokens":  tu.get("cacheWriteTokens"),
            "cacheReadTokens":   tu.get("cacheReadTokens"),
            "totalCents_usd":    _cents_to_usd(tu.get("totalCents")),
            "chargedCents_usd":  _cents_to_usd(ev.get("chargedCents")),
            "discountPercentOff": tu.get("discountPercentOff"),
            "cursorTokenFee":    ev.get("cursorTokenFee"),
            "owningUser":        ev.get("owningUser", ""),
        })
    return rows


def _invoice_rows(snap: AccountSnapshot, pdf_files: Optional[dict] = None) -> list[dict[str, Any]]:
    """pdf_files: {inv_number_or_id: filename} 记录实际下载的 PDF 文件名。"""
    rows: list[dict[str, Any]] = []
    for inv in snap.invoices or []:
        if not isinstance(inv, dict):
            continue
        total = inv.get("total") or inv.get("amount_due") or inv.get("amount_paid")
        created = inv.get("created") or inv.get("createdAt")
        created_ms = created * 1000 if isinstance(created, (int, float)) and created < 10**12 else created
        # 账期：优先用 period_start（账单周期开始），比 created 更能代表"哪个月的账单"
        period_start = inv.get("period_start") or inv.get("periodStart")
        period_end   = inv.get("period_end")   or inv.get("periodEnd")
        if period_start:
            ps_ms = period_start * 1000 if isinstance(period_start, (int, float)) and period_start < 10**12 else period_start
            pe_ms = period_end   * 1000 if isinstance(period_end,   (int, float)) and period_end   < 10**12 else period_end
            period_str = _fmt_ts_ms(ps_ms)[:10]  # 只取日期部分
            if pe_ms:
                period_str += f" ~ {_fmt_ts_ms(pe_ms)[:10]}"
        else:
            period_str = ""
        inv_id  = inv.get("id")     or inv.get("invoiceId")    or ""
        inv_num = inv.get("number") or inv.get("invoiceNumber") or ""
        pdf_key = inv_num or str(inv_id)
        pdf_file = (pdf_files or {}).get(pdf_key, "")
        rows.append({
            "email":       snap.email,
            "id":          inv_id,
            "number":      inv_num,
            "status":      inv.get("status", ""),
            "created_str": _fmt_ts_ms(created_ms),
            "period_str":  period_str,
            "total_usd":   _cents_to_usd(total) if isinstance(total, (int, float)) else total,
            "currency":    inv.get("currency", ""),
            "pdf_file":    pdf_file,
            "pdf_url":     inv.get("invoice_pdf") or inv.get("invoicePdf") or inv.get("pdf") or "",
            "hosted_url":  inv.get("hosted_invoice_url") or inv.get("hostedInvoiceUrl") or "",
        })
    return rows


def _apply_xlsx_style(wb_obj) -> dict:
    """返回通用样式对象字典。

    方向一优化（可读性）：
      - 字体 11pt，行高 24px，表头 30px
      - 数字列右对齐，日期列居中，文本左对齐
      - 表头：浅灰底 #EDEEF1，深色加粗，中粗下边框
      - 数据行：纯白底，仅底部细线分隔
      - 合计行：稍深灰底 #DDE0E6，加粗
    """
    import re as _re
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    thin   = Side(style="thin",   color="D5D8DC")
    medium = Side(style="medium", color="A0A7B4")
    none   = Side(style=None)

    return {
        # 表头
        "header_fill":    PatternFill("solid", fgColor="EDEEF1"),
        "header_font":    Font(bold=True, color="1A1A2E", size=11),
        "header_align":   Alignment(horizontal="center", vertical="center", wrap_text=False),
        "header_border":  Border(bottom=medium, left=none, right=none, top=none),
        # 数据行
        "row_fill":       PatternFill("solid", fgColor="FFFFFF"),
        "row_border":     Border(bottom=thin, left=none, right=none, top=none),
        "cell_font":      Font(size=11, color="2C2C3E"),
        "text_align":     Alignment(horizontal="left",   vertical="center"),
        "num_align":      Alignment(horizontal="right",  vertical="center"),
        "date_align":     Alignment(horizontal="center", vertical="center"),
        # 合计行
        "total_fill":     PatternFill("solid", fgColor="DDE0E6"),
        "total_font":     Font(bold=True, size=11, color="1A1A2E"),
        "total_border":   Border(top=thin, bottom=thin, left=none, right=none),
        # 辅助：日期模式（用于对齐判断）
        "_date_re":       _re.compile(r"^\d{4}-\d{2}"),
    }


def _cell_align(value: Any, styles: dict):
    """根据单元格值类型返回对齐方式。"""
    if isinstance(value, (int, float)):
        return styles["num_align"]
    if isinstance(value, str) and styles["_date_re"].match(value):
        return styles["date_align"]
    return styles["text_align"]


def _style_sheet(ws, n_cols: int, n_rows: int, styles: dict) -> None:
    """对 ws 应用简约商务样式（方向一）。"""
    # 表头行
    ws.row_dimensions[1].height = 30
    for col in range(1, n_cols + 1):
        c = ws.cell(row=1, column=col)
        c.fill      = styles["header_fill"]
        c.font      = styles["header_font"]
        c.alignment = styles["header_align"]
        c.border    = styles["header_border"]
    # 数据行：高度 + 字体 + 边框 + 值类型对齐
    for row in range(2, n_rows + 2):
        ws.row_dimensions[row].height = 24
        for col in range(1, n_cols + 1):
            c = ws.cell(row=row, column=col)
            c.fill      = styles["row_fill"]
            c.font      = styles["cell_font"]
            c.border    = styles["row_border"]
            c.alignment = _cell_align(c.value, styles)


def export_xlsx(
    snapshots: list[AccountSnapshot],
    out_path: Path,
    *,
    pdf_files_by_email: Optional[dict[str, dict[str, str]]] = None,
) -> Path:
    """导出多 Sheet Excel：账号概览 / 使用明细。商务配色版。"""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment
    from openpyxl.utils import get_column_letter

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    wb = Workbook()
    styles = _apply_xlsx_style(wb)

    def _write_sheet(ws, columns: list[tuple[str, str]], rows: list[dict[str, Any]]) -> None:
        keys   = [c[0] for c in columns]
        titles = [c[1] for c in columns]
        ws.append(titles)
        for r in rows:
            ws.append([r.get(k, "") for k in keys])
        ws.freeze_panes = "A2"
        if rows:
            ws.auto_filter.ref = f"A1:{get_column_letter(len(keys))}{len(rows)+1}"
        # 列宽自适应
        for col_idx, key in enumerate(keys, start=1):
            max_len = len(str(titles[col_idx - 1]))
            for r in rows:
                v = r.get(key, "")
                max_len = max(max_len, len(str(v)) if v is not None else 0)
            ws.column_dimensions[get_column_letter(col_idx)].width = max(14, min(max_len + 4, 56))
        _style_sheet(ws, len(keys), len(rows), styles)

    # Sheet 1: 账号概览
    ws1 = wb.active
    ws1.title = "账号概览"
    _write_sheet(ws1, _OVERVIEW_COLUMNS, [_overview_row(s) for s in snapshots])

    # Sheet 2: 使用明细
    ws2 = wb.create_sheet("使用明细")
    _ev_row_count = 0
    csv_texts = [s.usage_csv_text for s in snapshots if s.usage_csv_text]
    if csv_texts:
        all_headers: list[str] = []
        all_data: list[list[str]] = []
        for s in snapshots:
            if not s.usage_csv_text:
                continue
            hdrs, rows = _parse_usage_csv(s.usage_csv_text)
            if not all_headers:
                all_headers = hdrs
            all_data.extend(rows)

        ws2.append(all_headers)
        for row in all_data:
            ws2.append(row)
        ws2.freeze_panes = "A2"
        if all_data:
            ws2.auto_filter.ref = (
                f"A1:{get_column_letter(len(all_headers))}{len(all_data)+1}"
            )
        for col_idx, h in enumerate(all_headers, start=1):
            max_len = len(str(h))
            for row in all_data:
                if col_idx - 1 < len(row):
                    max_len = max(max_len, len(str(row[col_idx - 1])))
            ws2.column_dimensions[get_column_letter(col_idx)].width = max(14, min(max_len + 4, 56))
        _style_sheet(ws2, len(all_headers), len(all_data), styles)
        _ev_row_count = len(all_data)
        log.info(f"使用明细 sheet: CSV 格式，{_ev_row_count} 行，{len(all_headers)} 列")
    else:
        event_rows: list[dict[str, Any]] = []
        for s in snapshots:
            event_rows.extend(_event_rows(s))
        _write_sheet(ws2, _EVENT_COLUMNS, event_rows)
        _ev_row_count = len(event_rows)
        log.info(f"使用明细 sheet: API 格式，{_ev_row_count} 行")

    wb.save(out_path)
    log.info(f"XLSX 已写入 {out_path}（账号 {len(snapshots)} / 使用事件 {_ev_row_count}）")
    return out_path


def export_token_summary_xlsx(
    snapshots: list[AccountSnapshot],
    out_path: Path,
    start_date: str = "",
    end_date: str = "",
) -> Path:
    """汇总.xlsx：每个账号一行，各类 Token 合计。

    自动识别 CSV 中含 input/output/cache/token 的列并求和。
    """
    from openpyxl import Workbook
    from openpyxl.styles import Alignment
    from openpyxl.utils import get_column_letter

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # ── 识别 Token 相关列 ──────────────────────────────────────────
    _TOKEN_KW = ("input", "output", "cache", "token")

    def _is_token_col(name: str) -> bool:
        n = name.lower()
        return any(kw in n for kw in _TOKEN_KW)

    def _safe_int(v: str) -> int:
        try:
            return int(str(v).replace(",", "").strip())
        except Exception:
            return 0

    # ── 收集所有账号的 Token 数据 ──────────────────────────────────
    # 先从第一个有 CSV 的 snapshot 取列头
    token_col_names: list[str] = []
    for s in snapshots:
        if s.usage_csv_text:
            hdrs, _ = _parse_usage_csv(s.usage_csv_text)
            token_col_names = [h for h in hdrs if _is_token_col(h)]
            break

    rows_data: list[dict] = []
    for s in snapshots:
        rec: dict[str, Any] = {"账号": s.email, "统计开始": start_date, "统计截止": end_date}
        col_totals: dict[str, int] = {c: 0 for c in token_col_names}

        if s.usage_csv_text:
            hdrs, rows = _parse_usage_csv(s.usage_csv_text)
            col_idx_map = {h: i for i, h in enumerate(hdrs) if _is_token_col(h)}
            for row in rows:
                for col_name, idx in col_idx_map.items():
                    v = _safe_int(row[idx]) if idx < len(row) else 0
                    col_totals[col_name] = col_totals.get(col_name, 0) + v
            rec["记录条数"] = max(0, len(rows))
        else:
            rec["记录条数"] = len(s.usage_events)

        # 构建列名：总 {原列名} 用量
        for col_name in token_col_names:
            rec[f"总{col_name}用量"] = col_totals.get(col_name, 0)
        rows_data.append(rec)

    # ── 合计行 ──────────────────────────────────────────────────────
    if rows_data:
        total_row: dict[str, Any] = {"账号": "合计", "统计开始": "", "统计截止": ""}
        total_row["记录条数"] = sum(r.get("记录条数", 0) for r in rows_data)
        for col_name in token_col_names:
            k = f"总{col_name}用量"
            total_row[k] = sum(r.get(k, 0) for r in rows_data)
        rows_data.append(total_row)

    # ── 写 Excel ────────────────────────────────────────────────────
    wb = Workbook()
    styles = _apply_xlsx_style(wb)
    ws = wb.active
    ws.title = "Token汇总"

    if not rows_data:
        ws.append(["暂无数据"])
        wb.save(out_path)
        return out_path

    # 列顺序：固定前缀 + 各 token 列（Total Tokens 已含合计，不再追加冗余列）
    fixed_cols = ["账号", "统计开始", "统计截止", "记录条数"]
    token_display_cols = [f"总{c}用量" for c in token_col_names]
    all_cols = fixed_cols + token_display_cols

    ws.append(all_cols)
    n_data = len(rows_data) - 1  # 最后一行是合计，单独处理
    for i, r in enumerate(rows_data[:-1]):
        ws.append([r.get(c, "") for c in all_cols])

    # 合计行
    total = rows_data[-1]
    ws.append([total.get(c, "") for c in all_cols])

    ws.freeze_panes = "A2"
    # 列宽
    for col_idx, col_name in enumerate(all_cols, start=1):
        max_len = len(col_name)
        for r in rows_data:
            max_len = max(max_len, len(str(r.get(col_name, ""))))
        ws.column_dimensions[get_column_letter(col_idx)].width = max(14, min(max_len + 4, 56))

    # 应用样式
    _style_sheet(ws, len(all_cols), n_data, styles)

    # 合计行：浅灰底 + 加粗 + 上下边框 + 数字右对齐
    total_row_idx = n_data + 2
    ws.row_dimensions[total_row_idx].height = 26
    for col_idx, col_name in enumerate(all_cols, start=1):
        c = ws.cell(row=total_row_idx, column=col_idx)
        c.fill      = styles["total_fill"]
        c.font      = styles["total_font"]
        c.border    = styles["total_border"]
        c.alignment = _cell_align(c.value, styles)

    # "总Total Tokens用量" 列加粗，突出关键指标
    total_tokens_col = "总Total Tokens用量"
    if total_tokens_col in all_cols:
        token_col_idx = all_cols.index(total_tokens_col) + 1
        from openpyxl.styles import Font as _Font
        bold_token_font = _Font(bold=True, size=11, color="1A1A2E")
        for row in range(2, n_data + 2):
            c = ws.cell(row=row, column=token_col_idx)
            c.font = bold_token_font

    wb.save(out_path)
    log.info(f"汇总.xlsx 已写入 {out_path}（{len(rows_data)-1} 个账号）")
    return out_path


def _invoice_month_tag(month_value: str) -> str:
    """前端 month 传值（如 2026-04）规范化为 YYYY.MM。"""
    s = (month_value or "").strip()
    if not s:
        return ""
    m = re.search(r"(\d{4})\D+(\d{1,2})", s)
    if not m:
        return ""
    y = m.group(1)
    mo = int(m.group(2))
    return f"{y}.{mo:02d}"


def _billing_month_key(value: str) -> str:
    """把前端 month 或账单页 Date 文本规范化为 YYYY-MM。"""
    s = (value or "").strip()
    if not s:
        return ""

    m = re.search(r"(\d{4})\D+(\d{1,2})", s)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}"

    month_names = {
        "jan": 1, "january": 1,
        "feb": 2, "february": 2,
        "mar": 3, "march": 3,
        "apr": 4, "april": 4,
        "may": 5,
        "jun": 6, "june": 6,
        "jul": 7, "july": 7,
        "aug": 8, "august": 8,
        "sep": 9, "sept": 9, "september": 9,
        "oct": 10, "october": 10,
        "nov": 11, "november": 11,
        "dec": 12, "december": 12,
    }
    m = re.search(r"\b([A-Za-z]+)\b\s+\d{1,2},\s*(\d{4})", s)
    if m:
        month = month_names.get(m.group(1).lower())
        if month:
            return f"{m.group(2)}-{month:02d}"

    return ""


def _billing_month_select_payload(value: str) -> dict:
    """生成账单页月份下拉可匹配的目标值和标签。"""
    key = _billing_month_key(value)
    if not key:
        return {}
    year_s, month_s = key.split("-", 1)
    year = int(year_s)
    month = int(month_s)
    short_names = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    full_names = [
        "January", "February", "March", "April", "May", "June",
        "July", "August", "September", "October", "November", "December",
    ]
    labels = [
        f"{year}年{month}月",
        f"{year}年{month:02d}月",
        key,
        f"{short_names[month - 1]} {year}",
        f"{full_names[month - 1]} {year}",
    ]
    return {"value": key, "year": year, "month": month, "labels": labels}


def _billing_month_keys_from_text(value: str) -> set[str]:
    """从下拉选项文本中提取所有 YYYY-MM 月份。"""
    text = value or ""
    keys: set[str] = set()
    for m in re.finditer(r"(\d{4})\s*年\s*(\d{1,2})\s*月", text):
        keys.add(f"{m.group(1)}-{int(m.group(2)):02d}")
    for m in re.finditer(r"(\d{4})[-/.](\d{1,2})", text):
        keys.add(f"{m.group(1)}-{int(m.group(2)):02d}")
    return keys


def _billing_month_absent_but_later_options_present(
    option_texts: list[str],
    target_month: str,
) -> bool:
    """缺失目标月不能作为确认 0 的证据，保留函数名兼容旧测试。"""
    return False


def _normalize_status_text(s: str) -> str:
    """标准化状态文本，用于命名。"""
    v = (s or "").strip().lower()
    if not v:
        return ""
    # 中文状态映射到统一英文，避免文件名不可读
    if "退款" in v or "refund" in v:
        return "refunded"
    if "支付" in v and ("未" in v or "待" in v):
        return "open"
    if "支付" in v:
        return "paid"
    if "草稿" in v:
        return "draft"
    if "作废" in v:
        return "void"
    if "无法收款" in v:
        return "uncollectible"
    # 英文常见状态
    if any(k in v for k in ("unpaid", "not paid", "past due", "payment due")):
        return "open"
    for k in ("open", "refunded", "void", "uncollectible", "draft", "paid"):
        if k in v:
            return k
    return _safe_filename(v)


def _normalize_invoice_url(url: str) -> str:
    """标准化发票 URL，避免同一链接因大小写/尾斜杠差异匹配失败。"""
    s = (url or "").strip()
    if not s:
        return ""
    try:
        p = urlsplit(s)
        return urlunsplit((
            p.scheme.lower(),
            p.netloc.lower(),
            p.path.rstrip("/"),
            p.query,
            "",
        ))
    except Exception:
        return s


_PAID_BILLING_STATUSES = frozenset({"paid", "refunded"})
"""可下载的"已支付"账单状态集合。

Stripe 的 `refunded` 表示账单先被支付后又退款，账单 PDF 真实存在且属于
已收款记录的一部分；与 `open`/`unpaid`/`void`/`draft`/`uncollectible`
等真正未付款状态不同。下载时一并保留，文件名沿用各自原始状态以示区分。
"""


def _filter_paid_billing_items(
    items: list[tuple],
    *,
    invoice_month: str = "",
) -> list[tuple[str, str]]:
    """只保留已支付（含已退款）账单，避免下载 Stripe 未支付账单/付款页。"""
    paid_items: list[tuple[str, str]] = []
    seen_urls: set[str] = set()
    selected_month = _billing_month_key(invoice_month)
    for item in items:
        if len(item) < 2:
            continue
        url, status = item[0], item[1]
        row_date = item[2] if len(item) >= 3 else ""
        normalized_status = _normalize_status_text(status)
        if normalized_status not in _PAID_BILLING_STATUSES:
            continue
        if selected_month and _billing_month_key(str(row_date)) != selected_month:
            continue
        normalized_url = _normalize_invoice_url(url)
        if not normalized_url or normalized_url in seen_urls:
            continue
        seen_urls.add(normalized_url)
        paid_items.append((url.strip(), normalized_status))
    return paid_items


def _unique_pdf_path(out_dir: Path, base_name: str) -> Path:
    """在 out_dir 下为 base_name（如 `xx-2026.04-paid.pdf`）生成不冲突的路径：
    首个不变；后续追加 `-2`、`-3`…… 直到不存在为止。
    """
    p = out_dir / base_name
    if not p.exists():
        return p
    stem = p.stem
    suffix = p.suffix
    i = 2
    while True:
        cand = out_dir / f"{stem}-{i}{suffix}"
        if not cand.exists():
            return cand
        i += 1


def _is_receipt_download_text(text: str) -> bool:
    """Stripe 已支付页同时有账单和收据按钮，收据不是我们要的文件。"""
    value = (text or "").strip().lower()
    return any(word in value for word in ("收据", "receipt"))


def _stripe_invoice_download_selectors() -> list[str]:
    """Stripe 页面下载选择器：先点账单/发票，最后才用通用 PDF 兜底。"""
    invoice_texts = (
        "下载账单",
        "下载发票",
        "Download invoice",
        "Invoice",
        "Invoice PDF",
    )
    selectors: list[str] = []
    for text in invoice_texts:
        selectors.extend([
            f'button:has-text("{text}")',
            f'a:has-text("{text}")',
            f'[role="button"]:has-text("{text}")',
        ])
    selectors.extend([
        ':text("PDF")',
        'a[href*=".pdf"]',
        'a[href*="/pdf"]',
        '[data-testid*="pdf"]',
        'a[download]',
    ])
    return selectors


_STATUS_JS = """
() => {
  const out = [];
  const STATUS_KEYS = ['paid','open','refunded','void','uncollectible','draft',
    '已支付','待支付','未支付','退款','草稿','作废','无法收款'];
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
  const isVisible = el => !!(el && (el.offsetParent !== null || el.getClientRects().length > 0));
  const ownText = el => norm([...(el?.childNodes || [])]
    .filter(node => node.nodeType === Node.TEXT_NODE)
    .map(node => node.textContent || '')
    .join(' '));
  const findInvoicesCard = () => {
    const headings = [...document.querySelectorAll('p,h1,h2,h3,h4,div,span')]
      .filter(isVisible)
      .filter(el => /^(?:Invoices|发票|账单)$/i.test(ownText(el) || norm(el.textContent || '')));
    for (const heading of headings) {
      let node = heading;
      for (let i = 0; i < 8 && node; i += 1, node = node.parentElement) {
        if (node.querySelector?.('table')) return node;
      }
    }
    return null;
  };
  const card = findInvoicesCard();
  if (!card) return out;
  const rows = [...card.querySelectorAll('tbody tr')];
  rows.forEach((tr, rowIndex) => {
    const cells = [...tr.querySelectorAll('td')];
    if (!cells.length) return;
    const tds = cells.map(td => norm(td.innerText || td.textContent));
    const date = tds[0] || '';
    let status = '';
    for (const td of cells) {
      const t = norm(td.innerText || td.textContent);
      if (t && STATUS_KEYS.some(k => t.toLowerCase().includes(k.toLowerCase()))) {
        status = t;
        break;
      }
    }
    const view = [...tr.querySelectorAll('a,button')].find(el => /^view$/i.test(norm(el.innerText || el.textContent || '')));
    const stripe = tr.querySelector('a[href*="invoice.stripe.com"], a[href*="stripe.com"]');
    const href = stripe?.href || (view && view.href) || '';
    if (!date && !status) return;
    out.push({
      url: href && href.startsWith('http') ? href : '',
      status,
      date,
      rowIndex,
    });
  });
  return out;
}
"""

_BILLING_LIST_JS = """
() => {
  const out = [];
  const STATUS_KEYS = ['paid','open','refunded','void','uncollectible','draft',
    '已支付','待支付','未支付','退款','草稿','作废','无法收款'];
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
  const isVisible = el => !!(el && (el.offsetParent !== null || el.getClientRects().length > 0));
  const ownText = el => norm([...(el?.childNodes || [])]
    .filter(node => node.nodeType === Node.TEXT_NODE)
    .map(node => node.textContent || '')
    .join(' '));
  const findInvoicesCard = () => {
    const headings = [...document.querySelectorAll('p,h1,h2,h3,h4,div,span')]
      .filter(isVisible)
      .filter(el => /^(?:Invoices|发票|账单)$/i.test(ownText(el) || norm(el.textContent || '')));
    for (const heading of headings) {
      let node = heading;
      for (let i = 0; i < 8 && node; i += 1, node = node.parentElement) {
        if (node.querySelector?.('table')) return node;
      }
    }
    return null;
  };
  const amountColRe = /^(?:\\$\\s*)?\\d{1,3}(?:,\\d{3})*(?:\\.\\d+)?(?:\\s*USD)?$|^\\d+(?:\\.\\d+)?\\s*USD$/i;
  const moneyRe = /\\$\\s*\\d|\\d+(?:\\.\\d+)?\\s*USD/i;
  const statusLike = t => {
    const lower = (t || '').toLowerCase();
    return STATUS_KEYS.some(k => lower.includes(k.toLowerCase())) || /\\brefund\\b/i.test(t || '');
  };
  let card = findInvoicesCard();
  if (!card) {
    card = [...document.querySelectorAll('table')].find(table => {
      const head = norm(table.innerText || '').slice(0, 400);
      return /date/i.test(head) && /amount/i.test(head) && (/view/i.test(head) || /reference/i.test(head) || /type/i.test(head));
    }) || null;
  }
  if (!card) return out;
  const rows = [...card.querySelectorAll('tbody tr')];
  rows.forEach((tr, rowIndex) => {
    const tds = [...tr.querySelectorAll('td')].map(td => norm(td.innerText || td.textContent));
    if (!tds.length) return;
    const date = tds[0] || '';
    const description = tds[1] || '';
    let status = tds.find(statusLike) || '';
    let amountText = tds.find(t => amountColRe.test(t) && !statusLike(t)) || '';
    if (!amountText) {
      for (const t of tds) {
        if (moneyRe.test(t) && t !== status && !/^refund\\b/i.test(t)) {
          amountText = t;
          break;
        }
      }
    }
    const stripe = tr.querySelector('a[href*="invoice.stripe.com"], a[href*="stripe.com"]');
    const view = [...tr.querySelectorAll('a,button')].find(el => /^view$/i.test(norm(el.innerText || el.textContent || '')));
    const href = stripe?.href || (view && view.href) || '';
    if (!date && !status && !amountText) return;
    out.push({
      url: href && href.startsWith('http') ? href : '',
      date,
      description,
      status,
      amountText,
      rowIndex,
    });
  });
  return out;
}
"""

_BILLING_MONTH_REFRESH_STATE_JS = """
(target) => {
  const state = {
    ready: false,
    selectedIndicator: false,
    triggerText: '',
    rowDates: [],
    targetRowDates: [],
    staleRowDates: [],
    sectionFound: false,
  };
  if (!target || !target.value || !Array.isArray(target.labels)) return state;
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
  const labels = target.labels.map(norm).filter(Boolean).map(s => s.toLowerCase());
  const matchesTarget = text => {
    const lower = norm(text).toLowerCase();
    return labels.some(label => lower === label || lower.includes(label));
  };
  const isVisible = el => !!(el && (el.offsetParent !== null || el.getClientRects().length > 0));
  const ownTextOf = el => norm([...(el?.childNodes || [])]
    .filter(node => node.nodeType === Node.TEXT_NODE)
    .map(node => node.textContent || '')
    .join(' '));
  const findInvoicesCard = () => {
    const headings = [...document.querySelectorAll('p,h1,h2,h3,h4,div,span')]
      .filter(isVisible)
      .filter(el => /^(?:Invoices|发票|账单)$/i.test(ownTextOf(el) || norm(el.textContent || '')));
    for (const heading of headings) {
      let node = heading;
      for (let i = 0; i < 8 && node; i += 1, node = node.parentElement) {
        if (node.querySelector?.('table')) return node;
      }
    }
    return null;
  };
  const card = findInvoicesCard();
  if (!card) return state;
  state.sectionFound = true;
  const monthKey = value => {
    const s = norm(value);
    const m = s.match(/(\\d{4})\\D+(\\d{1,2})/);
    if (!m) return '';
    return `${m[1]}-${String(Number(m[2])).padStart(2, '0')}`;
  };
  const triggerSelector = 'button[aria-haspopup],button[aria-expanded],[role="combobox"]';
  const triggers = [...card.querySelectorAll(triggerSelector)];
  const trigger = triggers.find(el => matchesTarget(el.innerText || el.textContent || el.getAttribute('aria-label') || el.getAttribute('title') || ''));
  if (trigger) {
    state.selectedIndicator = true;
    state.triggerText = norm(trigger.innerText || trigger.textContent || trigger.getAttribute('aria-label') || trigger.getAttribute('title') || '');
  }
  const allDates = [...card.querySelectorAll('button,[role="combobox"]')]
    .some(el => /^all dates$/i.test(norm(el.innerText || el.textContent || '')));
  if (allDates) {
    state.selectedIndicator = true;
    state.triggerText = state.triggerText || 'All dates';
  }
  const rows = [];
  for (const tr of card.querySelectorAll('tbody tr')) {
    const firstCell = tr.querySelector('td');
    const date = norm(firstCell?.innerText || firstCell?.textContent || '');
    if (!date || /^date\\b/i.test(date)) continue;
    rows.push(date);
  }
  state.rowDates = rows;
  state.targetRowDates = rows.filter(date => monthKey(date) === target.value);
  state.staleRowDates = rows.filter(date => monthKey(date) && monthKey(date) !== target.value);
  state.ready = (state.selectedIndicator || state.targetRowDates.length > 0) && state.staleRowDates.length === 0;
  state.settledEmpty = state.selectedIndicator && state.targetRowDates.length === 0;
  return state;
}
"""

_BILLING_PAGE_LOADING_JS = """
() => {
  const scope = document.querySelector('table') || document.body;
  if (!scope) return false;
  const busySel = '[aria-busy="true"], .animate-spin, [class*="skeleton" i], [class*="Skeleton"]';
  if (scope.querySelector(busySel)) return true;
  for (const el of scope.querySelectorAll('[role="progressbar"], [data-state="loading"]')) {
    if (el.offsetParent !== null || el.getClientRects().length > 0) return true;
  }
  return false;
}
"""

_BILLING_MONTH_CURRENT_JS = """
(target) => {
  if (!target || !Array.isArray(target.labels)) return false;
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
  const labels = target.labels.map(norm).filter(Boolean);
  const isVisible = el => !!(el && (el.offsetParent !== null || el.getClientRects().length > 0));
  const ownTextOf = el => (el ? [...el.childNodes || []]
    .filter(node => node.nodeType === Node.TEXT_NODE)
    .map(node => node.textContent || '')
    .join(' ') : '').replace(/\\s+/g, ' ').trim();
  const heading = [...document.querySelectorAll('h1,h2,h3,h4,div,span,p')]
    .filter(isVisible)
    .map(el => ({ el, text: ownTextOf(el) || (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim() }))
    .find(item => /^Invoices$/i.test(item.text) || /^发票$/.test(item.text) || /^账单$/.test(item.text));
  const invoiceTop = heading ? heading.el.getBoundingClientRect().top : null;
  if (invoiceTop == null) return false;
  const candidates = [...document.querySelectorAll('button[aria-expanded][aria-controls],button[aria-haspopup],[role="combobox"]')]
    .filter(el => el.getBoundingClientRect().top >= invoiceTop - 12);
  return candidates.some(el => {
    const text = norm(el.innerText || el.textContent || '');
    const aria = norm(`${el.getAttribute('aria-label') || ''} ${el.getAttribute('title') || ''}`);
    return labels.some(label => text === label || text.includes(label) || aria.includes(label));
  });
}
"""

_BILLING_MONTH_TRIGGER_TEXT_JS = """
() => {
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
  const monthPattern = /\\d{4}\\s*年\\s*\\d{1,2}\\s*月|\\d{4}[-/.]\\d{1,2}|\\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\\s+\\d{4}\\b/i;
  const isVisible = el => !!(el && (el.offsetParent !== null || el.getClientRects().length > 0));
  const ownTextOf = el => norm([...el.childNodes || []]
    .filter(node => node.nodeType === Node.TEXT_NODE)
    .map(node => node.textContent || '')
    .join(' '));
  const heading = [...document.querySelectorAll('h1,h2,h3,h4,div,span,p')]
    .filter(isVisible)
    .map(el => ({ el, text: ownTextOf(el) || norm(el.innerText || el.textContent || '') }))
    .find(item => /^Invoices$/i.test(item.text) || /^发票$/.test(item.text) || /^账单$/.test(item.text));
  const invoiceTop = heading ? heading.el.getBoundingClientRect().top : null;
  if (invoiceTop == null) return '';
  const candidates = [...document.querySelectorAll('button[aria-expanded][aria-controls],button[aria-haspopup],[role="combobox"]')]
    .filter(el => el.getBoundingClientRect().top >= invoiceTop - 12);
  const trigger = candidates.find(el => monthPattern.test(norm(el.innerText || el.textContent || '')));
  return trigger ? norm(trigger.innerText || trigger.textContent || '') : '';
}
"""

_BILLING_MONTH_TRIGGER_SELECTOR = 'button[aria-expanded][aria-controls],button[aria-haspopup],[role="combobox"]'
_BILLING_MONTH_OPTION_SELECTOR = '[role="option"],[role="menuitem"],[data-radix-collection-item],button'

_V2_BILLING_URL = "https://cursor.com/v2/billing?status=paid,unpaid,refunded"
_GROK_BILLING_URL = "https://grok.com/dashboard/billing"
_BILLING_URLS = [
    _GROK_BILLING_URL,                        # 新套餐 Usage & Billing，发票在这里
    _V2_BILLING_URL,                          # 旧套餐 Usage & Billing → Billing 标签
    "https://cursor.com/v2/usage",            # 用量页，再点 Billing 标签
    "https://cursor.com/dashboard/billing",   # 旧深链，登录后仍可能直达
]


class BillingFetchInconclusive(RuntimeError):
    """账单页状态未确认，不能把空结果当成真实无账单。"""


@dataclass
class BillingMonthSelectionResult:
    """Invoices 月份选择结果。"""

    status: str
    reason: str = ""
    options: list[str] = field(default_factory=list)

    @property
    def selected(self) -> bool:
        return self.status == "selected"

    @property
    def confirmed_empty(self) -> bool:
        return self.status == "confirmed_empty"

    @property
    def inconclusive(self) -> bool:
        return self.status == "inconclusive"

    @property
    def listed(self) -> bool:
        """All dates 发票表已展开，按 Date 列过滤，不再切换月份。"""
        return self.status == "listed"


_INVOICE_TRIGGER_EXACT_MONTH_RE = re.compile(
    r"^\s*\d{4}\s*年\s*\d{1,2}\s*月\s*$|"
    r"^\s*\d{4}[-/.]\d{1,2}\s*$|"
    r"^\s*(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\s+\d{4}\s*$",
    re.I,
)
_CYCLE_OR_NOISE_RE = re.compile(
    r"Cycle Starting|Adjust plan|Manage in Stripe|Cancel|Upgrade Now|Cursor navigation|User menu",
    re.I,
)

_BILLING_PAGE_READY_JS = """
() => {
  // 严格的账单页就绪判定（避免被导航栏 button/a 提前误判）：
  // 1) 已出现 Stripe 发票链接（当前筛选下有账单）
  // 2) 已出现精确月份 trigger（可进行月份切换）
  // 3) 已出现明确空态文案（无账单）
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
  const isVisible = el => !!(el && (el.offsetParent !== null || el.getClientRects().length > 0));
  const ownText = el => norm([...el.childNodes || []]
    .filter(node => node.nodeType === Node.TEXT_NODE)
    .map(node => node.textContent || '')
    .join(' '));
  const findInvoicesCard = () => {
    const headings = [...document.querySelectorAll('p,h1,h2,h3,h4,div,span')]
      .filter(isVisible)
      .filter(el => /^(?:Invoices|发票|账单)$/i.test(ownText(el) || norm(el.textContent || '')));
    for (const heading of headings) {
      let node = heading;
      for (let i = 0; i < 8 && node; i += 1, node = node.parentElement) {
        if (node.querySelector?.('table')) return node;
      }
    }
    return null;
  };
  const card = findInvoicesCard();
  if (!card) return false;
  if (card.querySelector('a[href*="invoice.stripe.com"], a[href*="stripe.com"]')) return true;
  const cardText = norm(card.innerText || card.textContent || '');
  if (/\\bview\\b/i.test(cardText) && /\\$\\s*\\d|\\d+(?:\\.\\d+)?\\s*USD/i.test(cardText)) return true;
  if (/^all dates$|\\ball dates\\b/i.test(cardText) && card.querySelector('table')) return true;
  const monthRe = /^\\s*\\d{4}\\s*年\\s*\\d{1,2}\\s*月\\s*$|^\\s*\\d{4}[-/.]\\d{1,2}\\s*$|^\\s*(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\\s+\\d{4}\\s*$/i;
  const triggerSelector = 'button[aria-expanded][aria-controls],button[aria-haspopup],[role="combobox"],button';
  for (const el of card.querySelectorAll(triggerSelector)) {
    const text = norm(el.innerText || el.textContent || '');
    if (text && monthRe.test(text)) return true;
  }
  const invoiceText = [...card.querySelectorAll('section,div,article')]
    .filter(isVisible)
    .map(el => norm(el.innerText || el.textContent || ''))
    .find(text => /Invoices|发票|账单/i.test(text)) || '';
  if (/no invoices|no past invoices|没有账单|没有发票|暂无账单|暂无发票/i.test(invoiceText)) {
    return true;
  }
  return false;
}
"""


_NAV_BILLING_HREF_RE = re.compile(r"/dashboard/billing|/v2/billing|tab=billing", re.I)
_NAV_BILLING_TEXT_RE = re.compile(
    r"^(billing(?:\s*&\s*invoices)?|usage\s*&\s*billing|账单|发票|账单与发票)$",
    re.I,
)
_NAV_OVERVIEW_TEXT_RE = re.compile(r"^(overview|总览|概览)$", re.I)
_NAV_SIBLING_TEXT_RE = re.compile(
    r"^(settings|integrations|spending|usage|members|设置|集成|用量|支出|成员)$",
    re.I,
)
_NAV_SIBLING_HREFS = (
    "/dashboard/settings",
    "/dashboard/integrations",
    "/dashboard/spending",
    "/dashboard/usage",
)

_DASHBOARD_NAV_ITEMS_JS = """
() => {
  // 侧栏真实结构：<nav><a title="Billing & Invoices" href="/dashboard/billing">
  //   <span class="truncate">Billing & Invoices</span></a>
  // 文字在内层 span，不能只读 a 的直接文本节点。
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
  const isVisible = el => !!(el && (el.offsetParent !== null || el.getClientRects().length > 0));
  const seen = new Set();
  const out = [];
  for (const el of document.querySelectorAll('nav a[href], a[href*="/dashboard/"], a[href*="/v2/"]')) {
    if (!isVisible(el)) continue;
    const href = (el.getAttribute('href') || '').trim();
    const title = norm(el.getAttribute('title') || '');
    const text = norm(el.innerText || el.textContent || '') || title;
    if (!/\\/dashboard(\\/|$)|\\/v2\\//i.test(href) && !title) continue;
    const key = `${href}|${title.toLowerCase()}|${text.toLowerCase()}`;
    if (seen.has(key)) continue;
    seen.add(key);
    out.push({ text, href, title });
  }
  return out;
}
"""

_BILLING_NAV_TARGET_JS = """
() => {
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
  const isVisible = el => !!(el && (el.offsetParent !== null || el.getClientRects().length > 0));
  const links = [...document.querySelectorAll(
    '[role="tab"], nav a[href="/v2/billing"], a[href="/v2/billing"], a[href="/dashboard/billing"], a[title="Billing & Invoices"]'
  )];
  const exact = /^(Billing|账单)$/i;
  const el = links.find(node => {
    if (!isVisible(node)) return false;
    const href = node.getAttribute('href') || '';
    const text = norm(node.innerText || node.textContent || '');
    const title = norm(node.getAttribute('title') || '');
    return href.includes('/v2/billing') || href.includes('/dashboard/billing')
      || exact.test(text) || exact.test(title) || title === 'Billing & Invoices';
  }) || null;
  if (!el) return null;
  el.scrollIntoView({ block: 'center', inline: 'nearest' });
  return el;
}
"""

_BILLING_MONTH_MENU_SELECTOR = (
    '.dropdown-items-container[role="menu"], '
    '[data-radix-menu-content][role="menu"], '
    '[data-radix-select-content][role="listbox"], '
    '[role="menu"], [role="listbox"]'
)


def _nav_billing_decision(items: list) -> str:
    """侧栏菜单：has_billing / no_billing / unknown。

    免费账号不再有 Billing 入口时，Overview 旁已有 Settings、Spending 等项，
    这时可以确认没有账单页。菜单还没画出来时返回 unknown，不能当成无账单。
    """
    parsed: list[tuple[str, str, str]] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        text = re.sub(r"\s+", " ", str(item.get("text") or "")).strip()
        title = re.sub(r"\s+", " ", str(item.get("title") or "")).strip()
        href = str(item.get("href") or "").strip()
        label = text or title
        if (not label and not href) or (len(label) > 40 and not _NAV_BILLING_HREF_RE.search(href)):
            continue
        parsed.append((label, href, title))
    if not parsed:
        return "unknown"

    def is_billing(text: str, href: str, title: str = "") -> bool:
        if _NAV_BILLING_HREF_RE.search(href):
            return True
        return bool(
            _NAV_BILLING_TEXT_RE.match(text) or _NAV_BILLING_TEXT_RE.match(title)
        )

    def is_overview(text: str, href: str, title: str = "") -> bool:
        if is_billing(text, href, title):
            return False
        if _NAV_OVERVIEW_TEXT_RE.match(text) or _NAV_OVERVIEW_TEXT_RE.match(title):
            return True
        path = href.split("?", 1)[0].rstrip("/")
        return path.endswith("/dashboard") or path.endswith("/dashboard/overview")

    def is_sibling(text: str, href: str, title: str = "") -> bool:
        if _NAV_SIBLING_TEXT_RE.match(text) or _NAV_SIBLING_TEXT_RE.match(title):
            return True
        href_l = href.lower()
        return any(token in href_l for token in _NAV_SIBLING_HREFS)

    if any(is_billing(text, href, title) for text, href, title in parsed):
        return "has_billing"
    ready = any(is_overview(text, href, title) for text, href, title in parsed) and any(
        is_sibling(text, href, title) for text, href, title in parsed
    )
    if ready:
        return "no_billing"
    return "unknown"


async def _read_nav_billing_decision(page, *, timeout_ms: int = 6000) -> tuple[str, list]:
    """等侧栏出现。连续两次确认没有 Billing 才停，避免菜单刚渲染时误判。"""
    elapsed = 0
    step = 400
    last_items: list = []
    seen_no_billing = False
    while elapsed <= timeout_ms:
        try:
            items = await page.evaluate(_DASHBOARD_NAV_ITEMS_JS)
        except Exception:
            items = []
        if not isinstance(items, list):
            items = []
        last_items = items
        decision = _nav_billing_decision(items)
        if decision == "has_billing":
            return decision, items
        if decision == "no_billing":
            if seen_no_billing:
                return decision, items
            seen_no_billing = True
            await page.wait_for_timeout(1000)
            elapsed += 1000
            continue
        seen_no_billing = False
        await page.wait_for_timeout(step)
        elapsed += step
    return _nav_billing_decision(last_items), last_items


_BILLING_TAB_SELECTORS = (
    'a[href="/v2/billing"]',
    'nav a[href="/v2/billing"]',
    '[role="tab"]',
    'nav a[href="/dashboard/billing"]',
    'a[href="/dashboard/billing"]',
    'a[title="Billing & Invoices"]',
    'a[href*="/dashboard/billing"]',
    'a[href*="tab=billing"]',
    '[role="tab"]:has-text("Billing")',
    'nav a:has-text("Billing")',
    'button:has-text("Billing")',
    'a:has-text("Billing")',
    '[role="tab"]:has-text("账单")',
    'a:has-text("账单")',
)


def _on_billing_url(url: str) -> bool:
    current = (url or "").lower()
    return (
        "grok.com/dashboard/billing" in current
        or "/v2/billing" in current
        or "/dashboard/billing" in current
        or "tab=billing" in current
    )


def _is_grok_billing_url(url: str) -> bool:
    return "grok.com/dashboard/billing" in (url or "").lower()


_EXACT_BILLING_TAB_RE = re.compile(r"^\s*(Billing|账单)\s*$", re.I)


async def _click_billing_tab(page, *, account_label: str = "") -> bool:
    """v2 的 /billing 默认停在 Overview，发票和账期在页内 Billing 标签。"""
    for sel in ('[role="tab"]', 'a[href="/v2/billing"]', 'a[href*="/v2/billing"]', 'button'):
        try:
            loc = page.locator(sel)
            count = await loc.count()
        except Exception:
            continue
        for i in range(count):
            item = loc.nth(i)
            try:
                if not await item.is_visible(timeout=400):
                    continue
                href = (await item.get_attribute("href") or "")
                text = re.sub(r"\s+", " ", await item.inner_text() or "").strip()
                if "/v2/billing" not in href and not _EXACT_BILLING_TAB_RE.match(text):
                    continue
                await item.scroll_into_view_if_needed(timeout=2000)
                await item.click(timeout=3000)
                await page.wait_for_timeout(800)
                log.info(f"{_log_prefix(account_label)}已打开 Billing 标签: {text or href}")
                return True
            except Exception:
                continue
    return False


async def _open_dashboard_billing_section(page, *, account_label: str = "") -> None:
    """主地址是 /dashboard 时，点开侧栏 Billing。点完仍停在 Overview 就直接进入账单页。

    新侧栏的 Billing 常常不是第一个 ``a``，隐藏的移动端副本会让 ``.first`` 判不可见，
    于是有菜单也不点击。
    """
    try:
        current = page.url or ""
    except Exception:
        current = ""
    if await _click_billing_tab(page, account_label=account_label):
        return
    if _on_billing_url(current) and "/v2/" not in current.lower():
        return

    opened = False
    try:
        handle = await page.evaluate_handle(_BILLING_NAV_TARGET_JS)
        target = handle.as_element() if handle else None
    except Exception:
        target = None
    if target is not None:
        try:
            await target.scroll_into_view_if_needed(timeout=2000)
            await target.click(timeout=3000)
            await page.wait_for_timeout(800)
            opened = True
            log.info(f"{_log_prefix(account_label)}已点击侧栏 Billing")
        except Exception as e:
            log.info(f"{_log_prefix(account_label)}点击侧栏 Billing 失败: {e}")

    if not opened:
        for sel in _BILLING_TAB_SELECTORS:
            try:
                loc = page.locator(sel)
                count = await loc.count()
                for i in range(count):
                    item = loc.nth(i)
                    if not await item.is_visible(timeout=500):
                        continue
                    await item.scroll_into_view_if_needed(timeout=2000)
                    await item.click(timeout=3000)
                    await page.wait_for_timeout(800)
                    opened = True
                    log.info(
                        f"{_log_prefix(account_label)}已打开 Dashboard Billing 分区: {sel}"
                    )
                    break
                if opened:
                    break
            except Exception:
                continue

    try:
        current = page.url or ""
    except Exception:
        current = ""
    if "/dashboard/billing" in current.lower() and "/v2/" not in current.lower():
        return
    if "/v2/billing" in current.lower():
        return
    log.info(
        f"{_log_prefix(account_label)}未进入发票页，直接打开 /v2/billing"
    )
    await page.goto(
        _V2_BILLING_URL,
        wait_until="domcontentloaded",
        timeout=20000,
    )
    await _click_billing_tab(page, account_label=account_label)


async def _billing_page_diag(page) -> str:
    """核心区域未就绪时带上实际地址和正文，避免只看到目标 URL。"""
    try:
        url = page.url or ""
    except Exception:
        url = ""
    try:
        title = await page.title()
    except Exception:
        title = ""
    try:
        snippet = await page.evaluate(
            "() => (document.body?.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 160)"
        )
    except Exception:
        snippet = ""
    if not isinstance(snippet, str):
        snippet = ""
    return f"actual={url} title={title!r} text={snippet!r}"


async def _wait_billing_page_ready(page, *, timeout_ms: int = 25000) -> bool:
    """等待账单区域真正渲染完成。

    与通用 ``button, a[href]`` 不同，此函数只在账单核心元素出现时返回 True，
    防止页面尚未 hydrate 就进入月份切换流程。
    """
    try:
        await page.wait_for_function(_BILLING_PAGE_READY_JS, timeout=timeout_ms)
        await page.wait_for_timeout(600)
        return True
    except Exception:
        return False


_INVOICES_MONTH_TRIGGER_HANDLE_JS = """
() => {
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
  const isVisible = el => !!(el && (el.offsetParent !== null || el.getClientRects().length > 0));
  const ownText = el => norm([...(el?.childNodes || [])]
    .filter(node => node.nodeType === Node.TEXT_NODE)
    .map(node => node.textContent || '')
    .join(' '));
  const monthRe = /^\\s*\\d{4}\\s*年\\s*\\d{1,2}\\s*月\\s*$|^\\s*\\d{4}[-/.]\\d{1,2}\\s*$/;
  const headings = [...document.querySelectorAll('p,h1,h2,h3,h4,div,span')]
    .filter(isVisible)
    .filter(el => /^(?:Invoices|发票|账单)$/i.test(ownText(el) || norm(el.textContent || '')));
  for (const heading of headings) {
    let node = heading;
    for (let i = 0; i < 8 && node; i += 1, node = node.parentElement) {
      if (!node.querySelector?.('table')) continue;
      const triggers = [...node.querySelectorAll('button[aria-haspopup],button[aria-expanded],[role="combobox"]')]
        .filter(isVisible)
        .filter(el => monthRe.test(norm(el.innerText || el.textContent || '')));
      if (triggers.length) return triggers[0];
    }
  }
  return null;
}
"""

_VISIBLE_BILLING_MONTH_MENU_OPTIONS_JS = """
() => {
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
  const isVisible = el => !!(el && (el.offsetParent !== null || el.getClientRects().length > 0));
  const monthOnly = text => /^\\d{4}\\s*年\\s*\\d{1,2}\\s*月$|^\\d{4}[-/.]\\d{1,2}$/.test(norm(text));
  const menus = [...document.querySelectorAll('.dropdown-items-container[role="menu"],[role="menu"],[role="listbox"],[data-radix-menu-content],[data-radix-select-content]')]
    .filter(isVisible)
    .map(menu => ({
      menu,
      options: [...menu.querySelectorAll('button[role="menuitem"][data-radix-collection-item],button[role="menuitem"],[role="menuitem"],[role="option"],[data-radix-collection-item]')]
        .filter(isVisible)
        .map(el => norm(el.innerText || el.textContent || ''))
        .filter(Boolean),
    }))
    .filter(item => item.options.length > 0 && item.options.every(monthOnly));
  const item = menus[menus.length - 1];
  return item ? item.options : [];
}
"""


async def _find_invoices_month_trigger(page):
    try:
        handle = await page.evaluate_handle(_INVOICES_MONTH_TRIGGER_HANDLE_JS)
        return handle.as_element() if handle else None
    except Exception:
        return None


async def _visible_billing_month_menu_options(page) -> list[str]:
    try:
        values = await page.evaluate(_VISIBLE_BILLING_MONTH_MENU_OPTIONS_JS)
        if isinstance(values, list):
            return [str(v) for v in values if str(v).strip()]
    except Exception:
        pass
    return []


async def _wait_visible_billing_month_menu_options(
    page,
    *,
    timeout_ms: int = 5000,
) -> list[str]:
    attempts = max(1, timeout_ms // 250)
    last_options: list[str] = []
    for _ in range(attempts):
        options = await _visible_billing_month_menu_options(page)
        if options:
            return options
        last_options = options
        await page.wait_for_timeout(250)
    return last_options


async def _click_visible_billing_month_option(
    page,
    labels: list[str],
    *,
    account_label: str = "",
) -> bool:
    option_selector = (
        '.dropdown-items-container[role="menu"] '
        'button[role="menuitem"][data-radix-collection-item], '
        '.dropdown-items-container[role="menu"] button[role="menuitem"], '
        '[role="menu"] [role="menuitem"], '
        '[role="listbox"] [role="option"]'
    )
    for label in labels:
        exact_re = re.compile(rf"^\s*{re.escape(label)}\s*$")
        try:
            options = page.locator(option_selector).filter(has_text=exact_re)
            count = await options.count()
            for i in range(count - 1, -1, -1):
                option = options.nth(i)
                box = await option.bounding_box(timeout=1000)
                if not box:
                    continue
                await option.click(timeout=3000)
                await page.wait_for_timeout(800)
                log.info(
                    f"{_log_prefix(account_label)}账单页过滤器已点击月份选项: "
                    f"{label!r}"
                )
                return True
        except Exception:
            continue
    return False


async def _select_billing_month_via_playwright(
    page,
    payload: dict,
    *,
    account_label: str = "",
) -> BillingMonthSelectionResult:
    """真实点击 Invoices 卡片月份下拉，返回 selected/confirmed_empty/inconclusive。"""
    labels = [str(v) for v in payload.get("labels", []) if v]
    if not labels:
        return BillingMonthSelectionResult("inconclusive", "invalid target")

    trigger = await _find_invoices_month_trigger(page)
    if trigger is None:
        if await _billing_dates_filter_is_all(page):
            log.info(
                f"{_log_prefix(account_label)}发票日期筛选为 All dates，"
                "按 Date 列过滤账期"
            )
            return BillingMonthSelectionResult("listed")
        log.info(f"{_log_prefix(account_label)}账单页未找到 Invoices 月份过滤器")
        return BillingMonthSelectionResult("inconclusive", "invoice trigger not found")

    try:
        current_text = (await trigger.inner_text(timeout=1500)).strip()
    except Exception:
        current_text = ""
    if current_text and any(label.lower() in current_text.lower() for label in labels):
        log.info(
            f"{_log_prefix(account_label)}账单页过滤器已是目标月份: "
            f"current={current_text!r}"
        )
        return BillingMonthSelectionResult("selected")

    try:
        await trigger.scroll_into_view_if_needed(timeout=2000)
        await trigger.click(timeout=3000)
        await page.wait_for_timeout(400)
        await page.wait_for_selector(
            _BILLING_MONTH_MENU_SELECTOR,
            state="visible",
            timeout=8000,
        )
    except Exception as e:
        return BillingMonthSelectionResult("inconclusive", f"open month menu failed: {e}")

    options = await _wait_visible_billing_month_menu_options(page)
    log.info(
        f"{_log_prefix(account_label)}账单页 Invoices 月份菜单: "
        f"trigger={current_text[:40]!r}, options={options[:12]}"
    )
    if not options:
        return BillingMonthSelectionResult("inconclusive", "month menu empty")

    if _billing_month_absent_but_later_options_present(
        options,
        str(payload.get("value", "")),
    ):
        return BillingMonthSelectionResult(
            "confirmed_empty",
            "target month absent but later months present",
            options,
        )

    has_target_option = any(
        _billing_month_key(option) == str(payload.get("value", ""))
        or any(label.lower() == option.lower() for label in labels)
        for option in options
    )
    if not has_target_option:
        return BillingMonthSelectionResult(
            "inconclusive",
            "target month option not found",
            options,
        )

    if await _click_visible_billing_month_option(
        page,
        labels,
        account_label=account_label,
    ):
        return BillingMonthSelectionResult("selected", options=options)
    return BillingMonthSelectionResult(
        "inconclusive",
        "target month option visible but click failed",
        options,
    )


async def _billing_page_is_loading(page) -> bool:
    try:
        return bool(await page.evaluate(_BILLING_PAGE_LOADING_JS))
    except Exception:
        return False


async def _billing_month_refresh_state(page, payload: dict) -> dict:
    try:
        state = await page.evaluate(_BILLING_MONTH_REFRESH_STATE_JS, payload)
        if isinstance(state, dict):
            return state
    except Exception:
        pass
    return {}


async def _wait_for_billing_month_refresh(
    page,
    payload: dict,
    *,
    timeout_ms: int = 20000,
    account_label: str = "",
) -> bool:
    """点击月份后等待列表就绪：有目标月行，或确认该月无账单（非加载中）。"""
    attempts = max(1, timeout_ms // 500)
    last_state: dict = {}
    for _ in range(attempts):
        try:
            loading = await _billing_page_is_loading(page)
            state = await _billing_month_refresh_state(page, payload)
            if state:
                last_state = state
                if state.get("ready"):
                    row_dates = state.get("rowDates") or []
                    log.info(
                        f"{_log_prefix(account_label)}账单页月份刷新确认: "
                        f"trigger={str(state.get('triggerText', ''))[:40]!r}, "
                        f"rows={row_dates[:8]}"
                    )
                    return True
                if _billing_empty_from_refresh_state(state, payload, loading=loading):
                    log.info(
                        f"{_log_prefix(account_label)}账单页目标月无账单（筛选已生效）: "
                        f"target={payload.get('value')}, "
                        f"trigger={str(state.get('triggerText', ''))[:40]!r}, "
                        f"stale={(state.get('staleRowDates') or [])[:4]}"
                    )
                    return True
        except Exception:
            pass
        await page.wait_for_timeout(500)
    loading = await _billing_page_is_loading(page)
    if _billing_empty_from_refresh_state(last_state, payload, loading=loading):
        log.info(
            f"{_log_prefix(account_label)}账单页目标月无账单（等待结束）: "
            f"target={payload.get('value')}, "
            f"trigger={str(last_state.get('triggerText', ''))[:40]!r}"
        )
        return True
    log.warning(
        f"{_log_prefix(account_label)}账单页月份切换后列表未确认刷新: "
        f"target={payload.get('value')}, "
        f"trigger={str(last_state.get('triggerText', ''))[:40]!r}, "
        f"rows={(last_state.get('rowDates') or [])[:8]}, "
        f"stale={(last_state.get('staleRowDates') or [])[:8]}, "
        f"loading={loading}"
    )
    return False


async def _select_billing_month_in_ctx(
    page,
    invoice_month: str,
    *,
    account_label: str = "",
) -> BillingMonthSelectionResult:
    """先把账单页月份控件切到用户选择的月份，再解析列表。

    返回 selected/confirmed_empty/inconclusive 三态，避免未确认 DOM 被当成结果。
  """
    payload = _billing_month_select_payload(invoice_month)
    if not payload:
        return BillingMonthSelectionResult("inconclusive", "invalid month")
    try:
        result = await _select_billing_month_via_playwright(
            page,
            payload,
            account_label=account_label,
        )
        if result.confirmed_empty:
            log.info(
                f"{_log_prefix(account_label)}账单页确认 {payload['value']} "
                "不在 Invoices 下拉且无历史账单"
            )
            return result
        if result.listed:
            log.info(
                f"{_log_prefix(account_label)}发票列表为 All dates，"
                f"不切换月份，按 Date 列过滤 {payload['value']}"
            )
            return result
        if result.selected:
            refreshed = await _wait_for_billing_month_refresh(
                page,
                payload,
                account_label=account_label,
            )
            if refreshed:
                log.info(
                    f"{_log_prefix(account_label)}账单页月份已切换到 "
                    f"{payload['value']}"
                )
                return result
            else:
                log.warning(
                    f"{_log_prefix(account_label)}账单页月份 {payload['value']} "
                    "切换后列表未确认刷新，"
                    "不会读取当前 DOM"
                )
                return BillingMonthSelectionResult(
                    "inconclusive",
                    f"month refresh not confirmed: {payload['value']}",
                    result.options,
                )
        log.warning(
            f"{_log_prefix(account_label)}账单页未确认可切换到 "
            f"{payload['value']}: {result.reason}"
        )
        return result
    except Exception as e:
        log.warning(f"{_log_prefix(account_label)}账单页月份切换失败: {e}")
        return BillingMonthSelectionResult("inconclusive", str(e))


def _billing_empty_from_refresh_state(
    state: dict,
    payload: dict,
    *,
    loading: bool = False,
) -> bool:
    """目标账期无账单且页面已稳定（非加载中）。

    旧月残留行表示列表刷新尚未确认完成，不能直接判 0。
    """
    if loading or not payload or not isinstance(state, dict):
        return False
    target_rows = state.get("targetRowDates") or []
    stale = state.get("staleRowDates") or []
    rows = state.get("rowDates") or []
    selected = state.get("selectedIndicator")
    if not state.get("sectionFound"):
        return False
    if stale:
        return False
    if state.get("ready") and not target_rows and not stale:
        return True
    if selected and not target_rows:
        return True
    if selected and not rows:
        return True
    return False


async def _billing_page_auth_ok(page) -> bool:
    """Cookie 失效或未登录时不应把空列表当成「无账单」。"""
    try:
        url = (page.url or "").lower()
        if any(
            token in url
            for token in ("authenticator.cursor", "/login", "sign-in", "signin")
        ):
            return False
        page_text = await page.evaluate(
            "() => (document.body?.innerText || '').replace(/\\s+/g, ' ').slice(0, 5000)"
        )
        if isinstance(page_text, str) and re.search(
            r"sign\s*in|log\s*in|继续登录|请登录|登录以继续|session expired|会话已过期",
            page_text,
            re.I,
        ):
            return False
    except Exception:
        return True
    return True


async def _billing_list_confirmed_empty(page, payload: dict) -> bool:
    """空列表且页面/月份状态表明该账期确实无账单（可停止重试）。"""
    if not await _billing_page_auth_ok(page):
        return False
    if await _billing_page_is_loading(page):
        return False
    try:
        page_text = await page.evaluate(
            "() => (document.body?.innerText || '').replace(/\\s+/g, ' ')"
        )
        if isinstance(page_text, str) and re.search(
            r"no invoices|no past invoices|没有账单|没有发票|暂无账单|暂无发票",
            page_text,
            re.I,
        ):
            return True
    except Exception:
        pass
    if not payload:
        return False
    state = await _billing_month_refresh_state(page, payload)
    return _billing_empty_from_refresh_state(state, payload, loading=False)


def _filter_billing_items_by_month(items: list[dict], month_key: str) -> list[dict]:
    if not month_key:
        return items
    return [
        r for r in items
        if _billing_month_key(str(r.get("date", ""))) == month_key
    ]


async def _should_retry_billing_fetch(
    page,
    payload: dict,
    *,
    requested_month: str,
) -> bool:
    """仅页面/列表未就绪、未登录、仍在加载时重试；目标月无账单不重试。"""
    if not await _billing_page_auth_ok(page):
        return True
    if await _billing_page_is_loading(page):
        return True
    if not requested_month or not payload:
        return False
    state = await _billing_month_refresh_state(page, payload)
    if _billing_empty_from_refresh_state(state, payload, loading=False):
        return False
    if not state.get("selectedIndicator"):
        return True
    return False


async def _read_billing_list_items(page) -> tuple[list, list[dict]]:
    found_rows: list = await page.evaluate(_BILLING_LIST_JS)
    return found_rows, _billing_list_items_from_rows(found_rows)


_ALL_DATES_FILTER_JS = """
() => {
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
  const isVisible = el => !!(el && (el.offsetParent !== null || el.getClientRects().length > 0));
  return [...document.querySelectorAll('button, [role="combobox"], [role="button"], a, div, span')].some(el => {
    if (!isVisible(el)) return false;
    const text = norm(el.innerText || el.textContent || '');
    return text.length > 0 && text.length <= 40 && /^all dates$/i.test(text);
  });
}
"""


async def _billing_dates_filter_is_all(page) -> bool:
    try:
        return bool(await page.evaluate(_ALL_DATES_FILTER_JS))
    except Exception:
        return False


def _billing_list_items_from_rows(found_rows: list) -> list[dict]:
    items: list[dict] = []
    for r in found_rows or []:
        if not isinstance(r, dict):
            continue
        date = str(r.get("date", "") or "")
        status = str(r.get("status", "") or "")
        amount = str(r.get("amountText", "") or "")
        url = str(r.get("url", "") or "")
        if not date and not status and not amount:
            continue
        if url and not url.startswith("http"):
            url = ""
        items.append({
            "url": url,
            "date": date,
            "description": str(r.get("description", "") or ""),
            "status": status,
            "amountText": amount,
            "rowIndex": r.get("rowIndex"),
        })
    return items


async def _resolve_invoice_view_urls(page, items: list[dict]) -> list[dict]:
    """列表里的 View 点进去才是发票页。没有直链时点击该行 View，拿走弹出的地址。"""
    resolved: list[dict] = []
    for item in items:
        url = str(item.get("url") or "")
        if url.startswith("http"):
            resolved.append(item)
            continue
        row_index = item.get("rowIndex")
        if not isinstance(row_index, int):
            resolved.append(item)
            continue
        opened = await _open_invoice_view_url(page, row_index)
        if opened:
            copied = dict(item)
            copied["url"] = opened
            resolved.append(copied)
        else:
            resolved.append(item)
    return resolved


async def _save_downloaded_invoice(download, save_path: Path) -> bool:
    """保存发票下载。新页面给的是 zip，里面才是 PDF。"""
    tmp = save_path.with_suffix(save_path.suffix + ".download")
    save_path.parent.mkdir(parents=True, exist_ok=True)
    await download.save_as(str(tmp))
    try:
        data = tmp.read_bytes()
        if data[:4] == b"%PDF":
            save_path.write_bytes(data)
            return True
        if data[:2] == b"PK":
            with zipfile.ZipFile(tmp) as zf:
                pdf_names = [name for name in zf.namelist() if name.lower().endswith(".pdf")]
                if not pdf_names:
                    return False
                save_path.write_bytes(zf.read(pdf_names[0]))
            return save_path.exists() and save_path.read_bytes()[:4] == b"%PDF"
        return False
    finally:
        if tmp.exists():
            tmp.unlink()


async def _download_grok_invoice_pdf(page, row_index: int, save_path: Path) -> bool:
    """新账单页没有 View。点该行 Actions → Download invoice，保存 PDF。"""
    row = page.locator("table tbody tr").nth(row_index)
    actions = row.locator(
        'button[aria-label^="Actions for invoice"], button[data-slot="table-row-actions"]'
    )
    if await actions.count() == 0:
        return False
    try:
        await actions.first.click(force=True, timeout=3000)
        item = page.get_by_role("menuitem", name=re.compile(r"download invoice", re.I))
        if await item.count() == 0:
            item = page.get_by_text(re.compile(r"^\s*Download invoice\s*$", re.I))
        if await item.count() == 0:
            return False
        async with page.expect_download(timeout=20000) as download_info:
            await item.first.click(timeout=3000)
        return await _save_downloaded_invoice(await download_info.value, save_path)
    except Exception as exc:
        log.info(f"Grok 发票下载失败 row={row_index}: {exc}")
        return False


async def _open_invoice_view_url(page, row_index: int) -> str:
    row = page.locator("table tbody tr").nth(row_index)
    view = row.get_by_role("link", name=re.compile(r"^\s*View\s*$", re.I))
    if await view.count() == 0:
        view = row.get_by_role("button", name=re.compile(r"^\s*View\s*$", re.I))
    if await view.count() == 0:
        view = row.locator("a, button").filter(has_text=re.compile(r"^\s*View\s*$", re.I))
    if await view.count() == 0:
        return ""
    target = view.first
    try:
        async with page.context.expect_page(timeout=8000) as popup_info:
            await target.click(timeout=3000)
        popup = await popup_info.value
        try:
            await popup.wait_for_load_state("domcontentloaded", timeout=15000)
        except Exception:
            pass
        url = popup.url or ""
        await popup.close()
        return url if url.startswith("http") else ""
    except Exception:
        try:
            before = page.url
        except Exception:
            before = ""
        try:
            await target.click(timeout=3000)
            await page.wait_for_timeout(1200)
        except Exception:
            return ""
        try:
            current = page.url or ""
        except Exception:
            return ""
        if current.startswith("http") and current != before and "cursor.com/v2/billing" not in current:
            try:
                await page.go_back(wait_until="domcontentloaded", timeout=15000)
            except Exception:
                pass
            return current
        return ""


async def _fetch_billing_list_in_ctx(
    page,
    invoice_month: str = "",
    *,
    account_label: str = "",
) -> list[dict]:
    """抓取 Billing Invoices 五列表格，返回含 date/description/status/amountText/url 的 dict 列表。"""
    requested_month = _billing_month_key(invoice_month)
    payload = _billing_month_select_payload(invoice_month) if requested_month else {}
    # Cursor 账单页是 SPA，首轮 domcontentloaded 后 Invoices 卡片偶发未 hydrate。
    # 这里至少等两轮“未确认状态”，但仍然不会把未确认的空列表写成 0。
    retry_times = max(2, SETTINGS.billing_ledger_retry_times)
    retry_backoff = max(0, SETTINGS.billing_ledger_retry_backoff_sec)
    inconclusive_reasons: list[str] = []

    hop = "pending"
    try:
        hop = await follow_cursor_dashboard_hop(page, to="/dashboard/billing")
        log.info(f"{_log_prefix(account_label)}看板跳转结果: {hop} url={getattr(page, 'url', '')}")
    except Exception as e:
        inconclusive_reasons.append(f"看板跳转失败: {e}")
        log.warning(f"{_log_prefix(account_label)}看板跳转失败: {e}")

    billing_urls = list(_BILLING_URLS)
    if hop == "cursor":
        billing_urls = [url for url in billing_urls if not _is_grok_billing_url(url)]
    elif hop == "grok":
        billing_urls = [_GROK_BILLING_URL] + [
            url for url in billing_urls if not _is_grok_billing_url(url)
        ]

    for billing_url in billing_urls:
        for attempt in range(1, retry_times + 1):
            try:
                goto_err: Optional[BaseException] = None
                try:
                    await page.goto(
                        billing_url,
                        wait_until="domcontentloaded",
                        timeout=20000,
                    )
                except Exception as e:
                    goto_err = e
                decision, nav_items = await _read_nav_billing_decision(page)
                if decision == "no_billing":
                    labels = [
                        str(item.get("text") or "").strip()
                        for item in nav_items
                        if isinstance(item, dict) and str(item.get("text") or "").strip()
                    ]
                    log.info(
                        f"{_log_prefix(account_label)}侧栏无 Billing 菜单，"
                        f"视为无账单页，停止重试: {labels[:8]}"
                    )
                    return []
                await _open_dashboard_billing_section(
                    page, account_label=account_label
                )
                if decision == "has_billing":
                    try:
                        current_url = page.url or ""
                    except Exception:
                        current_url = ""
                    if not _on_billing_url(current_url):
                        log.info(
                            f"{_log_prefix(account_label)}侧栏有 Billing 但未进入账单页，"
                            "直接打开 /v2/billing"
                        )
                        await page.goto(
                            _V2_BILLING_URL,
                            wait_until="domcontentloaded",
                            timeout=20000,
                        )
                        await _click_billing_tab(page, account_label=account_label)
                ready = await _wait_billing_page_ready(page)
                if not ready:
                    if goto_err is not None:
                        raise goto_err
                    detail = await _billing_page_diag(page)
                    inconclusive_reasons.append(f"核心区域未就绪: {billing_url} ({detail})")
                    log.info(
                        f"{_log_prefix(account_label)}账单页核心区域未就绪 "
                        f"({attempt}/{retry_times}): {billing_url} {detail}"
                    )
                    if attempt < retry_times:
                        await asyncio.sleep(retry_backoff)
                    continue
                if goto_err is not None:
                    log.info(
                        f"{_log_prefix(account_label)}账单页 domcontentloaded 超时但 "
                        f"Invoices 区域已就绪，继续解析: {billing_url}"
                    )

                visible_items: list[dict] | None = None
                if requested_month:
                    selection = await _select_billing_month_in_ctx(
                        page,
                        invoice_month,
                        account_label=account_label,
                    )
                    if selection.confirmed_empty:
                        return []
                    if selection.inconclusive:
                        _, visible_items = await _read_billing_list_items(page)
                        if not visible_items:
                            inconclusive_reasons.append(
                                f"未确认可切换到目标月份: {billing_url} "
                                f"month={requested_month} reason={selection.reason}"
                            )
                            continue
                        log.info(
                            f"{_log_prefix(account_label)}月份控件未切到 "
                            f"{requested_month}，发票表已有 {len(visible_items)} 行，"
                            "按 Date 列过滤"
                        )

                if not await _billing_page_auth_ok(page):
                    inconclusive_reasons.append(f"未登录或会话失效: {billing_url}")
                    log.warning(
                        f"{_log_prefix(account_label)}账单页未登录或会话失效 "
                        f"({attempt}/{retry_times}): "
                        f"{billing_url}"
                    )
                    if attempt < retry_times:
                        await asyncio.sleep(retry_backoff)
                    continue

                if visible_items is not None:
                    found_rows, items = visible_items, visible_items
                else:
                    found_rows, items = await _read_billing_list_items(page)
                if visible_items is None and await _billing_page_is_loading(page):
                    inconclusive_reasons.append(f"列表仍在加载: {billing_url}")
                    log.info(
                        f"{_log_prefix(account_label)}账单列表仍在加载 "
                        f"({attempt}/{retry_times}): {billing_url}"
                    )
                    if attempt < retry_times:
                        await asyncio.sleep(retry_backoff)
                    continue

                if requested_month:
                    items = _filter_billing_items_by_month(items, requested_month)

                log.info(
                    f"{_log_prefix(account_label)}账单页 {billing_url} "
                    f"({attempt}/{retry_times}): "
                    f"DOM {len(found_rows or [])} 行, 账期匹配 {len(items)}"
                )
                if items:
                    for row in items[:8]:
                        log.info(
                            f"{_log_prefix(account_label)}  "
                            f"date={row['date']!r} status={row['status']!r} "
                            f"amount={row['amountText']!r} url={row['url'][:70]}"
                        )
                    return items

                if await _billing_list_confirmed_empty(page, payload):
                    log.info(
                        f"{_log_prefix(account_label)}账单页确认账期 "
                        f"{requested_month or '(全部)'} 无账单: {billing_url}"
                    )
                    return []

                if not await _should_retry_billing_fetch(
                    page, payload, requested_month=requested_month,
                ):
                    log.info(
                        f"{_log_prefix(account_label)}账单页账期 {requested_month} "
                        "无匹配账单（筛选已生效，不重试）: "
                        f"{billing_url}"
                    )
                    return []

                log.warning(
                    f"{_log_prefix(account_label)}账单页列表未就绪将重试 "
                    f"({attempt}/{retry_times}): "
                    f"{billing_url} month={requested_month or '-'}"
                )
                inconclusive_reasons.append(
                    f"列表未确认刷新: {billing_url} month={requested_month or '-'}"
                )
                if attempt < retry_times:
                    await asyncio.sleep(retry_backoff)
            except Exception as e:
                inconclusive_reasons.append(f"抓取异常: {billing_url}: {e}")
                log.warning(
                    f"{_log_prefix(account_label)}账单页抓取异常 "
                    f"({attempt}/{retry_times}) {billing_url}: {e}"
                )
                if attempt < retry_times:
                    await asyncio.sleep(retry_backoff)
    reason = "；".join(inconclusive_reasons[-4:]) or "账单页未确认"
    raise BillingFetchInconclusive(reason)


async def _fetch_billing_items_in_ctx(page, invoice_month: str = "") -> list[tuple[str, str, str]]:
    """在已有 page 对象上抓取账单页状态列表，返回 [(url, status, date), ...]。"""
    raw = await _fetch_billing_list_in_ctx(page, invoice_month=invoice_month)
    raw = await _resolve_invoice_view_urls(page, raw)
    items: list[tuple[str, str, str]] = [
        (
            r["url"],
            _normalize_status_text(str(r.get("status", ""))),
            str(r.get("date", "")),
        )
        for r in raw
        if _normalize_status_text(str(r.get("status", "")))
    ]
    return items


async def _download_account_all_pdfs(
    cookie_val: str,
    out_dir: Path,
    email_tag: str,
    month_tag: str,
    email: str,
    invoice_month: str = "",
    sem: Optional[asyncio.Semaphore] = None,
    browser=None,
) -> dict[str, str]:
    """单账号抓状态 + 下载所有 PDF。

    默认复用外部传入的 browser（单 Chromium 多 Context 并发模型）。
    若 browser 为空，退化为兼容模式：函数内部自建 browser。
    """

    async def _run_with_browser(active_browser) -> dict[str, str]:
        out_dir.mkdir(parents=True, exist_ok=True)
        pdf_files: dict[str, str] = {}
        try:
            ctx = await active_browser.new_context(accept_downloads=True)
            try:
                await ctx.add_cookies(_session_cookies(cookie_val))

                # ── Step 1: 抓账单状态 ──────────────────────────────
                status_page = await ctx.new_page()
                grok_rows: list[dict] = []
                items: list[tuple[str, str, str]] = []
                was_grok = False
                try:
                    raw_rows = await _fetch_billing_list_in_ctx(
                        status_page, invoice_month=invoice_month or month_tag
                    )
                    current_url = ""
                    try:
                        current_url = status_page.url or ""
                    except Exception:
                        current_url = ""
                    was_grok = _is_grok_billing_url(current_url)
                    if was_grok:
                        grok_rows = [
                            row for row in raw_rows
                            if _normalize_status_text(str(row.get("status", ""))) in _PAID_BILLING_STATUSES
                        ]
                    else:
                        resolved = await _resolve_invoice_view_urls(status_page, raw_rows)
                        items = [
                            (
                                r["url"],
                                _normalize_status_text(str(r.get("status", ""))),
                                str(r.get("date", "")),
                            )
                            for r in resolved
                            if _normalize_status_text(str(r.get("status", "")))
                        ]
                finally:
                    if not grok_rows:
                        await status_page.close()

                if was_grok and not grok_rows:
                    log.warning(
                        f"[{email}] Grok 账单页未找到 {month_tag} 的已支付发票行，跳过"
                    )
                    return {}

                if grok_rows:
                    log.info(
                        f"[{email}] Grok 账单页抓取成功: {month_tag} 已支付 {len(grok_rows)} 条"
                    )
                    try:
                        for idx, row in enumerate(grok_rows, start=1):
                            status_tag = _safe_filename(
                                _normalize_status_text(str(row.get("status", "")))
                            )
                            if not status_tag:
                                continue
                            base_name = _safe_filename(f"{email_tag}-{month_tag}-{status_tag}.pdf")
                            save_path = _unique_pdf_path(out_dir, base_name)
                            row_index = row.get("rowIndex")
                            if not isinstance(row_index, int):
                                log.warning(f"[{email}] Grok 账单 {idx} 缺少行号，跳过")
                                continue
                            ok = False
                            for _attempt in range(1, 4):
                                ok = await _download_grok_invoice_pdf(
                                    status_page, row_index, save_path
                                )
                                if ok:
                                    break
                                await asyncio.sleep(2)
                            if ok:
                                pdf_files[str(idx)] = save_path.name
                                log.info(f"[{email}] Grok 账单 PDF 下载成功: {save_path.name}")
                            else:
                                log.warning(f"[{email}] Grok 账单 {idx} 下载失败，跳过")
                    finally:
                        await status_page.close()
                    return pdf_files

                paid_items = _filter_paid_billing_items(
                    items,
                    invoice_month=invoice_month or month_tag,
                )
                if not paid_items:
                    log.warning(
                        f"[{email}] 账单页未找到 {month_tag} 的已支付发票行，跳过"
                    )
                    return {}

                log.info(
                    f"[{email}] 账单页状态抓取成功: 总计 {len(items)} 条，"
                    f"{month_tag} 已支付 {len(paid_items)} 条"
                )

                # ── Step 2: 下载每张 PDF（复用同一 ctx，无需重新认证）──
                for idx, (hosted_url, status_raw) in enumerate(paid_items, start=1):
                    status_tag = _safe_filename(status_raw)
                    if not status_tag:
                        log.warning(f"[{email}] 账单 {idx} 无 status，跳过")
                        continue

                    base_name = _safe_filename(f"{email_tag}-{month_tag}-{status_tag}.pdf")
                    save_path = _unique_pdf_path(out_dir, base_name)
                    fname = save_path.name

                    log.info(f"[{email}] 下载已支付账单 {idx}/{len(paid_items)}: {fname}")
                    ok = False
                    for _attempt in range(1, 4):
                        ok = await _stripe_page_click_pdf(hosted_url, save_path, ctx)
                        if ok:
                            break
                        log.warning(f"[{email}] 账单 {idx} 第 {_attempt} 次失败，重试...")
                        await asyncio.sleep(3)

                    if ok:
                        pdf_files[str(idx)] = fname
                        log.info(f"[{email}] 账单 PDF 下载成功: {fname}")
                    else:
                        log.warning(f"[{email}] 账单 {idx} 重试 3 次均失败，跳过")
            finally:
                await ctx.close()
        except Exception as e:
            log.warning(f"[{email}] 浏览器账单下载整体异常: {e}")

        return pdf_files

    async def _run() -> dict[str, str]:
        if browser is not None:
            return await _run_with_browser(browser)
        from patchright.async_api import async_playwright

        async with async_playwright() as pw:
            local_browser = await pw.chromium.launch(headless=True)
            try:
                return await _run_with_browser(local_browser)
            finally:
                await local_browser.close()

    if sem is not None:
        async with sem:
            return await _run()
    return await _run()


async def _billing_page_get_stripe_items(cookie_val: str, invoice_month: str = "") -> list[tuple[str, str, str]]:
    """用 patchright + Cookie 访问 Cursor 账单页，提取发票链接及状态。

    返回: [(hosted_invoice_url, status, date), ...]
    status 为账单列表状态列文本（会转小写）。
    """
    from patchright.async_api import async_playwright

    items: list[tuple[str, str, str]] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        ctx = await browser.new_context()
        await ctx.add_cookies(_session_cookies(cookie_val))
        page = await ctx.new_page()
        try:
            await follow_cursor_dashboard_hop(page, to="/dashboard/billing")
            # 尝试几个可能的账单页 URL，每个 URL 只尝试一次
            for billing_url in _BILLING_URLS:
                try:
                    await page.goto(billing_url, wait_until="load", timeout=20000)
                    await _open_dashboard_billing_section(page)
                    ready = await _wait_billing_page_ready(page)
                    if not ready:
                        log.info(f"账单页核心区域未就绪，跳过 URL: {billing_url}")
                        continue
                except Exception:
                    continue
                if _billing_month_key(invoice_month):
                    selection = await _select_billing_month_in_ctx(page, invoice_month)
                    if not selection.selected:
                        continue

                # 同一行内抓 URL / Date / Status
                found_rows: list[dict[str, str]] = await page.evaluate(_STATUS_JS)
                items = [
                    (
                        row.get("url", ""),
                        _normalize_status_text(str(row.get("status", ""))),
                        str(row.get("date", "")),
                    )
                    for row in (found_rows or [])
                    if isinstance(row, dict)
                    and str(row.get("url", "")).startswith("http")
                    and _normalize_status_text(str(row.get("status", "")))
                ]
                log.info(
                    f"账单页 {billing_url}: 行数={len(found_rows or [])}, "
                    f"可用={len(items)}"
                )
                if items:
                    for u, s, d in items:
                        log.info(f"  行 date={d!r} status={s!r} url={u[:70]}")
                    break
        except Exception as e:
            log.warning(f"账单页提取链接失败: {e}")
        finally:
            await browser.close()

    return items


async def _stripe_page_click_pdf(
    hosted_url: str,
    save_path: Path,
    ctx,  # playwright BrowserContext
) -> bool:
    """在 Stripe 发票页面点击 PDF 按钮下载。

    Stripe 是 React SPA，需要等 networkidle 后再等额外 4s。
    PDF 按钮可能是 <a>/<button>/<div> 任意元素，用宽泛 :text 匹配。
    """
    page = await ctx.new_page()
    try:
        # Stripe 是 React SPA，用 "load" 而非 "networkidle"
        # （networkidle 会因后台持续请求而超时）
        await page.goto(hosted_url, wait_until="load", timeout=30000)
        # 等 React 渲染完：先等 button 出现（最多 8s），再额外等 1s
        try:
            await page.wait_for_selector("button, a[href]", timeout=8000)
        except Exception:
            pass
        await page.wait_for_timeout(1500)

        import requests as _req

        # ── 诊断1：页面标题和当前 URL ──
        title = await page.title()
        log.info(f"Stripe 页面加载完成: title={title!r}, url={page.url[:80]}")

        # ── 诊断2：所有含 PDF 文字的元素（不限 tag）──
        pdf_els = await page.evaluate("""
            () => [...document.querySelectorAll('*')]
                .filter(e => e.children.length === 0 && e.innerText &&
                             e.innerText.toUpperCase().includes('PDF'))
                .slice(0, 10)
                .map(e => ({
                    tag:  e.tagName,
                    text: e.innerText.trim().slice(0, 80),
                    href: e.href  || '',
                    cls:  e.className.slice(0, 60),
                    id:   e.id    || '',
                }))
        """)
        log.info(f"Stripe 含PDF元素({len(pdf_els)}个): {pdf_els}")

        # ── 诊断3：所有可点击元素（a/button）前10个 ──
        clickable = await page.evaluate("""
            () => [...document.querySelectorAll('a, button')]
                .slice(0, 10)
                .map(e => ({
                    tag:  e.tagName,
                    text: e.innerText.trim().slice(0, 50),
                    href: e.href || '',
                }))
        """)
        log.info(f"Stripe 可点击元素(前10): {clickable}")

        # ── 选择器按优先级依次尝试 ──
        selectors = _stripe_invoice_download_selectors()

        for sel in selectors:
            try:
                el = page.locator(sel).first
                count = await el.count()
                log.info(f"  selector {sel!r} → {count} 个")
                if count == 0:
                    continue

                href = await el.get_attribute("href") or ""
                tag  = await el.evaluate("e => e.tagName")
                text = await el.inner_text()
                log.info(f"  命中: tag={tag}, text={text[:50]!r}, href={href[:80]!r}")
                if _is_receipt_download_text(text):
                    log.info(f"  跳过收据下载按钮: text={text[:50]!r}")
                    continue

                if href.startswith("http") and (".pdf" in href.lower() or "/pdf" in href.lower()):
                    resp = _req.get(href, timeout=30, stream=True,
                                    headers={"User-Agent": "Mozilla/5.0"})
                    resp.raise_for_status()
                    save_path.parent.mkdir(parents=True, exist_ok=True)
                    with save_path.open("wb") as f:
                        for chunk in resp.iter_content(8192):
                            if chunk:
                                f.write(chunk)
                    if save_path.exists() and save_path.read_bytes()[:4] == b"%PDF":
                        log.info(f"PDF href 下载成功: {save_path.name}")
                        return True

                log.info(f"  点击元素等待 download 事件…")
                try:
                    async with page.expect_download(timeout=15000) as dl_info:
                        await el.click()
                    download = await dl_info.value
                    save_path.parent.mkdir(parents=True, exist_ok=True)
                    await download.save_as(str(save_path))
                    if save_path.exists() and save_path.read_bytes()[:4] == b"%PDF":
                        log.info(f"PDF 点击下载成功: {save_path.name}")
                        return True
                except Exception as click_err:
                    log.info(f"  download 事件未触发({click_err})，检查新 tab…")
                    await page.wait_for_timeout(2000)
                    new_pages = [p for p in ctx.pages if p != page and ".pdf" in p.url.lower()]
                    if new_pages:
                        pdf_url = new_pages[0].url
                        log.info(f"  新 tab PDF URL: {pdf_url[:80]}")
                        await new_pages[0].close()
                        resp = _req.get(pdf_url, timeout=30, stream=True,
                                        headers={"User-Agent": "Mozilla/5.0"})
                        resp.raise_for_status()
                        save_path.parent.mkdir(parents=True, exist_ok=True)
                        with save_path.open("wb") as f:
                            for chunk in resp.iter_content(8192):
                                if chunk:
                                    f.write(chunk)
                        if save_path.exists() and save_path.read_bytes()[:4] == b"%PDF":
                            return True

            except Exception as e:
                log.info(f"  selector {sel!r} 异常: {e}")
                continue

        log.warning(
            f"Stripe 页面未找到PDF按钮。"
            f"title={title!r}, PDF元素={len(pdf_els)}个, 可点击={len(clickable)}个"
        )
        return False
    except Exception as e:
        log.warning(f"Stripe 页面访问失败: {e}")
        return False
    finally:
        await page.close()


def _download_invoices_all(
    snapshots: list,
    accounts: list,
    out_root: Path,
    *,
    manager,
    invoice_month: str,
    concurrency: int,
    progress_cb=None,
) -> dict:
    """并发下载所有账号账单（单 Chromium + 多 Context）。

    返回 {email: {idx_str: filename}} 映射。
    """
    from .api_client import _split_session_token

    month_tag = _invoice_month_tag(invoice_month)
    if not month_tag:
        return {}

    acc_by_email = {a.email: a for a in accounts}
    def _cb(email: str, phase: str, msg: str = "") -> None:
        if progress_cb:
            try:
                progress_cb(email, phase, msg)
            except Exception:
                pass

    # 页面加载阶段对资源敏感。INVOICE_ACTIVE_CONTEXT_LIMIT 用于限制“同时活跃
    # 的 billing context 数”；当该值 <= 0 时，表示不额外限制（仅受并发配置约束）。
    from .config import SETTINGS as _SETTINGS
    active_limit_cfg = int(getattr(_SETTINGS, "invoice_active_context_limit", 3))
    if active_limit_cfg > 0:
        max_parallel = max(1, min(concurrency, len(snapshots), active_limit_cfg))
    else:
        max_parallel = max(1, min(concurrency, len(snapshots)))
    log.info(
        f"[并发诊断] _download_invoices_all 启动: "
        f"snapshots={len(snapshots)}, concurrency={concurrency}, "
        f"active_context_limit={max_parallel}, "
        f"INVOICE_ACTIVE_CONTEXT_LIMIT={active_limit_cfg}"
    )

    async def _one_account(snap, browser, sem: asyncio.Semaphore) -> tuple[str, dict]:
        """复用同一个 Chromium，为单账号创建独立 context 下载账单。"""
        import time as _time
        _t0 = _time.time()
        acc = acc_by_email.get(snap.email)
        if acc is None:
            return snap.email, {}
        try:
            token = await asyncio.to_thread(manager.get_valid_token, acc)
        except Exception as e:
            log.warning(f"[{snap.email}] 获取 token 失败，跳过账单: {e}")
            return snap.email, {}

        cookie_val, _ = _split_session_token(token)
        if not cookie_val:
            log.warning(f"[{snap.email}] cookie 为空，跳过账单")
            return snap.email, {}

        email_tag = _safe_filename(snap.email)
        out_dir = out_root / email_tag / "invoices"

        _cb(snap.email, "invoice", "下载账单中...")
        try:
            pdf_files = await _download_account_all_pdfs(
                cookie_val, out_dir, email_tag, month_tag, snap.email,
                invoice_month=invoice_month,
                sem=sem,
                browser=browser,
            )
        except Exception as e:
            log.warning(f"[{snap.email}] 账单下载异常: {e}")
            pdf_files = {}

        inv_count = len(pdf_files)
        log.info(f"[{snap.email}] 账单阶段完成: {inv_count} 份, dt={_time.time()-_t0:.3f}s")
        _cb(snap.email, "done", f"账单 {inv_count} 份" if inv_count else "")
        return snap.email, pdf_files

    async def _run() -> dict:
        from patchright.async_api import async_playwright

        out: dict = {}
        sem = asyncio.Semaphore(max_parallel)
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            try:
                tasks = [
                    asyncio.create_task(_one_account(snap, browser, sem))
                    for snap in snapshots
                ]
                for task in asyncio.as_completed(tasks):
                    try:
                        email, pdf_files = await task
                        out[email] = pdf_files
                    except Exception as e:
                        log.warning(f"账单下载任务异常: {e}")
            finally:
                try:
                    await browser.close()
                except Exception as e:
                    log.warning(f"关闭共享浏览器异常: {e}")
        return out

    try:
        return asyncio.run(_run())
    except Exception as e:
        log.warning(f"账单并发下载整体失败: {e}")
        return {}


def _download_pdfs_via_billing_page(
    access_token: str,
    out_dir: Path,
    *,
    email_tag: str = "account",
    invoice_month: str = "",
    stripe_items: Optional[list[tuple]] = None,
) -> dict[str, str]:
    """完整浏览器流程：
      Cursor 账单页 (View 链接) → Stripe 发票页 → 点击 PDF 按钮 → 下载。
    返回 {索引: filename} 映射（filename 包含状态名）。
    """
    import asyncio
    from .api_client import _split_session_token

    cookie_val, _ = _split_session_token(access_token)
    if not cookie_val:
        return {}

    async def _run() -> dict[str, str]:
        from patchright.async_api import async_playwright

        pdf_files: dict[str, str] = {}
        month_tag = _invoice_month_tag(invoice_month)
        if not month_tag:
            log.warning("账单月份为空或格式非法，跳过浏览器账单下载")
            return {}

        # Step1: 拿到所有 Stripe 发票 URL + 状态
        items = stripe_items if stripe_items is not None else await _billing_page_get_stripe_items(cookie_val, invoice_month=invoice_month)
        paid_items = _filter_paid_billing_items(items, invoice_month=month_tag)
        if not paid_items:
            log.warning(f"账单页未找到 {month_tag} 的已支付发票链接")
            return {}

        out_dir.mkdir(parents=True, exist_ok=True)
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            ctx = await browser.new_context(accept_downloads=True)

            for idx, (hosted_url, status_raw) in enumerate(paid_items, start=1):
                status_tag = _safe_filename(_normalize_status_text(status_raw))
                if not status_tag:
                    log.warning(f"账单 {idx} 缺少 status，跳过")
                    continue
                base_name = _safe_filename(f"{email_tag}-{month_tag}-{status_tag}.pdf")
                save_path = _unique_pdf_path(out_dir, base_name)
                fname = save_path.name

                log.info(
                    f"浏览器下载已支付账单 {idx}/{len(paid_items)}: "
                    f"month={month_tag}, status={status_tag}, url={hosted_url[:80]}"
                )
                ok = False
                for _attempt in range(1, 4):  # 最多重试 3 次
                    ok = await _stripe_page_click_pdf(hosted_url, save_path, ctx)
                    if ok:
                        break
                    log.warning(f"账单 {idx} 第 {_attempt} 次下载失败，等待后重试...")
                    await asyncio.sleep(3)
                if ok:
                    pdf_files[str(idx)] = fname
                    log.info(f"账单 PDF 下载成功: {fname}")
                else:
                    log.warning(f"账单 {idx} 重试 3 次均失败，跳过")

            await browser.close()

        return pdf_files

    try:
        return asyncio.run(_run())
    except Exception as e:
        log.warning(f"浏览器账单下载整体失败: {e}")
        return {}


def _render_pdf_images_to_sheet(ws, pdf_paths: list[Path], email: str) -> None:
    """把 PDF 发票第一页渲染成图片，嵌入 Excel sheet（无表头）。
    每个账号前插一行 email 标签，后接发票图片。
    需要 pymupdf（pip install pymupdf）。
    """
    from openpyxl.drawing.image import Image as XLImage
    from openpyxl.styles import Font, PatternFill, Alignment

    try:
        import pymupdf as fitz   # 新版包名（pymupdf >= 1.24）
        has_fitz = True
    except ImportError:
        try:
            import fitz            # 旧版兼容（pip install pymupdf 仍可用 fitz）
            has_fitz = True
        except ImportError:
            has_fitz = False
            log.warning("pymupdf 未安装，账单 sheet 将仅显示文件名（pip install pymupdf）")

    valid_pdfs = [p for p in pdf_paths if p.exists() and p.stat().st_size > 512]
    if not valid_pdfs:
        return

    # 用当前 sheet 最后有内容的行之后插入
    cur_row = ws.max_row + (2 if ws.max_row > 1 else 1)

    # 账号标签行
    cell = ws.cell(row=cur_row, column=1, value=f"📧 {email}")
    cell.font = Font(bold=True, size=11, color="1155CC")
    cell.fill = PatternFill("solid", fgColor="EEF4FF")
    cell.alignment = Alignment(vertical="center")
    ws.row_dimensions[cur_row].height = 20
    ws.column_dimensions["A"].width = max(ws.column_dimensions["A"].width or 0, 100)
    cur_row += 1

    for pdf_path in valid_pdfs:
        if not has_fitz:
            # 无 pymupdf → 只写文件名
            ws.cell(row=cur_row, column=1, value=f"[PDF] {pdf_path.name}")
            cur_row += 1
            continue

        try:
            doc = fitz.open(str(pdf_path))
            page = doc[0]
            # 150 DPI：清晰度与文件大小的最佳平衡（官方推荐用 dpi= 参数）
            pix = page.get_pixmap(dpi=150, alpha=False)
            img_bytes = pix.tobytes("png")
            doc.close()

            from io import BytesIO
            img = XLImage(BytesIO(img_bytes))
            # 目标宽度 680px（Excel 列宽约 97 字符），等比缩放
            target_w = 680
            scale = target_w / pix.width
            img.width  = target_w
            img.height = int(pix.height * scale)
            img.anchor = f"A{cur_row}"
            ws.add_image(img)

            # 预留足够行高（Excel 行高单位是 pt，1px ≈ 0.75pt）
            rows_needed = max(int(img.height * 0.75 / 15) + 1, 2)
            for r in range(cur_row, cur_row + rows_needed):
                ws.row_dimensions[r].height = 15
            cur_row += rows_needed + 1  # 图片后空一行

        except Exception as e:
            log.warning(f"PDF 渲染失败 {pdf_path.name}: {e}")
            ws.cell(row=cur_row, column=1, value=f"[PDF 渲染失败] {pdf_path.name}: {e}")
            cur_row += 1


def export_per_account(
    accounts: list[Account],
    snapshots: list[AccountSnapshot],
    out_root: Path,
    *,
    manager: Optional[TokenManager] = None,
    with_raw: bool = True,
    with_invoices: bool = True,
    with_detail_xlsx: bool = True,
    with_full_summary_xlsx: bool = True,
    with_summary: bool = True,
    invoice_month: str = "",
    start_date: str = "",
    end_date: str = "",
    progress_cb=None,          # callable(email: str, phase: str, msg: str = "")
    browser_semaphore=None,    # threading.Semaphore，限制并发浏览器实例数
) -> dict[str, dict[str, Any]]:
    """每个账号一个子目录：

        {out_root}/
          {email}/
            {email}.xlsx       ← Excel（账号概览 / 使用明细，可选）
            raw.json           ← 原始 JSON（可选）
            invoices/
              {id}.pdf ...     ← 发票 PDF（可选）
          汇总.xlsx             ← Token 汇总（可选）
          _summary.xlsx        ← 全账号明细汇总（可选，默认开启）

    progress_cb(email, phase, msg) 在关键节点回调：
      invoice  → 开始下载账单
      excel    → 开始生成报表（with_detail_xlsx=True 时）
      done     → 该账号全部完成
      summary  → 开始生成汇总（email 为空字符串）
    """
    def _cb(email: str, phase: str, msg: str = "") -> None:
        if progress_cb:
            try:
                progress_cb(email, phase, msg)
            except Exception:
                pass

    import concurrent.futures as _cf
    import threading as _threading

    mgr = manager or get_default_manager()
    out_root = Path(out_root)
    out_root.mkdir(parents=True, exist_ok=True)

    # ── Phase 1：并发下载账单 PDF ──────────────────────────────────
    # 单 Chromium + 多 Context 模型：并发数代表“同时活跃 context 数”。
    # 该并发与登录并发解耦，直接读取配置值。
    from .config import SETTINGS as _SETTINGS
    concurrency = max(1, _SETTINGS.invoice_download_concurrency)

    all_pdf_files: dict[str, dict[str, str]] = {}
    if with_invoices and snapshots:
        all_pdf_files = _download_invoices_all(
            snapshots, accounts, out_root,
            manager=mgr,
            invoice_month=invoice_month,
            concurrency=concurrency,
            progress_cb=progress_cb,
        )

    # ── Phase 2：Excel / raw JSON（不涉及浏览器，可安全并发）────────
    summary: dict[str, dict[str, Any]] = {}
    _lock = _threading.Lock()

    def _process_one(snap: AccountSnapshot) -> None:
        acc_dir = out_root / _safe_filename(snap.email)
        acc_dir.mkdir(parents=True, exist_ok=True)

        pdf_files = all_pdf_files.get(snap.email, {})

        xlsx_path = None
        if with_detail_xlsx:
            _cb(snap.email, "excel", "生成报表...")
            xlsx_path = acc_dir / f"{_safe_filename(snap.email)}.xlsx"
            export_xlsx([snap], xlsx_path, pdf_files_by_email={snap.email: pdf_files})

        entry: dict[str, Any] = {
            "dir": acc_dir, "xlsx": xlsx_path, "json": None,
            "invoices": len(pdf_files),
        }

        if with_raw:
            json_path = acc_dir / "raw.json"
            json_path.write_text(
                json.dumps(asdict(snap), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            entry["json"] = json_path

        with _lock:
            summary[snap.email] = entry

        # 只有 with_detail_xlsx 时才需要再发 done（invoice 下载阶段已发过）
        if with_detail_xlsx:
            inv_count = len(pdf_files)
            _cb(snap.email, "done",
                f"账单 {inv_count} 份" if inv_count else "")

    if with_detail_xlsx or with_raw:
        max_workers = min(len(snapshots), 8)
        with _cf.ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = {pool.submit(_process_one, snap): snap for snap in snapshots}
            for fut in _cf.as_completed(futs):
                try:
                    fut.result()
                except Exception as e:
                    snap = futs[fut]
                    log.warning(f"[{snap.email}] export 阶段异常: {e}")
    else:
        # 仅补全 summary 字典（无需线程池）
        for snap in snapshots:
            acc_dir = out_root / _safe_filename(snap.email)
            acc_dir.mkdir(parents=True, exist_ok=True)
            pdf_files = all_pdf_files.get(snap.email, {})
            summary[snap.email] = {
                "dir": acc_dir, "xlsx": None, "json": None,
                "invoices": len(pdf_files),
            }

    # ── Phase 3：汇总 ──────────────────────────────────────────────
    if with_summary and snapshots:
        _cb("", "summary", "生成汇总报表...")
        if with_full_summary_xlsx:
            export_xlsx(snapshots, out_root / "_summary.xlsx",
                        pdf_files_by_email=all_pdf_files)
        export_token_summary_xlsx(
            snapshots,
            out_root / "汇总.xlsx",
            start_date=start_date,
            end_date=end_date,
        )
        _cb("", "zip_ready", "打包 ZIP 就绪")

    return summary
