"""Structure checks for the web page's static files (REQ-026 to REQ-033).

The page's behaviour is tested in test_page.py, by running app.js.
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
def test_image_can_be_picked_or_dropped(page):
    assert element(page, "file", "input")["type"] == "file"
    assert "file" in page.labelled
    element(page, "drop", "label")


# REQ-027
def test_filter_select_and_parameters_have_a_place(page):
    element(page, "filter", "select")
    assert "filter" in page.labelled
    element(page, "params", "div")


# REQ-029
def test_original_and_filtered_previews_are_side_by_side(page):
    for name in ("original", "filtered"):
        element(page, f"{name}-img", "img")
    element(page, "apply", "button")
    css = (STATIC / "style.css").read_text()
    two_columns = r"grid-template-columns:\s*repeat\(2,\s*minmax\(0,\s*1fr\)\)"
    assert re.search(r"\.compare\s*\{[^}]*" + two_columns, css)


# REQ-028, REQ-029: a pane shows its image only once app.js marks it has-image;
# until then its placeholder shows. test_page.py checks app.js sets the class.
def test_pane_shows_its_image_only_with_the_has_image_class(page):
    css = (STATIC / "style.css").read_text()
    rule = re.search(
        r"\.pane:not\(\.has-image\) img,\s*\.pane\.has-image \.empty\s*\{([^}]*)\}", css
    )
    assert rule and re.search(r"display:\s*none", rule[1])
    for name in ("original", "filtered"):
        assert "pane" in element(page, name, "figure")["class"].split()


# REQ-030, REQ-031
def test_busy_and_error_messages_are_announced(page):
    assert element(page, "busy", "p")["role"] == "status"
    assert element(page, "error", "p")["role"] == "alert"


# REQ-032
def test_download_starts_disabled(page):
    assert element(page, "download", "button")["disabled"] == ""
