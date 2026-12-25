#!/usr/bin/env python3
"""Probe for the Upload Manager Tab plugin. Drives a live OctoPrint rig with Playwright.

Environment:
  UMT_BASE   rig URL (default http://127.0.0.1:5097)
  UMT_RIG    rig directory holding apikey (default ~/octoprint-rigs/live20)
  UMT_ONLY   comma list of check numbers to run (default: all)

Speed: checks are jobs run in parallel, each with its own browser. Each job uses fresh browser
contexts, so localStorage is never shared. Plugin settings reach the page through a per-context
response rewrite of GET /api/settings. The plugin's own server settings are set to the defaults for
the run and put back after it.
Settings that change during a check go through the page's own observables. Requests the plugin
does not need (webcam, third-party hosts) are aborted. Waits are on conditions, not on time.

Output: one PASS or FAIL line per numbered check, SKIP lines for checks that do not apply, a NOTE line when
OctoPrint sent an empty file list, and TIME lines with each job's wall-clock time. Exits non-zero on any FAIL.

Clean up: everything the probe makes is noted before it is made, and removed at the end, after an error
and after Ctrl-C, SIGTERM or a closed terminal. What was on the server before is never written over or removed.
"""
import itertools
import json
import os
import re
import secrets
import signal
import sys
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from functools import partial
from multiprocessing import active_children, get_context
from urllib.parse import urlencode

from playwright.sync_api import sync_playwright

RIG = os.path.expanduser(os.environ.get("UMT_RIG", "~/octoprint-rigs/live20"))
BASE = os.environ.get("UMT_BASE", "http://127.0.0.1:5097")
TAB = "#tab_plugin_uploadmanagertab"
DIALOG = "#plugin_uploadmanager_dialog"
VIEW_KEY = "plugin.uploadmanagertab.view"
FILES_LISTING = re.compile(r"/api/files\?")
WORKERS = int(os.environ.get("UMT_WORKERS", "4"))  # worker processes, one browser each
# The machine is shared; these flags cut each browser's footprint without changing page behaviour.
BROWSER_ARGS = ["--no-proxy-server", "--disable-gpu", "--disable-dev-shm-usage", "--disable-extensions",
                "--disable-background-networking", "--disable-component-update", "--disable-sync"]
ROWS_TARGET = 20  # visible rows the fill-vertical wrapper needs to overflow at 900 px; bulk files fill the rest

DEFAULTS = {
    "fill_horizontal": True,
    "fill_vertical": True,
    "hide_pattern": "@eaDir",
    "remember_view": True,
    "show_uploaded": True,
    "show_printed": True,
    "show_size": True,
    "files_icon": "gray",
}

with open(os.path.join(RIG, "apikey")) as fh:
    APIKEY = fh.read().strip()

_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
RUN = uuid.uuid4().hex[:6]
created_files = []
created_dirs = []
created_lock = __import__("threading").Lock()
undo = []  # (label, call) for all else this run changes; run last first, after the files
CLEANUP_FAILS = []
ALL_ERRORS = []
PROC_ERRORS = []  # errors from the pages this worker process has closed; returned with each job
PROC_EMPTY = []  # empty file lists this worker process asked for again; returned with each job


# ---------- API ----------

def api(method, path, body=None, raw=None):
    headers = {"X-Api-Key": APIKEY}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if raw is not None:
        data, ctype = raw
        headers["Content-Type"] = ctype
    req = urllib.request.Request(BASE + path, data=data, method=method, headers=headers)
    with _opener.open(req, timeout=30) as resp:
        payload = resp.read()
        return json.loads(payload) if payload else None


SERVER_VERSION = api("GET", "/api/version")["server"]
# OctoPrint 2.0 lists every storage; 1.11 has one listing and no storage selector.
MULTI = not SERVER_VERSION.startswith("1.")


def set_settings(values):
    api("POST", "/api/settings", {"plugins": {"uploadmanagertab": values}})


def upload(folder, name, size=4):
    boundary = "umtprobe" + uuid.uuid4().hex
    folder_part = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"path\"\r\n\r\n{folder}\r\n"
        if folder else ""
    )
    head = (
        f"{folder_part}--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
        f"filename=\"{name}\"\r\nContent-Type: application/octet-stream\r\n\r\n"
    ).encode()
    body = head + (b"G28\n" * size)[:size] + f"\r\n--{boundary}--\r\n".encode()
    with created_lock:
        created_files.append(f"{folder}/{name}" if folder else name)
    api("POST", "/api/files/local", raw=(body, f"multipart/form-data; boundary={boundary}"))


def mkdir(name):
    body = urlencode({"foldername": name}).encode()
    with created_lock:
        created_dirs.append(name)
    api("POST", "/api/files/local", raw=(body, "application/x-www-form-urlencoded"))


def delete(path):
    """Already gone is fine. Any other error is the caller's to report."""
    try:
        api("DELETE", path)
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise


def remove(rel):
    delete("/api/files/local/" + rel)


def build_fixtures():
    """One batch: the fewest bulk files that still overflow, plus the named fixtures.
    A name that is already on the server is used as it is, so it is never written over or removed."""
    have = {path.casefold() for path in local_tree()}
    files, dirs = ["test.gcode", "bench.gcode"], ["@eaDir", "umtdir"]
    # Rows already on the rig count toward the overflow, so the bulk count depends on them.
    rows = {path for path in have if "/" not in path} | {"test.gcode", "bench.gcode", "umtdir"}
    free = (n for n in (f"umt_bulk_{i:02d}.gcode" for i in itertools.count(1)) if n not in have)
    files += itertools.islice(free, max(0, ROWS_TARGET - len(rows - {"@eadir"})))
    with ThreadPoolExecutor(16) as ex:
        futures = [ex.submit(upload, "", n) for n in files if n.casefold() not in have]
        futures += [ex.submit(mkdir, n) for n in dirs if n.casefold() not in have]
        for fut in futures:
            fut.result()
    if "umtdir/umt_inner.gcode" not in have:
        upload("umtdir", "umt_inner.gcode")
    return {*files, *dirs, "umtdir/umt_inner.gcode"} <= set(local_tree())


def clean_up():
    """Removes the files and folders, then undoes the rest. One failure never stops the others."""
    def attempt(label, call):
        # OctoPrint can answer 500 or 409 while it still analyses a file, so a failure is tried again
        for pause in (1, 3, None):
            try:
                return call()
            except Exception as exc:
                if pause is None:
                    CLEANUP_FAILS.append(f"{label} {type(exc).__name__}: {exc}")
                else:
                    time.sleep(pause)

    with ThreadPoolExecutor(16) as ex:
        list(ex.map(lambda rel: attempt(rel, partial(remove, rel)), reversed(created_files)))
        list(ex.map(lambda rel: attempt(rel, partial(remove, rel)), reversed(created_dirs)))
    for label, call in reversed(undo):
        attempt(label, call)


# ---------- page wrapper ----------

class P:
    """One browser context and page. Plugin settings come from cfg, not the server."""

    def __init__(self, browser, seed=None, settings=None, hold=False):
        self.ctx = browser.new_context(viewport={"width": 1400, "height": 900})
        self.page = self.ctx.new_page()
        self.errs = []
        self.cfg = {"settings": dict(settings or {}), "hold": hold, "held": [], "listing": None}
        if seed is not None:
            raw = seed if isinstance(seed, str) else json.dumps(seed)
            self.ctx.add_init_script(
                "try { if (!sessionStorage.getItem('umt-seeded')) {"
                f" localStorage.setItem({json.dumps(VIEW_KEY)}, {json.dumps(raw)});"
                " sessionStorage.setItem('umt-seeded', '1'); } } catch (e) {}"
            )
        self.ctx.route("**/*", self._route)
        self.page.on("pageerror", lambda e: self.errs.append(f"pageerror {str(e)[:300]}"))
        self.page.on("console", self._console)
        self.page.on("response", lambda r: r.status >= 400 and "uploadmanagertab" in r.url
                     and self.errs.append(f"http {r.status} {r.url}"))

    def _console(self, m):
        if m.type == "error" and "uploadmanagertab" in ((m.text or "") + (m.location or {}).get("url", "")):
            self.errs.append(f"console {m.text[:300]}")

    def _route(self, route):
        url = route.request.url
        if not url.startswith(BASE) or "/webcam" in url:
            return route.abort()
        if FILES_LISTING.search(url):
            if not self.cfg["hold"]:
                return self._listing(route, self.cfg["listing"])
            self.cfg["held"].append(route)
            return None
        if url == BASE + "/api/settings" and route.request.method == "GET":
            resp = route.fetch()
            data = resp.json()
            data.setdefault("plugins", {})["uploadmanagertab"] = {**DEFAULTS, **self.cfg["settings"]}
            return route.fulfill(status=200, content_type="application/json", body=json.dumps(data))
        return route.continue_()

    def _listing(self, route, transform=None):
        """Answers a file list request from the server, changed by transform when one is given.

        OctoPrint 2.0 sends an empty local list, not an error, when a folder goes away while it reads the
        uploads. Another job removes a folder, and every page would drop to the root. The fixtures are always
        there, so an empty list is asked for again."""
        for pause in (0.2, 1, None):
            resp = route.fetch()
            data = resp.json() if resp.status == 200 else {}
            if pause is None or data.get("local", {}).get("files") != []:
                break
            PROC_EMPTY.append(route.request.url)
            time.sleep(pause)
        if transform is None:
            return route.fulfill(response=resp)
        return route.fulfill(status=200, content_type="application/json", body=json.dumps(transform(data)))

    def open_tab(self, rows=True):
        self.page.wait_for_selector(f'a[href="{TAB}"]', state="visible", timeout=60000)
        self.page.click(f'a[href="{TAB}"]')
        if rows:
            self.page.wait_for_function(
                f"() => document.querySelectorAll('{DIALOG} tbody tr').length > 0", timeout=20000)

    def start(self, rows=True):
        self.page.goto(BASE + "/", wait_until="domcontentloaded")
        self.open_tab(rows)

    def reload(self, settings=None, view=None, hold=None, rows=True):
        """Reload for load-time behaviour. view: None keeps the key, "" removes it, else stored."""
        if settings is not None:
            self.cfg["settings"] = dict(settings)
        if hold is not None:
            self.cfg["hold"] = hold
        if view is not None:
            raw = None if view == "" else (view if isinstance(view, str) else json.dumps(view))
            self.page.evaluate("([k, v]) => { if (v === null) localStorage.removeItem(k);"
                               " else localStorage.setItem(k, v); }", [VIEW_KEY, raw])
        self.page.reload(wait_until="domcontentloaded")
        self.open_tab(rows)

    def wait_held(self, timeout=8.0):
        deadline = time.time() + timeout
        while not self.cfg["held"] and time.time() < deadline:
            self.page.wait_for_timeout(20)
        return bool(self.cfg["held"])

    def release(self, transform=None):
        self.cfg["hold"] = False
        held, self.cfg["held"] = self.cfg["held"], []
        for route in held:
            self._listing(route, transform)

    def wait_js(self, expr, arg=None, timeout=8000):
        try:
            self.page.wait_for_function(expr, arg=arg, timeout=timeout)
            return True
        except Exception:
            return False

    def eval(self, expr, arg=None):
        return self.page.evaluate(expr, arg) if arg is not None else self.page.evaluate(expr)

    def close(self):
        PROC_ERRORS.extend(self.errs)
        self.ctx.unroute_all(behavior="wait")  # a file list may still be on its way
        self.ctx.close()


