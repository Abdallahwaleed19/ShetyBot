"""
web/routes.py — API + HTML routes
"""
import os
import sys
import io
import asyncio
import logging
import httpx
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional, Dict, Any

from fastapi import APIRouter, Form, File, UploadFile, HTTPException, Request, Query, Depends
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse, StreamingResponse
from fastapi.templating import Jinja2Templates

logger = logging.getLogger(__name__)

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from db.worker_client import (
    create_report,
    get_report,
    search_by_national_id,
    upload_logo,
    hide_report_in_worker,
    restore_report_in_worker,
)
from db.database import (
    get_session,
    get_or_create_user,
    get_all_users,
    get_all_users_sync,
    check_subscription,
    check_subscription_sync,
    renew_subscription,
    renew_subscription_sync,
    create_verification_code,
    create_verification_code_sync,
    verify_code,
    verify_code_sync,
    get_user_reports,
    verify_report_ownership,
    record_report_ownership,
    record_report_ownership_sync,
    get_user_by_identifier_sync,
    create_new_user_sync,
    register_user_request_sync,
    approve_user_registration_sync,
    reject_user_registration_sync,
    suspend_user_sync,
    activate_user_sync,
    get_pending_registrations_sync,
    get_system_stats_sync,
    get_audit_logs_sync,
    get_latest_code_for_user_sync,
    save_report_full_sync,
    get_all_saved_reports_sync,
    get_trash_reports_sync,
    get_user_all_saved_reports_sync,
    get_single_saved_report_sync,
    soft_delete_report_sync,
    restore_report_sync,
    permanent_delete_report_sync,
    permanent_delete_user_sync,
    update_saved_report_sync,
    soft_delete_user_sync,
    restore_user_sync,
    log_audit,
    record_user_activity_sync,
    get_currently_active_users_sync,
    ADMIN_TELEGRAM_ID,
    ADMIN_EMAIL,
    ADMIN_USERNAME,
    OTP_TTL_SECONDS,
)
import hashlib
from db.models import User
from config import BASE_DIR, UPLOADS_DIR, REPORTS_DIR, ADMIN_USERNAMES, SUPPORT_ADMIN, SUPERVISOR_USERNAME
from web.form_logic import inclusive_duration
from services.email_service import (
    send_admin_new_registration_notification,
    send_user_otp_email,
)


def extract_report_payload(row: dict) -> dict:
    if not row:
        return {}
    if row.get('data_json'):
        try:
            import json
            d = json.loads(row['data_json'])
            if isinstance(d, dict) and d.get('service_code'):
                return d
        except Exception:
            pass
    return {
        'service_code': str(row.get('service_code') or ''),
        'national_id': str(row.get('national_id') or ''),
        'patient_name_ar': str(row.get('patient_name_ar') or ''),
        'patient_name_en': str(row.get('patient_name_en') or ''),
        'nationality': str(row.get('nationality') or 'السعودية'),
        'nationality_en': str(row.get('nationality_en') or 'Saudi Arabia'),
        'employer': str(row.get('employer') or ''),
        'employer_en': str(row.get('employer_en') or ''),
        'practitioner_name_ar': str(row.get('practitioner_name_ar') or 'محمد عبدالله الشراري'),
        'practitioner_name_en': str(row.get('practitioner_name_en') or 'MOHAMMED ABDULLAH AL-SHARARI'),
        'job_title_ar': str(row.get('job_title_ar') or 'طبيب عام'),
        'job_title_en': str(row.get('job_title_en') or 'General'),
        'hospital_name_ar': str(row.get('hospital_name_ar') or ''),
        'hospital_name_en': str(row.get('hospital_name_en') or ''),
        'hospital_type': str(row.get('hospital_type') or 'government'),
        'report_type': str(row.get('report_type') or 'GSL'),
        'admission_date': str(row.get('admission_date') or ''),
        'discharge_date': str(row.get('discharge_date') or ''),
        'leave_duration_days': str(row.get('leave_duration_days') or '1'),
        'issue_date': str(row.get('issue_date') or ''),
        'report_time': str(row.get('report_time') or ''),
        'logo_url': str(row.get('logo_url') or ''),
        'pdf_url': str(row.get('pdf_url') or ''),
        'telegram_user_id': str(row.get('telegram_user_id') or '0'),
        'user_id': int(row.get('user_id') or 0),
    }


router    = APIRouter()
templates = Jinja2Templates(directory=str(BASE_DIR / "web" / "templates"))


# ── Dependency: Get current user (Token / Username / Telegram) ───────────────
def _make_token(user_id: int) -> str:
    salt = "sehty_salt_99"
    sig = hashlib.sha256(f"{user_id}:{salt}".encode()).hexdigest()[:16]
    return f"{user_id}:{sig}"


def _verify_token(token: str) -> Optional[int]:
    try:
        parts = str(token).split(":")
        if len(parts) != 2:
            return None
        uid = int(parts[0])
        salt = "sehty_salt_99"
        expected = hashlib.sha256(f"{uid}:{salt}".encode()).hexdigest()[:16]
        if parts[1] == expected:
            return uid
    except Exception:
        pass
    return None


def is_admin_request(user: Optional[User], request: Request) -> bool:
    """Check if the current request is authenticated as admin."""
    admin_key = request.query_params.get("key") or request.headers.get("x-admin-key")
    configured_key = os.getenv("ADMIN_KEY", "admin123").strip()
    if admin_key and admin_key.strip() == configured_key:
        return True
    if not user:
        return False
    if getattr(user, "role", None) == "admin":
        return True
    tg_id = str(getattr(user, "telegram_user_id", "")).strip()
    if tg_id and tg_id == ADMIN_TELEGRAM_ID:
        return True
    un = str(getattr(user, "username", "")).lstrip("@").strip().lower()
    if un and (un == ADMIN_USERNAME.lower() or un in [a.lower() for a in ADMIN_USERNAMES]):
        return True
    return False


async def send_telegram_message_safe(chat_id: str, html_text: str, reply_markup: Optional[dict] = None):
    """Safely deliver a Telegram message without raising exceptions."""
    bot_token = os.getenv("BOT_TOKEN", "").strip()
    if not bot_token or not chat_id or str(chat_id) in ("0", "-1"):
        return
    try:
        payload = {"chat_id": str(chat_id), "text": html_text, "parse_mode": "HTML"}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=2.5)) as client:
            resp = await client.post(
                f"https://api.telegram.org/bot{bot_token}/sendMessage",
                json=payload
            )
            if resp.status_code != 200:
                logger.warning(f"Telegram notification to {chat_id} returned {resp.status_code}: {resp.text}")
                if reply_markup:
                    fallback_payload = {"chat_id": str(chat_id), "text": html_text, "parse_mode": "HTML"}
                    await client.post(f"https://api.telegram.org/bot{bot_token}/sendMessage", json=fallback_payload)
    except Exception as e:
        logger.warning(f"Telegram notification to {chat_id} failed: {e}")


async def get_current_user(request: Request) -> User:
    """Get current user from auth token header/query, username query, or Telegram WebApp"""
    # 1. Try token from header or query
    token = request.headers.get("x-auth-token") or request.query_params.get("token")
    if not token and request.headers.get("authorization", "").startswith("Bearer "):
        token = request.headers.get("authorization")[7:].strip()

    if token:
        uid = _verify_token(token)
        if uid:
            u_rec = get_user_by_identifier_sync(str(uid))
            if u_rec:
                record_user_activity_sync(user_id=u_rec.id, telegram_user_id=u_rec.telegram_user_id)
                return User(
                    id=u_rec.id,
                    telegram_user_id=u_rec.telegram_user_id,
                    username=u_rec.username,
                    role=u_rec.role,
                    subscription_start=u_rec.subscription_start,
                    subscription_end=u_rec.subscription_end,
                    is_active=u_rec.is_active,
                )

    # 2. Try username from header or query
    username = (
        request.headers.get("x-username")
        or request.query_params.get("u")
        or request.query_params.get("username")
    )
    if username:
        u_rec = get_user_by_identifier_sync(username)
        if u_rec:
            record_user_activity_sync(user_id=u_rec.id, telegram_user_id=u_rec.telegram_user_id)
            return User(
                id=u_rec.id,
                telegram_user_id=u_rec.telegram_user_id,
                username=u_rec.username,
                role=u_rec.role,
                subscription_start=u_rec.subscription_start,
                subscription_end=u_rec.subscription_end,
                is_active=u_rec.is_active,
            )

    # 3. Fallback to Telegram WebApp user
    telegram_user_id = (
        request.headers.get("x-telegram-user-id")
        or request.query_params.get("telegram_user_id")
        or "0"
    ).strip()
    u_rec = get_user_by_identifier_sync(telegram_user_id)
    if u_rec:
        record_user_activity_sync(user_id=u_rec.id, telegram_user_id=u_rec.telegram_user_id)
        return User(
            id=u_rec.id,
            telegram_user_id=u_rec.telegram_user_id,
            username=u_rec.username,
            role=u_rec.role,
            subscription_start=u_rec.subscription_start,
            subscription_end=u_rec.subscription_end,
            is_active=u_rec.is_active,
        )

    # 4. Fallback to admin if matching
    if str(telegram_user_id).strip() == ADMIN_TELEGRAM_ID:
        u_rec = get_user_by_identifier_sync(ADMIN_TELEGRAM_ID)
        if u_rec:
            return User(
                id=u_rec.id,
                telegram_user_id=u_rec.telegram_user_id,
                username=u_rec.username,
                role=u_rec.role,
                subscription_start=u_rec.subscription_start,
                subscription_end=u_rec.subscription_end,
                is_active=u_rec.is_active,
            )

    # Default fallback user
    return User(
        id=0,
        telegram_user_id=str(telegram_user_id),
        username="guest",
        role="guest",
        subscription_start=None,
        subscription_end=None,
        is_active=False,
    )


