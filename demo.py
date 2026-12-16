"""تشغيل تجريبي كامل بدون أي إعداد: منصة QUREO تجريبية + الموقع.

    python demo.py

بعد كده افتح http://127.0.0.1:5000
  - اعمل حساب على الموقع
  - الصف: أولى ثانوي · الكود: S1001 · كلمة المرور: 1234
  - (أو ثانية ثانوي: S2001 / 1234)
والمحرك هيدخل ويقرأ الكورسات ويحل اللي يقدر عليه فعلًا.

ده إثبات إن المسار كامل شغّال (دخول → كورسات → فصول → دروس → أنشطة → تسليم → تقدّم).
عشان تربطه بالمنصة الحقيقية: صفحة «إعداد الاتصال» → استيراد HAR من متصفحك.
"""
from __future__ import annotations

import threading

from werkzeug.serving import make_server

import mock_qureo
from config import save_settings

MOCK_PORT = 8099
WEB_PORT = 5000


def main() -> None:
    server = make_server("127.0.0.1", MOCK_PORT, mock_qureo.app)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"[*] منصة تجريبية على http://127.0.0.1:{MOCK_PORT}")

    save_settings({"base_url": f"http://127.0.0.1:{MOCK_PORT}",
                   "delay_between_requests": 0})

    import app as web
    print(f"[*] الموقع على http://127.0.0.1:{WEB_PORT}")
    print("    حساب تجريبي: S1001 / 1234 (أولى ثانوي) — S2001 / 1234 (ثانية ثانوي)")
    web.app.run(host="127.0.0.1", port=WEB_PORT, debug=False, threaded=True)


if __name__ == "__main__":
    main()
