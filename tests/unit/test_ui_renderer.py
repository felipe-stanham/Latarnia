"""T-0033: ui_renderer escapes everything an App returns, and the UI API proxy
only reaches `/api/{resource}` and its items.

- `render_table_html` / `render_detail_html` never let App text become markup.
- `fetch_resource_list` / `fetch_resource_detail` build the App's URL from encoded
  segments and send nothing for a segment that is `.`, `..`, empty or contains `/`.
- The `/api/apps/{app_id}/ui/*` routes answer 404 for such a segment and the App
  receives no request (through `TestClient`, so Starlette decodes the path as it
  does for a real request).
"""
import asyncio
import time
from html import escape
from html.parser import HTMLParser
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from latarnia.web.ui_renderer import UIRenderer

# The payload of the task: closes an attribute, creates an element, runs script.
P = """\"><img src=x onerror="window.__pwned=1">'</script>"""


class Parsed(HTMLParser):
    """The elements and text a browser would build from an HTML string."""

    def __init__(self, source):
        super().__init__(convert_charrefs=True)
        self.tags, self.text = [], []
        self.feed(source)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))

    def handle_data(self, data):
        self.text.append(data)

    def joined_text(self):
        return "".join(self.text)


def assert_inert(source, allowed_tags):
    """Only the renderer's own elements, no event handler, nothing made from P."""
    parsed = Parsed(source)
    assert {tag for tag, _ in parsed.tags} <= allowed_tags
    for tag, attrs in parsed.tags:
        assert not any(name.startswith("on") for name in attrs), (tag, attrs)
    assert "<img src=x" not in source
    return parsed


TABLE_TAGS = {"div", "table", "thead", "tbody", "tr", "th", "td", "span", "img"}
DETAIL_TAGS = TABLE_TAGS | {"dl", "dt", "dd"}


# ---------------------------------------------------------------------------
# Escaping
# ---------------------------------------------------------------------------

def test_ui_table_escapes():
    renderer = UIRenderer()
    source = renderer.render_table_html(
        [{"id": P, P: "v", "note": P, "created_at": P, "image": "http://x/" + P}], P)

    parsed = assert_inert(source, TABLE_TAGS)
    # The id stayed whole inside its attribute.
    (row,) = [attrs for tag, attrs in parsed.tags if tag == "tr" and attrs]
    assert row == {"data-item-id": P, "style": "cursor:pointer"}
    # The image is the one <img>; its URL stayed whole inside `src`.
    (image,) = [attrs for tag, attrs in parsed.tags if tag == "img"]
    assert image == {"src": "http://x/" + P, "alt": "image",
                     "style": "max-width: 100px; max-height: 100px;", "class": "img-thumbnail"}
    # The text shows literally: the id, the note and the date that cannot be
    # parsed, and the key as a header (shown as `key.replace("_", " ").title()`).
    text = parsed.joined_text()
    assert text.count(P) == 3
    assert P.replace("_", " ").title() in text
    assert escape(P, quote=True) in source

    # An empty list names the resource: escaped too.
    empty = renderer.render_table_html([], P)
    parsed = assert_inert(empty, {"div"})
    assert parsed.tags == [("div", {"class": "alert alert-info"})]
    assert parsed.joined_text() == f"No {P} found"


def test_ui_detail_escapes():
    renderer = UIRenderer()
    data = {
        P: "as a key",
        "value": P,
        "strings": [P, "plain"],
        "events": [{"id": P, "note": P}, {"id": 2, P: P}],
    }
    source = renderer.render_detail_html(data, P)

    parsed = assert_inert(source, DETAIL_TAGS)
    assert not [1 for tag, _ in parsed.tags if tag == "img"]
    text = parsed.joined_text()
    assert P.replace("_", " ").title() in text          # the key, as a label
    assert text.count(P) >= 4                           # value, list of strings, id and note of an event
    assert f"{P}, plain" in text                        # list of strings, joined as before
    ids = [attrs["data-item-id"] for tag, attrs in parsed.tags if tag == "tr" and attrs]
    assert ids == [P, "2"]                              # each stayed whole inside its attribute

    empty = renderer.render_detail_html({}, P)
    assert assert_inert(empty, {"div"}).joined_text() == f"No {P} detail found"


