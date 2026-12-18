"""T-0033: the dashboard never renders App text as HTML.

`templates/dashboard.html` writes every piece of markup as an html`...` template,
which escapes each interpolated value. This file checks that it stays so:

- `test_dashboard_markup_is_tagged` scans the page script (a small JavaScript
  token scanner, pure Python) and fails, naming the line, on:
    untagged   a template literal with markup that is not tagged `html`
    concat     a string with markup that is an operand of `+` or `+=`
    handler    an interpolation inside an on* attribute
    context    an interpolation inside a tag but outside a quoted attribute value,
               or in a URL attribute whose value does not start with `/` or `#`
               (`javascript:` would run on click)
    sink       innerHTML, outerHTML (write, compound assignment, object key) or
               insertAdjacentHTML receiving anything but an `html` result or a
               constant string
    raw        `raw(` other than the three known calls, each exactly once
    fetch      an interpolation in the URL of fetch/fetchJson that is not an
               encodeURIComponent(...) call (or a local declared as one)
    forbidden  writing HTML or script by another way: a sink named as a string
               (`el['innerHTML']`), document.write, setHTMLUnsafe,
               parseHTMLUnsafe, createContextualFragment, srcdoc,
               setAttribute('on...'), `html(` called as a function
    jinja      `{{` in the script (a server value written into JavaScript)
  The scanner is a lint for how the page is written, not a sandbox: it does not
  follow values through variables or catch every DOM way to run script.
- The other tests prove each rule on a modified copy of the source, and check the
  scanner on small inputs and the helpers (`esc`, `raw`, `html`) with node.
"""
import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import pytest

TEMPLATE = Path(__file__).resolve().parents[2] / "templates" / "dashboard.html"

# The only calls of raw(), each exactly once: the HTML rendered by ui_renderer.py
# (list and detail), and the table re-serialized from it for pagination.
RAW_CALLS = ("response.html", "table.outerHTML", "data.html")
URL_ATTRIBUTES = {"href", "src", "action", "formaction", "srcdoc", "data", "xlink:href"}
KEYWORDS = {"return", "typeof", "case", "in", "of", "new", "delete", "void", "throw",
            "else", "do", "instanceof", "yield", "await"}
COMPARISONS = {"==", "===", "!=", "!==", "<=", ">=", "="}
# Words that write HTML or script from a string, besides the sinks checked below.
FORBIDDEN_WORDS = {"setHTMLUnsafe", "parseHTMLUnsafe", "createContextualFragment", "srcdoc"}
SINK_NAMES = {"innerHTML", "outerHTML", "insertAdjacentHTML"} | FORBIDDEN_WORDS


# ---------------------------------------------------------------------------
# A JavaScript token scanner: just enough to find template literals, strings,
# regular expressions and comments without being fooled by one inside another.
# ---------------------------------------------------------------------------

@dataclass
class Tok:
    kind: str                                     # word, str, tpl, regex, punct
    text: str                                     # the source text
    nl: bool                                      # a line break comes before it
    tag: str = ""                                 # tpl: the tag in front of it, "" if none
    parts: list = field(default_factory=list)     # tpl: the static text between the holes
    holes: list = field(default_factory=list)     # tpl: the tokens of each ${...}
    pos: int = 0                                  # offset of the token in the scanned text


_WORD = re.compile(r"[\w$]+")
_PUNCT = re.compile(r"=>|[-+*/%&|^]=|\+\+|--|&&|\|\||\?\?|\?\.|[=!]==?|[<>]=?|.", re.S)


def _literal_end(src, i, closer, regex=False):
    """Index after the string or regex literal that starts at `i`."""
    j, in_class = i + 1, False
    while j < len(src) and src[j] != "\n":
        if src[j] == "\\":
            j += 1
        elif regex and src[j] == "[":
            in_class = True
        elif regex and src[j] == "]":
            in_class = False
        elif src[j] == closer and not in_class:
            return j + 1
        j += 1
    raise ValueError(f"unterminated literal at {src[i:i + 30]!r}")


