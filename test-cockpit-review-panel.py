# -*- coding: utf-8 -*-
"""隔离 Chrome + Playwright 验收。可选 --review 再做只读复核，--excel 测试下载。不会发送标签写入。"""

import argparse, sys, os, subprocess as sp, json, contextlib, urllib.request, urllib.error, zipfile, re
from pathlib import Path
from runpy import run_path
from urllib.parse import urlsplit
from unittest.mock import patch
import tempfile

ROOT = Path(__file__).resolve().parent
APP = ROOT / "cockpit-review-panel.py"


def masked_browser(url):
    return url.split("#")[0]


def privacy_check(app):
    raw = app["read"](app["choose"]() / "panel.json")
    public = app["packet"](offline=True)["data"]
    serialized = json.dumps(public, ensure_ascii=False)
    assert not any(r["email"] and r["email"] in serialized for r in raw["rows"])
    assert not any(r["space"] in serialized for r in raw["rows"] if r["plan"] == "Team")
    assert not any(r["key"] in serialized for r in raw["rows"])
    assert "planSha" not in public and not public["canApply"]
    assert not re.search(r"codex_[0-9a-fA-F]{32}", serialized)
    shown = app["packet"](local=True)["data"]
    assert all(
        a["key"] == b["key"] and b["email"] == r["email"] and b["space"] == r["space"]
        for a, b, r in zip(public["rows"], shown["rows"], raw["rows"])
    )
    assert sum(r["n"] for r in raw["rows"]) == sum(g["day"]["n"] for g in raw["models"])
    assert sum(g["recent"]["n"] for g in raw["models"]) == raw["diag"]["total"]
    assert all(len(r["days"]) == 7 and r["days"][-1]["n"] == r["n"] for r in raw["rows"])
    assert len(app["PRIV"]["resolve"](app, raw, [public["rows"][0]["key"]])) == 1
    try:
        app["PRIV"]["resolve"](app, raw, [public["rows"][0]["key"]] * 2)
    except app["Problem"]:
        pass
    else:
        raise AssertionError("duplicate identifiers accepted")
    print("Local display, anonymous projection, identifier roundtrip, daily and per-model sums OK")


