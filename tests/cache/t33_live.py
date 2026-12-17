"""T-0033 checks against the REAL platform (tests/cache/t33_platform.py), real Chromium.

  proxy     test_proxy_segments: raw HTTP to the platform's UI API proxy; the test App
            records the raw path + query of every /api/ request it receives.
  inactive  test_inactive_user_has_no_session: valid session rows, `users.is_active`
            flipped directly in the real Postgres auth DB.
  inert     browser_payloads_inert / browser_negative_control: P (tests/cache/t33_platform.py
            P(tag)) in every listed field; the page is driven through each view and
            window.__pwned / window.__hit_<tag> are read after each step.
  works     browser_still_works: every listed interaction, plain data.

Usage: ENV=dev SRC=<src dir> python tests/cache/t33_live.py <tag> <check>...
  SRC  code under test (default: src of this checkout); its templates/ must be next to it.
Prints one `RESULT <check> <json>` line per check (the runner judges it) and the details.
"""
import http.client
import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import t33_platform as T  # noqa: E402
from t33_platform import P  # noqa: E402

if os.environ.get("ENV", "dev") != "dev":
    print(f"ENV={os.environ['ENV']} refused (dev only)", file=sys.stderr)
    sys.exit(2)


def say(ok, msg):
    print(f"    {'ok  ' if ok else 'FAIL'} {msg}")
    return bool(ok)


def result(check, **data):
    print(f"RESULT {check} {json.dumps(data, sort_keys=True)}")


# -- test_proxy_segments ----------------------------------------------------------------

def raw_get(p, path, session):
    c = http.client.HTTPConnection("127.0.0.1", p.port, timeout=30)
    c.request("GET", path, headers={"Cookie": f"{T.COOKIE}={session}"})
    r = c.getresponse()
    body = r.read()
    c.close()
    return r.status, body


def check_proxy(p):
    print("  test_proxy_segments")
    sess = p.admin.cookies[T.COOKIE]
    base = f"/api/apps/{p.ids['t33_payload']}/ui"
    refused = ["/..", "/.", "/%2E%2E", "/%2e%2e", "/%2e", "/.%2E", "/%2E.", "/%2E%2E/items",
               "/items/..", "/items/.", "/items/%2E%2E", "/items/%2e", "/items/.%2e"]
    want = {"/a%3Fb=1": [("/api/a%3Fb=1", ""), ("/api/a%3Fb%3D1", "")],
            "/a%3Fb%3D1": [("/api/a%3Fb=1", ""), ("/api/a%3Fb%3D1", "")],
            "/items/x%20y": [("/api/items/x%20y", "")],
            "/a%23b": [("/api/a%23b", "")],
            "/items": [("/api/items", "")],
            "/items/1": [("/api/items/1", "")],
            "/items/plain-id_9": [("/api/items/plain-id_9", "")]}
    seen = {}
    ok = True
    for suffix in refused + list(want):
        p.app_call("t33_payload", "DELETE", "/_t33/requests")
        status, body = raw_get(p, base + suffix, sess)
        got = [(r["raw_path"], r["query"]) for r in p.app_call("t33_payload", "GET", "/_t33/requests").json()]
        seen[suffix] = {"status": status, "app_received": got}
        if suffix in refused:
            ok &= say(status == 404 and got == [], f"GET ui{suffix}: {status}, App received {got or 'nothing'}")
        else:
            good = len(got) == 1 and got[0] in want[suffix]
            ok &= say(good, f"GET ui{suffix}: {status}, App received {got} (want one of {want[suffix]})")
    result("proxy", ok=ok, seen=seen)


# -- test_inactive_user_has_no_session --------------------------------------------------

