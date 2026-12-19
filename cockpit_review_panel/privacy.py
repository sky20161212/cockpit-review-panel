"""本机匿名编号与字段投影。仅在 Windows 当前用户下解封本机记录。"""

import hmac, hashlib, re, secrets, zlib, copy, os
from pathlib import Path
import win32crypt

PREFIX = b"CPRV2\x00"


def seal(data):
    return PREFIX + win32crypt.CryptProtectData(
        zlib.compress(data, 6), "Cockpit Review", None, None, None, 1
    )


def unseal(data):
    if not data.startswith(PREFIX):
        return data
    return zlib.decompress(win32crypt.CryptUnprotectData(data[len(PREFIX) :], None, None, None, 1)[1])


def aliaser(root):
    path = Path(root) / "private-alias-v2.bin"
    if not path.exists():
        temp = path.with_name(path.name + "." + secrets.token_hex(6))
        temp.write_bytes(seal(secrets.token_bytes(32)))
        try:
            os.rename(temp, path)
        except FileExistsError:
            temp.unlink()
    seed = unseal(path.read_bytes())
    if len(seed) != 32:
        raise ValueError("匿名编号配置无效")
    return lambda name, kind="account": (
        hmac.new(seed, (kind + "|" + str(name)).encode("utf8"), hashlib.sha256).hexdigest()[:10].upper()
    )


def model_label(value, alias):
    if not value:
        return None
    if re.fullmatch(
        r"(?:gpt-(?:[0-9](?:\.[0-9]{1,2})?[a-z]?|image-[0-9](?:\.[0-9])?)(?:-(?:sol|astra|terra|codex|luna|fast|mini|nano|max|pro|chat|latest|preview|thinking|turbo|[0-9]{4}-[0-9]{2}-[0-9]{2}))*|o[1-9](?:-mini|-pro)?|codex-auto-review)",
        str(value),
    ):
        return value
    return "其他模型 " + alias(value, "model")


def effort_label(v):
    return (
        v
        if v
        in (
            None,
            "low",
            "medium",
            "high",
            "xhigh",
            "max",
            "ultra",
            "minimal",
            "none",
            "disabled",
            "auto",
            "fast",
            "default",
            "enabled",
            "persistent",
            "adaptive",
        )
        else "其他"
    )


