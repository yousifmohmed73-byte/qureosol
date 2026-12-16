"""QUREO — ملف الاتصال (HTTP client) وملف الدخول.

مبادئ التصميم:
1. لا يوجد endpoint واحد "مخمَّن" مثبت في الكود. العميل يجرّب قائمة مسارات
   مرشّحة (routes) ويثبّت أول تركيبة نجحت فعليًا في data/login_routes.json.
2. كل استجابة حقيقية تُحفظ في samples/ (JSON) لتحليل البنية الفعلية.
3. استخراج الكورسات/الفصول/الدروس/الأنشطة لا يعتمد على أسماء حقول ثابتة،
   بل على مطابقة مرنة (مرادفات) + تسجيل المسار الذي جاءت منه البيانات.
4. أي غموض في الشكل → ShapeError واضح، وليس تخمينًا صامتًا.

واجهة الاستخدام:
    c = QureoClient(base_url="https://...", settings=load_settings())
    profile = c.login(student_code, password)
    courses = c.get_courses()
"""
from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path
from typing import Any, Iterable

import requests

from config import (
    LOGIN_ROUTES_FILE, ROUTES_FILE, SAMPLES_DIR, SESSION_FILE, load_json,
    load_settings, save_json,
)

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ar-EG,ar;q=0.9,en-US;q=0.8,en;q=0.7",
    "X-Requested-With": "XMLHttpRequest",
    "Origin": "",
    "Referer": "",
}


# --------------------------------------------------------------------------
# استثناءات
# --------------------------------------------------------------------------
class QureoError(Exception):
    """خطأ عام في التعامل مع المنصة."""
    kind = "error"

    def __init__(self, message: str, *, detail: str | None = None, status: int | None = None):
        super().__init__(message)
        self.message = message
        self.detail = detail
        self.status = status


class NotConfigured(QureoError):
    kind = "not_configured"


class LoginFailed(QureoError):
    kind = "login_failed"


class SessionExpired(QureoError):
    kind = "session_expired"


class Blocked(QureoError):
    kind = "blocked"


class ShapeError(QureoError):
    kind = "shape_error"


class NetworkError(QureoError):
    kind = "network"


class EmbedNotFound(QureoError):
    kind = "not_found"


# --------------------------------------------------------------------------
# مرشّحات المسارات (تُجرَّب بالترتيب، وأول نجاح يُحفظ)
# --------------------------------------------------------------------------
LOGIN_PATHS = [
    "/api/login", "/api/auth/login", "/api/v1/login", "/api/v1/auth/login",
    "/api/student/login", "/api/students/login", "/api/signin", "/api/auth/signin",
    "/api/authenticate", "/api/token", "/auth/login", "/login", "/signin",
]

SESSION_PROBE_PATHS = [
    "/api/me", "/api/user", "/api/profile", "/api/v1/me", "/api/auth/me",
    "/api/student/me", "/api/students/me", "/api/current-user", "/api/account",
    "/api/dashboard", "/api/home", "/dashboard", "/home",
]

COURSE_PATHS = [
    "/api/courses", "/api/v1/courses", "/api/course", "/api/student/courses",
    "/api/students/courses", "/api/me/courses", "/api/my/courses",
    "/api/curriculum", "/api/curricula", "/api/enrollments", "/api/student/enrollments",
    "/api/learning/courses", "/api/lms/courses",
]

COURSE_DETAIL_PATHS = [
    "/api/courses/{id}", "/api/v1/courses/{id}", "/api/course/{id}",
    "/api/student/courses/{id}", "/api/courses/{id}/content",
    "/api/courses/{id}/chapters", "/api/course/{id}/chapters",
]

CHAPTER_DETAIL_PATHS = [
    "/api/chapters/{id}", "/api/chapter/{id}", "/api/v1/chapters/{id}",
    "/api/chapters/{id}/lessons", "/api/chapter/{id}/lessons",
    "/api/lessons?chapter_id={id}", "/api/chapters/{id}/activities",
]