def test_ui_long_value_escapes():
    # `&<"` straddles position 100: cutting the escaped text would cut `&amp;`.
    value = "a" * 98 + '&<"' + "b" * 49
    assert len(value) == 150
    source = UIRenderer().render_table_html([{"id": 1, "note": value}], "items")

    assert f'<span title="{escape(value, quote=True)}">{escape(value[:100], quote=True)}...</span>' in source
    assert "&amp;&lt;...</span>" in source
    parsed = Parsed(source)
    (span,) = [attrs for tag, attrs in parsed.tags if tag == "span"]
    assert span == {"title": value}                     # the whole value, in the title
    assert parsed.joined_text().endswith(value[:100] + "...")


# Captured from the code as it was before T-0033 (plain data, so nothing to escape).
X100 = "x" * 100
Y100 = "y" * 100
Y101 = "y" * 101

PLAIN_ITEMS = [
    {"id": 1, "name": "Alpha", "created_at": "2026-12-01T10:20:30Z", "updated_at": 1700000000,
     "active": True, "deleted": False, "note": None, "tags": ["a", "b"], "empty": [], "meta": {"k": "v"},
     "image": "http://example.com/a.png", "img_thumb": "data:image/png;base64,AAAA", "count": 42,
     "ratio": 1.5, "long": X100, "longer": "y" * 101},
    {"id": "abc-2", "name": "Beta Co", "created_at": "not a date", "updated_at": None,
     "active": False, "extra": "only here"},
]
PLAIN_DETAIL = {
    "id": 1, "name": "Alpha", "created_at": "2026-12-01T10:20:30Z", "active": True, "note": None,
    "tags": ["a", "b", 3], "no_tags": [], "meta": {"k": "v"},
    "events": [{"id": 7, "kind": "open", "at": "2026-12-02T00:00:00Z"}, {"id": 8, "kind": "close"}],
    "image": "http://example.com/a.png",
}

EXPECTED_TABLE = (
    '<div class="table-responsive"><table class="table table-sm table-hover"><thead class="table-light">'
    '<tr><th>Id</th><th>Active</th><th>Count</th><th>Created At</th><th>Deleted</th><th>Empty</th><th>Extra</th><th>Image</th><th>Img Thumb</th><th>Long</th><th>Longer</th><th>Meta</th><th>Name</th><th>Note</th><th>Ratio</th><th>Tags</th><th>Updated At</th></tr>'
    '</thead>'
    '<tbody>'
    '<tr data-item-id="1" style="cursor:pointer">'
    '<td>1</td>'
    '<td>✅</td>'
    '<td>42</td>'
    '<td>2026-12-01 10:20:30</td>'
    '<td>❌</td>'
    '<td><span class="text-muted">Empty</span></td>'
    '<td></td>'
    '<td><img src="http://example.com/a.png" alt="image" style="max-width: 100px; max-height: 100px;" class="img-thumbnail"></td>'
    '<td><img src="data:image/png;base64,AAAA" alt="img_thumb" style="max-width: 100px; max-height: 100px;" class="img-thumbnail"></td>'
    f'<td>{X100}</td>'
    f'<td><span title="{Y101}">{Y100}...</span></td>'
    '<td><span class="badge bg-info">1 fields</span></td>'
    '<td>Alpha</td>'
    '<td><span class="text-muted">N/A</span></td>'
    '<td>1.5</td>'
    '<td><span class="badge bg-secondary">2 items</span></td>'
    '<td>2023-11-14 22:13:20</td></tr>'
    '<tr data-item-id="abc-2" style="cursor:pointer">'
    '<td>abc-2</td>'
    '<td>❌</td>'
    '<td></td>'
    '<td>not a date</td>'
    '<td></td>'
    '<td></td>'
    '<td>only here</td>'
    '<td></td>'
    '<td></td>'
    '<td></td>'
    '<td></td>'
    '<td></td>'
    '<td>Beta Co</td>'
    '<td></td>'
    '<td></td>'
    '<td></td>'
    '<td><span class="text-muted">N/A</span></td></tr>'
    '</tbody></table></div>'
)