def _template(src, i):
    """(static parts, hole token lists, index after) of the template literal at `i`."""
    parts, holes, j, seg = [], [], i + 1, i + 1
    while j < len(src):
        if src[j] == "\\":
            j += 2
        elif src[j] == "`":
            return parts + [src[seg:j]], holes, j + 1
        elif src.startswith("${", j):
            parts.append(src[seg:j])
            toks, j = scan(src, j + 2, nested=True)
            holes.append(toks)
            seg = j
        else:
            j += 1
    raise ValueError(f"unterminated template literal at {src[i:i + 30]!r}")


def scan(src, i=0, nested=False):
    """(tokens, index after) of the JavaScript in `src` from `i`; inside a `${`,
    up to and including the `}` that closes it."""
    toks, depth, nl = [], 0, False
    while i < len(src):
        c = src[i]
        if c.isspace():
            nl, i = nl or c == "\n", i + 1
            continue
        if src.startswith("//", i):
            end = src.find("\n", i)
            i = len(src) if end < 0 else end
            continue
        if src.startswith("/*", i):
            end = src.find("*/", i + 2)
            if end < 0:
                raise ValueError("unterminated comment")
            nl, i = nl or "\n" in src[i:end], end + 2
            continue
        if nested and depth == 0 and c == "}":
            return toks, i + 1
        start, prev = i, (toks[-1] if toks else None)
        if c in "'\"":
            i = _literal_end(src, i, c)
            tok = Tok("str", src[start:i], nl, pos=start)
        elif c == "`":
            parts, holes, i = _template(src, i)
            tag, flag = "", nl
            if prev and prev.kind == "word" and prev.text not in KEYWORDS:
                toks.pop()
                tag, flag = prev.text, prev.nl
                if toks and toks[-1].text == ".":          # `x.html`...`: not the tag `html`
                    tag = "." + tag
            tok = Tok("tpl", src[start:i], flag, tag, parts, holes, start)
        elif c == "/" and (prev is None
                           or (prev.kind == "punct" and prev.text not in (")", "]", "}", "++", "--"))
                           or (prev.kind == "word" and prev.text in KEYWORDS)):
            i = _literal_end(src, i, "/", regex=True)
            flags = _WORD.match(src, i)
            i = flags.end() if flags else i
            tok = Tok("regex", src[start:i], nl, pos=start)
        else:
            word = _WORD.match(src, i)
            match = word or _PUNCT.match(src, i)
            i = match.end()
            tok = Tok("word" if word else "punct", match.group(), nl, pos=start)
            if not word:
                depth += {"{": 1, "}": -1}.get(tok.text, 0)
        toks.append(tok)
        nl = False
    if nested:
        raise ValueError("unterminated ${")
    return toks, i


# ---------------------------------------------------------------------------
# The rules
# ---------------------------------------------------------------------------

_MARKUP = re.compile(r"<[A-Za-z/!]")


def _has_markup(tok):
    return any(_MARKUP.search(text) for text in (tok.parts if tok.kind == "tpl" else [tok.text]))


def _token_lists(toks):
    """`toks` and the tokens of every ${...} inside it, at any depth."""
    yield toks
    for tok in toks:
        for hole in tok.holes:
            yield from _token_lists(hole)


def _context(text):
    """(state, attribute, value so far) at the end of an HTML fragment. State is
    "text", "tag" (inside a tag, outside a quoted value) or "value" (inside a
    quoted attribute value, of `attribute`)."""
    state, quote, opened = "text", "", 0
    for i, c in enumerate(text):
        if quote:
            quote = "" if c == quote else quote
        elif state == "tag":
            if c in "\"'":
                quote, opened = c, i
            elif c == ">":
                state = "text"
        elif c == "<" and (text[i + 1:i + 2] == "" or text[i + 1] in "/!\0" or text[i + 1].isalpha()):
            state = "tag"                      # a `<` before anything else is text: `CPU < ${n}`
    if not quote:
        return state, "", ""
    name = re.search(r"([^\s=<>\"'/]+)\s*=\s*$", text[:opened])
    return "value", (name.group(1).lower() if name else ""), text[opened + 1:]