def check_inactive(p):
    print("  test_inactive_user_has_no_session (real Postgres, auth DB " + p.db + ")")
    p.user("t33inact")
    p.user("t33su2", superuser=True)
    r = p.admin.post("/api/auth/roles/t33_payload", json={"role": "full", "user_id": str(
        p.sql("SELECT id FROM users WHERE username='t33inact'")[0][0])})
    ok = say(r.status_code == 200, f"role full on t33_payload granted to t33inact: {r.status_code}")
    u, su = p.client(p.login("t33inact")), p.client(p.login("t33su2"))
    pid = p.ids["t33_payload"]

    def probe(c):
        out = {}
        for path in ("/api/apps", f"/api/apps/{pid}", "/api/system/metrics"):
            r = c.get(path)
            out[path] = (r.status_code, "t33_payload" in r.text)
        return out

    def active(name, value):
        p.sql("UPDATE users SET is_active = %s WHERE username = %s", (value, name))

    def sessions(name):
        return p.sql("SELECT count(*) FROM sessions s JOIN users u ON u.id = s.user_id "
                     "WHERE u.username = %s AND s.expires_at > NOW()", (name,))[0][0]

    data = {}
    for name, c, sup in (("t33inact", u, False), ("t33su2", su, True)):
        before = probe(c)
        active(name, False)
        rows = sessions(name)
        during = probe(c)
        active(name, True)
        after = probe(c)
        data[name] = {"before": before, "inactive": during, "valid_session_rows_while_inactive": rows, "after": after}
        ok &= say(before["/api/apps"] == (200, True), f"{name} active: GET /api/apps {before['/api/apps']}")
        ok &= say(rows >= 1, f"{name}: {rows} valid session row(s) while is_active=false (set directly in the DB)")
        for path, (st, leak) in during.items():
            if path == "/api/system/metrics" and not sup:
                continue
            ok &= say(st in (401, 403) and not leak, f"{name} inactive: GET {path} -> {st}, App data {'LEAKED' if leak else 'absent'}")
        if sup:
            ok &= say(before["/api/system/metrics"][0] == 200 and after["/api/system/metrics"][0] == 200,
                      f"{name} superuser-only /api/system/metrics active before/after: "
                      f"{before['/api/system/metrics'][0]}/{after['/api/system/metrics'][0]}")
        ok &= say(after["/api/apps"] == (200, True), f"{name} active again: GET /api/apps {after['/api/apps']}")
    result("inactive", ok=ok, data=data)


# -- browser ------------------------------------------------------------------------------

class Browser:
    def __init__(self, p, pw):
        self.p = p
        self.b = pw.chromium.launch()
        self.ctx = self.b.new_context(base_url=p.base)
        self.ctx.grant_permissions(["clipboard-read", "clipboard-write"], origin=p.base)
        self.page = self.ctx.new_page()
        self.step = "login"
        self.console, self.xreq, self.dialogs = [], [], []
        self.dialog_policy = "accept"
        pg = self.page
        pg.on("console", lambda m: m.type == "error" and self.console.append(
            {"step": self.step, "text": m.text, "url": (m.location or {}).get("url", "")}))
        pg.on("pageerror", lambda e: self.console.append({"step": self.step, "text": f"pageerror: {e}", "url": ""}))
        pg.on("request", lambda r: re.match(r"https?://[^/]+/x(\?|$)", r.url) and self.xreq.append(self.step))
        pg.on("dialog", self._dialog)
        pg.set_default_timeout(15000)
        pg.goto("/auth/login")
        pg.fill("#username", "t33admin")
        pg.fill("#code", "123456")
        pg.click("button[type=submit]")
        pg.wait_for_url(re.compile(r"/dashboard"))
        pg.wait_for_selector("#hh-service-grid .hh-card")
        pg.wait_for_function("document.querySelectorAll('#hh-recent-activity li').length >= 2")

    def _dialog(self, d):
        self.dialogs.append({"step": self.step, "type": d.type, "message": d.message})
        d.accept() if self.dialog_policy == "accept" else d.dismiss()

    def close(self):
        self.b.close()

    def tile(self, name):
        return self.page.locator("#hh-service-grid .hh-card, #hh-streamlit-grid .hh-card").filter(
            has=self.page.locator("h5", has_text=name)).first

    def text(self, sel):
        return self.page.locator(sel).first.text_content() or ""

    def hide(self, modal_id):
        """Close a Bootstrap modal (a hide() during its fade-in transition is ignored: retry)."""
        for _ in range(10):
            self.page.wait_for_timeout(400)
            self.page.evaluate(f"bootstrap.Modal.getInstance(document.getElementById('{modal_id}'))?.hide()")
            try:
                self.page.wait_for_function(
                    f"getComputedStyle(document.getElementById('{modal_id}')).display === 'none' "
                    "&& !document.querySelector('.modal-backdrop')", timeout=2000)
                return
            except Exception:
                continue
        raise AssertionError(f"modal {modal_id} did not close")

    def hide_all(self):
        """After a failed step: close whatever modal it left open, so the next step can run."""
        for m in self.page.evaluate("[...document.querySelectorAll('.modal.show')].map(m => m.id)"):
            try:
                self.hide(m)
            except Exception:
                pass

    def pwn_state(self):
        return self.page.evaluate("""() => ({pwned: window.__pwned === undefined ? null : window.__pwned,
            hits: Object.keys(window).filter(k => k.startsWith('__hit_')).map(k => k.slice(6)).sort(),
            imgs: document.querySelectorAll('img[src="x"]').length})""")


