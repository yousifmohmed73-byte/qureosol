"""QUREO SOLVER — تطبيق الويب (Flask).

الصفحات:
  /            → تحويل حسب الحالة
  /register    → إنشاء حساب على الموقع
  /login       → دخول الموقع
  /dashboard   → اختيار الصف + كود الطالب + كلمة المرور + «ابدأ الحل»
  /job/<id>    → متابعة التنفيذ لحظيًا

واجهات JSON: /api/start, /api/job/<id>, /api/stop/<id>, /api/settings
"""
from __future__ import annotations

import json
import time

from flask import (Flask, abort, jsonify, redirect, render_template, request,
                   session, url_for)

import config
import db
import worker
from answer_engine import AnswerEngine
from config import (ANSWERS_FILE, COST_PER_JOB, LOGIN_ROUTES_FILE,
                    MAX_ACTIVE_JOBS_PER_USER, REFUND_ON_FAIL, ROUTES_FILE,
                    SESSION_FILE, load_json, load_settings, save_json,
                    save_settings)
from solver import GRADE_LABELS, STAGES

app = Flask(__name__)
app.secret_key = config.SECRET_KEY
app.config["JSON_AS_ASCII"] = False

db.init_db()
db.reset_stale_jobs()
worker.start_workers()


# --------------------------------------------------------------------------
def current_user():
    uid = session.get("uid")
    return db.get_user(uid) if uid else None


def require_user():
    user = current_user()
    if not user:
        abort(redirect(url_for("login")))
    return user


@app.context_processor
def inject_globals():
    return {"GRADE_LABELS": GRADE_LABELS, "STAGES": STAGES, "cost": COST_PER_JOB}


@app.template_filter("datetimeformat")
def datetimeformat(ts):
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(int(ts)))
    except (TypeError, ValueError):
        return "-"


# --------------------------------------------------------------------------
@app.get("/")
def index():
    return redirect(url_for("dashboard") if current_user() else url_for("login"))


@app.route("/register", methods=["GET", "POST"])
def register():
    error = None
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        if len(username) < 3:
            error = "اسم المستخدم لازم 3 حروف على الأقل."
        elif len(password) < 6:
            error = "كلمة المرور لازم 6 حروف على الأقل."
        else:
            uid = db.create_user(username, password, credits=20)
            if uid is None:
                error = "اسم المستخدم مستخدم بالفعل."
            else:
                session["uid"] = uid
                return redirect(url_for("dashboard"))
    return render_template("register.html", error=error)


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        row = db.verify_user(username, password)
        if row:
            session["uid"] = row["id"]
            return redirect(url_for("dashboard"))
        error = "بيانات الدخول غير صحيحة."
    return render_template("login.html", error=error)