def _hole_rules(tpl):
    """The rules broken by the interpolations of a template literal."""
    broken = set()
    for k in range(len(tpl.holes)):
        state, attribute, value = _context("\0".join(tpl.parts[:k + 1]))
        if attribute.startswith("on"):
            broken.add("handler")
        elif state == "tag" or (attribute in URL_ATTRIBUTES and not re.match(r"/(?!/)|#", value)):
            broken.add("context")
    return broken


def _html_or_constant(toks, j):
    """toks[j] is, on its own, an `html` result or a constant string."""
    if j >= len(toks):
        return False
    tok = toks[j]
    if not (tok.kind == "str" or (tok.kind == "tpl" and (tok.tag == "html" or not tok.holes))):
        return False
    end = toks[j + 1] if j + 1 < len(toks) else None
    return (end is None
            or (end.kind == "punct" and end.text in (";", ")", ",", "}", "]"))
            or (end.nl and end.kind != "punct"))          # a statement starts on the next line


def _call_args(toks, j):
    """Source text between the parentheses that open at toks[j]."""
    depth, text = 0, []
    for tok in toks[j:]:
        if tok.kind == "punct" and tok.text in ("(", "[", "{"):
            depth += 1
        elif tok.kind == "punct" and tok.text in (")", "]", "}"):
            depth -= 1
            if depth == 0:
                return "".join(text[1:])
        text.append(tok.text)
    return None


def _constant(tok):
    """The text of a string literal, or of a template literal without holes; else None."""
    if tok.kind == "str":
        return tok.text[1:-1]
    return tok.parts[0] if tok.kind == "tpl" and not tok.holes else None


def _assigns(toks, j):
    """toks[j], after innerHTML or outerHTML, is not a plain `=` but still writes
    it: a compound assignment, `||=`, `&&=`, `??=`, or an object key."""
    op = toks[j].text if toks[j].kind == "punct" else ""
    if op in ("||", "&&", "??"):
        return j + 1 < len(toks) and toks[j + 1].text == "="
    return op == ":" or (op.endswith("=") and op not in COMPARISONS)


def _encoded(hole):
    """The tokens of a ${...} are one encodeURIComponent(...) call."""
    return (len(hole) > 3 and hole[0].text == "encodeURIComponent" and hole[1].text == "("
            and hole[-1].text == ")" and _call_args(hole, 1) == "".join(t.text for t in hole[2:-1]))


def _url_is_safe(toks, k):
    """The URL of the fetch( or fetchJson( call at toks[k] is a constant string or
    a template whose every interpolation is encodeURIComponent(...), or a local
    declared as such (`const name = encodeURIComponent(...)`) in the same code."""
    url, end = (toks[k + 2:k + 4] + [None, None])[:2]
    if end is None or end.text not in (",", ")"):
        return False
    if url.kind == "str" or url.text == "url":      # fetchJson passes its own parameter on
        return True
    local = {toks[i + 1].text for i in range(len(toks) - 3)
             if toks[i].text in ("const", "let") and toks[i + 2].text == "="
             and toks[i + 3].text == "encodeURIComponent"}
    return url.kind == "tpl" and all(
        _encoded(hole) or (len(hole) == 1 and hole[0].text in local) for hole in url.holes)