LESSON_DETAIL_PATHS = [
    "/api/lessons/{id}", "/api/lesson/{id}", "/api/v1/lessons/{id}",
    "/api/lessons/{id}/activities", "/api/lesson/{id}/activities",
    "/api/activities?lesson_id={id}", "/api/lessons/{id}/exercises",
]

ACTIVITY_DETAIL_PATHS = [
    "/api/activities/{id}", "/api/activity/{id}", "/api/exercises/{id}",
    "/api/exercise/{id}", "/api/questions?activity_id={id}",
]

SUBMIT_PATHS = [
    "/api/answers", "/api/answer", "/api/exercises/{id}/submit",
    "/api/exercise/{id}/submit", "/api/activities/{id}/submit",
    "/api/activity/{id}/submit", "/api/questions/{id}/answer",
    "/api/submit", "/api/lessons/{id}/submit",
]

# مرادفات الحقول — تُستخدم لاستخراج الكيانات من أي شكل استجابة
TITLE_KEYS = [
    "title", "name", "label", "display_name", "displayName", "course_name", "courseName",
    "chapter_name", "chapterName", "lesson_name", "lessonName", "activity_name",
    "activityName", "subject", "topic", "heading", "text",
]
ID_KEYS = [
    "id", "_id", "uuid", "pk", "key", "slug", "code",
    "course_id", "courseId", "chapter_id", "chapterId",
    "lesson_id", "lessonId", "activity_id", "activityId", "exercise_id", "exerciseId",
]
CHILD_HINTS = {
    "course": ["chapters", "sections", "units", "curriculum", "modules", "lessons", "activities"],
    "chapter": ["lessons", "activities", "exercises", "items", "children", "steps"],
    "lesson": ["activities", "exercises", "questions", "tasks", "steps", "blocks"],
    "activity": ["questions", "items", "tasks", "steps"],
    "question": ["choices", "options", "answers", "blocks"],
}
STATUS_KEYS = ["status", "state", "completed", "is_completed", "isCompleted", "done",
               "finished", "passed", "is_passed", "isPassed", "progress_status", "progressStatus"]
PROGRESS_KEYS = ["progress", "percent", "percentage", "completion", "score", "percentage_completed"]


# --------------------------------------------------------------------------
# أدوات استخراج
# --------------------------------------------------------------------------
def _pick(d: dict, keys: Iterable[str]) -> Any:
    for k in keys:
        if k in d and d[k] not in (None, "", [], {}):
            return d[k]
    # مطابقة غير حساسة لحالة الأحرف و _ / -
    norm = {re.sub(r"[_\-]", "", str(k)).lower(): v for k, v in d.items()}
    for k in keys:
        nk = re.sub(r"[_\-]", "", k).lower()
        if nk in norm and norm[nk] not in (None, "", [], {}):
            return norm[nk]
    return None


def _as_str(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, (str, int, float)):
        return str(v)
    return ""


def _walk(obj: Any, path: str = "$") -> Iterable[tuple[str, Any]]:
    """يمشي على كل العُقد في الاستجابة (قواميس وقوائم)."""
    yield path, obj
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _walk(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj[:200]):
            yield from _walk(v, f"{path}[{i}]")


def _looks_like_entity(d: Any, kind: str, path: str) -> int:
    """درجة احتمال أن القاموس d يمثّل كيانًا من نوع kind."""
    if not isinstance(d, dict):
        return -1
    score = 0
    title = _pick(d, TITLE_KEYS)
    ident = _pick(d, ID_KEYS)
    if title:  # عناوين
        score += 2
    if ident is not None:
        score += 2
    low_path = path.lower()
    if kind in low_path:
        score += 4
    if any(h.lower() in low_path for h in CHILD_HINTS.get(kind, [])):
        score += 2
    # وجود حقل أطفال داخل الكيان
    for key in d:
        if str(key).lower() in [h.lower() for h in CHILD_HINTS.get(kind, [])]:
            score += 3
    if isinstance(_pick(d, ["questions", "question", "prompt", "body"]), (dict, list)):
        score += 1
    return score


