"""The web page in headless Firefox against the real server (REQ-026, REQ-028, REQ-029).

These cover what the fake DOM of test_page.py cannot: navigation, CSS layout and
the browser's own file input. Without Firefox and geckodriver they skip, except
when the CI environment variable is set, where they fail instead.
"""

import base64
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from pathlib import Path

import pytest
from PIL import Image
from selenium import webdriver
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.common.by import By
from selenium.webdriver.firefox.service import Service
from selenium.webdriver.support.ui import WebDriverWait

PROJECT = Path(__file__).resolve().parents[1]
TIMEOUT = 15

# Ubuntu's Firefox snap. Selenium Manager would hand geckodriver /usr/bin/firefox,
# a shell script it refuses, so the snap's own geckodriver starts the browser.
# The confined browser cannot read the host's /tmp, but it can read its own
# data directory, so the images it uploads are written there.
SNAP_FIREFOX = Path("/snap/bin/firefox").exists()
SNAP_GECKODRIVER = "/snap/bin/firefox.geckodriver"
SNAP_FIREFOX_DATA = Path.home() / "snap" / "firefox" / "common"


@pytest.fixture(scope="module")
def base_url(tmp_path_factory):
    """`uv run denoise-web` on a free port, as the README starts it."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    log_path = tmp_path_factory.mktemp("server") / "server.log"
    command = ["uv", "run", "denoise-web", "--port", str(port)]
    with (
        log_path.open("wb") as log,
        subprocess.Popen(
            command, cwd=PROJECT, stdout=log, stderr=log, start_new_session=True
        ) as process,
    ):
        try:
            deadline = time.monotonic() + 30
            while True:
                if process.poll() is not None:
                    pytest.fail(f"{command} exited early:\n{log_path.read_text()}")
                try:
                    socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        pytest.fail(f"{command} did not listen on port {port}")
                    time.sleep(0.05)
            yield f"http://127.0.0.1:{port}/"
        finally:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            process.wait(timeout=10)


@pytest.fixture(scope="module")
def browser():
    options = webdriver.FirefoxOptions()
    options.add_argument("-headless")
    service = Service(SNAP_GECKODRIVER) if SNAP_FIREFOX else None
    # Offline: use the installed Firefox and geckodriver, never download them.
    with pytest.MonkeyPatch.context() as env:
        env.setenv("SE_OFFLINE", "true")
        try:
            driver = webdriver.Firefox(options=options, service=service)
        except WebDriverException as error:
            reason = f"Headless Firefox with geckodriver is unavailable: {error.msg}"
            if os.environ.get("CI"):
                pytest.fail(reason)
            pytest.skip(reason)
    yield driver
    driver.quit()


@pytest.fixture(scope="module")
def images(tmp_path_factory):
    """Two PNGs of different sizes, in a directory the browser can read."""
    if SNAP_FIREFOX:
        SNAP_FIREFOX_DATA.mkdir(parents=True, exist_ok=True)
        directory = Path(tempfile.mkdtemp(prefix="denoise-", dir=SNAP_FIREFOX_DATA))
    else:
        directory = tmp_path_factory.mktemp("images")
    paths = {}
    for name, size, colour in [
        ("a.png", (40, 30), (200, 60, 60)),
        ("b.png", (24, 36), (40, 90, 200)),
    ]:
        paths[name] = directory / name
        Image.new("RGB", size, colour).save(paths[name])
    yield paths
    if SNAP_FIREFOX:
        shutil.rmtree(directory)


def wait_for(driver, script, message, *args):
    WebDriverWait(driver, TIMEOUT).until(
        lambda d: d.execute_script(script, *args), message
    )


def open_app(driver, url, width):
    driver.set_window_size(width, 900)
    driver.get(url)
    wait_for(
        driver,
        "return !document.getElementById('filter').disabled",
        "The filters never loaded",
    )


def pick(driver, path):
    driver.find_element(By.ID, "file").send_keys(str(path))


def wait_for_original(driver, path):
    with Image.open(path) as image:
        width, height = image.size
    expected = f"{path.name} · {width} × {height} px"
    wait_for(
        driver,
        "const [width, height, meta] = arguments;"
        "const img = document.getElementById('original-img');"
        "return img.naturalWidth === width && img.naturalHeight === height"
        " && document.getElementById('original-meta').textContent === meta;",
        f"The original pane never showed {expected!r}",
        width,
        height,
        expected,
    )


def apply_filter(driver):
    """Click Apply; wait for the filtered preview or for the page to be replaced."""
    driver.execute_script("window.pageToken = 'this page'")
    driver.find_element(By.ID, "apply").click()
    wait_for(
        driver,
        "if (window.pageToken !== 'this page') return true;"
        "const img = document.getElementById('filtered-img');"
        "return document.getElementById('filtered').classList.contains('has-image')"
        " && img.complete && img.naturalWidth > 0;",
        "The filtered preview never appeared",
    )


# F13, REQ-029: the form's submit must not navigate away and lose the previews.
def test_apply_shows_both_previews_without_leaving_the_page(browser, base_url, images):
    open_app(browser, base_url, 1280)
    pick(browser, images["a.png"])
    wait_for_original(browser, images["a.png"])

    apply_filter(browser)

    assert browser.current_url == base_url
    assert browser.execute_script("return window.pageToken") == "this page"
    for pane in ("original-img", "filtered-img"):
        assert browser.find_element(By.ID, pane).is_displayed()
    assert browser.find_element(By.ID, "filtered-meta").text == "Median · size 3"


# F14, REQ-029. The panes stay side by side at every width; below 760px the
# controls move from a sidebar to above the comparison.
@pytest.mark.parametrize("width, controls_above", [(1280, False), (550, True)])
def test_previews_are_side_by_side(browser, base_url, images, width, controls_above):
    open_app(browser, base_url, width)
    pick(browser, images["a.png"])
    wait_for_original(browser, images["a.png"])
    apply_filter(browser)

    viewport, controls, stage, original, filtered = browser.execute_script(
        "return [innerWidth, ...['#controls', '.stage', '#original', '#filtered']"
        ".map((s) => document.querySelector(s).getBoundingClientRect().toJSON())];"
    )
    assert (viewport <= 760) == controls_above, f"viewport is {viewport}px wide"
    assert original["right"] <= filtered["left"], "panes overlap horizontally"
    assert original["top"] < filtered["bottom"], "panes do not share a row"
    assert filtered["top"] < original["bottom"], "panes do not share a row"
    assert filtered["right"] <= viewport, "the filtered pane is off screen"
    if controls_above:
        assert controls["bottom"] <= stage["top"]
    else:
        assert controls["right"] <= stage["left"]


# F15, REQ-026/REQ-028: after a drop, picking the earlier file again must show it.
def test_picking_a_file_again_after_a_drop_shows_it(browser, base_url, images):
    open_app(browser, base_url, 1280)
    pick(browser, images["a.png"])
    wait_for_original(browser, images["a.png"])

    browser.execute_script(
        "const [name, data] = arguments;"
        "const bytes = Uint8Array.from(atob(data), (c) => c.charCodeAt(0));"
        "const transfer = new DataTransfer();"
        "transfer.items.add(new File([bytes], name, { type: 'image/png' }));"
        "document.getElementById('drop').dispatchEvent(new DragEvent('drop',"
        " { dataTransfer: transfer, bubbles: true, cancelable: true }));",
        "b.png",
        base64.b64encode(images["b.png"].read_bytes()).decode(),
    )
    wait_for_original(browser, images["b.png"])

    # The native picker fires `change` only when the selection differs, so the
    # input must not still hold a.png. geckodriver's send_keys fires `change`
    # every time and cannot show that on its own.
    files = browser.execute_script("return document.getElementById('file').files")
    assert len(files) == 0, "the file input still holds the first pick"
    pick(browser, images["a.png"])
    wait_for_original(browser, images["a.png"])
