"""T-0033 acceptance checks that need no running platform (docs/Tasks/T-0033.md).

Independent of tests/unit: the rendered HTML is parsed with html.parser (what a browser's
tokenizer would build from it), not string-matched only.

  ui_table   test_ui_table_escapes
  ui_detail  test_ui_detail_escapes
  ui_long    test_ui_long_value_escapes
  ui_plain   test_ui_render_unchanged_for_plain_data: byte-compared with the renderer of BASE
             (default origin/dev, the code before this task), loaded from git.
  static     test_dashboard_markup_is_tagged: runs tests/unit/test_dashboard_escaping.py, then
             feeds the page's own `violations()` copies of the REAL page with violations this
             file writes (not the ones the test file brings), and the page of BASE.
  suite      the full unit suite (tests/) and its T-0033 tests by name.

Usage: ENV=dev PYTHONPATH=<src> python tests/cache/t33_check.py <check> [BASE]
Exit 0 = PASS, 1 = FAIL, 2 = refused/usage. Against BASE's src, ui_* must FAIL (except ui_plain).
"""
import html
import importlib.util
import os
import re
import subprocess
import sys
import types
from html.parser import HTMLParser
from pathlib import Path

if os.environ.get("ENV", "dev") != "dev":
    print(f"ENV={os.environ['ENV']} refused (dev only)", file=sys.stderr)
    sys.exit(2)

ROOT = Path(__file__).resolve().parents[2]
P = '"><img src=x onerror="window.__pwned=1">\'</script>'


def say(ok, msg):
    print(f"    {'ok  ' if ok else 'FAIL'} {msg}")
    return bool(ok)


class Tree(HTMLParser):
    def __init__(self, markup):
        super().__init__(convert_charrefs=True)
        self.tags, self.text = [], []
        self.feed(markup)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))

    def handle_startendtag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))

    def handle_data(self, data):
        self.text.append(data)

    def attrs(self, name):
        return [a[name] for _, a in self.tags if name in a]


def inert(out, allowed_imgs=(), label=""):
    """No element and no handler attribute comes from P; the quote of P never leaves a value."""
    t = Tree(out)
    tags = {tag for tag, _ in t.tags}
    handlers = [k for _, a in t.tags for k in a if k.startswith("on")]
    imgs = [a.get("src") for tag, a in t.tags if tag == "img"]
    ok = say("<img src=x" not in out.lower(), f"{label}no '<img src=x' in the output")
    ok &= say('"><img' not in out.lower(), f"{label}no raw '\"><img' (P's quote does not close an attribute)")
    ok &= say(not ({"script"} & tags), f"{label}no <script> element (tags: {sorted(tags)})")
    ok &= say(not handlers, f"{label}no on* attribute ({handlers})")
    ok &= say(sorted(imgs) == sorted(allowed_imgs), f"{label}<img> elements: {imgs} (want {list(allowed_imgs)})")
    ok &= say(html.escape(P, quote=True) in out, f"{label}the escaped text of P is present")
    return ok, t


def renderer():
    from latarnia.web.ui_renderer import UIRenderer
    import latarnia
    print(f"  code under test: {Path(latarnia.__file__).parent}")
    return UIRenderer()


def ui_table():
    r = renderer()
    out = r.render_table_html([{"id": P, P: "v", "note": P, "created_at": P, "image": "http://x/" + P}], P)
    ok, t = inert(out, ["http://x/" + P])
    ok &= say(t.attrs("data-item-id") == [P], f"data-item-id parses back to exactly P: {t.attrs('data-item-id')}")
    ok &= say(t.attrs("alt") == ["image"], f"img alt: {t.attrs('alt')}")
    cells = "".join(t.text)
    ok &= say(cells.count(P) == 3, f"P shown as text in id, note and created_at cells: {cells.count(P)}")
    ok &= say(P.replace("_", " ").title() in cells, "P as key shown as (title-cased) header text")
    empty = r.render_table_html([], P)
    ok2, t2 = inert(empty, [], "empty list: ")
    ok &= ok2 & say("".join(t2.text) == f"No {P} found", f"empty list text: {''.join(t2.text)!r}")
    return ok


