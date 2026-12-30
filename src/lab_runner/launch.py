import json
import re
import time
from urllib.parse import urlsplit
from uuid import uuid4


from .runtime import DEFAULT_BUILD_TIMEOUT_SECONDS
from .edge import EdgeCommandTimeout


STUDIO = {"labondemand.com", "www.labondemand.com"}
CLIENT_HOSTS = STUDIO | {"labclient.labondemand.com"}
SIGN_IN = STUDIO | {"login.labondemand.com", "login.skillable.com", "identity.skillable.com",
                    "learnondemandsystemsb2c.b2clogin.com"}
MICROSOFT = "login.microsoftonline.com"
DENIED = re.compile(r"^(?:access denied|forbidden|unauthorized|访问被拒绝)(?:\s|[:：.!。]|$)", re.I)


class LaunchBlocked(RuntimeError):
    pass


def host(url):
    parsed = urlsplit(url or "")
    return parsed.netloc.lower() if parsed.scheme == "https" else ""


def profile_id(url):
    if host(url) in STUDIO:
        match = re.fullmatch(r"/LabProfile/(\d+)/?", urlsplit(url).path, re.I)
        if match:
            return match[1]
    return None


def is_client(url):
    return host(url) in CLIENT_HOSTS and bool(re.match(r"^/LabClient/[^/]+", urlsplit(url).path, re.I))


def is_setup(url):
    return host(url) in CLIENT_HOSTS and bool(re.fullmatch(r"/setup/[^/]+/?", urlsplit(url).path, re.I))


PAGE_STATE = r"""(() => {
    const visible = el => {
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility === 'visible';
    };
    const candidates = [...document.querySelectorAll('button, a, input[type=button], input[type=submit], [role=button], [role=option], [role=listitem], #tilesHolder .tile')].flatMap(el => {
        if (!visible(el) || el.matches(':disabled,[aria-disabled=true]')) return [];
        const r = el.getBoundingClientRect();
        const x = Math.round(r.left + r.width / 2), y = Math.round(r.top + r.height / 2);
        const hit = el.contains(document.elementFromPoint(x, y));
        const label = (el.innerText || el.value || el.getAttribute('aria-label') || '').trim();
        const account = location.origin === 'https://login.microsoftonline.com' &&
            label.split(/\r?\n/).map(s => s.trim().toLowerCase()).find(s => /^[^\s@]+@microsoft\.com$/.test(s));
        return [{el, label: label.replace(/\s+/g, ' '), account: account || null, x, y, hit}];
    });
    const accountRows = candidates.filter(row => row.account);
    const controls = candidates.filter(row => row.account
        ? !accountRows.some(child => child !== row && child.account === row.account && row.el.contains(child.el))
        : row.hit)
        .map(({label, account, x, y, hit}) => ({label, account, x, y, hit}))
        .sort((a, b) => a.y - b.y || a.x - b.x);
    return {url: location.href, title: document.title, first: (document.body?.innerText || '').trim().split('\n', 1)[0],
        controls, challenge: [...document.querySelectorAll('input[type=password],input[type=email],input[autocomplete=one-time-code]')].some(visible),
        ready: document.readyState === 'complete' && Boolean(document.body?.innerText.trim() || document.querySelector('iframe,canvas'))};
})()"""


def state_for(edge, tab, predicate):
    if not predicate(tab["url"]):
        return None
    if edge.tab_id != tab["id"]:
        edge.attach(tab["id"])
    state = edge.evaluate(PAGE_STATE)
    return state if state and predicate(state["url"]) else None


def unique(controls, pattern):
    matches = [c for c in controls if re.fullmatch(pattern, c["label"], re.I)]
    if len(matches) > 1:
        raise LaunchBlocked("找到多个匹配的登录或启动控件，未点击")
    return matches[0] if matches else None