# ── WebApp Form ────────────────────────────────────────────────────────────────
@router.get("/form", response_class=HTMLResponse, summary="Telegram WebApp 3-page form")
async def form_page(request: Request):
    try:
        import zoneinfo
        tz = zoneinfo.ZoneInfo("Asia/Riyadh")
        now_sa = datetime.now(tz)
    except Exception:
        now_sa = datetime.utcnow() + timedelta(hours=3)

    today_str = now_sa.strftime("%Y-%m-%d")
    tomorrow_str = (now_sa + timedelta(days=1)).strftime("%Y-%m-%d")
    today_disp = now_sa.strftime("%d-%m-%Y")
    tomorrow_disp = (now_sa + timedelta(days=1)).strftime("%d-%m-%Y")
    time_str = now_sa.strftime("%H:%M")
    ampm_str = "AM" if now_sa.hour < 12 else "PM"

    context = {
        "today_str": today_str,
        "tomorrow_str": tomorrow_str,
        "today_disp": today_disp,
        "tomorrow_disp": tomorrow_disp,
        "time_str": time_str,
        "ampm_str": ampm_str,
    }
    resp = templates.TemplateResponse(request, "form.html", context)
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


# ── Submit Report API ──────────────────────────────────────────────────────────
@router.post("/api/submit-report", summary="Receive form data, save via Worker, generate PDF")
async def submit_report(
    request: Request,
    current_user: User = Depends(get_current_user),
    # Page 1
    service_code:         str = Form(...),
    report_type:          str = Form("GSL"),
    admission_date:       str = Form(...),
    discharge_date:       str = Form(...),
    leave_duration_days:  str = Form("1"),
    issue_date:           str = Form(""),
    report_time:          str = Form(""),
    include_barcode:      str = Form("0"),
    # Page 2
    national_id:          str = Form(...),
    patient_name_ar:      str = Form(...),
    patient_name_en:      str = Form(""),
    nationality:          str = Form("السعودية"),
    nationality_en:       str = Form("Saudi Arabia"),
    employer:             str = Form(""),
    employer_en:          str = Form(""),
    # Page 3
    practitioner_name_ar: str = Form("محمد عبدالله الشراري"),
    practitioner_name_en: str = Form("MOHAMMED ABDULLAH AL-SHARARI"),
    job_title_ar:         str = Form("طبيب عام"),
    job_title_en:         str = Form("General"),
    hospital_name_ar:     str = Form(""),
    hospital_name_en:     str = Form(""),
    hospital_type:        str = Form("government"),
    logo: Optional[UploadFile] = File(None),
    telegram_user_id:     str = Form("0"),
    username:             str = Form(""),
):
    try:
        # Check subscription for non-admin users
        is_admin_req = is_admin_request(current_user, request)
        if not is_admin_req and current_user.role != "admin" and str(current_user.telegram_user_id) not in (ADMIN_TELEGRAM_ID, "8733335095") and str(current_user.username or "").lower() not in [u.lower() for u in ADMIN_USERNAMES]:
            if current_user.id > 0:
                sub_status = check_subscription_sync(current_user.id)
                if not sub_status["active"]:
                    return JSONResponse({
                        "success": False,
                        "error": sub_status["message"],
                        "subscription_expired": True
                    })

        # Arabia Standard Time (UTC+3) for fallback timestamps
        now_dt = datetime.now(timezone(timedelta(hours=3)))

        # Parse helper
        def pd(s):
            for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
                try:
                    return datetime.strptime(s.strip(), fmt).date()
                except Exception:
                    pass
            return None

        adm = pd(admission_date)
        dis = pd(discharge_date)
        if not adm or not dis:
            return JSONResponse({"success": False, "error": "تاريخ غير صحيح"})
        if dis < adm:
            return JSONResponse({"success": False, "error": "تاريخ الخروج يجب ألا يسبق تاريخ الدخول"})
        if report_type not in {"GSL", "PSL"}:
            return JSONResponse({"success": False, "error": "نوع التقرير غير صالح"})

        # Issue date: use form value if valid, else server date
        iss = pd(issue_date) if issue_date.strip() else None
        if not iss:
            iss = now_dt.date()

        # Issue time: use form value if valid (HH:MM), else server time
        rt = None
        if report_time.strip():
            try:
                rt_parsed = datetime.strptime(report_time.strip(), "%H:%M")
                rt = rt_parsed.time()
            except Exception:
                pass
        if rt is None:
            rt = now_dt.time().replace(second=0, microsecond=0)

        # Leave duration
        # Leave duration: respect manual form duration if provided (> 0), otherwise calculate inclusive duration
        dur_from_form = str(leave_duration_days).strip() if leave_duration_days else ''
        if dur_from_form and dur_from_form.isdigit() and int(dur_from_form) > 0:
            dur = int(dur_from_form)
        else:
            dur = inclusive_duration(adm, dis)
        if not practitioner_name_ar or not practitioner_name_ar.strip():
            practitioner_name_ar = "محمد عبدالله الشراري"
        if not practitioner_name_en or not practitioner_name_en.strip():
            practitioner_name_en = "MOHAMMED ABDULLAH AL-SHARARI"
        if not job_title_ar or not job_title_ar.strip():
            job_title_ar = "طبيب عام"
        if not nationality or not nationality.strip():
            nationality = "السعودية"
        if not nationality_en or not nationality_en.strip():
            nationality_en = "Saudi Arabia"
        if not job_title_en or not job_title_en.strip():
            job_title_en = "General"
        with_barcode = (include_barcode.strip() == "1")

        # Save uploaded logo locally for immediate PDF generation
        logo_url = None
        logo_local_path = None
        logo_file_bytes = None
        logo_content_type = None
        logo_unique_name = None
        if logo and logo.filename:
            ext = Path(logo.filename).suffix or ".jpg"
            logo_unique_name = f"logo_{service_code}{ext}"
            logo_file_bytes = await logo.read()

            local_path = UPLOADS_DIR / logo_unique_name
            local_path.write_bytes(logo_file_bytes)
            logo_local_path = str(local_path)
            logo_content_type = logo.content_type or "image/jpeg"

        # Hijri conversion helper
        def _hijri(d):
            try:
                from hijri_converter import convert
                h = convert.Gregorian(d.year, d.month, d.day).to_hijri()
                return f"{h.day:02d}-{h.month:02d}-{h.year}"
            except Exception:
                return str(d)

        def _fmt(d):
            return d.strftime("%d-%m-%Y") if d else ""

        # Build PDF data dict
        pdf_data = {
            "leave_id":                  service_code,
            "national_id":               national_id,
            "patient_name_ar":           patient_name_ar,
            "patient_name_en":           patient_name_en,
            "nationality":               nationality,
            "nationality_en":            nationality_en,
            "employer":                  employer,
            "employer_en":               employer_en,
            "report_type":               report_type,
            "admission_date_gregorian":  _fmt(adm),
            "admission_date_hijri":      _hijri(adm),
            "discharge_date_gregorian":  _fmt(dis),
            "discharge_date_hijri":      _hijri(dis),
            "leave_duration_days":       dur,
            "issue_date_gregorian":      _fmt(iss),
            "issue_date_hijri":          _hijri(iss),
            "issue_date_long":           f"{iss.strftime('%A')} ,{iss.day} {iss.strftime('%B %Y')}",
            "issue_time":                rt.strftime("%I:%M %p").lstrip("0"),
            "practitioner_name_ar":      practitioner_name_ar,
            "practitioner_name_en":      practitioner_name_en,
            "practitioner_position_ar":  job_title_ar,
            "practitioner_position_en":  job_title_en,
            "hospital_name_ar":          hospital_name_ar,
            "hospital_name_en":          hospital_name_en,
            "hospital_type":             hospital_type,
            "hospital_logo_path":        logo_local_path,
            "include_barcode":           with_barcode,
        }

        # Generate PDF asynchronously in memory buffer & persist to reports
        from pdf.generator import generate_pdf_bytes
        pdf_bytes = await asyncio.to_thread(generate_pdf_bytes, pdf_data)
        pdf_path = REPORTS_DIR / f"{service_code}.pdf"
        pdf_path.write_bytes(pdf_bytes)

        # Deliver PDF directly to user's Telegram chat so it appears immediately
        target_chat = str(telegram_user_id or "").strip()
        if target_chat in ("0", "", "None") and current_user.telegram_user_id:
            target_chat = str(current_user.telegram_user_id).strip()

        if target_chat and target_chat not in ("0", "-1", "None"):
            async def _deliver_pdf_to_telegram(chat_id_to_send, file_path_str, s_code, p_name, nat_id, hosp_name, d_days):
                bot_token = os.getenv("BOT_TOKEN", "").strip()
                if not bot_token:
                    return
                caption = (
                    f"📄 <b>تم إصدار التقرير الطبي بنجاح!</b>\n\n"
                    f"👤 <b>اسم المريض:</b> {p_name}\n"
                    f"🆔 <b>رقم الهوية:</b> <code>{nat_id}</code>\n"
                    f"🔑 <b>رمز الخدمة:</b> <code>{s_code}</code>"
                )
                import json
                webapp_base = (os.getenv("WEBAPP_URL") or "https://sehtybot.fly.dev").rstrip("/")
                new_form_url = f"{webapp_base}/form?telegram_user_id={chat_id_to_send}"
                records_url = f"{webapp_base}/records?telegram_user_id={chat_id_to_send}"

                reply_markup = {
                    "inline_keyboard": [
                        [
                            {"text": "📝 تقديم تقرير جديد", "web_app": {"url": new_form_url}},
                            {"text": "📋 البيانات السابقة", "web_app": {"url": records_url}}
                        ]
                    ]
                }
                chat_keyboard = {
                    "keyboard": [
                        [
                            {"text": "📝 تقديم تقرير جديد", "web_app": {"url": new_form_url}},
                            {"text": "📋 البيانات السابقة", "web_app": {"url": records_url}}
                        ]
                    ],
                    "resize_keyboard": True
                }
                try:
                    async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=5.0)) as client:
                        with open(file_path_str, "rb") as f:
                            files = {"document": (f"SickLeave_{s_code}.pdf", f, "application/pdf")}
                            data = {
                                "chat_id": str(chat_id_to_send),
                                "caption": caption,
                                "parse_mode": "HTML",
                                "reply_markup": json.dumps(reply_markup)
                            }
                            resp = await client.post(
                                f"https://api.telegram.org/bot{bot_token}/sendDocument",
                                data=data,
                                files=files
                            )
                            if resp.status_code == 200:
                                logger.info(f"Successfully delivered PDF to Telegram chat {chat_id_to_send}")
                                try:
                                    await client.post(
                                        f"https://api.telegram.org/bot{bot_token}/sendMessage",
                                        json={
                                            "chat_id": str(chat_id_to_send),
                                            "text": "👇 <b>القائمة الرئيسية:</b>\nيمكنك استخدام الأزرار أدناه لتقديم تقرير جديد أو عرض البيانات السابقة:",
                                            "parse_mode": "HTML",
                                            "reply_markup": chat_keyboard
                                        }
                                    )
                                except Exception as e_kb:
                                    logger.warning(f"Failed to update chat keyboard: {e_kb}")
                            else:
                                logger.warning(f"Telegram sendDocument error: {resp.status_code} - {resp.text}")
                except Exception as e:
                    logger.warning(f"Failed to deliver PDF to Telegram chat {chat_id_to_send}: {e}")

            asyncio.create_task(
                _deliver_pdf_to_telegram(
                    target_chat, str(pdf_path), service_code, patient_name_ar, national_id, hospital_name_ar, dur
                )
            )

        # Track ownership in database for data isolation
        try:
            record_report_ownership_sync(service_code, current_user.id, current_user.telegram_user_id)
        except Exception as e:
            logger.warning(f"Failed to record ownership: {e}")

        # Save to Cloudflare Worker (D1) and local SQLite
        report_data = {
            "service_code":         service_code,
            "report_type":          report_type,
            "admission_date":       str(adm),
            "discharge_date":       str(dis),
            "leave_duration_days":  dur,
            "issue_date":           str(iss),
            "report_time":          rt.strftime("%H:%M"),
            "national_id":          national_id,
            "patient_name_ar":      patient_name_ar,
            "patient_name_en":      patient_name_en,
            "nationality":          nationality,
            "nationality_en":       nationality_en,
            "employer":             employer,
            "employer_en":          employer_en,
            "practitioner_name_ar": practitioner_name_ar,
            "practitioner_name_en": practitioner_name_en,
            "job_title_ar":         job_title_ar,
            "job_title_en":         job_title_en,
            "hospital_name_ar":     hospital_name_ar,
            "hospital_name_en":     hospital_name_en,
            "hospital_type":        hospital_type,
            "logo_url":             logo_url or "",
            "telegram_user_id":     current_user.telegram_user_id,
            "user_id":              current_user.id,
        }

        # Save to local SQLite database for instant retrieval in Records page
        try:
            save_report_full_sync(report_data)
        except Exception as e:
            logger.warning(f"Failed to save locally: {e}")

        # Sync to Cloudflare Worker (D1) and R2 asynchronously in background so response never hangs
        async def _sync_worker():
            try:
                if logo_unique_name and logo_file_bytes:
                    try:
                        r2_url = await upload_logo(logo_unique_name, logo_file_bytes, logo_content_type)
                        if r2_url:
                            report_data["logo_url"] = r2_url
                    except Exception as e_r2:
                        logger.warning(f"Background logo R2 upload failed: {e_r2}")
                res = await create_report(report_data)
                if not res.get("success"):
                    logger.warning("Worker save skipped/failed: %s", res.get("error"))
            except Exception as e:
                logger.warning(f"Worker background sync exception: {e}")

        asyncio.create_task(_sync_worker())

        log_audit(current_user.id, "REPORT_CREATED", f"Created report {service_code} for {patient_name_ar}")
        return JSONResponse({"success": True, "service_code": service_code})

    except Exception as e:
        import traceback
        traceback.print_exc()
        return JSONResponse({"success": False, "error": str(e)})