def ui_detail():
    r = renderer()
    out = r.render_detail_html({P: P, "tags": ["a", P], "events": [{"id": P, P: P, "n": 1}], "plain": "x"}, P)
    ok, t = inert(out)
    ok &= say(t.attrs("data-item-id") == [P], f"nested row data-item-id parses back to P: {t.attrs('data-item-id')}")
    text = "".join(t.text)
    ok &= say(f"a, {P}" in text, "list of strings shown as text 'a, P'")
    ok &= say(text.count(P) >= 4, f"P shown as text (value, list, nested id, nested value): {text.count(P)}")
    empty = r.render_detail_html({}, P)
    ok2, t2 = inert(empty, [], "empty detail: ")
    ok &= ok2 & say("".join(t2.text) == f"No {P} detail found", f"empty detail text: {''.join(t2.text)!r}")
    return ok


def ui_long():
    r = renderer()
    ok = True
    for value in ("a" * 98 + '&<"' + "b" * 49, "a" * 99 + '&<"' + "b" * 48, "a" * 97 + '"&<' + "b" * 50):
        assert len(value) == 150
        for where, out in (("cell", r._format_value("note", value)),
                           ("table", r.render_table_html([{"id": 1, "note": value}], "items"))):
            t = Tree(out)
            span = [a for tag, a in t.tags if tag == "span" and "title" in a]
            ok &= say(len(span) == 1 and span[0]["title"] == value,
                      f"{where} [{value[96:103]!r}]: title holds the full value")
            shown = "".join(t.text)
            want = value[:100] + "..."
            ok &= say(want in shown, f"{where}: text is the first 100 original characters + '...'")
            ok &= say(html.escape(value[:100], quote=True) + "...</span>" in out,
                      f"{where}: truncated then escaped (no cut entity before '...')")
            ok &= say(not re.search(r"&[a-z#0-9]*\.\.\.", out), f"{where}: no entity cut by the truncation")
    return ok


def base_renderer(base):
    src = subprocess.check_output(["git", "show", f"{base}:src/latarnia/web/ui_renderer.py"], cwd=ROOT, text=True)
    mod = types.ModuleType("base_ui_renderer")
    exec(compile(src, f"{base}:ui_renderer.py", "exec"), mod.__dict__)
    return mod.UIRenderer()


def ui_plain(base):
    new, old = renderer(), base_renderer(base)
    rows = [{"id": 1, "name": "Alpha one", "active": True, "deleted": False, "score": 3.5, "count": 0,
             "note": None, "tags": ["x", "y"], "empty": [], "meta": {"a": 1, "b": 2},
             "created_at": "2026-12-17T10:00:00", "updated_at": "2026-12-17T10:00:00Z", "event_time": 1797546392,
             "start_date": 1797546392.5, "bad_date": "not a date", "image": "http://example.com/a.png",
             "img_thumb": "data:image/png;base64,AAAA", "cover_image": "https://example.com/c.jpg",
             "long": "word " * 30, "url": "http://example.com/path?q=1", "neg": -4},
            {"id": "abc-2", "name": "Beta", "created_at": None},
            {"id": 3}]
    detail = {"id": 7, "title": "Plain title", "done": True, "draft": False, "nothing": None, "when_at": "2026-01-02",
              "labels": ["red", "green"], "none_list": [], "obj": {"k": "v"}, "photo_image": "http://example.com/p.png",
              "history": [{"id": 1, "step": "created", "at_time": 1797546000}, {"id": 2, "step": "done"}],
              "text": "x" * 150}
    cases = [("table", lambda r: r.render_table_html(rows, "items")),
             ("table, one row", lambda r: r.render_table_html(rows[1:2], "things")),
             ("table, empty", lambda r: r.render_table_html([], "items")),
             ("detail", lambda r: r.render_detail_html(detail, "items")),
             ("detail, empty", lambda r: r.render_detail_html({}, "items"))]
    ok = True
    for name, fn in cases:
        a, b = fn(new), fn(old)
        ok &= say(a == b, f"{name}: byte-identical to {base} ({len(a)} bytes)")
    return ok


