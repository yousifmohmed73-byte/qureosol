"""QUREO — وضع المتصفح الحقيقي (Real Browser Mode).

الفكرة: بدل تخمين مسارات الـ API، بنشغّل متصفح حقيقي (Chrome/Edge/Chromium)
على جهاز المستخدم، نسجّل الدخول بنفس النموذج اللي الطالب بيدخل منه، وبنلتقط
كل طلبات الشبكة الفعلية اللي بيعملها الموقع (URL + method + body + status + response).

النتيجة:
  data/session.json        كوكيز + هيدرز حقيقية تُستخدم بعدها في الوضع السريع (API)
  data/routes.json         مسارات API حقيقية مستخرجة من المتصفح (بدون تخمين)
  data/browser_capture/    سجل كامل لكل استجابة حقيقية (للمراجعة/التصحيح)

لو المنصة بتشتغل بـ SSR/HTML فقط، بنرجع لوضع DOM: بنقرأ الصفحة ونحاول الحل
باستخدام بنك الإجابات، وأي حاجة مش معروفة بتتعلّم "محتاج إجابة" بدل التخمين.

تشغيل يدوي للتجربة:
    python browser_engine.py --url https://example.com --code S1001 --pass 1234 --headed
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

import websocket

from config import DATA_DIR, SAMPLES_DIR, SESSION_FILE, ROUTES_FILE, load_json, load_settings, save_json

CAPTURE_DIR = DATA_DIR / "browser_capture"
CAPTURE_DIR.mkdir(parents=True, exist_ok=True)

CHROME_CANDIDATES = [
    os.getenv("QUREO_CHROME", ""),
    "google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]


class BrowserError(Exception):
    pass


def find_chrome() -> str:
    for cand in CHROME_CANDIDATES:
        if not cand:
            continue
        path = shutil.which(cand) or (cand if Path(cand).exists() else None)
        if path:
            return path
    raise BrowserError(
        "مفيش Chrome أو Edge متثبّت على الجهاز. ثبّت Google Chrome وشغّل تاني."
    )


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class CDP:
    """عميل صغير لبروتوكول Chrome DevTools — بدون أي مكتبة ثقيلة."""

    def __init__(self, chrome: str, headless: bool = True, profile_dir: str | None = None,
                 timeout: int = 60):
        self.chrome = chrome
        self.headless = headless
        self.timeout = timeout
        self.port = _free_port()
        self.profile_dir = profile_dir or tempfile.mkdtemp(prefix="qureo-chrome-")
        self.proc: subprocess.Popen | None = None
        self.ws: websocket.WebSocket | None = None
        self._id = 0
        self._lock = threading.Lock()
        self.events: list[dict] = []
        self.session_id: str | None = None
        self.target_id: str | None = None
        self._reader: threading.Thread | None = None
        self._stop = False
        self.requests: dict[str, dict] = {}
        self.captured: list[dict] = []

    # ---- lifecycle -------------------------------------------------
    def start(self) -> None:
        args = [
            self.chrome,
            f"--remote-debugging-port={self.port}",
            f"--user-data-dir={self.profile_dir}",
            "--no-first-run", "--no-default-browser-check",
            "--disable-background-networking", "--disable-sync",
            "--disable-features=Translate,MediaRouter",
            "--disable-blink-features=AutomationControlled",
            "--window-size=1280,900",
        ]
        if self.headless:
            args += ["--headless=new", "--disable-gpu", "--no-sandbox", "--disable-dev-shm-usage"]
        args.append("about:blank")
        self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 30
        info = None
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json/version", timeout=2) as r:
                    info = json.loads(r.read().decode())
                break
            except Exception:
                time.sleep(0.25)
        if not info:
            raise BrowserError("المتصفح مفتحش (تعذّر الاتصال بمنفذ التحكم).")
        self.ws = websocket.create_connection(
            info["webSocketDebuggerUrl"], timeout=self.timeout, suppress_origin=True)
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()
        self.target_id = self.send("Target.createTarget", {"url": "about:blank"})["targetId"]
        self.session_id = self.send("Target.attachToTarget",
                                    {"targetId": self.target_id, "flatten": True})["sessionId"]
        for domain in ("Page", "Runtime", "Network"):
            self.send(f"{domain}.enable", {}, session=True)
        self.send("Page.setLifecycleEventsEnabled", {"enabled": True}, session=True)

    def stop(self) -> None:
        self._stop = True
        try:
            if self.ws:
                self.ws.close()
        except Exception:
            pass
        try:
            if self.proc:
                self.proc.terminate()
                self.proc.wait(timeout=8)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass
        if not os.getenv("QUREO_KEEP_PROFILE"):
            shutil.rmtree(self.profile_dir, ignore_errors=True)

    # ---- protocol --------------------------------------------------
    def _read_loop(self) -> None:
        while not self._stop:
            try:
                raw = self.ws.recv()
            except Exception:
                return
            if not raw:
                return
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            self._handle_event(msg)
            self.events.append(msg)
            if len(self.events) > 5000:
                del self.events[:2500]

    def _handle_event(self, msg: dict) -> None:
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "Network.requestWillBeSent":
            rid = params.get("requestId")
            req = params.get("request") or {}
            self.requests[rid] = {
                "id": rid,
                "url": req.get("url"),
                "method": req.get("method"),
                "postData": req.get("postData"),
                "headers": {k: v for k, v in (req.get("headers") or {}).items()
                            if k.lower() in ("content-type", "authorization", "x-requested-with",
                                             "accept", "referer", "x-xsrf-token", "x-csrf-token")},
                "type": params.get("type"),
                "ts": time.time(),
            }
        elif method == "Network.responseReceived":
            rid = params.get("requestId")
            resp = params.get("response") or {}
            if rid in self.requests:
                self.requests[rid]["status"] = resp.get("status")
                self.requests[rid]["mime"] = resp.get("mimeType")
                self.requests[rid]["respHeaders"] = resp.get("headers") or {}

    def send(self, method: str, params: dict | None = None, *, session: bool = False,
             timeout: float | None = None) -> dict:
        with self._lock:
            self._id += 1
            mid = self._id
            payload: dict[str, Any] = {"id": mid, "method": method, "params": params or {}}
            if session and self.session_id:
                payload["sessionId"] = self.session_id
            elif session is False and self.session_id and method not in (
                    "Target.createTarget", "Target.attachToTarget"):
                payload["sessionId"] = self.session_id
            self.ws.send(json.dumps(payload))
        deadline = time.time() + (timeout or self.timeout)
        while time.time() < deadline:
            for i, msg in enumerate(self.events):
                if msg.get("id") == mid:
                    self.events.pop(i)
                    if "error" in msg:
                        raise BrowserError(f"{method}: {msg['error'].get('message')}")
                    return msg.get("result") or {}
            time.sleep(0.01)
        raise BrowserError(f"انتهت المهلة في {method}")

    # ---- page ops ---------------------------------------------------
    def navigate(self, url: str, wait: float = 1.0) -> None:
        self.send("Page.navigate", {"url": url})
        time.sleep(wait)

    def eval(self, expression: str, *, await_promise: bool = True, timeout: float | None = None) -> Any:
        res = self.send("Runtime.evaluate", {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": await_promise,
            "userGesture": True,
        }, timeout=timeout)
        if res.get("exceptionDetails"):
            raise BrowserError(str(res["exceptionDetails"].get("text") or res["exceptionDetails"]))
        return (res.get("result") or {}).get("value")

    def wait_for(self, expression: str, timeout: float = 30) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if self.eval(expression):
                    return True
            except Exception:
                pass
            time.sleep(0.4)
        return False

    def url(self) -> str:
        return self.eval("location.href") or ""

    def screenshot(self, path: str | Path) -> Path:
        import base64
        data = self.send("Page.captureScreenshot", {"format": "png"})["data"]
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(base64.b64decode(data))
        return p

    def cookies(self) -> list[dict]:
        out = []
        for c in (self.send("Network.getAllCookies", {}).get("cookies") or []):
            out.append({"name": c.get("name"), "value": c.get("value"),
                        "domain": c.get("domain"), "path": c.get("path", "/")})
        return out

    def response_bodies(self, limit: int = 120) -> list[dict]:
        """يجرّب يجيب جسم كل استجابة اتسجلت (JSON/نص) لتحليل البنية الحقيقية."""
        captured: list[dict] = []
        items = sorted(self.requests.values(), key=lambda r: r.get("ts", 0))
        for req in items[-limit:]:
            if not req.get("url") or req.get("type") not in ("XHR", "Fetch", "Document"):
                continue
            entry = {k: req.get(k) for k in ("url", "method", "postData", "status", "mime", "headers")}
            try:
                body = self.send("Network.getResponseBody", {"requestId": req["id"]}, timeout=8)
                text = body.get("body") or ""
                if body.get("base64Encoded"):
                    entry["body"] = "<binary>"
                else:
                    entry["body"] = text[:400_000]
            except Exception:
                entry["body"] = None
            captured.append(entry)
        self.captured = captured
        return captured


# ---------------------------------------------------------------------------
# تسجيل الدخول تلقائيًا من داخل الصفحة (بدون معرفة مسبقة بأسماء الحقول)
# ---------------------------------------------------------------------------
FILL_JS = r"""
(function(code, pass){
  function visible(el){
    if(!el) return false;
    const r = el.getBoundingClientRect();
    const st = getComputedStyle(el);
    return r.width>0 && r.height>0 && st.visibility!=='hidden' && st.display!=='none';
  }
  function setVal(el, val){
    const proto = el instanceof HTMLTextAreaElement
      ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
    el.focus();
    setter.call(el, val);
    el.dispatchEvent(new Event('input', {bubbles:true}));
    el.dispatchEvent(new Event('change', {bubbles:true}));
    el.dispatchEvent(new KeyboardEvent('keyup', {bubbles:true, key:'a'}));
    el.blur();
  }
  const all = [...document.querySelectorAll('input, textarea')].filter(visible);
  const pw = all.find(i => (i.type||'').toLowerCase()==='password');
  const cands = all.filter(i => i !== pw && !['hidden','checkbox','radio','submit','button','file'].includes((i.type||'').toLowerCase()));
  const user = cands.find(i => /code|user|student|mail|login|name|id|phone/i.test((i.name||'')+(i.id||'')+(i.placeholder||''))) || cands[0];
  if(!pw) return {ok:false, reason:'no-password-field', found: all.length};
  if(!user) return {ok:false, reason:'no-username-field', found: all.length};
  setVal(user, code);
  setVal(pw, pass);
  const scope = user.form || document;
  const btn = [...scope.querySelectorAll('button, input[type=submit], a[role=button], [type=button]')]
    .filter(visible)
    .find(b => /login|sign|دخول|تسجيل|متابعة|continue|submit|ابدأ/i.test(b.textContent + ' ' + (b.value||'')));
  if(btn){ btn.click(); return {ok:true, clicked:'button'}; }
  if(user.form){ user.form.requestSubmit ? user.form.requestSubmit() : user.form.submit(); return {ok:true, clicked:'form'}; }
  pw.dispatchEvent(new KeyboardEvent('keydown',{bubbles:true,key:'Enter',keyCode:13}));
  return {ok:true, clicked:'enter'};
})
"""


def _js_literal(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False)


def auto_login(cdp: CDP, base_url: str, code: str, password: str, timeout: int = 45) -> dict:
    """يحمّل صفحة الدخول ويحاول يدخل بالحساب. يرجّع تفصيل المحاولة."""
    cdp.navigate(base_url, wait=2.0)
    if cdp.wait_for("document.readyState === 'complete'", timeout=20) is False:
        raise BrowserError("الصفحة مش بتفتح (تحقق من الرابط والإنترنت).")
    before = cdp.url()
    try:
        result = cdp.eval(f"({FILL_JS})({_js_literal(code)}, {_js_literal(password)})")
    except BrowserError as exc:
        return {"ok": False, "reason": f"فشل تنفيذ الدخول: {exc}"}
    if not result or not result.get("ok"):
        return {"ok": False, "reason": (result or {}).get("reason", "form-not-found"),
                "url": cdp.url()}
    # ننتظر أي إشارة نجاح: تغيّر الرابط، اختفاء حقل الباسورد، أو ظهور جلسة
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(1.0)
        try:
            state = cdp.eval("""(function(){
                const pw = [...document.querySelectorAll('input[type=password]')]
                  .filter(e=>e.offsetParent!==null);
                return {url: location.href, hasPw: pw.length>0,
                        ls: Object.keys(localStorage||{}).length,
                        body: (document.body?document.body.innerText:'').slice(0,400)};
            })()""")
        except Exception:
            continue
        if not state:
            continue
        changed = state.get("url") != before
        if (changed and not state.get("hasPw")) or (not state.get("hasPw") and state.get("ls", 0) > 0):
            return {"ok": True, "url": state.get("url"), "reason": "navigated"}
        if re.search(r"(كلمة المرور|كلمة السر|غير صحيحة|invalid|incorrect|خطأ)", state.get("body", ""), re.I) \
                and not changed:
            return {"ok": False, "reason": "invalid-credentials", "url": state.get("url")}
    return {"ok": cdp.url() != before, "reason": "timeout", "url": cdp.url()}


# ---------------------------------------------------------------------------
# استخراج المسارات الحقيقية من حركة المتصفح
# ---------------------------------------------------------------------------
API_HINTS = ("/api/", "/graphql", "/v1/", "/v2/", "/ajax", "/rest", "/services")


def routes_from_capture(captured: list[dict], base_url: str) -> dict[str, list[str]]:
    """يحوّل حركة المتصفح الحقيقية إلى قوالب مسارات بأسماء العميل.

    التصنيف بيعتمد على شكل المسار نفسه (مش على تخمين أسماء حقول):
      .../courses                → courses        (لوحة الحساب)
      .../courses/{id}/chapters  → course_detail
      .../chapters/{id}/lessons  → chapter_detail
      .../lessons/{id}/activities→ lesson_detail
      .../activities/{id}        → activity_detail
      .../submit|answer|attempt  → submit
      .../login|auth|token       → auth
    """
    import urllib.parse as up
    base_host = up.urlparse(base_url).netloc
    buckets: dict[str, list[str]] = {}

    def add(kind: str, path: str) -> None:
        lst = buckets.setdefault(kind, [])
        if path not in lst:
            lst.append(path)

    for item in captured:
        url = item.get("url") or ""
        parsed = up.urlparse(url)
        if parsed.netloc and parsed.netloc != base_host:
            continue
        path = parsed.path or "/"
        mime = item.get("mime") or ""
        body = item.get("body") or ""
        is_json = mime.startswith("application/json") or body[:1] in ("{", "[")
        if not (any(h in path for h in API_HINTS) or is_json):
            continue
        tmpl = re.sub(r"/\d+", "/{id}", path)
        tmpl = re.sub(r"/[0-9a-f]{8}-[0-9a-f-]{20,}", "/{id}", tmpl, flags=re.I)
        # أي مُعرّف بعد كلمة معروفة (course/chapter/lesson/activity) يتحوّل قالب {id}
        tmpl = re.sub(r"/(courses|chapters|lessons|units|sections|activities|exercises|"
                      r"questions|quizzes|classes|subjects)/([^/{}]+)",
                      r"/\1/{id}", tmpl, flags=re.I)
        low = tmpl.lower()
        segs = [p for p in low.split("/") if p]

        if any(k in low for k in ("/login", "/signin", "/auth", "/token", "/session")):
            add("auth", tmpl)
            continue
        if any(k in low for k in ("/submit", "/answer", "/attempt", "/judge", "/check")):
            add("submit", tmpl)
            continue
        if segs and segs[-1] in ("activities", "exercises", "questions", "tasks"):
            add("lesson_detail", tmpl)
            continue
        if segs and segs[-1] in ("lessons",):
            add("chapter_detail", tmpl)
            continue
        if segs and segs[-1] in ("chapters", "units", "sections"):
            add("course_detail", tmpl)
            continue
        if segs and segs[-1] in ("courses", "dashboard", "home", "enrollments", "curriculums"):
            add("courses", tmpl)
            continue
        if "/activities/" in low or "/exercises/" in low or "/questions/" in low:
            add("activity_detail", tmpl)
            continue
        if "/lessons/" in low:
            add("chapter_detail", tmpl)
            continue
        if "/chapters/" in low or "/units/" in low:
            add("course_detail", tmpl)
            continue
        if "/courses/" in low:
            add("course_detail", tmpl)
            continue
        if any(k in low for k in ("/user", "/me", "/profile", "/student", "/account")):
            add("profile", tmpl)
    return buckets


CLIENT_KIND = {
    "auth": "login",
    "courses": "courses",
    "course_detail": "course_detail",
    "chapter_detail": "chapter_detail",
    "lesson_detail": "lesson_detail",
    "activity_detail": "activity_detail",
    "submit": "submit",
    "profile": "profile",
}


def merge_routes(new_routes: dict[str, list[str]]) -> dict[str, list[str]]:
    current = load_json(ROUTES_FILE, {}) or {}
    for kind, paths in new_routes.items():
        kind = CLIENT_KIND.get(kind, kind)
        existing = current.get(kind) or []
        for p in paths:
            if p not in existing:
                existing.append(p)
        current[kind] = existing
    save_json(ROUTES_FILE, current)
    return current


def deep_crawl(cdp: CDP, max_pages: int = 12, wait: float = 1.4) -> list[str]:
    """يمشي على صفحات المحتوى (كورسات → فصول → دروس → أنشطة) عشان يلتقط مسارات API
    الحقيقية بتاعة كل مستوى، بدل ما نستنى المستخدم يفتح كل حاجة بإيده."""
    import urllib.parse as up
    visited: list[str] = []
    origin = up.urlparse(cdp.url()).netloc
    for _ in range(max_pages):
        try:
            links = cdp.eval("""(function(){
                const out = new Set();
                document.querySelectorAll('a[href]').forEach(a => {
                    if (a.href && a.href.startsWith('http')) out.add(a.href);
                });
                document.querySelectorAll('[onclick]').forEach(el => {
                    const m = (el.getAttribute('onclick')||'').match(/location\.href\s*=\s*['\"]([^'\"]+)/);
                    if (m) { try { out.add(new URL(m[1], location.href).href); } catch(e){} }
                });
                return [...out].slice(0, 80);
            })()""") or []
        except Exception:
            break
        candidates = []
        for link in links:
            parsed = up.urlparse(link)
            if parsed.netloc != origin:
                continue
            path = parsed.path
            if not path or path in ("/", "/login", "/logout") or link in visited:
                continue
            if any(k in path.lower() for k in ("course", "chapter", "lesson", "activit",
                                               "unit", "exercise", "curriculum", "class")):
                candidates.append(link.split("#")[0])
        nxt = [c for c in candidates if c not in visited]
        if not nxt:
            break
        target = nxt[0]
        visited.append(target)
        cdp.navigate(target, wait=wait)
    return visited


def record_login(base_url: str, code: str, password: str, *, headless: bool | None = None,
                 keep_open: int = 6, shot_dir: Path | None = None,
                 crawl: bool = True, max_pages: int = 10) -> dict:
    """يفتح متصفح حقيقي، يدخل بالحساب، يلتقط الجلسة والمسارات، ويقفل.

    يرجّع تقريرًا كاملًا + يكتب data/session.json و data/routes.json.
    """
    settings = load_settings()
    if headless is None:
        headless = bool(settings.get("browser_headless", True))
    cdp = CDP(find_chrome(), headless=headless)
    report: dict = {"ok": False, "stage": "start"}
    try:
        cdp.start()
        report["stage"] = "login"
        login = auto_login(cdp, base_url, code, password)
        report["login"] = login
        time.sleep(keep_open)
        if login.get("ok") and crawl:
            report["crawled"] = deep_crawl(cdp, max_pages=max_pages)  # نخلي الموقع يكمل تحميل بيانات الحساب (طلبات API)
        if shot_dir:
            try:
                cdp.screenshot(Path(shot_dir) / "browser_last.png")
            except Exception:
                pass
        captured = cdp.response_bodies()
        cookies = cdp.cookies()
        storage = {}
        try:
            storage = cdp.eval("""(function(){
                const pick = k => localStorage.getItem(k);
                const out = {};
                for (const k of Object.keys(localStorage||{})) out[k] = (pick(k)||'').slice(0,4000);
                return out;
            })()""") or {}
        except Exception:
            pass

        stamp = time.strftime("%Y%m%d-%H%M%S")
        dump = CAPTURE_DIR / f"capture-{stamp}.json"
        dump.write_text(json.dumps({"base_url": base_url, "login": login,
                                    "cookies": cookies, "storage": storage,
                                    "captured": captured},
                                   ensure_ascii=False, indent=2)[:8_000_000], "utf-8")
        report["capture_file"] = str(dump)

        # عيّنات صغيرة لتحليل البنية في نفس مكان عيّنات الـ API
        for i, item in enumerate(captured[-40:]):
            if not item.get("body"):
                continue
            try:
                (SAMPLES_DIR / f"browser__{stamp}__{i}.json").write_text(
                    json.dumps(item, ensure_ascii=False, indent=2)[:2_000_000], "utf-8")
            except Exception:
                pass

        headers: dict[str, str] = {}
        for item in captured:
            for k, v in (item.get("headers") or {}).items():
                lk = k.lower()
                if lk in ("authorization", "x-xsrf-token", "x-csrf-token") and v:
                    headers[k] = v
        # توكن شائع في localStorage
        for key in ("token", "access_token", "accessToken", "auth_token", "jwt", "id_token"):
            if isinstance(storage, dict) and storage.get(key):
                headers.setdefault("Authorization", f"Bearer {storage[key]}")
                break

        session = {
            "source": "browser",
            "base_url": base_url,
            "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "cookies": cookies,
            "headers": headers,
            "login_url": login.get("url"),
        }
        save_json(SESSION_FILE, session)

        routes = routes_from_capture(captured, base_url)
        merged = merge_routes(routes)

        report.update({
            "ok": bool(login.get("ok")),
            "stage": "done",
            "cookies": len(cookies),
            "captured": len(captured),
            "routes": {k: v for k, v in routes.items()},
            "all_routes": merged,
            "session_file": str(SESSION_FILE),
            "storage_keys": sorted(list(storage.keys()))[:20] if isinstance(storage, dict) else [],
        })
        return report
    finally:
        cdp.stop()


# ---------------------------------------------------------------------------
# وضع DOM: تنفيذ الأنشطة من الصفحة نفسها (لو مفيش API JSON واضح)
# ---------------------------------------------------------------------------
DOM_SOLVE_JS = r"""
(function(){
  const txt = el => (el.innerText || el.textContent || '').trim();
  const vis = el => el && el.offsetParent !== null && el.getBoundingClientRect().width > 0;
  const items = [...document.querySelectorAll('a,button,[role=button],li,div')]
      .filter(el => vis(el) && txt(el).length > 0 && txt(el).length < 160);
  const start = items.find(el => /ابدأ|ابدء|start|حل|begin|continue|متابعة/i.test(txt(el)));
  if(!start) return {ok:false, reason:'no-start-button', visible: items.length};
  start.click();
  return {ok:true, clicked: txt(start).slice(0,80)};
})()
"""


def dom_probe(cdp: CDP) -> dict:
    """يقرأ الصفحة الحالية ويطلّع السؤال/الخيارات/الحقول — للاستخدام في وضع DOM."""
    return cdp.eval(r"""(function(){
        const vis = el => el && el.offsetParent !== null;
        const text = (el) => (el.innerText||el.textContent||'').trim();
        const headings = [...document.querySelectorAll('h1,h2,h3,h4,[class*=question],[class*=prompt]')]
            .filter(vis).map(text).filter(Boolean).slice(0,6);
        const textareas = [...document.querySelectorAll('textarea, [contenteditable=true]')]
            .filter(vis).map((el,i)=>({i, tag: el.tagName, ph: el.getAttribute('placeholder')||''}));
        const radios = [...document.querySelectorAll('input[type=radio], input[type=checkbox]')]
            .filter(vis).map((el,i)=>({i, label: text(el.closest('label')||el.parentElement||el), value: el.value}));
        const selects = [...document.querySelectorAll('select')].filter(vis).length;
        const buttons = [...document.querySelectorAll('button, [role=button], input[type=submit]')]
            .filter(vis).map(text).filter(Boolean).slice(0,12);
        return {url: location.href, headings, textareas, radios, selects, buttons,
                id: (location.pathname.match(/(\d{3,})/)||[])[0] || '',
                page: (document.body?document.body.innerText:'').slice(0,1200)};
    })()""") or {}


def dom_fill(cdp: CDP, answer: str) -> dict:
    """يحط الإجابة في أول حقل متاح ويضغط زر التأكيد."""
    return cdp.eval("""(function(ans){
        const vis = el => el && el.offsetParent !== null;
        const setVal = (el, val) => {
            if (el.isContentEditable) { el.innerText = val; }
            else {
                const proto = el instanceof HTMLTextAreaElement
                    ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
                Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, val);
            }
            el.dispatchEvent(new Event('input', {bubbles:true}));
            el.dispatchEvent(new Event('change', {bubbles:true}));
        };
        const ta = [...document.querySelectorAll('textarea, [contenteditable=true]')].filter(vis)[0];
        if (ta) { setVal(ta, ans); }
        const btn = [...document.querySelectorAll('button,[role=button],input[type=submit]')]
            .filter(vis).find(b => /تحقق|تأكيد|ارسال|إرسال|submit|check|run|تشغيل|حل/i.test(b.innerText||b.value||''));
        if (btn) { btn.click(); return {ok:true, filled: !!ta, clicked: (btn.innerText||'').trim()}; }
        return {ok:false, filled: !!ta, reason:'no-submit-button'};
    })(__ANSWER__)""".replace("__ANSWER__", _js_literal(answer)))


def main() -> int:
    ap = argparse.ArgumentParser(description="تسجيل دخول حقيقي عبر متصفح + التقاط الـ API")
    ap.add_argument("--url", required=True, help="رابط صفحة الدخول في منصة QUREO")
    ap.add_argument("--code", required=True)
    ap.add_argument("--pass", dest="password", required=True)
    ap.add_argument("--headed", action="store_true", help="إظهار المتصفح (مفيد لو فيه كابتشا)")
    args = ap.parse_args()
    rep = record_login(args.url, args.code, args.password,
                       headless=not args.headed, shot_dir=Path("logs"))
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    return 0 if rep.get("ok") else 2


if __name__ == "__main__":
    sys.exit(main())