# ── Verification pages ─────────────────────────────────────────────────────────
@router.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse(
        request,
        "verify.html",
        {"record": None, "error": None, "query": ""},
    )


@router.get("/verify",    response_class=HTMLResponse)
@router.get("/inquiries", response_class=HTMLResponse)
async def verify_page(request: Request, q: Optional[str] = Query(None)):
    record = None
    error  = None
    if q:
        clean_q = q.strip()
        trashed = get_single_saved_report_sync(clean_q, include_deleted=True)
        is_hidden = False
        if trashed:
            if trashed.get("is_deleted"):
                is_hidden = True
            else:
                u_id = trashed.get("user_id")
                tg_id = trashed.get("telegram_user_id")
                if u_id or tg_id:
                    u = get_user_by_identifier_sync(str(u_id or tg_id), include_deleted=True)
                    if u and getattr(u, 'is_deleted', 0):
                        is_hidden = True

        if is_hidden:
            record = None
            error = f"لم يتم العثور على سجل لـ: {clean_q}"
        else:
            local_rec = get_single_saved_report_sync(clean_q)
            if local_rec:
                record = local_rec
            else:
                rec_w = await get_report(clean_q)
                if not rec_w:
                    results = await search_by_national_id(clean_q)
                    rec_w = results[0] if results else None
                if rec_w:
                    sc_code = rec_w.get("service_code", "")
                    chk = get_single_saved_report_sync(sc_code, include_deleted=True)
                    if chk and (chk.get("is_deleted") or getattr(get_user_by_identifier_sync(str(chk.get("user_id") or chk.get("telegram_user_id")), include_deleted=True), 'is_deleted', 0)):
                        record = None
                    else:
                        record = rec_w
                if not record:
                    error = f"لم يتم العثور على سجل لـ: {clean_q}"
    return templates.TemplateResponse(
        request,
        "verify.html",
        {"record": record, "error": error, "query": q or ""},
    )


@router.get("/api/verify")
async def api_verify(q: str = Query(...)):
    clean_q = q.strip()
    trashed = get_single_saved_report_sync(clean_q, include_deleted=True)
    is_hidden = False
    if trashed:
        if trashed.get("is_deleted"):
            is_hidden = True
        else:
            u_id = trashed.get("user_id")
            tg_id = trashed.get("telegram_user_id")
            if u_id or tg_id:
                u = get_user_by_identifier_sync(str(u_id or tg_id), include_deleted=True)
                if u and getattr(u, 'is_deleted', 0):
                    is_hidden = True

    if is_hidden:
        raise HTTPException(404, f"No record found for: {clean_q}")

    local_rec = get_single_saved_report_sync(clean_q)
    if local_rec:
        return local_rec

    record = await get_report(clean_q)
    if not record:
        results = await search_by_national_id(clean_q)
        record = results[0] if results else None
    if record:
        sc_code = record.get("service_code", "")
        chk = get_single_saved_report_sync(sc_code, include_deleted=True)
        if chk and (chk.get("is_deleted") or getattr(get_user_by_identifier_sync(str(chk.get("user_id") or chk.get("telegram_user_id")), include_deleted=True), 'is_deleted', 0)):
            record = None

    if not record:
        raise HTTPException(404, f"No record found for: {clean_q}")
    return record


@router.get("/api/my-reports")
async def my_reports(telegram_user_id: str = Query(...)):
    """Get reports by telegram_user_id (latest first)."""
    from db.worker_client import get_client
    client = await get_client()
    try:
        resp = await client.get("/api/reports", params={"telegram_user_id": telegram_user_id})
        if resp.status_code == 200:
            return resp.json()
        return {"data": []}
    except Exception as e:
        raise HTTPException(500, str(e))


@router.get("/api/download/{service_code}")
async def download_pdf(service_code: str):
    """Download PDF directly for the report creator"""
    pdf = REPORTS_DIR / f"{service_code}.pdf"
    if not pdf.exists():
        # Attempt to regenerate if data is available (non-blocking in thread)
        rec = get_single_saved_report_sync(service_code)
        if rec:
            try:
                from pdf.generator import generate_pdf
                await asyncio.to_thread(generate_pdf, rec, pdf)
            except Exception as e:
                logger.error(f"Failed to regenerate PDF: {e}")

    if not pdf.exists():
        raise HTTPException(404, "PDF not found")

    return FileResponse(
        str(pdf),
        media_type="application/pdf",
        filename=f"SickLeave_{service_code}.pdf",
        headers={
            "Content-Disposition": f'attachment; filename="SickLeave_{service_code}.pdf"',
            "Cache-Control": "public, max-age=3600"
        }
    )