def extract_entities(payload: Any, kind: str, *, min_score: int = 3) -> list[dict]:
    """يستخرج أفضل قائمة كيانات من نوع kind من أي شكل استجابة JSON."""
    best: tuple[int, list[dict], str] = (0, [], "")
    for path, node in _walk(payload):
        if not isinstance(node, list) or not node:
            continue
        dicts = [x for x in node if isinstance(x, dict)]
        if not dicts:
            continue
        scores = [_looks_like_entity(x, kind, path) for x in dicts]
        good = [x for x, s in zip(dicts, scores) if s >= min_score]
        if not good:
            continue
        total = sum(s for s in scores if s >= min_score) + len(good) * 2
        if total > best[0]:
            best = (total, good, path)
    return best[1]


def normalize_entity(d: dict) -> dict:
    """يحوّل كيانًا خامًا إلى شكل موحّد مع الحفاظ على الأصل."""
    ident = _pick(d, ID_KEYS)
    title = _pick(d, TITLE_KEYS)
    status = _pick(d, STATUS_KEYS)
    progress = _pick(d, PROGRESS_KEYS)
    return {
        "id": _as_str(ident),
        "title": _as_str(title) or (f"#{_as_str(ident)}" if ident is not None else "بدون عنوان"),
        "status": status,
        "progress": progress,
        "raw": d,
    }


def _flatten_text(d: Any) -> str:
    """كل النصوص داخل كيان — تُستخدم لاستخراج إشارات الصف."""
    parts: list[str] = []
    for _, node in _walk(d):
        if isinstance(node, (str, int, float)) and not isinstance(node, bool):
            parts.append(str(node))
    return " | ".join(parts)