VM_JS = "ko.dataFor(document.getElementById('plugin_uploadmanager_dialog'))"
SET_JS = "ko.dataFor(document.getElementById('settings_dialog')).settings.plugins.uploadmanagertab"
NAMES_JS = "[...document.querySelectorAll('#plugin_uploadmanager_dialog tbody td.title')].map(td => td.textContent.trim())"


def cur_path(p):
    return p.eval(f"() => {{ const v = {VM_JS}.currentPath(); return v ? v : ''; }}")


def wait_path(p, expected):
    return p.wait_js(f"(e) => {{ const v = {VM_JS}.currentPath(); return (v ? v : '') === e; }}", arg=expected)


def names(p):
    return p.eval(f"() => {NAMES_JS}")


def wait_names(p, cond, timeout=8000):
    return p.wait_js(f"() => {{ const n = {NAMES_JS}; return ({cond}); }}", timeout=timeout)


def names_now(p, cond):
    """Predicate on the rows as they are now. Knockout updates the list synchronously, so a live
    change must already show here: no wait, navigation, refresh or reload is allowed before it."""
    return p.eval(f"() => {{ const n = {NAMES_JS}; return ({cond}); }}")


def stored_view(p):
    return p.eval("(k) => window.localStorage.getItem(k)", VIEW_KEY)


def stored_obj(p):
    return json.loads(stored_view(p) or "null") or {}


def set_live(p, key, value):
    p.eval(f"([k, v]) => {{ {SET_JS}[k](v); }}", [key, value])


def set_list_style(p, style):
    p.eval(f"(s) => {{ {VM_JS}.listStyle(s); }}", style)


def enter_folder(p, name):
    p.page.locator(f"{DIALOG} tbody tr", has_text=name).first.dblclick()
    return wait_path(p, name)


def click_back(p):
    p.page.locator(f"{DIALOG} tbody tr", has_text="Back").first.click()
    return wait_path(p, "")


def refresh(p):
    """Push a new listing into the bundled view model, as a file refresh does (synchronous)."""
    if MULTI:
        p.eval("() => { const vm = " + VM_JS + "; vm.files.storageFiles({...vm.files.storageFiles()}); }")
    else:
        p.eval("() => { const vm = " + VM_JS + "; vm.files.allItems([...vm.files.allItems()]); }")


def add_sdcard(data):
    """Test-only: the listing also offers an 'sdcard' storage holding the same files as local."""
    data["sdcard"] = json.loads(json.dumps(data["local"]))
    return data


def open_settings(p):
    p.eval("() => $('#settings_dialog').modal('show')")
    p.page.wait_for_selector("#settings-uploadmanagertab-fill-horizontal", state="attached", timeout=30000)


def close_settings(p):
    p.eval("() => $('#settings_dialog').modal('hide')")
    p.wait_js("() => !document.getElementById('settings_dialog').classList.contains('in')")


def click_setting(p, element_id, state):
    p.eval("([id, st]) => { const el = document.getElementById(id); if (el.checked !== st) el.click(); }",
           [element_id, state])


def set_setting_element(p, element_id, value):
    p.eval("([id, v]) => { const el = document.getElementById(id); el.value = v;"
           " el.dispatchEvent(new Event('change', {bubbles: true})); }", [element_id, value])


METRICS_JS = """() => {
    const d = document.getElementById('plugin_uploadmanager_dialog');
    const r = d.getBoundingClientRect();
    const t = getComputedStyle(document.getElementById('tabs_content'));
    const w = d.querySelector('.table-wrapper');
    const wr = w ? w.getBoundingClientRect() : null;
    return {
        width: r.width, bottom: r.bottom, height: r.height, inline: d.style.height,
        padL: parseFloat(t.paddingLeft), padR: parseFloat(t.paddingRight),
        padB: parseFloat(t.paddingBottom), innerH: window.innerHeight,
        overflow: w ? getComputedStyle(w).overflowY : null,
        clientH: w ? w.clientHeight : null, scrollH: w ? w.scrollHeight : null,
        wrapBottom: wr ? wr.bottom : null,
    };
}"""

BOTTOM_OK_JS = """() => {
    const d = document.getElementById('plugin_uploadmanager_dialog');
    const pb = parseFloat(getComputedStyle(document.getElementById('tabs_content')).paddingBottom) || 0;
    return d.style.height !== '' && Math.abs(d.getBoundingClientRect().bottom - (window.innerHeight - pb)) <= 2;
}"""


def column_state(p, col):
    return p.eval("""(col) => {
        const cells = [...document.querySelectorAll(
            '#plugin_uploadmanager_dialog th.' + col + ', #plugin_uploadmanager_dialog td.' + col)];
        return cells.map(c => getComputedStyle(c).display);
    }""", col)


def column_hidden_js(col):
    return (f"() => {{ const c = [...document.querySelectorAll("
            f"'#plugin_uploadmanager_dialog th.{col}, #plugin_uploadmanager_dialog td.{col}')];"
            " return c.length > 0 && c.every(x => getComputedStyle(x).display === 'none'); }")


def column_shown_js(col):
    return (f"() => {{ const c = [...document.querySelectorAll("
            f"'#plugin_uploadmanager_dialog th.{col}, #plugin_uploadmanager_dialog td.{col}')];"
            " return c.length > 0 && c.every(x => getComputedStyle(x).display !== 'none'); }")


def back_row_visible(p):
    return p.eval("""() => [...document.querySelectorAll('#plugin_uploadmanager_dialog tbody tr')]
        .some(tr => tr.textContent.indexOf('Back') >= 0 && getComputedStyle(tr).display !== 'none')""")


ICON_JS = """() => {
    const b = $('#files_wrapper .accordion-heading .fa-folder-tree').closest('.accordion-heading-button')[0];
    if (!b) return null;
    return {inactive: b.classList.contains('uploadmanagertab-inactive'),
            hidden: b.classList.contains('uploadmanagertab-hidden'),
            opacity: getComputedStyle(b).opacity,
            display: getComputedStyle(b).display};
}"""

LAYOUT_JS = """() => {
    const table = document.querySelector('#plugin_uploadmanager_dialog table');
    const vis = el => getComputedStyle(el).display !== 'none';
    const sum = cs => cs.reduce((a, c) => a + c.getBoundingClientRect().width, 0);
    const tw = table.getBoundingClientRect().width;
    const headers = [...table.querySelectorAll('thead th')].filter(vis);
    const rows = [...table.querySelectorAll('tbody tr')];
    const data = rows.filter(tr => tr.querySelector('td.title')).map(tr => {
        const cs = [...tr.children].filter(vis);
        return {sum: sum(cs), lefts: cs.map(c => c.getBoundingClientRect().left)};
    });
    const back = rows.find(tr => !tr.querySelector('td.title') && tr.textContent.indexOf('Back') >= 0);
    let backInfo = null;
    if (back) {
        const cs = [...back.children].filter(vis);
        backInfo = {sum: sum(cs), cells: cs.length};
    }
    return {tw: tw, headers: headers.length, hl: headers.map(h => h.getBoundingClientRect().left),
            data: data, back: backInfo};
}"""


def layout(rec, p, label, in_folder):
    """Visible cells must fill the table, line up with the headers, and the Back row must span it."""
    m = p.eval(LAYOUT_JS)
    tw = m["tw"]
    rec.ok(m["headers"] >= 2, f"{label}: header cells missing")
    rec.ok(len(m["data"]) > 0, f"{label}: no data rows to measure")
    for i, row in enumerate(m["data"]):
        rec.ok(abs(row["sum"] - tw) <= 2, f"{label}: data row {i} visible cells sum {row['sum']:.0f} of table {tw:.0f}")
        rec.ok(len(row["lefts"]) == m["headers"],
               f"{label}: data row {i} shows {len(row['lefts'])} cells under {m['headers']} headers")
        for h, d in zip(m["hl"], row["lefts"]):
            rec.ok(abs(h - d) <= 2, f"{label}: data cell at {d:.0f} does not line up with header at {h:.0f}")
    if in_folder:
        rec.ok(m["back"] is not None, f"{label}: no Back row")
        if m["back"] is not None:
            rec.ok(abs(m["back"]["sum"] - tw) <= 2, f"{label}: Back row spans {m['back']['sum']:.0f} of table {tw:.0f}")
    else:
        rec.ok(m["back"] is None, f"{label}: Back row shown at root")


# ---------- recording ----------

class Rec:
    def __init__(self, num, name):
        self.num = num
        self.name = name
        self.fails = []
        self.skips = []
        self.elapsed = 0.0
        self.errors = []
        self.empty = 0

    def ok(self, cond, msg):
        if not cond:
            self.fails.append(msg)
        return cond

    def skip(self, what):
        self.skips.append(what)


def skip_line(what):
    return f"SKIP {what}"


# ---------- jobs ----------

def job_panel(rec, browser):
    p = P(browser, settings={})
    p.start()
    open_settings(p)
    p.page.wait_for_timeout(0)
    for box in ["fill-horizontal", "fill-vertical", "remember-view", "show-uploaded", "show-printed", "show-size"]:
        rec.ok(p.page.is_checked(f"#settings-uploadmanagertab-{box}"), f"{box} not checked by default")
    rec.ok(p.page.input_value("#settings-uploadmanagertab-hide-pattern") == "@eaDir", "hide pattern default wrong")
    rec.ok(p.page.input_value("#settings-uploadmanagertab-files-icon") == "gray", "files icon default wrong")
    # The page reads defaults through the settings response rewrite, so also read the server's own
    # settings (not rewritten) and check the plugin block there.
    server_block = api("GET", "/api/settings")["plugins"]["uploadmanagertab"]
    rec.ok(all(server_block.get(k) == v for k, v in DEFAULTS.items()),
           f"server settings differ from the defaults: {server_block}")
    close_settings(p)
    p.close()