EXPECTED_EMPTY = (
    '<div class="alert alert-info">No items found</div>'
)

EXPECTED_DETAIL = (
    '<div class="card"><div class="card-body"><dl class="row mb-0">'
    '<dt class="col-sm-3">Id</dt><dd class="col-sm-9">1</dd>'
    '<dt class="col-sm-3">Name</dt><dd class="col-sm-9">Alpha</dd>'
    '<dt class="col-sm-3">Created At</dt><dd class="col-sm-9">2026-12-01 10:20:30</dd>'
    '<dt class="col-sm-3">Active</dt><dd class="col-sm-9">✅</dd>'
    '<dt class="col-sm-3">Note</dt><dd class="col-sm-9"><span class="text-muted">N/A</span></dd>'
    '<dt class="col-sm-3">Tags</dt><dd class="col-sm-9">a, b, 3</dd>'
    '<dt class="col-sm-3">No Tags</dt><dd class="col-sm-9"><span class="text-muted">None</span></dd>'
    '<dt class="col-sm-3">Meta</dt><dd class="col-sm-9"><span class="badge bg-info">1 fields</span></dd>'
    '<dt class="col-sm-3">Events</dt><dd class="col-sm-9"><div class="table-responsive"><table class="table table-sm table-hover"><thead class="table-light">'
    '<tr><th>Id</th><th>At</th><th>Kind</th></tr>'
    '</thead>'
    '<tbody>'
    '<tr data-item-id="7" style="cursor:pointer">'
    '<td>7</td>'
    '<td>2026-12-02T00:00:00Z</td>'
    '<td>open</td></tr>'
    '<tr data-item-id="8" style="cursor:pointer">'
    '<td>8</td>'
    '<td></td>'
    '<td>close</td></tr>'
    '</tbody></table></div></dd>'
    '<dt class="col-sm-3">Image</dt><dd class="col-sm-9"><img src="http://example.com/a.png" alt="image" style="max-width: 100px; max-height: 100px;" class="img-thumbnail"></dd></dl></div></div>'
)

EXPECTED_DETAIL_EMPTY = (
    '<div class="alert alert-info">No items detail found</div>'
)

@pytest.fixture
def utc(monkeypatch):
    """A unix timestamp is shown in local time: fix the zone the expected text was made in."""
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_ui_render_unchanged_for_plain_data(utc):
    renderer = UIRenderer()
    assert renderer.render_table_html(PLAIN_ITEMS, "items") == EXPECTED_TABLE
    assert renderer.render_table_html([], "items") == EXPECTED_EMPTY
    assert renderer.render_detail_html(PLAIN_DETAIL, "items") == EXPECTED_DETAIL
    assert renderer.render_detail_html({}, "items") == EXPECTED_DETAIL_EMPTY



# ---------------------------------------------------------------------------
# The URL sent to the App
# ---------------------------------------------------------------------------

@pytest.fixture
def sent(monkeypatch):
    """Route ui_renderer's httpx calls through a MockTransport; collect the requests."""
    seen = []

    def handler(request):
        seen.append(request)
        # /api/{resource} has two segments after the host, an item has three.
        if request.url.raw_path.count(b"/") == 2:
            return httpx.Response(200, json=[{"id": 1}])
        return httpx.Response(200, json={"id": 1})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    return seen


def _raw_target(request):
    return request.url.raw_path.decode()


def test_proxy_urls_encode_each_segment(sent):
    renderer = UIRenderer()
    asyncio.run(renderer.fetch_resource_list("http://app", "items"))
    asyncio.run(renderer.fetch_resource_detail("http://app", "items", 1))
    asyncio.run(renderer.fetch_resource_detail("http://app", "items", "x y"))
    asyncio.run(renderer.fetch_resource_list("http://app", "a?b=1"))
    asyncio.run(renderer.fetch_resource_detail("http://app", "items", "a#c%20"))
    targets = [_raw_target(r) for r in sent]
    assert targets[:3] == ["/api/items", "/api/items/1", "/api/items/x%20y"]
    assert targets[3] == "/api/a%3Fb%3D1"
    assert targets[4] == "/api/items/a%23c%2520"
    assert all(r.url.query == b"" and r.url.fragment == "" for r in sent)