def public_view(ctx, source):
    # Old reports also go through this projection. Never transfer raw account or workspace names.
    # Never pass newly introduced top-level or roster fields to a browser by default.
    fields = set(
        (
            "id at start since apiKeys route affinity enabled patch fairPatch idleGap rules "
            "coveragePatch floorPending rows service trend notes canApply locked diag model effort "
            "observed unique lifetimeStart epoch version criteria scopeText days models alerts sessionUsage "
            "demo written needsCheck planSha syncResult recovery"
        ).split()
    )
    row_fields = set(
        (
            "key plan spaceKey spaceKnown member paused auth tag suggest reason change status quotaCheck "
            "updated credits h w floor wfloor hr wr expires expiry eligible n ok fail cancel hits lifetime first hit "
            "recover median fixed fixedFail recentFail last days authState reliability quotaState confidence flags "
            "modelAlerts lastCleared lastAdded"
        ).split()
    )
    out = {k: copy.deepcopy(v) for k, v in source.items() if k in fields and k != "rows"}
    out["rows"] = [
        {k: copy.deepcopy(v) for k, v in row.items() if k in row_fields} for row in source["rows"]
    ]

    def only(data, names):
        return {k: data[k] for k in names.split() if k in data}

    day_fields = "start end complete n ok fail cancel hits"
    stats = "n ok fail cancel e503"
    for item in out["rows"]:
        if "days" in item:
            item["days"] = [only(day, day_fields) for day in item["days"]]
        if "modelAlerts" in item:
            item["modelAlerts"] = [only(a, "index period n fail e503") for a in item["modelAlerts"]]
        if item.get("status") not in ("available", "failed", "stale", "unavailable"):
            item["status"] = "unavailable"
        if type(item.get("credits")) not in (int, float):
            item["credits"] = None
    if "days" in out:
        out["days"] = [only(day, day_fields) for day in out["days"]]
    if "trend" in out:
        out["trend"] = [only(b, "t n ok fail cancel hits") for b in out["trend"]]
    if "models" in out:
        out["models"] = [only(g, "model effort accounts day recent") for g in out["models"]]
        for group in out["models"]:
            group["accounts"] = [only(a, "key day recent") for a in group["accounts"]]
            for part in [group, *group["accounts"]]:
                for period in ("day", "recent"):
                    part[period] = only(part[period], stats)
    for key, names in {
        "service": "n ok cancel fail hits outcomes",
        "alerts": "auth models expiring recovery",
        "recovery": "at source checked cleared stillRequired unverified pending",
        "syncResult": "changed remaining source previewId floorRaised floorPending reauthChecked reauthCleared reauthUnverified reauthPending reauthAdded",
        "sessionUsage": "total identified sessions recent windowMinutes",
        "criteria": "shortMin sampleMin normalMax allMax hitMax retestAt holdAt holdHit",
        "diag": "total observed fixedTotal fixedObserved fixedMissing fixedMissingOverloads lastMissing firstObserved",
        "observed": "n requests accounts success modelCovered differentResponse effortCovered effortChanged",
    }.items():
        if key in out:
            out[key] = only(out[key], names)
    if "fixedMissing" in out.get("diag", {}):
        out["diag"]["fixedMissing"] = only(
            out["diag"]["fixedMissing"],
            "n success cancel failed final503 median totalMedian nonzeroReason noOutput modelKnown different",
        )
    out["scopeText"] = f"全部订阅账号 · {len(out['rows'])} 个"
    alias = aliaser(ctx["HOME"])
    out["privacy"] = "anonymous-v2"
    mapping = {r["key"]: alias(r["key"]) for r in out["rows"]}
    ctx["need"](len(set(mapping.values())) == len(out["rows"]), "匿名编号冲突，已停止展示。")
    for field in ("errors", "overall"):
        out.pop(field, None)
    if "service" in out:
        out["service"]["outcomes"] = {
            k: v
            for k, v in out["service"].get("outcomes", {}).items()
            if k in ("failed", "cancelled", "recovered")
        }
    out["observed"] = {k: v for k, v in out.get("observed", {}).items() if isinstance(v, int)}
    out["model"] = model_label(out.get("model"), alias)
    out["effort"] = effort_label(out.get("effort"))
    if out.get("route") not in ["auto", "expiry_soon_first"]:
        out["route"] = "其他策略"
    if out.get("locked"):
        out["locked"] = "本轮标签预检未通过，请复核诊断覆盖或重新评估。"
    out["notes"] = [
        x
        for x in out.get("notes", [])
        if x
        in {
            "订阅日期读取未通过校验，本轮标为未知。",
            "本机未提供可核验的订阅日期，已标为未知。",
            "缺少唯一空间标识的 Team 账号按显示名称归类，详见空间页。",
            "同档首发有未保留的诊断，缺失部分不推断首发账号。",
            "部分本机额度读取失败，未计入初筛。",
        }
    ]
    if out.get("locked"):
        out["notes"].append(out["locked"])
    for model in out.get("models", []):
        model["model"] = model_label(model.get("model"), alias)
        model["effort"] = effort_label(model.get("effort"))
        for item in model["accounts"]:
            item["key"] = mapping[item["key"]]
    for row in out["rows"]:
        row["key"] = mapping[row["key"]]
        row["email"] = "账号 " + row["key"]
        row["spaceKey"] = alias(row.get("spaceKey") or row["key"], "workspace")
        row["space"] = "个人空间" if row["plan"] == "Plus" else "团队 " + row["spaceKey"]
        if row["plan"] not in ("Plus", "Team"):
            row["plan"] = "其他"
        for f in ("tag", "suggest"):
            if any(k not in ctx["LABELS"] for k in row[f].split("、")):
                row[f] = "未分级"
        reason = row.get("reason", "")
        trusted = {
            "同档失败率或短时首次满载与失败数达到暂缓线",
            "24 小时或 5 小时失败率达到复测线",
            "同档样本达标，失败率和首次满载率符合当前规则",
            "24 小时同档请求全部取消，尚无完成样本",
            "24 小时失败率达标，5 小时首发样本不足，未判定首次满载率",
            "样本充足但表现有波动",
            "上轮风险尚无新增同档成功证据",
            "当前不在服务或已暂停，缺少既定评估条件",
            "池外或暂停，保留既有评级",
            "等待专门的授权恢复核验",
            "保留原标签",
            "达到第一批确认版正常阈值",
            "达到第一批确认版复测阈值",
            "达到第一批确认版暂缓阈值",
        }
        if reason not in trusted and not re.fullmatch("无全模型样本或同档请求不足 [0-9]{1,4} 次", reason):
            row["reason"] = "依据本次授权及使用记录"
        if row.get("auth"):
            row["reason"] = "本机授权记录明确要求重新授权"
        for x in row.get("modelAlerts", []):
            group = out["models"][x["index"]]
            x["text"] = (
                f"{group['model'] or '未记录模型'} / {group['effort'] or '未记录档位'} · {x['period']} 失败 {x['fail']}/{x['n']}"
            )
        row["alertText"] = "；".join(row.get("flags", []) + [x["text"] for x in row.get("modelAlerts", [])])
    return out


def resolve(ctx, source, keys):
    ctx["need"](
        type(keys) is list
        and keys
        and len(keys) <= len(source["rows"])
        and all(type(k) is str and re.fullmatch("[0-9A-F]{10}", k) for k in keys)
        and len(keys) == len(set(keys)),
        "匿名选择无效或重复，请重新选择。",
    )
    alias = aliaser(ctx["HOME"])
    rev = {alias(r["key"]): r["key"] for r in source["rows"]}
    ctx["need"](len(rev) == len(source["rows"]) and set(keys) <= rev.keys(), "选择已失效，请重新加载。")
    return [rev[k] for k in keys]
