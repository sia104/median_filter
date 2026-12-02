"""Behaviour of the web page (REQ-026 to REQ-032).

app.js runs unchanged in V8 (mini-racer) against index.html, with a small fake
DOM and a fake fetch (fake_browser.js). Each test releases the server's replies
itself, so it can hold a request open or answer requests out of order.
"""

import json
from html.parser import HTMLParser
from pathlib import Path

import pytest
from py_mini_racer import MiniRacer

STATIC = Path(__file__).resolve().parents[1] / "src" / "denoise" / "static"
FAKE_BROWSER = Path(__file__).with_name("fake_browser.js")
VOID = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "source",
    "track",
    "wbr",
}

FILTERS = [
    {
        "name": "median",
        "params": [
            {"name": "size", "type": "odd integer", "min": 3, "max": 15, "default": 3}
        ],
    },
    {
        "name": "nlm",
        "params": [
            {"name": "h", "type": "float", "min": 0.01, "max": 1.0, "default": 0.1},
            {
                "name": "patch_size",
                "type": "odd integer",
                "min": 3,
                "max": 9,
                "default": 5,
            },
            {
                "name": "patch_distance",
                "type": "integer",
                "min": 1,
                "max": 15,
                "default": 6,
            },
        ],
    },
]


class Tree(HTMLParser):
    """index.html as nested {tag, attrs, text, children} for the fake DOM."""

    def __init__(self):
        super().__init__()
        self.root = {"tag": "#document", "attrs": {}, "text": "", "children": []}
        self.open = [self.root]

    def handle_starttag(self, tag, attrs):
        node = {
            "tag": tag,
            "attrs": {k: v or "" for k, v in attrs},
            "text": "",
            "children": [],
        }
        self.open[-1]["children"].append(node)
        if tag not in VOID:
            self.open.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.open.pop()

    def handle_endtag(self, tag):
        if tag not in VOID and self.open[-1]["tag"] == tag:
            self.open.pop()

    def handle_data(self, data):
        self.open[-1]["text"] += data.strip()


class Browser:
    def __init__(self):
        tree = Tree()
        tree.feed((STATIC / "index.html").read_text())
        self.ctx = MiniRacer()
        self.ctx.eval(FAKE_BROWSER.read_text())
        self.ctx.eval(f"__load({json.dumps(tree.root)})")
        self.ctx.eval((STATIC / "app.js").read_text())

    def js(self, expression):
        return json.loads(self.ctx.eval(f"JSON.stringify({expression}) ?? 'null'"))

    def el(self, element_id, prop):
        return self.js(
            f"document.getElementById({json.dumps(element_id)})[{json.dumps(prop)}]"
        )

    def attr(self, element_id, name):
        return self.js(
            f"document.getElementById({json.dumps(element_id)}).getAttribute({json.dumps(name)})"
        )

    @property
    def requests(self):
        return self.js(
            "__browser.requests.map(({url, method, fields}) => ({url, method, fields}))"
        )

    @property
    def downloads(self):
        return self.js("__browser.downloads")

    def reply(self, index, **response):
        self.ctx.eval(f"__reply({index}, {json.dumps(response)})")

    def finish_body(self, index):
        self.ctx.eval(f"__finishBody({index})")

    def choose(self, name):
        file = json.dumps({"name": name})
        self.ctx.eval(f"""{{
            const input = document.getElementById("file");
            input.files = [{file}];
            input.dispatch("change");
        }}""")
        return len(self.requests) - 1

    def drop(self, name):
        file = json.dumps({"name": name})
        self.ctx.eval(
            f'document.getElementById("drop").dispatch("drop", {{dataTransfer: {{files: [{file}]}}}})'
        )
        return len(self.requests) - 1

    def click(self, element_id):
        self.ctx.eval(f"document.getElementById({json.dumps(element_id)}).click()")
        return len(self.requests) - 1

    def select_filter(self, name):
        """Picks a filter as a user can: one of the options of the enabled select."""
        self.ctx.eval(f'document.getElementById("filter").pick({json.dumps(name)})')

    def filter_options(self):
        return self.js("""document.getElementById("filter").options.map(
            (option) => [option.value, option.textContent])""")

    def shows(self, pane):
        """What a pane shows: style.css shows its img only while the pane has the
        has-image class, and its placeholder only while it hasn't
        (test_static.py checks that rule)."""
        if not self.js(
            f"document.getElementById({json.dumps(pane)}).classList.contains('has-image')"
        ):
            return "placeholder"
        return self.el(f"{pane}-img", "src")

    def params(self):
        return self.js("""[...document.getElementById("params").querySelectorAll("input")].map((input) => ({
            name: input.name, type: input.type, min: input.min, max: input.max, step: input.step,
            value: input.value, hint: document.getElementById(input.getAttribute("aria-describedby"))?.textContent,
        }))""")

    def set_param(self, name, value):
        self.ctx.eval(f"""{{
            const input = document.getElementById("param-{name}");
            input.value = {json.dumps(value)};
            input.dispatch("input");
        }}""")


