# -*- coding: utf-8 -*-
# backup-cockpit-members - 本地只读备份 Codex 导入账号、标签、成员、路由和额度下限，按白名单导出元数据并核验身份，不含凭据。
# 用法: python backup-cockpit-members.py --help
import argparse, json, datetime as dt, hashlib, subprocess
from pathlib import Path
from runpy import run_path


NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def capture(cli, cfg):
    """Whitelist non-secret account metadata only. No credentials, tokens or client payloads are exported."""
    load = run_path(str(Path(__file__).with_name("cockpit-api-service-stats.py")))["load_accounts"]
    accounts = load(cli, "codex", background=True)

    def members():
        raw = json.loads(
            subprocess.run(
                [cli, "api-service", "members", "--json"],
                capture_output=True,
                check=True,
                timeout=15,
                encoding="utf-8",
                creationflags=NO_WINDOW,
            ).stdout
        )
        return raw["members"] if isinstance(raw, dict) else raw

    rows = members()
    ids = {a.get("sourceAccountId") or a["accountId"]: a for a in rows}
    conf = json.loads(cfg.read_text(encoding="utf-8-sig"))
    if (
        len(ids) != len(rows)
        or not ids.keys() <= accounts.keys()
        or sorted(conf["accountIds"]) != sorted(a["accountId"] for a in rows)
    ):
        raise ValueError("Service identity mismatch")
    out = dict(
        at=dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(timespec="seconds"),
        routingStrategy=conf["routingStrategy"],
        gatewayMode=conf["gatewayMode"],
        enabled=conf["enabled"],
        order=conf["accountIds"],
        accounts=[],
    )
    for key, a in accounts.items():
        p = a["plan"].lower()
        p = (
            "Team"
            if p in ["team", "chatgptteamplan"]
            else "Plus"
            if p in ["plus", "chatgptplusplan"]
            else p.upper()
        )
        m = ids.get(key)
        mid = m["accountId"] if m else None
        vals = (conf.get("accountQuotaFloors") or {}).get(mid) or {}
        if not isinstance(vals, dict):
            vals = {"hourlyPercent": vals, "weeklyPercent": vals}
        out["accounts"].append(
            dict(
                id=key,
                email=a["email"] if p != "API_KEY" else "API Key 配置",
                plan=p,
                space=(a.get("name") or "未命名") if p == "Team" else p,
                tags=a.get("tags") or [],
                memberId=mid,
                mode=m["mode"] if m else None,
                paused=m["paused"] if m else None,
                hourly=int(vals.get("hourlyPercent") or 0) if m else None,
                weekly=int(vals.get("weeklyPercent") or 0) if m else None,
            )
        )
    if members() != rows:
        raise ValueError("Service changed while reading")
    return out


def main():
    parser = argparse.ArgumentParser(
        description="本地只读备份 Codex 导入账号、标签、成员、路由和额度下限，按白名单导出元数据并核验身份，不含凭据。"
    )
    parser.add_argument("--cli", default="cockpit-cli")
    parser.add_argument(
        "--config", type=Path, default=Path.home() / ".cockpit_tools" / "codex_local_access.json"
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    out = capture(args.cli, args.config)
    with args.output.open("x", encoding="utf-8") as fp:
        json.dump(out, fp, ensure_ascii=False, indent=2)
    assert json.loads(args.output.read_text(encoding="utf-8")) == out
    print(
        out["at"],
        len(out["accounts"]),
        len(out["order"]),
        out["routingStrategy"],
        sum((a["hourly"] or 0) >= 10 for a in out["accounts"]),
        hashlib.sha256(args.output.read_bytes()).hexdigest(),
    )


if __name__ == "__main__":
    main()