def job_fill_horizontal(rec, browser):
    p = P(browser)
    p.start()
    on = p.eval(METRICS_JS)
    pad_sum = on["padL"] + on["padR"]
    rec.ok(pad_sum > 0, "tabs_content has no horizontal padding to test")
    open_settings(p)
    click_setting(p, "settings-uploadmanagertab-fill-horizontal", False)
    close_settings(p)
    p.wait_js("(t) => Math.abs(document.getElementById('plugin_uploadmanager_dialog').getBoundingClientRect().width - t) <= 1.5",
              arg=on["width"] - pad_sum)
    off = p.eval(METRICS_JS)
    rec.ok(abs((on["width"] - off["width"]) - pad_sum) <= 1.5,
           f"width delta {on['width'] - off['width']:.1f} vs padding {pad_sum:.1f}")
    open_settings(p)
    click_setting(p, "settings-uploadmanagertab-fill-horizontal", True)
    close_settings(p)
    back_ok = p.wait_js("(t) => Math.abs(document.getElementById('plugin_uploadmanager_dialog').getBoundingClientRect().width - t) <= 1.5",
                        arg=on["width"])
    rec.ok(back_ok, "re-enabling did not restore the width")
    p.close()


def job_fill_vertical(rec, browser):
    p = P(browser)
    p.start()
    m = p.eval(METRICS_JS)
    rec.ok(m["inline"] != "", "no inline height with fill vertical on")
    rec.ok(abs(m["bottom"] - (m["innerH"] - m["padB"])) <= 2,
           f"bottom {m['bottom']:.1f} vs {m['innerH'] - m['padB']:.1f}")
    rec.ok(m["overflow"] in ("auto", "scroll"), f"wrapper overflow {m['overflow']}")
    rec.ok(m["clientH"] < m["scrollH"], "wrapper does not scroll its rows")
    rec.ok(m["wrapBottom"] <= m["bottom"] + 1, "wrapper extends below the dialog")
    p.page.set_viewport_size({"width": 1400, "height": 700})
    p.wait_js(BOTTOM_OK_JS)
    m2 = p.eval(METRICS_JS)
    rec.ok(abs(m2["bottom"] - (m2["innerH"] - m2["padB"])) <= 2, "bottom did not follow resize")
    rec.ok(m2["height"] < m["height"] - 100, f"height {m['height']:.0f} -> {m2['height']:.0f} on resize")
    p.page.set_viewport_size({"width": 1400, "height": 900})
    p.wait_js(BOTTOM_OK_JS)

    p.reload(settings={"fill_vertical": False})
    m3 = p.eval(METRICS_JS)
    rec.ok(m3["inline"] == "", f"inline height present with fill vertical off: {m3['inline']}")
    rec.ok(m3["overflow"] == "visible", f"wrapper still clips: {m3['overflow']}")
    rec.ok(m3["clientH"] >= m3["scrollH"], "wrapper scrolls with fill vertical off")
    rec.ok(p.eval("() => document.documentElement.scrollHeight > window.innerHeight"),
           "page does not overflow the window")
    p.eval("() => window.scrollTo(0, 300)")
    rec.ok(p.eval("() => window.scrollY") > 0, "page does not scroll")

    # Height floor: in a short window the raw height (innerHeight - top - padding-bottom) is under
    # 320, so only the floor keeps the dialog at 320. The JS floor (Math.max(320, height)) and the
    # CSS min-height: 320px on .uploadmanagertab-fill-vertical both hold this line, so a mutation
    # must remove both to fail here.
    set_live(p, "fill_vertical", True)
    p.wait_js("() => document.getElementById('plugin_uploadmanager_dialog').style.height !== ''")
    p.eval("() => window.scrollTo(0, 0)")
    p.page.set_viewport_size({"width": 1400, "height": 400})
    # At 400 px the floor (320) is taller than the room below the dialog, so the wait is on the floor itself.
    p.wait_js("() => Math.abs(parseFloat(document.getElementById('plugin_uploadmanager_dialog').style.height) - 320) < 0.5")
    m4 = p.eval(METRICS_JS)
    raw = m4["innerH"] - (m4["bottom"] - m4["height"]) - m4["padB"]
    rec.ok(raw < 320, f"short window is not short enough to test the floor: raw {raw:.0f}")
    rec.ok(m4["height"] >= 320 - 0.5, f"dialog {m4['height']:.1f}px under the 320px floor")
    p.close()


def job_hide_pattern(rec, browser):
    p = P(browser)
    p.start()
    n = names(p)
    rec.ok("@eaDir" not in n, "@eaDir shown by default")
    rec.ok("bench.gcode" in n and "umtdir" in n, "non-matching items missing by default")

    set_live(p, "hide_pattern", "")
    rec.ok(names_now(p, "n.includes('@eaDir')"), "@eaDir hidden with an empty pattern")

    set_live(p, "hide_pattern", "@EADIR")
    rec.ok(names_now(p, "!n.includes('@eaDir')"), "@EADIR did not hide @eaDir (case)")

    set_live(p, "hide_pattern", "te*")
    rec.ok(names_now(p, "!n.includes('test.gcode')"), "te* did not hide test.gcode")
    n = names(p)
    rec.ok("bench.gcode" in n and "@eaDir" in n and "umtdir" in n, "te* hid other names")

    mark = len(p.errs)
    set_live(p, "hide_pattern", "[(")
    rec.ok(names_now(p, "n.includes('test.gcode')"), "[( hid something")
    p.page.wait_for_timeout(300)  # negative assertion: a short settle is enough
    rec.ok(not p.errs[mark:], f"[( raised errors: {p.errs[mark:][:2]}")

    # List parsing: spaces around each comma-separated entry are trimmed.
    set_live(p, "hide_pattern", "  te*  ,   @eaDir  ")
    rec.ok(names_now(p, "!n.includes('test.gcode') && !n.includes('@eaDir')"),
           "padded list not trimmed")
    n = names(p)
    rec.ok("bench.gcode" in n and "umtdir" in n, "padded list hid non-matching names")
    p.close()


def job_restore_hold(rec, browser):
    """Restoring holds the listing back: the key must stay put, the folder applies on arrival."""
    p = P(browser, seed={"path": "umtdir", "storage": "local", "listStyle": "files_folders"}, hold=True)
    p.start(rows=False)
    rec.ok(p.wait_held(), "listing was never held, so restore did not wait")
    during = stored_obj(p)
    rec.ok(during.get("path") == "umtdir", f"key path during restore: {during.get('path')!r}")
    rec.ok(during.get("listStyle") == "files_folders", f"key listStyle during restore: {during.get('listStyle')!r}")
    rec.ok(cur_path(p) == "", "folder applied before the listing arrived")
    p.release()
    rec.ok(wait_path(p, "umtdir"), "folder not restored once the listing arrived")
    after = stored_obj(p)
    rec.ok(after.get("path") == "umtdir" and after.get("listStyle") == "files_folders", f"key after restore: {after}")
    p.close()


def job_restore_dispose(rec, browser):
    """The one-shot is disposed after it fires: a later listing update must not move the user."""
    p = P(browser, seed={"path": "umtdir", "storage": "local", "listStyle": "folders_files"}, hold=True)
    p.start(rows=False)
    rec.ok(p.wait_held(), "dispose case: listing not held")
    p.release()
    rec.ok(wait_path(p, "umtdir"), "dispose case: folder not restored")
    rec.ok(click_back(p), "Back did not return to root")
    refresh(p)
    p.page.wait_for_timeout(300)  # negative assertion: a short settle is enough
    rec.ok(cur_path(p) == "", f"a later listing update moved the user to {cur_path(p)!r}")
    p.close()


def job_restore_gone(rec, browser):
    """Already loaded and the saved folder is gone: settle at once, so a later navigation is stored."""
    p = P(browser, seed={"path": "nosuch", "storage": "local", "listStyle": "folders_files"})
    p.start()
    rec.ok(cur_path(p) == "", "gone folder did not fall back to root")
    rec.ok(enter_folder(p, "umtdir"), "navigation after a gone folder did not open")
    rec.ok(stored_obj(p).get("path") == "umtdir", f"navigation after a gone folder was not stored: {stored_obj(p)}")
    p.close()


def job_restore_sdcard(rec, browser):
    """A saved non-local storage survives the wait when the late listing offers it (2.0 only)."""
    if not MULTI:
        rec.skip("saved non-local storage survives the wait (no storage selector on 1.11)")
        return
    p = P(browser, seed={"path": "umtdir", "storage": "sdcard", "listStyle": "mixed"}, hold=True)
    p.start(rows=False)
    rec.ok(p.wait_held(), "sdcard case: listing not held")
    rec.ok(stored_obj(p).get("storage") == "sdcard", f"key lost the saved storage during the wait: {stored_obj(p)}")
    p.release(transform=add_sdcard)
    rec.ok(wait_path(p, "umtdir"), "saved sdcard folder not restored after the late listing")
    st = p.eval(f"() => {VM_JS}.currentStorage()")
    rec.ok(st == "sdcard", f"saved sdcard storage lost to {st!r} during the wait")
    rec.ok(stored_obj(p).get("storage") == "sdcard", f"sdcard not stored: {stored_obj(p)}")
    p.close()


