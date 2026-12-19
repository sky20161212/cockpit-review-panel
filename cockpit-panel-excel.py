# -*- coding: utf-8 -*-
"""Create a read-only-in-source Cockpit panel snapshot with native desktop Excel."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime
import gc
import json
import math
from pathlib import Path
import re
import sys
import tempfile
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from lxml import etree
import pythoncom
import win32api
import win32com.client
import win32event
import win32process


class ExcelStyle:
    """Only the formatting primitives used by this report."""

    FONT = "Microsoft YaHei"
    LEFT, RIGHT, CENTER = -4131, -4152, -4108

    @staticmethod
    def col(color):
        return int.from_bytes(bytes.fromhex(color), "little")

    @staticmethod
    def rule(area, side, color):
        border = area.Borders(side)
        border.LineStyle, border.Weight, border.Color = 1, 2, ExcelStyle.col(color)

    @staticmethod
    def changes_literal(value):
        # Keep external values literal even when a cell starts with "=".
        return "'" + value if isinstance(value, str) else value

    @staticmethod
    def changes_values(area, rows):
        area.Value2 = tuple(tuple(ExcelStyle.changes_literal(v) for v in row) for row in rows)


workspace_export = ExcelStyle

PLANS = ("Plus", "Team")
SHEETS = ("评估汇总", "空间统计", "标签建议", *PLANS)
V2_SHEETS = ("模型分档", "7 天趋势")
V2_DETAILS = (
    ("confidence", "样本等级", 17, "@"),
    ("authState", "授权状态", 17, "@"),
    ("quotaState", "额度状态", 17, "@"),
    ("alertText", "异常摘要", 44, "@"),
    ("reliability", "使用评级", 17, "@"),
)
MODEL_COUNTS = ("n", "ok", "fail", "cancel", "e503")
DAY_COUNTS = ("n", "ok", "fail", "cancel", "hits")
ANONYMOUS_ID = re.compile(r"[0-9A-F]{10}")
MANAGED_LABELS = frozenset(
    ("需要重新授权", "需要重新导入", "暂缓使用", "优先复测", "观察使用", "正常使用", "待评估", "未分级")
)
EXPIRY_LABELS = frozenset(("未知", "已到期", "24 小时内", "1–3 天", "3–7 天", "7 天以上"))
QUOTA_LABELS = frozenset(
    (
        "余额高于下限",
        "缓存过期",
        "仅达到下限",
        "低于下限",
        "待核实",
        "周额度预警",
        "缓存有效",
        "缓存过旧",
        "读取失败",
        "未获得额度",
    )
)
EFFORT_LABELS = frozenset(("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"))
QUOTA_STATES = {
    "available": "缓存有效",
    "stale": "缓存过旧",
    "failed": "读取失败",
    "unavailable": "未获得额度",
}
BOOLEAN_FIELDS = ("member", "paused", "auth", "eligible")
COUNT_FIELDS = (
    "n",
    "ok",
    "fail",
    "cancel",
    "hits",
    "first",
    "hit",
    "recover",
    "fixed",
    "fixedFail",
    "recentFail",
)
PERCENT_FIELDS = ("h", "w", "floor", "wfloor")
DATE_FORMAT = "yyyy-mm-dd hh:mm:ss"
NUM_FORMAT = "#,##0"
PCT_FORMAT = "0.0%"
FIRST_DATA_ROW = 8
EXCEL_EPOCH = datetime(1899, 12, 30)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def text_value(value, field, required=False):
    if value is None and not required:
        return None
    require(
        isinstance(value, str)
        and (not required or bool(value.strip()))
        and "\0" not in value
        and len(value.encode("utf-16-le")) // 2 <= 32766,
        f"无效的文本字段 {field}",
    )
    return value or None


def date_serial(value, field, required=False):
    if value is None or value == "":
        require(not required, f"缺少日期字段 {field}")
        return None
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is not None or stamp.date() < datetime(1900, 3, 1).date():
            raise ValueError
        return (stamp - EXCEL_EPOCH).total_seconds() / 86400
    except (TypeError, ValueError):
        raise ValueError(f"日期字段 {field} 需要无时区的本地 ISO 时间") from None


def count(value, field):
    require(type(value) is int and 0 <= value < 10**15, f"无效的计数字段 {field}")
    return value


def number(value, field, max_value=None):
    if value is None:
        return None
    require(
        type(value) in (int, float)
        and math.isfinite(value)
        and value >= 0
        and (max_value is None or value <= max_value),
        f"无效的数值字段 {field}",
    )
    return value


def yesno(value):
    return "是" if value else "否"


def read_buckets(source, with_counts=False):
    require(isinstance(source, list) and len(source) == 7, "日期桶须包含相邻的 7 天")
    buckets = {}
    previous_end = None
    for item in source:
        require(isinstance(item, dict), "无效的日期桶")
        start = date_serial(item.get("start"), "days.start", required=True)
        end = date_serial(item.get("end"), "days.end", required=True)
        require(start < end and (previous_end is None or start == previous_end), "日期桶须依时间相邻排列")
        previous_end = end
        if with_counts:
            require(type(item.get("complete")) is bool, "无效的布尔字段 days.complete")
            buckets[start, end] = (
                tuple(count(item.get(field), f"days.{field}") for field in DAY_COUNTS),
                item["complete"],
            )
        else:
            buckets[start, end] = None
    return buckets


def read_model_values(source, rows, anonymous):
    require(isinstance(source, list), "模型分档须为列表")
    values = []
    seen_models = set()
    for item in source:
        require(isinstance(item, dict) and isinstance(item.get("accounts"), list), "无效的模型分档")
        matched = {}
        for account in item["accounts"]:
            require(isinstance(account, dict) and isinstance(account.get("key"), str), "无效的模型分档账号")
            key = account["key"]
            if key not in rows:
                continue
            require(key not in matched, "模型分档账号编号重复")
            measures = []
            for period in ("day", "recent"):
                sample = account.get(period)
                require(isinstance(sample, dict), f"缺少模型分档统计 {period}")
                measures.extend(
                    count(sample.get(field), f"models.{period}.{field}") for field in MODEL_COUNTS
                )
            matched[key] = tuple(measures)
        if not matched:
            continue
        model = text_value(item.get("model"), "models.model")
        effort = text_value(item.get("effort"), "models.effort")
        require((model, effort) not in seen_models, "模型和推理强度组合重复")
        seen_models.add((model, effort))
        if not anonymous:
            model = f"模型分档 {len(seen_models)}"
            effort = safe_label(effort, EFFORT_LABELS)
        subtotal = tuple(sum(column) for column in zip(*matched.values()))
        values.append((model, effort, "小计", None, None, *subtotal))
        for key, measures in matched.items():
            row = rows[key]
            values.append((model, effort, row["plan"], row["email"], row["key"], *measures))
    return values


def trend_values(rows, boundaries):
    if not rows or not boundaries:
        return []
    require(all(tuple(row["days"]) == boundaries for row in rows), "所选账号的日期桶不一致")
    values = []
    for start, end in boundaries:
        stamp = (start, end)
        samples = [row["days"][stamp] for row in rows]
        subtotal = tuple(sum(column) for column in zip(*(counts for counts, _ in samples)))
        complete = all(complete for _, complete in samples)
        values.append((*stamp, "合计", None, None, *subtotal, "完整" if complete else "不完整"))
        for row, (measures, complete) in zip(rows, samples):
            values.append(
                (*stamp, row["plan"], row["email"], row["key"], *measures, "完整" if complete else "不完整")
            )
    return values


def safe_label(value, allowed):
    return value if value in allowed else None


def anonymize_legacy_row(row, index, spaces):
    group = team_space_key(row) if row["plan"] == "Team" else None
    key = f"A{index:09X}"
    row["key"] = key
    row["email"] = f"账号 {key}"
    if group is None:
        row["space"] = "个人空间"
        row["spaceKey"] = key
    elif group[0] == "unknown":
        row["space"] = None
        row["spaceKey"] = None
    else:
        alias = spaces.setdefault(group, f"B{len(spaces) + 1:09X}")
        row["space"] = f"团队 {alias}"
        row["spaceKey"] = alias if group[0] == "id" else None
    raw_tag = row["tag"]
    row["tag"] = (
        "、".join(label for label in (raw_tag or "").split("、") if label in MANAGED_LABELS) or None
    )
    row["suggest"] = safe_label(row["suggest"], MANAGED_LABELS)
    row["reason"] = None
    row["expiry"] = safe_label(row["expiry"], EXPIRY_LABELS)
    row["quotaCheck"] = safe_label(row["quotaCheck"], QUOTA_LABELS)
    row["confidence"] = safe_label(row["confidence"], {"无样本", "不足", "一般", "充足"})
    row["authState"] = safe_label(
        row["authState"], {"需要重新授权", "恢复待清标", "恢复待核实", "未标记异常"}
    )
    row["quotaState"] = safe_label(row["quotaState"], QUOTA_LABELS)
    row["alertText"] = None
    row["reliability"] = safe_label(row["reliability"], MANAGED_LABELS | {"待核实", "未在用"})


def verify_projected_row(row, include_identities):
    require(ANONYMOUS_ID.fullmatch(row["key"]), "匿名账号编号格式无效")
    require(row["spaceKey"] and ANONYMOUS_ID.fullmatch(row["spaceKey"]), "匿名空间编号格式无效")
    if include_identities:
        return
    require(row["email"] == f"账号 {row['key']}", "匿名账号名称格式无效")
    space = "个人空间" if row["plan"] == "Plus" else f"团队 {row['spaceKey']}"
    require(row["space"] == space, "匿名空间名称格式无效")


def read_snapshot(path, include_identities=False):
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    require(isinstance(data, dict) and isinstance(data.get("rows"), list), "缺少账号明细 rows")
    local_confirmed = data.get("privacy") == "local-confirmed"
    require(local_confirmed == include_identities, "本机身份导出需要本次显式确认和已投影的输入")
    projected = local_confirmed or data.get("privacy") == "anonymous-v2"
    accounts = {plan: [] for plan in PLANS}
    rows = {}
    spaces = {}
    for i, source in enumerate(data["rows"], 1):
        try:
            require(isinstance(source, dict) and source.get("plan") in PLANS, "套餐须为 Plus 或 Team")
            row = {
                field: text_value(source.get(field), field, required=field in ("key", "email"))
                for field in (
                    "key",
                    "email",
                    "space",
                    "spaceKey",
                    "tag",
                    "suggest",
                    "reason",
                    "expiry",
                    "quotaCheck",
                )
            }
            row.update({field: text_value(source.get(field), field) for field, *_ in V2_DETAILS})
            row["days"] = read_buckets(source["days"], with_counts=True) if "days" in source else {}
            raw_key = row["key"]
            require(raw_key not in rows, "账号编号重复")
            for field in BOOLEAN_FIELDS:
                require(type(source.get(field)) is bool, f"无效的布尔字段 {field}")
                row[field] = source[field]
            for field in ("spaceKnown", "change"):
                require(source.get(field) is None or type(source[field]) is bool, f"无效的布尔字段 {field}")
                row[field] = source.get(field)
            row.update({field: count(source.get(field), field) for field in COUNT_FIELDS})
            row["lifetime"] = (
                count(source["lifetime"], "lifetime") if source.get("lifetime") is not None else None
            )
            row["credits"] = (
                count(source["credits"], "credits") if source.get("credits") is not None else None
            )
            for field in PERCENT_FIELDS:
                value = number(source.get(field), field, max_value=100)
                row[field] = value / 100 if value is not None else None
            row.update(
                {
                    field: date_serial(source.get(field), field)
                    for field in ("hr", "wr", "expires", "updated")
                }
            )
            row["median"] = number(source.get("median"), "median")
            require(source.get("status") in QUOTA_STATES, "未知额度状态")
            row["status"] = QUOTA_STATES[source["status"]]
            row["plan"] = source["plan"]
            if projected:
                verify_projected_row(row, include_identities)
            else:
                anonymize_legacy_row(row, i, spaces)
            rows[raw_key] = row
            accounts[row["plan"]].append(row)
        except ValueError as exc:
            raise ValueError(f"账号明细第 {i} 条：{exc}") from None
    meta = {
        field: date_serial(data.get(field), field, required=field == "at")
        for field in ("at", "start", "since")
    }
    if projected:
        meta.update(
            {field: text_value(data.get(field), field) for field in ("model", "effort", "scopeText")}
        )
    else:
        meta.update(
            model=None,
            effort=safe_label(text_value(data.get("effort"), "effort"), EFFORT_LABELS),
            scopeText=None,
        )
    meta["v2"] = (
        "models" in data
        or "days" in data
        or any(
            "days" in source or any(field in source for field, *_ in V2_DETAILS) for source in data["rows"]
        )
    )
    if meta["v2"]:
        meta["models"] = read_model_values(data.get("models", []), rows, projected)
        # Count final account assignments across every model, independent of same-model first attempts.
        meta["coverage"] = "models" in data
        for row in rows.values():
            row["all5"] = 0 if meta["coverage"] else None
        for model in data.get("models", []):
            for entry in model["accounts"]:
                if entry["key"] in rows:
                    rows[entry["key"]]["all5"] += entry["recent"]["n"]
        for row in rows.values():
            a = row["all5"]
            row["balance"] = (
                min(row["h"], row["w"])
                if row["status"] == "缓存有效" and row["h"] is not None and row["w"] is not None
                else None
            )
            row["usage"] = (
                "缺少日志"
                if a is None
                else "未入池"
                if not row["member"]
                else "有请求"
                if a
                else "未通过初筛"
                if not row["eligible"]
                else "满额未用"
                if row["h"] == 1
                else "暂无请求"
            )
        boundaries = (
            read_buckets(data["days"])
            if "days" in data
            else next((row["days"] for row in rows.values() if row["days"]), {})
        )
        meta["trend"] = trend_values(tuple(rows.values()), tuple(boundaries))
    return meta, accounts


def team_space_key(row):
    if row["spaceKnown"] is False and not row["space"]:
        return "unknown", row["key"]
    if row["spaceKey"]:
        return "id", row["spaceKey"]
    if row["space"]:
        return "name", row["space"]
    return "unknown", row["key"]


def workload(rows):
    return tuple(sum(row[field] for row in rows) for field in ("n", "hits", "first", "hit", "recover"))


def indicators(rows):
    return (
        len(rows),
        sum(row["member"] for row in rows),
        sum(row["paused"] for row in rows),
        sum(row["auth"] for row in rows),
        sum(row["eligible"] for row in rows),
        sum(row["status"] != "缓存有效" for row in rows),
        sum(row["expiry"] == "已到期" for row in rows),
        sum(row["expiry"] == "24 小时内" for row in rows),
        sum(not row["expiry"] or row["expiry"] == "未知" for row in rows),
    )


INDICATORS = (
    "评估账号",
    "服务成员",
    "已暂停",
    "需重新授权",
    "通过本地初筛",
    "额度缓存不可用",
    "已到期",
    "24 小时内到期",
    "到期状态未知",
)
WORKLOAD = (
    "24 小时请求数",
    "24 小时满载次数",
    "5 小时同档首发样本",
    "5 小时同档首次满载",
    "5 小时同档满载恢复",
    "5 小时同档首次满载率",
)


def ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def scope_metrics(rows):
    n, hits, first, hit, recovered = workload(rows)
    return (*indicators(rows), n, hits, first, hit, recovered, ratio(hit, first))


# Headings, widths and number formats are shared by the two account sheets.
DETAIL_FIELDS = (
    ("email", "账号", 22, "@"),
    ("space", "所属空间", 22, "@"),
    ("suggest", "建议标签", 21, "@"),
    ("tag", "当前管理标签", 21, "@"),
    ("reason", "建议依据", 46, "@"),
    ("change", "建议调整标签", 15, "@"),
    ("auth", "需重新授权", 14, "@"),
    ("member", "服务成员", 12, "@"),
    ("paused", "已暂停", 11, "@"),
    ("eligible", "通过本地初筛", 15, "@"),
    ("status", "额度状态", 14, "@"),
    ("h", "5 小时剩余", 14, PCT_FORMAT),
    ("floor", "5 小时下限", 14, PCT_FORMAT),
    ("w", "周剩余", 12, PCT_FORMAT),
    ("wfloor", "周下限", 12, PCT_FORMAT),
    ("quotaCheck", "额度判断依据", 26, "@"),
    ("updated", "额度更新时间", 24, DATE_FORMAT),
    ("hr", "5 小时重置时间", 24, DATE_FORMAT),
    ("wr", "周重置时间", 24, DATE_FORMAT),
    ("expiry", "到期状态", 15, "@"),
    ("expires", "到期时间", 24, DATE_FORMAT),
    ("n", "24 小时请求数", 17, NUM_FORMAT),
    ("ok", "24 小时成功", 15, NUM_FORMAT),
    ("fail", "24 小时失败", 15, NUM_FORMAT),
    ("cancel", "24 小时取消", 15, NUM_FORMAT),
    ("hits", "24 小时满载次数", 18, NUM_FORMAT),
    ("first", "5 小时同档首发样本", 20, NUM_FORMAT),
    ("hit", "5 小时同档首次满载", 20, NUM_FORMAT),
    ("recover", "5 小时同档满载恢复", 20, NUM_FORMAT),
    ("recentFail", "5 小时同档失败", 19, NUM_FORMAT),
    ("hitRate", "5 小时同档首次满载率", 22, PCT_FORMAT),
    ("median", "成功耗时中位数（秒）", 23, "0.00"),
    ("fixed", "24 小时同档请求数", 21, NUM_FORMAT),
    ("fixedFail", "24 小时同档失败", 19, NUM_FORMAT),
    ("lifetime", "留存日志累计满载", 21, NUM_FORMAT),
    ("credits", "可用重置次数", 17, NUM_FORMAT),
    ("spaceKey", "空间标识", 30, "@"),
    ("key", "账号编号", 22, "@"),
)


def detail_values(row, fields):
    values = dict(row)
    values.update({field: yesno(row[field]) for field in BOOLEAN_FIELDS})
    values["change"] = None if row["change"] is None else yesno(row["change"])
    values["hitRate"] = ratio(row["hit"], row["first"])
    values["space"] = row["space"] or ("个人空间" if row["plan"] == "Plus" else "空间未知")
    values["expiry"] = row["expiry"] or "未知"
    return tuple(values[field] for field, *_ in fields)


def space_values(accounts):
    groups = defaultdict(list)
    for row in accounts["Team"]:
        groups[team_space_key(row)].append(row)
    ordered = []
    for (kind, key), rows in groups.items():
        names = sorted({row["space"] for row in rows if row["space"]})
        name = " / ".join(names) if kind != "unknown" and names else "空间未知"
        identifier = key if kind == "id" else None
        basis = {"id": "空间标识", "name": "空间名称", "unknown": "待核实"}[kind]
        if kind == "id" and any(row["spaceKnown"] is False for row in rows):
            basis = "含按名称归类"
            identifier = None
        spaces = 1 if kind != "unknown" else None
        ordered.append(("Team", name, identifier, basis, spaces, *scope_metrics(rows)))
    ordered.sort(key=lambda row: (-row[5], row[1].casefold(), row[2] or ""))
    if accounts["Plus"]:
        ordered.insert(
            0,
            (
                "Plus",
                "独立个人空间汇总",
                None,
                "逐户独立",
                len(accounts["Plus"]),
                *scope_metrics(accounts["Plus"]),
            ),
        )
    return ordered


def label_values(accounts):
    values = []
    for plan, rows in accounts.items():
        counts = Counter(
            (row["suggest"] or "无建议", row["tag"] or "无管理标签", label_action(row)) for row in rows
        )
        for (suggest, current, action), total in sorted(
            counts.items(), key=lambda item: (-item[1], *item[0])
        ):
            values.append((plan, suggest, current, total, action))
    return values


def label_action(row):
    if row["change"] is not None:
        return "建议调整" if row["change"] else "维持现状"
    if row["suggest"] is None:
        return "查看逐户依据"
    return "一致" if row["suggest"] == row["tag"] else "核对差异"


def grid(sheet, row, column, height, width):
    return sheet.Range(sheet.Cells(row, column), sheet.Cells(row + height - 1, column + width - 1))


def rgb(color):
    return workspace_export.col(color)


def rule(area, edge=9):
    workspace_export.rule(area, edge, "CBD7DE")


def read_grid(sheet, row, column, values):
    area = grid(sheet, row, column, len(values), len(values[0]))
    result = area.Value2
    if len(values) == 1 and len(values[0]) == 1:
        result = ((result,),)
    return result, area.HasFormula


def render_table(sheet, row, headers, values, formats):
    width = len(headers)
    header = grid(sheet, row, 2, 1, width)
    header.Value2 = (tuple(headers),)
    header.HorizontalAlignment = workspace_export.CENTER
    header.Font.Bold = True
    header.Font.Color = rgb("233B50")
    header.Interior.Color = rgb("E5EDF2")
    header.RowHeight = 30
    header.WrapText = True
    rule(header)
    if values:
        body = grid(sheet, row + 1, 2, len(values), width)
        for column, number_format in enumerate(formats, 2):
            area = grid(sheet, row + 1, column, len(values), 1)
            area.NumberFormat = number_format
            if number_format != "@":
                area.HorizontalAlignment = workspace_export.RIGHT
        workspace_export.changes_values(body, values)
        body.WrapText = True
        body.Rows.AutoFit()
        for i in range(len(values)):
            line = body.Rows(i + 1)
            line.RowHeight = max(14, line.RowHeight)
            if i % 2:
                line.Interior.Color = rgb("F3F7FA")
    else:
        sheet.Cells(row + 1, 2).Value2 = "本次无记录"
    return grid(sheet, row, 2, len(values) + 1, width)


def setup_sheet(app, sheet, title, widths, end_row, freeze_row, freeze_col):
    sheet.Activate()
    area = grid(sheet, 2, 2, end_row - 1, len(widths))
    area.Font.Name = workspace_export.FONT
    area.Font.Size = 10
    area.Font.Color = rgb("263C4C")
    area.VerticalAlignment = workspace_export.CENTER
    area.HorizontalAlignment = workspace_export.LEFT
    area.RowHeight = 14
    sheet.Columns(1).ColumnWidth = 2
    for i, width in enumerate(widths, 2):
        sheet.Columns(i).ColumnWidth = width
    heading = sheet.Cells(2, 2)
    heading.Value2 = title
    heading.Font.Size = 14
    heading.Font.Bold = True
    heading.Font.Color = rgb("233B50")
    sheet.Rows(2).RowHeight = 24
    rule(grid(sheet, 2, 2, 1, len(widths)))
    sheet.Tab.Color = rgb("336B87")
    window = app.ActiveWindow
    window.DisplayGridlines = False
    window.Zoom = 95
    window.ScrollRow = 1
    window.ScrollColumn = 1
    if freeze_row:
        window.SplitRow = freeze_row
        window.SplitColumn = freeze_col
        window.FreezePanes = True
    sheet.Range("A1").Select()
    page = sheet.PageSetup
    page.Orientation = 2
    page.Zoom = False
    page.FitToPagesWide = 1 if len(widths) < 10 else 2
    page.FitToPagesTall = False
    page.LeftMargin = page.RightMargin = page.TopMargin = page.BottomMargin = 18
    page.PrintArea = grid(sheet, 1, 2, end_row, len(widths)).Address
    if freeze_row:
        page.PrintTitleRows = f"$1:${freeze_row}"
    if freeze_col:
        page.PrintTitleColumns = f"$A:${chr(64 + freeze_col)}"


def write_note(sheet, row, note):
    cell = sheet.Cells(row, 2)
    cell.Value2 = workspace_export.changes_literal(note)
    cell.Font.Italic = True
    cell.Font.Color = rgb("455D70")
    cell.RowHeight = 17


def write_summary(app, sheet, meta, accounts, spaces):
    widths = [29, 25, 21, 20, 21, 26, 18]
    setup_sheet(app, sheet, "Cockpit 账号评估汇总", widths, 40 if meta.get("coverage") else 32, 0, 0)
    metadata = (
        ("快照时间（北京时间）", meta["at"], None, None),
        ("24 小时窗口起点", meta["start"], "同档模型", meta["model"]),
        ("5 小时窗口起点", meta["since"], "同档推理强度", meta["effort"]),
    )
    scope = f"导出范围　{meta['scopeText'] or '本次导出的账号'}"
    write_note(sheet, 8, scope)
    grid(sheet, 5, 2, len(metadata), 4).NumberFormat = "@"
    grid(sheet, 5, 3, 3, 1).NumberFormat = DATE_FORMAT
    workspace_export.changes_values(grid(sheet, 5, 2, len(metadata), 4), metadata)
    for col in (2, 4):
        grid(sheet, 5, col, len(metadata), 1).Font.Bold = True
    team_spaces = sum(row[4] or 0 for row in spaces if row[0] == "Team")
    plus_spaces = len(accounts["Plus"])
    team_unknown = sum(row[5] for row in spaces if row[0] == "Team" and row[4] is None)
    sections = [
        ("已归类空间", plus_spaces, team_spaces, plus_spaces + team_spaces),
        ("空间待核实账号", 0, team_unknown, team_unknown),
    ]
    totals = (*accounts["Plus"], *accounts["Team"])
    metrics = tuple(zip(*(scope_metrics(rows) for rows in (*accounts.values(), totals))))
    overview = tuple(sections + [(name, *value) for name, value in zip(INDICATORS, metrics)])
    workloads = tuple((name, *value) for name, value in zip(WORKLOAD, metrics[len(INDICATORS) :]))
    render_table(
        sheet,
        10,
        ("账号及额度", "Plus", "Team", "合计"),
        overview,
        ("@", NUM_FORMAT, NUM_FORMAT, NUM_FORMAT),
    )
    render_table(
        sheet,
        23,
        ("请求及满载", "Plus", "Team", "合计"),
        workloads,
        ("@", NUM_FORMAT, NUM_FORMAT, NUM_FORMAT),
    )
    grid(sheet, 29, 3, 1, 3).NumberFormat = PCT_FORMAT
    for start, values in ((11, overview), (24, workloads)):
        grid(sheet, start, 5, len(values), 1).Font.Bold = True
    write_note(sheet, 31, "24 小时请求和满载计数覆盖全模型。同档首次满载率按首发样本计算。")
    write_note(sheet, 32, "本地初筛采用快照中的授权与额度条件。提交标签前，面板会重新核验。")
    expected = [(5, metadata), (8, ((scope,),)), (11, overview), (24, workloads)]
    if meta.get("coverage"):
        groups = (*accounts.values(), totals)
        checks = (
            ("池内有请求", lambda r: r["all5"] > 0),
            ("池内无请求", lambda r: r["all5"] == 0),
            ("通过初筛且满额未用", lambda r: r["usage"] == "满额未用"),
            (
                "额度缓存有效且低于满额",
                lambda r: r["status"] == "缓存有效" and r["h"] is not None and r["h"] < 1,
            ),
        )
        table = tuple(
            (name, *(sum(1 for r in g if r["member"] and check(r)) for g in groups))
            for name, check in checks
        )
        render_table(
            sheet,
            34,
            ("近 5 小时覆盖", "Plus", "Team", "合计"),
            table,
            ("@", NUM_FORMAT, NUM_FORMAT, NUM_FORMAT),
        )
        grid(sheet, 35, 5, len(table), 1).Font.Bold = True
        write_note(
            sheet,
            40,
            "按日志最终归属账号统计。满额未用为通过初筛、余额 100% 且无请求，属于池内无请求的子集。",
        )
        expected.append((35, table))
    return expected


def write_table_sheet(app, sheet, title, note, headers, widths, formats, values):
    setup_sheet(app, sheet, title, widths, FIRST_DATA_ROW - 1 + max(1, len(values)), FIRST_DATA_ROW - 1, 2)
    write_note(sheet, 5, note)
    table = render_table(sheet, FIRST_DATA_ROW - 1, headers, values, formats)
    table.AutoFilter()
    return [(FIRST_DATA_ROW - 1, (headers,)), (FIRST_DATA_ROW, values)]


def render_book(app, book, meta, accounts):
    names = (*SHEETS, *V2_SHEETS) if meta["v2"] else SHEETS
    sheets = [book.Worksheets(1)]
    for _ in names[1:]:
        # Excel inserts a new sheet before the active one and then activates it.
        sheets.insert(0, book.Worksheets.Add())
    for sheet, name in zip(sheets, names):
        sheet.Name = name
    book.Styles("Normal").Font.Name = workspace_export.FONT
    book.Styles("Normal").Font.Size = 10
    theme_fonts = book.Theme.ThemeFontScheme
    theme_fonts.MajorFont(1).Name = workspace_export.FONT
    theme_fonts.MinorFont(1).Name = workspace_export.FONT
    spaces = space_values(accounts)
    values = [write_summary(app, sheets[0], meta, accounts, spaces)]
    values.append(
        write_table_sheet(
            app,
            sheets[1],
            "按空间统计账号与满载",
            "Plus 按账号计独立个人空间。Team 按空间标识归并，缺标识时按名称归并。",
            ("套餐", "空间名称", "空间标识", "归并依据", "已归类空间", *INDICATORS, *WORKLOAD),
            [10, 29, 27, 14, 14, 12, 12, 11, 14, 15, 15, 12, 17, 16, 15, 18, 20, 20, 20, 23],
            ("@",) * 4 + (NUM_FORMAT,) * 15 + (PCT_FORMAT,),
            spaces,
        )
    )
    values.append(
        write_table_sheet(
            app,
            sheets[2],
            "标签建议汇总",
            "账号明细页保留每户的建议依据，可按建议标签筛选。",
            ("套餐", "建议标签", "当前管理标签", "账号数", "复核提示"),
            [11, 27, 28, 13, 23],
            ("@", "@", "@", NUM_FORMAT, "@"),
            label_values(accounts),
        )
    )
    detail_fields = DETAIL_FIELDS
    if meta["v2"]:
        detail_fields = tuple(
            (field, "额度缓存状态", 17, fmt) if field == "status" else (field, header, width, fmt)
            for field, header, width, fmt in DETAIL_FIELDS
        )
        detail_fields = (
            *detail_fields[:2],
            ("usage", "5 小时使用情况", 19, "@"),
            ("all5", "5 小时全模型请求", 20, NUM_FORMAT),
            ("balance", "双窗口较低余额", 18, PCT_FORMAT),
            *detail_fields[2:5],
            *V2_DETAILS,
            *detail_fields[5:],
        )
    _, headers, widths, formats = zip(*detail_fields)
    for sheet, plan in zip(sheets[3:], PLANS):
        rows = [detail_values(row, detail_fields) for row in accounts[plan]]
        values.append(
            write_table_sheet(
                app,
                sheet,
                f"{plan} 账号评估明细",
                "24 小时请求和满载覆盖全模型。缓存过旧时额度仅供追溯。时间为北京时间，空白表示无数据。",
                headers,
                widths,
                formats,
                rows,
            )
        )
    if meta["v2"]:
        counts = ("请求", "成功", "失败", "取消", "503")
        values.append(
            write_table_sheet(
                app,
                sheets[5],
                "按模型和推理强度统计请求",
                "请求归入最终账号。每个分档的小计按本次导出的账号计算。",
                (
                    "模型",
                    "推理强度",
                    "套餐或小计",
                    "账号",
                    "账号编号",
                    *(f"24 小时{label}" for label in counts),
                    *(f"5 小时{label}" for label in counts),
                ),
                [24, 15, 15, 22, 22, *([14] * 10)],
                ("@",) * 5 + (NUM_FORMAT,) * 10,
                meta["models"],
            )
        )
        values.append(
            write_table_sheet(
                app,
                sheets[6],
                "账号最近 7 天趋势",
                "日期区间为北京时间。每天的合计覆盖本次导出的账号。",
                (
                    "日期起点",
                    "日期终点",
                    "套餐或合计",
                    "账号",
                    "账号编号",
                    "请求",
                    "成功",
                    "失败",
                    "取消",
                    "满载次数",
                    "统计完整性",
                ),
                [24, 24, 15, 22, 22, 10, 10, 10, 10, 14, 16],
                (DATE_FORMAT,) * 2 + ("@",) * 3 + (NUM_FORMAT,) * 5 + ("@",),
                meta["trend"],
            )
        )
    sheets[0].Activate()
    return dict(zip(names, values))


def equal_excel(actual, expected):
    if type(expected) is float:
        return type(actual) in (float, int) and math.isclose(actual, expected, abs_tol=1e-10, rel_tol=1e-14)
    return actual == expected


def verify_book(app, book, expected):
    ordered = tuple(book.Worksheets(i).Name for i in range(1, book.Worksheets.Count + 1))
    require(ordered == tuple(expected), f"工作表顺序异常 {ordered!r}")
    require(book.ActiveSheet.Name == SHEETS[0], f"打开页面异常 {book.ActiveSheet.Name!r}")
    require(not book.LinkSources(1) and not book.LinkSources(2), "发现外部链接")
    for name, blocks in expected.items():
        sheet = book.Worksheets(name)
        for start, values in blocks:
            if not values:
                require(sheet.Cells(start, 2).Value2 == "本次无记录", f"工作表 {name} 缺少空表提示")
                continue
            result, formulas = read_grid(sheet, start, 2, values)
            require(formulas is False, f"工作表 {name} 出现公式")
            for i, (got, want) in enumerate(zip(result, values), start):
                require(
                    all(equal_excel(actual, source) for actual, source in zip(got, want)),
                    f"工作表 {name} 第 {i} 行保存前后数据不一致",
                )
        sheet.Activate()
        window = app.ActiveWindow
        if name != SHEETS[0]:
            require(
                sheet.AutoFilterMode
                and window.FreezePanes
                and window.SplitColumn == 2
                and window.SplitRow == FIRST_DATA_ROW - 1,
                f"工作表 {name} 的筛选或冻结区域异常",
            )


WORKBOOK_PART = re.compile(
    r"(?:\[Content_Types\]\.xml|_rels/\.rels|xl/(?:workbook|styles|sharedStrings)\.xml|"
    r"xl/_rels/workbook\.xml\.rels|xl/theme/theme\d+\.xml|"
    r"xl/worksheets/(?:sheet\d+\.xml|_rels/sheet\d+\.xml\.rels))"
)
PRIVATE_PART_PREFIXES = ("docProps/", "xl/printerSettings/", "xl/persons/", "xl/revisions/")
PRIVATE_XML_NODES = frozenset(
    (
        "absPath",
        "fileSharing",
        "revisionPtr",
        "customWorkbookViews",
        "customSheetViews",
        "headerFooter",
        "userNames",
    )
)
REL_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


def scrub_package(raw, staging):
    """Remove identity-bearing Office metadata before Excel reopens the output."""
    with ZipFile(raw) as source, ZipFile(staging, "w", compression=ZIP_DEFLATED) as target:
        for name in source.namelist():
            if name.startswith(PRIVATE_PART_PREFIXES):
                continue
            require(WORKBOOK_PART.fullmatch(name), "Excel 生成了未经许可的工作簿组件")
            content = source.read(name)
            if name.endswith(".rels") or name == "[Content_Types].xml":
                root = etree.fromstring(content)
                for node in list(root):
                    part = node.get("PartName", "").lstrip("/")
                    rel_type = node.get("Type", "")
                    if (
                        part.startswith(PRIVATE_PART_PREFIXES)
                        or rel_type.rsplit("/", 1)[-1]
                        in {
                            "core-properties",
                            "extended-properties",
                            "custom-properties",
                            "printerSettings",
                            "person",
                            "revisionHeaders",
                            "revisionLog",
                        }
                        or node.get("Extension") == "bin"
                    ):
                        root.remove(node)
                content = etree.tostring(root, encoding="UTF-8", xml_declaration=True)
            elif name == "xl/workbook.xml" or name.startswith("xl/worksheets/"):
                root = etree.fromstring(content)
                for node in list(root.iter()):
                    local_name = etree.QName(node).localname
                    if local_name == "AlternateContent" and any(
                        etree.QName(child).localname in PRIVATE_XML_NODES
                        for child in node.iterdescendants()
                    ):
                        node.getparent().remove(node)
                    elif local_name in PRIVATE_XML_NODES and node.getparent() is not None:
                        node.getparent().remove(node)
                    elif local_name == "pageSetup":
                        node.attrib.pop(REL_ID, None)
                content = etree.tostring(root, encoding="UTF-8", xml_declaration=True)
            target.writestr(ZipInfo(name), content, compress_type=ZIP_DEFLATED)


def verify_package(path):
    ns = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with ZipFile(path) as archive:
        for name in archive.namelist():
            require(WORKBOOK_PART.fullmatch(name), "工作簿包含未经许可的组件")
            if name.endswith(".rels"):
                for node in ET.fromstring(archive.read(name)):
                    target = node.get("Target", "")
                    require(
                        node.get("TargetMode") != "External"
                        and not target.startswith(("/", "\\"))
                        and ":" not in target
                        and not target.replace("../", "").startswith(PRIVATE_PART_PREFIXES)
                        and "printerSettings/" not in target,
                        "工作簿包含外部或私有关系",
                    )
            if name == "xl/workbook.xml" or (
                name.startswith("xl/worksheets/sheet") and name.endswith(".xml")
            ):
                nodes = ET.fromstring(archive.read(name))
                require(not nodes.findall(".//x:f", ns), "保存的工作簿含公式单元格")
                require(
                    all(node.tag.rsplit("}", 1)[-1] not in PRIVATE_XML_NODES for node in nodes.iter()),
                    "保存的工作簿含身份属性",
                )
                require(
                    all(REL_ID not in node.attrib for node in nodes.findall(".//x:pageSetup", ns)),
                    "工作表含打印机关系",
                )


def native_export(meta, accounts, staging):
    app = book = handle = None
    private_instance = False
    pythoncom.CoInitialize()
    try:
        existing_pids = set(win32process.EnumProcesses())
        app = win32com.client.DispatchEx("Excel.Application")
        _, pid = win32process.GetWindowThreadProcessId(app.Hwnd)
        require(pid not in existing_pids, "Excel 没有启动独立实例")
        private_instance = True
        handle = win32api.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        app.Visible = False
        app.DisplayAlerts = False
        app.EnableEvents = False
        app.AutomationSecurity = 3  # msoAutomationSecurityForceDisable
        book = app.Workbooks.Add(-4167)  # xlWBATWorksheet
        app.Calculation = 2  # xlCalculationSemiautomatic
        app.Iteration = True
        app.MaxIterations = 100
        app.MaxChange = 0.001
        expected = render_book(app, book, meta, accounts)
        book.CheckCompatibility = False
        raw = staging.with_name("native.xlsx")
        book.SaveAs(str(raw), FileFormat=51)
        book.Close(False)
        book = None
        scrub_package(raw, staging)
        verify_package(staging)
        book = app.Workbooks.Open(str(staging), UpdateLinks=0, ReadOnly=True, CorruptLoad=0)
        verify_book(app, book, expected)
    finally:
        try:
            if book is not None:
                book.Close(False)
        finally:
            book = None
            try:
                if private_instance:
                    app.Quit()
            finally:
                app = None
                gc.collect()
                pythoncom.CoUninitialize()
                if handle is not None:
                    try:
                        require(
                            win32event.WaitForSingleObject(handle, 10000) == 0,
                            "独立 Excel 实例未在关闭后退出",
                        )
                    finally:
                        handle.Close()


def main():
    parser = argparse.ArgumentParser(description="使用本机 Excel 导出并核验 Cockpit 账号评估面板")
    parser.add_argument("--input", required=True, type=Path, help="面板 JSON 快照")
    parser.add_argument("--output", required=True, type=Path, help="新的 .xlsx 报表路径")
    parser.add_argument("--include-identities", action="store_true", help="仅用于本次确认的本机身份导出")
    args = parser.parse_args()
    try:
        output = args.output.resolve()
        require(output.suffix.lower() == ".xlsx" and not output.exists(), "输出须为尚不存在的 .xlsx 文件")
        require(output.parent.is_dir(), "输出目录不存在")
        meta, accounts = read_snapshot(args.input, args.include_identities)
        with tempfile.TemporaryDirectory(prefix=".cockpit-excel-", dir=output.parent) as directory:
            staging = Path(directory) / "snapshot.xlsx"
            native_export(meta, accounts, staging)
            staging.rename(output)  # On Windows this fails if someone created the destination meanwhile.
    except json.JSONDecodeError:
        parser.exit(1, "导出失败：面板 JSON 格式无效。\n")
    except ValueError as exc:
        parser.exit(1, f"导出失败：{exc}\n")
    except (OSError, pythoncom.com_error, etree.XMLSyntaxError):
        parser.exit(1, "导出失败：无法读写文件或通过本机 Excel 重开核验。\n")
    print(
        json.dumps(
            {
                **{plan: len(rows) for plan, rows in accounts.items()},
                "excel_reopened": True,
                "excel_instance_exited": True,
            },
            ensure_ascii=True,
        )
    )


if __name__ == "__main__":
    main()