def verify_workbook(m, file):
    """Verify the saved anonymous workbook for the current snapshot without displaying account data."""
    import xml.etree.ElementTree as ET, collections

    p = m["choose"]()
    d = m["read"](p / "panel.json")
    raw = m["read"](p / "before.json")
    v = m["packet"](offline=True)["data"]
    assert file.suffix.lower() == ".xlsx"
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"

    def data(f):
        root = ET.fromstring(z.read("xl/worksheets/sheet" + str(f) + ".xml"))
        out = {}
        for c in root.iter(ns + "c"):
            val = c.find(ns + "v")
            if val is None:
                continue
            out[c.attrib["r"]] = strings[int(val.text)] if c.attrib.get("t") == "s" else val.text
        return out

    with zipfile.ZipFile(file) as z:
        assert z.testzip() is None and not any(
            n.startswith(("docProps/", "xl/externalLinks/", "xl/connections", "xl/vba"))
            for n in z.namelist()
        )
        txt = " ".join(
            z.read(n).decode("utf-8", "ignore") for n in z.namelist() if n.endswith((".xml", ".rels"))
        )
        for content in [txt]:
            assert not any(r["email"] in content for r in d["rows"] if r["email"])
            assert not any(r["space"] in content for r in d["rows"] if r["plan"] == "Team" and r["space"])
            assert not any(r["key"] in content for r in d["rows"])
            assert not any(a["id"] in content for a in raw["accounts"] if len(a["id"]) > 10)
            assert not re.search(
                r"codex_[0-9a-fA-F]{32}|[A-Za-z0-9+.\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}|sk-[A-Za-z0-9_-]{20,}",
                content,
            )
            assert os.environ["USERPROFILE"].lower() not in content.lower()
            assert all(r["key"] in content for r in v["rows"])
        assert len([n for n in z.namelist() if re.fullmatch("xl/worksheets/sheet[0-9]+.xml", n)]) == 7
        strings = [
            "".join(t.text or "" for t in s.iter(ns + "t"))
            for s in ET.fromstring(z.read("xl/sharedStrings.xml"))
        ]
        summary = data(1)
        assert summary["B34"] == "近 5 小时覆盖"
        five = collections.Counter()
        for group in v["models"]:
            for a in group["accounts"]:
                five[a["key"]] += a["recent"]["n"]
        for col, kind in zip("CDE", ("Plus", "Team", "all")):
            members = [r for r in v["rows"] if r["member"] and (kind == "all" or r["plan"] == kind)]
            used = sum(five[r["key"]] > 0 for r in members)
            idle = sum(r["eligible"] and r["h"] == 100 and five[r["key"]] == 0 for r in members)
            lower = sum(r["status"] == "available" and r["h"] is not None and r["h"] < 100 for r in members)
            assert [int(summary[col + str(i)]) for i in range(35, 39)] == [
                used,
                len(members) - used,
                idle,
                lower,
            ]
        for ix, plan in [(4, "Plus"), (5, "Team")]:
            table = data(ix)
            hdr = {val: k[:-1] for k, val in table.items() if re.fullmatch("[A-Z]+7", k)}
            expected = {r["key"]: r for r in v["rows"] if r["plan"] == plan}
            for n in range(8, 8 + len(expected)):
                get = lambda col: table.get(hdr[col] + str(n))
                key = get("账号编号")
                r = expected[key]
                assert int(get("5 小时全模型请求")) == five[key]
                assert (get("5 小时使用情况") == "满额未用") == bool(
                    r["eligible"] and r["h"] == 100 and five[key] == 0
                )
                if r["status"] == "available" and r["h"] is not None and r["w"] is not None:
                    assert abs(float(get("双窗口较低余额")) * 100 - min(r["h"], r["w"])) < 1e-6
            print(plan, len(expected), "verified")
        print("7 tabs, no identities, identifiers are consistent, numbers verified.")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--deps", type=Path)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--review", action="store_true")
    p.add_argument("--excel", action="store_true")
    p.add_argument("--offline", type=Path)
    p.add_argument("--workbook", type=Path, help="核对当前快照的匿名全量 Excel 文件")
    p.add_argument("--windowless", action="store_true")
    args = p.parse_args()
    if args.deps:
        sys.path.insert(0, str(args.deps.resolve()))
    from playwright.sync_api import sync_playwright

    args.out.mkdir(exist_ok=True, parents=True)
    app = run_path(str(APP))
    before = app["roster"]()
    privacy_check(app)
    if args.workbook:
        verify_workbook(app, args.workbook)
    exe = Path(sys.executable).with_name("pythonw.exe") if args.windowless else sys.executable
    proc = sp.Popen(
        [exe, APP, "serve", "--no-open"],
        stdout=sp.PIPE,
        stderr=sp.PIPE,
        encoding="utf8",
        env={**os.environ, "PYTHONUTF8": "1"},
        creationflags=sp.CREATE_NO_WINDOW,
    )
    try:
        url = proc.stdout.readline().strip()
        assert url.startswith("http://127.0.0.1:"), "local service failed to start"
        origin = url.split("/#")[0]

        def denied(headers):
            try:
                urllib.request.urlopen(
                    urllib.request.Request(origin + "/api", data=b'{"act":"load"}', headers=headers),
                    timeout=3,
                )
            except urllib.error.HTTPError as e:
                assert e.code == 403
                return
            raise AssertionError("unauthenticated access")

        denied({"Content-Type": "application/json", "Origin": origin})
        denied(
            {
                "Content-Type": "application/json",
                "Origin": "http://invalid.test",
                "X-Panel": url.split("#")[1],
            }
        )
        assert b'planSha":' not in urllib.request.urlopen(origin).read()
        print("Unauthenticated and foreign origins denied")
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(viewport={"width": 1450, "height": 1000}, accept_downloads=True)
            errors = []
            external = []
            writes = []
            simulated_sync = []
            page.on("pageerror", lambda e: errors.append(type(e).__name__ + ":" + str(e)[:85]))

            def guard(route):
                r = route.request
                if r.url.startswith(origin + "/"):
                    if r.method == "POST" and r.post_data_json.get("act") == "reviewSync":
                        simulated_sync.append(r.post_data_json)
                        route.fulfill(
                            status=400,
                            content_type="application/json",
                            body=json.dumps({"error": "模拟同步已拦截"}),
                        )
                        return
                    if r.method == "POST" and r.post_data_json.get("act") in (
                        "apply",
                        "rollback",
                        "criteria",
                        "schedule",
                    ):
                        writes.append(1)
                        route.abort()
                        return
                    route.continue_()
                    return
                if r.url.startswith(("file:", "data:")):
                    route.continue_()
                    return
                external.append(1)
                route.abort()

            page.route("**/*", guard)
            page.set_default_timeout(17000)

            def click(key):
                page.locator('[data-act="' + key + '"]').first.click()

            def shot(name):
                assert page.evaluate("offline || !show")
                page.screenshot(path=str(args.out / (name + ".png")))

            def assert_fit():
                w = page.evaluate("document.documentElement.scrollWidth-innerWidth")
                assert w <= 1, ("overflow", w)

            page.goto(url)
            page.locator("#plot svg").wait_for()
            assert page.evaluate("!show && d.privacy==='anonymous-v2' && !env.writesEnabled")
            click("eye")
            page.wait_for_function("()=>show&&d.privacy==='local-confirmed'")
            click("eye")
            page.wait_for_function(
                "()=>!show&&d.privacy==='anonymous-v2'&&rs.every(r=>!r.email.includes('@'))"
            )
            assert "只读" in page.locator('[data-act="review"]').first.inner_text()
            assert not page.locator('[data-act="reviewSync"]').count()
            if args.review:
                click("review")
                page.wait_for_function(
                    "()=>!working && document.getElementById('toast').textContent.includes('完成只读')",
                    timeout=120000,
                )
            snapshot = app["read"](app["choose"]() / "panel.json")
            rows = snapshot["rows"]
            assert int(page.locator("#total").inner_text()) == len(rows)
            assert_fit()
            shot("home")
            click("range:7")
            page.locator(".barChart button").first.wait_for()
            assert page.locator(".barChart button").count() == 7
            click("range:3")
            assert page.locator(".barChart button").count() == 3
            click("range:1")
            page.locator("#plot svg").wait_for()
            click("nav:models")
            page.locator("#modelCompare").wait_for()
            assert_fit()
            shot("models")
            click("period:day")
            page.locator("#issues").check()
            click("nav:auth")
            assert_fit()
            page.wait_for_function(
                "()=>document.getElementById('liveRecovery')?.innerText.includes('本机检查')"
            )
            assert app["recovery_probe"]("old") == dict(newer=True)
            probe = app["recovery_probe"](snapshot["id"])
            assert probe["available"] and probe["checked"] == sum(
                "需要重新授权" in r["tag"].split("、") for r in rows
            )
            assert set(probe["changed"] + probe["candidates"]) <= {
                r["key"] for r in app["packet"](offline=True)["data"]["rows"]
            }
            page.wait_for_function(
                "()=>!document.getElementById('detectionStatus').innerText.includes('核对定时计划中')"
            )
            assert not page.locator('[data-act="checkRecovery"]').count()
            if app["safe_status"]().get("syncLabels"):
                assert "自动检测" in page.locator("#detectionStatus").inner_text()
            page.locator("#toast").evaluate("(element)=>element.hidden=true")
            shot("auth")
            # Local state changes are displayed as hints. They must never submit a synchronization.
            if page.evaluate("rs.some(needsAttention)"):
                page.evaluate("""async()=>{
                    const saved=api
                    try {
                        api=async (act,args)=>act==='recoveryProbe'?{available:true,checked:1,changed:[rs.find(needsAttention).key],candidates:[]}:saved(act,args)
                        await probeRecovery()
                        document.querySelector('[data-act="probeChanges"]').click()
                        await new Promise(resolve=>setTimeout(resolve,80))
                    } finally {api=saved}
                }""")
                assert int(page.locator("#total").inner_text()) == 1 and not simulated_sync
                click("reset")
            if snapshot.get("recovery"):
                rec = snapshot["recovery"]
                assert rec["at"] in page.locator("#recoveryResult").inner_text()
                assert rec["checked"] == sum(
                    rec[k] for k in ("cleared", "stillRequired", "unverified", "pending")
                )
                for group, flag in [("cleared", "lastCleared"), ("newAuth", "lastAdded"), ("auth", "auth")]:
                    expected = sum(bool(r.get(flag)) for r in app["packet"](offline=True)["data"]["rows"])
                    if expected:
                        click("authFilter:" + group)
                        assert int(page.locator("#total").inner_text()) == expected
                        assert page.evaluate("flag=>filterRows().every(r=>!!r[flag])", flag)
                    else:
                        assert page.locator('[data-act="authFilter:' + group + '"]').is_disabled()
            assert not simulated_sync
            print("Read-only recovery checks and filters OK")
            click("nav:settings")
            page.locator("#hours").wait_for()
            assert_fit()
            shot("settings")
            page.locator("#rule-sampleMin").fill("55")
            click("rulePreview")
            page.locator("dialog[open]").wait_for()
            click("close")
            if not page.locator("#hours").is_disabled():
                if page.locator("#hours").input_value() != "0":
                    initial = page.locator("#syncScheduled").is_checked()
                    assert initial == bool(app["safe_status"]().get("syncLabels"))
                    assert page.locator("#syncScheduled").is_disabled()
                page.locator("#hours").select_option(
                    "6" if page.locator("#hours").input_value() == "3" else "3"
                )
                click("schedulePreview")
                page.locator("dialog[open]").wait_for()
                click("close")
            click("nav:home")
            click("metric:hits")
            click("metric:fail")
            click("metric:n")
            click("filter:auth")
            assert int(page.locator("#total").inner_text()) == sum(r["auth"] for r in rows)
            click("reset")
            page.locator('[data-select="plan"]').select_option("Team")
            assert int(page.locator("#total").inner_text()) == sum(r["plan"] == "Team" for r in rows)
            page.locator("#search").fill("xxx.no-account-present")
            assert page.locator("#total").inner_text() == "0"
            page.locator("#search").fill("")
            click("selectAll")
            assert page.evaluate("selected.size") == sum(r["plan"] == "Team" for r in rows)
            click("clearSel")
            assert page.evaluate("selected.size") == 0
            page.locator("input[data-key]").first.check()
            click("subset")
            assert page.locator("[name=scope]:checked").input_value() == "selected"
            assert not page.locator("#privateExport").is_checked()
            page.locator("#privateExport").check()
            click("close")
            click("subset")
            assert not page.locator("#privateExport").is_checked()
            click("close")
            click("reset")
            click("sort:expires")
            if page.locator('[data-act="next"]:enabled').count():
                click("next")
                click("prev")
            page.locator(".account").first.click()
            page.locator("dialog[open]").wait_for()
            click("close")
            click("nav:spaces")
            assert_fit()
            shot("spaces")
            click("nav:route")
            assert_fit()
            shot("routing")
            if snapshot.get("sessionUsage"):
                v = snapshot["sessionUsage"]
                assert 0 <= v["recent"] <= v["identified"] <= v["total"]
                assert "请求分布" in page.locator("#main").inner_text()
                if v["identified"]:
                    assert "可识别会话" in page.locator("#main").inner_text()
                if any(r["eligible"] for r in rows):
                    assert "满额闲置账号的可选范围" in page.locator("#main").inner_text()
                    top = max(min(r["w"], r["h"]) for r in rows if r["eligible"])
                    candidates = {
                        x["key"]
                        for group in snapshot["models"]
                        for x in group["accounts"]
                        if x["recent"]["n"]
                    }
                    for gap in (0, 5, 15):
                        label = "低 " + str(gap) + " 个百分点以内" if gap else "与最高值相同"
                        batch = page.locator("tr").filter(has=page.get_by_text(label, exact=True))
                        expected = sum(
                            bool(
                                r["eligible"]
                                and r["h"] == 100
                                and r["key"] not in candidates
                                and r["w"] > 10
                                and r["w"] >= top - gap
                            )
                            for r in rows
                        )
                        assert int(batch.locator("td").last.inner_text()) == expected
            if snapshot.get("idleGap") == 15 and snapshot["route"] == "auto":
                assert "15 个百分点内 · 近期未用 → 临期" in page.locator("#main").inner_text()
                assert (
                    "已启用"
                    in page.locator("tr")
                    .filter(has=page.get_by_text("低 15 个百分点以内", exact=True))
                    .inner_text()
                )
            if snapshot.get("coveragePatch") and snapshot["route"] == "auto":
                body = page.locator("#main").inner_text()
                assert "满额未用 → 最久未用 → 临期" in body and "五小时下限 ≥ 20%" in body
                assert snapshot["floorPending"] == sum(
                    r["member"] and (r.get("floor") or 0) < 20 for r in rows
                )
            elif snapshot.get("fairPatch"):
                assert "近期未用 → 临期" in page.locator("#main").inner_text()
            assignments = {
                x["key"] for group in snapshot["models"] for x in group["accounts"] if x["recent"]["n"]
            }
            counts = {
                "traffic5": sum(r["member"] and r["key"] in assignments for r in rows),
                "unused5": sum(r["member"] and r["key"] not in assignments for r in rows),
                "idle5": sum(r["eligible"] and r["h"] == 100 and r["key"] not in assignments for r in rows),
            }
            for k, n in counts.items():
                click("filter:" + k)
                assert int(page.locator("#total").inner_text()) == n
                click("nav:route")
            for plan in ("Plus", "Team"):
                click("idlePlan:" + plan)
                assert int(page.locator("#total").inner_text()) == sum(
                    r["eligible"] and r["h"] == 100 and r["plan"] == plan and r["key"] not in assignments
                    for r in rows
                )
                click("nav:route")
            print("All-model five-hour coverage, plan and membership filters OK")
            click("nav:labels")
            assert_fit()
            shot("labels")
            click("journal")
            page.locator("dialog[open]").wait_for()
            click("close")
            if page.locator('[data-act="confirm"]').count():
                assert page.locator('[data-act="confirm"]').is_disabled()
                page.locator("input[data-key]:enabled").first.check()
                click("confirm")
                assert page.locator("#approve").is_disabled()
                page.locator("#consent").check()
                assert page.locator("#approve").is_enabled()
                click("close")
                print("Label confirmation checked and cancelled")
            click("nav:history")
            assert_fit()
            shot("history")
            if len(page.locator('[data-act^="history:"]').all()) > 1:
                page.locator('[data-act^="history:"]').last.click()
                page.locator('[data-act="latest"]').wait_for()
                click("nav:labels")
                assert not page.locator('[data-act="confirm"]').count()
                click("latest")
            click("nav:home")
            if args.excel:
                click("nav:accounts")
                page.locator('[data-select="plan"]').select_option("Team")
                page.locator("input[data-key]").first.check()
                click("export")
                assert page.locator("[name=scope]:checked").input_value() == "selected"
                with page.expect_download(timeout=150000) as event:
                    click("doExport")
                saved = event.value.path()
                with zipfile.ZipFile(saved) as z:
                    assert z.testzip() is None and "xl/worksheets/sheet5.xml" in z.namelist()
                with zipfile.ZipFile(saved) as z:
                    assert "xl/worksheets/sheet7.xml" in z.namelist()
                    txt = b"".join(z.read(n) for n in z.namelist() if n.endswith(".xml")).decode(
                        "utf-8", "ignore"
                    )
                    assert not any(r["email"] and r["email"] in txt for r in rows)
                    assert not any(r["space"] in txt for r in rows if r["plan"] == "Team")
                    assert not any(r["key"] in txt for r in rows)
                    assert not any(k.startswith("docProps/") for k in z.namelist())
                    assert len([r for r in app["packet"]()["data"]["rows"] if r["key"] in txt]) == 1
                print("Anonymous one-account Excel browser download OK")
                click("nav:home")
            page.set_viewport_size({"width": 390, "height": 844})
            assert_fit()
            shot("phone")
            for section in [
                "accounts",
                "models",
                "auth",
                "spaces",
                "route",
                "labels",
                "history",
                "settings",
            ]:
                click("nav:" + section)
                assert_fit()
            if args.offline:
                text = args.offline.read_text(encoding="utf8")
                assert not re.search(r"codex_[0-9a-fA-F]{32}", text)
                assert not any(r["email"] and r["email"] in text for r in rows)
                assert not any(r["space"] and r["space"] in text for r in rows if r["plan"] == "Team")
                assert not any(r["key"] in text for r in rows)
                assert not any(a["id"] in text for a in before["accounts"] if len(a["id"]) >= 12)
                assert 'planSha":' not in text and os.environ["USERPROFILE"].lower() not in text.lower()
                page.goto(args.offline.resolve().as_uri())
                page.locator("#plot svg").wait_for()
                assert_fit()
                assert not page.locator('[data-act="reviewSync"]').count()
                click("nav:auth")
                assert not page.locator('[data-act="checkRecovery"]').count()
                assert_fit()
                assert not page.locator("#liveRecovery").count()
                assert not page.locator('[data-act="review"]').count()
                click("nav:labels")
                assert not page.locator('[data-act="confirm"]').count()
                print("Offline redaction and controls OK")
            assert not writes and not errors and not external, (errors, len(external), len(writes))
            browser.close()
            print("Browser navigation, layout, search, details, filters and history OK")
        assert app["same"](before, app["roster"]()), "roster or policy changed"
        print("Roster, tags, routing and floors unchanged")
    finally:
        proc.terminate()
        proc.wait(timeout=10)


if __name__ == "__main__":
    main()