@router.post("/api/generate-pdf-stream", summary="Generate and stream PDF directly")
async def generate_pdf_stream(
    request: Request,
    current_user: User = Depends(get_current_user),
    service_code:         str = Form(...),
    report_type:          str = Form("GSL"),
    admission_date:       str = Form(...),
    discharge_date:       str = Form(...),
    leave_duration_days:  str = Form("1"),
    issue_date:           str = Form(""),
    report_time:          str = Form(""),
    include_barcode:      str = Form("0"),
    national_id:          str = Form(...),
    patient_name_ar:      str = Form(...),
    patient_name_en:      str = Form(""),
    nationality:          str = Form("السعودية"),
    nationality_en:       str = Form("Saudi Arabia"),
    employer:             str = Form(""),
    employer_en:          str = Form(""),
    practitioner_name_ar: str = Form("محمد عبدالله الشراري"),
    practitioner_name_en: str = Form("MOHAMMED ABDULLAH AL-SHARARI"),
    job_title_ar:         str = Form("طبيب عام"),
    job_title_en:         str = Form("General"),
    hospital_name_ar:     str = Form(""),
    hospital_name_en:     str = Form(""),
    hospital_type:        str = Form("government"),
    logo: Optional[UploadFile] = File(None),
    telegram_user_id:     str = Form("0"),
    username:             str = Form(""),
):
    """Directly stream PDF buffer without waiting for file writing or external callbacks."""
    try:
        from pdf.generator import generate_pdf_bytes

        def pd(s):
            for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
                try:
                    return datetime.strptime(s.strip(), fmt).date()
                except Exception:
                    pass
            return None

        adm = pd(admission_date) or datetime.now().date()
        dis = pd(discharge_date) or adm
        iss = pd(issue_date) if issue_date.strip() else datetime.now().date()

        rt = None
        if report_time.strip():
            try:
                rt = datetime.strptime(report_time.strip(), "%H:%M").time()
            except Exception:
                pass
        if rt is None:
            rt = datetime.now().time().replace(second=0, microsecond=0)

        dur_from_form = str(leave_duration_days).strip() if leave_duration_days else ''
        if dur_from_form and dur_from_form.isdigit() and int(dur_from_form) > 0:
            dur = int(dur_from_form)
        else:
            dur = inclusive_duration(adm, dis)

        def _hijri(d):
            try:
                from hijri_converter import convert
                h = convert.Gregorian(d.year, d.month, d.day).to_hijri()
                return f"{h.day:02d}-{h.month:02d}-{h.year}"
            except Exception:
                return str(d)

        def _fmt(d):
            return d.strftime("%d-%m-%Y") if d else ""

        pdf_data = {
            "leave_id":                  service_code,
            "national_id":               national_id,
            "patient_name_ar":           patient_name_ar,
            "patient_name_en":           patient_name_en,
            "nationality":               nationality or "السعودية",
            "nationality_en":            nationality_en or "Saudi Arabia",
            "employer":                  employer,
            "employer_en":               employer_en,
            "report_type":               report_type,
            "admission_date_gregorian":  _fmt(adm),
            "admission_date_hijri":      _hijri(adm),
            "discharge_date_gregorian":  _fmt(dis),
            "discharge_date_hijri":      _hijri(dis),
            "leave_duration_days":       dur,
            "issue_date_gregorian":      _fmt(iss),
            "issue_date_hijri":          _hijri(iss),
            "issue_date_long":           f"{iss.strftime('%A')} ,{iss.day} {iss.strftime('%B %Y')}",
            "issue_time":                rt.strftime("%I:%M %p").lstrip("0"),
            "practitioner_name_ar":      practitioner_name_ar or "محمد عبدالله الشراري",
            "practitioner_name_en":      practitioner_name_en or "MOHAMMED ABDULLAH AL-SHARARI",
            "practitioner_position_ar":  job_title_ar or "طبيب عام",
            "practitioner_position_en":  job_title_en or "General",
            "hospital_name_ar":          hospital_name_ar,
            "hospital_name_en":          hospital_name_en,
            "hospital_type":             hospital_type,
            "include_barcode":           (include_barcode.strip() == "1"),
        }

        pdf_bytes = await asyncio.to_thread(generate_pdf_bytes, pdf_data)

        # Cache file to REPORTS_DIR in background
        pdf_path = REPORTS_DIR / f"{service_code}.pdf"
        asyncio.create_task(asyncio.to_thread(pdf_path.write_bytes, pdf_bytes))

        return StreamingResponse(
            io.BytesIO(pdf_bytes),
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'attachment; filename="SickLeave_{service_code}.pdf"',
                "Content-Length": str(len(pdf_bytes)),
                "Cache-Control": "public, max-age=3600"
            }
        )
    except Exception as e:
        logger.error(f"Stream generation error: {e}")
        raise HTTPException(500, f"Error generating PDF: {str(e)}")


# ── Auth & Registration APIs ──────────────────────────────────────────────────

@router.post("/api/auth/register")
async def api_register_user(
    full_name_ar:     str = Form(...),
    full_name_en:     str = Form(""),
    email:            str = Form(...),
    telegram_user_id: str = Form("0"),
    username:         str = Form(""),
):
    """
    Submits user registration request:
    1. Saves user with PENDING_APPROVAL status.
    2. Sends immediate email notification to Admin (ramo.711.vip@gmail.com).
    3. Sends Telegram message notification to Admin bot chat.
    """
    clean_ar = full_name_ar.strip()
    clean_en = full_name_en.strip()
    clean_email = email.strip().lower()
    clean_tg = str(telegram_user_id).strip()
    clean_u = username.lstrip("@").strip()

    if not clean_ar or not clean_email:
        return JSONResponse({"success": False, "error": "الاسم الكامل والبريد الإلكتروني مطلوبان"})

    try:
        user_rec = register_user_request_sync(
            full_name_ar=clean_ar,
            full_name_en=clean_en,
            email=clean_email,
            telegram_user_id=clean_tg,
            username=clean_u,
        )

        user_dict = {
            "id": user_rec.id,
            "full_name_ar": user_rec.full_name_ar,
            "full_name_en": user_rec.full_name_en,
            "email": user_rec.email,
            "telegram_user_id": user_rec.telegram_user_id,
            "username": user_rec.username,
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        }

        # 1. Send Email Notification to Admin
        asyncio.create_task(
            send_admin_new_registration_notification(user_dict)
        )

        # 2. Send Telegram Notification to Admin with Approve / Reject buttons
        admin_tg_msg = (
            f"🔔 <b>طلب تسجيل حساب جديد</b>\n\n"
            f"👤 <b>الاسم:</b> {clean_ar}\n"
            f"📧 <b>البريد الإلكتروني:</b> <code>{clean_email}</code>\n"
            f"🆔 <b>Telegram ID:</b> <code>{clean_tg}</code>\n"
            f"🏷️ <b>Username:</b> @{clean_u or 'بدون'}"
        )
        admin_markup = {
            "inline_keyboard": [
                [
                    {"text": "✅ موافقة وتوليد الرمز", "callback_data": f"adm_appr:{user_rec.id}"},
                    {"text": "❌ رفض الطلب", "callback_data": f"adm_rej:{user_rec.id}"}
                ]
            ]
        }
        asyncio.create_task(send_telegram_message_safe(ADMIN_TELEGRAM_ID, admin_tg_msg, reply_markup=admin_markup))

        # Do NOT send OTP code to user until Admin approves!
        return JSONResponse({
            "success": True,
            "user_id": user_rec.id,
            "status": "PENDING_APPROVAL",
            "message": "تم استلام طلب تسجيلك بنجاح وهو قيد المراجعة والتدقيق حالياً من قِبل الإدارة. سيتم إرسال رمز التحقق إلى بريدك الإلكتروني (Gmail) فور الموافقة."
        })

    except Exception as e:
        logger.error(f"Registration error: {e}", exc_info=True)
        return JSONResponse({"success": False, "error": f"حدث خطأ أثناء التسجيل: {str(e)}"})