def job_restore_empty_list(rec, browser, then):
    """OctoPrint 2.0 sends an empty local list when it fails to read the uploads. The page asks once more by itself
    and opens the saved folder then. It does not when the user has moved or turned the setting off meanwhile, and a
    list that comes after the second one never moves the user."""
    if not MULTI:
        rec.skip(f"an empty first list, then {then} (1.11 sends an error instead)")
        return
    # these two save a storage that shows up later, like a printer that is not connected yet
    storage = "sdcard" if then in ("still empty", "the saved storage came empty") else "local"
    p = P(browser, seed={"path": "umtdir", "storage": storage, "listStyle": "mixed"})

    def empty(data):
        return {**data, "local": {**data["local"], "files": []}}

    second = {"still empty": empty, "the saved storage came empty": lambda data: add_sdcard(empty(data))}
    home = "sdcard:" if then == "the saved storage came empty" else "local:"

    def first(data):
        p.cfg["hold"] = True  # the page's next request waits until release()
        return empty(data)

    def view():
        return p.eval(f"() => {VM_JS}.currentStorage() + ':' + ({VM_JS}.currentPath() || '')")

    p.cfg["listing"] = first
    p.start(rows=False)
    rec.ok(p.wait_held(), "the page did not ask again after an empty list")
    rec.ok(view() == "local:" and stored_obj(p).get("path") == "umtdir", f"after the empty list: {view()}, {stored_obj(p)}")
    if then == "the user moved":
        p.eval(f"() => {{ {VM_JS}.currentStorage('sdcard'); {VM_JS}.currentStorage('local'); }}")
    if then == "the setting went off":
        set_live(p, "remember_view", False)
    p.cfg["listing"] = add_sdcard
    p.release(transform=second.get(then, add_sdcard))
    if then == "a full list":
        rec.ok(wait_path(p, "umtdir"), "an empty first list lost the saved folder")
        rec.ok(click_back(p), "Back did not return to root")
    # one more list, after the page's own second one has settled; eval waits until the page has taken it in
    rec.ok(p.wait_js(f"() => {VM_JS}.files._otherRequestInProgress === undefined"), "the second list never settled")
    rec.ok(view() == home, f"after {then}, the second list left the user at {view()}")
    if then in second:
        rec.ok(stored_obj(p).get("path") == "umtdir", f"after {then}, the saved view was written over: {stored_obj(p)}")
    p.eval(f"() => new Promise(done => {{ {VM_JS}.files.requestData().always(() => done()); setTimeout(done, 20000); }})")
    rec.ok(p.eval(f"() => ['local', 'sdcard'].every(k => {VM_JS}.files.itemsForStorage(k).length > 0)"),
           "the third list was not the full one")
    p.page.wait_for_timeout(300)  # negative assertion: a short settle is enough
    rec.ok(view() == home, f"after {then}, a list moved the user to {view()}")
    if then == "the setting went off":
        rec.ok(stored_view(p) is None, f"view stored with the setting off: {stored_obj(p)}")
    else:
        rec.ok(enter_folder(p, "umtdir"), "navigation after an empty first list did not open")
        now = stored_obj(p)
        rec.ok((f"{now.get('storage')}:", now.get("path")) == (home, "umtdir"), f"that navigation was not stored: {now}")
    p.close()


def job_unavailable_storage(rec, browser, path):
    """A stored storage that is not offered is ignored; the view stays on local (2.0 only)."""
    if not MULTI:
        rec.skip("unavailable storage falls back to local (no storage selector on 1.11)")
        return
    p = P(browser, seed={"path": path, "storage": "sdcard", "listStyle": "mixed"})
    p.start()
    st = p.eval(f"() => {VM_JS}.currentStorage()")
    rec.ok(st == "local", f"unavailable storage applied for {path!r}: {st!r}")
    if path:
        rec.ok(wait_path(p, "umtdir"), "stored folder not found under local after storage fallback")
    p.close()


def job_restore_basic(rec, browser):
    """Stored path and list style are written as they change, and both come back after a reload."""
    p = P(browser)
    p.start()
    rec.ok(enter_folder(p, "umtdir"), "folder did not open")
    rec.ok(stored_obj(p).get("path") == "umtdir", f"stored path {stored_obj(p).get('path')!r}")
    set_list_style(p, "files_folders")
    rec.ok(stored_obj(p).get("listStyle") == "files_folders", "listStyle not stored")
    p.reload()
    rec.ok(wait_path(p, "umtdir"), "folder not restored after reload")
    style = p.eval(f"() => {VM_JS}.listStyle()")
    rec.ok(style == "files_folders", f"listStyle not restored: {style!r}")
    p.close()


def job_startup_race(rec, browser):
    """A reload during startup must not overwrite the saved path with ""."""
    p = P(browser, seed={"path": "umtdir", "storage": "local", "listStyle": "folders_files"})
    p.page.goto(BASE + "/", wait_until="commit")
    p.page.reload(wait_until="domcontentloaded")
    p.open_tab()
    rec.ok(wait_path(p, "umtdir"), "startup reload lost the saved folder")
    rec.ok(stored_obj(p).get("path") == "umtdir", f"startup reload overwrote path: {stored_obj(p).get('path')!r}")
    p.close()


def job_deleted_and_corrupt(rec, browser, gone):
    mkdir(gone)
    p = P(browser)
    p.start()
    rec.ok(enter_folder(p, gone), f"{gone} did not open")
    remove(gone)
    mark = len(p.errs)
    p.reload(view=None)
    rec.ok(cur_path(p) == "", "deleted folder did not fall back to root")
    rec.ok(not p.errs[mark:], f"errors after deleted folder: {p.errs[mark:][:2]}")

    p.close()


def job_corrupt_key(rec, browser):
    p = P(browser, seed="{")
    p.start()
    rec.ok(cur_path(p) == "", "corrupt key did not fall back to root")
    rec.ok(not p.errs, f"errors after corrupt key: {p.errs[:2]}")
    p.close()


def job_remember_off_at_load(rec, browser):
    """Remember view off at load removes a stored key, and writes nothing while off."""
    p = P(browser, seed={"path": "umtdir", "storage": "local", "listStyle": "mixed"},
          settings={"remember_view": False})
    p.start()
    rec.ok(stored_view(p) is None, "setting off did not remove the key on load")
    rec.ok(enter_folder(p, "umtdir"), "folder did not open with remember off")
    rec.ok(stored_view(p) is None, "view written while remember is off")
    p.close()


def job_remember_off_reload(rec, browser):
    """A stored key is still removed on a later load with the setting off."""
    p = P(browser, seed={"path": "umtdir", "storage": "local", "listStyle": "mixed"},
          settings={"remember_view": False})
    p.start()
    rec.ok(stored_view(p) is None, "key kept on load with remember off")
    p.reload(view={"path": "umtdir", "storage": "local", "listStyle": "mixed"})
    rec.ok(stored_view(p) is None, "key reappeared on a later load with remember off")
    p.close()


def job_storage_change(rec, browser):
    """A storage change writes the key (2.0 only): at root, switch storage in the page, read the key."""
    if not MULTI:
        rec.skip("storage change writes the key (no storage selector on 1.11)")
        return
    p = P(browser)
    p.start()
    set_storage = f"(s) => {{ {VM_JS}.currentStorage(s); }}"
    p.eval(set_storage, "sdcard")
    rec.ok(p.wait_js("() => { try { return JSON.parse(localStorage.getItem('plugin.uploadmanagertab.view') || 'null').storage === 'sdcard'; } catch (e) { return false; } }"),
           f"storage change not stored: {stored_obj(p)}")
    p.eval(set_storage, "local")
    rec.ok(p.wait_js("() => { try { return JSON.parse(localStorage.getItem('plugin.uploadmanagertab.view') || 'null').storage === 'local'; } catch (e) { return false; } }"),
           f"storage change back not stored: {stored_obj(p)}")
    p.close()


def job_columns_at_load(rec, browser, col, key):
    p = P(browser, seed={"path": "umtdir", "storage": "local", "listStyle": "folders_files"},
          settings={key: False})
    p.start()
    rec.ok(wait_path(p, "umtdir"), f"{col}: folder not open")
    states = column_state(p, col)
    rec.ok(len(states) > 0, f"{col}: no cells found")
    rec.ok(all(s == "none" for s in states), f"{col}: cells still displayed {states[:4]}")
    rec.ok(back_row_visible(p), f"{col}: Back row not rendered")
    p.close()


def job_layout_combos(rec, browser, combos):
    p = P(browser)
    p.start()
    for show_uploaded, show_printed, show_size in combos:
        label = (f"uploaded={'on' if show_uploaded else 'off'} printed={'on' if show_printed else 'off'} "
                 f"size={'on' if show_size else 'off'}")
        set_live(p, "show_uploaded", show_uploaded)
        set_live(p, "show_printed", show_printed)
        set_live(p, "show_size", show_size)
        layout(rec, p, f"{label} root", False)
        rec.ok(enter_folder(p, "umtdir"), f"{label}: folder did not open")
        layout(rec, p, f"{label} folder", True)
        refresh(p)
        layout(rec, p, f"{label} folder after refresh", True)
        rec.ok(click_back(p), f"{label}: Back row did not navigate up")
        layout(rec, p, f"{label} root after navigating out", False)
        refresh(p)
        layout(rec, p, f"{label} root after refresh", False)
    p.close()


def job_icon_gray(rec, browser):
    p = P(browser)
    p.start()
    on = p.eval(ICON_JS)
    rec.ok(on is not None, "files panel icon not found")
    if on is not None:
        rec.ok(on["inactive"] and abs(float(on["opacity"]) - 0.35) < 0.01, f"gray not applied on the tab: {on}")
    p.eval("() => $('#tabs a[href=\"#control\"]').tab('show')")
    p.wait_js("() => !document.querySelector('#files_wrapper .accordion-heading .fa-folder-tree')"
              ".closest('.accordion-heading-button').classList.contains('uploadmanagertab-inactive')")
    off = p.eval(ICON_JS)
    if off is not None:
        rec.ok((not off["inactive"]) and abs(float(off["opacity"]) - 1.0) < 0.01, f"gray still applied off the tab: {off}")
    p.page.click(f'a[href="{TAB}"]')
    p.wait_js("() => !!document.querySelector('#files_wrapper .accordion-heading .fa-folder-tree')"
              ".closest('.accordion-heading-button').classList.contains('uploadmanagertab-inactive')")
    p.close()


def job_icon_hide(rec, browser):
    p = P(browser, settings={"files_icon": "hide"})
    p.start()
    hid = p.eval(ICON_JS)
    rec.ok(hid is not None and hid["display"] == "none", f"hide not applied on the tab: {hid}")
    p.eval("() => $('#tabs a[href=\"#control\"]').tab('show')")
    hid = p.eval(ICON_JS)
    rec.ok(hid is not None and hid["display"] == "none", f"hide not applied off the tab: {hid}")
    p.close()


