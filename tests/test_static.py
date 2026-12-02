"""Structure checks for the web page's static files (REQ-026 to REQ-033).

The server does not exist in this task, so the files are read from disk. The
behaviour in a real browser is judged in evaluation (plan.md, test strategy).
"""

import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / "src" / "denoise" / "static"
FILES = ("index.html", "app.js", "style.css")


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.elements = {}
        self.scripts = []
        self.styles = []
        self.labelled = set()

    def handle_starttag(self, tag, attrs):
        attributes = {name: value or "" for name, value in attrs}
        if "id" in attributes:
            self.elements[attributes["id"]] = (tag, attributes)
        if tag == "label" and "for" in attributes:
            self.labelled.add(attributes["for"])
        if tag == "script" and "src" in attributes:
            self.scripts.append(attributes["src"])
        if tag == "link" and "stylesheet" in attributes.get("rel", "").split():
            self.styles.append(attributes["href"])


@pytest.fixture(scope="module")
def page():
    parser = Page()
    parser.feed((STATIC / "index.html").read_text())
    return parser


@pytest.fixture(scope="module")
def script():
    return (STATIC / "app.js").read_text()


def element(page, element_id, tag):
    assert element_id in page.elements, f"#{element_id} is missing"
    found, attributes = page.elements[element_id]
    assert found == tag, f"#{element_id} is <{found}>, expected <{tag}>"
    return attributes


# REQ-033
def test_page_loads_its_own_script_and_style_by_absolute_path(page):
    assert page.scripts == ["/static/app.js"]
    assert page.styles == ["/static/style.css"]


# REQ-033
@pytest.mark.parametrize("name", FILES)
def test_no_file_refers_to_another_host(name):
    text = (STATIC / name).read_text()
    # Any absolute http(s) URL, or a quoted protocol-relative one.
    assert not re.search(r"""https?://|["'(=]//[a-z0-9\[]""", text, re.IGNORECASE)
    assert not re.search(r"@import|@font-face", text)


# REQ-026
def test_image_can_be_picked_or_dropped(page, script):
    picker = element(page, "file", "input")
    assert picker["type"] == "file"
    assert "file" in page.labelled
    element(page, "drop", "label")
    for event in ("dragover", "drop"):
        assert f'"{event}"' in script
    assert "dataTransfer.files" in script
    assert 'fileInput.value = ""' in script


# REQ-027
def test_filter_select_and_parameters_come_from_the_api(page, script):
    element(page, "filter", "select")
    assert "filter" in page.labelled
    element(page, "params", "div")
    assert '"/api/filters"' in script
    for field in ("p.min", "p.max", "p.default"):
        assert field in script
    assert '"odd integer" ? 2' in script


# REQ-028, REQ-029
def test_original_and_filtered_previews_are_shown_side_by_side(page, script):
    for name in ("original", "filtered"):
        element(page, f"{name}-img", "img")
    element(page, "apply", "button")
    assert '"/api/preview"' in script
    assert '"/api/denoise"' in script
    assert 'set("output", "preview")' in script
    css = (STATIC / "style.css").read_text()
    two_columns = r"grid-template-columns:\s*repeat\(2,\s*minmax\(0,\s*1fr\)\)"
    assert re.search(r"\.compare\s*\{[^}]*" + two_columns, css)


# REQ-030
def test_busy_indicator_and_disabled_apply(page, script):
    busy = element(page, "busy", "p")
    assert busy["role"] == "status"
    assert "apply.disabled" in script


# REQ-031
def test_error_messages_are_announced(page, script):
    assert element(page, "error", "p")["role"] == "alert"
    assert "body.error" in script


# REQ-032
def test_download_saves_full_fidelity_file_with_server_filename(page, script):
    assert element(page, "download", "button")["disabled"] == ""
    assert '"Content-Disposition"' in script
    assert ".download = " in script