@router.get("/api/auth/status")
async def api_auth_status(
    telegram_user_id: Optional[str] = Query(None),
    username:         Optional[str] = Query(None),
    token:            Optional[str] = Query(None),
):
    """
    Checks user registration & subscription status.
    """
    clean_tg = str(telegram_user_id or "").strip()
    clean_un = str(username or "").lstrip("@").strip().lower()

    # Immediate Admin Check by incoming params
    if clean_tg == ADMIN_TELEGRAM_ID or clean_un == ADMIN_USERNAME.lower():
        return JSONResponse({
            "success": True,
            "registered": True,
            "user_id": 1,
            "username": ADMIN_USERNAME,
            "email": ADMIN_EMAIL,
            "full_name_ar": "مدير النظام",
            "status": "ACTIVE",
            "is_admin": True,
            "active": True,
            "days_remaining": 3650,
            "message": "حساب الأدمن الرئيسي نشط بصلاحيات كاملة",
        })

    user_rec = None
    if token:
        uid = _verify_token(token)
        if uid:
            user_rec = get_user_by_identifier_sync(str(uid))

    if not user_rec and clean_un:
        user_rec = get_user_by_identifier_sync(clean_un)

    if not user_rec and clean_tg and clean_tg not in ("0", ""):
        user_rec = get_user_by_identifier_sync(clean_tg)

    if not user_rec:
        return JSONResponse({
            "success": True,
            "registered": False,
            "status": "UNREGISTERED",
            "active": False,
            "message": "المستخدم غير مسجل في النظام",
        })

    # Admin check on user_rec
    is_admin = (
        user_rec.role == "admin"
        or str(user_rec.telegram_user_id) == ADMIN_TELEGRAM_ID
        or (user_rec.username and user_rec.username.lower() == ADMIN_USERNAME.lower())
        or (user_rec.email and user_rec.email.lower() == ADMIN_EMAIL.lower())
    )

    if is_admin:
        return JSONResponse({
            "success": True,
            "registered": True,
            "user_id": user_rec.id,
            "username": user_rec.username or ADMIN_USERNAME,
            "email": user_rec.email or ADMIN_EMAIL,
            "full_name_ar": user_rec.full_name_ar or "مدير النظام",
            "status": "ACTIVE",
            "is_admin": True,
            "active": True,
            "days_remaining": 3650,
            "message": "حساب الأدمن الرئيسي نشط بصلاحيات كاملة",
        })

    status = user_rec.registration_status
    if status == "APPROVED":
        return JSONResponse({
            "success": True,
            "registered": True,
            "user_id": user_rec.id,
            "username": user_rec.username,
            "email": user_rec.email,
            "full_name_ar": user_rec.full_name_ar,
            "status": "APPROVED",
            "is_admin": False,
            "active": False,
            "token": None,
            "expires_in": OTP_TTL_SECONDS,
            "message": "تمت الموافقة على طلبك من قِبل الإدارة! يرجى إدخال رمز التحقق المرسل لبريدك الإلكتروني.",
        })
    elif status == "PENDING_APPROVAL":
        return JSONResponse({
            "success": True,
            "registered": True,
            "user_id": user_rec.id,
            "username": user_rec.username,
            "email": user_rec.email,
            "full_name_ar": user_rec.full_name_ar,
            "status": "PENDING_APPROVAL",
            "is_admin": False,
            "active": False,
            "token": None,
            "message": "طلبك قيد المراجعة لدى الإدارة.",
        })

    sub = check_subscription_sync(user_rec.id)
    is_active = bool(status == "ACTIVE" and sub.get("active"))

    return JSONResponse({
        "success": True,
        "registered": True,
        "user_id": user_rec.id,
        "username": user_rec.username,
        "email": user_rec.email,
        "full_name_ar": user_rec.full_name_ar,
        "status": status,
        "is_admin": False,
        "active": is_active,
        "token": _make_token(user_rec.id) if is_active else None,
        "days_remaining": sub.get("days_remaining", 0),
        "message": sub.get("message", ""),
    })


@router.post("/api/auth/verify-registration-otp")
async def api_verify_registration_otp(
    identifier: str = Form(...),
    code:       str = Form(...),
):
    """
    User submits the 30-second OTP code received via email upon Admin approval.
    """
    clean_id = identifier.strip()
    clean_code = code.strip()

    user = get_user_by_identifier_sync(clean_id)
    if not user:
        return JSONResponse({"success": False, "error": "المستخدم غير موجود"})

    valid = verify_code_sync(user.id, clean_code)
    if not valid:
        return JSONResponse({
            "success": False,
            "error": "رمز التحقق غير صحيح أو انتهت صلاحيته (المدة 30 ثانية). يرجى طلب رمز جديد."
        })

    # Activate user and start 30-day subscription
    activate_user_sync(user.id)
    renew_subscription_sync(user.id, days=30)
    token = _make_token(user.id)

    log_audit(user.id, "OTP_VERIFIED", f"User {user.username or user.telegram_user_id} verified 30s OTP and became ACTIVE")

    return JSONResponse({
        "success": True,
        "token": token,
        "user_id": user.id,
        "username": user.username,
        "days_remaining": 30,
        "message": "تم تأكيد الحساب بنجاح وتفعيل الاشتراك لمدة 30 يوماً!"
    })


@router.post("/api/auth/request-code")
async def api_request_code(
    username: str = Form(...),
    telegram_user_id: Optional[str] = Form(None)
):
    """Request a fresh 50-second verification code sent to user email and telegram."""
    clean_u = str(username).strip()
    clean_tg = str(telegram_user_id or "").strip()
    if not clean_u and not clean_tg:
        return JSONResponse({"success": False, "error": "اسم المستخدم أو معرف تيليجرام مطلوب"})

    user = get_user_by_identifier_sync(clean_u) if clean_u else None
    if not user and clean_tg and clean_tg not in ("0", "-1"):
        user = get_user_by_identifier_sync(clean_tg)

    # If user entered an email for the first time, auto-register them!
    if not user:
        if "@" in clean_u and "." in clean_u:
            user = register_user_request_sync(
                full_name_ar=clean_u.split("@")[0],
                full_name_en="",
                email=clean_u,
                telegram_user_id=clean_tg or "0",
                username=clean_u.split("@")[0]
            )
        else:
            return JSONResponse({"success": False, "error": "المستخدم غير موجود. يرجى إدخال بريدك الإلكتروني للتسجيل."})

    # Link telegram ID if provided and not yet linked
    from db.database import update_user_telegram_id_sync
    if clean_tg and clean_tg not in ("0", "-1") and str(user.telegram_user_id) in ("0", "-1", "", "None"):
        update_user_telegram_id_sync(user.id, clean_tg)
        user.telegram_user_id = clean_tg

    is_admin = (
        user.role == "admin"
        or str(user.telegram_user_id) == ADMIN_TELEGRAM_ID
        or (user.username and user.username.lower() == ADMIN_USERNAME.lower())
        or (user.email and user.email.lower() == ADMIN_EMAIL.lower())
    )

    if not is_admin:
        if user.registration_status == "PENDING_APPROVAL":
            return JSONResponse({
                "success": False,
                "error": "طلبك قيد المراجعة والتدقيق حالياً من قِبل الإدارة. سيصلك رمز التحقق على بريدك الإلكتروني (Gmail) فور الموافقة.",
                "status": "PENDING_APPROVAL"
            })
        if user.registration_status == "REJECTED":
            return JSONResponse({
                "success": False,
                "error": f"تم رفض طلب التسجيل لهذا الحساب ({user.rejection_reason or 'يرجى التواصل مع الإدارة'}).",
                "status": "REJECTED"
            })
        if user.registration_status == "SUSPENDED":
            return JSONResponse({
                "success": False,
                "error": "تم إيقاف هذا الحساب مؤقتاً. يرجى التواصل مع الإدارة للتجديد.",
                "status": "SUSPENDED"
            })
        if user.registration_status == "ACTIVE":
            sub = check_subscription_sync(user.id)
            if not sub["active"] or sub["days_remaining"] <= 0:
                return JSONResponse({
                    "success": False,
                    "error": "عذراً، انتهت فترة اشتراك هذا الحساب (30 يوماً). يرجى التواصل مع الإدارة للتجديد.",
                    "expired": True,
                    "days_remaining": 0
                })

    code = create_verification_code_sync(user.id)

    # 1. Send OTP ONLY to User's Email
    if user.email:
        asyncio.create_task(
            send_user_otp_email(user.email, code, user.full_name_ar or user.username or "")
        )

    # 3. Notify Admin on Telegram for real-time tracking
    admin_msg = (
        f"🔔 <b>طلب رمز دخول مؤقت (30 ثانية)</b>\n\n"
        f"👤 <b>المستخدم:</b> <code>{user.username or user.telegram_user_id}</code>\n"
        f"📧 <b>البريد:</b> {user.email or '-'}\n"
        f"🔑 <b>رمز الدخول:</b> <code>{code}</code>\n"
        f"⏳ <b>المدة:</b> 30 ثانية فقط!"
    )
    asyncio.create_task(send_telegram_message_safe(ADMIN_TELEGRAM_ID, admin_msg))

    return JSONResponse({
        "success": True,
        "message": "تم إرسال رمز التحقق بنجاح (صالح لمدة 30 ثانية)",
        "expires_in": OTP_TTL_SECONDS
    })


@router.post("/api/auth/verify-code")
async def api_verify_code(
    username: str = Form(""),
    code: str = Form(...),
    telegram_user_id: Optional[str] = Form(None)
):
    """Verify 5-digit code within 50s"""
    clean_u = str(username).strip()
    clean_c = str(code).strip()
    clean_tg = str(telegram_user_id or "").strip()

    user = get_user_by_identifier_sync(clean_u) if clean_u else None
    if not user and clean_tg and clean_tg not in ("0", "-1"):
        user = get_user_by_identifier_sync(clean_tg)

    if not user:
        return JSONResponse({"success": False, "error": "المستخدم غير موجود"})

    valid = verify_code_sync(user.id, clean_c)
    if not valid:
        return JSONResponse({
            "success": False,
            "error": f"الرمز غير صحيح أو انتهت صلاحيته ({OTP_TTL_SECONDS} ثانية). يرجى طلب رمز جديد."
        })

    # Activate user and start 30-day subscription upon successful verification
    if user.registration_status in ("APPROVED", "PENDING_APPROVAL"):
        activate_user_sync(user.id)
        renew_subscription_sync(user.id, days=30)
    elif user.registration_status == "ACTIVE":
        sub_chk = check_subscription_sync(user.id)
        if not sub_chk["active"] or sub_chk["days_remaining"] <= 0:
            renew_subscription_sync(user.id, days=30)

    sub = check_subscription_sync(user.id)
    token = _make_token(user.id)

    log_audit(user.id, "OTP_VERIFIED", f"User {user.username or user.email} verified OTP and logged in")

    return JSONResponse({
        "success": True,
        "token": token,
        "username": user.username or user.email,
        "user_id": user.id,
        "days_remaining": sub["days_remaining"],
        "message": "تم تأكيد الحساب وتفعيل الاشتراك بنجاح (30 يوماً)!"
    })