@pytest.fixture
def browser():
    page = Browser()
    assert page.requests == [{"url": "/api/filters", "method": "GET", "fields": None}]
    page.reply(0, json=FILTERS)
    return page


@pytest.fixture
def chosen(browser):
    """scan.png is chosen and its preview shown."""
    browser.reply(browser.choose("scan.png"), blob="scan-preview")
    return browser


@pytest.fixture
def applied(chosen):
    """The median filter is applied to scan.png and its preview shown."""
    chosen.reply(chosen.click("apply"), blob="scan-filtered")
    return chosen


def fields(request):
    return dict(request["fields"])


# REQ-027
def test_filter_select_offers_the_filters_the_server_lists():
    page = Browser()
    assert page.el("filter", "disabled") is True
    assert page.filter_options() == []
    page.reply(0, json=FILTERS)
    assert page.el("filter", "disabled") is False
    assert page.filter_options() == [
        ["median", "Median"],
        ["nlm", "Non-local means"],
    ]
    assert page.el("filter", "value") == "median"  # the first is selected


# REQ-027
def test_one_input_per_parameter_of_the_selected_filter(browser):
    assert browser.params() == [
        {
            "name": "size",
            "type": "number",
            "min": 3,
            "max": 15,
            "step": 2,
            "value": 3,
            "hint": "3–15, odd",
        },
    ]
    browser.select_filter("nlm")
    assert browser.params() == [
        {
            "name": "h",
            "type": "number",
            "min": 0.01,
            "max": 1,
            "step": "any",
            "value": 0.1,
            "hint": "0.01–1",
        },
        {
            "name": "patch_size",
            "type": "number",
            "min": 3,
            "max": 9,
            "step": 2,
            "value": 5,
            "hint": "3–9, odd",
        },
        {
            "name": "patch_distance",
            "type": "number",
            "min": 1,
            "max": 15,
            "step": 1,
            "value": 6,
            "hint": "1–15",
        },
    ]


# REQ-026, REQ-028
@pytest.mark.parametrize("how", ["choose", "drop"])
def test_chosen_image_is_previewed(browser, how):
    index = getattr(browser, how)("scan.png")
    assert browser.requests[index] == {
        "url": "/api/preview",
        "method": "POST",
        "fields": [["image", "file:scan.png"]],
    }
    assert browser.shows("original") == "placeholder"
    browser.reply(index, blob="scan-preview")
    assert browser.shows("original") == "blob:scan-preview"
    assert browser.shows("filtered") == "placeholder"
    assert browser.el("file-name", "textContent") == "scan.png"


# REQ-029, REQ-024
def test_apply_sends_the_chosen_settings_and_shows_the_filtered_preview(chosen):
    chosen.set_param("size", "5")
    index = chosen.click("apply")
    request = chosen.requests[index]
    assert (request["url"], request["method"]) == ("/api/denoise", "POST")
    assert fields(request) == {
        "image": "file:scan.png",
        "filter": "median",
        "size": "5",
        "output": "preview",
    }
    chosen.reply(index, blob="scan-filtered")
    assert chosen.shows("original") == "blob:scan-preview"
    assert chosen.shows("filtered") == "blob:scan-filtered"
    assert chosen.el("filtered-meta", "textContent") == "Median · size 5"


# REQ-027, REQ-029: the filter the user picks is the one applied.
def test_apply_sends_the_picked_filter_and_its_parameters(chosen):
    chosen.select_filter("nlm")
    chosen.set_param("h", "0.25")
    index = chosen.click("apply")
    assert fields(chosen.requests[index]) == {
        "image": "file:scan.png",
        "filter": "nlm",
        "h": "0.25",
        "patch_size": "5",
        "patch_distance": "6",
        "output": "preview",
    }
    chosen.reply(index, blob="scan-filtered")
    assert chosen.el("filtered-meta", "textContent") == (
        "Non-local means · h 0.25, patch_size 5, patch_distance 6"
    )


# REQ-027: like a browser, the page sends nothing while a value breaks its limits.
@pytest.mark.parametrize(
    ("name", "value"),
    [("size", "4"), ("size", "1"), ("size", "17"), ("size", "")],
)
def test_apply_sends_nothing_while_a_parameter_is_out_of_its_limits(
    chosen, name, value
):
    before = len(chosen.requests)
    chosen.set_param(name, value)
    chosen.click("apply")
    assert len(chosen.requests) == before
    chosen.set_param(name, "5")
    assert chosen.click("apply") == before


# REQ-030
def test_apply_is_disabled_and_busy_shown_while_a_request_is_pending(browser):
    assert browser.el("apply", "disabled") is True  # no image yet
    preview = browser.choose("scan.png")
    assert browser.el("apply", "disabled") is True
    assert browser.el("busy", "textContent") == "Working…"
    browser.reply(preview, blob="scan-preview")
    assert browser.el("apply", "disabled") is False
    assert browser.el("busy", "textContent") == ""

    denoise = browser.click("apply")
    assert browser.el("apply", "disabled") is True
    assert browser.el("busy", "textContent") == "Working…"
    assert browser.attr("compare", "aria-busy") == "true"
    assert browser.click("apply") == denoise  # a second click sends nothing
    browser.reply(denoise, blob="scan-filtered")
    assert browser.el("apply", "disabled") is False
    assert browser.el("busy", "textContent") == ""
    assert browser.attr("compare", "aria-busy") == "false"