def job_live_apply(rec, browser):
    p = P(browser)
    p.start()
    open_settings(p)

    # Hide pattern, live, through the settings input.
    set_setting_element(p, "settings-uploadmanagertab-hide-pattern", "te*")
    rec.ok(names_now(p, "!n.includes('test.gcode') && n.includes('bench.gcode')"), "hide pattern not live")
    set_setting_element(p, "settings-uploadmanagertab-hide-pattern", "")
    rec.ok(names_now(p, "n.includes('test.gcode')"), "empty pattern did not show test.gcode live")
    set_setting_element(p, "settings-uploadmanagertab-hide-pattern", "@eaDir")
    rec.ok(names_now(p, "!n.includes('@eaDir')"), "restored pattern did not hide @eaDir live")

    # Columns, live.
    for box, col in [("show-uploaded", "uploaded"), ("show-printed", "printed"), ("show-size", "size")]:
        click_setting(p, f"settings-uploadmanagertab-{box}", False)
        rec.ok(p.wait_js(column_hidden_js(col)), f"{col} not hidden live: {column_state(p, col)[:3]}")
        click_setting(p, f"settings-uploadmanagertab-{box}", True)
        rec.ok(p.wait_js(column_shown_js(col)), f"{col} not shown again live: {column_state(p, col)[:3]}")

    # Columns, live, inside a folder: a data row must still fill the table after the toggle.
    close_settings(p)  # the open settings modal would block the folder double-click
    rec.ok(enter_folder(p, "umtdir"), "folder did not open for the column span check")
    set_live(p, "show_size", False)
    fill = p.eval("""() => {
        const t = document.querySelector('#plugin_uploadmanager_dialog table');
        const row = [...t.querySelectorAll('tbody tr')].find(tr => tr.querySelector('td.title'));
        const cs = [...row.children].filter(c => getComputedStyle(c).display !== 'none');
        return [t.getBoundingClientRect().width, cs.reduce((a, c) => a + c.getBoundingClientRect().width, 0)];
    }""")
    rec.ok(abs(fill[1] - fill[0]) <= 2, f"in a folder, size off: data row cells sum {fill[1]:.0f} of table {fill[0]:.0f}")
    set_live(p, "show_size", True)
    rec.ok(click_back(p), "Back did not return to root after the column span check")

    # Files panel icon, live (still on this tab).
    set_setting_element(p, "settings-uploadmanagertab-files-icon", "hide")
    rec.ok(p.wait_js("() => getComputedStyle(document.querySelector('#files_wrapper .accordion-heading .fa-folder-tree')"
                     ".closest('.accordion-heading-button')).display === 'none'"), "icon hide not live")
    set_setting_element(p, "settings-uploadmanagertab-files-icon", "gray")
    rec.ok(p.wait_js("() => { const b = document.querySelector('#files_wrapper .accordion-heading .fa-folder-tree')"
                     ".closest('.accordion-heading-button'); return getComputedStyle(b).display !== 'none' && b.classList.contains('uploadmanagertab-inactive'); }"),
           "icon gray not live on tab")

    # Fill vertical, live, on to off and back.
    click_setting(p, "settings-uploadmanagertab-fill-vertical", False)
    rec.ok(p.wait_js("() => { const d = document.getElementById('plugin_uploadmanager_dialog');"
                     " return d.style.height === '' && getComputedStyle(d.querySelector('.table-wrapper')).overflowY === 'visible'; }"),
           "fill vertical off not live")
    click_setting(p, "settings-uploadmanagertab-fill-vertical", True)
    rec.ok(p.wait_js("() => document.getElementById('plugin_uploadmanager_dialog').style.height !== ''"),
           "fill vertical on not live")

    # Remember view, live, on to off: key removed at once, no writes afterwards.
    close_settings(p)
    rec.ok(enter_folder(p, "umtdir"), "folder did not open before remember change")
    rec.ok(stored_obj(p).get("path") == "umtdir", "view not stored before remember change")
    open_settings(p)
    click_setting(p, "settings-uploadmanagertab-remember-view", False)
    rec.ok(p.wait_js("() => localStorage.getItem('plugin.uploadmanagertab.view') === null"),
           "remember off did not remove the key live")
    close_settings(p)
    rec.ok(click_back(p), "Back did not return to root with remember off")
    p.page.wait_for_timeout(300)  # negative assertion: a short settle is enough
    rec.ok(stored_view(p) is None, "view written after remember turned off")
    open_settings(p)
    click_setting(p, "settings-uploadmanagertab-remember-view", True)
    rec.ok(p.wait_js("() => localStorage.getItem('plugin.uploadmanagertab.view') !== null"),
           "remember on did not write live")
    close_settings(p)

    # Close reverts unsaved live changes.
    open_settings(p)
    set_setting_element(p, "settings-uploadmanagertab-hide-pattern", "te*")
    click_setting(p, "settings-uploadmanagertab-fill-vertical", False)
    rec.ok(wait_names(p, "!n.includes('test.gcode')"), "pre-close live change not applied")
    p.page.click('[data-test-id="settings-close-button"]')
    reverted = p.wait_js(f"() => {{ const s = {SET_JS}; return s.hide_pattern() === '@eaDir' && s.fill_vertical() === true; }}")
    vals = p.eval(f"() => {{ const s = {SET_JS}; return {{hide: s.hide_pattern(), fv: s.fill_vertical()}}; }}")
    rec.ok(reverted, f"Close did not revert settings: {vals}")
    rec.ok(wait_names(p, "n.includes('test.gcode')"), "Close did not revert the hide pattern live")
    rec.ok(p.eval(METRICS_JS)["inline"] != "", "Close did not revert fill vertical live")
    p.close()


# ---------- checks 10 to 14: they change files or users, so they run after checks 1 to 9 ----------

SIZE_A, SIZE_B = 64, 200
SD_DIR = os.path.join(RIG, "basedir", "virtualSd")
DEST_SELECT = "selectPath" if MULTI else "select"
SKIPPED = {}  # check number -> SKIP text, for a check that does not apply to this rig
DROP_JS = """([sel, name, size, drop]) => {
    const file = new File([new Uint8Array(size)], name, {type: "application/octet-stream"});
    const dt = new DataTransfer();
    dt.items.add(file);
    // A script-made item has no file entry, so Chromium's uploader would read nothing. Give the item
    // the entry a real drop carries (isFile, file()), so the uploader reads the same File.
    Object.defineProperty(dt, "items", {value: [{kind: "file", type: file.type, getAsFile: () => file,
        webkitGetAsEntry: () => ({isFile: true, isDirectory: false, name: name, file: ok => ok(file)})}]});
    const zone = document.querySelector(sel);
    const overlay = document.getElementById("drop_overlay");
    zone.dispatchEvent(new DragEvent("dragenter", {bubbles: true, cancelable: true, dataTransfer: dt}));
    // The overlay is display: none until it is entered, so what a user sees is the class and the style together.
    const shown = overlay.classList.contains("in") && getComputedStyle(overlay).display !== "none";
    if (!drop) return {shown: shown};
    zone.dispatchEvent(new DragEvent("dragover", {bubbles: true, cancelable: true, dataTransfer: dt}));
    zone.dispatchEvent(new DragEvent("drop", {bubbles: true, cancelable: true, dataTransfer: dt}));
    return {shown: shown, hidden: !overlay.classList.contains("in")};
}"""
BUTTON_JS = """(t) => { const b = document.querySelector('#plugin_uploadmanager_dialog [title="' + t + '"]');
    return b ? b.classList.contains('disabled') : null; }"""
# Bootstrap marks a dialog as shown in the same call that opens it, so there is nothing to wait for.
CLICK_OPENS_JS = """(t) => { const open = () => $('.modal').filter((i, m) => ($(m).data('modal') || {}).isShown).length;
    const before = open();
    document.querySelector('#plugin_uploadmanager_dialog [title="' + t + '"]').click();
    return open() > before; }"""
STORAGE_BUTTONS = f"[...document.querySelectorAll('{DIALOG} [data-test-id=\"storage-selector\"] button')]"
STORAGE_KEYS_JS = f"() => [...new Set({STORAGE_BUTTONS}.map(b => ko.dataFor(b).key))]"
CLICK_STORAGE_JS = f"(k) => {{ {STORAGE_BUTTONS}.find(x => ko.dataFor(x).key === k).click(); }}"
BINDING_JS = "() => !!ko.dataFor(document.getElementById('plugin_uploadmanager_dialog'))"
# The rows as the view model holds them: name and origin come from the listing, not from the display text.
ROWS = (f"[...document.querySelectorAll('{DIALOG} tbody tr')].map(tr => ko.dataFor(tr))"
        ".filter(d => d && d.origin !== undefined).map(d => ({name: d.name, origin: d.origin}))")


def wait_api(cond, timeout=30.0, p=None):
    """Polls the server's own answer until cond holds. Gives up only on an answer asked for after the timeout,
    because a busy server can take longer than that to send one from before the change.
    Give p when the page made the change. P._route passes on each request the page makes, and it cannot run while
    this process sleeps, so the page's own copy, move or delete could wait here and never reach the server."""
    deadline = time.time() + timeout
    while True:
        asked = time.time()
        if cond():
            return True
        if asked > deadline:
            return False
        if p:
            p.page.wait_for_timeout(250)
        else:
            time.sleep(0.25)


def local_tree():
    """Every local file and folder by path, recursive, so a folder's children are visible too."""
    out = {}

    def walk(entries, prefix):
        for e in entries:
            path = e.get("path") or prefix + e["name"]
            out[path] = e
            if e.get("children"):
                walk(e["children"], path + "/")

    # An empty answer is asked for again, for the reason P._listing gives. Taken as the truth, it would let the
    # probe upload over a file that is already there.
    for pause in (0.2, 1, None):
        entries = api("GET", "/api/files/local?recursive=true")["files"]
        if entries or pause is None:
            break
        time.sleep(pause)
    walk(entries, "")
    return out


def rows_now(p, cond):
    """Predicate on the view model's rows now; r is the list of {name, origin}."""
    return p.eval(f"() => {{ const r = {ROWS}; return ({cond}); }}")


def wait_rows(p, cond, timeout=8000):
    return p.wait_js(f"() => {{ const r = {ROWS}; return ({cond}); }}", timeout=timeout)


SELECTED_NAME_JS = (f"(n) => [...document.querySelectorAll('{DIALOG} tbody tr.info')].some(tr => "
                    "tr.textContent.indexOf(n) >= 0 || !!tr.querySelector('[title=\"' + n + '\"]'))")


def row_locator(p, name):
    """The row that holds name, by its text or its title, resolved when used (never by index)."""
    rows = p.page.locator(f"{DIALOG} tbody tr")
    return rows.filter(has_text=name).or_(rows.filter(has=p.page.locator(f'[title="{name}"]'))).first