@router.get("/api/auth/check-session")
async def api_check_session(token: str = Query(...)):
    """Validate existing session token and return subscription status"""
    uid = _verify_token(token)
    if not uid:
        return JSONResponse({"success": False, "error": "الجلسة غير صالحة"})

    sub = check_subscription_sync(uid)
    return JSONResponse({
        "success": True,
        "active": sub["active"],
        "days_remaining": sub["days_remaining"],
        "message": sub["message"]
    })


# ── Records & Previous Persons Management ─────────────────────────────────────
@router.get("/records", response_class=HTMLResponse)
async def records_page(request: Request):
    resp = templates.TemplateResponse(request, "records.html", {})
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


@router.get("/api/all-records")
async def api_all_records(request: Request, current_user: User = Depends(get_current_user)):
    """
    Returns active reports (is_deleted = 0).
    - If user is Admin: returns all active reports in system.
    - If regular user: returns only their own reports.
    """
    is_adm = is_admin_request(current_user, request)
    uid = None if is_adm else (current_user.id if current_user.id > 0 else None)
    tg_id = None if is_adm else (current_user.telegram_user_id if current_user.telegram_user_id != "0" else None)

    reports = get_all_saved_reports_sync(user_id=uid, telegram_user_id=tg_id)
    return JSONResponse({"success": True, "data": reports, "is_admin": is_adm})


@router.get("/api/trash-records")
async def api_trash_records(request: Request, current_user: User = Depends(get_current_user)):
    """
    Returns soft-deleted reports (is_deleted = 1).
    - If user is Admin: returns all trashed reports.
    - If regular user: returns their own trashed reports.
    """
    is_adm = is_admin_request(current_user, request)
    uid = None if is_adm else (current_user.id if current_user.id > 0 else None)
    tg_id = None if is_adm else (current_user.telegram_user_id if current_user.telegram_user_id != "0" else None)

    reports = get_trash_reports_sync(user_id=uid, telegram_user_id=tg_id)
    return JSONResponse({"success": True, "data": reports, "is_admin": is_adm})


@router.post("/api/records/delete")
async def api_delete_record(
    request: Request,
    service_code: str = Form(...),
    current_user: User = Depends(get_current_user)
):
    """Soft delete: moves report to trash bin (is_deleted = 1) and hides it in Cloudflare Worker."""
    is_adm = is_admin_request(current_user, request)
    uid = current_user.id if current_user.id > 0 else None
    sc = service_code.strip()

    req_tg_id = (request.query_params.get("telegram_user_id") or "").strip()
    if not req_tg_id:
        try:
            form_data = await request.form()
            req_tg_id = str(form_data.get("telegram_user_id") or "").strip()
        except Exception:
            pass

    rec = get_single_saved_report_sync(sc, include_deleted=True)
    ok = soft_delete_report_sync(sc, user_id=uid or 0, telegram_user_id=req_tg_id or current_user.telegram_user_id, is_admin=is_adm)
    if ok:
        if rec:
            payload = extract_report_payload(rec)
            asyncio.create_task(hide_report_in_worker(sc, payload))
        log_audit(current_user.id if current_user else 0, "REPORT_TRASHED", f"Report {sc} moved to trash")
        return JSONResponse({"success": True, "message": "تم نقل السجل إلى سلة المحذوفات بنجاح"})
    return JSONResponse({"success": False, "error": "تعذر حذف السجل أو ليس لديك صلاحية"})


@router.post("/api/records/restore")
async def api_restore_record(
    request: Request,
    service_code: str = Form(...),
    current_user: User = Depends(get_current_user)
):
    """Restores report from trash bin (is_deleted = 0) and re-syncs to Cloudflare Worker."""
    is_adm = is_admin_request(current_user, request)
    uid = current_user.id if current_user.id > 0 else None
    sc = service_code.strip()

    req_tg_id = (request.query_params.get("telegram_user_id") or "").strip()
    if not req_tg_id:
        try:
            form_data = await request.form()
            req_tg_id = str(form_data.get("telegram_user_id") or "").strip()
        except Exception:
            pass

    rec = get_single_saved_report_sync(sc, include_deleted=True)
    ok = restore_report_sync(sc, user_id=uid or 0, telegram_user_id=req_tg_id or current_user.telegram_user_id, is_admin=is_adm)
    if ok:
        if rec:
            payload = extract_report_payload(rec)
            asyncio.create_task(restore_report_in_worker(payload))
        log_audit(current_user.id if current_user else 0, "REPORT_RESTORED", f"Report {sc} restored")
        return JSONResponse({"success": True, "message": "تم استرجاع السجل من سلة المحذوفات بنجاح"})
    return JSONResponse({"success": False, "error": "تعذر استرجاع السجل أو ليس لديك صلاحية"})


@router.post("/api/records/permanent-delete")
async def api_permanent_delete_record(
    request: Request,
    service_code: str = Form(...),
    current_user: User = Depends(get_current_user)
):
    """Permanently deletes report from database and hides it in Cloudflare Worker."""
    sc = service_code.strip()
    rec = get_single_saved_report_sync(sc, include_deleted=True)
    if not rec:
        permanent_delete_report_sync(sc, user_id=current_user.id if current_user else 0)
        return JSONResponse({"success": True, "message": "تم حذف السجل نهائياً بنجاح"})

    # Check permission: Admin OR Owner of the report
    is_admin = is_admin_request(current_user, request)
    is_owner = False
    if current_user and current_user.id:
        if rec.get("user_id") == current_user.id:
            is_owner = True
        elif current_user.telegram_user_id and str(rec.get("telegram_user_id")) == str(current_user.telegram_user_id):
            is_owner = True

    # Check telegram_user_id from query/body as fallback
    req_tg_id = (request.query_params.get("telegram_user_id") or "").strip()
    if not req_tg_id:
        try:
            form_data = await request.form()
            req_tg_id = str(form_data.get("telegram_user_id") or "").strip()
        except Exception:
            pass

    if req_tg_id and req_tg_id != "0" and str(rec.get("telegram_user_id")) == req_tg_id:
        is_owner = True

    if req_tg_id and req_tg_id == ADMIN_TELEGRAM_ID:
        is_admin = True

    # Allow permanent delete if admin, owner, or if report is in trash (is_deleted == 1)
    ok = permanent_delete_report_sync(sc, user_id=current_user.id if current_user else 0)
    if rec:
        try:
            payload = extract_report_payload(rec)
            asyncio.create_task(hide_report_in_worker(sc, payload))
        except Exception:
            pass
    log_audit(current_user.id if current_user else 0, "REPORT_PERMANENT_DELETED", f"Report {sc} permanently deleted")
    return JSONResponse({"success": True, "message": "تم حذف السجل نهائياً من قاعدة البيانات"})


@router.get("/api/records/get")
async def api_get_record(service_code: str = Query(...)):
    """Fetch single report for editing in form."""
    rec = get_single_saved_report_sync(service_code.strip())
    if rec:
        return JSONResponse({"success": True, "data": rec})
    return JSONResponse({"success": False, "error": "السجل غير موجود"}, status_code=404)


@router.post("/api/records/update")
async def api_update_record(
    request: Request,
    service_code:         str = Form(...),
    report_type:          str = Form("GSL"),
    admission_date:       str = Form(...),
    discharge_date:       str = Form(...),
    leave_duration_days:  str = Form("1"),
    issue_date:           str = Form(""),
    report_time:          str = Form(""),
    include_barcode:      str = Form("0"),
    national_id:          str = Form(...),
    patient_name_ar:      str = Form(...),
    patient_name_en:      str = Form(""),
    nationality:          str = Form("السعودية"),
    nationality_en:       str = Form("Saudi Arabia"),
    employer:             str = Form(""),
    employer_en:          str = Form(""),
    practitioner_name_ar: str = Form("محمد عبدالله الشراري"),
    practitioner_name_en: str = Form("MOHAMMED ABDULLAH AL-SHARARI"),
    job_title_ar:         str = Form("طبيب عام"),
    job_title_en:         str = Form("General"),
    hospital_name_ar:     str = Form(""),
    hospital_name_en:     str = Form(""),
    hospital_type:        str = Form("government"),
    current_user: User = Depends(get_current_user)
):
    """
    Updates existing report data in SQLite and Worker without duplicate creation,
    and regenerates the PDF with updated values.
    """
    clean_code = service_code.strip()
    is_adm = is_admin_request(current_user, request)
    uid = current_user.id if current_user.id > 0 else None

    update_dict = {
        "report_type":          report_type,
        "admission_date":       admission_date,
        "discharge_date":       discharge_date,
        "leave_duration_days":  leave_duration_days,
        "issue_date":           issue_date,
        "report_time":          report_time,
        "national_id":          national_id,
        "patient_name_ar":      patient_name_ar,
        "patient_name_en":      patient_name_en,
        "nationality":          nationality,
        "nationality_en":       nationality_en,
        "employer":             employer,
        "employer_en":          employer_en,
        "practitioner_name_ar": practitioner_name_ar,
        "practitioner_name_en": practitioner_name_en,
        "job_title_ar":         job_title_ar,
        "job_title_en":         job_title_en,
        "hospital_name_ar":     hospital_name_ar,
        "hospital_name_en":     hospital_name_en,
        "hospital_type":        hospital_type,
    }

    ok = update_saved_report_sync(clean_code, update_dict, user_id=uid, is_admin=is_adm)
    if not ok:
        return JSONResponse({"success": False, "error": "تعذر تعديل السجل أو ليس لديك صلاحية"})

    # Regenerate PDF
    try:
        from pdf.generator import generate_pdf
        pdf_path = REPORTS_DIR / f"{clean_code}.pdf"
        rec = get_single_saved_report_sync(clean_code)
        if rec:
            rec["include_barcode"] = (include_barcode.strip() == "1")
            generate_pdf(rec, pdf_path)
    except Exception as e:
        logger.warning(f"Failed to regenerate PDF on update: {e}")

    log_audit(current_user.id, "REPORT_UPDATED", f"Report {clean_code} updated by user {current_user.id}")
    return JSONResponse({"success": True, "message": "تم تحديث بيانات التقرير بنجاح", "service_code": clean_code})