def _script_violations(script, first_line, raw_calls):
    """[(rule, line, source text)] for one script; `raw_calls` collects the
    arguments of every raw( call, for the check that spans the page."""
    found = []

    def add(rule, toks, k):
        text = re.sub(r"\s+", " ", " ".join(t.text[:40] for t in toks[k:k + 5]))[:90]
        found.append((rule, first_line + script.count("\n", 0, toks[k].pos), text))

    for toks in _token_lists(scan(script)[0]):
        for k, tok in enumerate(toks):
            prev = toks[k - 1] if k else None
            nxt = toks[k + 1] if k + 1 < len(toks) else None
            if tok.kind in ("str", "tpl"):
                if _has_markup(tok):
                    if tok.kind == "tpl" and tok.tag != "html":
                        add("untagged", toks, k)
                    if any(t and t.kind == "punct" and t.text in ("+", "+=") for t in (prev, nxt)):
                        add("concat", toks, k)
                if _constant(tok) in SINK_NAMES:                   # el['innerHTML']
                    add("forbidden", toks, k)
            if tok.kind == "tpl":
                for rule in sorted(_hole_rules(tok)):
                    add(rule, toks, k)
            if tok.kind != "word":
                continue
            if tok.text in ("innerHTML", "outerHTML") and nxt:
                if nxt.text == "=":
                    if not _html_or_constant(toks, k + 2):
                        add("sink", toks, k)
                elif _assigns(toks, k + 1):
                    add("sink", toks, k)
            elif tok.text == "insertAdjacentHTML":
                call = toks[k + 1:k + 4]
                if not (len(call) == 3 and call[0].text == "(" and call[2].text == ","
                        and _html_or_constant(toks, k + 4)):
                    add("sink", toks, k)
            elif tok.text in FORBIDDEN_WORDS:
                add("forbidden", toks, k)
            elif tok.text == "document" and [t.text for t in toks[k + 1:k + 3]] in (
                    [".", "write"], [".", "writeln"]):
                add("forbidden", toks, k)
            elif tok.text == "setAttribute" and nxt and nxt.text == "(":
                name = _constant(toks[k + 2]) if k + 2 < len(toks) else None
                if name is None or name.lower().startswith("on"):
                    add("forbidden", toks, k)
            elif tok.text == "html" and nxt and nxt.text == "(":
                add("forbidden", toks, k)
            elif tok.text == "raw":
                args = _call_args(toks, k + 1) if nxt and nxt.text == "(" else None
                raw_calls.append(args)
                if args not in RAW_CALLS or raw_calls.count(args) > 1:
                    add("raw", toks, k)
            elif tok.text in ("fetch", "fetchJson") and nxt and nxt.text == "(" \
                    and not (prev and prev.text == "function"):
                if not _url_is_safe(toks, k):
                    add("fetch", toks, k)
    return found