def title(key):
    return key.replace("_", " ").title()  # ui_renderer's header/label transform (Python)


def check_inert(p, pw):
    print("  browser_payloads_inert / browser_negative_control (real Chromium)")
    br = Browser(p, pw)
    pg = br.page
    steps, literal = [], {}
    seen_hits = set()

    def step(name, fn, lits=()):
        br.step = name
        err = None
        got_text = ""
        try:
            got_text = fn() or ""
        except Exception as e:  # noqa: BLE001 - record and continue: the old page may break
            err = f"{type(e).__name__}: {str(e).splitlines()[0][:200]}"
            br.hide_all()
        pg.wait_for_timeout(800)  # an <img src=x> error event needs a round trip
        st = br.pwn_state()
        new = sorted(set(st["hits"]) - seen_hits)
        seen_hits.update(st["hits"])
        lit = {tag: (want in got_text) for tag, want in lits}
        literal.update({f"{name}:{k}": v for k, v in lit.items()})
        steps.append({"step": name, "error": err, "new_hits": new, "pwned": st["pwned"], "img_src_x": st["imgs"],
                      "literal": lit, "text_head": " ".join(got_text.split())[:160]})
        print(f"    step {name:<12} new hits {new or '-'}  img[src=x] {st['imgs']}  "
              f"literal {sum(lit.values())}/{len(lit)}{'  ERROR ' + err if err else ''}")
        if not lits and got_text:
            print(f"      shown: {' '.join(got_text.split())[:160]}")

    def load():
        return (br.tile("t33_payload").text_content() + br.tile("t33_bad").text_content()
                + br.text("#hh-recent-activity"))
    step("load", load, [("desc", P("desc")), ("version", P("version")), ("err", P("err")),
                        ("sender_load", P("sender_load")), ("msg_load", P("msg_load"))])

    def ws():
        n = pg.locator("#hh-recent-activity li").count()
        assert p.app_call("t33_payload", "GET", "/_t33/emit?which=ws").status_code == 200
        pg.wait_for_function(f"document.querySelectorAll('#hh-recent-activity li').length > {n}")
        return br.text("#hh-recent-activity li")
    step("ws", ws, [("sender_ws", P("sender_ws")), ("msg_ws", P("msg_ws"))])

    def details():
        br.tile("t33_payload").get_by_role("button", name="Details").click()
        pg.wait_for_function("document.getElementById('appDetailsContent').textContent.includes('App Information')")
        t = br.text("#appDetailsContent")
        br.hide("appDetailsModal")
        return t
    step("details", details, [("desc", P("desc")), ("version", P("version")), ("tool", P("tool")),
                              ("stream", P("stream"))])

    def applog():
        br.tile("t33_payload").get_by_role("button", name="View Logs").click()
        pg.wait_for_function("!document.getElementById('logContent').textContent.includes('Loading logs')")
        t = br.text("#logContent")
        br.hide("logViewerModal")
        return t
    step("applog", applog, [("applog", P("applog"))])

    def platlog():
        r = p.admin.post(f"/api/apps/{p.ids['t33_bad2']}/process/start")
        assert r.status_code == 500, r.status_code
        pg.get_by_role("button", name="Latarnia Logs").click()
        pg.wait_for_function("!document.getElementById('logContent').textContent.includes('Loading logs')")
        t = br.text("#logContent")
        br.hide("logViewerModal")
        return t
    step("platlog", platlog, [("platlog", P("platlog"))])

    def viewui():
        br.tile("t33_payload").get_by_role("button", name="View UI").click()
        pg.wait_for_selector("#serviceUIList")
        return br.text("#serviceUINav") + br.text("#serviceUIContent")
    step("viewui", viewui, [("res2", P("res2", False)), ("res", P("res")), ("itemid", P("itemid")),
                            ("key", title(P("key"))), ("val", P("val")), ("itemid2", P("itemid2", False))])

    def rows():
        return pg.locator("#serviceUIList tbody tr")

    def detail2():
        row = next((rows().nth(i) for i in range(rows().count())
                    if rows().nth(i).get_attribute("data-item-id") == P("itemid2", False)), None)
        if row is None:
            print("    (no row whose data-item-id is the second id: clicking the second row)")
            row = rows().nth(1)
        row.click()
        pg.wait_for_function("!document.getElementById('serviceUIDetailContent').textContent.includes('Loading')")
        t = br.text("#serviceUIDetailContent")
        pg.get_by_role("button", name="Back to list").click()
        return t
    step("detail", detail2, [("itemid2", P("itemid2", False)), ("dkey", title(P("dkey"))), ("dval", P("dval")),
                             ("dlist", P("dlist")), ("dnkey", title(P("dnkey"))), ("dnval", P("dnval"))])

    def detail_slash():
        rows().nth(0).click()
        pg.wait_for_function("!document.getElementById('serviceUIDetailContent').textContent.includes('Loading')")
        t = br.text("#serviceUIDetailContent")
        pg.get_by_role("button", name="Back to list").click()
        return t
    step("detail_P_id", detail_slash)

    def tab(i):
        def go():
            pg.locator("#serviceUINav button").nth(i).click()
            pg.wait_for_function("!document.querySelector('#serviceUIContent .spinner-border')")
            return br.text("#serviceUIContent")
        return go
    step("tab_res2", tab(1), [("res2", P("res2", False)), ("res2val", P("res2val"))])
    step("tab_res", tab(2), [("res", P("res"))])

    def close_ui():
        br.hide("serviceUIModal")
    step("close_ui", close_ui)

    def token():
        pg.locator("#hh-api-tokens-btn").click()
        pg.wait_for_selector("#apiTokensModal", state="visible")
        pg.fill("#hh-token-label", P("label"))
        pg.locator("#hh-token-generate").click()
        pg.wait_for_selector("#hh-token-result", state="visible")
        pg.wait_for_function("document.querySelectorAll('#hh-tokens-list tbody tr').length >= 1")
        t = br.text("#hh-tokens-list")
        br.hide("apiTokensModal")
        return t
    step("token_label", token, [("label", P("label"))])

    def refresh():
        pg.locator("#hh-refresh-all").click()
        pg.wait_for_timeout(1500)
        return (br.tile("t33_payload").text_content() + br.tile("t33_bad2").text_content()
                + br.text("#hh-recent-activity"))
    step("refresh_all", refresh, [("desc", P("desc")), ("platlog", P("platlog")), ("msg_ws", P("msg_ws")),
                                  ("msg_load", P("msg_load"))])

    final = br.pwn_state()
    console = br.console
    br.close()
    print(f"    final: window.__pwned={final['pwned']} hits={final['hits']} img[src=x]={final['imgs']} "
          f"requests for /x: {len(br.xreq)}")
    for c in console:
        print(f"    console error [{c['step']}]: {c['text'][:160]} {c['url'][:120]}")
    result("inert", final=final, xreq=br.xreq, steps=steps, literal=literal, console=console)