def click(edge, control):
    for kind in ("mousePressed", "mouseReleased"):
        edge.command("Input.dispatchMouseEvent", type=kind, button="left", clickCount=1,
                     x=control["x"], y=control["y"])


def eligible_accounts(controls, attempted):
    choices = {}
    for control in controls:
        account = control.get("account")
        if account and account.endswith("@microsoft.com") and account not in attempted:
            choices.setdefault(account, control)
    return list(choices.values())


def launch(edge, url, log, record, timeout=90, *, build_timeout=DEFAULT_BUILD_TIMEOUT_SECONDS):
    expected = profile_id(url)
    source = edge.tab_id

    def navigate():
        try:
            edge.command("Page.navigate", url=url)
        except EdgeCommandTimeout:
            record({"step": 0, "event": "navigation_ack_timeout"})
            log("未及时收到导航回执，将在启动时限内继续观察页面，不重复导航")

    navigate()
    deadline = time.monotonic() + timeout
    attempted = set()
    selected = provider_clicked = False
    pending_account = None
    last_picker_wait = None
    picker_counts = {}
    last = None

    def picker_wait(reason):
        nonlocal last_picker_wait
        picker_counts[reason] = picker_counts.get(reason, 0) + 1
        if reason != last_picker_wait:
            record({"step": 0, "event": reason})
            last_picker_wait = reason

    def observe(page_type, launch_found, tabs=(), *, client=None):
        nonlocal last
        hosts = set()
        browser_error_page = False
        for tab in tabs:
            try:
                parsed = urlsplit(tab["url"])
                browser_error_page |= parsed.scheme in {"chrome-error", "edge-error"}
                if parsed.scheme in {"http", "https"} and parsed.hostname:
                    hosts.add(parsed.hostname.lower())
            except ValueError:
                continue
        state = {"page_type": page_type, "launch_found": launch_found,
                 "hostnames": sorted(hosts), "browser_error_page": browser_error_page}
        if client is not None:
            state["client"] = client
        if state != last:
            record({"step": 0, "event": "startup_observation", **state})
            last = state

    while time.monotonic() < deadline:
        tabs = edge.tabs()
        auth = [t for t in tabs if host(t["url"]) == MICROSOFT]
        studio = [t for t in tabs if host(t["url"]) in SIGN_IN]
        profiles = [t for t in studio if profile_id(t["url"]) == expected]
        ready = []
        for tab in profiles:
            state = state_for(edge, tab, lambda u: profile_id(u) == expected)
            if not state or any(DENIED.match(state[key].strip()) for key in ("title", "first")):
                continue
            buttons = [c for c in state["controls"] if re.fullmatch(r"Launch(?: Lab)?", c["label"], re.I)]
            ready.extend((tab, button) for button in buttons)
        if ready:
            observe("lab_profile", True, tabs)
            if len(ready) != 1:
                raise LaunchBlocked("发现多个可点击的 Launch，未点击")
            if attempted and not selected:
                raise LaunchBlocked("未确认账号切换，未点击 Launch")
            tab, button = ready[0]
            if edge.tab_id != tab["id"]:
                edge.attach(tab["id"])
            edge.command("Page.bringToFront")
            fresh = state_for(edge, tab, lambda u: profile_id(u) == expected)
            if (not fresh or any(DENIED.match(fresh[key].strip()) for key in ("title", "first"))
                    or unique(fresh["controls"], r"Launch(?: Lab)?") != button):
                raise LaunchBlocked("实验主页或 Launch 按钮已变化，未点击")
            log("已确认实验主页，点击一次 Launch")
            record({"step": 0, "event": "launch_attempt"})
            click(edge, button)
            record({"step": 0, "event": "launch_clicked"})
            client_url = wait_client(edge, tab["id"], {t["id"] for t in tabs}, build_timeout=build_timeout,
                                     observe=observe, record=record, log=log)
            record({"step": 0, "event": "lab_client_ready"})
            return client_url
        observe("microsoft_sign_in" if auth else "lab_profile" if profiles else
                "skillable_sign_in" if studio else "other_page" if tabs else "no_page", False, tabs)
        if len(auth) > 1 or (not auth and len(studio) > 1):
            raise LaunchBlocked("有多个登录页面，不能确定启动目标")
        if auth:
            state = state_for(edge, auth[0], lambda u: host(u) == MICROSOFT)
            if state and state["challenge"]:
                raise LaunchBlocked("微软要求输入凭据或交互验证，已停止")
            if not selected:
                choices = eligible_accounts(state["controls"], attempted) if state else []
                if pending_account is None and choices:
                    pending_account = choices[0]["account"]
                choice = next((c for c in choices if c["account"] == pending_account), None)
                if not state:
                    picker_wait("entra_picker_unavailable")
                elif choice is None:
                    picker_wait("entra_picker_waiting_for_account")
                else:
                    time.sleep(0.25)
                    if time.monotonic() >= deadline:
                        break
                    fresh = state_for(edge, auth[0], lambda u: host(u) == MICROSOFT)
                    if fresh and fresh["challenge"]:
                        raise LaunchBlocked("微软要求输入凭据或交互验证，已停止")
                    if not fresh:
                        picker_wait("entra_picker_unavailable")
                    else:
                        matches = [c for c in fresh["controls"] if c.get("account") == pending_account]
                        if not matches:
                            picker_wait("entra_picker_waiting_for_account")
                        elif len(matches) > 1:
                            picker_wait("entra_picker_duplicate_account")
                        elif not matches[0]["hit"]:
                            picker_wait("entra_picker_obstructed")
                        elif time.monotonic() < deadline:
                            click(edge, matches[0])
                            attempted.add(pending_account)
                            pending_account = None
                            last_picker_wait = None
                            selected = True
                            record({"step": 0, "event": "entra_account_selected", "index": len(attempted)})
        elif studio:
            state = state_for(edge, studio[0], lambda u: host(u) in SIGN_IN)
            if state:
                if any(DENIED.match(state[key].strip()) for key in ("title", "first")):
                    if not selected:
                        raise LaunchBlocked("Skillable 拒绝访问，未确认新的微软账号")
                    selected = provider_clicked = False
                    record({"step": 0, "event": "entra_account_denied", "index": len(attempted)})
                    if edge.tab_id != source:
                        edge.attach(source)
                    navigate()
                    continue
                if not provider_clicked and not selected:
                    button = unique(state["controls"], r"(?:(?:Sign in|Continue) with )?(?:Microsoft )?Entra ID")
                    if button:
                        click(edge, button)
                        provider_clicked = True
                        record({"step": 0, "event": "entra_login_clicked"})
        time.sleep(0.25)
    if last is None:
        observe("no_page", False)
    if last_picker_wait is not None:
        record({"step": 0, "event": "entra_picker_timeout", "last_reason": last_picker_wait,
                "reason_counts": picker_counts})
        raise LaunchBlocked("等待微软账号选择超时；请查看日志中的最后等待原因及次数")
    raise LaunchBlocked("等待实验主页的 Launch 超时；请查看报告中的 startup 页面诊断")