# --------------------------------------------------------------------------
# العميل
# --------------------------------------------------------------------------
class QureoClient:
    def __init__(self, base_url: str | None = None, settings: dict | None = None,
                 *, job_id: str | None = None, save_samples: bool | None = None):
        self.settings = settings or load_settings()
        base = (base_url or self.settings.get("base_url") or "").strip()
        if not base:
            raise NotConfigured(
                "رابط منصة QUREO غير مضبوط. افتح لوحة التحكم → إعدادات الاتصال → "
                "اكتب رابط المنصة كما يظهر في شريط العنوان."
            )
        if not base.startswith("http"):
            base = "https://" + base
        self.base_url = base.rstrip("/")
        self.timeout = int(self.settings.get("timeout", 30))
        self.max_retries = int(self.settings.get("max_retries", 3))
        self.delay = float(self.settings.get("delay_between_requests", 0.6))
        self.save_samples = bool(self.settings.get("save_samples", True)) if save_samples is None else save_samples
        self.job_id = job_id or uuid.uuid4().hex[:8]

        self.session = requests.Session()
        self.session.headers.update(DEFAULT_HEADERS)
        self.session.headers["Origin"] = self.base_url
        self.session.headers["Referer"] = self.base_url + "/"

        self.login_routes: list[dict] = load_json(LOGIN_ROUTES_FILE, []) or []
        self.routes: dict[str, list[str]] = load_json(ROUTES_FILE, {}) or {}

        # جلسة محفوظة من استيراد HAR (توكن/كوكيز حقيقية) — تُستخدم قبل أي محاولة دخول
        self.saved_session: dict = load_json(SESSION_FILE, {}) or {}
        for k, v in (self.saved_session.get("headers") or {}).items():
            try:
                self.session.headers[str(k)] = str(v)
            except Exception:
                pass
        for c in self.saved_session.get("cookies") or []:
            try:
                if c.get("name"):
                    self.session.cookies.set(str(c["name"]), str(c.get("value") or ""))
            except Exception:
                pass
        for r in self.settings.get("login_routes") or []:
            if r not in self.login_routes:
                self.login_routes.append(r)

        self.last_error: str | None = None
        self._req_count = 0

    # ------------------------- HTTP -------------------------
    def _url(self, path: str) -> str:
        if path.startswith("http"):
            return path
        return self.base_url + (path if path.startswith("/") else "/" + path)

    def _save_sample(self, name: str, status: int, body: Any, url: str) -> None:
        if not self.save_samples:
            return
        try:
            safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", name)[:80]
            suffix = uuid.uuid4().hex[:6]
            out = SAMPLES_DIR / f"{self.job_id}__{safe}__{suffix}.json"
            out.write_text(json.dumps(
                {"url": url, "status": status,
                 "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"), "body": body},
                ensure_ascii=False, indent=2)[:2_000_000], "utf-8")
        except Exception:
            pass

    def request(self, method: str, path: str, *, json_body: Any = None, data: Any = None,
                params: Any = None, expect: str = "json", allow_redirects: bool = True,
                sample_name: str | None = None) -> tuple[int, Any]:
        url = self._url(path)
        last_exc: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            try:
                if self.delay:
                    time.sleep(self.delay if attempt == 1 else self.delay * attempt)
                self._req_count += 1
                resp = self.session.request(
                    method.upper(), url, json=json_body, data=data, params=params,
                    timeout=self.timeout, allow_redirects=allow_redirects,
                )
                status = resp.status_code
                if status in (429, 403) or (status == 503 and "cloudflare" in resp.text.lower()):
                    self._save_sample(sample_name or path, status, resp.text[:4000], url)
                    if self._looks_blocked(resp):
                        raise Blocked(
                            "المنصة رافضة الطلبات من هذا الاتصال (حظر/حماية).",
                            status=status, detail=resp.text[:500])
                if status >= 500 and attempt < self.max_retries:
                    last_exc = NetworkError(f"الخادم رجّع {status}", status=status)
                    time.sleep(1.5 * attempt)
                    continue
                body: Any
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "json" in ctype:
                    try:
                        body = resp.json()
                    except ValueError:
                        body = resp.text
                else:
                    body = resp.text
                self._save_sample(sample_name or f"{method}_{path}", status, body, url)
                return status, body
            except (requests.ConnectionError, requests.Timeout) as exc:
                last_exc = NetworkError(f"فشل الاتصال بالمنصة: {exc.__class__.__name__}")
                if attempt < self.max_retries:
                    time.sleep(1.5 * attempt)
                    continue
                raise last_exc
        raise last_exc or NetworkError("فشل الطلب بدون سبب معروف")

    @staticmethod
    def _looks_blocked(resp: requests.Response) -> bool:
        low = (resp.text or "")[:5000].lower()
        markers = ["cloudflare", "captcha", "just a moment", "access denied",
                   "too many requests", "rate limit"]
        if any(m in low for m in markers):
            return True
        return resp.status_code in (429, 403) and "json" not in (resp.headers.get("Content-Type") or "").lower()

    # ------------------------- الدخول -------------------------
    def _login_candidates(self) -> list[dict]:
        """تركيبات (مسار + شكل الحقول) — المثبّتة أولًا ثم المرشّحة."""
        if self.login_routes:
            return list(self.login_routes)
        field_sets = [
            {"code": "{code}", "password": "{pass}"},
            {"student_code": "{code}", "password": "{pass}"},
            {"studentCode": "{code}", "password": "{pass}"},
            {"username": "{code}", "password": "{pass}"},
            {"login": "{code}", "password": "{pass}"},
            {"email": "{code}", "password": "{pass}"},
            {"code": "{code}", "pass": "{pass}"},
        ]
        out: list[dict] = []
        for path in LOGIN_PATHS:
            for body in field_sets:
                out.append({"method": "POST", "path": path, "fields": body, "encode": "json"})
        # بعض المنصات تسجّل الدخول بنموذج HTML عادي
        for path in ("/login", "/signin", "/api/login"):
            for body in field_sets[:3]:
                out.append({"method": "POST", "path": path, "fields": body, "encode": "form"})
        return out

    def _probe_session(self, limit: int | None = None) -> dict | None:
        """يتحقق إن كانت الجلسة مسجّلة فعلًا، ويرجّع بيانات الحساب إن وُجدت."""
        remembered = self._remembered("courses", "")
        base = SESSION_PROBE_PATHS[:limit] if limit else list(SESSION_PROBE_PATHS)
        paths = remembered + [p for p in base if p not in remembered]
        for path in paths:
            try:
                status, body = self.request("GET", path, sample_name=f"probe_{path}")
            except QureoError:
                continue
            if status != 200:
                continue
            if isinstance(body, dict):
                text = json.dumps(body, ensure_ascii=False).lower()
                if any(k in text for k in ("login", "invalid", "unauthor", "denied")) and \
                   not any(k in text for k in ("name", "student", "user")):
                    continue
                if extract_entities(body, "course"):
                    return {"path": path, "profile": body, "evidence": "courses"}
                if _pick(body, ["id", "user", "student", "username", "email", "name"]):
                    return {"path": path, "profile": body, "evidence": "profile"}
            elif isinstance(body, str) and len(body) > 200:
                low = body.lower()
                if not any(k in low for k in ('type="password"', "sign in", "تسجيل الدخول", "login form")):
                    return {"path": path, "profile": {"html": True}, "evidence": "app-page"}
        return None

    def login(self, student_code: str, password: str) -> dict:
        """تسجيل الدخول الحقيقي. يرجّع بيانات الحساب، أو يرفع LoginFailed."""
        if not student_code or not password:
            raise LoginFailed("لازم تكتب كود الطالب وكلمة المرور.")

        candidates = self._login_candidates()
        tried: list[str] = []
        # 0) جلسة محفوظة من استيراد HAR صالحة؟ تُستخدم مباشرة (بدون إعادة دخول)
        if self.saved_session and self.settings.get("prefer_saved_session", True):
            probe = self._probe_session()
            if probe:
                profile = probe["profile"] if isinstance(probe.get("profile"), dict) else {}
                return {
                    "ok": True,
                    "route": {"method": "SESSION", "path": probe["path"]},
                    "session_probe": probe["path"],
                    "profile": profile,
                    "user": self.extract_profile_info(profile),
                    "reused_session": True,
                }
        for cand in candidates[:40]:
            path = cand["path"]
            encode = cand.get("encode", "json")
            body_obj = {k: (student_code if v == "{code}" else password)
                        for k, v in cand["fields"].items()}
            tried.append(f"{cand['method']} {path} [{','.join(body_obj)}]")
            try:
                if encode == "form":
                    status, body = self.request("POST", path, data=body_obj,
                                                sample_name=f"login_form_{path}")
                else:
                    status, body = self.request("POST", path, json_body=body_obj,
                                                sample_name=f"login_json_{path}")
            except Blocked:
                raise
            except QureoError as exc:
                self.last_error = str(exc)
                continue

            if status >= 400:
                continue
            # التوكن لازم يتحط على الجلسة *قبل* أي فحص، وإلا الفحص هيرجع 401
            tok = _pick(body, ["token", "access_token", "accessToken", "jwt", "auth_token", "authToken"])
            if isinstance(tok, str) and tok.strip():
                self.session.headers["Authorization"] = f"Bearer {tok.strip()}"
            probe = self._probe_session(limit=5)
            if not probe and isinstance(tok, str) and isinstance(body, dict):
                # بعض المنصات ترجّع بيانات الطالب مع التوكن مباشرة
                if _pick(body, ["user", "student", "profile", "account", "data"]):
                    probe = {"path": path, "profile": body, "evidence": "login_response"}
            if probe:
                self.login_routes = [cand]
                save_json(LOGIN_ROUTES_FILE, self.login_routes)
                profile = probe["profile"] if isinstance(probe.get("profile"), dict) else {}
                return {
                    "ok": True,
                    "route": cand,
                    "session_probe": probe["path"],
                    "profile": profile,
                    "user": self.extract_profile_info(profile),
                }

        raise LoginFailed(
            "تسجيل الدخول فشل: كود الطالب أو كلمة المرور غير صحيحة، أو مسار الدخول مختلف عن المعروف.",
            detail="; ".join(tried[-12:]),
        )

    @staticmethod
    def extract_profile_info(profile: dict) -> dict:
        info = {"name": "", "grade": "", "id": ""}
        if not isinstance(profile, dict):
            return info
        for _, node in _walk(profile):
            if not isinstance(node, dict):
                continue
            if not info["name"]:
                v = _pick(node, ["full_name", "fullName", "student_name", "studentName",
                                 "display_name", "displayName", "name", "username"])
                if isinstance(v, (str, int, float)):
                    info["name"] = str(v)
            if not info["grade"]:
                v = _pick(node, ["grade", "grade_name", "gradeName", "grade_id", "gradeId",
                                 "class", "class_name", "level", "year"])
                if isinstance(v, (str, int, float)):
                    info["grade"] = str(v)
            if not info["id"]:
                v = _pick(node, ["student_id", "studentId", "student_code", "studentCode", "id"])
                if isinstance(v, (str, int, float)) and str(v) != "":
                    info["id"] = str(v)
        return info

    # ------------------------- استكشاف عام -------------------------
    def _try_paths(self, paths: list[str], *, sample_tag: str) -> tuple[Any, str] | tuple[None, str]:
        for path in paths:
            try:
                status, body = self.request("GET", path, sample_name=f"{sample_tag}_{path}")
            except Blocked:
                raise
            except QureoError:
                continue
            if status == 200 and isinstance(body, (dict, list)):
                return body, path
            if status in (401, 403):
                raise SessionExpired("الجلسة انتهت أو محظورة. سجّل الدخول مرة أخرى.")
        return None, ""

    def get_dashboard(self) -> tuple[Any, str]:
        remembered = self._remembered("courses", "")
        paths = remembered + [p for p in COURSE_PATHS + ["/api/dashboard", "/dashboard", "/api/home"]
                              if p not in remembered]
        body, path = self._try_paths(paths, sample_tag="dash")
        return body, path

    def get_courses(self) -> list[dict]:
        body, path = self.get_dashboard()
        if body is None:
            raise ShapeError("لم أستطع قراءة بيانات المنصة بعد الدخول (لا استجابة JSON من أي مسار معروف).")
        courses = extract_entities(body, "course")
        if not courses:
            raise ShapeError("الاستجابة وصلت لكن لم أجد فيها قائمة كورسات — شكل البيانات مختلف عن المعروف.")
        self._remember("courses", path)
        return [normalize_entity(c) | {"source_path": path} for c in courses]

    def _remember(self, key: str, path: str, id_value: str | None = None) -> None:
        """يحفظ المسار كقالب ({id}) حتى لا يُعاد استخدام مسار كورس/فصل قديم لكيان آخر."""
        if not path:
            return
        tmpl = path
        if id_value and str(id_value) in tmpl:
            tmpl = tmpl.replace(str(id_value), "{id}")
        lst = self.routes.setdefault(key, [])
        if tmpl not in lst:
            lst.insert(0, tmpl)
            save_json(ROUTES_FILE, self.routes)

    def _remembered(self, key: str, id_value: str) -> list[str]:
        """مسارات محفوظة كقوالب مضبوطة على المُعرّف الحالي."""
        out = []
        for tmpl in self.routes.get(key, []):
            if "{id}" in tmpl:
                if id_value:
                    out.append(tmpl.format(id=id_value))
            else:
                # قوالب قديمة محفوظة بمسار كامل — تُستخدم فقط لو مطابقة
                if not id_value or str(id_value) in tmpl:
                    out.append(tmpl)
        return out

    # ------------------------- المستويات -------------------------
    def get_course_detail(self, course: dict) -> tuple[dict, str]:
        # 1) ربما الكورس نفسه يحتوي الفصول
        if extract_entities(course.get("raw", {}), "chapter"):
            return course["raw"], "embedded"
        paths = self._remembered("course_detail", course["id"])
        paths += [p.format(id=course["id"]) for p in COURSE_DETAIL_PATHS if course["id"]]
        body, path = self._try_paths(paths, sample_tag=f"course_{course['id']}")
        if body is None:
            raise EmbedNotFound(f"فشل قراءة تفاصيل الكورس: {course['title']}")
        self._remember("course_detail", path, course["id"])
        return body, path

    def get_chapters(self, course: dict) -> list[dict]:
        body, _ = self.get_course_detail(course)
        chapters = extract_entities(body, "chapter")
        if not chapters:
            raise EmbedNotFound(f"الكورس «{course['title']}» لا يحتوي فصولًا في الاستجابة.")
        return [normalize_entity(c) for c in chapters]

    def get_lessons(self, chapter: dict) -> list[dict]:
        if extract_entities(chapter.get("raw", {}), "lesson"):
            return [normalize_entity(x) for x in extract_entities(chapter["raw"], "lesson")]
        paths = self._remembered("chapter_detail", chapter["id"])
        paths += [p.format(id=chapter["id"]) for p in CHAPTER_DETAIL_PATHS if chapter["id"]]
        body, path = self._try_paths(paths, sample_tag=f"chapter_{chapter['id']}")
        if body is None:
            raise EmbedNotFound(f"فشل قراءة دروس الفصل: {chapter['title']}")
        self._remember("chapter_detail", path, chapter["id"])
        lessons = extract_entities(body, "lesson")
        if not lessons:
            raise EmbedNotFound(f"الفصل «{chapter['title']}» لا يحتوي دروسًا.")
        return [normalize_entity(x) for x in lessons]

    def get_activities(self, lesson: dict) -> list[dict]:
        if extract_entities(lesson.get("raw", {}), "activity"):
            return [normalize_entity(x) for x in extract_entities(lesson["raw"], "activity")]
        paths = self._remembered("lesson_detail", lesson["id"])
        paths += [p.format(id=lesson["id"]) for p in LESSON_DETAIL_PATHS if lesson["id"]]
        body, path = self._try_paths(paths, sample_tag=f"lesson_{lesson['id']}")
        if body is None:
            raise EmbedNotFound(f"فشل قراءة أنشطة الدرس: {lesson['title']}")
        self._remember("lesson_detail", path, lesson["id"])
        acts = extract_entities(body, "activity")
        if not acts:
            # بعض المنصات تسمّيها questions مباشرة
            acts = extract_entities(body, "question")
        if not acts:
            raise EmbedNotFound(f"الدرس «{lesson['title']}» لا يحتوي أنشطة.")
        return [normalize_entity(x) for x in acts]

    def get_activity_detail(self, activity: dict) -> dict:
        if extract_entities(activity.get("raw", {}), "question"):
            return activity["raw"]
        paths = self._remembered("activity_detail", activity["id"])
        paths += [p.format(id=activity["id"]) for p in ACTIVITY_DETAIL_PATHS if activity["id"]]
        body, path = self._try_paths(paths, sample_tag=f"act_{activity['id']}")
        if body is None:
            return activity.get("raw", {})
        self._remember("activity_detail", path, activity["id"])
        return body

    # ------------------------- التسليم -------------------------
    def submit_answer(self, activity: dict, payload: dict) -> tuple[bool, Any]:
        paths = self._remembered("submit", activity["id"])
        # مسارات مشتقة من مسار تفاصيل النشاط الحقيقي اللي اتسجل من المتصفح/HAR
        for detail in self._remembered("activity_detail", activity["id"]):
            for suffix in ("/submit", "/answer", "/submit-answer"):
                cand = detail.rstrip("/") + suffix
                if cand not in paths:
                    paths.append(cand)
        paths += [p.format(id=activity["id"]) for p in SUBMIT_PATHS if activity["id"]]
        for path in paths:
            for method in ("POST", "PUT", "PATCH"):
                try:
                    status, body = self.request(method, path, json_body=payload,
                                                sample_name=f"submit_{activity['id']}_{path}")
                except Blocked:
                    raise
                except QureoError:
                    continue
                if 200 <= status < 300:
                    self._remember("submit", path, activity["id"])
                    return True, body
                if status in (401, 403):
                    raise SessionExpired("الجلسة انتهت أثناء التسليم.")
        return False, None

    def close(self) -> None:
        try:
            self.session.close()
        except Exception:
            pass