def violations(source):
    """[(rule, line in the page, source text)] for the inline scripts of a dashboard page."""
    found, raw_calls, helpers = [], [], 0
    for block in re.finditer(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", source, re.S):
        script, first_line = block.group(1), source.count("\n", 0, block.start(1)) + 1

        def blank(match):                               # keeps the line numbers
            return "\n" * match.group().count("\n")

        for match in re.finditer(r"\{\{", script):
            found.append(("jinja", first_line + script.count("\n", 0, match.start()), "{{ in the script"))
        script = re.sub(r"\{%.*?%\}|\{#.*?#\}", blank, script, flags=re.S)           # Jinja tags
        script, n = re.subn(r"// <html-helper>.*?// </html-helper>", blank, script, flags=re.S)
        helpers += n
        found += _script_violations(script, first_line, raw_calls)
    if helpers != 1:
        found.append(("helper", 0, f"{helpers} html-helper regions, expected 1"))
    for args in RAW_CALLS:
        if args not in raw_calls:
            found.append(("raw", 0, f"raw({args}) is one of the known calls and is not in the page"))
    return found


def rules(source):
    return {rule for rule, _, _ in violations(source)}


def report(source):
    return [f"dashboard.html:{line}: {rule}: {text}" for rule, line, text in violations(source)]


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def page():
    return TEMPLATE.read_text(encoding="utf-8")


def test_dashboard_markup_is_tagged(page):
    assert report(page) == []


def test_scanner_read_the_page(page):
    # Guards against a scanner that finds nothing: the page has many html
    # templates, many innerHTML writes and many fetch calls.
    script = re.sub(r"\{%.*?%\}", "", re.search(r"<script>(.*?)</script>", page, re.S).group(1), flags=re.S)
    toks = [t for lst in _token_lists(scan(script)[0]) for t in lst]
    assert sum(1 for t in toks if t.kind == "tpl" and t.tag == "html") > 50
    assert sum(1 for t in toks if t.text == "innerHTML") > 20
    assert sum(1 for t in toks if t.text in ("fetch", "fetchJson")) > 20
    assert sum(1 for t in toks if t.text == "raw") >= 4                  # the helper and its uses


def test_helper_region_holds_only_the_helpers(page):
    region = re.search(r"// <html-helper>(.*?)// </html-helper>", page, re.S).group(1)
    assert re.findall(r"^\s*function (\w+)\(", region, re.M) == ["esc", "raw", "html"]


def mutated(source, snippet):
    """A copy of the page with `snippet` added at the end of its script."""
    head, tail = source.rsplit("</script>", 1)
    return f"{head}\n{snippet}\n</script>{tail}"


# Snippet -> the rules the scanner must report for it.
VIOLATIONS = {
    "untagged template": ("const a = `<b>${x}</b>`;", {"untagged"}),
    "untagged template without holes": ("const a = `<hr>`;", {"untagged"}),
    "tag of another name": ("const a = other`<b>${x}</b>`;", {"untagged"}),
    "member named html": ("const a = ui.html`<b>${x}</b>`;", {"untagged"}),
    "string + value": ("const a = '<b>' + x;", {"concat"}),
    "value + string": ("const a = x + \"</b>\";", {"concat"}),
    "string +=": ("a += '<i>';", {"concat"}),
    "html result in +": ("const a = x + html`<i>${y}</i>`;", {"concat"}),
    "concat inside a hole": ("const a = html`<p>${'<b>' + x}</p>`;", {"concat"}),
    "interpolation in onclick": ("const a = html`<a onclick=\"go('${x}')\">go</a>`;", {"handler"}),
    "interpolation in onchange (single quotes)": ("const a = html`<a onchange='go(${x})'>go</a>`;", {"handler"}),
    "interpolation in a later hole of onclick": (
        "const a = html`<a data-x=\"${y}\" onclick=\"go(${x})\">go</a>`;", {"handler"}),
    "unquoted on* attribute": ("const a = html`<a onclick=${x}>go</a>`;", {"context"}),
    "interpolation among the attributes": ("const a = html`<div ${x}>`;", {"context"}),
    "interpolation as an unquoted value": ("const a = html`<div class=${x}>`;", {"context"}),
    "interpolation as a tag name": ("const a = html`<${x}>`;", {"context"}),
    "interpolation as a closing tag name": ("const a = html`<b>x</${x}>`;", {"context"}),
    "interpolation at the start of href": ("const a = html`<a href=\"${x}\">go</a>`;", {"context"}),
    "interpolation at the start of src": ("const a = html`<img src='${x}'>`;", {"context"}),
    "interpolation after a javascript: scheme": ("const a = html`<a href=\"javascript:go(${x})\">go</a>`;", {"context"}),
    "interpolation after //": ("const a = html`<a href=\"//${x}/\">go</a>`;", {"context"}),
    "innerHTML = variable": ("el.innerHTML = markup;", {"sink"}),
    "innerHTML = call": ("el.innerHTML = build(x);", {"sink"}),
    "innerHTML = string + value": ("el.innerHTML = 'ok' + x;", {"sink"}),
    "innerHTML = html result + value": ("el.innerHTML = html`<b>x</b>` + x;", {"concat", "sink"}),
    "innerHTML = condition": ("el.innerHTML = x ? html`<b>a</b>` : html`<b>b</b>`;", {"sink"}),
    "innerHTML = plain template with a hole": ("el.innerHTML = `${x}`;", {"sink"}),
    "innerHTML += html result": ("el.innerHTML += html`<b>x</b>`;", {"concat", "sink"}),
    "innerHTML ||=": ("el.innerHTML ||= html`<b>x</b>`;", {"sink"}),
    "innerHTML ??=": ("el.innerHTML ??= x;", {"sink"}),
    "innerHTML &&=": ("el.innerHTML &&= x;", {"sink"}),
    "innerHTML as an object key": ("Object.assign(el, { innerHTML: x });", {"sink"}),
    "outerHTML = value": ("el.outerHTML = x;", {"sink"}),
    "outerHTML ??=": ("el.outerHTML ??= x;", {"sink"}),
    "insertAdjacentHTML with a variable": ("el.insertAdjacentHTML('beforeend', x);", {"sink"}),
    "insertAdjacentHTML with a call": ("el.insertAdjacentHTML('afterbegin', item(x));", {"sink"}),
    "insertAdjacentHTML with a string and a value": (
        "el.insertAdjacentHTML('afterbegin', 'a' + x);", {"sink"}),
    "raw of a value": ("const a = raw(x);", {"raw"}),
    "raw of the wrong html": ("const a = raw(other.html);", {"raw"}),
    "raw without a call": ("const r = raw;", {"raw"}),
    "raw redefined": ("function raw(s) { return s; }", {"raw"}),
    "raw as a member": ("ui.raw(response.html + x);", {"raw"}),
    # a second use of a known call, in a new place
    "raw(data.html) in a new function": (
        "async function more() { const data = await fetchJson('/api/x'); el.innerHTML = html`${raw(data.html)}`; }",
        {"raw"}),
    "raw(response.html) twice": ("el.innerHTML = html`${raw(response.html)}`;", {"raw"}),
    "innerHTML named as a string": ("el['innerHTML'] = x;", {"forbidden"}),
    "outerHTML named as a template": ("el[`outerHTML`] = x;", {"forbidden"}),
    "document.write": ("document.write(x);", {"forbidden"}),
    "document.writeln": ("document.writeln(x);", {"forbidden"}),
    "setHTMLUnsafe": ("el.setHTMLUnsafe(x);", {"forbidden"}),
    "parseHTMLUnsafe": ("Document.parseHTMLUnsafe(x);", {"forbidden"}),
    "createContextualFragment": ("range.createContextualFragment(x);", {"forbidden"}),
    "srcdoc": ("frame.srcdoc = x;", {"forbidden"}),
    "setAttribute on*": ("el.setAttribute('onclick', x);", {"forbidden"}),
    "setAttribute ONCLICK": ("el.setAttribute(\"ONCLICK\", x);", {"forbidden"}),
    "setAttribute with a variable name": ("el.setAttribute(name, x);", {"forbidden"}),
    "html called as a function": ("const a = html(x);", {"forbidden"}),
    "html redefined": ("function html(s) { return s; }", {"forbidden"}),
    "{{ in the script": ("const user = \"{{ user.name }}\";", {"jinja"}),
    "fetchJson with an interpolation": ("fetchJson(`/api/apps/${id}`);", {"fetch"}),
    "fetch with an interpolation": ("fetch(`/api/apps/${id}/process/start`, { method: 'POST' });", {"fetch"}),
    "fetch with a concatenation": ("fetchJson('/api/apps/' + id);", {"fetch"}),
    "fetch with a variable": ("fetchJson(u);", {"fetch"}),
    "fetch with a call that is not encoded": ("fetch(`/api/${encodeURIComponent(a) + b}`);", {"fetch"}),
    "fetch with one interpolation encoded and one not": (
        "fetch(`/api/${encodeURIComponent(a)}/${b}`);", {"fetch"}),
    "fetch with a local that is not encoded": ("const enc = trim(id); fetch(`/api/${enc}`);", {"fetch"}),
    "fetch with a property": ("fetchJson(`/api/${slot.dataset.app}`);", {"fetch"}),
}

# Look-alikes that are fine: the scanner must not report them.
ALLOWED = """
const a = html`<b>${x}</b>`;
const b = html`<a data-id="${x}" onclick="go(this.dataset.id)" href="/apps/${x}/" class="btn ${y ? 'on' : ''}">${label}</a>`;
const b2 = html`<a href="#${x}" title="${x}">${label}</a><img src="/img/${x}.png">`;
const c = html`<p>${items}${html`<i>${x}</i>`}</p>`;
el.innerHTML = '';
el.innerHTML = '<p class="x">constant</p>';
el.innerHTML = html`<a href="#">${x}</a>`;
el.insertAdjacentHTML('afterbegin', html`<li>${x}</li>`);
el.insertAdjacentHTML('afterbegin', '<li>constant</li>');
el.innerHTML = html`<b>one</b>`
other.thing = 1
const e = x < y && y >= z ? `${x} and ${y}` : "a < b and c > d";
alert(`CPU < ${n}% and mem <= ${m}`);
const f = table.outerHTML, f2 = el.innerHTML.length, f3 = el.innerHTML === '';
const g = html`<option value="${r}" selected>${r}</option>`;
const h = a / b / c, i = `${a / b}`;
el.setAttribute('class', 'x');
const t = typeof html;
fetchJson(`/api/apps/${encodeURIComponent(id)}/logs?lines=100`);
fetch(`/api/${encodeURIComponent(a)}/${encodeURIComponent(b.c)}`, { method: 'POST' });
const enc = encodeURIComponent(id);
fetch(`/api/docs/apps/${enc}`);
fetch("/api/x", { method: "POST" });
fetchJson('/api/logs/latarnia?lines=100');
fetchJson(`/api/constant`);
"""


@pytest.mark.parametrize("name", VIOLATIONS)
def test_each_rule_detects_a_violation(page, name):
    snippet, expected = VIOLATIONS[name]
    assert rules(mutated(page, snippet)) == expected, report(mutated(page, snippet))


def test_look_alikes_are_not_violations(page):
    assert report(mutated(page, ALLOWED)) == []


@pytest.mark.parametrize("old, new, expected", [
    # A tile button that passes the App's id the old way.
    ('onclick="viewAppDetails(this.dataset.appId)"', "onclick=\"viewAppDetails('${app.app_id}')\"", {"handler"}),
    # A tile whose markup lost its tag.
    ("col.innerHTML = html`", "col.innerHTML = `", {"untagged", "sink"}),
    # The detail of an item inserted without raw(): `html` would escape it, a plain assignment would not.
    ("detailContent.innerHTML = html`${raw(data.html)}`", "detailContent.innerHTML = data.html", {"sink", "raw"}),
    # One of the three known raw() calls gone.
    ("paginatedHtml = raw(table.outerHTML);", "paginatedHtml = table.outerHTML;", {"raw"}),
    # An App id that goes into a URL as it is.
    ("fetchJson(`/api/apps/${encodeURIComponent(appId)}`)", "fetchJson(`/api/apps/${appId}`)", {"fetch"}),
    ("fetch(`/api/auth/tokens/${encodeURIComponent(id)}`", "fetch(`/api/auth/tokens/${id}`", {"fetch"}),
])
def test_rules_detect_a_change_to_the_real_markup(page, old, new, expected):
    assert old in page, "the anchor moved: update this test"
    assert rules(page.replace(old, new, 1)) == expected


def test_a_missing_or_second_helper_region_is_reported(page):
    # Without its markers the helpers are scanned like the rest (raw is defined there).
    assert "helper" in rules(page.replace("// <html-helper>", "// ", 1))
    assert rules(mutated(page, "// <html-helper>\nfunction x() {}\n// </html-helper>")) == {"helper"}


def test_violations_name_the_line_of_the_page(page):
    # Appended at the end: two lines below the last line of the script.
    head = page.rsplit("</script>", 1)[0]
    ((rule, line, text),) = violations(mutated(page, "el.innerHTML = markup;"))
    assert (rule, line) == ("sink", head.count("\n") + 2) and "innerHTML = markup" in text
    # In the middle, below the helper region and the Jinja tags that are blanked out.
    old = "detailContent.innerHTML = html`${raw(data.html)}`"
    expected = page[:page.index(old)].count("\n") + 1
    lines = {l for r, l, _ in violations(page.replace(old, "detailContent.innerHTML = data.html", 1)) if r == "sink"}
    assert lines == {expected}
    assert page.splitlines()[expected - 1].lstrip().startswith("detailContent.innerHTML")
    # A `{{` is placed by its line too.
    ((rule, line, _),) = violations(mutated(page, "\n\nconst u = '{{ user }}';"))
    assert (rule, line) == ("jinja", head.count("\n") + 4)


# ---------------------------------------------------------------------------
# The scanner itself
# ---------------------------------------------------------------------------

def _kinds(src):
    return [(t.kind, t.text) for t in scan(src)[0]]


def test_scanner_nested_templates_and_holes():
    (tpl,) = scan("html`a${`b${1 + 2}c`}d${ {x: 1}.x }e`")[0]
    assert tpl.kind == "tpl" and tpl.tag == "html"
    assert tpl.parts == ["a", "d", "e"]
    inner, obj = tpl.holes
    assert [t.kind for t in inner] == ["tpl"] and inner[0].parts == ["b", "c"]
    assert [t.text for t in inner[0].holes[0]] == ["1", "+", "2"]
    assert [t.text for t in obj] == ["{", "x", ":", "1", "}", ".", "x"]


def test_scanner_comments_do_not_start_literals():
    toks = _kinds("a // it's `a template ${\n/* \" ` */ b")
    assert toks == [("word", "a"), ("word", "b")]


def test_scanner_strings_and_escapes():
    toks = _kinds(r"""x = 'it\'s // not a comment' + "a`b" ; y""")
    assert [k for k, _ in toks] == ["word", "punct", "str", "punct", "str", "punct", "word"]


def test_scanner_regex_versus_division():
    toks = _kinds(r"""s.replace(/["'`\/]/g, "") ; a = b / c / d ; n = (a) / 2 ; m = x[0] / 3""")
    assert ("regex", r"""/["'`\/]/g""") in toks
    assert [t for t in toks if t[0] == "punct" and t[1] == "/"] == [("punct", "/")] * 4
    # a regex after `return`, a division after a number
    toks = _kinds("return /a`b/.test(s); 4 / 2")
    assert toks[1] == ("regex", "/a`b/") and toks[-2] == ("punct", "/")


def test_scanner_tag_and_newlines():
    toks = scan("return `x`; el.f = html\n`y`; a.html`z`")[0]
    tpls = [(t.tag, t.parts) for t in toks if t.kind == "tpl"]
    assert tpls == [("", ["x"]), ("html", ["y"]), (".html", ["z"])]   # none after a keyword; a member is not `html`
    first, second = scan("a\nb")[0]
    assert (first.nl, second.nl) == (False, True)


@pytest.mark.parametrize("src", ["`abc", "'abc", "/* x", "x = `a${b`", "/abc", "'a\nb'"])
def test_scanner_rejects_unterminated_input(src):
    with pytest.raises(ValueError):
        scan(src)


# ---------------------------------------------------------------------------
# The helpers, run with node
# ---------------------------------------------------------------------------

NODE = shutil.which("node")

HELPER_CASES = [
    # (JavaScript expression, its string form)
    ("html`<b>${'<i>&\"\\''}</b>`", "<b>&lt;i&gt;&amp;&quot;&#39;</b>"),
    ("html`<p>${html`<b>x</b>`}</p>`", "<p><b>x</b></p>"),
    ("html`<ul>${['a<', html`<li>b</li>`, 3]}</ul>`", "<ul>a&lt;<li>b</li>3</ul>"),
    ("html`${[[html`<i>1</i>`, '<'], ['>']]}`", "<i>1</i>&lt;&gt;"),
    ("html`${[]}`", ""),
    ("html`${null}|${undefined}|${0}|${false}`", "||0|false"),
    ("html`${raw('<hr>')}`", "<hr>"),
    ("html`<a title=\"${'\"><img src=x onerror=1>'}\">`", "<a title=\"&quot;&gt;&lt;img src=x onerror=1&gt;\">"),
    # JSON from an App cannot build markup, whatever its shape
    ("html`${JSON.parse('{\"markup\": \"<img src=x>\"}')}`", "[object Object]"),
    ("html`${{markup: '<b>', toString() { return '<b>'; }}}`", "&lt;b&gt;"),
    ("html`${JSON.parse('[\"<b>\", {\"markup\": \"<i>\"}]')}`", "&lt;b&gt;[object Object]"),
    # a plain string that looks like an html result is escaped
    ("html`${String(html`<b>x</b>`)}`", "&lt;b&gt;x&lt;/b&gt;"),
    ("String(html`a\\nb`)", "a\nb"),
    ("html`${[1, 2].map(n => html`<td>${n}</td>`)}`", "<td>1</td><td>2</td>"),
]


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_html_helper_escapes_every_interpolation(page):
    region = re.search(r"// <html-helper>(.*?)// </html-helper>", page, re.S).group(1)
    runner = (
        "const vm = require('vm');"
        "const [region, cases] = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
        "const ctx = vm.createContext({});"
        "vm.runInContext(region, ctx);"
        "console.log(JSON.stringify(cases.map(c => String(vm.runInContext(c, ctx)))));"
    )
    out = subprocess.run([NODE, "-e", runner], input=json.dumps([region, [c for c, _ in HELPER_CASES]]),
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == [expected for _, expected in HELPER_CASES]
