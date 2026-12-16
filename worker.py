"""العامل الخلفي (worker): يسحب الوظائف من الطابور وينفّذها بالخلفية.

- كلمة مرور الطالب لا تُحفظ في قاعدة البيانات: تبقى في الذاكرة فقط لحين تنفيذ
  الوظيفة (والوظائف غير المنفذة عند إعادة تشغيل السيرفر تُعتبر فاشلة ويُرجَع رصيدها).
- لا خصم مزدوج ولا إرجاع مزدوج (كلاهما محمي على مستوى SQL).
"""
from __future__ import annotations

import queue
import threading
import time
import traceback

import db
from answer_engine import AnswerEngine
from config import COST_PER_JOB, LOGS_DIR, MAX_WORKERS, REFUND_ON_FAIL, load_settings
from qureo import Blocked, LoginFailed, NotConfigured, QureoClient, QureoError, SessionExpired
from solver import STAGES, Solver

_queue: "queue.Queue[str]" = queue.Queue()
_passwords: dict[str, str] = {}
_started = False
_lock = threading.Lock()

FRIENDLY = {
    "not_configured": "رابط منصة QUREO غير مضبوط. اضبطه من إعدادات الاتصال.",
    "login_failed": "بيانات الدخول غير صحيحة (كود الطالب أو كلمة المرور).",
    "session_expired": "انتهت الجلسة أثناء التنفيذ. أعد المحاولة.",
    "blocked": "المنصة رافضة الطلبات حاليًا (حماية/حظر مؤقت). جرّب بعد قليل.",
    "shape_error": "شكل بيانات المنصة مختلف عن المعروف — راجع تقرير الاستكشاف.",
    "grade_undetermined": "تعذّر تحديد الصف بشكل مؤكد، تم إيقاف العملية بدل حل صف خاطئ.",
    "network": "تعذّر الاتصال بالمنصة. تحقق من الشبكة.",
    "stopped": "تم إيقاف العملية.",
}


def enqueue(job_id: str, password: str) -> None:
    _passwords[job_id] = password
    _queue.put(job_id)


def queue_size() -> int:
    return _queue.qsize()


def _log_line(text: str) -> None:
    try:
        with open(LOGS_DIR / "worker.log", "a", encoding="utf-8") as fh:
            fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {text}\n")
    except Exception:
        pass


def _make_emit(job_id: str):
    def emit(stage: str, message: str, percent: int | None = None,
             level: str = "info", payload: dict | None = None) -> None:
        if level == "item" and payload:
            db.add_item(
                job_id,
                course=payload.get("course", ""),
                chapter=payload.get("chapter", ""),
                lesson=payload.get("lesson", ""),
                activity=str(payload.get("activity", "")),
                title=payload.get("title", ""),
                status=payload.get("status", ""),
                detail=payload.get("detail", ""),
            )
            return
        if level == "debug":
            return
        db.add_event(job_id, message, stage=stage, level=level, payload=payload)
        fields: dict = {"stage": stage}
        if percent is not None:
            fields["percent"] = max(0, min(100, int(percent)))
        if message:
            fields["message"] = message
        db.update_job(job_id, **fields)

    return emit


def _run_job(job_id: str) -> None:
    job = db.get_job(job_id)
    if not job:
        return
    password = _passwords.pop(job_id, None)
    if not password:
        db.update_job(job_id, status="failed", error="انتهت صلاحية بيانات الدخول لهذه الوظيفة.",
                      finished_at=int(time.time()), stage="error")
        db.add_event(job_id, "فشل: بيانات الدخول غير متاحة (أعد المحاولة).", stage="error", level="error")
        db.refund_job(job_id)
        return

    db.update_job(job_id, status="running", started_at=int(time.time()), stage="login", percent=1)
    db.add_event(job_id, "بدأ التنفيذ.", stage="login")

    settings = load_settings()
    client = None
    solved = 0
    try:
        if settings.get("browser_mode") and settings.get("base_url"):
            emit = _make_emit(job_id)
            emit("login", "جاري فتح متصفح حقيقي وتسجيل الدخول على المنصة...", 3)
            try:
                import browser_engine
                rep = browser_engine.record_login(
                    settings["base_url"], job["student_code"], password,
                    headless=bool(settings.get("browser_headless", True)))
                if rep.get("ok"):
                    emit("login", "تم الدخول من المتصفح الحقيقي وحفظ الجلسة والمسارات.", 6)
                else:
                    emit("login", "المتصفح مالوش نجاح مؤكد — هنكمل بالطريقة العادية.", 6,
                         level="warn")
            except Exception as exc:  # noqa: BLE001
                _log_line(f"{job_id} browser mode skipped: {exc}")
                emit("login", "وضع المتصفح مش متاح دلوقتي — هنكمل بالطريقة العادية.", 6,
                     level="warn")

        client = QureoClient(settings=settings, job_id=job_id)
        engine = AnswerEngine()
        solver = Solver(
            client, engine, job["grade"],
            emit=_make_emit(job_id),
            should_stop=lambda: db.is_stopping(job_id),
        )
        stats = solver.run(job["student_code"], password)
        solved = stats.get("activities_solved", 0)
        import json
        db.update_job(
            job_id, status="done", stage="done", percent=100,
            solved=solved, total=stats.get("activities_total", 0),
            message=f"تم الحل: {solved} نشاط من {stats.get('activities_total', 0)}",
            summary=json.dumps(stats, ensure_ascii=False)[:20000],
            finished_at=int(time.time()),
        )
        db.add_event(job_id, f"اكتملت العملية: {solved} نشاط محلول.", stage="done", payload=stats)
    except QureoError as exc:
        _fail(job_id, job, exc.kind, getattr(exc, "message", str(exc)), exc)
    except Exception as exc:  # noqa: BLE001
        _log_line(f"{job_id} unexpected: {exc}\n{traceback.format_exc()}")
        _fail(job_id, job, "error", "خطأ غير متوقع أثناء التنفيذ (التفاصيل في السجلات).", exc)
    finally:
        if client is not None:
            client.close()


def _fail(job_id: str, job, kind: str, message: str, exc: Exception) -> None:
    friendly = FRIENDLY.get(kind, message)
    status = "stopped" if kind == "stopped" else "failed"
    db.update_job(job_id, status=status, stage="error", error=friendly,
                  message=friendly, finished_at=int(time.time()))
    db.add_event(job_id, friendly, stage="error", level="error",
                 payload={"kind": kind, "detail": (getattr(exc, "detail", None) or "")[:2000]})
    _log_line(f"{job_id} {kind}: {message} | detail={getattr(exc, 'detail', '')}")
    if REFUND_ON_FAIL:
        db.refund_job(job_id)


def _loop() -> None:
    while True:
        job_id = _queue.get()
        try:
            _run_job(job_id)
        except Exception as exc:  # noqa: BLE001
            _log_line(f"worker crash {job_id}: {exc}")
        finally:
            _queue.task_done()


def start_workers(count: int | None = None) -> None:
    global _started
    with _lock:
        if _started:
            return
        _started = True
    n = count or max(1, MAX_WORKERS)
    for i in range(n):
        t = threading.Thread(target=_loop, name=f"qureo-worker-{i}", daemon=True)
        t.start()
    _log_line(f"started {n} worker(s)")