def select_row(p, name, tries=5):
    """Selects the row named name. Returns at once if it is already selected, since a second click clears it."""
    for _ in range(tries):
        if p.eval(SELECTED_NAME_JS, name):
            return True
        row_locator(p, name).click()
        try:
            p.page.wait_for_function(SELECTED_NAME_JS, arg=name, timeout=1500)
            return True
        except Exception:
            continue
    return False


def with_row(p, name, js, arg, tries=5):
    """Runs js(arg) in the same page step that sees the row selected. A listing refresh clears the selection,
    and most buttons are disabled without one, so a reading taken after that would prove nothing.
    None when the row never stayed selected."""
    for _ in range(tries):
        if select_row(p, name):
            got = p.eval(f"([n, a]) => ({SELECTED_NAME_JS})(n) ? {{v: ({js})(a)}} : null", [name, arg])
            if got:
                return got["v"]
    return None


def button_state(p, title, row):
    """True when the button is disabled with row selected."""
    return with_row(p, row, BUTTON_JS, title)


def login(p, user, pw):
    """Logs the browser context in as user. The login page sets a CSRF cookie that the POST must echo."""
    p.ctx.request.get(BASE + "/")
    csrf = next((c["value"] for c in p.ctx.cookies(BASE) if c["name"].startswith("csrf_token")), "")
    headers = {"Content-Type": "application/json", "X-CSRF-Token": csrf, "Cookie": f"csrf_token={csrf}"}
    resp = p.ctx.request.post(BASE + "/api/login", data=json.dumps({"user": user, "pass": pw}), headers=headers)
    if not resp.ok:
        raise RuntimeError(f"login as the probe user failed with HTTP {resp.status}")


def transfer(rec, p, button, src, dest, done):
    """Copy or move one selected row to a folder through the dialog, then wait for the server to agree."""
    dialog = "#plugin_uploadmanager_copymove"
    # One step: select the row, click the button, pick the folder, click Continue. Repeated up to 5 times,
    # because a listing refresh clears the selection, and the dialog reads it again on Continue.
    for _ in range(5):
        if not select_row(p, src, tries=1):
            continue
        p.page.click(f"{DIALOG} [title='{button}']")
        try:
            p.page.wait_for_selector(dialog, state="visible", timeout=2000)
        except Exception:
            continue
        rec.ok(p.eval(f"() => $('{TAB}').is(':visible') && $('{dialog}').is(':visible')"),
               f"{button}: dialog did not open over the docked tab")
        p.page.select_option(f"{dialog} [data-id='{DEST_SELECT}']", value="/" + dest)
        p.page.click(f"{dialog} [data-id='proceed']", trial=True)  # reachable by a real click
        if p.eval(f"(n) => ({SELECTED_NAME_JS})(n) && $(\"{dialog} [data-id='proceed']\").click().length > 0", src):
            break
        p.eval(f"() => $('{dialog}').modal('hide')")
    else:
        rec.ok(False, f"{button}: {src} never stayed selected up to Continue, 5 tries")
        return
    rec.ok(p.wait_js(f"() => !$('{dialog}').is(':visible')"), f"{button}: dialog did not close after Continue")
    rec.ok(wait_api(done, p=p), f"{button}: the server does not show the result")
    rec.ok(p.wait_js("() => document.querySelectorAll('.modal-backdrop').length === 0", timeout=20000),
           f"{button}: a modal backdrop is left after the progress dialog")


def drop_zone(p):
    return "#drop_locally" if p.eval("() => !!document.getElementById('drop_locally')") else "#drop"


def job_drop(rec, browser, name):
    """A dropped file shows at once, with the overlay lit on dragenter and dark after the drop."""
    size = 333
    p = P(browser)
    try:
        p.start()
        state = p.eval(DROP_JS, [drop_zone(p), name, size, True])
        rec.ok(state["shown"], "drop overlay did not show on dragenter")
        rec.ok(state["hidden"], "drop overlay still showing after the drop")
        rec.ok(wait_rows(p, f"r.some(x => x.name === {json.dumps(name)})", 30000),
               f"{name} did not appear in the tab after the drop")
        entry = local_tree().get(name)
        rec.ok(entry is not None and entry.get("size") == size,
               f"API size for {name}: {entry.get('size') if entry else 'not listed'}, dropped {size}")
    finally:
        p.close()


def job_sd_storage(rec, browser, sd):
    """The SD file is listed as a printer row; Copy and Move refuse it; the hide pattern drops it."""
    name = sd["name"]
    nm = json.dumps(name)
    p = P(browser)
    try:
        p.start()
        if not MULTI:
            rec.ok(wait_rows(p, f"r.some(x => x.name === {nm}) && r.some(x => x.name === 'test.gcode')", 20000),
                   "SD file not listed beside the local files at root")
            rec.ok(select_row(p, name), "SD row did not become selected")
            rec.ok(button_state(p, "Copy to...", name) is True, "Copy not disabled with the SD file selected")
            rec.ok(button_state(p, "Move to...", name) is True, "Move not disabled with the SD file selected")
            rec.ok(button_state(p, "Copy to...", "test.gcode") is False, "Copy stayed disabled for a local file")
            printer = None
        else:
            keys = p.eval(STORAGE_KEYS_JS)
            printers = [k for k in keys if k != "local"]
            rec.ok(len(printers) == 1, f"expected one printer storage, found {keys}")
            if len(printers) != 1:
                return
            printer = printers[0]
            p.eval(CLICK_STORAGE_JS, printer)
            rec.ok(wait_rows(p, f"r.some(x => x.name === {nm}) && !r.some(x => x.name === 'test.gcode')", 20000),
                   "printer storage did not show the SD file alone")
            rec.ok(stored_obj(p).get("storage") == printer, f"saved storage: {stored_obj(p).get('storage')!r}")
        set_live(p, "hide_pattern", sd["prefix"] + "*")
        rec.ok(rows_now(p, f"!r.some(x => x.name === {nm})"), "the prefix pattern did not hide the SD file live")
        set_live(p, "hide_pattern", DEFAULTS["hide_pattern"])
        rec.ok(wait_rows(p, f"r.some(x => x.name === {nm})"), "the default pattern did not bring the SD file back")
        if MULTI:
            p.reload()
            rec.ok(wait_rows(p, f"r.some(x => x.name === {nm}) && !r.some(x => x.name === 'test.gcode')", 20000),
                   "reload did not restore the printer storage")
            rec.ok(stored_obj(p).get("storage") == printer, f"reload saved storage: {stored_obj(p).get('storage')!r}")
            p.eval(CLICK_STORAGE_JS, "local")
            rec.ok(wait_rows(p, f"r.some(x => x.name === 'test.gcode') && !r.some(x => x.name === {nm})", 20000),
                   "local storage did not show test.gcode alone")
    finally:
        p.close()


def job_copy_move(rec, browser, a, b, dest):
    """Copy and Move through the page: the dialog docks over the tab and the server agrees on sizes."""
    p = P(browser)
    try:
        p.start()
        rec.ok(wait_names(p, f"n.includes({json.dumps(a)}) && n.includes({json.dumps(b)}) && n.includes({json.dumps(dest)})",
                          timeout=20000), "fixtures not listed in the tab")
        # Check 13 says a readonly user's click opens no dialog. This is the same click by the admin.
        rec.ok(p.eval(CLICK_OPENS_JS, "Create Folder"), "Create Folder opened no dialog for the admin")
        p.eval("() => $('.modal.in').modal('hide')")
        rec.ok(p.wait_js("() => document.querySelectorAll('.modal-backdrop').length === 0"),
               "the Create Folder dialog did not close")
        transfer(rec, p, "Copy to...", a, dest,
                 lambda: local_tree().get(a, {}).get("size") == SIZE_A
                 and local_tree().get(f"{dest}/{a}", {}).get("size") == SIZE_A)
        tree = local_tree()
        rec.ok(tree.get(a, {}).get("size") == SIZE_A, f"copy: source at root is {tree.get(a, {}).get('size')}")
        rec.ok(tree.get(f"{dest}/{a}", {}).get("size") == SIZE_A, "copy: destination missing the file or its size")
        rec.ok(wait_names(p, f"n.includes({json.dumps(a)})", timeout=20000), "copy: row missing at root")
        rec.ok(enter_folder(p, dest), "copy: destination folder did not open")
        rec.ok(wait_names(p, f"n.includes({json.dumps(a)})", timeout=20000), "copy: row missing in the folder")
        rec.ok(click_back(p), "copy: Back did not return to root")
        transfer(rec, p, "Move to...", b, dest,
                 lambda: local_tree().get(b) is None
                 and local_tree().get(f"{dest}/{b}", {}).get("size") == SIZE_B)
        tree = local_tree()
        rec.ok(tree.get(b) is None, "move: source still at root")
        rec.ok(tree.get(f"{dest}/{b}", {}).get("size") == SIZE_B, "move: destination missing the file or its size")
        rec.ok(wait_names(p, f"!n.includes({json.dumps(b)})", timeout=20000), "move: row still at root")
        rec.ok(enter_folder(p, dest), "move: destination folder did not open")
        rec.ok(wait_names(p, f"n.includes({json.dumps(b)})", timeout=20000), "move: row missing in the folder")
    finally:
        p.close()


# Counts the progress boxes that open, because one that closes by itself can be gone before anyone looks.
WATCH_BOX_JS = """() => { window.umtBoxes = 0; new MutationObserver((ms) => ms.forEach((m) => m.addedNodes.forEach((n) => {
    if (n.querySelector && n.matches('.modal') && n.querySelector('.pre-output')) window.umtBoxes += 1; })))
    .observe(document.body, {childList: true, subtree: true}); }"""
BOX = "$('.modal:visible').filter((i, m) => $(m).find('.pre-output').length > 0)"
PICKED_JS = f"(ns) => {VM_JS}.selectedFiles().map(f => f.name).sort().join() === ns.slice().sort().join()"


# Selects the named rows. The clicks on rows are checks 11 and 12's job.
PICK_JS = (f"(ns) => {{ const v = {VM_JS}; v.selectedFiles(v.listHelper.items().filter(f => ns.includes(f.name)));"
           f" return ({PICKED_JS})(ns); }}")