# REQ-030: a failed request also ends the busy state.
def test_apply_is_enabled_again_after_a_failed_request(chosen):
    chosen.reply(chosen.click("apply"), status=500, statusText="Internal Server Error")
    assert chosen.el("apply", "disabled") is False
    assert (
        chosen.el("error", "textContent")
        == "The server answered 500 Internal Server Error."
    )


# REQ-031
def test_server_error_message_is_shown(chosen):
    index = chosen.click("apply")
    assert fields(chosen.requests[index])["size"] == "3"  # a valid request
    message = "The image could not be filtered: out of memory."
    chosen.reply(index, status=500, json={"error": message})
    assert chosen.el("error", "textContent") == message
    assert chosen.shows("filtered") == "placeholder"


# REQ-032
def test_download_requests_the_full_fidelity_file(applied):
    assert applied.el("download", "disabled") is False
    index = applied.click("download")
    assert fields(applied.requests[index]) == {
        "image": "file:scan.png",
        "filter": "median",
        "size": "3",
    }


# REQ-032, REQ-008: the saved name is the server's, preferring RFC 6266 filename*.
# Each name differs from the one the page would make up (scan_median.png).
@pytest.mark.parametrize(
    ("header", "saved"),
    [
        ('attachment; filename="scan-2_median.png"', "scan-2_median.png"),
        ("attachment; filename=scan-2_median.png", "scan-2_median.png"),
        ("attachment;filename = scan-2_median.png ", "scan-2_median.png"),
        (r'attachment; filename="scan \"A\"_median.png"', 'scan "A"_median.png'),
        (r'attachment; filename="a\\b;c_median.png"', r"a\b;c_median.png"),
        (
            "attachment; filename=\"cafe_median.tif\"; filename*=UTF-8'en'caf%C3%A9_median.tif",
            "café_median.tif",
        ),
        (
            "attachment; filename*=utf-8''caf%C3%A9_median.tif; filename=\"cafe_median.tif\"",
            "café_median.tif",
        ),
        ("attachment; filename*=UTF-8''scan%20one_median.png", "scan one_median.png"),
    ],
)
def test_download_saves_under_the_server_filename(applied, header, saved):
    index = applied.click("download")
    applied.reply(index, blob="scan-full", headers={"Content-Disposition": header})
    assert applied.downloads == [{"name": saved, "href": "blob:scan-full"}]


# REQ-032: without a name from the server the page makes up the REQ-008 one.
def test_download_without_a_server_filename_uses_the_req_008_name(applied):
    applied.reply(applied.click("download"), blob="scan-full")
    assert applied.downloads == [{"name": "scan_median.png", "href": "blob:scan-full"}]


# Each test below answers a request for an earlier image only after a newer image
# is chosen: the page must keep showing, and filtering, the newer image.


def test_late_preview_of_an_earlier_image_is_dropped(browser):
    first = browser.choose("a.png")
    browser.reply(
        first, blob="a-preview", holdBody=True
    )  # headers in, body still streaming
    second = browser.choose("b.png")
    browser.reply(second, blob="b-preview")
    browser.finish_body(first)
    assert browser.shows("original") == "blob:b-preview"
    assert browser.el("file-name", "textContent") == "b.png"
    apply = browser.click("apply")
    assert fields(browser.requests[apply])["image"] == "file:b.png"


def test_late_error_of_an_earlier_image_is_dropped(browser):
    first = browser.choose("a.png")
    second = browser.choose("b.png")
    browser.reply(second, blob="b-preview")
    browser.reply(first, status=415, json={"error": "a.png is not a supported image"})
    assert browser.el("error", "textContent") == ""
    assert browser.el("file-name", "textContent") == "b.png"
    assert browser.el("apply", "disabled") is False


def test_late_filtered_preview_of_an_earlier_image_is_dropped(chosen):
    apply = chosen.click("apply")
    chosen.reply(apply, blob="scan-filtered", holdBody=True)
    chosen.reply(chosen.choose("b.png"), blob="b-preview")
    chosen.finish_body(apply)
    assert chosen.shows("filtered") == "placeholder"
    assert chosen.el("download", "disabled") is True


# REQ-032: a download the user asked for is still saved, under its own name, even
# if another image is chosen before it arrives.
def test_download_started_before_choosing_another_image_is_still_saved(applied):
    download = applied.click("download")
    applied.reply(
        download,
        blob="scan-full",
        headers={"Content-Disposition": 'attachment; filename="scan_median.png"'},
        holdBody=True,
    )
    applied.reply(applied.choose("b.png"), blob="b-preview")
    applied.finish_body(download)
    assert applied.downloads == [{"name": "scan_median.png", "href": "blob:scan-full"}]
    assert applied.shows("original") == "blob:b-preview"