def wait_client(edge, source, before, timeout=120, *, ready_timeout=300,
                build_timeout=DEFAULT_BUILD_TIMEOUT_SECONDS, observe=None, record=None, log=None):
    deadline = time.monotonic() + timeout
    phase = "discovery"
    switched = False
    while time.monotonic() < deadline:
        pages = edge.tabs()
        if not switched:
            new_pages = [tab for tab in pages if tab["id"] not in before and tab["id"] != source]
            if len(new_pages) == 1:
                new_tab_id = new_pages[0]["id"]
                if edge.tab_id != new_tab_id:
                    edge.attach(new_tab_id)
                edge.command("Page.bringToFront")
                switched = True
                if record is not None:
                    record({"step": 0, "event": "launch_tab_foregrounded"})
        tabs = []
        setup_count = 0
        diagnostics = []
        for tab in pages:
            hostname = host(tab["url"])
            if hostname not in CLIENT_HOSTS:
                continue
            origin = "source" if tab["id"] == source else "existing" if tab["id"] in before else "new"
            matches = is_client(tab["url"])
            setup = is_setup(tab["url"])
            diagnostics.append((hostname, origin, matches, setup))
            if origin != "existing":
                if matches:
                    tabs.append(tab)
                elif setup:
                    setup_count += 1

        state = None
        if len(tabs) > 1 or (not tabs and setup_count > 1):
            status = "ambiguous"
        elif tabs:
            if phase != "readiness":
                phase = "readiness"
                deadline = time.monotonic() + ready_timeout
            state = state_for(edge, tabs[0], is_client)
            if not state:
                status = "unconfirmed"
            elif any(DENIED.match(state[key].strip()) for key in ("title", "first")):
                status = "denied"
            else:
                status = "ready" if state["ready"] else "loading"
        elif setup_count:
            status = "building"
            if phase == "discovery":
                phase = "build"
                deadline = time.monotonic() + build_timeout
                if log is not None:
                    log(f"已识别实验构建页，最多等待 {build_timeout:g} 秒进入客户端，不会再次点击 Launch")
        else:
            status = "build_page_missing" if phase == "build" else "no_candidate"

        if observe is not None:
            observe("lab_client" if tabs else "waiting_for_lab_client", True, pages, client={
                "state": status,
                "timeout_seconds": {"discovery": timeout, "build": build_timeout, "readiness": ready_timeout}[phase],
                "tabs": [{"host": hostname, "origin": origin, "matches_client_path": matches,
                          "matches_setup_path": setup}
                         for hostname, origin, matches, setup in sorted(diagnostics)],
            })
        if status == "ambiguous":
            raise LaunchBlocked("Launch 后出现多个实验页面，未继续操作")
        if status == "denied":
            raise LaunchBlocked("实验客户端拒绝访问，未再次点击 Launch")
        if status == "ready":
            return state["url"]
        time.sleep(1 if phase == "build" else 0.25)
    if phase == "readiness":
        raise LaunchBlocked(f"已识别实验客户端页面，但在 {ready_timeout:g} 秒内未确认就绪，未再次点击 Launch")
    if phase == "build":
        raise LaunchBlocked(f"已识别实验构建页，但在 {build_timeout:g} 秒内未进入实验客户端，未再次点击 Launch")
    raise LaunchBlocked(f"Launch 后 {timeout:g} 秒内未识别到本次实验客户端页面，未再次点击 Launch")