def page_violations(source):
    sys.path.insert(0, str(ROOT / "tests" / "unit"))
    spec = importlib.util.spec_from_file_location("t33_dash_scan", ROOT / "tests/unit/test_dashboard_escaping.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.violations(source)


def static(base, py):
    page = (ROOT / "templates" / "dashboard.html").read_text()
    out = subprocess.run([py, "-m", "pytest", "tests/unit/test_dashboard_escaping.py", "-q", "-p", "no:cacheprovider"],
                         cwd=ROOT, capture_output=True, text=True, env=dict(os.environ, PYTHONPATH="src"))
    last = out.stdout.strip().splitlines()[-1]
    ok = say(out.returncode == 0 and "skipped" not in last, f"tests/unit/test_dashboard_escaping.py: {last}")
    v = page_violations(page)
    ok &= say(v == [], f"the real page has no violation ({len(v)})")
    anchor = "  function closeServiceUIDetail() {"
    assert page.count(anchor) == 1
    mutations = {
        "untagged template with markup": "  function t33a(x) { return `<b>${x}</b>`; }\n",
        "markup operand of +": "  function t33b(x) { return '<i>' + x + '</i>'; }\n",
        "markup operand of +=": "  function t33c(x) { let s = ''; s += '<u>'; return s; }\n",
        "interpolation in on* attribute": "  function t33d(x) { return html`<a onclick=\"go('${x}')\">go</a>`; }\n",
        "innerHTML from a variable": "  function t33e(el, x) { el.innerHTML = x; }\n",
        "outerHTML write": "  function t33f(el, x) { el.outerHTML = html`<p>${x}</p>` + x; }\n",
        "insertAdjacentHTML with a concatenation": "  function t33g(el, x) { el.insertAdjacentHTML('beforeend', '<li>' + x); }\n",
        "raw( in another place": "  function t33h(x) { return html`${raw(x)}`; }\n",
    }
    for name, snippet in mutations.items():
        found = page_violations(page.replace(anchor, snippet + anchor))
        ok &= say(found, f"mutation '{name}' is detected: {[str(f)[:90] for f in found][:2]}")
    real = [("col.innerHTML = html`", "col.innerHTML = `"),  # a real html template untagged
            ("onclick=\"viewAppDetails(this.dataset.appId)\"", "onclick=\"viewAppDetails('${app.app_id}')\"")]
    for old, new in real:
        if old in page:
            found = page_violations(page.replace(old, new, 1))
            ok &= say(found, f"real markup changed ({new[:40]}...) is detected: {len(found)} violation(s)")
    old_page = subprocess.check_output(["git", "show", f"{base}:templates/dashboard.html"], cwd=ROOT, text=True)
    try:
        ov = page_violations(old_page)
        ok &= say(len(ov) > 10, f"the page of {base} (before this task) has {len(ov)} violations")
    except Exception as e:  # the old page has no helper region: that is itself reported as a failure
        ok &= say(True, f"the page of {base} is rejected: {type(e).__name__}: {str(e)[:120]}")
    return ok


def suite(py):
    out = subprocess.run([py, "-m", "pytest", "tests/", "-q", "-p", "no:cacheprovider", "-rsfE"], cwd=ROOT,
                         capture_output=True, text=True, env=dict(os.environ, PYTHONPATH="src"))
    tail = [l for l in out.stdout.splitlines() if re.search(r"(passed|failed|error)", l)][-1:]
    bad = [l for l in out.stdout.splitlines() if l.startswith(("FAILED", "ERROR", "SKIPPED"))]
    for l in bad:
        print(f"      {l}")
    ok = say(out.returncode == 0, f"full suite: {tail[0] if tail else out.stdout[-300:]}")
    named = subprocess.run([py, "-m", "pytest", "tests/unit/test_ui_renderer.py", "tests/unit/test_dashboard_escaping.py",
                            "tests/unit/test_api_route_access.py", "-q", "-p", "no:cacheprovider", "-k",
                            "ui_table_escapes or ui_detail_escapes or ui_long_value or unchanged_for_plain or proxy "
                            "or inactive_user or markup_is_tagged", "-rs"],
                           cwd=ROOT, capture_output=True, text=True, env=dict(os.environ, PYTHONPATH="src"))
    ok &= say(named.returncode == 0 and "skipped" not in named.stdout.splitlines()[-1],
              f"the T-0033 unit tests by criterion name: {named.stdout.strip().splitlines()[-1]}")
    return ok, bad


def main():
    check = sys.argv[1]
    base = sys.argv[2] if len(sys.argv) > 2 else "origin/dev"
    py = sys.executable
    print(f"  {check}")
    fn = {"ui_table": ui_table, "ui_detail": ui_detail, "ui_long": ui_long, "ui_plain": lambda: ui_plain(base),
          "static": lambda: static(base, py), "suite": lambda: suite(py)[0]}[check]
    ok = fn()
    print(f"{'PASS' if ok else 'FAIL'} {check}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