def bulk(p, button, names, dest=None):
    """Picks the rows, clicks the button and goes on in the dialog it opens. Repeated up to 5 times, because a
    listing refresh clears the selection and OctoPrint reads it again at the last click. Returns whether it ran."""
    dialog = "#plugin_uploadmanager_copymove" if dest else ".modal:visible:has(.modal-footer .btn-danger)"
    proceed = f"{dialog} [data-id='proceed']" if dest else f"{dialog} .btn-danger"
    if not p.wait_js(f"(ns) => ns.every(n => {VM_JS}.listHelper.items().some(f => f.name === n))", names, 20000):
        return False
    for _ in range(5):
        if not p.eval(PICK_JS, names):
            continue
        p.page.click(f"{DIALOG} [title='{button}']")
        try:
            p.page.wait_for_selector(proceed, state="visible", timeout=2000)
        except Exception:
            continue
        if dest:
            p.page.select_option(f"{dialog} [data-id='{DEST_SELECT}']", value="/" + dest)
        if p.eval(f"([ns, b]) => ({PICKED_JS})(ns) && $(b).click().length > 0", [names, proceed]):
            return True
        p.eval("() => $('.modal.in').modal('hide')")
        p.wait_js("() => document.querySelectorAll('.modal-backdrop').length === 0")
    return False


def job_progress_box(rec, browser, names, dest, user, pw):
    """The box closes by itself when every file worked, and stays open and names the file when one failed."""
    copied, moved, failing, single = names[0:2], names[2:4], names[4:6], names[6:7]
    gone = "() => document.querySelectorAll('.modal-backdrop').length === 0"
    p = P(browser)
    try:
        login(p, user, pw)  # Remove needs a member of the users group
        p.start()
        p.eval(WATCH_BOX_JS)

        def closes(label, ran, done, boxes):
            rec.ok(ran, f"{label}: the files never stayed selected, 5 tries")
            rec.ok(wait_api(done, p=p), f"{label}: the server does not show the result")
            rec.ok(p.wait_js(f"(n) => window.umtBoxes === n", boxes), f"{label}: expected {boxes} progress boxes so far, "
                   f"saw {p.eval('() => window.umtBoxes')}")
            rec.ok(p.wait_js(gone), f"{label}: the progress box did not close by itself")
            p.eval(f"() => {BOX}.modal('hide')")  # so a failure here does not block the next step

        def stays(label, ran, boxes, text):
            rec.ok(ran, f"{label}: the files never stayed selected, 5 tries")
            rec.ok(p.wait_js(f"(n) => window.umtBoxes === n && {BOX}.find('.modal-footer button:enabled').length === 1",
                             boxes, 20000), f"{label}: no finished progress box")
            p.page.wait_for_timeout(500)  # the box must still be there after it could have closed
            rec.ok(text in p.eval(f"() => {BOX}.find('.pre-output').text()"), f"{label}: the box is gone or lacks {text!r}")
            p.eval(f"() => {BOX}.find('.modal-footer button').click()")
            rec.ok(p.wait_js(gone), f"{label}: Close did not close the box")

        there = lambda ns, folder="": set(folder + n for n in ns) <= set(local_tree())
        closes("copy two files", bulk(p, "Copy to...", copied, dest), lambda: there(copied, dest + "/"), 1)
        closes("move two files", bulk(p, "Move to...", moved, dest),
               lambda: there(moved, dest + "/") and not set(moved) & set(local_tree()), 2)
        closes("delete two files", bulk(p, "Remove...", copied), lambda: not set(copied) & set(local_tree()), 3)

        def refuse(route):
            if route.request.method == "DELETE":
                return route.fulfill(status=409, content_type="application/json", body='{"error": "umt refused"}')
            return route.fallback()
        p.page.route(f"**/api/files/local/{failing[0]}", refuse)
        stays("delete with one failure", bulk(p, "Remove...", failing), 4, f"Deletion of local:{failing[0]} failed")
        rec.ok(there(failing[:1]) and not there(failing[1:]), "delete with one failure: the wrong files are left")
        p.page.unroute(f"**/api/files/local/{failing[0]}")

        # 1.11 opens no box for one file, 2.0 opens one and closes it itself
        closes("delete one file", bulk(p, "Remove...", single), lambda: not there(single), 5 if MULTI else 4)
        if MULTI:
            # one page step, because a listing refresh clears the selection
            ran = p.wait_js(f"(ns) => ({PICK_JS})(ns) && ({VM_JS}.refreshThumbnails(), true)", names[7:9])
            stays("refresh thumbnails", ran, 6, names[7])
    finally:
        p.close()


def job_limited_readonly(rec, browser, user, pw):
    """A readonly user lists the files, and no control that writes works."""
    p = P(browser)
    try:
        login(p, user, pw)
        p.start()
        rec.ok(p.eval(f"() => {VM_JS}.loginState.username()") == user, "page is not logged in as the limited user")
        rec.ok(wait_names(p, "n.includes('test.gcode')", timeout=20000), "readonly user does not list test.gcode")
        rec.ok(select_row(p, "test.gcode"), "test.gcode row did not become selected")
        # Rename and Remove are guarded in code too, so the class is the whole assertion for them.
        for title in ["Rename...", "Remove..."]:
            rec.ok(button_state(p, title, "test.gcode") is True, f"{title} not disabled for the readonly user")
        # Create Folder is bound to isUser(), which any logged-in user passes, so it is not asserted disabled.
        # Its handler checks the upload permission, so a click must open no dialog.
        rec.ok(not p.eval(CLICK_OPENS_JS, "Create Folder"), "Create Folder opened a dialog for the readonly user")
        # Copy and Move: the class on both versions. On 2.0 a click must open no dialog too; on 1.11 the
        # handler has no permission check, so a click there does open the dialog and is not asserted.
        for title in ["Copy to...", "Move to..."]:
            rec.ok(button_state(p, title, "test.gcode") is True, f"{title} not disabled for the readonly user")
            if MULTI:
                rec.ok(with_row(p, "test.gcode", CLICK_OPENS_JS, title) is False, f"{title} opened a dialog for the readonly user")
        rec.ok(button_state(p, "Download", "test.gcode") is False, "Download disabled for the readonly user")
        rec.ok(not p.eval(DROP_JS, [drop_zone(p), "umt_never.gcode", 1, False])["shown"],
               "drop overlay shown to the readonly user when a file is dragged in")
    finally:
        p.close()


def job_limited_nofiles(rec, browser, user, pw):
    """A user without file permissions gets a docked, empty dialog and no plugin error."""
    p = P(browser)
    try:
        login(p, user, pw)
        p.page.goto(BASE + "/", wait_until="domcontentloaded")
        p.open_tab(rows=False)
        p.wait_js(BINDING_JS)
        p.page.wait_for_load_state("networkidle", timeout=30000)
        rec.ok(p.eval(f"() => {VM_JS}.loginState.username()") == user, "page is not logged in as the limited user")
        rec.ok(p.eval("() => { const d = $('#plugin_uploadmanager_dialog');"
                      " return d.hasClass('uploadmanagertab-docked') && d.closest('#tab_plugin_uploadmanagertab').length === 1"
                      " && d.is(':visible'); }"), "dialog is not docked and visible in the tab")
        rec.ok(p.eval(f"() => document.querySelectorAll('{DIALOG} tbody td.title').length === 0"),
               "file rows shown without file permissions")
        rec.ok(not p.errs, f"plugin errors: {p.errs[:2]}")
    finally:
        p.close()


def sd_listed(prefix):
    """The SD entries whose listed name starts with prefix. The prefix is random, so no other file has it."""
    return [f for f in api("GET", "/api/files")["files"]
            if f["name"].startswith(prefix) and f.get("origin") != "local"]


def unlist_sd(prefix, disk):
    """Removes the disk file this run wrote, posts a refresh, and waits until no listing has the prefix.
    Never a DELETE for an SD file: the virtual printer's short names are by scan order, not by this run."""
    if os.path.exists(disk):
        os.remove(disk)
    api("POST", "/api/printer/sd", {"command": "refresh"})
    if not wait_api(lambda: not sd_listed(prefix), 30):
        raise RuntimeError(f"the SD listing still has {prefix} after the refresh")


def sd_ready():
    try:
        return api("GET", "/api/printer/sd").get("ready") and os.path.isdir(SD_DIR)
    except urllib.error.HTTPError as exc:
        if exc.code != 404:  # OctoPrint's answer when SD support is off
            raise
        return False


def build_sd_fixture():
    """Writes one gcode file with a random umt prefix to the rig's virtual SD and refreshes.
    None, with a SKIP, when no SD card is ready."""
    if not sd_ready():
        SKIPPED[11] = "11 SD storage: no SD card is ready on this rig"
        return None
    prefix = f"umt{uuid.uuid4().hex[:3]}"
    disk = os.path.join(SD_DIR, f"{prefix}_sdcard.gcode")
    with open(disk, "xb") as fh:
        undo.append((f"sd file {disk}", partial(unlist_sd, prefix, disk)))
        fh.write(b"G28\n")
    api("POST", "/api/printer/sd", {"command": "refresh"})
    if not wait_api(lambda: bool(sd_listed(prefix)), 30):
        raise RuntimeError(f"the SD file written by the probe never listed under {prefix}")
    entry = sd_listed(prefix)[0]
    return {"name": entry["name"], "origin": entry["origin"], "prefix": prefix}


def build_copymove_fixture():
    """Two root files of different sizes and an empty folder. The copies in the folder are removed too."""
    r = uuid.uuid4().hex[:8]
    a, b, dest = f"umtcopy_a_{r}.gcode", f"umtcopy_b_{r}.gcode", f"umtdest{r}"
    upload("", a, SIZE_A)
    upload("", b, SIZE_B)
    mkdir(dest)
    with created_lock:
        created_files.extend([f"{dest}/{a}", f"{dest}/{b}"])
    return {"a": a, "b": b, "dest": dest}


def build_box_fixture():
    """Nine small root files, an empty folder and a user in the users group, for check 14."""
    r = uuid.uuid4().hex[:8]
    files, dest = [f"umtbox_{i}_{r}.gcode" for i in range(1, 10)], f"umtboxdir{r}"
    for name in files:
        upload("", name)
    mkdir(dest)
    with created_lock:
        created_files.extend(f"{dest}/{name}" for name in files[:4])
    user, pw = f"umtbox{r}", secrets.token_urlsafe(16)
    undo.append((f"user {user}", partial(delete, f"/api/access/users/{user}")))
    api("POST", "/api/access/users", {"name": user, "password": pw, "active": True, "groups": ["users"]})
    return {"names": files, "dest": dest, "user": user, "pw": pw}