def recover_client_window(edge, driver, client_url, client_tab_id):
    def same_client(url):
        return url == client_url and is_client(url)

    tabs = [tab for tab in edge.tabs() if tab["id"] == client_tab_id and same_client(tab["url"])]
    if len(tabs) != 1:
        raise LaunchBlocked("失焦后无法唯一确认本次实验标签页，未继续操作")
    state = state_for(edge, tabs[0], same_client)
    if not state or not state["ready"] or any(DENIED.match(state[key].strip()) for key in ("title", "first")):
        raise LaunchBlocked("失焦后无法确认本次实验页面可用，未继续操作")
    return client_window(edge, driver)


def client_window(edge, driver):
    marker = f"LabRunner-{uuid4().hex}"
    title = edge.evaluate("document.title")
    try:
        edge.evaluate(f"document.title = {json.dumps(marker)}")
        edge.command("Page.bringToFront")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            windows = [w for w in driver.windows(process_id=edge.process.pid) if marker in w.title]
            if len(windows) == 1:
                return windows[0]
            time.sleep(0.1)
    finally:
        edge.evaluate(f"if (document.title === {json.dumps(marker)}) document.title = {json.dumps(title)}")
    raise LaunchBlocked("已打开实验页，但无法确认对应的 Edge 窗口")
