"""
The viewer, driven in a headless Chromium over the DevTools protocol.

Needs Chromium or Chrome on the path. Deselected by default; run with
`uv run pytest -m browser`.
"""

import base64
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import dascore as dc
import pytest
from conftest import ALICE_KEY, VIEW_KEY, free_port, live
from test_map import write_inventory

from dastor.annotations import AnnotationStore
from dastor.app import create_app
from dastor.auth import hash_key
from dastor.cli import browse_settings
from dastor.config import Limits, Settings
from dastor.notebook import Viewer

websocket = pytest.importorskip("websocket")

pytestmark = pytest.mark.browser

_BROWSER = shutil.which("chromium") or shutil.which("google-chrome")


class Browser:
    """One headless page, with the mouse, the keyboard and a JS console."""

    def __init__(self, url: str):
        # A snap's Chromium can only write a profile under its own folder.
        snap = "snap" in os.path.realpath(_BROWSER)
        base = Path.home() / "snap/chromium/common" if snap else None
        self.profile = tempfile.mkdtemp(prefix="dastor-test-", dir=base)
        port = free_port()
        command = [
            _BROWSER,
            "--headless=new",
            f"--remote-debugging-port={port}",
            f"--user-data-dir={self.profile}",
            "--no-first-run",
            "--disable-gpu",
            "--window-size=1400,900",
            "--remote-allow-origins=*",
            "about:blank",
        ]
        self.process = subprocess.Popen(
            command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        self.errors: list[str] = []
        self._count = 0
        self.socket = None
        try:
            page = self._page(port)
            self.socket = websocket.create_connection(
                page["webSocketDebuggerUrl"], timeout=60, suppress_origin=True
            )
            for method in ("Page.enable", "Runtime.enable", "Log.enable"):
                self.call(method)
            self.call("Page.navigate", url=url)
        except BaseException:
            self.close()  # a browser which did not come up is not left running
            raise

    @staticmethod
    def _page(port: int) -> dict:
        """Return the browser's page target once it is listening."""
        for _ in range(150):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json") as reply:
                    return next(x for x in json.load(reply) if x["type"] == "page")
            except OSError, StopIteration:
                time.sleep(0.2)
        raise TimeoutError("the browser did not start")

    def call(self, method: str, **params) -> dict:
        """Send one protocol command and return its result."""
        self._count += 1
        number = self._count
        self.socket.send(json.dumps({"id": number, "method": method, "params": params}))
        while True:
            message = json.loads(self.socket.recv())
            if message.get("id") == number:
                if "error" in message:
                    raise RuntimeError(message["error"])
                return message.get("result", {})
            self._note(message)

    def _note(self, message: dict) -> None:
        """Keep the errors the page reports."""
        method, params = message.get("method"), message.get("params", {})
        if method == "Runtime.exceptionThrown":
            details = params["exceptionDetails"]
            text = details.get("exception", {}).get("description")
            self.errors.append(text or details.get("text"))
        elif method == "Runtime.consoleAPICalled" and params["type"] == "error":
            self.errors.append(str(params["args"]))
        elif method == "Log.entryAdded" and params["entry"]["level"] == "error":
            entry = params["entry"]
            self.errors.append(f"{entry['text']} {entry.get('url', '')}")

    def js(self, expression: str):
        """Return the value of a JavaScript expression (awaited)."""
        out = self.call(
            "Runtime.evaluate",
            expression=expression,
            returnByValue=True,
            awaitPromise=True,
        )
        if "exceptionDetails" in out:
            raise RuntimeError(out["exceptionDetails"])
        return out["result"].get("value")

    def wait(self, expression: str, timeout: float = 30) -> None:
        """Wait until a JavaScript expression is true."""
        end = time.time() + timeout
        while time.time() < end:
            if self.js(expression):
                return
            time.sleep(0.05)
        raise TimeoutError(expression)

    def settle(self) -> None:
        """Wait until every tile is answered, edits are saved and a frame drawn."""
        frame = (
            "new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
        )
        self.wait("window.dastorReady === true")
        self.js(frame)
        self.wait("window.dastorIdle()")
        self.js(frame)

    def _mouse(self, kind: str, x: float, y: float, **more) -> None:
        self.call("Input.dispatchMouseEvent", type=kind, x=x, y=y, **more)

    def click(self, x: float, y: float) -> None:
        """Click the left button at a point of the page."""
        self._mouse("mouseMoved", x, y)
        self._mouse("mousePressed", x, y, button="left", clickCount=1, buttons=1)
        self._mouse("mouseReleased", x, y, button="left", clickCount=1)

    def double_click(self, x: float, y: float) -> None:
        """Click the left button twice at a point of the page."""
        self.click(x, y)
        self._mouse("mousePressed", x, y, button="left", clickCount=2, buttons=1)
        self._mouse("mouseReleased", x, y, button="left", clickCount=2)

    def drag(self, start: tuple, end: tuple, button: str = "left") -> None:
        """Drag with a button (left or middle) from one point to another."""
        (x0, y0), (x1, y1) = start, end
        held = {"button": button, "buttons": {"left": 1, "middle": 4}[button]}
        self._mouse("mouseMoved", x0, y0)
        self._mouse("mousePressed", x0, y0, clickCount=1, **held)
        for step in range(1, 7):
            x, y = x0 + (x1 - x0) * step / 6, y0 + (y1 - y0) * step / 6
            self._mouse("mouseMoved", x, y, **held)
        self._mouse("mouseReleased", x1, y1, button=button, clickCount=1)

    def type(self, text: str) -> None:
        """Type text into whatever has the focus."""
        self.call("Input.insertText", text=text)

    def right_click(self, x: float, y: float) -> None:
        """Click the right button at a point of the page."""
        self._mouse("mouseMoved", x, y)
        self._mouse("mousePressed", x, y, button="right", clickCount=1, buttons=2)
        self._mouse("mouseReleased", x, y, button="right", clickCount=1)

    def wheel(self, x: float, y: float, delta: float) -> None:
        """Turn the wheel at a point of the page."""
        self._mouse("mouseWheel", x, y, deltaX=0, deltaY=delta)

    def key(self, key: str, code: int, modifiers: int = 0) -> None:
        """Press and release a key (modifier 2 is Ctrl)."""
        for kind in ("rawKeyDown", "keyUp"):
            self.call(
                "Input.dispatchKeyEvent",
                type=kind,
                key=key,
                windowsVirtualKeyCode=code,
                modifiers=modifiers,
            )

    def screenshot(self, path: Path) -> None:
        """Save a picture of the page."""
        data = self.call("Page.captureScreenshot", format="png")["data"]
        path.write_bytes(base64.b64decode(data))

    def close(self) -> None:
        """Close the page and remove its profile."""
        try:
            if self.socket is not None:
                self.socket.close()
        finally:
            self.process.terminate()
            self.process.wait(timeout=10)
            # Chromium's helpers can outlive it for a moment and rewrite files.
            for _ in range(20):
                shutil.rmtree(self.profile, ignore_errors=True)
                if not os.path.exists(self.profile):
                    break
                time.sleep(0.25)


@pytest.fixture
def served(viewer_settings):
    """The address of a real server on the viewer's directory."""
    with live(create_app(viewer_settings)) as address:
        yield address


@pytest.fixture
def page(served, viewer_settings):
    """The viewer open in a browser, with another user's set to look at."""
    if not _BROWSER:
        pytest.skip("no Chromium or Chrome on the path")
    row = {"feature_id": "auto_1", "time": "2024-05-01T00:00:05", "distance": 30.0}
    document = {
        "dims": ["distance", "time"],
        "acquisition_key": VIEW_KEY,
        "base_revision": 0,
        "annotations": [row],
        "features": [{"id": "auto_1", "label": "detected"}],
    }
    store = AnnotationStore(viewer_settings.annotations.path)
    store.save("detector", "auto", document, "detector")
    # thirty picks within a second and a few metres of each other
    rows = [
        {
            "feature_id": f"pick_{number}",
            "time": f"2024-05-01T00:03:30.{number:02d}",
            "distance": 100.0 + number / 10,
        }
        for number in range(30)
    ]
    crowd = {**document, "annotations": rows, "features": []}
    store.save("detector", "many", crowd, "detector")
    browser = Browser(f"{served}/viewer/")
    try:
        browser.settle()
        yield browser
        browser.js("1")  # reads any errors the page reported since the last call
    finally:
        browser.close()
    assert not browser.errors


def test_a_notebook_viewer_loads_with_its_token(viewer_dir, tmp_path):
    """The page of `dastor.view` sends its token: tiles and sets load."""
    if not _BROWSER:
        pytest.skip("no Chromium or Chrome on the path")
    viewer = Viewer(viewer_dir, tmp_path / "sets", port=0)
    browser = Browser(viewer.url)
    try:
        browser.settle()
        assert browser.js("S.levels.length") == 2
        assert browser.js("S.me") and not browser.js("S.listError")
        href = "document.querySelector('a[href*=token]')"
        browser.js("S.area = windowBounds(); renderArea()")
        browser.wait(f"{href} !== null")
        fetched = f"fetch({href}.href).then(r => r.status)"
        assert browser.js(fetched) == 200
    finally:
        browser.close()
        viewer.close()
    assert not browser.errors


class TestSigningIn:
    """A server with users offers its pages a sign-in; others don't."""

    def test_a_local_viewer_offers_none(self, page):
        assert page.js("$('btnAccount').hidden")
        asked = "fetch('../v1/session').then(r => r.status === 200 && r.json())"
        assert page.js(asked) == {"user": None, "sign_in": False, "trusting": False}

    def test_a_trusting_server_lists_its_users(self, viewer_settings):
        """Pick a name, or type a new one; a user with a key is asked for it."""
        if not _BROWSER:
            pytest.skip("no Chromium or Chrome on the path")
        config = viewer_settings.model_dump(mode="json") | {"trusting": True}
        config["annotations"]["anonymous_owner"] = None
        config["users"] = [{"name": "alice", "key_sha256": hash_key(ALICE_KEY)}]
        with live(create_app(Settings.model_validate(config))) as address:
            browser = Browser(f"{address}/viewer/")
            try:
                browser.wait("window.dastorReady === true")
                assert browser.js("$('btnAccount').textContent") == "Sign in"
                # a drawing tool asks who is drawing
                browser.js("setMode('point')")
                opened = "document.querySelector('dialog#signIn').open"
                assert browser.js(opened)
                users = "[...document.querySelectorAll('#signInUsers button')]"
                assert browser.js(f"{users}.map(b => b.dataset.user)") == ["alice"]
                key = "document.getElementById('inpKey')"
                browser.js(f"{users}[0].click()")  # alice has a key: it is asked for
                assert browser.js(f"{key}.hidden") is False
                name = "document.getElementById('inpUser')"
                browser.js(
                    f"{name}.value = 'carol'; {name}.dispatchEvent(new Event('input'))"
                )
                assert browser.js(f"{key}.hidden") is True  # a new name has none
                browser.js("document.querySelector('#signInForm').requestSubmit()")
                browser.wait("window.dastorReady === true && S.me === 'carol'")
                assert browser.js("$('btnAccount').textContent") == "carol"
            finally:
                browser.close()

    def test_a_closed_server_sends_visitors_to_sign_in(self, viewer_settings):
        """No data is for visitors: the viewer waits behind `/signin`."""
        if not _BROWSER:
            pytest.skip("no Chromium or Chrome on the path")
        config = viewer_settings.model_dump(mode="json")
        config["annotations"]["anonymous_owner"] = None
        config["spool"]["rules"] = [
            {"column": "tag", "pattern": ".*", "allow": ["user:*"]}
        ]
        config["users"] = [{"name": "alice", "key_sha256": hash_key(ALICE_KEY)}]
        with live(create_app(Settings.model_validate(config))) as address:
            view = f"#g={VIEW_KEY}&v=1714521610,0.05,0,0.2"
            browser = Browser(f"{address}/viewer/{view}")
            try:
                browser.wait("window.dastorReady === true")
                assert browser.js("location.pathname") == "/signin"
                opened = "document.querySelector('dialog#signIn').open"
                assert browser.js(opened)
                assert browser.js("document.querySelector('#btnSignInCancel').hidden")
                submit = "document.querySelector('#signInForm').requestSubmit()"
                key = "document.querySelector('#inpKey').value"
                browser.js(f"{key} = 'wrong'; {submit}")
                error = "document.querySelector('#signInError').textContent"
                browser.wait(f"{error}.includes('unknown')")
                browser.js(f"{key} = '{ALICE_KEY}'; {submit}")
                browser.wait(
                    "location.pathname === '/viewer/' && window.dastorReady === true"
                    " && S.levels.length === 2"
                )
                browser.settle()
                assert not browser.js(opened)
                assert browser.js("$('btnAccount').textContent") == "alice"
                assert browser.js("S.me") == "alice"
                # the view the address held came through the sign-in
                assert browser.js("S.view.x0") == pytest.approx(1714521610, abs=1)
                # the key is not where the page's scripts can read it
                stored = (
                    "document.cookie + JSON.stringify(localStorage)"
                    " + JSON.stringify(sessionStorage)"
                )
                assert ALICE_KEY not in browser.js(stored)
                states = browser.js(SCREEN_TILES)  # the ring round it may be empty
                assert states and set(states) == {"ok"}
                # signed in, /signin goes straight on, but never to another site
                for url in (
                    "about:blank",
                    f"{address}/signin?next=%2F%09%2Fevil.example",
                ):
                    browser.call("Page.navigate", url=url)
                    browser.wait(f"location.href.startsWith('{url[:12]}')")
                browser.wait(
                    "location.pathname === '/viewer/' && window.dastorReady === true"
                )
                assert browser.js("location.origin") == address
                browser.js("$('btnAccount').click()")  # who am I: switch, or sign out
                assert browser.js(opened)
                browser.js("document.getElementById('btnSignOut').click()")
                browser.wait("location.pathname === '/signin' && window.dastorReady")
                assert browser.js(opened)
            finally:
                browser.close()
        # only the wrong key's refusal
        assert not [x for x in browser.errors if not ("401" in x and "session" in x)]


# The states of the tiles on screen (the ring fetched round it may fall in a gap).
SCREEN_TILES = (
    "(() => { const l = activeLevel(), [zx, zy] = zooms(l);"
    " return visibleTiles(l, zx, zy).map(([ix, iy]) =>"
    " (tiles.get(tileKey(l, zx, zy, ix, iy)) || {}).st); })()"
)


def _pixel(page, time: str, distance: float) -> tuple[float, float]:
    """Return where a time and distance are drawn, in page pixels."""
    point = f"[x2px(parseTime('{time}')), y2px({distance})]"
    box = "cv.getBoundingClientRect()"
    x, y = page.js(
        f"(() => {{ const p = {point}, r = {box};"
        " return [p[0] + r.left, p[1] + r.top]; })()"
    )
    return x, y


def _saved(viewer_settings, name: str = "picks") -> dc.AnnotationSet:
    """Return the set the page saved, read from disk by DASCore."""
    return dc.annotations(viewer_settings.annotations.path / "me" / name)


def _new_set(page, name: str = "picks") -> None:
    """Make an annotation set through the page."""
    page.js(f"newSet('{name}')")
    page.settle()


class TestViewing:
    """The page shows the recording and moves through its levels."""

    def test_opens_on_the_coarse_level(self, page):
        """The whole recording is drawn from the coarse product, gap squeezed."""
        assert page.js("S.levels.map(l => levelName(l.p))") == ["max_100ms", "raw"]
        assert page.js("S.segs.length") == 2
        assert page.js("levelName(activeLevel().p)") == "max_100ms"
        states = page.js(SCREEN_TILES)  # the ring round it may be empty
        assert states and set(states) == {"ok"}

    def test_zooming_in_reaches_the_raw_level(self, page):
        """The wheel zooms to the finest product, whose tiles then load."""
        x, y = _pixel(page, "2024-05-01T00:00:10", 60)
        for _ in range(12):
            page.wheel(x, y, -200)
        page.settle()
        assert page.js("levelName(activeLevel().p)") == "raw"
        raw = "[...tiles.values()].filter(t => t.pid === activeLevel().p.id)"
        assert page.js(f"{raw}.some(t => t.st === 'ok')")
        value = page.js("valueAt(parseTime('2024-05-01T00:00:10'), 60)")
        assert isinstance(value, float)

    def test_arrow_keys_pan(self, page):
        """The arrows move the view a tenth of its size; up shows more distance."""
        before = page.js("[S.view.x0, S.view.y0, S.view.spp, S.view.ypp]")
        page.key("ArrowUp", 38)
        page.key("ArrowRight", 39)
        after = page.js("[S.view.x0, S.view.y0, S.view.spp, S.view.ypp]")
        size = page.js("[plotRect().w, plotRect().h]")
        assert after[0] == pytest.approx(before[0] + size[0] * before[2] / 10)
        assert after[1] == pytest.approx(before[1] + size[1] * before[3] / 10)
        page.key("ArrowDown", 40)
        page.key("ArrowLeft", 37)
        assert page.js("[S.view.x0, S.view.y0]") == pytest.approx(before[:2])

    def test_cog_menu_opens_over_the_plot_and_help_opens(self, page):
        """The cog opens the menu over the plot; "?" opens the keys."""
        wide = page.js("plotRect().w")
        assert page.js("document.getElementById('side').hidden") is True
        page.js("document.getElementById('btnMenu').click()")
        assert page.js("document.getElementById('side').hidden") is False
        assert page.js("plotRect().w") == pytest.approx(wide)  # over it, not beside
        page.key("Escape", 27)
        assert page.js("document.getElementById('side').hidden") is True
        page.key("p", 80)
        assert page.js("document.getElementById('side').hidden") is False
        x, y = _pixel(page, "2024-05-01T00:00:10", 60)
        page.click(x, y)  # a press on the plot closes it
        assert page.js("document.getElementById('side').hidden") is True
        assert page.js("document.getElementById('help').open") is False
        page.js("document.getElementById('btnHelp').click()")
        assert page.js("document.getElementById('help').open") is True
        assert "Space and drag" in page.js(
            "document.getElementById('help').textContent"
        )
        page.js("document.getElementById('btnHelpClose').click()")
        assert page.js("document.getElementById('help').open") is False

    def test_middle_button_drags_the_view(self, page):
        """The left button pans with the pan tool only; the middle one always."""
        start = _pixel(page, "2024-05-01T00:00:20", 60)
        end = (start[0] - 120, start[1] + 50)
        before = page.js("[S.view.x0, S.view.y0, S.view.spp, S.view.ypp]")
        assert page.js("S.mode") == "pan"  # the tool to begin with
        page.drag(start, end)
        after = page.js("[S.view.x0, S.view.y0]")
        assert after[0] == pytest.approx(before[0] + 120 * before[2])
        assert after[1] == pytest.approx(before[1] + 50 * before[3])
        page.drag(end, start)
        page.double_click(*start)  # which makes it the select tool
        assert page.js("S.mode") == "select"
        page.drag(start, end)  # a window, on nothing: the view stays
        assert page.js("[S.view.x0, S.view.y0]") == pytest.approx(before[:2])
        page.key("Escape", 27)
        assert page.js("S.mode") == "pan"
        for tool in ("select", "path"):
            page.js(f"setMode('{tool}')" if tool == "select" else "S.mode = 'path'")
            page.drag(start, end, button="middle")
            after = page.js("[S.view.x0, S.view.y0]")
            assert after[0] == pytest.approx(before[0] + 120 * before[2])
            assert after[1] == pytest.approx(before[1] + 50 * before[3])
            page.drag(end, start, button="middle")
        assert page.js("S.draft") is None  # panning placed no point

    def test_tab_pages_through_time(self, page):
        """Tab moves on by a screen less a small overlap; Shift+Tab goes back."""
        x, y = _pixel(page, "2024-05-01T00:00:10", 60)
        for _ in range(6):  # a few screens of the recording, to page through
            page.wheel(x, y, -200)
        page.settle()
        page.js("document.getElementById('btnAuto').focus()")  # wherever the focus is
        before, width = page.js("[S.view.x0, plotRect().w * S.view.spp]")
        near = {"rel": 0, "abs": width * 1e-4}  # times are large: a part of a screen
        page.key("Tab", 9)
        assert page.js("S.view.x0") == pytest.approx(before + width * 0.97, **near)
        page.key("Tab", 9, modifiers=8)
        assert page.js("S.view.x0") == pytest.approx(before, **near)
        for _ in range(40):  # paging stops at the end of the recording, and says so
            page.key("Tab", 9)
        end = page.js("tau(S.ext.x0) + displaySpan()")
        assert page.js("viewEnd().x1") == pytest.approx(end, **near)
        assert "end of the recording" in page.js(
            "document.getElementById('toast').textContent"
        )

    def test_tab_skips_gaps(self, page):
        """Tab fills the screen with data: it stops where data ends, then goes on
        to where it starts again; Shift+Tab does the same backwards."""
        x, y = _pixel(page, "2024-05-01T00:00:10", 60)
        for _ in range(6):
            page.wheel(x, y, -200)
        page.settle()
        runs = page.js("S.spans.map(([a, b]) => [tau(a), tau(b)])")
        assert len(runs) == 2
        (_, end), (start, _) = runs
        width = page.js("plotRect().w * S.view.spp")
        near = {"rel": 0, "abs": width * 1e-4}
        assert start - end > 0.05 * width  # a gap worth skipping at this zoom
        page.js("S.view.y0 = S.ext.y1 - 10 * S.view.ypp")  # mostly off the data
        page.settle()
        seen = [page.js("[S.view.x0, viewEnd().x1]")]
        for _ in range(40):  # through the first block, to where it ends
            page.key("Tab", 9)
            seen.append(page.js("[S.view.x0, viewEnd().x1]"))
            if seen[-1][1] >= end - 1e-6 * width:
                break
        # each press moves on, leaving nothing between two screens unseen
        for (a0, a1), (b0, _) in zip(seen, seen[1:], strict=False):
            assert a0 < b0 <= a1
        assert seen[-1][1] == pytest.approx(end, **near)  # its end at the right edge
        # along distance it came back over the data, its top at the data's
        assert page.js("viewEnd().y1 - S.view.y0 < S.ext.y1 - S.ext.y0")
        assert page.js("viewEnd().y1") == pytest.approx(page.js("S.ext.y1"))
        page.key("Tab", 9)  # over the gap, to the next block's start
        assert page.js("S.view.x0") == pytest.approx(start - 0.03 * width, **near)
        page.key("Tab", 9, modifiers=8)  # and back: the first block's end
        assert page.js("viewEnd().x1") == pytest.approx(end + 0.03 * width, **near)
        for _ in range(40):
            page.key("Tab", 9, modifiers=8)
        assert page.js("S.view.x0") == pytest.approx(runs[0][0], **near)
        assert "start of the recording" in page.js(
            "document.getElementById('toast').textContent"
        )

    def test_shapes_are_simplified_and_many_are_shaded(self, page):
        """
        A shape of a set not being edited is drawn with the vertices that
        show at this zoom, kept until it changes; past `DENSE` on screen a
        set is shaded by how many cover each pixel.
        """
        page.settle()
        straight = (
            "(() => { const f = {pts: Array.from({length: 50}, (_, i) =>"
            " [i * S.view.spp / 10, i * S.view.ypp / 10])}, a = simplified(f);"
            " return [a.length, a === simplified(f), a[0] === f.pts[0],"
            " a.at(-1) === f.pts.at(-1)]; })()"
        )
        assert page.js(straight) == [3, True, True, True]
        # a square of 100 pixels a side, ten vertices to a side, keeps its corners
        square = (
            "(() => { const u = 100 * S.view.spp, v = 100 * S.view.ypp, pts = [];"
            " for (const [ax, ay, bx, by] of [[0, 0, u, 0], [u, 0, u, v], [u, v, 0, v],"
            " [0, v, 0, 0]]) for (let i = 0; i < 10; i++)"
            " pts.push([ax + (bx - ax) * i / 10, ay + (by - ay) * i / 10]);"
            " const f = {pts}, first = simplified(f);"
            " const kept = first.map(p => pts.indexOf(p));"
            " S.view.spp *= 4; const again = simplified(f) !== first;"
            " S.view.spp /= 4; return [kept, again]; })()"
        )
        kept, again = page.js(square)
        assert {0, 10, 20, 30} <= set(kept) and len(kept) <= 6
        assert again is True  # worked out again for the new zoom
        # a stretch doubling back is kept: its turn is far from the segment
        back = (
            "(() => { const pts = [[0, 0], [100, 100], [80, 0], [20, 0], [40, 0]]"
            ".map(([x, y]) => [untau(S.view.x0 + x * S.view.spp), y * S.view.ypp]);"
            " return simplified({pts}).map(p => pts.indexOf(p)); })()"
        )
        assert 3 in page.js(back)
        # drawn as part of the set being edited, a feature forgets what was kept
        edited = (
            "(() => { const f = {kind: 'path', cols: {}, pts: [[1, 1], [2, 2],"
            " [3, 3], [4, 4], [5, 5]]}; simplified(f); const had = !!f.lod;"
            " drawFeature(f, '#ffffff', 0, plotRect(), true); return [had, f.lod]; })()"
        )
        assert page.js(edited) == [True, None]
        # two points of a group far apart are shaded each, not what lies between
        parts = (
            "featureParts({kind: 'group', pts: [[S.view.x0, S.view.y0],"
            " [px2x(plotRect().x + 300), S.view.y0]]}, null, plotRect()).length"
        )
        assert page.js(parts) == 2
        count = (
            "window.shaded = 0; const d1 = drawDensity;"
            " drawDensity = (...a) => { window.shaded++; return d1(...a); }"
        )
        page.js(count)
        page.js("annLayer.key = ''; lastMove = 0; draw()")
        assert page.js("window.shaded") == 0
        page.js("DENSE = 0; annLayer.key = ''; draw()")
        assert page.js("window.shaded") >= 1

    def test_sets_not_being_edited_are_drawn_once(self, page):
        """
        On a still view the sets not being edited are drawn once, and that
        reused; a change to what is shown, or a move, draws them again.
        """
        page.settle()
        count = (
            "window.drawn = 0; const d0 = drawSet;"
            " drawSet = (...a) => { window.drawn++; return d0(...a); }"
        )
        page.js(count)
        page.js("annLayer.key = ''; lastMove = 0; draw(); draw(); draw()")
        assert page.js("S.active") is None
        assert page.js("window.drawn") == 2  # the two sets, once each
        assert page.js("S.clusters.length") == 1  # the crowd, still there to click
        page.js("S.sets.find(s => s.name === 'many').visible = false; draw(); draw()")
        assert page.js("window.drawn") == 3  # the one left
        assert page.js("S.clusters.length") == 0
        page.js("moved(); S.view.x0 += 10 * S.view.spp; draw()")  # moving: quickly
        assert page.js("window.drawn") == 4
        page.js("lastMove = 0; draw(); draw()")  # settled: once more, in full
        assert page.js("window.drawn") == 5
        page.js("moved(); draw(); lastMove = 0; draw()")  # back where it was drawn
        assert page.js("window.drawn") == 6
        # a set read again is drawn again, though as many features as before
        page.js("const s = S.sets.find(s => s.name === 'auto'); s.feats = [...s.feats]")
        page.js("draw()")
        assert page.js("window.drawn") == 7

    def test_level_bar_holds_a_level_and_back_returns(self, page):
        """The status bar's control holds the view on a level; `b` goes back."""
        names = page.js(
            "[...document.getElementById('levelBar').children].map(b => b.textContent)"
        )
        assert names == ["auto", "2", "1", "0"]  # 1 the finest; 0, raw, waits greyed
        page.js("document.getElementById('levelBar').children[2].click()")
        page.settle()
        assert page.js("levelName(activeLevel().p)") == "raw"
        assert page.js("document.querySelector('#levelBar .pinned').textContent") == "1"
        # held on raw, no other level stands in while its tiles load
        x, y = _pixel(page, "2024-05-01T00:00:10", 60)
        page.wheel(x, y, -200)
        page.js(
            "S.frames = []; const d0 = drawTile;"
            " drawTile = (t, off) => { S.frames.push(t.pid); d0(t, off); }; draw()"
        )
        assert page.js("S.frames.every(id => id === S.pin)") is True
        page.settle()
        page.js("draw()")
        assert page.js("S.frames.length > 0 && S.frames.every(id => id === S.pin)")
        page.js("wholeView()")
        page.js("document.getElementById('levelBar').children[0].click()")
        page.settle()
        assert page.js("S.pin") is None
        assert page.js("levelName(activeLevel().p)") == "max_100ms"

        whole = page.js("[S.view.x0, S.view.spp]")
        x, y = _pixel(page, "2024-05-01T00:00:10", 60)
        for _ in range(5):
            page.wheel(x, y, -200)
        page.key("w", 87)  # fit: a jump, so the zoomed view is kept to come back to
        assert page.js("[S.view.x0, S.view.spp]") == pytest.approx(whole)
        page.key("b", 66)
        assert page.js("S.view.spp") < whole[1] / 2

    def test_measure_gives_each_axis_and_the_velocity(self, page):
        """Two clicks measure along each axis; the slope along time is a velocity."""
        page.js("document.getElementById('btnMeasure').click()")
        page.wait("S.mode === 'measure'")
        page.click(*_pixel(page, "2024-05-01T00:00:10", 20))
        page.click(*_pixel(page, "2024-05-01T00:00:30", 120))
        a, b = page.js("[S.measure.a, S.measure.b]")
        assert b[0] - a[0] == pytest.approx(20, rel=0.05)
        assert b[1] - a[1] == pytest.approx(100, rel=0.05)
        lines = page.js("measureText(S.measure.a, S.measure.b)")
        speed = (b[1] - a[1]) / (b[0] - a[0])
        assert lines[2].startswith(f"{float(f'{speed:.4g}'):g} m/s")
        assert "km/h" in lines[2]
        page.click(
            *_pixel(page, "2024-05-01T00:00:40", 50)
        )  # a third click starts again
        assert page.js("S.measure.b") is None
        page.key("Escape", 27)
        assert page.js("S.measure") is None
        page.key("Escape", 27)  # then back to pan, the tool one starts with
        assert page.js("S.mode") == "pan"

    def test_zooming_in_does_not_stop(self, page):
        """The wheel keeps zooming in, on both axes, past a sample per pixel."""
        x, y = _pixel(page, "2024-05-01T00:00:10", 60)
        fine = page.js(
            "[S.levels[S.levels.length - 1].sx, S.levels[S.levels.length - 1].sy]"
        )
        for _ in range(40):
            page.wheel(x, y, -300)
        spp, ypp = page.js("[S.view.spp, S.view.ypp]")
        assert spp < fine[0] / 100 and ypp < fine[1] / 100

    def test_distance_zooms_in_past_the_whole_recording(self, page):
        """Zooming in from the whole view keeps narrowing distance, not time only."""
        page.key("w", 87)
        fit = page.js("S.view.ypp")
        x, y = _pixel(page, "2024-05-01T00:00:10", 60)
        for _ in range(15):
            page.wheel(x, y, -200)
        channel = page.js("S.levels[S.levels.length - 1].sy")
        assert page.js("S.view.ypp") < min(fit / 10, channel / 16)
        # the distance under the cursor stays put
        assert page.js(f"px2y({y} - cv.getBoundingClientRect().top)") == pytest.approx(
            60, abs=0.5
        )

    def test_overview_strip_moves_the_window(self, page):
        """A press on the strip under the axis centres the window there."""
        x, y = _pixel(page, "2024-05-01T00:00:10", 60)
        for _ in range(8):
            page.wheel(x, y, -200)
        page.settle()
        left, top, width = page.js(
            "(() => { const r = cv.getBoundingClientRect(), s = stripRect(plotRect());"
            " return [r.left + s.x, r.top + s.y + s.h / 2, s.w]; })()"
        )
        page.click(left + width * 0.75, top)
        middle = page.js("S.view.x0 + plotRect().w * S.view.spp / 2")
        wanted = page.js("tau(S.ext.x0) + 0.75 * displaySpan()")
        assert middle == pytest.approx(wanted, rel=1e-3)

    def test_colour_bar_sets_the_limits(self, page):
        """Limits typed by hand are held; a click on the colour bar frees them."""
        page.js(  # on the linear scale, where a diverging map centres on zero
            "(() => { const e = document.getElementById('selScale');"
            " e.value = 'linear'; e.dispatchEvent(new Event('change')); })()"
        )
        page.settle()
        page.js(
            "(() => { const e = document.getElementById('inpVmax'); e.value = '123';"
            " e.dispatchEvent(new Event('change')); })()"
        )
        assert page.js("[S.disp.vmax, S.manual]") == [123, True]
        left, top = page.js(
            "(() => { const r = cv.getBoundingClientRect(), b = barRect(plotRect());"
            " return [r.left + b.x + b.w / 2, r.top + b.y + b.h / 2]; })()"
        )
        page.click(left, top)
        assert page.js("S.manual") is False
        assert page.js("S.disp.vmax") < 50
        # a diverging map puts zero in the middle, where it is white
        page.js(
            "(() => { const e = document.getElementById('selCmap');"
            " e.value = 'seismic'; e.dispatchEvent(new Event('change')); })()"
        )
        low, high = page.js("[S.disp.vmin, S.disp.vmax]")
        assert low == -high and high > 0
        # and the page has a light theme, which the canvas follows
        page.js("setTheme('dark')")
        page.js("document.getElementById('btnTheme').click()")
        assert page.js("document.documentElement.dataset.theme") == "light"
        assert page.js("C === CHROME.light") is True
        page.js("document.getElementById('btnTheme').click()")
        assert page.js("C === CHROME.dark") is True
        # dragged, a triangle moves its limit and the span between them both
        page.settle()  # the axis follows the tiles on screen until they have loaded
        page.js("draw()")
        low, high = page.js("[S.disp.vmin, S.disp.vmax]")
        bar_left, y_high, y_low, height = page.js(
            "(() => { const r = cv.getBoundingClientRect(), b = barRect(plotRect()),"
            " g = S.barRange; return [r.left + b.x, r.top + barY(b, g, S.disp.vmax),"
            " r.top + barY(b, g, S.disp.vmin), b.h]; })()"
        )
        page.drag((bar_left - 5, y_high), (bar_left - 5, y_high - 0.1 * height))
        assert page.js("S.manual") is True
        raised = page.js("S.disp.vmax")
        assert raised > high and page.js("S.disp.vmin") == low
        shown = page.js("+document.getElementById('inpVmax').value")
        assert shown == pytest.approx(raised, rel=1e-5)
        # the axis stayed put while dragging: the triangle is where it was let go
        y_now = page.js(
            "(() => { const r = cv.getBoundingClientRect(), b = barRect(plotRect());"
            " return r.top + barY(b, S.barRange, S.disp.vmax); })()"
        )
        assert y_now == pytest.approx(y_high - 0.1 * height, abs=0.15 * height)
        middle = page.js(
            "(() => { const r = cv.getBoundingClientRect(), b = barRect(plotRect()),"
            " g = S.barRange; return r.top + (barY(b, g, S.disp.vmax)"
            " + barY(b, g, S.disp.vmin)) / 2; })()"
        )
        # moving the limits never moves the axis: it follows the data on screen
        axis = page.js("[S.barRange.lo, S.barRange.hi]")
        page.js(  # limits well inside the axis, then drag between them
            "(() => { const r = S.barRange, w = r.hi - r.lo;"
            " S.disp.vmin = r.lo + 0.3 * w; S.disp.vmax = r.lo + 0.5 * w;"
            " S.manual = true; S.lutVer++; draw(); })()"
        )
        low, high = page.js("[S.disp.vmin, S.disp.vmax]")
        middle = page.js(
            "(() => { const r = cv.getBoundingClientRect(), b = barRect(plotRect()),"
            " g = S.barRange; return r.top + (barY(b, g, S.disp.vmax)"
            " + barY(b, g, S.disp.vmin)) / 2; })()"
        )
        page.drag((left, middle), (left, middle - 0.05 * height))
        shifted = page.js("[S.disp.vmin, S.disp.vmax]")
        assert shifted[0] > low and shifted[1] > high
        assert shifted[1] - shifted[0] == pytest.approx(high - low, rel=1e-3)
        assert page.js("[S.barRange.lo, S.barRange.hi]") == pytest.approx(axis)
        # dragged past the end of the bar, the limits stop at it, keeping their span
        page.drag((left, middle), (left, middle - 2 * height))
        moved = page.js("[S.disp.vmin, S.disp.vmax]")
        assert moved[1] == pytest.approx(axis[1])
        assert moved[1] - moved[0] == pytest.approx(high - low, rel=1e-3)
        assert page.js("[S.barRange.lo, S.barRange.hi]") == pytest.approx(axis)
        # a click on a triangle takes nothing from the screen
        page.js("draw()")  # the axis widened again once the drag let go
        y_low = page.js(
            "(() => { const r = cv.getBoundingClientRect(), b = barRect(plotRect());"
            " return r.top + barY(b, S.barRange, S.disp.vmin); })()"
        )
        page.click(bar_left - 5, y_low)
        assert page.js("S.manual") is True

    def test_levels_menu_names_the_levels(self, page):
        """The pyramid icon opens the cog menu on its levels; Esc closes it."""
        hidden = "document.getElementById('side').hidden"
        assert page.js(hidden) is True
        page.js("document.getElementById('btnPyramid').click()")
        assert page.js(hidden) is False
        assert page.js("sideTab()") == "display"
        rows = page.js(
            "[...document.querySelectorAll('#levels .level:not(.raw)')]"
            ".map(r => [r.querySelector('.num').textContent,"
            " r.querySelector('.name').textContent])"
        )
        assert rows == [["2", "max_100ms"], ["1", "raw"]]  # coarsest on top
        page.key("Escape", 27)
        assert page.js(hidden) is True
        page.key("l", 76)
        assert page.js(hidden) is False
        # the display options and the levels share a tab; the others hold the rest
        assert page.js("document.getElementById('selCmap').offsetParent") is not None
        page.js("document.querySelector('#side [data-tab=download]').click()")
        assert page.js("sideTab()") == "download"
        assert page.js("document.getElementById('levels').offsetParent") is None

    def test_a_ring_round_the_screen_is_fetched(self, page):
        """Once the screen is loaded, the tiles just off it are fetched too."""
        x, y = _pixel(page, "2024-05-01T00:00:20", 60)
        for _ in range(6):
            page.wheel(x, y, -200)
        page.settle()
        beyond = page.js(
            "(() => { const l = activeLevel(), [zx, zy] = zooms(l),"
            " vis = visibleTiles(l, zx, zy), right = Math.max(...vis.map(v => v[0]));"
            " return vis.filter(v => v[0] === right).map(([ix, iy]) =>"
            " (tiles.get(tileKey(l, zx, zy, ix + 1, iy)) || {}).st); })()"
        )
        assert beyond and all(st in ("ok", "empty") for st in beyond)

    def test_a_coarse_level_keeps_what_finer_ones_do_not_cover(self, page):
        """Of a coarse stretch, the parts no finer level covers are kept."""
        assert page.js("uncovered(0, 20, [[5, 15]])") == [[0, 5], [15, 20]]
        assert page.js("uncovered(0, 20, [[0, 20]])") == []
        assert page.js("uncovered(0, 20, [[30, 40]])") == [[0, 20]]

    def test_tiles_never_paint_into_a_gap(self, page):
        """Whatever a tile holds, nothing is drawn outside the recorded stretches."""
        page.settle()
        page.js("S.segs = []")  # a gap too short to squeeze, drawn as it is
        red = (
            "const d0 = drawTiles; drawTiles = (P) => { ctx.fillStyle = '#ff0000';"
            " ctx.fillRect(P.x, P.y, P.w, P.h); return false; };"
            " draw(); drawTiles = d0;"
        )
        page.js(f"(() => {{ {red} }})()")
        dpr = page.js("window.devicePixelRatio || 1")

        def pixel(time):
            x, y = page.js(f"[x2px(parseTime('{time}')), y2px(60)]")
            return page.js(
                f"[...ctx.getImageData({x * dpr}, {y * dpr}, 1, 1).data].slice(0, 3)"
            )

        assert pixel("2024-05-01T00:00:30") == [255, 0, 0]  # in the first block
        assert pixel("2024-05-01T00:02:00") != [255, 0, 0]  # in the gap

    def test_distance_counts_in_choosing_a_level(self, page):
        """Zoomed in along distance, a level too coarse along it gives way."""
        pick = "(spp, ypp) => { S.view.spp = spp; S.view.ypp = ypp; levelMemo.key = '';"
        pick += " return levelName(pickLevel().p); }"
        assert page.js(f"({pick})(0.3, 5)") == "max_100ms"  # 8 m bins: 1.6 px
        assert page.js(f"({pick})(0.3, 2)") == "raw"  # 8 m bins would be 4 px
        # with no level fine enough along distance, time alone decides
        assert page.js(f"({pick})(0.3, 0.1)") == "max_100ms"

    def test_a_finer_level_keeps_the_band_of_the_one_above(self, page):
        """With no product named for the statistic, a level follows the one above."""
        page.js(
            "(() => { const ps = S.groups.get(S.group), p = ps.find(q => q.attrs.tag"
            " === 'raw'), finer = {...p.coords, time: {...p.coords.time,"
            " step: p.coords.time.step / 10}};"
            " for (const t of ['aaa', 'raw hi']) ps.push({...p, id: t,"
            " attrs: {...p.attrs, tag: t}, coords: finer});"
            " buildLadder(); })()"
        )
        names = page.js("S.levels.map(l => levelName(l.p))")
        assert names == ["max_100ms", "raw", "raw hi"]

    def test_level_zero_is_raw_and_waits_to_be_ticked(self, page):
        """Level 0 is greyed until ticked; a recording with no raw data says so."""
        zero = "[...document.getElementById('levelBar').children].pop()"
        assert page.js(f"[{zero}.textContent, {zero}.disabled]") == ["0", True]
        none = "document.querySelector('#levels .level.raw input')"
        assert page.js(f"{none}.disabled") is True
        # a product the server marks raw, finer than the rest
        page.js(
            "(() => { const ps = S.groups.get(S.group), p = ps.find(q => q.attrs.tag"
            " === 'raw'), b = (t) => t.replace(/-/g, '+').replace(/_/g, '/'),"
            " o = JSON.parse(atob(b(p.id))); o.attrs.tag = 'raw DAS';"
            " o.steps.time = o.steps.time / 10;"
            " const id = btoa(JSON.stringify(o)).replace(/\\+/g, '-')"
            ".replace(/\\//g, '_').replace(/=+$/, ''); S.rawId = id;"
            " ps.push({...p, id, raw: true, attrs: {...p.attrs, tag: 'raw DAS'},"
            " coords: {...p.coords, time: {...p.coords.time,"
            " step: p.coords.time.step / 10}}}); buildLadder(); })()"
        )
        assert page.js("S.levels.some(l => l.p.raw)") is False  # not until ticked
        page.js(
            f"(() => {{ const e = {none}; e.checked = true;"
            " e.dispatchEvent(new Event('change', {bubbles: true})); })()"
        )
        assert page.js("S.levels.map(l => levelNumber(l.p))") == [2, 1, 0]
        assert page.js(f"[{zero}.textContent, {zero}.disabled]") == ["0", False]
        # zoomed in far it is drawn, unless the screen spans more time than raw may
        deep = "S.view.spp = 1e-5; S.view.ypp = 0.1; levelMemo.key = '';"
        assert page.js(f"{deep} levelNumber(activeLevel().p)") == 0
        page.js("S.raw.max_view_seconds = 1e-6")
        assert page.js(f"{deep} levelNumber(activeLevel().p)") == 1
        # and an area downloads the raw data unless asked otherwise
        page.js("S.area = windowBounds(); S.areaProducts = null; renderArea()")
        ticked = "[...document.querySelectorAll('#areaProducts input:checked')]"
        assert page.js(f"{ticked}.map(e => e.value)") == [page.js("S.rawId")]

    def test_a_recording_opens_on_its_extent_outlined(self, page):
        """The view fits the recording, and a dashed box shows where it lies."""
        page.js("S.view.spp /= 20; S.view.x0 += 5; setGroup(S.group)")
        page.wait("S.view.spp > 0")
        inside = page.js(
            "S.view.x0 <= tau(S.ext.x0) && viewEnd().x1 >= tau(S.ext.x1)"
            " && S.view.y0 <= S.ext.y0 && viewEnd().y1 >= S.ext.y1"
        )
        assert inside is True
        page.js(
            "S.boxes = []; const r0 = ctx.strokeRect.bind(ctx);"
            " ctx.strokeRect = (...a) => { if (ctx.getLineDash().length)"
            " S.boxes.push(a); r0(...a); }; draw();"
            " S.counted = [S.boxes.length, S.spans.length]; ctx.strokeRect = r0"
        )
        boxes, spans = page.js("S.counted")
        assert boxes == spans >= 1

    def test_products_sharing_a_resolution_are_picked_from(self, page):
        """Two products at one resolution make one level, with a choice."""
        assert page.js("document.querySelector('#levels select')") is None
        page.js(
            "(() => { const ps = S.groups.get(S.group), p = ps.find(q => q.attrs.tag"
            " === 'max_100ms'), b = (t) => t.replace(/-/g, '+').replace(/_/g, '/'),"
            " o = JSON.parse(atob(b(p.id))); o.attrs.tag = 'mean_100ms';"
            " const id = btoa(JSON.stringify(o)).replace(/\\+/g, '-')"
            ".replace(/\\//g, '_').replace(/=+$/, '');"
            " ps.push({...p, id, attrs: {...p.attrs, tag: 'mean_100ms'}});"
            " S.meanId = id; buildLadder(); })()"
        )
        assert page.js("S.resolutions.map(r => r.products.length)") == [1, 2]
        assert page.js("levelName(S.levels[0].p)") == "max_100ms"  # tiles take max
        page.js("document.getElementById('btnPyramid').click()")
        assert not page.js("document.getElementById('levelsAll').hidden")
        page.js(
            "(() => { const e = document.querySelector('#levels select');"
            " e.value = S.meanId; e.dispatchEvent(new Event('change',"
            " {bubbles: true})); })()"
        )
        assert page.js("S.levels.map(l => levelName(l.p))") == ["mean_100ms", "raw"]
        # one pick sets every level which has it
        page.js(
            "(() => { const e = document.getElementById('selLevelsAll');"
            " e.value = 'max_100ms'; e.dispatchEvent(new Event('change',"
            " {bubbles: true})); })()"
        )
        assert page.js("levelName(S.levels[0].p)") == "max_100ms"
        # unticking a level leaves it out; the last one stays
        page.js(
            "(() => { const e = document.querySelectorAll('#levels input')[1];"
            " e.checked = false; e.dispatchEvent(new Event('change',"
            " {bubbles: true})); })()"
        )
        assert page.js("S.levels.map(l => levelName(l.p))") == ["max_100ms"]
        page.js(
            "(() => { const e = document.querySelector('#levels input');"
            " e.checked = false; e.dispatchEvent(new Event('change',"
            " {bubbles: true})); })()"
        )
        assert page.js("S.levels.length") == 1


class TestAnnotating:
    """Shapes drawn on the page are saved as a DASCore annotation set."""

    def test_draw_edit_and_undo(self, page, viewer_settings):
        """A path and a box are saved; a label, a moved vertex and undo follow."""
        _new_set(page)
        page.js("setMode('path')")
        for when, distance in (("00:00:02", 20), ("00:00:08", 60), ("00:00:14", 100)):
            page.click(*_pixel(page, f"2024-05-01T{when}", distance))
        page.key("Enter", 13)
        page.settle()
        saved = _saved(viewer_settings)
        assert saved.features["geometry"].tolist() == ["path"]
        assert saved.annotations["distance"].round().tolist() == [20, 60, 100]
        assert saved.features["modified_by"].tolist() == ["me"]

        page.js("setMode('box')")
        start = _pixel(page, "2024-05-01T00:03:02", 20)
        page.drag(start, _pixel(page, "2024-05-01T00:03:10", 80))
        page.settle()
        saved = _saved(viewer_settings)
        assert len(saved.features) == 2
        box = saved.annotations.dropna(subset=["time_min"]).iloc[0]
        assert str(box["time_min"])[11:19] in ("00:03:01", "00:03:02")
        assert str(box["time_max"])[11:19] in ("00:03:09", "00:03:10")
        assert 18 <= box["distance_min"] <= 22 and 78 <= box["distance_max"] <= 82

        page.key("z", 90, modifiers=2)
        page.settle()
        assert len(_saved(viewer_settings).features) == 1

        page.js("setMode('select')")
        page.click(*_pixel(page, "2024-05-01T00:00:08", 60))
        label = "document.querySelector('#selected input[data-col=label]')"
        page.js(
            f"(() => {{ const e = {label}; e.value = 'car';"
            " e.dispatchEvent(new Event('change', {bubbles: true})); })()"
        )
        page.drag(
            _pixel(page, "2024-05-01T00:00:14", 100),
            _pixel(page, "2024-05-01T00:00:14", 120),
        )
        page.settle()
        saved = _saved(viewer_settings)
        assert saved.features["label"].tolist() == ["car"]
        assert saved.annotations["distance"].round().tolist() == [20, 60, 120]
        # five edits; ones made within the save delay share a revision
        assert 3 <= page.js("activeSet().revision") <= 5

    def test_right_click_ends_a_polygon_and_a_drag_moves_it(
        self, page, viewer_settings
    ):
        """A polygon ends with a right-click; the select tool then drags it."""
        _new_set(page)
        page.js("setMode('polygon')")
        corners = (("00:00:10", 20), ("00:00:20", 20), ("00:00:20", 60))
        for when, distance in corners:
            page.click(*_pixel(page, f"2024-05-01T{when}", distance))
        assert page.js("S.draft.pts.length") == 3  # still open: nothing saved yet
        page.right_click(*_pixel(page, "2024-05-01T00:00:15", 40))
        page.settle()
        saved = _saved(viewer_settings)
        assert saved.features["geometry"].tolist() == ["polygon"]
        assert saved.annotations["distance"].round().tolist() == [20, 20, 60]

        page.js("setMode('select')")
        edge = _pixel(page, "2024-05-01T00:00:15", 20)  # on its lower side
        page.drag(edge, (edge[0], edge[1] - 80))
        page.settle()
        moved = _saved(viewer_settings).annotations["distance"]
        assert (moved.diff().dropna().round().tolist()) == [0, 40]  # same shape
        assert moved.iloc[0] > 25  # carried up the plot
        assert page.js("S.sel.id") == saved.features["id"].iloc[0]

    def test_drawing_snaps_to_vertices(self, page, viewer_settings):
        """A click near the first corner closes a polygon; near a vertex, joins it."""
        _new_set(page)
        page.js("setMode('polygon')")
        corners = (("00:00:10", 20), ("00:00:20", 20), ("00:00:20", 60))
        for when, distance in corners:
            page.click(*_pixel(page, f"2024-05-01T{when}", distance))
        x, y = _pixel(page, "2024-05-01T00:00:10", 20)
        page.click(x + 4, y - 4)  # close to where it began
        assert page.js("S.draft") is None
        page.settle()
        saved = _saved(viewer_settings)
        assert saved.features["geometry"].tolist() == ["polygon"]
        assert saved.annotations["distance"].round().tolist() == [20, 20, 60]

        page.js("setMode('path')")
        x, y = _pixel(page, "2024-05-01T00:00:20", 60)
        page.click(x + 5, y + 3)  # near a corner of the polygon
        corner = page.js("activeSet().feats[0].pts[2].slice(0, 2)")
        assert page.js("S.draft.pts[0].slice(0, 2)") == corner
        page.click(x + 60, y + 30)  # near nothing: where it was clicked
        assert page.js("S.draft.pts.length") == 2
        assert page.js("S.draft.pts[1][1]") < corner[1]  # lower on the page

    def test_vertices_are_added_and_removed(self, page, viewer_settings):
        """A double-click on a side adds a vertex; Delete over one removes it."""
        _new_set(page)
        page.js("setMode('path')")
        for when, distance in (("00:00:10", 20), ("00:00:30", 20)):
            page.click(*_pixel(page, f"2024-05-01T{when}", distance))
        page.key("Enter", 13)
        page.settle()
        page.js("setMode('select')")
        middle = _pixel(page, "2024-05-01T00:00:20", 20)
        page._mouse("mouseMoved", *middle)
        for count in (1, 2):
            page._mouse("mousePressed", *middle, button="left", clickCount=count)
            page._mouse("mouseReleased", *middle, button="left", clickCount=count)
        page.settle()
        times = _saved(viewer_settings).annotations["time"]
        assert [x.round("s").second for x in times] == [10, 20, 30]

        page._mouse("mouseMoved", *middle)  # over the new vertex
        page.key("Delete", 46)
        page.settle()
        times = _saved(viewer_settings).annotations["time"]
        assert [x.round("s").second for x in times] == [10, 30]

    def test_window_picks_several_and_delete_removes_them(self, page, viewer_settings):
        """A drag on empty space picks what it catches; Delete removes them."""
        _new_set(page)
        page.js("setMode('point')")
        for when in ("00:00:40", "00:00:44", "00:00:55"):
            page.click(*_pixel(page, f"2024-05-01T{when}", 100))
        page.settle()
        assert len(_saved(viewer_settings).features) == 3
        page.js("setMode('select')")
        page.drag(
            _pixel(page, "2024-05-01T00:00:37", 115),
            _pixel(page, "2024-05-01T00:00:47", 85),
        )
        assert page.js("S.many.length") == 2 and page.js("S.sel") is None
        panel = page.js("document.getElementById('selected').textContent")
        assert "2 annotations" in panel
        assert page.js("document.getElementById('btnAreaOf').disabled") is False
        page.key("Delete", 46)
        page.settle()
        left = _saved(viewer_settings).annotations["time"]
        assert [x.round("s").second for x in left] == [55]
        assert page.js("S.many.length") == 0

        # a window over another user's annotation picks it but can't delete it
        page.drag(
            _pixel(page, "2024-05-01T00:00:02", 40),
            _pixel(page, "2024-05-01T00:00:08", 20),
        )
        assert page.js("S.sel.set") == "detector/auto"
        page.key("Delete", 46)
        page.settle()
        assert page.js("findSet('detector/auto').feats.length") == 1

    def test_first_drawing_makes_a_set_and_labels_repeat(self, page, viewer_settings):
        """With no set, drawing makes one; a label typed once is offered again."""
        assert page.js("S.active") is None
        page.js("setMode('point')")
        page.settle()
        assert page.js("S.active") == "me/annotations"
        page.click(*_pixel(page, "2024-05-01T00:00:40", 100))
        assert page.js("document.activeElement.id") == "labelBox"
        page.type("vehicle")
        page.key("Enter", 13)
        assert page.js("document.activeElement === cv")
        page.click(*_pixel(page, "2024-05-01T00:00:50", 100))
        assert page.js("document.getElementById('labelBox').value") == "vehicle"
        page.key("Enter", 13)  # the same again: one key
        page.click(*_pixel(page, "2024-05-01T00:00:55", 100))
        page.key("Escape", 27)  # this one is left without a label
        page.settle()
        features = _saved(viewer_settings, "annotations").features
        assert features["label"].fillna("").tolist() == ["vehicle", "vehicle", ""]

    def test_typing_in_the_panel_survives_a_save(self, page, viewer_settings):
        """A save finishing does not rebuild the field being typed in."""
        _new_set(page)
        page.js("setMode('point')")
        page.click(*_pixel(page, "2024-05-01T00:00:40", 100))
        page.key("Escape", 27)
        page.js("setMode('select')")
        page.settle()
        page.js("showSide(true, 'annotations')")  # the fields are in the cog menu
        note = "document.querySelector('#selected input[data-col=note]')"
        page.js(f"{note}.focus()")
        page.type("half")
        label = "document.querySelector('#selected input[data-col=label]')"
        page.js(  # another edit and its save arrive while the note is still being typed
            f"(() => {{ const e = {label}; e.value = 'car';"
            " e.dispatchEvent(new Event('change', {bubbles: true})); })()"
        )
        page.wait("S.sets.every(s => !s.dirty && !s.saving)")
        assert page.js("document.activeElement.dataset.col") == "note"
        assert page.js(f"{note}.value") == "half"
        page.type(" typed")
        page.js(f"{note}.dispatchEvent(new Event('change', {{bubbles: true}}))")
        page.settle()
        saved = _saved(viewer_settings).features
        assert saved["label"].tolist() == ["car"]
        assert saved["note"].tolist() == ["half typed"]

    def test_a_column_carries_to_others_of_its_kind(self, page, viewer_settings):
        """A column added to one point is offered on the next point, not a box."""
        _new_set(page)
        page.js("setMode('point')")
        page.click(*_pixel(page, "2024-05-01T00:00:40", 100))
        page.key("Escape", 27)
        page.js(
            "(() => { const e = document.querySelector('#selected [data-newcol]');"
            " e.value = 'speed';"
            " e.dispatchEvent(new Event('change', {bubbles: true})); })()"
        )
        speed = "document.querySelector('#selected input[data-col=speed]')"
        assert page.js(f"{speed} !== null")
        page.click(*_pixel(page, "2024-05-01T00:00:50", 100))  # a second point
        page.key("Escape", 27)
        assert page.js("activeSet().feats.length") == 2
        assert page.js(f"{speed}.value") == ""
        page.js(
            f"(() => {{ const e = {speed}; e.value = '12';"
            " e.dispatchEvent(new Event('change', {bubbles: true})); })()"
        )
        page.js("setMode('box')")
        page.drag(
            _pixel(page, "2024-05-01T00:01:00", 60),
            _pixel(page, "2024-05-01T00:01:10", 80),
        )
        page.key("Escape", 27)
        assert page.js("selected().f.kind") == "box"
        assert page.js(f"{speed}") is None
        page.settle()
        saved = _saved(viewer_settings).features
        assert saved["speed"].iloc[1] == "12"

    def test_copy_several_at_once(self, page, viewer_settings):
        """A window over another user's crowd copies them all with one key."""
        page.js("setMode('select')")
        page.drag(
            _pixel(page, "2024-05-01T00:03:25", 115),
            _pixel(page, "2024-05-01T00:03:36", 90),
        )
        assert page.js("S.many.length") == 30
        page.key("c", 67)
        # the copy waits for its set to be made, while the page is still idle
        page.wait("S.many.every(r => r.set === 'me/annotations')")
        page.settle()
        features = _saved(viewer_settings, "annotations").features
        assert len(features) == 30
        assert features["derived_from"].str.startswith("detector/many/pick_").all()
        page.key("z", 90, modifiers=2)  # one step undoes them all
        page.settle()
        assert page.js("activeSet().feats.length") == 0

    def test_copy_from_another_set(self, page, viewer_settings):
        """A feature of a read-only set is copied, recording where it came from."""
        _new_set(page)
        assert page.js("findSet('detector/auto').editable") is False
        page.click(*_pixel(page, "2024-05-01T00:00:05", 30))
        assert page.js("S.sel.set") == "detector/auto"
        page.js("document.getElementById('btnCopy').click()")
        page.settle()
        features = _saved(viewer_settings).features
        assert features["derived_from"].tolist() == ["detector/auto/auto_1"]
        assert features["derived_revision"].tolist() == [1]
        assert features["label"].tolist() == ["detected"]
        untouched = dc.annotations(viewer_settings.annotations.path / "detector/auto")
        assert len(untouched.features) == 1


class TestDownloading:
    """A dragged area becomes a request to the data API."""

    def test_area_download_link(self, page, served):
        """The link of a selected area downloads that part of the raw product."""
        page.js("setMode('area')")
        start = _pixel(page, "2024-05-01T00:00:04", 20)
        page.drag(start, _pixel(page, "2024-05-01T00:00:12", 80))
        page.wait("document.getElementById('lnkArea') !== null")
        assert "Download" in page.js("document.getElementById('lnkArea').textContent")
        link = page.js("document.getElementById('lnkArea').href")
        assert "product=" in link and "format=dasdae" in link
        with urllib.request.urlopen(link) as reply:
            body = reply.read()
        assert body[:8] == b"\x89HDF\r\n\x1a\n"
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "area.h5"
            path.write_bytes(body)
            patch = dc.spool(path)[0]
        low, high = patch.get_coord("distance").min(), patch.get_coord("distance").max()
        assert 18 <= low <= 22 and 78 <= high <= 82
        assert patch.attrs.tag == "raw"
        start, end = (
            str(patch.get_coord("time").min()),
            str(patch.get_coord("time").max()),
        )
        assert (
            start.startswith("2024-05-01T00:00:0")
            and "00:00:03" <= start[11:19] <= "00:00:04"
        )
        assert "00:00:11" <= end[11:19] <= "00:00:13"


class TestLimits:
    """A view which would read too much is outlined instead of loaded."""

    @pytest.fixture
    def viewer_settings(self, viewer_settings):
        """Settings whose limit for one screen is a few megabytes."""
        limits = Limits(max_view_bytes=12_000_000)  # for 512-pixel tiles
        return viewer_settings.model_copy(update={"limits": limits})

    def test_pinned_level_over_the_limit_is_outlined(self, page):
        """Pinning the raw product on the whole recording asks for no tiles."""
        assert page.js("activeLevel() && S.blocked") is None
        page.js("S.pin = S.levels[1].p.id; redraw()")
        page.settle()
        assert page.js("activeLevel() && levelName(S.blocked.p)") == "raw"
        assert page.js("[...tiles.values()].filter(t => t.pid === S.pin).length") == 0
        x, y = _pixel(page, "2024-05-01T00:00:10", 60)
        for _ in range(12):
            page.wheel(x, y, -200)
        page.settle()
        assert page.js("activeLevel() && S.blocked") is None
        assert page.js(
            "[...tiles.values()].some(t => t.pid === S.pin && t.st === 'ok')"
        )

    def test_level_too_large_is_not_held(self, page):
        """A click on a level too large to load holds the closest which can."""
        page.js("document.getElementById('levelBar').children[2].click()")  # raw
        assert page.js("levelName(S.levels.find(l => l.p.id === S.pin).p)") == (
            "max_100ms"
        )
        assert page.js("activeLevel() && S.blocked") is None
        pinned = "document.querySelector('#levelBar .pinned').textContent"
        assert page.js(pinned) == "2"
        assert "too much" in page.js("document.getElementById('toast').textContent")

    def test_coarser_level_stands_in(self, page):
        """Between the levels, the coarse one is drawn rather than too much raw."""
        x, y = _pixel(page, "2024-05-01T00:00:30", 60)
        for _ in range(2):  # until a pixel is finer than the coarse step
            page.wheel(x, y, -200)
        page.settle()
        assert page.js("S.view.spp < S.levels[0].sx")
        assert page.js("levelName(activeLevel().p)") == "max_100ms"
        assert page.js("S.blocked") is None


class TestCrowding:
    """Features too close to tell apart are drawn as one counted marker."""

    def test_crowd_is_counted_and_opens(self, page):
        """Thirty picks are one marker; hovering counts them, a click zooms in."""
        crowd = "S.clusters.find(c => c.set === 'detector/many')"
        assert page.js(f"{crowd}.feats.length") == 30
        x, y = page.js(
            f"(() => {{ const c = {crowd}, r = cv.getBoundingClientRect();"
            " return [c.x + r.left, c.y + r.top]; })()"
        )
        page._mouse("mouseMoved", x, y)
        tip = "document.getElementById('tip')"
        assert page.js(f"{tip}.style.display") == "none"  # not at once: on a long hover
        page.wait(f"{tip}.style.display === 'block'", 5)
        assert "30 annotations" in page.js(f"{tip}.textContent")
        before = page.js("S.view.spp")
        page.click(x, y)
        page.settle()
        assert page.js("S.view.spp") < before / 10
        # spread over the view, the picks now stand alone or in small crowds
        assert page.js("Math.max(0, ...S.clusters.map(c => c.feats.length))") < 20
        # and the view is on them, not somewhere empty
        middle = "px2x(plotRect().x + plotRect().w / 2)"
        assert page.js(f"Math.abs({middle} - parseTime('2024-05-01T00:03:30'))") < 2

    def test_a_long_hover_sums_up_an_annotation(self, page):
        """Resting on one annotation shows its label, kind, set and extent."""
        page.js("zoomToCluster(S.clusters.find(c => c.set === 'detector/many'))")
        page.settle()
        page.js("draw()")
        hit = page.js(  # a pick the cursor can rest on alone, not in a crowd
            "(() => { const P = plotRect(), r = cv.getBoundingClientRect();"
            " for (const s of S.sets) for (const f of s.feats || []) {"
            " const b = featureBounds(f, P); if (!b) continue;"
            " const x = (b.x0 + b.x1) / 2, y = (b.y0 + b.y1) / 2;"
            " if (x < P.x || x > P.x + P.w || y < P.y || y > P.y + P.h) continue;"
            " const h = hitFeature(x, y); if (h && h.id === f.id && !hitCluster(x, y))"
            " return [r.left + x, r.top + y, setKey(s)]; } return null; })()"
        )
        assert hit, "an annotation on screen"
        page._mouse("mouseMoved", hit[0], hit[1])
        tip = "document.getElementById('tip')"
        page.wait(f"{tip}.style.display === 'block'", 5)
        text = page.js(f"{tip}.textContent")
        assert hit[2] in text and "time:" in text and "distance:" in text
        page._mouse("mousePressed", hit[0], hit[1], button="left", clickCount=1)
        assert page.js(f"{tip}.style.display") == "none"  # a press puts it away
        page._mouse("mouseReleased", hit[0], hit[1], button="left", clickCount=1)

    def test_download_around_an_annotation(self, page):
        """A selected annotation's download button sets the area to its box."""
        page.click(*_pixel(page, "2024-05-01T00:00:05", 30))
        page.js("document.getElementById('btnAreaOf').click()")
        page.wait("document.getElementById('lnkArea') !== null")
        area = page.js("S.area")
        when = page.js("parseTime('2024-05-01T00:00:05')")
        # a point has no extent, so the area is padded round it
        assert area["x0"] < when < area["x1"] and area["y0"] < 30 < area["y1"]
        assert "product=" in page.js("document.getElementById('lnkArea').href")

    def test_download_the_window(self, page):
        """ "window" takes what is on screen; Sync waits for a local directory."""
        page.js("document.getElementById('btnAreaWindow').click()")
        page.wait("document.getElementById('lnkArea') !== null")
        area, view = page.js("[S.area, windowBounds()]")
        assert area == view
        assert area["x1"] > area["x0"] and area["y1"] > area["y0"]
        assert page.js("document.getElementById('btnSync').disabled") is True
        assert page.js("document.getElementById('btnAreaOf').disabled") is True
        # the finest product is ticked; ticking another downloads both in one file
        boxes = "[...document.querySelectorAll('#areaProducts input')]"
        assert page.js(f"{boxes}.map(b => b.checked).filter(Boolean).length") == 1
        assert page.js(f"{boxes}.length") > 1
        page.js(f"{boxes}.find(b => !b.checked).click()")
        link = "(document.getElementById('lnkArea') || {href: ''}).href"
        page.wait(f"{link}.split('product=').length === 3")
        for _ in range(2):  # one at a time: each change redraws the boxes
            page.js("document.querySelector('#areaProducts input:checked').click()")
        size = "document.getElementById('areaSize').textContent"
        page.wait(f"{size} === 'choose a product'")
        page.js("document.getElementById('btnAreaClear').click()")
        assert page.js("S.area") is None
        assert page.js("document.getElementById('lnkArea')") is None


class TestSync:
    """With a local data directory, Sync copies the chosen area into it."""

    @pytest.fixture
    def served(self, viewer_settings, tmp_path):
        """A server which syncs into a data directory, as `--data-dir` gives."""
        with live(create_app(viewer_settings, sync_dir=tmp_path / "mine")) as address:
            yield address

    def test_sync_writes_the_area(self, page, tmp_path):
        """The button is live, and its file is the area of the ticked product."""
        page.js("document.getElementById('btnAreaWindow').click()")
        page.wait("document.getElementById('lnkArea') !== null")
        assert page.js("document.getElementById('btnSync').disabled") is False
        page.js("document.getElementById('btnSync').click()")
        page.wait("document.getElementById('toast').textContent.startsWith('synced')")
        (path,) = (tmp_path / "mine").iterdir()
        assert path.name in page.js("document.getElementById('toast').textContent")
        tags = {patch.attrs.tag for patch in dc.spool(path)}
        assert tags == {"raw"}
        assert page.js("document.getElementById('btnSync').textContent") == "Sync"


def _feature(kind, coordinates, **properties) -> dict:
    """Return a GeoJSON feature."""
    geometry = {"type": kind, "coordinates": coordinates}
    return {"type": "Feature", "properties": properties, "geometry": geometry}


class _Tiles(BaseHTTPRequestHandler):
    """A web map's site which has no tiles, and notes who asks for them."""

    seen: list[str | None] = []

    def do_GET(self):
        """Note the referrer, and send nothing."""
        self.seen.append(self.headers.get("Referer"))
        self.send_error(404)

    def log_message(self, *args):
        """Keep the test's output clean."""


def _second_fibre(data: Path) -> None:
    """Put a recording beside the viewer's, on a fibre in another country."""
    inventory = data / ".inventory"
    arrays = inventory / "fiber_arrays"
    shutil.copytree(arrays / "DEMO.CABLE", arrays / "DEMO.FAR")
    geometry = arrays / "DEMO.FAR" / "path" / "geometry.csv"
    moved = geometry.read_text().replace("-6.99", "139.99").replace("-7.0", "140.0")
    geometry.write_text(moved.replace("53.0", "-20.0"))
    text = (inventory / "acquisitions" / f"{VIEW_KEY}.yaml").read_text()
    # only its channels are tied to the fibre, which the page cannot follow
    text = text.replace("instrument_distance:", "channel:")
    (inventory / "acquisitions" / f"{FAR_KEY}.yaml").write_text(text)
    for number, patch in enumerate(dc.spool(data).update()):
        for key in (FAR_KEY, LOST_KEY):
            new = patch.update_attrs(acquisition_key=key)
            dc.write(new, data / f"{key}_{number}.h5", "DASDAE")


FAR_KEY = "DEMO.FAR..B1"
LOST_KEY = "DEMO.LOST..C1"  # in no inventory


class TestMap:
    """The map pane and the background layers behind its fibres."""

    # Where the map shows a colour: the middle of its pixels, on the page.
    FIND = """(([r, g, b]) => {
      const cv = document.getElementById("mapCv"), box = cv.getBoundingClientRect();
      const px = cv.getContext("2d").getImageData(0, 0, cv.width, cv.height).data;
      let n = 0, x = 0, y = 0;
      for (let i = 0; i < px.length; i += 4)
        if (px[i] === r && px[i + 1] === g && px[i + 2] === b) {
          n++; x += (i / 4) % cv.width; y += Math.floor(i / 4 / cv.width);
        }
      const k = cv.width / box.width;
      return n ? { n, x: box.x + x / n / k, y: box.y + y / n / k } : null;
    })"""
    BLUE = "[...THEME.blue.matchAll(/[0-9a-f]{2}/gi)].map(m => parseInt(m[0], 16))"

    @pytest.fixture
    def layers(self, tmp_path) -> Path:
        """A directory with a layer of each kind, and two made of regions."""
        root = tmp_path / "layers"

        def write(name, *features, **members):
            path = root / f"{name}.geojson"
            path.parent.mkdir(parents=True, exist_ok=True)
            document = {"type": "FeatureCollection", "features": features, **members}
            path.write_text(json.dumps(document))

        def square(lon, lat, half, **properties):
            corners = ((-1, -1), (1, -1), (1, 1), (-1, 1), (-1, -1))
            ring = [[lon + x * half, lat + y * half] for x, y in corners]
            return _feature("Polygon", [ring], opacity=1, **properties)

        write(
            "ground",
            square(-7, 53, 0.1, name="rock", fill="#00007f"),
            square(-7, 53, 0.1, name="clay", fill="#0000ff"),
            attribution="A survey",
        )
        line, point = "LineString", "MultiPoint"
        drain, bank = [[-6.9999, 52.9999], [-6.999, 52.9999]], [[-7, 53], [-6.999, 53]]
        write(
            "marks",
            _feature(
                point,
                [[-6.9995, 53.0001]],
                name="a borehole",
                fill="#ff0000",
                stroke="#7f0000",
                radius=9,
            ),
            _feature(point, [[-6.9996, 53]], name="a site", fill="#ff7f00", radius=8),
            _feature(line, drain, name="a drain", stroke="#00ff00", width=8),
            _feature(line, bank, name="an embankment", stroke="#ff00ff", width=16),
            attribution="A walk",  # a line of credits, so the next adds no height
        )
        # the wide one sorts last, so only its size keeps it from being drawn
        write("soil/county", square(-7, 53, 0.5, name="county", fill="#ffff00"))
        write("soil/world", square(-7, 53, 5, name="world", fill="#00ffff"))
        write("soil/south", square(140, -20, 1, name="south", fill="#7fff00"))
        write("reef/far", square(140, -20, 1, name="reef", fill="#ffffff"))
        (root / "broken.geojson").write_text("{}")
        return root

    @pytest.fixture
    def browser(self, viewer_dir, tmp_path, layers):
        """The viewer on three recordings: here, in another country, on no map."""
        if not _BROWSER:
            pytest.skip("no Chromium or Chrome on the path")
        data = tmp_path / "data"
        shutil.copytree(viewer_dir, data)
        write_inventory(data / ".inventory")
        _second_fibre(data)
        tiles = ThreadingHTTPServer(("127.0.0.1", 0), _Tiles)
        threading.Thread(target=tiles.serve_forever, daemon=True).start()
        _Tiles.seen = []
        config = browse_settings(str(data), str(tmp_path / "annotations"))
        site = f"http://localhost:{tiles.server_port}/{{z}}/{{x}}/{{y}}.png"
        config["map"] = {"layers": str(layers), "basemap_url": site}
        with live(create_app(Settings.model_validate(config))) as address:
            browser = Browser(f"{address}/viewer/")
            try:
                browser.address = address
                browser.settle()
                self._open(browser, VIEW_KEY)
                yield browser
                browser.js("1")
            finally:
                browser.close()
                tiles.shutdown()
                tiles.server_close()
        missing = "Failed to load resource"  # the web map's tiles
        assert not [x for x in browser.errors if missing not in x]

    def _open(self, browser, key: str) -> None:
        """Show a recording."""
        browser.js(f"setGroup({json.dumps(key)}).then(() => true)")
        browser.settle()

    def _tick(self, browser, name: str) -> None:
        """Tick a layer's box, and wait until it is drawn."""
        browser.js(f"document.querySelector('[data-layer={name}]').click()")
        browser.settle()

    def _seen(self, browser, colour) -> int:
        """Return how many pixels of the map have a colour."""
        found = browser.js(f"{self.FIND}({colour})")
        return found["n"] if found else 0

    def _box(self, browser, name: str, of: str):
        """Return a property of a layer's tick box."""
        return browser.js(f"document.querySelector('[data-layer={name}]').{of}")

    def _tip(self, browser, colour: list[int]) -> str:
        """Return what the map says with the pointer on a colour."""
        at = browser.js(f"{self.FIND}({colour})")
        browser._mouse("mouseMoved", at["x"], at["y"])
        browser.settle()
        return browser.js("document.getElementById('mapTip').textContent")

    def test_points_and_lines_lie_over_areas_ticked_after_them(self, browser):
        """The order is by kind, so an area never hides what stands on it."""
        self._tick(browser, "marks")
        marks = ([255, 0, 0], [127, 0, 0], [0, 255, 0], [255, 0, 255])
        before = [self._seen(browser, colour) for colour in marks]
        assert before[0] > 150 and before[2] > 150  # a 9 px disc, an 8 px line
        assert before[1] > 10  # the disc's outline
        assert before[3] > 500  # along the fibre, on both its sides
        self._tick(browser, "ground")
        assert self._seen(browser, [0, 0, 255]) > 10_000
        assert [self._seen(browser, colour) for colour in marks] == before

    def test_a_point_on_the_fibre_lies_over_it(self, browser):
        """A site at the fibre is not hidden by the fibre's own line."""
        self._tick(browser, "marks")
        assert self._seen(browser, [255, 127, 0]) > 120  # most of an 8 px disc

    def test_the_layer_drawn_is_the_region_of_the_recording(self, browser):
        """Of those the fibre lies in the smallest, again for each recording."""
        assert self._box(browser, "reef", "disabled")
        self._tick(browser, "soil")
        assert self._seen(browser, [255, 255, 0]) > 10_000
        assert not self._seen(browser, [0, 255, 255])
        self._open(browser, FAR_KEY)
        assert not self._box(browser, "reef", "disabled")
        assert self._seen(browser, [127, 255, 0]) > 10_000
        assert not self._seen(browser, [255, 255, 0])
        self._open(browser, LOST_KEY)  # nowhere: no region is its own
        assert self._box(browser, "soil", "disabled")
        assert not self._box(browser, "ground", "disabled")
        self._open(browser, VIEW_KEY)
        assert self._seen(browser, [255, 255, 0]) > 10_000

    def test_a_fibre_tied_by_channels_alone_is_drawn(self, browser):
        """Its distances cannot be followed, but its line and the layers can."""
        self._open(browser, FAR_KEY)
        assert self._seen(browser, self.BLUE) > 100

    def test_the_pointer_names_what_it_is_on(self, browser):
        """A point and a line are named, and of areas the one on top."""
        self._tick(browser, "marks")
        self._tick(browser, "ground")
        assert "marks: a borehole" in self._tip(browser, [255, 0, 0])
        assert "marks: a drain" in self._tip(browser, [0, 255, 0])
        assert "marks: an embankment" in self._tip(browser, [255, 0, 255])
        assert "ground: clay" in self._tip(browser, [0, 0, 255])

    def test_ticks_and_credits_are_there_after_a_reload(self, browser):
        """The browser remembers the ticks; a layer drawn is credited."""
        credit = "document.getElementById('mapCredit').textContent"
        assert browser.js(credit) == ""
        self._tick(browser, "ground")
        browser.call("Page.reload")
        time.sleep(0.5)
        browser.settle()
        assert self._box(browser, "ground", "checked")
        self._open(browser, VIEW_KEY)
        assert self._seen(browser, [0, 0, 255]) > 10_000
        assert browser.js(credit) == "A survey"

    def test_a_layer_which_fails_says_so_and_keeps_its_tick(self, browser):
        """A fault may pass, so what the user chose is not forgotten."""
        self._tick(browser, "broken")
        label = "document.querySelector('[data-layer=broken]').parentNode"
        assert browser.js(f"{label}.className") == "failed"
        assert "broken" in browser.js("document.getElementById('toast').textContent")
        assert self._box(browser, "broken", "checked")
        assert browser.js("localStorage.getItem('dastor.map.layer.broken')") == "1"

    def test_the_web_map_is_told_the_origin_and_no_more(self, browser):
        """Sites refuse a page which names none; its address may hold a token."""
        assert not _Tiles.seen
        browser.js("document.getElementById('mapBase').click()")
        browser.settle()
        browser.js("new Promise(r => setTimeout(r, 300))")
        assert set(_Tiles.seen) == {f"{browser.address}/"}

    def test_the_arrow_hides_the_map_and_brings_it_back(self, browser):
        """One arrow at a time, with the mouse or the keyboard."""
        shown = "['mapPane', 'mapShut', 'mapOpen'].map(i => $(i).offsetWidth > 0)"
        middle = (
            "(r => [r.x + r.width / 2, r.y + r.height / 2])"
            "($('{}').getBoundingClientRect())"
        )
        width = browser.js("cv.clientWidth")
        assert browser.js(shown) == [True, True, False]
        browser.click(*browser.js(middle.format("mapShut")))
        browser.settle()
        assert browser.js(shown) == [False, False, True]
        assert browser.js("cv.clientWidth") > width
        browser.click(*browser.js(middle.format("mapOpen")))
        browser.settle()
        assert browser.js(shown) == [True, True, False]
        assert browser.js("cv.clientWidth") == width
        browser.js("$('mapShut').focus(); $('mapShut').click()")
        assert browser.js("document.activeElement.id") == "mapOpen"

    def test_the_keyboard_ticks_a_box_and_leaves_it(self, browser):
        """Space and Tab on the map's bar are the bar's, not the data's."""
        browser.js("document.querySelector('[data-layer=ground]').focus()")
        before = browser.js("S.view.x0")
        event = {"key": " ", "code": "Space", "windowsVirtualKeyCode": 32}
        browser.call("Input.dispatchKeyEvent", type="keyDown", text=" ", **event)
        browser.call("Input.dispatchKeyEvent", type="keyUp", **event)
        browser.settle()
        assert self._box(browser, "ground", "checked")
        assert browser.js("document.activeElement.dataset.layer") == "ground"
        browser.key("Tab", 9)
        assert browser.js("document.activeElement.dataset.layer") != "ground"
        assert browser.js("S.view.x0") == before

    def test_only_the_left_button_shows_a_place(self, browser):
        """A right click on the fibre is left to the browser's menu."""
        browser.js("S.view.ypp /= 4; redraw()")
        browser.settle()
        at = browser.js(f"{self.FIND}({self.BLUE})")
        before = browser.js("S.view.y0")
        browser.right_click(at["x"], at["y"])
        browser.settle()
        assert browser.js("S.view.y0") == before
        browser.click(at["x"], at["y"])
        browser.settle()
        assert browser.js("S.view.y0") != before

    def test_the_map_keeps_its_shape_when_the_note_unfolds(self, browser):
        """The drawing follows the room left to it without another event."""
        browser.js("$('mapNote').textContent = 'A long note. '.repeat(200)")
        browser.js("$('mapNote').click()")
        browser.settle()
        sizes = browser.js("[mapCv.height / devicePixelRatio, mapCv.clientHeight]")
        assert abs(sizes[0] - sizes[1]) <= 1