def build_user_fixture():
    """A group with only STATUS and SETTINGS_READ, a readonly user and a user in that group."""
    r = uuid.uuid4().hex[:8]
    group = f"umtnofiles{r}"
    undo.append((f"group {group}", partial(delete, f"/api/access/groups/{group}")))
    api("POST", "/api/access/groups", {"key": group, "name": group, "description": "umt probe",
                                       "permissions": ["STATUS", "SETTINGS_READ"], "subgroups": [],
                                       "default": False})
    fx = {}
    for key, name, member_of in (("ro", f"umtro{r}", "readonly"), ("nf", f"umtnf{r}", group)):
        fx[key] = (name, secrets.token_urlsafe(16))
        undo.append((f"user {name}", partial(delete, f"/api/access/users/{name}")))
        api("POST", "/api/access/users", {"name": name, "password": fx[key][1], "active": True,
                                          "groups": [member_of]})
    return fx


def build_server_jobs(drop, sd, cm, users, box):
    jobs = []
    if drop is not None:
        jobs.append((10, "10 drag and drop", partial(job_drop, name=drop)))
    if sd is not None:
        jobs.append((11, "11 SD storage", partial(job_sd_storage, sd=sd)))
    if cm is not None:
        jobs.append((12, "12 copy and move", partial(job_copy_move, a=cm["a"], b=cm["b"], dest=cm["dest"])))
    if users is not None:
        jobs.append((13, "13 limited users", partial(job_limited_readonly, user=users["ro"][0], pw=users["ro"][1])))
        jobs.append((13, "13 limited users", partial(job_limited_nofiles, user=users["nf"][0], pw=users["nf"][1])))
    if box is not None:
        jobs.append((14, "14 progress box", partial(job_progress_box, **box)))
    return jobs


def run_server_checks(wanted):
    """Builds only the fixtures a wanted check needs and runs the jobs. clean_up removes them."""
    def want(num):
        return wanted is None or num in wanted

    drop = f"umt_drop_{uuid.uuid4().hex[:8]}.gcode" if want(10) else None
    if drop:
        created_files.append(drop)
    sd = build_sd_fixture() if want(11) else None
    cm = build_copymove_fixture() if want(12) else None
    users = build_user_fixture() if want(13) else None
    box = build_box_fixture() if want(14) else None
    jobs = build_server_jobs(drop, sd, cm, users, box)
    if not jobs:
        return []
    # One worker: a refresh from one job re-renders rows and clears the selection of another.
    with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as ex:
        return list(ex.map(run_job, jobs))


# ---------- driver ----------

_WORKER = __import__("threading").local()
_BROWSERS = []


def worker_browser():
    """One Playwright and browser per worker thread, reused by every job that thread runs."""
    if not hasattr(_WORKER, "browser"):
        pw = sync_playwright().start()
        _WORKER.pw = pw
        _WORKER.browser = pw.chromium.launch(headless=True, args=BROWSER_ARGS)
        _BROWSERS.append(_WORKER.pw)
    return _WORKER.browser


def run_job(job):
    """Runs in a worker process: jobs share no server state, so processes give real parallelism."""
    num, name, fn = job
    rec = Rec(num, name)
    t0 = time.time()
    del PROC_ERRORS[:], PROC_EMPTY[:]
    try:
        fn(rec, worker_browser())
    except Exception as exc:
        rec.fails.append(f"exception {type(exc).__name__}: {' '.join(str(exc).split())[:300]}")
    rec.elapsed = time.time() - t0
    rec.errors = list(PROC_ERRORS)
    rec.empty = len(PROC_EMPTY)
    return rec


def build_jobs():
    combos = list(itertools.product([True, False], repeat=3))
    gone = f"umtgone{RUN}"
    created_dirs.append(gone)
    return [
        (1, "1 panel", job_panel),
        (2, "2 fill horizontal", job_fill_horizontal),
        (3, "3 fill vertical", job_fill_vertical),
        (4, "4 hide pattern", job_hide_pattern),
        (5, "5 remember view", job_restore_hold),
        (5, "5 remember view", job_restore_dispose),
        (5, "5 remember view", job_restore_gone),
        (5, "5 remember view", job_restore_sdcard),
        (5, "5 remember view", partial(job_restore_empty_list, then="a full list")),
        (5, "5 remember view", partial(job_restore_empty_list, then="still empty")),
        (5, "5 remember view", partial(job_restore_empty_list, then="the saved storage came empty")),
        (5, "5 remember view", partial(job_restore_empty_list, then="the user moved")),
        (5, "5 remember view", partial(job_restore_empty_list, then="the setting went off")),
        (5, "5 remember view", partial(job_unavailable_storage, path="umtdir")),
        (5, "5 remember view", partial(job_unavailable_storage, path="")),
        (5, "5 remember view", job_restore_basic),
        (5, "5 remember view", job_startup_race),
        (5, "5 remember view", partial(job_deleted_and_corrupt, gone=gone)),
        (5, "5 remember view", job_corrupt_key),
        (5, "5 remember view", job_remember_off_at_load),
        (5, "5 remember view", job_remember_off_reload),
        (5, "5 remember view", job_storage_change),
        (6, "6 columns", partial(job_columns_at_load, col="uploaded", key="show_uploaded")),
        (6, "6 columns", partial(job_columns_at_load, col="printed", key="show_printed")),
        (6, "6 columns", partial(job_columns_at_load, col="size", key="show_size")),
        (6, "6 columns", partial(job_layout_combos, combos=combos[0:2])),
        (6, "6 columns", partial(job_layout_combos, combos=combos[2:4])),
        (6, "6 columns", partial(job_layout_combos, combos=combos[4:6])),
        (6, "6 columns", partial(job_layout_combos, combos=combos[6:8])),
        (7, "7 files icon", job_icon_gray),
        (7, "7 files icon", job_icon_hide),
        (9, "9 live apply", job_live_apply),
    ]


CHECK_ORDER = [1, 2, 3, 4, 5, 6, 7, 9, 10, 11, 12, 13, 14, 8]
CHECK_NAMES = {1: "1 panel", 2: "2 fill horizontal", 3: "3 fill vertical", 4: "4 hide pattern",
               5: "5 remember view", 6: "6 columns", 7: "7 files icon", 8: "8 no errors", 9: "9 live apply",
               10: "10 drag and drop", 11: "11 SD storage", 12: "12 copy and move", 13: "13 limited users",
               14: "14 progress box"}


def main():
    T0 = time.time()
    only = os.environ.get("UMT_ONLY", "").strip()
    wanted = {int(x) for x in only.split(",") if x.strip()} if only else None
    results = []
    failures = 0
    try:
        saved = api("GET", "/api/settings")["plugins"]["uploadmanagertab"]
        undo.append(("plugin settings", partial(set_settings, {k: saved[k] for k in DEFAULTS})))
        set_settings(DEFAULTS)
        if not build_fixtures():
            print("FAIL setup-fixtures server does not list the fixtures", flush=True)
            failures += 1
            return failures
        jobs = [j for j in build_jobs() if wanted is None or j[0] in wanted]
        with ProcessPoolExecutor(max_workers=WORKERS, mp_context=get_context("spawn")) as ex:
            results = list(ex.map(run_job, jobs))
        try:
            results += run_server_checks(wanted)
        except Exception as exc:
            print(f"FAIL checks 10 to 14 did not run: {type(exc).__name__}: {str(exc)[:300]}", flush=True)
            failures += 1
        ALL_ERRORS.extend(err for rec in results for err in rec.errors)
        empty = sum(rec.empty for rec in results)
        if empty:
            print(f"NOTE OctoPrint sent an empty file list {empty} time(s), asked again", flush=True)
        by_num = {}
        for rec in results:
            by_num.setdefault(rec.num, []).append(rec)
        for num in CHECK_ORDER:
            if num == 8:
                if wanted is not None and 8 not in wanted:
                    continue
                rec8 = Rec(8, CHECK_NAMES[8])
                rec8.ok(not ALL_ERRORS, f"{len(ALL_ERRORS)} error(s): {ALL_ERRORS[:3]}")
                by_num[8] = [rec8]
            if num in SKIPPED:
                print(skip_line(SKIPPED[num]), flush=True)
                continue
            if num not in by_num:
                continue
            recs = by_num[num]
            for rec in recs:
                for what in rec.skips:
                    print(skip_line(what), flush=True)
            fails = [m for rec in recs for m in rec.fails]
            if fails:
                print(f"FAIL {CHECK_NAMES[num]} " + "; ".join(fails)[:1500], flush=True)
                failures += 1
            else:
                print(f"PASS {CHECK_NAMES[num]}", flush=True)
            print(f"TIME {CHECK_NAMES[num]} slowest job {max(r.elapsed for r in recs):.1f}s", flush=True)
            for idx, rec in enumerate(recs):
                print(f"TIME   job {idx + 1} {rec.elapsed:.1f}s", flush=True)
    finally:
        for sig in STOP_SIGNALS:
            signal.signal(sig, signal.SIG_IGN)  # a second stop must not cut the clean up short
        clean_up()
        for err in CLEANUP_FAILS:
            print(f"FAIL cleanup {err}", flush=True)
        for pw in _BROWSERS:
            try:
                pw.stop()
            except Exception:
                pass
        print(f"TIME total {time.time() - T0:.1f}s", flush=True)
    return failures + len(CLEANUP_FAILS)


# a closed terminal sends SIGHUP, which Windows does not have
STOP_SIGNALS = [getattr(signal, name) for name in ("SIGINT", "SIGTERM", "SIGHUP") if hasattr(signal, name)]


def on_stop(_signum, _frame):
    """Ends the workers first, because leaving their pool waits for them, then unwinds main to its clean up."""
    for sig in STOP_SIGNALS:
        signal.signal(sig, signal.SIG_IGN)
    for child in active_children():
        child.terminate()
    raise KeyboardInterrupt


if __name__ == "__main__":
    for stop_signal in STOP_SIGNALS:
        signal.signal(stop_signal, on_stop)
    try:
        failed = main()
    except KeyboardInterrupt:
        print("FAIL harness stopped by a signal", flush=True)
        failed = 1
    except Exception as exc:
        print(f"FAIL harness {type(exc).__name__}: {str(exc)[:300]}", flush=True)
        failed = 1
    sys.exit(1 if failed else 0)