@app.get("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# --------------------------------------------------------------------------
@app.get("/dashboard")
def dashboard():
    user = current_user()
    if not user:
        return redirect(url_for("login"))
    settings = load_settings()
    engine = AnswerEngine()
    return render_template(
        "dashboard.html",
        user=user,
        jobs=db.user_jobs(user["id"]),
        settings=settings,
        bank=engine.stats(),
        active=db.active_jobs(user["id"]),
    )


@app.post("/api/settings")
def api_settings():
    user = current_user()
    if not user:
        return jsonify({"ok": False, "error": "غير مسجل"}), 401
    patch = request.get_json(silent=True) or {}
    clean = {}
    if "base_url" in patch:
        clean["base_url"] = str(patch["base_url"]).strip().rstrip("/")
    if "timeout" in patch:
        try:
            clean["timeout"] = max(5, min(120, int(patch["timeout"])))
        except (TypeError, ValueError):
            pass
    if "delay_between_requests" in patch:
        try:
            clean["delay_between_requests"] = max(0, min(5, float(patch["delay_between_requests"])))
        except (TypeError, ValueError):
            pass
    if "save_samples" in patch:
        clean["save_samples"] = bool(patch["save_samples"])
    if "login_routes" in patch and isinstance(patch["login_routes"], list):
        clean["login_routes"] = patch["login_routes"]
    data = save_settings(clean)
    return jsonify({"ok": True, "settings": data})


@app.post("/api/start")
def api_start():
    user = current_user()
    if not user:
        return jsonify({"ok": False, "error": "غير مسجل"}), 401

    body = request.get_json(silent=True) or request.form
    grade = str(body.get("grade") or "").strip()
    code = str(body.get("code") or "").strip()
    password = str(body.get("password") or "")

    if grade not in ("1", "2"):
        return jsonify({"ok": False, "error": "اختر الصف: أولى ثانوي أو ثانية ثانوي."}), 400
    if not code or not password:
        return jsonify({"ok": False, "error": "اكتب كود الطالب وكلمة المرور."}), 400

    if db.active_jobs(user["id"]) >= MAX_ACTIVE_JOBS_PER_USER:
        return jsonify({"ok": False, "error": "عندك عمليات شغالة بالفعل — استنى تخلص أو أوقفها."}), 429

    if not config.load_settings().get("base_url"):
        return jsonify({"ok": False, "error": "رابط منصة QUREO غير مضبوط. اضبطه من إعدادات الاتصال."}), 400

    if not db.charge_credits(user["id"], COST_PER_JOB):
        return jsonify({
            "ok": False,
            "error": f"رصيدك مش كفاية (المطلوب {COST_PER_JOB} نقطة).",
            "credits": user["credits"],
        }), 402

    job_id = db.create_job(user["id"], grade, code, COST_PER_JOB)
    db.set_user_grade(user["id"], grade)
    db.add_event(job_id, "تم استلام العملية ووضعها في الطابور.", stage="queued")
    worker.enqueue(job_id, password)
    return jsonify({"ok": True, "job_id": job_id, "charged": COST_PER_JOB,
                    "url": url_for("job_page", job_id=job_id)})


@app.get("/api/job/<job_id>")
def api_job(job_id):
    user = current_user()
    if not user:
        return jsonify({"ok": False, "error": "غير مسجل"}), 401
    job = db.get_job(job_id)
    if not job or job["user_id"] != user["id"]:
        return jsonify({"ok": False, "error": "العملية غير موجودة"}), 404

    after = request.args.get("after", type=int, default=0)
    events = db.job_events(job_id, after_id=after)
    items = db.job_items(job_id) if request.args.get("items") == "1" else []
    return jsonify({
        "ok": True,
        "job": {
            "id": job["id"], "status": job["status"], "stage": job["stage"],
            "stage_label": STAGES.get(job["stage"], job["stage"]),
            "percent": job["percent"], "message": job["message"], "error": job["error"],
            "solved": job["solved"], "total": job["total"], "refunded": bool(job["refunded"]),
            "grade": GRADE_LABELS.get(job["grade"], job["grade"]),
            "summary": json.loads(job["summary"]) if job["summary"] else None,
        },
        "events": [
            {"id": e["id"], "level": e["level"], "message": e["message"],
             "stage": e["stage"], "ts": e["ts"]}
            for e in events
        ],
        "items": [
            {"course": i["course"], "chapter": i["chapter"], "lesson": i["lesson"],
             "title": i["title"], "status": i["status"], "detail": i["detail"]}
            for i in items
        ],
    })


@app.post("/api/stop/<job_id>")
def api_stop(job_id):
    user = current_user()
    if not user:
        return jsonify({"ok": False, "error": "غير مسجل"}), 401
    job = db.get_job(job_id)
    if not job or job["user_id"] != user["id"]:
        return jsonify({"ok": False, "error": "العملية غير موجودة"}), 404
    db.stop_job(job_id)
    db.add_event(job_id, "تم طلب الإيقاف.", stage=job["stage"] or "solving", level="warn")
    return jsonify({"ok": True})


@app.get("/job/<job_id>")
def job_page(job_id):
    user = current_user()
    if not user:
        return redirect(url_for("login"))
    job = db.get_job(job_id)
    if not job or job["user_id"] != user["id"]:
        abort(404)
    return render_template("job.html", job=job, user=user)


@app.route("/connect", methods=["GET", "POST"])
def connect():
    """استيراد HAR من المتصفح → تثبيت مسارات المنصة الحقيقية (بدون تخمين)."""
    user = current_user()
    if not user:
        return redirect(url_for("login"))
    error = None
    report = None
    applied = None
    if request.method == "POST":
        f = request.files.get("har")
        if not f or not f.filename:
            error = "اختار ملف HAR الأول."
        else:
            try:
                raw = f.read().decode("utf-8", errors="replace")
                har = json.loads(raw)
            except Exception:
                har = None
                error = "الملف مش HAR صالح — صدّره تاني من المتصفح (F12 → Network → تصدير HAR)."
            if har is not None:
                import har_import
                report = har_import.analyze(har)
                if request.form.get("apply") == "1":
                    applied = har_import.apply(report)
    routes = load_json(ROUTES_FILE, {}) or {}
    login_routes = load_json(LOGIN_ROUTES_FILE, []) or []
    has_session = SESSION_FILE.exists()
    return render_template("connect.html", user=user, error=error, report=report,
                           applied=applied, routes=routes, login_routes=login_routes,
                           has_session=has_session, settings=load_settings())


@app.post("/api/connect/test")
def api_connect_test():
    """اختبار اتصال حقيقي: دخول + قراءة كورسات، ويرجّع تقريرًا مختصرًا."""
    user = current_user()
    if not user:
        return jsonify({"ok": False, "error": "غير مسجل"}), 401
    body = request.get_json(silent=True) or {}
    code = str(body.get("code") or "").strip()
    password = str(body.get("password") or "")
    if not code or not password:
        return jsonify({"ok": False, "error": "اكتب كود الطالب وكلمة المرور."}), 400
    from qureo import QureoClient, QureoError
    try:
        client = QureoClient(settings=load_settings(), save_samples=True)
        account = client.login(code, password)
        courses = client.get_courses()
        client.close()
        return jsonify({
            "ok": True,
            "user": account.get("user") or {},
            "route": account.get("route") or {},
            "reused_session": bool(account.get("reused_session")),
            "courses": [{"id": c["id"], "title": c["title"]} for c in courses[:60]],
            "courses_count": len(courses),
        })
    except QureoError as exc:
        return jsonify({"ok": False, "error": str(exc),
                        "kind": getattr(exc, "kind", "error")}), 400
    except Exception:
        return jsonify({"ok": False, "error": "تعذّر الاتصال بالمنصة."}), 500


@app.post("/api/answers/add")
def api_answers_add():
    """إضافة إجابة يدوية لبنك الإجابات (بمُعرّف النشاط)."""
    user = current_user()
    if not user:
        return jsonify({"ok": False, "error": "غير مسجل"}), 401
    body = request.get_json(silent=True) or {}
    activity_id = str(body.get("activity_id") or "").strip()
    value = body.get("value")
    if not activity_id or value in (None, ""):
        return jsonify({"ok": False, "error": "اكتب مُعرّف النشاط والإجابة."}), 400
    engine = AnswerEngine()
    engine.bank["by_activity"][activity_id] = {
        "value": value, "kind": str(body.get("kind") or "raw"), "prompt": "",
        "options": [], "source": "manual",
    }
    save_json(ANSWERS_FILE, engine.bank)
    return jsonify({"ok": True, "count": len(engine.bank["by_activity"])})


@app.get("/answers")
def answers_page():
    user = current_user()
    if not user:
        return redirect(url_for("login"))
    engine = AnswerEngine()
    return render_template("answers.html", user=user, bank=engine.bank, stats=engine.stats())


@app.errorhandler(404)
def not_found(_):
    return render_template("404.html"), 404


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