@pytest.mark.parametrize("segment", ["..", ".", "", "a/b", "/", "../x", "x/.."])
def test_proxy_refuses_dot_empty_and_slash_segments(sent, segment):
    renderer = UIRenderer()
    assert asyncio.run(renderer.fetch_resource_list("http://app", segment)) is None
    assert asyncio.run(renderer.fetch_resource_detail("http://app", segment, 1)) is None
    assert asyncio.run(renderer.fetch_resource_detail("http://app", "items", segment)) is None
    assert sent == []


@pytest.fixture
def routes(monkeypatch):
    """`TestClient(main.app)` for the UI API proxy: a running Service App, a scoped Machine Token."""
    from latarnia import main as main_module

    entry = MagicMock()
    entry.name, entry.app_id, entry.type = "app_a", "app_a-id", "service"
    entry.runtime_info.assigned_port = 8101
    registry = MagicMock()
    registry.get_app.side_effect = lambda app_id: entry if app_id == "app_a" else None
    monkeypatch.setattr(main_module, "app_manager", SimpleNamespace(registry=registry))

    claims = {"sub": "u1", "super": False, "apps": {"app_a": "webUI-low"}}
    monkeypatch.setattr(main_module.token_store, "authorize", lambda raw: claims if raw == "tok" else None)
    client = TestClient(main_module.app, raise_server_exceptions=False)
    client.headers["Authorization"] = "Bearer tok"
    return client


# `..` and `.` as they reach the handler once Starlette has decoded the path.
DOT_PATHS = [
    "/api/apps/app_a/ui/%2E%2E", "/api/apps/app_a/ui/%2e%2e", "/api/apps/app_a/ui/%2E",
    "/api/apps/app_a/ui/items/%2E%2E", "/api/apps/app_a/ui/items/%2e", "/api/apps/app_a/ui/%2E%2E/1",
]


@pytest.mark.parametrize("path", DOT_PATHS)
def test_proxy_segments_dot_is_404_and_sends_nothing(routes, sent, path):
    assert routes.get(path).status_code == 404
    assert sent == []


def test_proxy_segments_handlers_refuse_unusable_segments(routes, sent):
    # The handlers themselves, called with the decoded segment: a literal `..` is
    # resolved by the client, and a decoded `%2F` becomes a path separator for the router.
    from latarnia import main as main_module
    request = SimpleNamespace(state=SimpleNamespace(jwt_claims={"sub": "u1", "super": True, "apps": {}}))
    for segment in ("..", ".", "a/b"):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(main_module.get_app_ui_resource("app_a", segment, request))
        assert exc.value.status_code == 404
        with pytest.raises(HTTPException) as exc:
            asyncio.run(main_module.get_app_ui_resource_detail("app_a", "items", segment, request))
        assert exc.value.status_code == 404
    assert sent == []


def test_proxy_segments_query_characters_stay_in_the_path(routes, sent):
    assert routes.get("/api/apps/app_a/ui/a%3Fb%3D1").status_code == 200
    assert routes.get("/api/apps/app_a/ui/items/x%20y").status_code == 200
    assert routes.get("/api/apps/app_a/ui/items/q%23z").status_code == 200
    assert [_raw_target(r) for r in sent] == ["/api/a%3Fb%3D1", "/api/items/x%20y", "/api/items/q%23z"]
    assert all(r.url.query == b"" for r in sent)


def test_proxy_segments_plain_names_unchanged(routes, sent):
    assert routes.get("/api/apps/app_a/ui/items").status_code == 200
    assert routes.get("/api/apps/app_a/ui/items/42").status_code == 200
    assert routes.get("/api/apps/app_a/ui/items/abc-2").status_code == 200
    assert [_raw_target(r) for r in sent] == ["/api/items", "/api/items/42", "/api/items/abc-2"]