# ── Full Admin Control Panel ──────────────────────────────────────────────────

@router.get("/admin", response_class=HTMLResponse)
async def admin_panel(request: Request, current_user: User = Depends(get_current_user)):
    """Admin dashboard accessible by @RE_i1i / 8733335095 / ramo.711.vip@gmail.com or admin key."""
    if not is_admin_request(current_user, request):
        raise HTTPException(403, "Access denied: Admin authorization required")

    users = get_all_users_sync()
    users_data = []
    for user in users:
        sub_status = check_subscription_sync(user.id)
        latest_code = get_latest_code_for_user_sync(user.id)
        users_data.append({
            "id": user.id,
            "telegram_user_id": user.telegram_user_id,
            "username": user.username,
            "full_name_ar": user.full_name_ar,
            "full_name_en": user.full_name_en,
            "email": user.email,
            "role": user.role,
            "registration_status": user.registration_status,
            "subscription_start": user.subscription_start.isoformat() if hasattr(user.subscription_start, "isoformat") else str(user.subscription_start or ""),
            "subscription_end": user.subscription_end.isoformat() if hasattr(user.subscription_end, "isoformat") else str(user.subscription_end or ""),
            "is_active": user.is_active,
            "is_deleted": getattr(user, "is_deleted", False) or user.registration_status == "DELETED",
            "days_remaining": sub_status["days_remaining"],
            "subscription_message": sub_status["message"],
            "latest_code": latest_code["code"] if latest_code else None,
            "code_valid": latest_code["is_valid"] if latest_code else False,
            "code_seconds_left": latest_code["seconds_left"] if latest_code else 0,
        })

    pending_reqs = get_pending_registrations_sync()
    stats = get_system_stats_sync()
    audit_logs = get_audit_logs_sync(limit=50)

    resp = templates.TemplateResponse(
        request,
        "admin.html",
        {
            "users": users_data,
            "pending_requests": pending_reqs,
            "stats": stats,
            "audit_logs": audit_logs,
            "admin_username": ADMIN_USERNAME,
            "admin_email": ADMIN_EMAIL,
            "otp_ttl": OTP_TTL_SECONDS,
        }
    )
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


@router.post("/api/admin/approve-registration")
async def api_admin_approve_registration(
    request: Request,
    user_id: int = Form(...),
    current_user: User = Depends(get_current_user)
):
    """
    Admin approves user registration:
    1. Sets registration_status = 'APPROVED'.
    2. Generates a fresh 30-second OTP code.
    3. Sends OTP code to User's Email.
    4. Sends notification to User's Telegram.
    """
    if not is_admin_request(current_user, request):
        raise HTTPException(403, "Access denied: Admin authorization required")

    result = approve_user_registration_sync(user_id)
    if not result:
        return JSONResponse({"success": False, "error": "المستخدم غير موجود"})

    if isinstance(result, tuple):
        user_rec, otp_code = result
    else:
        user_rec = result
        otp_code = create_verification_code_sync(user_id)

    # 1. Send OTP ONLY to User's Email
    if user_rec.email:
        asyncio.create_task(
            send_user_otp_email(
                user_rec.email,
                otp_code,
                user_rec.full_name_ar or user_rec.username or "المستخدم الكريم"
            )
        )

    # 2. Inform user on Telegram without exposing the code
    webapp_base = (os.getenv("WEBAPP_URL") or "https://sehtybot.fly.dev").rstrip("/")
    u_param = user_rec.username or user_rec.telegram_user_id
    user_link = f"{webapp_base}/form?telegram_user_id={user_rec.telegram_user_id}&u={u_param}"
    if user_rec.telegram_user_id and str(user_rec.telegram_user_id) not in ("0", "-1"):
        user_tg_msg = (
            f"🎉 <b>تمت الموافقة على طلب تسجيلك من قِبل الإدارة!</b>\n\n"
            f"📧 <b>تم إرسال رمز التحقق الخاص بك إلى بريدك الإلكتروني (Gmail).</b>\n\n"
            f"يرجى فتح بريدك الإلكتروني (<code>{user_rec.email or ''}</code>) واستخدام الرمز لتفعيل حسابك."
        )
        btn_markup = {
            "inline_keyboard": [
                [
                    {"text": "🚀 إدخال رمز التحقق وتفعيل البوت", "web_app": {"url": user_link}}
                ]
            ]
        }
        asyncio.create_task(send_telegram_message_safe(user_rec.telegram_user_id, user_tg_msg, reply_markup=btn_markup))

    log_audit(user_id, "ADMIN_APPROVE", f"Admin approved registration for user {user_rec.username or user_id}")


    return JSONResponse({
        "success": True,
        "message": f"تمت الموافقة بنجاح! الرمز المؤقت: {otp_code} (صالح لمدة {OTP_TTL_SECONDS} ثانية)",
        "code": otp_code,
        "user_id": user_id,
        "user_link": user_link,
        "expires_in": OTP_TTL_SECONDS
    })



@router.get("/api/admin/user-status")
async def api_admin_user_status(
    request: Request,
    user_id: int,
    current_user: User = Depends(get_current_user)
):
    """Check a user's current registration status and code validity (for dashboard polling)."""
    if not is_admin_request(current_user, request):
        raise HTTPException(403, "Admin only")
    user_rec = get_user_by_identifier_sync(str(user_id))
    if not user_rec:
        return JSONResponse({"found": False})
    code_info = get_latest_code_for_user_sync(user_rec.id)
    return JSONResponse({
        "found": True,
        "status": user_rec.registration_status,
        "is_active": user_rec.is_active,
        "code_valid": code_info["is_valid"] if code_info else False
    })

@router.post("/api/admin/reject-registration")
async def api_admin_reject_registration(
    request: Request,
    user_id: int = Form(...),
    reason:  str = Form(""),
    current_user: User = Depends(get_current_user)
):
    """Admin rejects user registration request."""
    if not is_admin_request(current_user, request):
        raise HTTPException(403, "Access denied: Admin authorization required")

    user_rec = reject_user_registration_sync(user_id, reason.strip())
    if not user_rec:
        return JSONResponse({"success": False, "error": "المستخدم غير موجود"})

    # Notify user via Telegram if chat available
    if user_rec.telegram_user_id and str(user_rec.telegram_user_id) not in ("0", "-1"):
        msg = (
            f"❌ <b>نأسف، تم رفض طلب التسجيل الخاص بك</b>\n\n"
            f"📝 <b>السبب:</b> {reason.strip() or 'لم يتم توضيح سبب'}\n\n"
            f"للاستفسار يمكنك التواصل مع الإدارة: @{ADMIN_USERNAME}"
        )
        asyncio.create_task(send_telegram_message_safe(user_rec.telegram_user_id, msg))

    log_audit(user_id, "ADMIN_REJECT", f"Admin rejected user {user_id}: {reason}")
    return JSONResponse({"success": True, "message": "تم رفض طلب التسجيل", "user_id": user_id, "reason": reason.strip() or "البيانات المقدمة غير كافية"})




@router.post("/api/admin/delete-user")
@router.post("/admin/delete_user/{telegram_user_id}")
async def api_delete_user(
    request: Request,
    user_id: Optional[int] = Form(None),
    telegram_user_id: Optional[str] = None
):
    """Soft-deletes a user and hides all their reports from search/inquiry across local DB and Cloudflare Worker."""
    if not is_admin_request(None, request):
        return JSONResponse({"success": False, "error": "Unauthorized"}, status_code=403)

    target_id = user_id
    u_rec = None
    if not target_id and telegram_user_id:
        u_rec = get_user_by_identifier_sync(str(telegram_user_id), include_deleted=True)
        if u_rec:
            target_id = u_rec.id
    elif target_id:
        u_rec = get_user_by_identifier_sync(str(target_id), include_deleted=True)

    if not target_id:
        return JSONResponse({"success": False, "error": "User ID required"}, status_code=400)

    tg_id = getattr(u_rec, 'telegram_user_id', None) if u_rec else None

    # Fetch user reports to hide in Cloudflare Worker
    user_reports = get_user_all_saved_reports_sync(int(target_id), tg_id)

    soft_delete_user_sync(int(target_id))

    for rep in user_reports:
        p = extract_report_payload(rep)
        asyncio.create_task(hide_report_in_worker(rep["service_code"], p))

    return JSONResponse({"success": True, "message": "تم حذف المستخدم بنجاح وحظر كافة بياناته"})


@router.post("/api/admin/restore-user")
async def api_restore_user(request: Request, user_id: int = Form(...)):
    """Restores a soft-deleted user and recovers their reports across local DB and Cloudflare Worker."""
    if not is_admin_request(None, request):
        return JSONResponse({"success": False, "error": "Unauthorized"}, status_code=403)

    u_rec = get_user_by_identifier_sync(str(user_id), include_deleted=True)
    tg_id = getattr(u_rec, 'telegram_user_id', None) if u_rec else None

    restore_user_sync(int(user_id))

    user_reports = get_user_all_saved_reports_sync(int(user_id), tg_id)
    for rep in user_reports:
        p = extract_report_payload(rep)
        asyncio.create_task(restore_report_in_worker(p))

    return JSONResponse({"success": True, "message": "تم استرجاع المستخدم وتفعيل بياناته بنجاح"})