def check_works(p, pw):
    print("  browser_still_works (real Chromium)")
    br = Browser(p, pw)
    pg = br.page
    obs, oks = {}, {}

    def chk(name, fn):
        br.step = name
        try:
            ok, o = fn()
        except Exception as e:  # noqa: BLE001
            ok, o = False, f"{type(e).__name__}: {str(e).splitlines()[0][:300]}"
            br.hide_all()
        oks[name], obs[name] = bool(ok), o
        say(ok, f"{name}: {json.dumps(o)[:400 if ok else 3000]}")

    api = lambda: p.apps(p.admin)  # noqa: E731
    pid = p.ids["t33_plain"]

    def tiles():
        o = {}
        for n in ("t33_plain", "t33_payload", "t33_bad", "t33_del", "t33_stream"):
            t = br.tile(n)
            o[n] = {"text": re.sub(r"\s+", " ", t.text_content()).strip()[:220],
                    "buttons": [b.strip() for b in t.locator("button, a").all_text_contents()]}
        pl = o["t33_plain"]
        ok = ("t33 plain app" in pl["text"] and "Version: 1.0.0" in pl["text"] and "MCP: 2 tools" in pl["text"]
              and "Streams: 1 pub / 0 sub" in pl["text"] and {"View UI", "View Logs", "Details"} <= set(pl["buttons"])
              and "missing required secret" in o["t33_bad"]["text"]
              and {"🚀 Launch", "View Logs", "Details"} <= set(o["t33_stream"]["buttons"]))
        return ok, o
    chk("tiles", tiles)

    def open_details(name):
        br.tile(name).get_by_role("button", name="Details").click()
        pg.wait_for_function("document.getElementById('appDetailsContent').textContent.includes('App Information')")
        return re.sub(r"\s+", " ", br.text("#appDetailsContent"))

    def details():
        t = open_details("t33_plain")
        btns = [b.strip() for b in pg.locator("#appDetailsContent button, #appDetailsContent a").all_text_contents()]
        br.hide("appDetailsModal")
        ok = (pid in t and re.search(r"Version:\s*1\.0\.0", t) and "t33_list, t33_status" in t and "t33.plain.events" in t
              and {"Delete App", "View Logs", "View UI", "Start", "Stop", "Restart"} <= set(btns))
        return ok, {"buttons": btns, "text": t[:300]}
    chk("details", details)

    def lifecycle(button, alert, want_status):
        def go():
            open_details("t33_plain")
            n = len(br.dialogs)
            before = api()["t33_plain"]["runtime_info"].get("process_id")
            pg.locator("#appDetailsContent").get_by_role("button", name=button, exact=True).click()
            pg.wait_for_function("!document.querySelector('#appDetailsModal.show')", timeout=30000)
            for _ in range(60):
                if len(br.dialogs) > n:
                    break
                pg.wait_for_timeout(250)
            a = api()["t33_plain"]
            msgs = [d["message"] for d in br.dialogs[n:]]
            pg.wait_for_timeout(500)
            tile_badge = br.tile("t33_plain").locator("p", has_text="Status:").locator(".badge").first.text_content()
            o = {"alerts": msgs, "status": a["status"], "pid_before": before,
                 "pid_after": a["runtime_info"].get("process_id"), "tile_badge": tile_badge}
            ok = msgs == [alert] and a["status"] == want_status
            if button == "Restart":
                ok &= bool(o["pid_after"]) and o["pid_after"] != before
            return ok, o
        return go
    chk("stop", lifecycle("Stop", "Service stopped successfully", "stopped"))
    chk("start", lifecycle("Start", "Service started successfully", "running"))
    chk("restart", lifecycle("Restart", "Service restarted successfully", "running"))

    def logs():
        pg.wait_for_timeout(1500)  # the restarted App writes its startup lines
        br.tile("t33_plain").get_by_role("button", name="View Logs").click()
        pg.wait_for_function("!document.getElementById('logContent').textContent.includes('Loading logs')")
        shown = pg.evaluate("document.getElementById('logContent').innerText").split("\n")
        count = br.text("#logLineCount")
        br.hide("logViewerModal")
        apilogs = p.admin.get(f"/api/apps/{pid}/logs?lines=100").json()["data"]["logs"]
        i = next((k for k, l in enumerate(shown) if l.endswith("t33 line one")), -1)
        ok = (shown == apilogs and count == str(len(apilogs)) and i >= 0
              and shown[i + 1].endswith("t33 line two") and shown[i + 2].endswith("t33 line three"))
        return ok, {"lines_shown": len(shown), "lines_api": len(apilogs), "count_label": count,
                    "around": shown[i:i + 3] if i >= 0 else None}
    chk("view_logs_line_breaks", logs)

    def viewui():
        o = {}
        br.tile("t33_plain").get_by_role("button", name="View UI").click()
        pg.wait_for_selector("#serviceUIList")
        o["tabs"] = [t.strip() for t in pg.locator("#serviceUINav button").all_text_contents()]
        head = lambda: re.sub(r"\s+", " ", pg.locator("#serviceUIList > div").first.text_content()).strip()  # noqa: E731
        ids = lambda: [r.get_attribute("data-item-id") for r in pg.locator("#serviceUIList tbody tr").all()]  # noqa: E731
        o["page1"] = (head(), ids())
        pg.locator("#serviceUIList .pagination a", has_text=re.compile(r"^\s*2\s*$")).click()
        pg.wait_for_function("(document.querySelector('#serviceUIList')?.textContent || '').includes('Page 2 of 2')")
        o["page2"] = (head(), ids())
        pg.locator("#serviceUIList .pagination a", has_text="Previous").click()
        pg.wait_for_function("(document.querySelector('#serviceUIList')?.textContent || '').includes('Page 1 of 2')")
        o["prev"] = (head(), ids()[:3])
        pg.locator("#serviceUIList tbody tr[data-item-id='3']").click()
        pg.wait_for_function("document.getElementById('serviceUIDetail').style.display === 'block' && "
                             "!document.getElementById('serviceUIDetailContent').textContent.includes('Loading')")
        o["detail"] = re.sub(r"\s+", " ", br.text("#serviceUIDetailContent")).strip()
        o["detail_list_hidden"] = pg.locator("#serviceUIList").is_hidden()
        pg.get_by_role("button", name="Back to list").click()
        o["back"] = {"list_visible": pg.locator("#serviceUIList").is_visible(),
                     "detail_hidden": pg.locator("#serviceUIDetail").is_hidden()}
        pg.locator("#serviceUINav button", has_text="Events").click()
        pg.wait_for_function("(document.querySelector('#serviceUIList')?.textContent || '').includes('events found')")
        o["events"] = (head(), ids())
        br.hide("serviceUIModal")
        ok = (o["tabs"] == ["Items", "Events"]
              and o["page1"][0].startswith("25 items found (Page 1 of 2, showing 1-20)")
              and o["page1"][1] == [str(i) for i in range(1, 21)]
              and "Page 2 of 2, showing 21-25" in o["page2"][0] and o["page2"][1] == [str(i) for i in range(21, 26)]
              and o["prev"][1] == ["1", "2", "3"]
              and "item 3" in o["detail"] and "alpha, beta" in o["detail"] and "created" in o["detail"]
              and o["detail_list_hidden"] and o["back"] == {"list_visible": True, "detail_hidden": True}
              and o["events"][0].startswith("3 events found") and o["events"][1] == ["1", "2", "3"])
        return ok, o
    chk("view_ui", viewui)

    def launch():
        br.tile("t33_stream").get_by_role("button", name="Launch").click()
        pg.wait_for_selector("#streamlitModal", state="visible")
        pg.wait_for_function("(s => s !== location.href && s.startsWith('http://localhost:'))"
                             "(document.getElementById('streamlitFrame').src)", timeout=30000)
        src = pg.evaluate("document.getElementById('streamlitFrame').src")
        text = ""
        for _ in range(60):  # the Streamlit page renders its content over its own websocket
            frames = [f for f in pg.frames if f.parent_frame == pg.main_frame]
            try:
                text = frames[0].evaluate("document.body.innerText") if frames else ""
            except Exception:
                text = ""
            if "t33 streamlit app is running" in text:
                break
            pg.wait_for_timeout(1000)
        shown = pg.locator("#streamlitFrame").is_visible() and "t33 streamlit app is running" in text
        br.hide("streamlitModal")
        return shown, {"iframe_src": src, "iframe_visible": shown, "content": text.split("\n")[-1]}
    chk("launch_streamlit", launch)

    def delete():
        did = p.ids["t33_del"]
        folder = p.tmp / "apps" / "t33_del"
        open_details("t33_del")
        n = len(br.dialogs)
        br.dialog_policy = "dismiss"
        pg.locator("#appDetailsContent").get_by_role("button", name="Delete App").click()
        pg.wait_for_timeout(1000)
        dismissed = {"prompt": [d["message"] for d in br.dialogs[n:]], "still_listed": "t33_del" in api(),
                     "folder": folder.exists()}
        br.dialog_policy = "accept"
        n = len(br.dialogs)
        pg.locator("#appDetailsContent").get_by_role("button", name="Delete App").click()
        pg.wait_for_function("!document.querySelector('#appDetailsModal.show')", timeout=30000)
        try:  # deleteApp() re-renders the tiles after the DELETE (refreshDashboard: /health, /api/apps, ...)
            pg.wait_for_function("![...document.querySelectorAll('.hh-card h5')].some(h => h.textContent.includes('t33_del'))",
                                 timeout=20000)
        except Exception:
            pass
        accepted = {"prompt": [d["message"] for d in br.dialogs[n:]], "still_listed": "t33_del" in api(),
                    "folder": folder.exists(), "tile": br.tile("t33_del").count()}
        msg = dismissed["prompt"][0] if dismissed["prompt"] else ""
        ok = (msg.startswith('Delete "t33_del"?') and "This cannot be undone." in msg
              and dismissed["still_listed"] and dismissed["folder"]
              and accepted["prompt"] == dismissed["prompt"] and not accepted["still_listed"]
              and not accepted["folder"] and accepted["tile"] == 0)
        return ok, {"app_id": did, "dismissed": dismissed, "accepted": accepted}
    chk("delete_app_prompt", delete)

    def user_block():
        return pg.locator("#hh-users-roles-content .card").filter(has_text="t33user").first

    def uid():
        return str(p.sql("SELECT id FROM users WHERE username='t33user'")[0][0])

    def roles():
        pg.locator("#hh-users-roles-btn").click()
        pg.wait_for_selector("#usersRolesModal", state="visible")
        pg.wait_for_selector("#hh-users-roles-content .card")
        o = {}
        sel = user_block().locator("tr", has_text="t33_plain").locator("select")
        sel.select_option("webUI-med")
        pg.wait_for_timeout(1000)
        o["assign"] = p.sql("SELECT role FROM app_roles r JOIN users u ON u.id=r.user_id "
                            "WHERE u.username='t33user' AND r.app_name='t33_plain'")
        n = len(br.dialogs)
        user_block().get_by_role("button", name="Deactivate").click()
        pg.wait_for_function("[...document.querySelectorAll('#hh-users-roles-content .card')].some("
                             "c => c.textContent.includes('t33user') && c.textContent.includes('inactive'))")
        o["deactivate"] = {"dialogs": [d["message"] for d in br.dialogs[n:]],
                           "db_active": p.sql("SELECT is_active FROM users WHERE username='t33user'")[0][0]}
        n = len(br.dialogs)
        user_block().get_by_role("button", name="Activate").click()
        pg.wait_for_function("[...document.querySelectorAll('#hh-users-roles-content .card')].some("
                             "c => c.textContent.includes('t33user') && c.textContent.includes('active') "
                             "&& !c.textContent.includes('inactive'))")
        o["activate"] = {"dialogs": [d["message"] for d in br.dialogs[n:]],
                         "db_active": p.sql("SELECT is_active FROM users WHERE username='t33user'")[0][0]}
        n = len(br.dialogs)
        user_block().get_by_role("button", name="Re-issue setup").click()
        pg.wait_for_selector("#hh-add-user-result", state="visible")
        pg.wait_for_function("document.querySelector('#hh-add-user-result code')")
        url = br.text("#hh-add-user-result code")
        tok = p.sql("SELECT setup_token FROM users WHERE username='t33user'")[0][0]
        pg.locator("#hh-add-user-result").get_by_role("button", name="Copy").click()
        pg.wait_for_timeout(500)
        clip = pg.evaluate("navigator.clipboard.readText()")
        o["reissue"] = {"dialogs": [d["message"][:60] for d in br.dialogs[n:]], "url": url,
                        "token_in_url": bool(tok) and tok in url, "clipboard": clip}
        br.hide("usersRolesModal")
        ok = (o["assign"] == [("webUI-med",)] and o["deactivate"]["db_active"] is False
              and len(o["deactivate"]["dialogs"]) == 1 and o["activate"]["db_active"] is True
              and len(o["reissue"]["dialogs"]) == 1 and o["reissue"]["token_in_url"]
              and clip == url and url.startswith("http"))
        o["reissue"]["url"] = o["reissue"]["url"].split("token=")[0] + "token=***"
        o["reissue"]["clipboard_equals_url"] = clip == url
        o["reissue"].pop("clipboard")
        return ok, o
    chk("users_roles", roles)

    def tokens():
        pg.locator("#hh-api-tokens-btn").click()
        pg.wait_for_selector("#apiTokensModal", state="visible")
        pg.wait_for_selector("#hh-token-scope select")
        pg.fill("#hh-token-label", "t33-works-token")
        pg.locator("#hh-token-scope select[data-app='t33_plain']").select_option("full")
        pg.locator("#hh-token-generate").click()
        pg.wait_for_selector("#hh-token-result code")
        tok = br.text("#hh-token-result code")
        row = pg.locator("#hh-tokens-list tbody tr", has_text="t33-works-token")
        row.wait_for()
        created = re.sub(r"\s+", " ", row.text_content()).strip()
        n = len(br.dialogs)
        row.get_by_role("button", name="Revoke").click()
        pg.wait_for_function("[...document.querySelectorAll('#hh-tokens-list tbody tr')].some("
                             "r => r.textContent.includes('t33-works-token') && r.textContent.includes('revoked'))")
        revoked = re.sub(r"\s+", " ", pg.locator("#hh-tokens-list tbody tr", has_text="t33-works-token")
                         .text_content()).strip()
        db = p.sql("SELECT revoked_at IS NOT NULL, app_scope FROM machine_tokens WHERE label='t33-works-token'")
        br.hide("apiTokensModal")
        ok = (len(tok) > 20 and "t33_plain (full)" in created and "active" in created and "revoked" in revoked
              and len(br.dialogs) == n + 1 and db and db[0][0] is True)
        return ok, {"token_len": len(tok), "created_row": created, "revoked_row": revoked,
                    "db": [(r[0], r[1]) for r in db]}
    chk("tokens", tokens)

    def activity():
        first = re.sub(r"\s+", " ", br.text("#hh-recent-activity")).strip()
        n = pg.locator("#hh-recent-activity li").count()
        assert p.app_call("t33_plain", "GET", "/_t33/emit?which=ws").status_code == 200
        pg.wait_for_function(f"document.querySelectorAll('#hh-recent-activity li').length > {n}")
        top = re.sub(r"\s+", " ", br.text("#hh-recent-activity li")).strip()
        ok = ("t33 plain load event" in first and "t33_plain" in first
              and "t33 plain ws event" in top and top.endswith("t33_plain"))
        return ok, {"first_load_contains_plain_event": "t33 plain load event" in first, "ws_top_item": top}
    chk("activity", activity)

    console = br.console
    br.close()
    for c in console:
        print(f"    console error [{c['step']}]: {c['text'][:160]} {c['url'][:120]}")
    result("works", ok=all(oks.values()), oks=oks, obs=obs, console=console)