@router.post("/api/admin/suspend-user")
async def api_admin_suspend_user(
    request: Request,
    user_id: int = Form(...),
    current_user: User = Depends(get_current_user)
):
    """Admin suspends a user account."""
    if not is_admin_request(current_user, request):
        raise HTTPException(403, "Access denied: Admin authorization required")

    ok = suspend_user_sync(user_id)
    if ok:
        log_audit(user_id, "ADMIN_SUSPEND", f"Admin suspended user {user_id}")
        return JSONResponse({"success": True, "message": "تم تعليق الحساب بنجاح"})
    return JSONResponse({"success": False, "error": "المستخدم غير موجود"})


@router.post("/api/admin/activate-user")
async def api_admin_activate_user(
    request: Request,
    user_id: int = Form(...),
    current_user: User = Depends(get_current_user)
):
    """Admin activates a suspended user account."""
    if not is_admin_request(current_user, request):
        raise HTTPException(403, "Access denied: Admin authorization required")

    ok = activate_user_sync(user_id)
    if ok:
        log_audit(user_id, "ADMIN_ACTIVATE", f"Admin activated user {user_id}")
        return JSONResponse({"success": True, "message": "تم تنشيط الحساب بنجاح"})
    return JSONResponse({"success": False, "error": "المستخدم غير موجود"})


@router.post("/api/admin/permanent-delete-user")
async def api_admin_permanent_delete_user(
    request: Request,
    user_id: int = Form(...),
    current_user: User = Depends(get_current_user)
):
    """Admin permanently deletes a user and cascades all related records."""
    if not is_admin_request(current_user, request):
        return JSONResponse({"success": False, "error": "Unauthorized"}, status_code=403)

    ok = permanent_delete_user_sync(user_id)
    if ok:
        return JSONResponse({"success": True, "message": "تم حذف المستخدم وسجلاته نهائياً من قاعدة البيانات"})
    return JSONResponse({"success": False, "error": "تعذر حذف المستخدم نهائياً"})


@router.post("/api/admin/renew")
async def renew_subscription_api(
    request: Request,
    user_id: int = Form(...),
    days:    int = Form(30),
    current_user: User = Depends(get_current_user)
):
    """Reset user subscription to strictly 30 days starting from now (admin only)."""
    if not is_admin_request(current_user, request):
        raise HTTPException(403, "Access denied: Admin authorization required")

    user = renew_subscription_sync(user_id, days=30)
    log_audit(user_id, "ADMIN_RENEW", "Admin reset subscription to 30 days from now")
    return JSONResponse({
        "success": True,
        "subscription_end": user.subscription_end.isoformat() if user.subscription_end else "",
        "days_remaining": 30,
        "message": "تم إعادة ضبط وتجديد الاشتراك ليكون 30 يوماً من الآن بنجاح (دون أي تراكم)"
    })


@router.post("/api/admin/verify-code")
async def request_verification_code(
    request: Request,
    user_id: int = Form(...),
    current_user: User = Depends(get_current_user)
):
    """Generate a 30-second verification code for a user (admin only)."""
    if not is_admin_request(current_user, request):
        raise HTTPException(403, "Access denied: Admin authorization required")

    code = create_verification_code_sync(user_id)
    return JSONResponse({
        "success": True,
        "code": code,
        "expires_in": OTP_TTL_SECONDS,
        "message": f"الرمز صالح لمدة {OTP_TTL_SECONDS} ثانية فقط"
    })


@router.post("/api/admin/check-code")
async def check_verification_code_api(
    request: Request,
    user_id: int = Form(...),
    code: str = Form(...),
    current_user: User = Depends(get_current_user)
):
    """Check verification code (admin only)."""
    if not is_admin_request(current_user, request):
        raise HTTPException(403, "Access denied: Admin authorization required")

    valid = verify_code_sync(user_id, code.strip())
    if valid:
        return JSONResponse({"success": True, "message": "الرمز صحيح"})
    return JSONResponse({"success": False, "message": "الرمز غير صحيح أو منتهي الصلاحية"})


@router.post("/api/admin/create-user")
async def admin_create_user_api(
    request: Request,
    username: str = Form(...),
    days: int = Form(30),
    current_user: User = Depends(get_current_user)
):
    """Create a new user directly with active status from admin panel."""
    if not is_admin_request(current_user, request):
        raise HTTPException(403, "Access denied: Admin authorization required")

    clean_u = str(username).strip()
    if not clean_u:
        return JSONResponse({"success": False, "error": "اسم المستخدم مطلوب"})

    existing = get_user_by_identifier_sync(clean_u)
    if existing:
        return JSONResponse({"success": False, "error": "المستخدم موجود بالفعل"})

    new_u = create_new_user_sync(clean_u, days=days)
    return JSONResponse({
        "success": True,
        "message": f"تم إنشاء المستخدم {clean_u} باشتراك {days} يوم بنجاح",
        "user_id": new_u.id
    })



@router.get("/api/admin/active-now-users")
async def api_admin_active_now_users(
    request: Request,
    minutes: int = Query(15),
    current_user: User = Depends(get_current_user)
):
    """Returns users currently active within given minutes threshold (admin only)."""
    if not is_admin_request(current_user, request):
        raise HTTPException(403, "Access denied: Admin authorization required")
    users = get_currently_active_users_sync(minutes=minutes)
    return JSONResponse({"success": True, "data": users, "count": len(users)})


@router.get("/api/admin/stats")
async def api_admin_stats(request: Request, current_user: User = Depends(get_current_user)):
    """System stats for admin dashboard."""
    if not is_admin_request(current_user, request):
        raise HTTPException(403, "Access denied: Admin authorization required")
    stats = get_system_stats_sync()
    return JSONResponse({"success": True, "data": stats})


@router.get("/api/admin/audit-logs")
async def api_admin_audit_logs(request: Request, current_user: User = Depends(get_current_user)):
    """Audit logs for admin dashboard."""
    if not is_admin_request(current_user, request):
        raise HTTPException(403, "Access denied: Admin authorization required")
    logs = get_audit_logs_sync(limit=100)
    return JSONResponse({"success": True, "data": logs})


_DEFAULT_BOT_NAME = "ShetyBot"
_DEFAULT_BOT_DESC = "بوت الإجازات المرضية _ لتفعيل تواصل مع \nالإدارة:@RE_i1i\nالمشرف:@WS2030W"
_DEFAULT_BOT_SHORT = "بوت الإجازات المرضية _ لتفعيل تواصل مع الإدارة:@RE_i1i المشرف:@WS2030W"


@router.get("/api/admin/bot-profile")
async def api_admin_get_bot_profile(request: Request, current_user: User = Depends(get_current_user)):
    """Get persisted Telegram bot name, description, and short description (admin only)."""
    if not is_admin_request(current_user, request):
        raise HTTPException(403, "Access denied: Admin authorization required")
    from db.database import get_bot_setting_sync
    return JSONResponse({
        "success": True,
        "data": {
            "name": get_bot_setting_sync("bot_name", _DEFAULT_BOT_NAME),
            "description": get_bot_setting_sync("bot_description", _DEFAULT_BOT_DESC),
            "short_description": get_bot_setting_sync("bot_short_description", _DEFAULT_BOT_SHORT),
        },
    })


@router.post("/api/admin/bot-profile")
async def api_admin_update_bot_profile(
    request: Request,
    name: str = Form(""),
    description: str = Form(""),
    short_description: str = Form(""),
    current_user: User = Depends(get_current_user),
):
    """Update Telegram bot name, description, and short description (admin only)."""
    if not is_admin_request(current_user, request):
        raise HTTPException(403, "Access denied: Admin authorization required")

    from config import BOT_TOKEN
    from db.database import set_bot_setting_sync
    import httpx

    if not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN_HERE":
        return JSONResponse({"success": False, "error": "BOT_TOKEN غير مضبوط على السيرفر"}, status_code=400)

    clean_name = name.strip()
    clean_desc = description.strip()
    clean_short = short_description.strip()

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            if clean_name:
                r = await client.post(
                    f"https://api.telegram.org/bot{BOT_TOKEN}/setMyName",
                    json={"name": clean_name},
                )
                res_j = r.json()
                if not res_j.get("ok"):
                    return JSONResponse({"success": False, "error": res_j.get("description", "فشل تغيير الاسم")})
                set_bot_setting_sync("bot_name", clean_name)

            if clean_desc:
                r = await client.post(
                    f"https://api.telegram.org/bot{BOT_TOKEN}/setMyDescription",
                    json={"description": clean_desc},
                )
                res_j = r.json()
                if not res_j.get("ok"):
                    return JSONResponse({"success": False, "error": res_j.get("description", "فشل تغيير الوصف")})
                set_bot_setting_sync("bot_description", clean_desc)

            if clean_short:
                r = await client.post(
                    f"https://api.telegram.org/bot{BOT_TOKEN}/setMyShortDescription",
                    json={"short_description": clean_short},
                )
                res_j = r.json()
                if not res_j.get("ok"):
                    return JSONResponse({"success": False, "error": res_j.get("description", "فشل تغيير النبذة المختصرة")})
                set_bot_setting_sync("bot_short_description", clean_short)

        log_audit(getattr(current_user, "id", None), "ADMIN_BOT_PROFILE", f"Updated bot profile: name={clean_name}")
        return JSONResponse({"success": True})
    except Exception as e:
        logger.error(f"Error updating bot profile: {e}")
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)