# -- judge ------------------------------------------------------------------------------

def results(path):
    out = {}
    for line in Path(path).read_text().splitlines():
        if line.startswith("RESULT "):
            _, check, data = line.split(" ", 2)
            out[check] = json.loads(data)
    return out


def judge(criterion, new_out, base_out=None):
    """Exit 0 = PASS. new_out/base_out: output files of `t33_live.py new ...` / `base ...`."""
    new = results(new_out)
    base = results(base_out) if base_out else {}
    ok = True
    if criterion == "proxy":
        r = new.get("proxy", {})
        ok = say(r.get("ok"), "every refused segment is 404 with no App request; ?, # and space stay in the path")
        if "proxy" in base:
            for k in ("/items", "/items/1", "/items/plain-id_9"):
                a, b = r["seen"][k]["app_received"], base["proxy"]["seen"][k]["app_received"]
                ok &= say(a == b, f"plain ui{k}: App received {a} (before this task: {b})")
        else:
            ok &= say(False, "no BASE run to compare plain names with")
    elif criterion == "inactive":
        ok = say(new.get("inactive", {}).get("ok"), "inactive users have no session; active again works")
        if "inactive" in base:
            say(True, f"(before this task the same check {'passes' if base['inactive']['ok'] else 'FAILS'})")
    elif criterion == "inert":
        r = new["inert"]
        net = [c for c in r["console"] if c["text"].startswith("Failed to load resource: the server responded "
                                                                 "with a status of 404") and "/ui/" in c["url"]]
        other = [c for c in r["console"] if c not in net]
        ok = say(r["final"]["pwned"] is None and not r["final"]["hits"], f"window.__pwned stays undefined "
                 f"(hits {r['final']['hits']})")
        ok &= say(r["final"]["imgs"] == 0 and not r["xreq"], f"no element created from P: img[src=x] "
                  f"{r['final']['imgs']}, requests for /x {len(r['xreq'])}")
        ok &= say(all(r["literal"].values()), f"P shown literally in all {len(r['literal'])} places "
                  f"(missing: {[k for k, v in r['literal'].items() if not v]})")
        ok &= say(not [s for s in r["steps"] if s["error"]], f"every step ran ({len(r['steps'])} steps)")
        ok &= say(not other, f"zero console errors caused by P ({other})")
        for c in net:
            print(f"    note [{c['step']}]: network 404, not a script error: {c['url'][:110]}")
    elif criterion == "negative":
        r = base["inert"]
        hits = set(r["final"]["hits"])
        ok = say(r["final"]["pwned"] == 1, f"before this task window.__pwned = {r['final']['pwned']}")
        ok &= say("val" in hits, "item value fires (hit 'val')")
        ok &= say("applog" in hits, "App log line fires (hit 'applog')")
        ok &= say({"msg_load", "msg_ws"} & hits, f"activity message fires ({sorted({'msg_load', 'msg_ws'} & hits)})")
        print(f"    all fields that fire before this task: {sorted(hits)}")
        for st in r["steps"]:
            print(f"      step {st['step']:<12} new hits {st['new_hits']}")
    elif criterion == "works":
        r = new["works"]
        for k, v in r["oks"].items():
            ok &= say(v, f"{k}")
        ok &= say(not r["console"], f"no console error ({len(r['console'])})")
        if "works" in base:
            diff = {k: (v, base["works"]["oks"].get(k)) for k, v in r["oks"].items() if v != base["works"]["oks"].get(k)}
            print(f"    before this task: {sum(base['works']['oks'].values())}/{len(base['works']['oks'])} "
                  f"interactions pass; differ: {diff}")
            for c in base["works"]["console"]:
                if c["step"] == "users_roles" and c["text"].startswith("pageerror"):
                    print(f"      before this task [{c['step']}]: {c['text']}")
    print(f"{'PASS' if ok else 'FAIL'} {criterion}")
    return ok


def main():
    if sys.argv[1] == "judge":
        sys.exit(0 if judge(*sys.argv[2:]) else 1)
    tag, checks = sys.argv[1], sys.argv[2:]
    src = os.environ.get("SRC") or str(T.ROOT / "src")
    with T.Platform(src, tag) as p:
        if "proxy" in checks:
            check_proxy(p)
        if "inactive" in checks:
            check_inactive(p)
        if {"inert", "works"} & set(checks):
            from playwright.sync_api import sync_playwright
            with sync_playwright() as pw:
                if "inert" in checks:
                    check_inert(p, pw)
                if "works" in checks:
                    check_works(p, pw)


if __name__ == "__main__":
    main()
