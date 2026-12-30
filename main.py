from fastapi import FastAPI, HTTPException, BackgroundTasks, Response, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.gzip import GZipMiddleware
from pydantic import BaseModel, Field
from typing import List, Optional       # ✅ แก้ไข #1: เพิ่ม Optional
import google.auth
from google.oauth2 import service_account
from google.auth.transport.requests import AuthorizedSession
import csv
import gzip
import json
import base64
import io
import os
import tempfile
import re
import sys
import time
import copy
import uuid
import datetime
import urllib.parse
import urllib.request
import threading
import traceback
from threading import Lock, RLock
from fastapi.middleware.cors import CORSMiddleware

app = FastAPI()

# ✅ GZip Compression: ลด payload size สำหรับ response ขนาดใหญ่ (Wave data)
# ระดับ 4 ลด CPU บน Free 0.1 CPU แต่ยังลด payload Wave/Booking ได้มาก
app.add_middleware(GZipMiddleware, minimum_size=512, compresslevel=4)

# ✅ จำกัด CORS: อนุญาตเฉพาะหน้าเว็บบน GitHub Pages (*.github.io) + localhost สำหรับทดสอบ
#    ถ้าใช้โดเมนอื่น (custom domain) ให้เพิ่ม origin นั้นใน ALLOWED_ORIGINS ด้วย
ALLOWED_ORIGINS = [
    "http://localhost:3000",
    "http://localhost:5500",
    "http://127.0.0.1:5500",
    "https://pro-scanner-uat.onrender.com",
    "https://nattapolsa-pixel.github.io",
]
# Local development convenience only. On Render, credentials arrive through
# GOOGLE_SERVICE_ACCOUNT_JSON. The file keeps its historical name; it is used
# purely as a Google Sheets service account now.
if not os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"):
    for candidate in ("service-account.json", "bq-key.json"):
        local_key_path = os.path.join(os.path.dirname(__file__), candidate)
        if os.path.exists(local_key_path):
            os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = local_key_path
            break

# Google Sheets is the only data source. Credentials are loaded lazily by
# get_sheets_session(), so a cold start never waits on an auth round-trip.
APP_ENV = os.environ.get("APP_ENV", "uat").strip().lower()
APP_VERSION = os.environ.get("APP_VERSION", "1.9.41-free").strip()
EMPLOYEE_LOOKUP_URL = "https://script.google.com/macros/s/AKfycbybmW6N7TxfsHqEa-Fx6ayy8M8xfjKGmTYO27izmbEoLJmQRrFD3i9c0XogP0fG6tlG/exec"

# รายชื่อพนักงานสำหรับช่อง "เจ้าหน้าที่" บนใบคุมส่งสินค้า
# แท็บนี้มีบล็อกสรุปการมาทำงานอยู่ด้านบน แถว 25 เป็นหัวตาราง
# (ลำดับ | รหัสพนักงาน | ชื่อ-นามสกุล (ไทย)) และรายชื่อจริงเริ่มแถว 26
# คอลัมน์ B = รหัสพนักงาน, คอลัมน์ C = ชื่อ-นามสกุล
#
# อ่านผ่าน /export?format=csv ไม่ใช่ gviz: gviz ตัดแถวว่างทิ้ง (คืน 320 แถวจาก
# 1,009) ทำให้เลขแถวไม่ตรงกับชีทและได้รายชื่อไม่ครบ (184 จาก 242 คน)
STAFF_DIRECTORY_SPREADSHEET_ID = "1AWOeqhCqmBlSfGI5FWJVU4F77lDGNWBUH-TYpJeiYnI"
STAFF_DIRECTORY_GID = "130637853"
STAFF_DIRECTORY_FIRST_DATA_ROW = 26
STAFF_DIRECTORY_CACHE_TTL_SECONDS = 30 * 60
STAFF_DIRECTORY_ERROR_BACKOFF_SECONDS = 120
staff_directory_cache = {"expires_at": 0.0, "data": {}}
staff_directory_lock = Lock()


def _staff_directory_key(value) -> str:
    return re.sub(r"\s+", "", str(value or "")).upper()


def load_staff_directory(force: bool = False) -> dict:
    """{รหัสพนักงาน: ชื่อ-นามสกุล} from the roster tab, row 26 onward."""
    now = time.time()
    with staff_directory_lock:
        if not force and staff_directory_cache["expires_at"] > now:
            return staff_directory_cache["data"]

    url = (
        f"https://docs.google.com/spreadsheets/d/{STAFF_DIRECTORY_SPREADSHEET_ID}"
        f"/export?format=csv&gid={STAFF_DIRECTORY_GID}"
    )
    try:
        names = {}
        reader = csv.reader(stream_gviz_lines(url, timeout=GVIZ_HTTP_TIMEOUT_SECONDS))
        for index, row in enumerate(reader, start=1):
            if index < STAFF_DIRECTORY_FIRST_DATA_ROW:
                continue
            if len(row) < 3:
                continue
            key = _staff_directory_key(row[1])
            name = str(row[2] or "").strip()
            # First occurrence wins: the tab has a few repeated ids.
            if key and name and key not in names:
                names[key] = name
        if not names:
            raise ValueError("staff directory returned no usable rows")
        with staff_directory_lock:
            staff_directory_cache["data"] = names
            staff_directory_cache["expires_at"] = time.time() + STAFF_DIRECTORY_CACHE_TTL_SECONDS
        print(f"✅ Staff directory loaded: {len(names)} names")
        return names
    except Exception as exc:
        print(f"⚠️ Staff directory load failed, keeping previous names: {exc}")
        with staff_directory_lock:
            staff_directory_cache["expires_at"] = time.time() + STAFF_DIRECTORY_ERROR_BACKOFF_SECONDS
            return staff_directory_cache["data"]


def staff_display_name(emp_id: str) -> str:
    try:
        return load_staff_directory().get(_staff_directory_key(emp_id), "")
    except Exception:
        return ""
SCAN_DEMO_ONLY = os.environ.get("SCAN_DEMO_ONLY", "true").strip().lower() in ("1", "true", "yes", "on")
# Scan is held by default.  The Render flag can be enabled briefly for an
# isolated presentation, without changing any document workflow.
SCAN_FEATURE_ENABLED = os.environ.get("SCAN_FEATURE_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
PROCESS_STARTED_AT = time.time()


def _safe_debug_text(value, limit: int = 4000) -> str:
    """Bound diagnostic text and redact common credentials and personal data."""
    text = str(value or "").replace("\x00", "").strip()
    text = re.sub(r"(?i)\bBearer\s+[^\s,;]+", "Bearer [redacted]", text)
    text = re.sub(r"(?i)(password|secret|token|api[_-]?key|authorization)(\s*[:=]\s*)[^\s,;]+",
                  r"\1\2[redacted]", text)
    text = re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", "[email]", text)
    text = re.sub(r"\b(?:[A-Z]{1,8}[-_]?\d{5,}|[A-Z]{1,8}[-_]\d{4,}|\d{5,})\b",
                  "[reference]", text, flags=re.IGNORECASE)
    text = text[:limit]
    if text.startswith(("=", "+", "-", "@")):
        text = "'" + text
    return text


@app.middleware("http")
async def request_diagnostics(request: Request, call_next):
    """Correlate browser reports with structured server errors in Render logs."""
    supplied_id = str(
        request.headers.get("x-request-id") or request.query_params.get("_debug_request_id") or ""
    ).strip()
    request_id = supplied_id if re.fullmatch(r"[A-Za-z0-9._-]{1,80}", supplied_id) else str(uuid.uuid4())
    request.state.request_id = request_id
    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        print(json.dumps({
            "event": "api_unhandled_exception",
            "request_id": request_id,
            "method": request.method,
            "path": _safe_debug_text(request.url.path, 240),
            "duration_ms": round((time.perf_counter() - started) * 1000),
            "traceback": _safe_debug_text(traceback.format_exc(), 12000),
        }, ensure_ascii=False), flush=True)
        response = JSONResponse(
            status_code=500,
            content={"detail": "Internal Server Error", "request_id": request_id},
            headers={"X-Request-ID": request_id, "X-API-Version": APP_VERSION},
        )
        return response

    response.headers["X-Request-ID"] = request_id
    response.headers["X-API-Version"] = APP_VERSION
    if response.status_code >= 500:
        print(json.dumps({
            "event": "api_http_error",
            "request_id": request_id,
            "method": request.method,
            "path": _safe_debug_text(request.url.path, 240),
            "status": response.status_code,
            "duration_ms": round((time.perf_counter() - started) * 1000),
        }, ensure_ascii=False), flush=True)
    return response


# Keep CORS outside request_diagnostics so even generic 500 responses retain
# the request ID headers that the browser needs to correlate the incident.
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_origin_regex=r"https://[a-z0-9-]+\.github\.io",
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Request-ID", "X-API-Version"],
)


# UAT Google Sheets migration. Production code lives in a separate worktree/branch.

# ไฟล์ Control Outbound ที่ใช้งานจริง (Member Data เป็นแท็บแรก)
MEMBER_HISTORY_SPREADSHEET_ID = "1MO3lu1GssPZZvaruwQ5trUB045dzh4HUHdH35mbyOtc"
MEMBER_HISTORY_GID = "1628470483"
MEMBER_HISTORY_CACHE_TTL_SECONDS = 10 * 60
# This source contains the full outbound history (over 16k rows in the current
# UAT source). A tiny but valid CSV response must never replace the full cache.
MEMBER_HISTORY_MIN_VALID_ROWS = 1000
# The sheet is ~39k rows: the download is the slowest thing this service does,
# so an expired cache is served stale while one background thread refreshes it.
MEMBER_HISTORY_HTTP_TIMEOUT = 45
MEMBER_HISTORY_ERROR_BACKOFF_SECONDS = 60
# A gzipped snapshot on the container's own disk survives a worker restart, so a
# restarted worker answers from disk instead of re-downloading 39k rows.
MEMBER_HISTORY_SNAPSHOT_PATH = os.path.join(tempfile.gettempdir(), "pro_scanner_member_history_unfiltered_v2.json.gz")
MEMBER_HISTORY_SNAPSHOT_MAX_AGE_SECONDS = 6 * 60 * 60
MEMBER_HISTORY_SNAPSHOT_TTL_SECONDS = 30
# Member Data มี ~44,000 แถว และ instance มี RAM แค่ 512 MB (เคย OOM มาแล้วหลายรอบ)
# cache นี้ถูกล้างทุกครั้งที่ history รีเฟรช (ทุก ~10 นาที) จึงไม่ต้องเก็บเยอะ
MEMBER_HISTORY_ITEMS_CACHE_MAX = 16
member_history_cache = {"expires_at": 0.0, "loaded_at": 0.0, "data": {}, "by_wave": {}, "generation": 0}
member_history_items_cache = {}
member_history_refreshing = False
member_history_lock = Lock()
member_history_refresh_lock = Lock()
# Guards the cold-cache path (snapshot restore / first download) so only one
# thread ever builds a dataset while the cache is empty.
member_history_cold_lock = Lock()
member_history_row_cache = {"expires_at": 0.0, "existing_map": {}, "last_data_row": 1}

# UAT only: isolated reconciliation target.  This is deliberately separate
# from the live Delivery report while the direct-write path is being verified.
UAT_REPORT_TEST_SPREADSHEET_ID = os.environ.get(
    "UAT_REPORT_TEST_SPREADSHEET_ID", "1Am1cC8ORHgRfbyA_kfBEWQpDQZlKm1Ii8-wsx39o4xQ"
)
UAT_REPORT_TEST_SHEET_NAME = "Delivery report"
UAT_REPORT_TEST_SHEET_ID = 0
BRANCH_MASTER_SPREADSHEET_ID = "18-gD0iSI3ivMijKQi54Ds-7Gm2p-LFyovjEs1MelrKQ"
BRANCH_MASTER_SHEET_NAME = "ข้อมูลสาขา"
WAVE_MONITORING_SPREADSHEET_ID = "1TL-tj-BrvYM7i_wNHlA0x641_VOqfT9SLpmm2NZATOo"
WAVE_MONITORING_SHEET_GID = "0"
WAVE_MONITORING_CACHE_TTL_SECONDS = 5 * 60
delivery_report_lock = RLock()
# Manual document writes are queued and serialized.  Render Free can take a
# while to update two Google Sheets; overlapping requests used to race and one
# response could overwrite or clear the previous branch edit.
document_summary_sync_lock = Lock()
branch_province_cache = {"expires_at": 0.0, "data": {}}
branch_province_refresh_lock = Lock()
branch_report_cache = {"expires_at": 0.0, "data": {}}
branch_report_refresh_lock = Lock()
wave_monitoring_pick_date_cache = {
    "expires_at": 0.0,
    "loaded_at": 0.0,
    "exact": {},
    "waves": {},
    "branches": {},
    "branch_names": {},
    "bookings": {},
    "report_rows": {},
}
wave_monitoring_pick_date_lock = Lock()
uat_report_test_row_cache = {
    "expires_at": 0.0, "existing_map": {}, "existing_dates": {},
    "last_data_row": 1, "sort_pending": False,
}
SHEET_ROW_CACHE_TTL_SECONDS = 15 * 60  # Free: ลดการอ่าน Sheet ซ้ำและรักษา RAM ให้อยู่ในขอบเขต
SHEETS_HTTP_TIMEOUT = (3, 45)
GVIZ_HTTP_TIMEOUT_SECONDS = 20
_sheets_session_local = threading.local()


def fetch_gviz_text(url: str, timeout: int = GVIZ_HTTP_TIMEOUT_SECONDS) -> str:
    """Read a Google Sheet through the gviz endpoint, asking for gzip.

    urllib does not request compression by default, so every one of these reads
    used to pull the full uncompressed CSV/JSON. Sheet exports are highly
    compressible, and decompression costs far less than the extra transfer time
    on a Free instance with a slow uplink.
    """
    request = urllib.request.Request(url, headers={
        "User-Agent": "Pro-Scanner-UAT/1.0",
        "Accept-Encoding": "gzip",
    })
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = response.read()
        if "gzip" in (response.headers.get("Content-Encoding") or "").lower():
            payload = gzip.decompress(payload)
    return payload.decode("utf-8-sig")


def stream_gviz_lines(url: str, timeout: int = GVIZ_HTTP_TIMEOUT_SECONDS):
    """Yield a gviz CSV export line by line, decompressing as it arrives.

    Only for exports too large to hold in memory - today that is Member Data.
    fetch_gviz_text() is still the right call for the small reads, where one
    string is simpler than a stream.
    """
    request = urllib.request.Request(url, headers={
        "User-Agent": "Pro-Scanner-UAT/1.0",
        "Accept-Encoding": "gzip",
    })
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response
        if "gzip" in (response.headers.get("Content-Encoding") or "").lower():
            body = gzip.GzipFile(fileobj=response)
        # newline="" is what the csv module requires so that a quoted field
        # containing a line break is still read as one field.
        text = io.TextIOWrapper(body, encoding="utf-8-sig", newline="")
        for line in text:
            yield line

# ฐานข้อมูลเหตุการณ์ของ UAT: ทุกอย่างที่หน้าเว็บเขียนกลับ เก็บเป็น event log
# แถวถูก append เท่านั้น และการอ่านใช้แถวล่าสุดต่อ key (ดู read_uat_event_records)
# ⚠️ เพิ่มคอลัมน์ได้เฉพาะต่อท้าย: การอ่านจับคู่ค่าตามลำดับ header ด้านล่างนี้
UAT_DATABASE_SPREADSHEET_ID = os.environ.get(
    "UAT_DATABASE_SPREADSHEET_ID", "1RJcsrbWnGO7gMiq9bhBR4bA9Twh1NjqP6816dXOW9DI"
)
UAT_EVENT_SHEETS = {
    "Document Overrides": [
        "Event_ID", "Action", "Wave_Number", "Booking_No", "Branch_Code", "Branch_Name",
        "M_Count", "Red_Count", "Blue_Count", "Green_Count", "Black_Count", "Total_Count",
        "Pallet_Count", "Is_Hidden", "Reason", "Emp_ID", "Created_At"
    ],
    "Booking Branch Moves": [
        "Event_ID", "Wave_Number", "Branch_Code", "Previous_Booking", "Assigned_Booking",
        "Reason", "Note", "Emp_ID", "Created_At"
    ],
    "Booking Branch Splits": [
        "Event_ID", "Wave_Number", "Branch_Code", "Source_Booking", "Target_Booking",
        "M_Count", "Red_Count", "Blue_Count", "Green_Count", "Black_Count", "Pallet_Count",
        "Is_Active", "Reason", "Note", "Emp_ID", "Created_At"
    ],
    "Booking Branch Actuals": [
        "Event_ID", "Wave_Number", "Branch_Code", "Source_Booking", "Booking_No",
        "Branch_Name", "BU", "Label_Count",
        "Baseline_M", "Baseline_Red", "Baseline_Blue", "Baseline_Green", "Baseline_Black", "Baseline_Pallet",
        "Actual_M", "Actual_Red", "Actual_Blue", "Actual_Green", "Actual_Black", "Actual_Pallet",
        "Is_Hidden", "Emp_ID", "Reason", "Created_At"
    ],
    "Branch Close Status": [
        "Event_ID", "Wave_Number", "Booking_No", "Branch_Code", "Branch_Name", "Status",
        "M_Count", "Red_Count", "Blue_Count", "Green_Count", "Black_Count", "Total_Count",
        "Pallet_Count", "Emp_ID", "Completed_At", "Created_At"
    ],
    "Usage Events": [
        "Event_ID", "Event_Type", "Emp_ID", "Emp_Name", "Wave_Number", "Booking_No",
        "Branch_Code", "Status", "Duration_Ms", "Detail", "Client_Time", "Created_At"
    ],
    "Debug Events": [
        "Event_ID", "Event_Type", "App_Version", "API_Version", "Request_ID", "Ingest_Request_ID",
        "Page_Path", "Endpoint", "HTTP_Method", "HTTP_Status", "Error_Name", "Error_Message",
        "Stack", "Source_File", "Line", "Column", "User_Agent", "Client_Time", "Created_At"
    ],
    # Scan events in this deployment are deliberately isolated from the live
    # live Production data. This makes the demo scanner usable without ever
    # writing anywhere outside this workbook.
    "Scan Transactions": [
        "Transaction_ID", "Wave_Number", "LPN", "Scan_Type", "Color", "Qty",
        "Branch_Code", "Branch_Name", "Emp_ID", "Pallet_No", "Created_At"
    ],
}
uat_event_sheet_lock = Lock()
uat_event_sheets_ready = False
uat_event_cache = {}
UAT_EVENT_CACHE_TTL_SECONDS = 45  # Free: ลด Sheets API calls; ทุกการเขียนยังล้าง cache ทันที
uat_event_read_lock = Lock()
uat_event_sheet_read_locks = {}


def _uat_event_read_lock_for(sheet_name: str) -> Lock:
    with uat_event_read_lock:
        lock = uat_event_sheet_read_locks.get(sheet_name)
        if lock is None:
            lock = Lock()
            uat_event_sheet_read_locks[sheet_name] = lock
        return lock
dashboard_operations_cache = {"expires_at": 0.0, "rows": []}
dashboard_operations_lock = Lock()

def get_sheets_session():
    session = getattr(_sheets_session_local, "session", None)
    if session is not None:
        return session
    scopes = ["https://www.googleapis.com/auth/spreadsheets"]
    credentials_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    if credentials_json:
        credentials = service_account.Credentials.from_service_account_info(
            json.loads(credentials_json), scopes=scopes
        )
    else:
        credentials, _ = google.auth.default(scopes=scopes)
    session = AuthorizedSession(credentials)
    _sheets_session_local.session = session
    return session


def _uat_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=7))).isoformat()


def ensure_uat_event_sheets():
    """Create UAT event-log tabs and headers once. Safe to call repeatedly."""
    global uat_event_sheets_ready
    if uat_event_sheets_ready:
        return
    with uat_event_sheet_lock:
        if uat_event_sheets_ready:
            return
        session = get_sheets_session()
        base = f"https://sheets.googleapis.com/v4/spreadsheets/{UAT_DATABASE_SPREADSHEET_ID}"
        metadata = session.get(base, params={"fields": "sheets.properties(title)"}, timeout=SHEETS_HTTP_TIMEOUT)
        metadata.raise_for_status()
        existing = {str(item.get("properties", {}).get("title") or "") for item in metadata.json().get("sheets", [])}
        missing = [name for name in UAT_EVENT_SHEETS if name not in existing]
        if missing:
            response = session.post(
                f"{base}:batchUpdate",
                json={"requests": [{"addSheet": {"properties": {"title": name}}} for name in missing]},
                timeout=SHEETS_HTTP_TIMEOUT,
            )
            response.raise_for_status()
        header_data = [
            {"range": f"'{name}'!A1:{chr(64 + len(headers))}1", "values": [headers]}
            for name, headers in UAT_EVENT_SHEETS.items()
        ]
        response = session.post(
            f"{base}/values:batchUpdate",
            json={"valueInputOption": "RAW", "data": header_data},
            timeout=SHEETS_HTTP_TIMEOUT,
        )
        response.raise_for_status()
        uat_event_sheets_ready = True


def append_uat_event_rows(sheet_name: str, rows: list):
    if not rows:
        return
    headers = UAT_EVENT_SHEETS[sheet_name]
    ensure_uat_event_sheets()
    values = [[row.get(header, "") for header in headers] for row in rows]
    session = get_sheets_session()
    encoded_range = urllib.parse.quote(f"'{sheet_name}'!A:{chr(64 + len(headers))}", safe="")
    url = f"https://sheets.googleapis.com/v4/spreadsheets/{UAT_DATABASE_SPREADSHEET_ID}/values/{encoded_range}:append"
    response = session.post(
        url,
        params={"valueInputOption": "USER_ENTERED", "insertDataOption": "INSERT_ROWS"},
        json={"values": values},
        timeout=SHEETS_HTTP_TIMEOUT,
    )
    response.raise_for_status()
    with _uat_event_read_lock_for(sheet_name):
        uat_event_cache.pop(sheet_name, None)


def _copy_flat_records(records: list) -> list:
    """Copy a list of flat string dicts.

    These rows only ever hold strings, so a shallow dict() per row is equivalent
    to deepcopy and roughly an order of magnitude cheaper — and this runs on
    every Wave and Booking read.
    """
    return [dict(row) for row in records]


def read_uat_event_records(sheet_name: str, force: bool = False) -> list:
    now = time.time()
    cached = uat_event_cache.get(sheet_name)
    if cached and not force and cached["expires_at"] > now:
        return _copy_flat_records(cached["records"])
    # Single-flight per tab so a slow read of a large tab (e.g. Document Overrides)
    # never stalls reads of Booking Branch Actuals or Splits.
    with _uat_event_read_lock_for(sheet_name):
        now = time.time()
        cached = uat_event_cache.get(sheet_name)
        if cached and not force and cached["expires_at"] > now:
            return _copy_flat_records(cached["records"])
        ensure_uat_event_sheets()
        headers = UAT_EVENT_SHEETS[sheet_name]
        rows = _sheet_values(get_sheets_session(), UAT_DATABASE_SPREADSHEET_ID, f"'{sheet_name}'!A:{chr(64 + len(headers))}")
        records = []
        for row in rows[1:]:
            values = list(row) + [""] * max(0, len(headers) - len(row))
            records.append(dict(zip(headers, values[:len(headers)])))
        uat_event_cache[sheet_name] = {"records": records, "expires_at": now + UAT_EVENT_CACHE_TTL_SECONDS}
        return _copy_flat_records(records)




def save_uat_scan_event(wave_no: str, lpn: str, branch_code: str, branch_name: str,
                        qty: int, scan_type: str, color: str, emp_id: str,
                        pallet_no: int, transaction_id: str = "") -> bool:
    """Durably save a scan into the isolated UAT workbook only."""
    txn = transaction_id or str(uuid.uuid4())
    # Presentation mode intentionally changes only the in-memory screen state.
    # It does not create Sheets tabs, append rows, or touch any document source.
    if SCAN_DEMO_ONLY:
        mark_transaction_processed(txn)
        record_local_scan(str(wave_no), str(lpn), str(branch_code), int(qty or 0),
                          str(scan_type), str(color), int(pallet_no or 0))
        return True
    # The durable check also protects a retry after a Render restart.
    if any(str(row.get("Transaction_ID") or "").strip() == txn
           for row in read_uat_event_records("Scan Transactions")):
        return False
    append_uat_event_rows("Scan Transactions", [{
        "Transaction_ID": txn, "Wave_Number": str(wave_no), "LPN": str(lpn).strip().upper(),
        "Scan_Type": str(scan_type), "Color": str(color), "Qty": int(qty or 0),
        "Branch_Code": str(branch_code).strip().upper(), "Branch_Name": str(branch_name).strip(),
        "Emp_ID": str(emp_id).strip(), "Pallet_No": int(pallet_no or 0), "Created_At": _uat_now_iso(),
    }])
    mark_transaction_processed(txn)
    record_local_scan(str(wave_no), str(lpn), str(branch_code), int(qty or 0),
                      str(scan_type), str(color), int(pallet_no or 0))
    return True


INVALID_BRANCH_STRINGS = {
    "", "-", "NONE", "NULL", "UNKNOWN", "FALSE", "TRUE",
    "#N/A", "#REF!", "#VALUE!", "#NAME?", "#DIV/0!", "#NUM!", "#NULL!", "N/A"
}

def _is_valid_wave_branch(wave_val, branch_val) -> bool:
    """Check whether a row contains a valid, non-error Wave number and Branch code."""
    wave_digits = re.sub(r"\D", "", str(wave_val or ""))
    branch_clean = str(branch_val or "").strip().upper()
    if not wave_digits or not branch_clean:
        return False
    if branch_clean in INVALID_BRANCH_STRINGS:
        return False
    try:
        if int(wave_digits) <= 0:
            return False
    except ValueError:
        return False
    return True


def scan_hold_error():
    raise HTTPException(
        status_code=423,
        detail="UAT นี้ Hold ระบบสแกน LPN/Tote ชั่วคราว กรุณาใช้งานเฉพาะเมนูเอกสาร",
    )

def member_data_bu(owner) -> str:
    """แปลงรหัส BU จากข้อมูล Wave ให้เป็นชื่อที่หน้างานใช้ใน Member Data."""
    code = str(owner or "").strip().upper()
    return {
        "DP02": "PUNTHAI",
        "DM02": "MAX MART",
        "MAXMART": "MAX MART",
        "MAX MART": "MAX MART",
    }.get(code, code or "Unknown")

def _apply_member_history_writes(written: list, date_str: str, time_str: str):
    """Fold rows we just wrote into the in-memory history so reads stay correct.

    The alternative — expiring the cache — would serve the pre-write numbers on
    the next read and pay for a full 39k-row reload to learn what we already know.
    """
    if not written:
        return
    with member_history_lock:
        history = member_history_cache.get("data")
        if not history:
            return
        by_wave = member_history_cache.get("by_wave") or {}
        for summary in written:
            wave = str(int(summary["wave"]))
            branch = str(summary["branch"]).strip().upper()
            row = {
                "date": date_str, "time": time_str, "wave": wave, "branch": branch,
                "branch_name": summary.get("branch_name") or branch,
                "bu": summary.get("bu") or "Unknown",
                "label_count": _history_int(summary.get("label_count")),
                "m": _history_int(summary.get("m")), "red": _history_int(summary.get("red")),
                "blue": _history_int(summary.get("blue")), "green": _history_int(summary.get("green")),
                "black": _history_int(summary.get("black")),
                "total": _history_int(summary.get("total")), "pallet": _history_int(summary.get("pallet")),
            }
            previous = history.get((wave, branch))
            history[(wave, branch)] = row
            wave_rows = by_wave.setdefault(wave, [])
            if previous is not None:
                for index, existing in enumerate(wave_rows):
                    if existing is previous or existing.get("branch") == branch:
                        wave_rows[index] = row
                        break
                else:
                    wave_rows.append(row)
            else:
                wave_rows.append(row)
        # Bump the generation so the per-Wave item cache rebuilds with the new totals.
        member_history_cache["generation"] = int(member_history_cache.get("generation") or 0) + 1
        member_history_items_cache.clear()


def write_member_history_summaries(summaries: list):
    """Upsert document totals using batchUpdate in 1 single HTTP request."""
    if not summaries:
        return
    session = get_sheets_session()
    base = f"https://sheets.googleapis.com/v4/spreadsheets/{MEMBER_HISTORY_SPREADSHEET_ID}"
    now = time.time()
    if member_history_row_cache["existing_map"] and member_history_row_cache["expires_at"] > now:
        existing_map = dict(member_history_row_cache["existing_map"])
        last_data_row = int(member_history_row_cache["last_data_row"] or 1)
    else:
        lookup_range = urllib.parse.quote("Member Data!A:D", safe="")
        read_res = session.get(f"{base}/values/{lookup_range}", timeout=SHEETS_HTTP_TIMEOUT)
        read_res.raise_for_status()
        values = read_res.json().get("values") or []
        existing_map = {}
        last_data_row = 1
        for index in range(len(values), 1, -1):
            row = list(values[index - 1]) + [""] * max(0, 4 - len(values[index - 1]))
            wave_raw = row[2] if len(row) > 2 else ""
            branch_raw = row[3] if len(row) > 3 else ""
            if _is_valid_wave_branch(wave_raw, branch_raw):
                if index > last_data_row:
                    last_data_row = index
                wave_digits = re.sub(r"\D", "", str(wave_raw or ""))
                branch_code = str(branch_raw or "").strip().upper()
                key = (str(int(wave_digits)), branch_code)
                if key not in existing_map:
                    existing_map[key] = index

    now_bkk = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=7)))
    date_str = now_bkk.strftime("%-d/%-m/%Y") if os.name != "nt" else f"{now_bkk.day}/{now_bkk.month}/{now_bkk.year}"
    time_str = now_bkk.strftime("%H:%M")

    batch_data = []
    written_rows = []
    current_append_row = last_data_row + 1

    for summary in summaries:
        target_wave = str(int(summary["wave"]))
        target_branch = str(summary["branch"]).strip().upper()
        key = (target_wave, target_branch)

        # Hiding or zeroing a Booking (including moving goods to an unplanned
        # Booking or resetting a child truck) must never wipe the original
        # Wave/branch totals in Member Data ("Control Outbound แก้ไข").
        # Per-Booking views and Delivery report still track exact 0/hidden states.
        if summary.get("is_hidden") or int(summary.get("total") or 0) <= 0:
            print(f"Member Data non-zero preserved (skipped zero/hidden write) | {target_wave}/{target_branch}")
            continue

        if key in existing_map:
            target_row = existing_map[key]
        else:
            target_row = current_append_row
            existing_map[key] = target_row
            current_append_row += 1

        row_values = [[
            date_str, time_str, target_wave, target_branch, summary["branch_name"], summary["bu"],
            summary["label_count"], "", summary["m"], summary["red"], summary["blue"],
            summary["green"], summary["black"], summary["total"], summary["pallet"], " Outbound"
        ]]
        batch_data.append({
            "range": f"Member Data!A{target_row}:P{target_row}",
            "values": row_values
        })
        written_rows.append(summary)

    if not batch_data:
        return

    batch_payload = {
        "valueInputOption": "USER_ENTERED",
        "data": batch_data
    }
    response = session.post(f"{base}/values:batchUpdate", json=batch_payload, timeout=SHEETS_HTTP_TIMEOUT)
    response.raise_for_status()

    member_history_row_cache["existing_map"] = dict(existing_map)
    member_history_row_cache["last_data_row"] = max(last_data_row, current_append_row - 1)
    member_history_row_cache["expires_at"] = time.time() + SHEET_ROW_CACHE_TTL_SECONDS

    # Apply what we just wrote straight into the in-memory rows instead of
    # expiring the cache. Expiring it would make the next read serve the stale
    # pre-write numbers (stale-while-revalidate) and cost a 39k-row reload for
    # data we already know.
    _apply_member_history_writes(written_rows, date_str, time_str)
    print(f"⚡ Member Data BATCH updated | {len(batch_data)} branches in 1 request")


def _sheet_values(session, spreadsheet_id: str, a1_range: str) -> list:
    encoded = urllib.parse.quote(a1_range, safe="")
    url = f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values/{encoded}"
    response = session.get(url, timeout=SHEETS_HTTP_TIMEOUT)
    response.raise_for_status()
    return response.json().get("values") or []


def load_branch_province_map(session, force: bool = False) -> dict:
    now = time.time()
    if not force and branch_province_cache["expires_at"] > now:
        return copy.deepcopy(branch_province_cache["data"])

    with branch_province_refresh_lock:
        now = time.time()
        if not force and branch_province_cache["expires_at"] > now:
            return copy.deepcopy(branch_province_cache["data"])

        try:
            query = urllib.parse.urlencode({
                "tqx": "out:csv",
                "sheet": BRANCH_MASTER_SHEET_NAME,
                "tq": "select A,D",
            })
            url = (
                f"https://docs.google.com/spreadsheets/d/{BRANCH_MASTER_SPREADSHEET_ID}"
                f"/gviz/tq?{query}"
            )
            csv_rows = list(csv.reader(io.StringIO(fetch_gviz_text(url))))
            rows = [[row[0] if row else "", "", "", row[1] if len(row) > 1 else ""] for row in csv_rows]
        except Exception as source_error:
            print(f"Branch province source read unavailable: {source_error}")
            branch_province_cache["expires_at"] = now + 60
            return copy.deepcopy(branch_province_cache["data"])
        province_map = {}
        for row in rows[1:]:
            row = list(row) + [""] * max(0, 4 - len(row))
            code = str(row[0] or "").strip().upper()
            province = str(row[3] or "").strip()
            if code and province:
                province_map[code] = province

        branch_province_cache.update({
            "expires_at": time.time() + 600,
            "data": province_map,
        })
        return copy.deepcopy(province_map)


def load_branch_report_map(force: bool = False) -> dict:
    """Read province and region from the branch master, never from the staging tab."""
    now = time.time()
    if not force and branch_report_cache["expires_at"] > now:
        return copy.deepcopy(branch_report_cache["data"])

    with branch_report_refresh_lock:
        now = time.time()
        if not force and branch_report_cache["expires_at"] > now:
            return copy.deepcopy(branch_report_cache["data"])
        try:
            query = urllib.parse.urlencode({
                "tqx": "out:csv",
                "sheet": BRANCH_MASTER_SHEET_NAME,
                "tq": "select A,D,E",
            })
            url = f"https://docs.google.com/spreadsheets/d/{BRANCH_MASTER_SPREADSHEET_ID}/gviz/tq?{query}"
            rows = list(csv.reader(io.StringIO(fetch_gviz_text(url))))
        except Exception as source_error:
            print(f"Branch report source read unavailable: {source_error}")
            branch_report_cache["expires_at"] = now + 60
            return copy.deepcopy(branch_report_cache["data"])

        branch_map = {}
        for row in rows[1:]:
            row = list(row) + [""] * max(0, 3 - len(row))
            code = str(row[0] or "").strip().upper()
            if code:
                branch_map[code] = {"province": str(row[1] or "").strip(), "region": str(row[2] or "").strip()}
        branch_report_cache.update({"expires_at": time.time() + 600, "data": branch_map})
        return copy.deepcopy(branch_map)

BOOKING_WAVE_SHEET_ID = "1jOnJnnwlWZ491FEAFXAMgc7BftssHZcZp8x17LOQj6k"
BOOKING_WAVE_SHEET_GID = "499980322"
TMS_REPORT_SHEET_GID = "1498467065"
TMS_REPORT_FALLBACK_DAYS = 14
TMS_REPORT_DATE_CACHE_TTL_SECONDS = 5 * 60
TMS_REPORT_STATUS_COMPLETE = ("ส่งเสร็จแล้ว", "ส่งสำเร็จ")
booking_wave_sheet_cache = {"expires_at": 0.0, "bookings": {}, "waves": {}}
booking_wave_sheet_lock = Lock()
booking_wave_sheet_refresh_lock = Lock()
BOOKING_WAVE_SHEET_CACHE_TTL_SECONDS = 10 * 60
tms_report_date_cache = {"expires_at": 0.0, "data": {}}
tms_report_date_cache_lock = Lock()
tms_report_date_refresh_lock = Lock()

def normalize_booking_key(value: str) -> str:
    """Canonical comparison key for Booking values copied from Sheets."""
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def _booking_has_assigned_vehicle(meta: dict) -> bool:
    """Whether Booking & Wave has a usable plate for this Booking."""
    plate = re.sub(r"\s+", "", str((meta or {}).get("plate") or "")).upper()
    return plate not in {"", ".", "-", "0", "N/A", "NA", "NONE", "NULL", "TBD",
                         "NO VEHICLE", "NO TRUCK", "ไม่มีรถ", "ไม่ระบุ"}


def _booking_split_child_summary(entry: dict) -> dict:
    return {
        "booking": str(entry.get("booking") or "").strip().upper(),
        "sequence": max(0, _history_int(entry.get("split_sequence"))),
        "waves": list(entry.get("waves") or []),
        "vehicle_type": str(entry.get("vehicle_type") or ""),
        "carrier": str(entry.get("carrier") or ""),
        "sender": str(entry.get("sender") or ""),
        "plate": str(entry.get("plate") or ""),
    }


def _derive_booking_split_families(booking_map: dict) -> None:
    """Link a no-vehicle parent to `/1`, `/2` child Booking rows by Wave set.

    Booking & Wave remains the source of truth for parent/child IDs and vehicle
    metadata. Per-branch quantities are persisted separately in the existing
    Booking Branch Splits event ledger.
    """
    entries = {str(entry.get("booking") or "").upper(): entry
               for entry in booking_map.values() if entry.get("booking")}
    parents_by_waves = {}
    children_by_waves = {}
    for entry in entries.values():
        waves = tuple(sorted({str(wave) for wave in entry.get("waves") or []}, key=lambda value: int(value)))
        if not waves:
            continue
        entry["booking_split_family"] = None
        sequence = max(0, _history_int(entry.get("split_sequence")))
        if sequence > 0 and _booking_has_assigned_vehicle(entry):
            children_by_waves.setdefault(waves, []).append(entry)
        elif sequence == 0 and not _booking_has_assigned_vehicle(entry):
            parents_by_waves.setdefault(waves, []).append(entry)

    for waves, children in children_by_waves.items():
        parents = parents_by_waves.get(waves) or []
        # Shared Wave sets can occur independently. Only infer lineage when one
        # no-vehicle Booking is an unambiguous parent for this exact Wave set.
        if len(parents) != 1:
            continue
        parent = parents[0]
        children.sort(key=lambda item: (max(0, _history_int(item.get("split_sequence"))),
                                        str(item.get("booking") or "")))
        child_summaries = [_booking_split_child_summary(item) for item in children]
        parent["booking_split_family"] = {
            "role": "parent",
            "parent_booking": str(parent.get("booking") or "").strip().upper(),
            "sequence": 0,
            "waves": list(waves),
            "children": child_summaries,
        }
        for child in children:
            child["booking_split_family"] = {
                "role": "child",
                "parent_booking": str(parent.get("booking") or "").strip().upper(),
                "sequence": max(0, _history_int(child.get("split_sequence"))),
                "waves": list(waves),
                "children": child_summaries,
            }

def load_booking_wave_sheet_meta(force: bool = False) -> tuple:
    now = time.time()
    requested_at = now
    with booking_wave_sheet_lock:
        if not force and booking_wave_sheet_cache["expires_at"] > now:
            return booking_wave_sheet_cache["bookings"], booking_wave_sheet_cache["waves"]

    with booking_wave_sheet_refresh_lock:
        now = time.time()
        with booking_wave_sheet_lock:
            if ((not force and booking_wave_sheet_cache["expires_at"] > now)
                    or booking_wave_sheet_cache.get("loaded_at", 0) >= requested_at):
                return booking_wave_sheet_cache["bookings"], booking_wave_sheet_cache["waves"]

        booking_map = {}
        wave_map = {}
        try:
            tq = "SELECT K, L, O, P, Q, R WHERE K IS NOT NULL OR L IS NOT NULL"
            url = f"https://docs.google.com/spreadsheets/d/{BOOKING_WAVE_SHEET_ID}/gviz/tq?gid={BOOKING_WAVE_SHEET_GID}&tqx=out:json&tq={urllib.parse.quote(tq)}"
            text = fetch_gviz_text(url)
            m = re.search(r"google\.visualization\.Query\.setResponse\((.*)\);", text, re.DOTALL)
            if m:
                data = json.loads(m.group(1))
                rows = data.get("table", {}).get("rows", [])
                for r in rows:
                    c = r.get("c") or []

                    def get_val(idx):
                        if idx < len(c) and c[idx]:
                            return str(c[idx].get("f") or c[idx].get("v") or "").strip()
                        return ""

                    b = get_val(0)
                    w = get_val(1)
                    vehicle_type = get_val(2)
                    carrier = get_val(3)
                    sender = get_val(4)
                    plate = get_val(5)
                    waves = [str(int(x)) for x in re.findall(r"\b\d{5,}\b", w)]
                    split_match = re.search(r"/\s*(\d+)\s*$", w)
                    clean_b = re.sub(r"\s+", "", b.upper())
                    compact_b = clean_b.replace("-", "")
                    canonical_b = normalize_booking_key(clean_b)
                    raw_num = re.sub(r"^B0*1*", "", compact_b)
                    entry = {
                        "booking": clean_b,
                        "waves": waves,
                        "split_sequence": int(split_match.group(1)) if split_match else 0,
                        "vehicle_type": vehicle_type,
                        "carrier": carrier,
                        "sender": sender,
                        "plate": plate,
                    }
                    if clean_b:
                        booking_map[clean_b] = entry
                        booking_map[compact_b] = entry
                        if canonical_b:
                            booking_map[canonical_b] = entry
                        if raw_num:
                            booking_map[raw_num] = entry
                            booking_map[f"B001-{raw_num}"] = entry
                    for wave_id in waves:
                        # One Wave may legitimately belong to more than one
                        # Booking.  Keep every booking instead of overwriting
                        # the previous row (which made the last row win).
                        for wave_key in (wave_id, f"{int(wave_id):010d}"):
                            entries = wave_map.setdefault(wave_key, [])
                            if not any(item.get("booking") == clean_b for item in entries):
                                entries.append(entry)

            _derive_booking_split_families(booking_map)

            with booking_wave_sheet_lock:
                booking_wave_sheet_cache["bookings"] = booking_map
                booking_wave_sheet_cache["waves"] = wave_map
                booking_wave_sheet_cache["loaded_at"] = time.time()
                booking_wave_sheet_cache["expires_at"] = time.time() + BOOKING_WAVE_SHEET_CACHE_TTL_SECONDS
        except Exception as e:
            print(f"⚠️ Error loading Booking & Wave Google Sheet meta: {e}")
            with booking_wave_sheet_lock:
                if booking_wave_sheet_cache["bookings"] or booking_wave_sheet_cache["waves"]:
                    booking_wave_sheet_cache["expires_at"] = time.time() + 30
                    return booking_wave_sheet_cache["bookings"], booking_wave_sheet_cache["waves"]

        return booking_map, wave_map

def get_sheet_metas_for_wave(wave_no: str, force: bool = False) -> list:
    clean_wave = re.sub(r"\D", "", str(wave_no or ""))
    if not clean_wave:
        return []
    _, wave_map = load_booking_wave_sheet_meta(force=force)
    value = wave_map.get(str(int(clean_wave))) or []
    # Backward-compatible with an already-warmed pre-fix cache.
    return list(value) if isinstance(value, list) else ([value] if value else [])


def get_sheet_meta_for_wave(wave_no: str, force: bool = False) -> dict:
    return (get_sheet_metas_for_wave(wave_no, force=force) or [{}])[0]

def get_sheet_meta_for_booking(booking_no: str, force: bool = False) -> dict:
    clean_b = re.sub(r"\s+", "", str(booking_no or "").upper())
    if not clean_b:
        return {}
    booking_map, _ = load_booking_wave_sheet_meta(force=force)
    compact = clean_b.replace("-", "")
    raw_num = re.sub(r"^B0*1*", "", compact)
    return (booking_map.get(clean_b) or booking_map.get(compact)
            or booking_map.get(normalize_booking_key(clean_b))
            or booking_map.get(raw_num) or booking_map.get(f"B001-{raw_num}") or {})


def _wave_tokens(value) -> list:
    """Support single, zero-padded and multi-wave cell formats."""
    text = str(value or "").strip()
    if not text:
        return []
    tokens = []
    for match in re.findall(r"(?<!\d)\d[\d,]{4,12}(?!\d)", text):
        digits = re.sub(r"\D", "", match)
        if 5 <= len(digits) <= 10:
            tokens.append(str(int(digits)))
    return list(dict.fromkeys(tokens))


def _parse_pick_date(value):
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    text = text.split("T", 1)[0].strip()
    # d/m/Y first: Wave_Monitoring stores Thai-format dates, so trying ISO first
    # raised and swallowed a ValueError for all 17,190 rows on every read.
    for pattern in ("%d/%m/%Y", "%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.datetime.strptime(text, pattern).date()
        except ValueError:
            continue
    return None


wave_monitoring_refresh_lock = Lock()
wave_monitoring_refreshing = False


def load_wave_monitoring_pick_dates(force: bool = False) -> tuple:
    """Publish whole snapshots; readers never mutate their maps or branch sets.

    Stale-while-revalidate, for the same reason Member Data has it. This tab is
    a 10.9 MB CSV export (17,190 rows) and ensure_booking_source_complete() asks
    for it on every successful check-booking, so with a plain 5-minute TTL one
    operator's search blocked on the whole download every five minutes - purely
    to produce a diagnostic print().

    force=True still performs a real read, because the only caller that forces
    is resolving a Booking that was just added to the sheet and would otherwise
    not be found at all.
    """
    global wave_monitoring_refreshing
    now = time.time()
    with wave_monitoring_pick_date_lock:
        snapshot = (wave_monitoring_pick_date_cache.get("exact") or {},
                    wave_monitoring_pick_date_cache.get("waves") or {},
                    wave_monitoring_pick_date_cache.get("branches") or {})
        has_data = bool(snapshot[0] or snapshot[1])
        fresh = wave_monitoring_pick_date_cache.get("expires_at", 0) > now
        spawn = has_data and not fresh and not force and not wave_monitoring_refreshing
        if spawn:
            wave_monitoring_refreshing = True

    if has_data and not force:
        if spawn:
            threading.Thread(target=_refresh_wave_monitoring_pick_dates, daemon=True,
                             name="wave-monitoring-refresh").start()
        return snapshot

    requested_at = time.time()
    with wave_monitoring_refresh_lock:
        if wave_monitoring_pick_date_cache.get("loaded_at", 0) >= requested_at:
            force = False
        return _load_wave_monitoring_pick_dates(force)


def _refresh_wave_monitoring_pick_dates():
    """Background half of the stale-while-revalidate above."""
    global wave_monitoring_refreshing
    try:
        with wave_monitoring_refresh_lock:
            _load_wave_monitoring_pick_dates(force=True)
    except Exception as exc:
        print(f"⚠️ Wave_Monitoring refresh failed: {exc}")
    finally:
        with wave_monitoring_pick_date_lock:
            wave_monitoring_refreshing = False


def _load_wave_monitoring_pick_dates(force: bool = False) -> tuple:
    """Load Wave(A), Planned Pick Date(B), Booking(I) without touching Delivery report."""
    now = time.time()
    with wave_monitoring_pick_date_lock:
        if not force and wave_monitoring_pick_date_cache["expires_at"] > now:
            return (wave_monitoring_pick_date_cache["exact"],
                    wave_monitoring_pick_date_cache["waves"],
                    wave_monitoring_pick_date_cache["branches"])

    exact = {}
    wave_dates = {}
    expected_branches = {}
    expected_branch_names = {}
    # Keep the source Booking association even when a report date is missing.
    # Member Data decides whether a Wave/branch exists; Wave_Monitoring is only
    # used to identify its original Booking and to authorize dated Report rows.
    booking_by_branch = {}
    booking_conflicts = set()
    report_rows = {}
    invalid_report_pairs = set()
    try:
        # The GViz query endpoint can inherit the sheet's active basic filter,
        # which previously hid older pick dates (for example 31/08/2026).
        # CSV export always returns the full tab regardless of the visible filter.
        url = (
            f"https://docs.google.com/spreadsheets/d/{WAVE_MONITORING_SPREADSHEET_ID}"
            f"/export?format=csv&gid={WAVE_MONITORING_SHEET_GID}"
        )
        # Streamed, and never turned into a list: this export measures
        # 10,872,905 bytes over 17,190 rows, and list(csv.reader(StringIO(text)))
        # held the decoded string, a second copy inside StringIO and every parsed
        # row at the same time - about 40 MB of transient garbage per read on a
        # 512 MB instance.
        reader = csv.reader(stream_gviz_lines(url, timeout=MEMBER_HISTORY_HTTP_TIMEOUT))
        headers = next(reader, [])
        header_index = {str(name).strip(): index for index, name in enumerate(headers)}
        wave_index = header_index.get("Wave_Number", 0)
        pick_date_index = header_index.get("Planned_Pick_Date", 1)
        booking_index = header_index.get("Vehicle_Booking_No", 8)
        branch_name_index = header_index.get("Branch_Name", 9)
        branch_index = header_index.get("Branch_Code", 10)
        for row in reader:
            required_width = max(wave_index, pick_date_index, booking_index, branch_name_index, branch_index) + 1
            row = list(row) + [""] * max(0, required_width - len(row))
            pick_date = _parse_pick_date(row[pick_date_index])
            booking = re.sub(r"\s+", "", str(row[booking_index] or "").upper())
            branch_name = str(row[branch_name_index] or "").strip()
            branch = str(row[branch_index] or "").strip().upper()
            wave_tokens = _wave_tokens(row[wave_index])
            if booking and booking not in INVALID_BRANCH_STRINGS and branch:
                for wave in wave_tokens:
                    pair = (wave, branch)
                    if pair not in booking_conflicts:
                        previous_booking = booking_by_branch.get(pair)
                        if previous_booking and previous_booking != booking:
                            booking_conflicts.add(pair)
                            booking_by_branch.pop(pair, None)
                        else:
                            booking_by_branch[pair] = booking
                    if not pick_date:
                        invalid_report_pairs.add(pair)
                        report_rows.pop(pair, None)
                        continue
                    if pair in invalid_report_pairs:
                        continue
                    previous = report_rows.get(pair)
                    if previous and (previous["booking"] != booking or previous["pick_date"] != pick_date):
                        invalid_report_pairs.add(pair)
                        report_rows.pop(pair, None)
                        booking_by_branch.pop(pair, None)
                        continue
                    report_rows[pair] = {"booking": booking, "pick_date": pick_date}
            if not pick_date:
                continue
            for wave in wave_tokens:
                if booking:
                    exact[(booking, wave)] = pick_date
                    exact[(booking.replace("-", ""), wave)] = pick_date
                    if branch:
                        expected_branches.setdefault((booking, wave), set()).add(branch)
                        if branch_name:
                            expected_branch_names.setdefault((wave, branch), branch_name)
                        # Wave_Monitoring is authoritative for the Booking of a
                        # concrete Wave+Branch. This avoids the old "last row
                        # wins" mistake when one Wave is shared by two Books.
                wave_dates.setdefault(wave, pick_date)
        with wave_monitoring_pick_date_lock:
            wave_monitoring_pick_date_cache.update({
                "expires_at": time.time() + WAVE_MONITORING_CACHE_TTL_SECONDS,
                "loaded_at": time.time(),
                "exact": exact, "waves": wave_dates, "branches": expected_branches,
                "branch_names": expected_branch_names,
                "bookings": booking_by_branch,
                "report_rows": report_rows,
            })
    except Exception as exc:
        print(f"⚠️ Wave Monitoring pick-date read unavailable: {exc}")
        with wave_monitoring_pick_date_lock:
            if wave_monitoring_pick_date_cache["exact"] or wave_monitoring_pick_date_cache["waves"]:
                wave_monitoring_pick_date_cache["expires_at"] = time.time() + 30
                return (copy.deepcopy(wave_monitoring_pick_date_cache["exact"]),
                        copy.deepcopy(wave_monitoring_pick_date_cache["waves"]),
                        copy.deepcopy(wave_monitoring_pick_date_cache["branches"]))
    return exact, wave_dates, expected_branches


def load_fresh_wave_monitoring_report_rows() -> dict:
    """Read current report-eligible Wave+branch rows from Wave_Monitoring.

    Unlike ordinary operational lookups, report writes must not use a stale
    Wave_Monitoring snapshot: that tab is replaced with new Waves. A failed
    read therefore returns no permission to append a report row.
    """
    with wave_monitoring_refresh_lock:
        requested_at = time.time()
        _load_wave_monitoring_pick_dates(force=True)
        with wave_monitoring_pick_date_lock:
            if wave_monitoring_pick_date_cache.get("loaded_at", 0) < requested_at:
                raise RuntimeError("Wave_Monitoring could not be freshly read; report inserts are paused")
            return copy.deepcopy(wave_monitoring_pick_date_cache.get("report_rows") or {})


def load_tms_report_date_rows(force: bool = False) -> dict:
    """Load recent completed Booking+Wave+branch dates for historical report recovery.

    Wave_Monitoring remains authoritative while a Wave is active. Its rolling
    window eventually drops completed Waves, so TMS's structured load date is
    the bounded fallback for restoring a missing UAT report row during the
    following two weeks. Multi-Wave bookings require an explicit Wave in the
    branch's TMS note; ambiguous rows are deliberately skipped.
    """
    now = time.time()
    with tms_report_date_cache_lock:
        if not force and tms_report_date_cache["expires_at"] > now:
            return copy.deepcopy(tms_report_date_cache["data"])

    with tms_report_date_refresh_lock:
        now = time.time()
        with tms_report_date_cache_lock:
            if not force and tms_report_date_cache["expires_at"] > now:
                return copy.deepcopy(tms_report_date_cache["data"])

        data = {}
        ambiguous_pairs = set()
        try:
            url = (
                f"https://docs.google.com/spreadsheets/d/{BOOKING_WAVE_SHEET_ID}"
                f"/export?format=csv&gid={TMS_REPORT_SHEET_GID}"
            )
            reader = csv.reader(stream_gviz_lines(url, timeout=MEMBER_HISTORY_HTTP_TIMEOUT))
            headers = [re.sub(r"\s+", " ", str(value or "").replace("↑", "").replace("↓", "")).strip().lower()
                       for value in next(reader, [])]

            def column_index(*names):
                for name in names:
                    normalized = re.sub(r"\s+", " ", name).strip().lower()
                    if normalized in headers:
                        return headers.index(normalized)
                return None

            booking_index = column_index("booking no")
            branch_index = column_index("รหัสสาขา")
            status_index = column_index("สถานนะแต่ละสถานที่", "สถานะแต่ละสถานที่")
            pick_date_index = column_index("วันที่โหลด")
            note_index = column_index("ประตู")
            indexes = (booking_index, branch_index, status_index, pick_date_index, note_index)
            if any(index is None for index in indexes):
                raise RuntimeError("TMS report date columns are missing")

            today = datetime.datetime.now(
                datetime.timezone(datetime.timedelta(hours=7))
            ).date()
            earliest_date = today - datetime.timedelta(days=TMS_REPORT_FALLBACK_DAYS)
            latest_date = today + datetime.timedelta(days=1)

            for raw_row in reader:
                required_width = max(indexes) + 1
                row = list(raw_row) + [""] * max(0, required_width - len(raw_row))
                booking = re.sub(r"\s+", "", str(row[booking_index] or "").strip().upper())
                branch = str(row[branch_index] or "").strip().upper()
                status = str(row[status_index] or "").strip()
                note = str(row[note_index] or "")
                pick_date = _parse_pick_date(row[pick_date_index])
                if (not booking or not branch or not pick_date
                        or pick_date < earliest_date or pick_date > latest_date
                        or not any(complete_status in status for complete_status in TMS_REPORT_STATUS_COMPLETE)):
                    continue

                try:
                    booking_meta = get_booking_waves_mapping(booking)
                except HTTPException as exc:
                    if exc.status_code == 404:
                        # TMS can retain historical or corrected Booking rows
                        # that no longer exist in Booking & Wave. They cannot
                        # safely identify a report row, so skip only that row.
                        continue
                    raise
                booking_waves = {
                    str(int(re.sub(r"\D", "", str(value))))
                    for value in (booking_meta.get("waves") or [])
                    if re.sub(r"\D", "", str(value or ""))
                }
                if not booking_waves:
                    continue
                explicit_waves = {
                    str(int(match)) for match in re.findall(r"(?i)wave\s*[:#-]?\s*(\d{5,})", note)
                }
                if explicit_waves:
                    matched_waves = booking_waves & explicit_waves
                    if len(matched_waves) != 1:
                        continue
                    wave = next(iter(matched_waves))
                elif len(booking_waves) == 1:
                    wave = next(iter(booking_waves))
                else:
                    continue

                family = booking_meta.get("booking_split_family") or {}
                report_booking = str(
                    family.get("parent_booking") if family.get("role") == "child" else booking
                ).strip().upper()
                pair = (wave, branch)
                candidate = {
                    "booking": report_booking,
                    "pick_date": pick_date,
                    "date_source": "TMS_HISTORY",
                }
                previous = data.get(pair)
                if previous and (
                    previous.get("booking") != candidate["booking"]
                    or previous.get("pick_date") != candidate["pick_date"]
                ):
                    data.pop(pair, None)
                    ambiguous_pairs.add(pair)
                    continue
                if pair not in ambiguous_pairs:
                    data[pair] = candidate
        except Exception as exc:
            print(f"⚠️ TMS historical report dates unavailable: {exc}")
            with tms_report_date_cache_lock:
                if tms_report_date_cache["data"]:
                    tms_report_date_cache["expires_at"] = time.time() + 30
                    return copy.deepcopy(tms_report_date_cache["data"])

        with tms_report_date_cache_lock:
            tms_report_date_cache.update({
                "data": data,
                "expires_at": time.time() + TMS_REPORT_DATE_CACHE_TTL_SECONDS,
            })
            return copy.deepcopy(data)


def load_uat_report_date_sources() -> dict:
    """Prefer fresh Wave_Monitoring dates, then add unambiguous recent TMS history."""
    current_rows = load_fresh_wave_monitoring_report_rows()
    date_sources = copy.deepcopy(current_rows)
    for pair, row in load_tms_report_date_rows().items():
        date_sources.setdefault(pair, row)
    return date_sources


def get_wave_monitoring_booking(wave_no: str, branch_code: str) -> str:
    """Return the Booking attached to a Wave+Branch in Wave_Monitoring."""
    waves = _wave_tokens(wave_no)
    branch = str(branch_code or "").strip().upper()
    if not waves or not branch:
        return ""
    load_wave_monitoring_pick_dates()
    with wave_monitoring_pick_date_lock:
        return str(wave_monitoring_pick_date_cache.get("bookings", {}).get(
            (waves[0], branch), ""
        ) or "").strip().upper()


def get_wave_monitoring_pick_date(wave_no: str, booking_no: str = ""):
    waves = _wave_tokens(wave_no)
    if not waves:
        return None
    wave = waves[0]
    booking = re.sub(r"\s+", "", str(booking_no or "").upper())
    exact, wave_dates, _ = load_wave_monitoring_pick_dates()
    return (exact.get((booking, wave)) or exact.get((booking.replace("-", ""), wave))
            or wave_dates.get(wave))

# ==================== DOCUMENT OVERRIDES SYNC SYSTEM ====================
document_overrides_overlay = {}
document_overrides_lock = Lock()

def _document_override_scope_key(wave_no: str, booking_no: str = "") -> tuple:
    clean_wave = re.sub(r"\D", "", str(wave_no or ""))
    wave_key = str(int(clean_wave)) if clean_wave else ""
    booking_key = re.sub(r"\s+", "", str(booking_no or "").upper())
    return wave_key, booking_key


def get_document_overrides_for_wave(wave_no: str, booking_no: str = "") -> dict:
    clean_wave = re.sub(r"\D", "", str(wave_no or ""))
    if not clean_wave:
        return {}
    wave_key, booking_key = _document_override_scope_key(clean_wave, booking_no)
    cache_key = (wave_key, booking_key)
    with document_overrides_lock:
        if cache_key in document_overrides_overlay:
            # Intentional zero overrides must survive refresh and restart.
            return {
                branch: copy.deepcopy(value)
                for branch, value in document_overrides_overlay[cache_key].items()
            }

    exact_overrides = {}
    legacy_overrides = {}
    # overrides must exist before the try: it is only assigned on the success
    # path, so any failure reading the UAT sheet used to fall through to
    # "return overrides" and raise UnboundLocalError, which FastAPI turns into a
    # 500. One Google hiccup (quota, token refresh, timeout) therefore made
    # EVERY check-wave and check-booking fail, not just the override lookup.
    # Reproduced locally: "cannot access local variable 'overrides' where it is
    # not associated with a value" on every search.
    overrides = {}
    try:
        rows = [row for row in read_uat_event_records("Document Overrides")
                if re.sub(r"\D", "", str(row.get("Wave_Number") or "")) == clean_wave]
        for row in reversed(rows):
            action = str(row.get("Action") or "").strip().upper()
            if action == "RESET_ALL" or str(row.get("Branch_Code") or "").strip().upper() == "RESET_ALL":
                break
            row_booking = re.sub(r"\s+", "", str(row.get("Booking_No") or "").upper())
            # Booking splits share the same Wave+Branch. Never let an edit made
            # for the target booking overwrite the source booking (or vice versa).
            if booking_key:
                if row_booking not in (booking_key, ""):
                    continue
                target = exact_overrides if row_booking == booking_key else legacy_overrides
            else:
                if row_booking:
                    continue
                target = legacy_overrides
            branch = str(row.get("Branch_Code") or "").strip().upper()
            if not branch or branch in target:
                continue
            target[branch] = {
                "m": _history_int(row.get("M_Count")),
                "red": _history_int(row.get("Red_Count")),
                "blue": _history_int(row.get("Blue_Count")),
                "green": _history_int(row.get("Green_Count")),
                "black": _history_int(row.get("Black_Count")),
                "total": _history_int(row.get("Total_Count")),
                "pallet": _history_int(row.get("Pallet_Count")),
                "is_hidden": str(row.get("Is_Hidden") or "").strip().lower() in ("1", "true", "yes"),
                "emp_id": str(row.get("Emp_ID") or "").strip(),
                "updated_at": str(row.get("Created_At") or "").strip(),
                "branch_name": str(row.get("Branch_Name") or branch).strip(),
                "booking": str(row.get("Booking_No") or "").strip().upper(),
            }
        overrides = dict(legacy_overrides)
        overrides.update(exact_overrides)
        with document_overrides_lock:
            document_overrides_overlay[cache_key] = copy.deepcopy(overrides)
    except Exception as e:
        print(f"⚠️ Error reading document overrides from UAT Sheet: {e}")
    return overrides

def record_document_overrides(summaries: list, emp_id: str, reason: str = ""):
    if not summaries:
        return
    now_iso = _uat_now_iso()
    rows_to_insert = []
    for s in summaries:
        rows_to_insert.append({
            "Event_ID": str(uuid.uuid4()),
            "Action": "UPSERT",
            "Wave_Number": str(s["wave"]),
            "Booking_No": str(s.get("booking") or ""),
            "Branch_Code": str(s["branch"]).upper(),
            "Branch_Name": str(s.get("branch_name") or ""),
            "M_Count": int(s.get("m", 0) or 0),
            "Red_Count": int(s.get("red", 0) or 0),
            "Blue_Count": int(s.get("blue", 0) or 0),
            "Green_Count": int(s.get("green", 0) or 0),
            "Black_Count": int(s.get("black", 0) or 0),
            "Total_Count": int(s.get("total", 0) or 0),
            "Pallet_Count": int(s.get("pallet", 0) or 0),
            "Is_Hidden": 1 if s.get("is_hidden") else 0,
            "Reason": str(reason or "").strip(),
            "Emp_ID": str(emp_id or "").strip(),
            "Created_At": now_iso,
        })
    append_uat_event_rows("Document Overrides", rows_to_insert)
    print(f"✅ Saved {len(rows_to_insert)} document overrides to UAT Sheet")

def _sync_report_inline_enabled() -> bool:
    """Cloud Run request-based billing throttles CPU after responses return."""
    return bool(os.environ.get("K_SERVICE"))


def get_delivery_wave_meta(wave: str, booking: str = "") -> dict:
    meta = dict(get_sheet_meta_for_wave(wave) or {})
    resolved_booking = str(booking or meta.get("booking") or "").strip().upper()
    if resolved_booking and not (meta.get("carrier") and meta.get("sender") and meta.get("plate")):
        booking_meta = get_sheet_meta_for_booking(resolved_booking) or {}
        for field in ("carrier", "sender", "plate"):
            if not str(meta.get(field) or "").strip() and str(booking_meta.get(field) or "").strip():
                meta[field] = booking_meta[field]
    return {
        **meta,
        "pick_date": get_wave_monitoring_pick_date(wave, resolved_booking),
        "booking": resolved_booking,
    }

def delivery_business_dates(pick_date):
    if isinstance(pick_date, datetime.datetime):
        pick_date = pick_date.date()
    if not isinstance(pick_date, datetime.date):
        return None, None
    order_date = pick_date - datetime.timedelta(days=1)
    # ตัวอย่าง Pick จันทร์ 17 -> วันที่สั่งศุกร์ 14 (ไม่ใช้เสาร์-อาทิตย์เป็นวันสั่ง)
    if order_date.weekday() == 6:
        order_date -= datetime.timedelta(days=2)
    delivery_date = pick_date + datetime.timedelta(days=1)
    if delivery_date.weekday() == 6:
        delivery_date += datetime.timedelta(days=1)
    return order_date, delivery_date



def _uat_report_key(booking: str, wave: str, branch: str) -> tuple:
    """Canonical identity for one Delivery report row."""
    booking_key = re.sub(r"\s+", "", str(booking or "").upper())
    wave_digits = re.sub(r"\D", "", str(wave or ""))
    return (
        booking_key,
        str(int(wave_digits)) if wave_digits else "",
        str(branch or "").strip().upper(),
    )


def _uat_event_is_active(value=True) -> bool:
    if isinstance(value, bool):
        return value
    normalized = str(value if value is not None else "true").strip().lower()
    return normalized not in ("", "0", "false", "no", "off", "inactive")


def _uat_report_booking_is_current(booking: str, wave: str, branch: str, monitoring_row: dict) -> bool:
    """Allow the monitored Booking or an explicitly recorded move/split target."""
    requested = re.sub(r"\s+", "", str(booking or "").upper())
    source = re.sub(r"\s+", "", str((monitoring_row or {}).get("booking") or "").upper())
    if not requested or requested in INVALID_BRANCH_STRINGS or not source:
        return False
    if requested == source:
        return True

    for (raw_wave, raw_branch), assignment in get_booking_branch_assignments().items():
        wave_digits = re.sub(r"\D", "", str(raw_wave or ""))
        assigned = re.sub(r"\s+", "", str(assignment.get("Assigned_Booking") or "").upper())
        if (wave_digits and str(int(wave_digits)) == wave
                and str(raw_branch or "").strip().upper() == branch
                and requested == assigned):
            return True

    for (raw_wave, raw_branch, _target), split in get_booking_branch_splits().items():
        split_wave = re.sub(r"\D", "", str(raw_wave or ""))
        split_branch = str(raw_branch or "").strip().upper()
        split_source = re.sub(r"\s+", "", str(split.get("Source_Booking") or "").upper())
        split_target = re.sub(r"\s+", "", str(split.get("Target_Booking") or "").upper())
        if (split_wave and str(int(split_wave)) == wave and split_branch == branch
                and _uat_event_is_active(split.get("Is_Active", True))
                and split_source == source and split_target == requested):
            return True
    actual_key = _booking_actual_key(wave, branch, booking)
    if actual_key in get_booking_branch_actuals():
        return True
    return False


def write_uat_report_test_summaries(
    summaries: list,
    sort_after_insert: bool = True,
    wave_monitoring_rows: Optional[dict] = None,
):
    """Upsert direct report rows to the isolated UAT reconciliation Sheet.

    The test Sheet has the final 20 report columns, so this path intentionally
    does not write or read the production \"วางข้อมูล\" staging tab.
    """
    if not summaries:
        return
    session = get_sheets_session()
    branch_map = load_branch_report_map()
    if wave_monitoring_rows is None:
        try:
            wave_monitoring_rows = load_uat_report_date_sources()
        except Exception as exc:
            # Existing complete rows can still receive quantity edits, but a
            # new row never relies on a stale Wave_Monitoring date snapshot.
            wave_monitoring_rows = {}
            print(f"⚠️ UAT report inserts paused: current Wave_Monitoring unavailable ({exc})")
    else:
        wave_monitoring_rows = copy.deepcopy(wave_monitoring_rows)
        for pair, row in load_tms_report_date_rows().items():
            wave_monitoring_rows.setdefault(pair, row)
    with delivery_report_lock:
        now = time.time()
        sort_pending = bool(uat_report_test_row_cache.get("sort_pending"))
        if uat_report_test_row_cache["existing_map"] and uat_report_test_row_cache["expires_at"] > now:
            existing_map = dict(uat_report_test_row_cache["existing_map"])
            existing_dates = dict(uat_report_test_row_cache.get("existing_dates") or {})
            last_data_row = int(uat_report_test_row_cache["last_data_row"] or 1)
        else:
            # Read existing Booking+Wave+Branch keys. Never normalize every
            # displayed date on each upsert; that rebuilt a 20k-row payload.
            existing = _sheet_values(session, UAT_REPORT_TEST_SPREADSHEET_ID,
                                     f"'{UAT_REPORT_TEST_SHEET_NAME}'!A:K")
            existing_map = {}
            existing_dates = {}
            last_data_row = 1
            for index, raw_row in enumerate(existing[1:], start=2):
                row = list(raw_row) + [""] * max(0, 20 - len(raw_row))
                booking = str(row[7] or "").strip().upper()
                wave_digits = re.sub(r"\D", "", str(row[9] or ""))
                branch = str(row[10] or "").strip().upper()
                if wave_digits and branch:
                    key = _uat_report_key(booking, wave_digits, branch)
                    existing_map[key] = index
                    existing_dates[key] = tuple(str(value or "").strip() for value in row[1:4])
                    last_data_row = max(last_data_row, index)

        batch_data = []
        current_append_row = last_data_row + 1
        inserted_new_rows = False
        meta_cache = {}
        skipped_missing_dates = 0
        for summary in summaries:
            wave = str(int(str(summary["wave"]).strip()))
            branch = str(summary["branch"] or "").strip().upper()
            summary_booking = str(summary.get("booking") or "").strip().upper()
            monitoring_row = wave_monitoring_rows.get((wave, branch))
            booking = summary_booking or str((monitoring_row or {}).get("booking") or "").strip().upper()
            if not booking or booking in INVALID_BRANCH_STRINGS:
                skipped_missing_dates += 1
                continue
            if monitoring_row and not _uat_report_booking_is_current(booking, wave, branch, monitoring_row):
                # A current Wave's date cannot be borrowed by an unrelated or
                # stale Booking that happens to reuse its Wave/branch key.
                monitoring_row = None
            key = _uat_report_key(booking, wave, branch)
            target_row = existing_map.get(key)
            target_was_existing = bool(target_row)
            if not target_row:
                if int(summary.get("total") or 0) <= 0:
                    continue
                planned_pick_date = (monitoring_row or {}).get("pick_date")
                planned_order_date, planned_delivery_date = delivery_business_dates(planned_pick_date)
                if not (planned_pick_date and planned_order_date and planned_delivery_date):
                    skipped_missing_dates += 1
                    continue
            else:
                dates = existing_dates.get(key, ())
                if len(dates) < 3 or any(not value for value in dates):
                    # Incomplete rows are removed by the UAT cleanup. Never
                    # revive them with an undated quantity update.
                    skipped_missing_dates += 1
                    continue
            branch_meta = branch_map.get(branch, {})
            monitored_pick_date = (monitoring_row or {}).get("pick_date")
            if monitored_pick_date:
                meta_key = (wave, booking)
                if meta_key not in meta_cache:
                    meta_cache[meta_key] = get_delivery_wave_meta(wave, booking)
                meta = dict(meta_cache[meta_key])
                # Wave_Monitoring alone authorizes report dates. Ignore stale
                # dates from Booking & Wave when the Wave is no longer there.
                meta["pick_date"] = monitored_pick_date
            else:
                meta = {}
            pick_date = monitored_pick_date
            if not target_was_existing:
                target_row = current_append_row
                current_append_row += 1
                existing_map[key] = target_row
                inserted_new_rows = True
            box_values = [[
                _history_int(summary.get("m")),
                _history_int(summary.get("red")),
                _history_int(summary.get("blue")),
                _history_int(summary.get("green")),
                _history_int(summary.get("black")),
                _history_int(summary.get("total")),
            ]]
            if target_was_existing and (
                    not monitored_pick_date
                    or (monitoring_row or {}).get("date_source") == "TMS_HISTORY"):
                # Wave_Monitoring is replaced over time. Preserve dates and
                # descriptive fields when updating completed history; TMS is
                # only the fallback date source for missing rows.
                batch_data.append({
                    "range": f"'{UAT_REPORT_TEST_SHEET_NAME}'!O{target_row}:T{target_row}",
                    "values": box_values,
                })
                continue
            order_date, delivery_date = delivery_business_dates(pick_date)
            if not (order_date and delivery_date):
                skipped_missing_dates += 1
                continue
            row = [[
                target_row - 1,
                order_date.isoformat(),
                pick_date.isoformat(),
                delivery_date.isoformat(),
                str(meta.get("carrier") or "").strip(),
                str(meta.get("sender") or "").strip(),
                str(meta.get("plate") or "").strip(),
                booking,
                member_data_bu(summary.get("bu")),
                wave,
                branch,
                clean_branch_display_name(summary.get("branch_name")),
                branch_meta.get("province", ""),
                branch_meta.get("region", ""),
                *box_values[0],
            ]]
            batch_data.append({"range": f"'{UAT_REPORT_TEST_SHEET_NAME}'!A{target_row}:T{target_row}", "values": row})
            existing_dates[key] = (order_date.isoformat(), pick_date.isoformat(), delivery_date.isoformat())

        if not batch_data:
            if skipped_missing_dates:
                print(f"⚠️ UAT report skipped rows without three confirmed dates | {skipped_missing_dates}")
            return
        base = f"https://sheets.googleapis.com/v4/spreadsheets/{UAT_REPORT_TEST_SPREADSHEET_ID}"
        if inserted_new_rows:
            # Google Sheets starts new tabs at 1,000 rows; extend before writing.
            required_last_row = current_append_row - 1
            metadata_response = session.get(
                base,
                params={"fields": "sheets(properties(sheetId,title,gridProperties(rowCount)))"},
                timeout=SHEETS_HTTP_TIMEOUT,
            )
            metadata_response.raise_for_status()
            target_properties = next((
                sheet.get("properties", {})
                for sheet in metadata_response.json().get("sheets", [])
                if int(sheet.get("properties", {}).get("sheetId", -1)) == UAT_REPORT_TEST_SHEET_ID
            ), {})
            current_row_count = int(target_properties.get("gridProperties", {}).get("rowCount", 0) or 0)
            if required_last_row > current_row_count:
                expand_response = session.post(f"{base}:batchUpdate", json={"requests": [{
                    "appendDimension": {
                        "sheetId": UAT_REPORT_TEST_SHEET_ID,
                        "dimension": "ROWS",
                        "length": required_last_row - current_row_count,
                    }
                }]}, timeout=SHEETS_HTTP_TIMEOUT)
                expand_response.raise_for_status()
            # Remember an append even if this repair call is not the final batch.
            uat_report_test_row_cache["sort_pending"] = True
        response = session.post(
            f"{base}/values:batchUpdate",
            json={"valueInputOption": "USER_ENTERED", "data": batch_data}, timeout=SHEETS_HTTP_TIMEOUT
        )
        response.raise_for_status()
        if sort_after_insert and (inserted_new_rows or sort_pending):
            # Expand/sort/re-number only when adding keys. Updating existing
            # split rows must not sort 21k report rows on every save.
            final_row = max(last_data_row, current_append_row - 1)
            sort_response = session.post(f"{base}:batchUpdate", json={"requests": [
                {"repeatCell": {
                    "range": {"sheetId": UAT_REPORT_TEST_SHEET_ID, "startRowIndex": 1,
                              "endRowIndex": final_row, "startColumnIndex": 1, "endColumnIndex": 4},
                    "cell": {"userEnteredFormat": {"numberFormat": {"type": "DATE", "pattern": "dd/MM/yyyy"}}},
                    "fields": "userEnteredFormat.numberFormat"
                }},
                {"sortRange": {
                    "range": {"sheetId": UAT_REPORT_TEST_SHEET_ID, "startRowIndex": 1,
                              "endRowIndex": final_row, "startColumnIndex": 0, "endColumnIndex": 20},
                    "sortSpecs": [{"dimensionIndex": 2, "sortOrder": "ASCENDING"}]
                }},
            ]}, timeout=SHEETS_HTTP_TIMEOUT)
            sort_response.raise_for_status()
            sequence_values = [[row_no - 1] for row_no in range(2, final_row + 1)]
            sequence_response = session.post(f"{base}/values:batchUpdate", json={
                "valueInputOption": "RAW",
                "data": [{"range": f"'{UAT_REPORT_TEST_SHEET_NAME}'!A2:A{final_row}", "values": sequence_values}],
            }, timeout=SHEETS_HTTP_TIMEOUT)
            sequence_response.raise_for_status()
            uat_report_test_row_cache.update({"existing_map": {}, "existing_dates": {}, "last_data_row": 1,
                                              "expires_at": 0.0, "sort_pending": False})
        else:
            # Existing keys kept their row positions, or a repair batch is
            # still appending unsorted rows. Keep the index warm until its
            # final batch performs the single table sort.
            uat_report_test_row_cache.update({
                "existing_map": existing_map,
                "existing_dates": existing_dates,
                "last_data_row": current_append_row - 1 if inserted_new_rows else last_data_row,
                "expires_at": time.time() + SHEET_ROW_CACHE_TTL_SECONDS,
                "sort_pending": sort_pending or inserted_new_rows,
            })
        dashboard_operations_cache.update({"expires_at": 0.0, "rows": []})
        print(f"⚡ UAT test Delivery report updated | {len(batch_data)} rows; skipped_missing_dates={skipped_missing_dates}")


def delete_uat_report_incomplete_date_rows(session=None) -> int:
    """Remove UAT Delivery report rows missing any of the three required dates."""
    session = session or get_sheets_session()
    with delivery_report_lock:
        rows = _sheet_values(session, UAT_REPORT_TEST_SPREADSHEET_ID,
                             f"'{UAT_REPORT_TEST_SHEET_NAME}'!A:T")
        incomplete_rows = []
        empty_rows = []
        last_data_row = 1
        for row_number, raw_row in enumerate(rows[1:], start=2):
            row = list(raw_row) + [""] * max(0, 20 - len(raw_row))
            if not any(str(value or "").strip() for value in row):
                empty_rows.append(row_number)
                continue
            last_data_row = row_number
            if any(_parse_report_date(row[index]) is None for index in (1, 2, 3)):
                incomplete_rows.append(row_number)

        if not incomplete_rows:
            return 0

        # Compact only empty gaps inside the report data block so sorting and
        # sequence renumbering cannot turn blank rows into numbered records.
        removal_rows = sorted(set(incomplete_rows) | {
            row_number for row_number in empty_rows if row_number < last_data_row
        })

        # Coalesce adjacent spreadsheet rows, then delete from bottom to top so
        # row indices from the original read remain valid throughout the batch.
        grouped_ranges = []
        range_start = range_end = removal_rows[0]
        for row_number in removal_rows[1:]:
            if row_number == range_end + 1:
                range_end = row_number
                continue
            grouped_ranges.append((range_start, range_end))
            range_start = range_end = row_number
        grouped_ranges.append((range_start, range_end))
        grouped_ranges.reverse()

        base = f"https://sheets.googleapis.com/v4/spreadsheets/{UAT_REPORT_TEST_SPREADSHEET_ID}"
        for offset in range(0, len(grouped_ranges), 400):
            requests = [{"deleteDimension": {
                "range": {
                    "sheetId": UAT_REPORT_TEST_SHEET_ID,
                    "dimension": "ROWS",
                    "startIndex": start_row - 1,
                    "endIndex": end_row,
                }
            }} for start_row, end_row in grouped_ranges[offset:offset + 400]]
            response = session.post(f"{base}:batchUpdate", json={"requests": requests},
                                    timeout=SHEETS_HTTP_TIMEOUT)
            response.raise_for_status()

        final_row = max(1, last_data_row - len(removal_rows))
        if final_row >= 2:
            requests = [
                {"repeatCell": {
                    "range": {"sheetId": UAT_REPORT_TEST_SHEET_ID, "startRowIndex": 1,
                              "endRowIndex": final_row, "startColumnIndex": 1, "endColumnIndex": 4},
                    "cell": {"userEnteredFormat": {"numberFormat": {"type": "DATE", "pattern": "dd/MM/yyyy"}}},
                    "fields": "userEnteredFormat.numberFormat",
                }},
                {"sortRange": {
                    "range": {"sheetId": UAT_REPORT_TEST_SHEET_ID, "startRowIndex": 1,
                              "endRowIndex": final_row, "startColumnIndex": 0, "endColumnIndex": 20},
                    "sortSpecs": [{"dimensionIndex": 2, "sortOrder": "ASCENDING"}],
                }},
            ]
            response = session.post(f"{base}:batchUpdate", json={"requests": requests},
                                    timeout=SHEETS_HTTP_TIMEOUT)
            response.raise_for_status()
            response = session.post(f"{base}/values:batchUpdate", json={
                "valueInputOption": "RAW",
                "data": [{"range": f"'{UAT_REPORT_TEST_SHEET_NAME}'!A2:A{final_row}",
                          "values": [[row_no - 1] for row_no in range(2, final_row + 1)]}],
            }, timeout=SHEETS_HTTP_TIMEOUT)
            response.raise_for_status()

        uat_report_test_row_cache.update({
            "existing_map": {}, "existing_dates": {}, "last_data_row": 1,
            "expires_at": 0.0, "sort_pending": False,
        })
        dashboard_operations_cache.update({"expires_at": 0.0, "rows": []})
        print(f"🧹 UAT Delivery report removed {len(incomplete_rows)} rows missing confirmed dates; compacted {len(removal_rows) - len(incomplete_rows)} empty rows")
        return len(incomplete_rows)


def delete_uat_report_test_summaries(keys: list) -> int:
    """Delete only exact Booking+Wave+Branch rows removed by floor operations."""
    wanted = {
        _uat_report_key(item.get("booking"), item.get("wave"), item.get("branch"))
        for item in keys or [] if isinstance(item, dict)
    }
    # A blank Booking would make a hide ambiguous when one Wave is split across
    # multiple Bookings. Never broaden a delete to every row for that Wave.
    wanted = {key for key in wanted if key[0] and key[1] and key[2]}
    if not wanted:
        return 0

    session = get_sheets_session()
    with delivery_report_lock:
        rows = _sheet_values(session, UAT_REPORT_TEST_SPREADSHEET_ID,
                             f"'{UAT_REPORT_TEST_SHEET_NAME}'!A:T")
        matching_rows = []
        last_data_row = 1
        for row_number, raw_row in enumerate(rows[1:], start=2):
            row = list(raw_row) + [""] * max(0, 20 - len(raw_row))
            if any(str(value or "").strip() for value in row):
                last_data_row = row_number
            key = _uat_report_key(row[7], row[9], row[10])
            if key in wanted:
                matching_rows.append(row_number)
        if not matching_rows:
            return 0

        base = f"https://sheets.googleapis.com/v4/spreadsheets/{UAT_REPORT_TEST_SPREADSHEET_ID}"
        requests = [{"deleteDimension": {
            "range": {
                "sheetId": UAT_REPORT_TEST_SHEET_ID,
                "dimension": "ROWS",
                "startIndex": row_number - 1,
                "endIndex": row_number,
            }
        }} for row_number in sorted(matching_rows, reverse=True)]
        final_row = max(1, last_data_row - len(matching_rows))
        if final_row >= 2:
            requests.extend([
                {"repeatCell": {
                    "range": {"sheetId": UAT_REPORT_TEST_SHEET_ID, "startRowIndex": 1,
                              "endRowIndex": final_row, "startColumnIndex": 1, "endColumnIndex": 4},
                    "cell": {"userEnteredFormat": {"numberFormat": {"type": "DATE", "pattern": "dd/MM/yyyy"}}},
                    "fields": "userEnteredFormat.numberFormat",
                }},
                {"sortRange": {
                    "range": {"sheetId": UAT_REPORT_TEST_SHEET_ID, "startRowIndex": 1,
                              "endRowIndex": final_row, "startColumnIndex": 0, "endColumnIndex": 20},
                    "sortSpecs": [{"dimensionIndex": 2, "sortOrder": "ASCENDING"}],
                }},
            ])
        response = session.post(f"{base}:batchUpdate", json={"requests": requests}, timeout=SHEETS_HTTP_TIMEOUT)
        response.raise_for_status()
        if final_row >= 2:
            sequence_response = session.post(f"{base}/values:batchUpdate", json={
                "valueInputOption": "RAW",
                "data": [{"range": f"'{UAT_REPORT_TEST_SHEET_NAME}'!A2:A{final_row}",
                          "values": [[row_no - 1] for row_no in range(2, final_row + 1)]}],
            }, timeout=SHEETS_HTTP_TIMEOUT)
            sequence_response.raise_for_status()
        uat_report_test_row_cache.update({
            "existing_map": {}, "existing_dates": {}, "last_data_row": 1,
            "expires_at": 0.0, "sort_pending": False,
        })
        dashboard_operations_cache.update({"expires_at": 0.0, "rows": []})
        print(f"🧹 UAT Delivery report removed {len(matching_rows)} obsolete rows")
        return len(matching_rows)


def sync_uat_delivery_report_summaries(summaries: list):
    """Upsert visible rows and remove explicitly hidden Booking rows in UAT report."""
    normalized = [normalize_report_summary(summary) for summary in summaries or []]
    hidden = [summary for summary in normalized if summary.get("is_hidden")]
    visible = [summary for summary in normalized
               if not summary.get("is_hidden")
               and (summary.get("total", 0) > 0 or summary.get("allow_zero_update"))]
    with delivery_report_lock:
        if hidden:
            delete_uat_report_test_summaries(hidden)
        if visible:
            write_uat_report_test_summaries(visible)


UAT_REPORT_RECONCILE_INTERVAL_SECONDS = max(
    5 * 60, int(os.environ.get("UAT_REPORT_RECONCILE_INTERVAL_SECONDS", "900"))
)
uat_report_reconcile_wakeup = threading.Event()
uat_report_reconcile_started = False
uat_report_reconcile_start_lock = Lock()
uat_report_reconcile_state_lock = Lock()
uat_report_reconcile_state = {
    "last_started_at": 0.0,
    "last_completed_at": 0.0,
    "last_missing": 0,
    "last_skipped": 0,
    "last_error": "",
}


def _read_uat_report_keys(session) -> set:
    """Read dated identities only; incomplete rows must not block restoration."""
    rows = _sheet_values(session, UAT_REPORT_TEST_SPREADSHEET_ID,
                         f"'{UAT_REPORT_TEST_SHEET_NAME}'!B:K")
    keys = set()
    for raw_row in rows[1:]:
        row = list(raw_row) + [""] * max(0, 10 - len(raw_row))
        if any(not str(value or "").strip() for value in row[:3]):
            continue
        key = _uat_report_key(row[6], row[8], row[9])
        if key[1] and key[2]:
            keys.add(key)
    return keys


def _member_history_report_summary(row: dict) -> dict:
    """Convert one Member Data row to the report's five box fields."""
    summary = {
        "wave": row.get("wave"),
        "branch": row.get("branch"),
        "branch_name": row.get("branch_name"),
        "bu": row.get("bu"),
        "label_count": row.get("label_count"),
        "m": row.get("m"),
        "red": row.get("red"),
        "blue": row.get("blue"),
        "green": row.get("green"),
        "black": row.get("black"),
        "pallet": row.get("pallet"),
    }
    # Legacy rows may have only the old Total column. The document builder
    # treats that total as M, so recovery must use the same rule.
    component_total = sum(_history_int(summary.get(field)) for field in REPORT_BOX_FIELDS)
    if component_total <= 0 and _history_int(row.get("total")) > 0:
        summary["m"] = _history_int(row.get("total"))
    return normalize_report_summary(summary)


def _build_uat_delivery_report_candidates(
    wave_monitoring_rows: Optional[dict] = None,
    existing_report_keys: Optional[set] = None,
) -> list:
    """Build candidates from Wave_Monitoring plus safe recent TMS history."""
    history = load_member_history()
    if wave_monitoring_rows is None:
        wave_monitoring_rows = load_uat_report_date_sources()
    # A cold Render worker may have no full Member Data snapshot yet, or the
    # full export may be temporarily incomplete. Restore only missing, recent
    # TMS pairs by reading their individual Waves instead of downloading the
    # entire 144k-row sheet or abandoning the report repair.
    existing_pairs = {
        (str(key[1]), str(key[2]).strip().upper())
        for key in (existing_report_keys or set())
        if len(key) >= 3
    }
    missing_tms_pairs = {
        pair for pair, source in wave_monitoring_rows.items()
        if (source or {}).get("date_source") == "TMS_HISTORY"
        and pair not in existing_pairs
        and pair not in history
    }
    if missing_tms_pairs:
        for wave in sorted({pair[0] for pair in missing_tms_pairs}):
            for row in fetch_member_history_rows_for_wave(wave):
                pair = (str(row.get("wave") or ""), str(row.get("branch") or "").strip().upper())
                if pair in missing_tms_pairs:
                    history[pair] = row
    if not history:
        return []
    assignments = {}
    for (move_wave, move_branch), move in get_booking_branch_assignments().items():
        wave_digits = re.sub(r"\D", "", str(move_wave or ""))
        branch = str(move_branch or "").strip().upper()
        if wave_digits and branch:
            assignments[(str(int(wave_digits)), branch)] = move
    split_records = get_booking_branch_splits()
    actual_records = get_booking_branch_actuals()
    actuals_by_pair = {}
    for (actual_wave, actual_branch, _actual_booking), actual in actual_records.items():
        actuals_by_pair.setdefault((actual_wave, actual_branch), []).append(actual)
    splits_by_pair = {}
    for (split_wave, split_branch, _target), split in split_records.items():
        if not _uat_event_is_active(split.get("Is_Active", True)):
            continue
        wave_digits = re.sub(r"\D", "", str(split_wave or ""))
        wave = str(int(wave_digits)) if wave_digits else ""
        branch = str(split_branch).strip().upper()
        if wave and branch:
            splits_by_pair.setdefault((wave, branch), []).append(split)

    candidates = []
    all_pairs = (set(history) | set(splits_by_pair) | set(actuals_by_pair)) & set(wave_monitoring_rows)
    for wave, branch in sorted(all_pairs):
        monitoring_row = wave_monitoring_rows[(wave, branch)]
        native_booking = str(monitoring_row.get("booking") or "").strip().upper()
        if not native_booking:
            continue
        raw = history.get((wave, branch))
        summary = _member_history_report_summary(raw) if raw else normalize_report_summary({
            "wave": wave, "branch": branch, "branch_name": branch, "bu": "Unknown",
        })
        actual_pair = actuals_by_pair.get((wave, branch)) or []
        if actual_pair:
            for actual in actual_pair:
                candidate = copy.deepcopy(summary)
                candidate.update({
                    "booking": str(actual.get("Booking_No") or "").strip().upper(),
                    "booking_actual": True,
                    "branch_name": str(actual.get("Branch_Name") or summary.get("branch_name") or branch),
                    "bu": member_data_bu(actual.get("BU") or summary.get("bu")),
                    "label_count": _history_int(actual.get("Label_Count") or summary.get("label_count")),
                    **{field: _history_int(actual.get(ACTUAL_VALUE_COLUMNS[field])) for field in ACTUAL_FIELDS},
                    "is_hidden": str(actual.get("Is_Hidden") or "").strip().lower() in ("1", "true", "yes"),
                    "allow_zero_update": True,
                })
                candidate["total"] = sum(candidate[field] for field in REPORT_BOX_FIELDS)
                if candidate["total"] <= 0:
                    candidate["is_hidden"] = True
                candidates.append(normalize_report_summary(candidate))
            continue
        assignment = assignments.get((wave, branch)) or {}
        assigned_booking = str(assignment.get("Assigned_Booking") or "").strip().upper()
        active_splits = [
            split for split in splits_by_pair.get((str(wave), branch), [])
            if not str(split.get("Source_Booking") or "").strip()
            or re.sub(r"\s+", "", str(split.get("Source_Booking") or "").upper())
            == re.sub(r"\s+", "", native_booking)
        ]

        # A later explicit full move supersedes the old split allocations for
        # report reconstruction, just as it does in the Booking document.
        if active_splits and not assigned_booking:
            source_booking = str(active_splits[0].get("Source_Booking") or native_booking).strip().upper()
            allocated = {field: 0 for field in (*REPORT_BOX_FIELDS, "pallet")}
            for split in active_splits:
                target_booking = str(split.get("Target_Booking") or "").strip().upper()
                if not target_booking:
                    continue
                target = copy.deepcopy(summary)
                target.update({
                    "booking": target_booking,
                    "booking_split": True,
                    "m": _history_int(split.get("M_Count")),
                    "red": _history_int(split.get("Red_Count")),
                    "blue": _history_int(split.get("Blue_Count")),
                    "green": _history_int(split.get("Green_Count")),
                    "black": _history_int(split.get("Black_Count")),
                    "pallet": _history_int(split.get("Pallet_Count")),
                })
                target = normalize_report_summary(target)
                if target.get("total", 0) > 0:
                    candidates.append(target)
                for field in (*REPORT_BOX_FIELDS, "pallet"):
                    allocated[field] += int(target.get(field) or 0)
            remaining = copy.deepcopy(summary)
            remaining["booking"] = source_booking
            remaining["booking_split"] = True
            for field in (*REPORT_BOX_FIELDS, "pallet"):
                remaining[field] = max(0, int(summary.get(field) or 0) - allocated[field])
            remaining = normalize_report_summary(remaining)
            # Keep a zero source candidate too: if every box was allocated,
            # reconciliation must clear an existing stale source row.
            if raw is not None:
                remaining["is_hidden"] = remaining.get("total", 0) <= 0
                candidates.append(remaining)
            continue

        if int(summary.get("total") or 0) <= 0:
            continue
        summary["booking"] = assigned_booking or native_booking
        summary = normalize_report_summary(summary)
        if summary.get("booking") and summary.get("total", 0) > 0:
            candidates.append(summary)
    return candidates


def reconcile_uat_delivery_report(force: bool = False) -> dict:
    """Restore missing report rows and repair split rows from durable split events."""
    now = time.time()
    with uat_report_reconcile_state_lock:
        if not force and now - float(uat_report_reconcile_state.get("last_started_at") or 0) < UAT_REPORT_RECONCILE_INTERVAL_SECONDS:
            return {"status": "throttled"}
        uat_report_reconcile_state["last_started_at"] = now
    try:
        session = get_sheets_session()
        incomplete_dates_deleted = delete_uat_report_incomplete_date_rows(session)
        existing_keys = _read_uat_report_keys(session)
        wave_monitoring_rows = load_uat_report_date_sources()
        actual_records = get_booking_branch_actuals(force_refresh=True)
        actual_all_pairs = list(dict.fromkeys((key[0], key[1]) for key in actual_records))
        try:
            reconcile_booking_actual_member_data(actual_all_pairs, actual_records)
        except Exception as exc:
            print(f"⚠️ Member Data actual-allocation repair pending: {str(exc)[:180]}")
        candidates = _build_uat_delivery_report_candidates(wave_monitoring_rows, existing_keys)
        upserts = []
        deletions = []
        actual_pairs = {(key[0], key[1]) for key in actual_records if (key[0], key[1]) in wave_monitoring_rows}
        expected_actual_keys = {
            _uat_report_key(key[2], key[0], key[1])
            for key in actual_records if (key[0], key[1]) in actual_pairs
        }
        # Once an explicit actual-allocation ledger exists, stale rows under any
        # former Booking for that Wave+branch must not survive reconciliation.
        for existing_key in existing_keys:
            if (existing_key[1], existing_key[2]) in actual_pairs and existing_key not in expected_actual_keys:
                deletions.append({"booking": existing_key[0], "wave": existing_key[1], "branch": existing_key[2]})
        missing_count = 0
        repaired_split_count = 0
        seen = set()
        skipped = 0
        for candidate in candidates:
            candidate = normalize_report_summary(candidate)
            key = _uat_report_key(candidate.get("booking"), candidate.get("wave"), candidate.get("branch"))
            if not key[1] or not key[2] or key in seen:
                continue
            is_split_snapshot = bool(candidate.get("booking_split"))
            if not candidate.get("booking_split"):
                candidate = normalize_report_summary(apply_document_override_to_summary(candidate))
            if key in existing_keys and not is_split_snapshot and not candidate.get("is_hidden"):
                continue
            seen.add(key)
            if candidate.get("is_hidden"):
                deletions.append({"booking": key[0], "wave": key[1], "branch": key[2]})
                skipped += 1
                continue
            if int(candidate.get("total") or 0) <= 0 and not (is_split_snapshot and key in existing_keys):
                skipped += 1
                continue
            upserts.append(candidate)
            if key in existing_keys:
                repaired_split_count += 1
            else:
                missing_count += 1

        if upserts:
            uat_report_test_row_cache.update({"existing_map": {}, "existing_dates": {},
                                              "last_data_row": 1, "expires_at": 0.0})
            chunk_size = 400
            for offset in range(0, len(upserts), chunk_size):
                end = min(offset + chunk_size, len(upserts))
                write_uat_report_test_summaries(
                    upserts[offset:end], sort_after_insert=end == len(upserts),
                    wave_monitoring_rows=wave_monitoring_rows,
                )
        unique_deletions = list({
            _uat_report_key(item.get("booking"), item.get("wave"), item.get("branch")): item
            for item in deletions
        }.values())
        deleted_count = delete_uat_report_test_summaries(unique_deletions) if unique_deletions else 0
        result = {"status": "completed", "candidates": len(candidates),
                  "missing": missing_count, "repaired_splits": repaired_split_count,
                  "upserts": len(upserts), "deleted": deleted_count,
                  "deleted_incomplete_dates": incomplete_dates_deleted,
                  "skipped": skipped}
        with uat_report_reconcile_state_lock:
            uat_report_reconcile_state.update({
                "last_completed_at": time.time(), "last_missing": missing_count,
                "last_repaired_splits": repaired_split_count,
                "last_skipped": skipped, "last_error": "",
            })
        if upserts or deleted_count or incomplete_dates_deleted:
            print(f"♻️ UAT Delivery report repair | restored={missing_count} repaired_splits={repaired_split_count} deleted={deleted_count} deleted_incomplete_dates={incomplete_dates_deleted} skipped={skipped}")
        return result
    except Exception as exc:
        with uat_report_reconcile_state_lock:
            uat_report_reconcile_state.update({"last_completed_at": time.time(), "last_error": str(exc)[:300]})
        print(f"⚠️ UAT Delivery report repair skipped: {exc}")
        return {"status": "error", "error": str(exc)[:300]}


def request_uat_report_reconcile(force: bool = False):
    """Signal repair in the background; never delay document searches."""
    now = time.time()
    with uat_report_reconcile_state_lock:
        last = float(uat_report_reconcile_state.get("last_started_at") or 0)
        if not force and now - last < UAT_REPORT_RECONCILE_INTERVAL_SECONDS:
            return
    uat_report_reconcile_wakeup.set()


def uat_report_reconcile_worker_loop():
    while True:
        uat_report_reconcile_wakeup.wait(timeout=UAT_REPORT_RECONCILE_INTERVAL_SECONDS)
        uat_report_reconcile_wakeup.clear()
        reconcile_uat_delivery_report()


def ensure_uat_report_reconcile_started():
    global uat_report_reconcile_started
    with uat_report_reconcile_start_lock:
        if uat_report_reconcile_started:
            return
        threading.Thread(target=uat_report_reconcile_worker_loop, daemon=True,
                         name="uat-report-reconcile").start()
        uat_report_reconcile_started = True
        uat_report_reconcile_wakeup.set()


def summarize_branch_for_member_data(wave_data: dict, branch: str) -> dict:
    items = [item for item in wave_data.get("lpn_list", []) if str(item.get("branch") or "").strip().upper() == branch]
    # ตัดเฉพาะ transaction ที่ซ้ำกันทุกมิติจาก network retry แต่ LPN เดิมคนละพาเลทยังนับแยกตามปกติ
    unique_items = []
    seen_item_keys = set()
    for item in items:
        breakdown = item.get("color_breakdown") or []
        breakdown_key = (json.dumps(breakdown, sort_keys=True, ensure_ascii=False, default=str)
                         if isinstance(breakdown, (dict, list)) else str(breakdown))
        item_key = (
            str(item.get("lpn") or "").strip().upper(), str(item.get("status") or ""),
            int(item.get("qty") or 0), str(item.get("scan_type") or "").strip().upper(),
            str(item.get("color") or "").strip().upper(), int(item.get("pallet_no") or 0), breakdown_key,
        )
        if item_key in seen_item_keys:
            continue
        seen_item_keys.add(item_key)
        unique_items.append(item)
    items = unique_items
    split_summary = next((item.get("booking_split_summary") for item in items if item.get("booking_split_summary")), None)
    if split_summary:
        first = items[0] if items else {}
        totals = {field: max(0, int(split_summary.get(field) or 0)) for field in ("m", "red", "blue", "green", "black")}
        return {
            "wave": str(int(str(wave_data.get("wave_no") or 0))),
            "booking": str(wave_data.get("booking_no") or "").strip().upper(),
            "branch": branch, "branch_name": first.get("branch_name") or branch,
            "bu": member_data_bu(first.get("owner")), "label_count": len(items),
            **totals, "total": sum(totals.values()), "pallet": max(0, int(split_summary.get("pallet") or 0))
        }
    totals = {"m": 0, "red": 0, "blue": 0, "green": 0, "black": 0}
    def add(color, scan_type, qty, lpn=""):
        color = str(color or "None").upper(); scan_type = str(scan_type or "").upper(); prefix = str(lpn or "")[:2].upper()
        if prefix in DIRECT_QTY_PREFIXES or scan_type == "CARTON" or color in ("REUSE", "NONE", ""):
            totals["m"] += qty
        elif color == "RED": totals["red"] += qty
        elif color == "BLUE": totals["blue"] += qty
        elif color == "GREEN": totals["green"] += qty
        elif color == "BLACK": totals["black"] += qty
        else: totals["m"] += qty
    combined_children = {
        str(item.get("lpn") or "").strip().upper(): str(item.get("scan_type") or "").split(":", 1)[1].strip().upper()
        for item in items
        if str(item.get("scan_type") or "").upper().startswith("COMBINE:")
        and ":" in str(item.get("scan_type") or "")
    }
    combined_masters = set(combined_children.values())
    # หน้าจอถือ Combine หนึ่งกลุ่มเป็นภาชนะจริง 1 ใบ แม้ Master จะยังเป็น Pending
    # จึงนับจากรายการลูกที่สแกนแล้วหนึ่งครั้งต่อ Master ก่อน แล้วข้ามทั้งลูกและ Master ในลูปหลัก
    for master_lpn in combined_masters:
        master_item = next((item for item in items if str(item.get("lpn") or "").strip().upper() == master_lpn
                            and item.get("status") == "Scanned"), None)
        child_item = next((item for item in items if combined_children.get(str(item.get("lpn") or "").strip().upper()) == master_lpn
                           and item.get("status") == "Scanned"), None)
        physical_item = master_item or child_item
        if physical_item:
            physical_breakdown = physical_item.get("color_breakdown") or []
            if isinstance(physical_breakdown, str):
                parsed = []
                for part in physical_breakdown.split("|"):
                    bits = part.split("~", 2)
                    if len(bits) >= 2:
                        parsed.append({"color": bits[0], "qty": _history_int(bits[1]),
                                       "type": bits[2] if len(bits) > 2 else physical_item.get("scan_type")})
                physical_breakdown = parsed
            first_part = physical_breakdown[0] if physical_breakdown else {}
            add(first_part.get("color") or physical_item.get("color"),
                first_part.get("type") or physical_item.get("scan_type"), 1,
                master_lpn)
    for item in items:
        if item.get("status") != "Scanned": continue
        lpn = str(item.get("lpn") or "").strip().upper(); scan_type = str(item.get("scan_type") or "")
        if lpn in combined_children or lpn in combined_masters:
            continue
        qty = int(item.get("qty") or 0)
        prefix = lpn[:2].upper()
        # PP/SP (Direct Qty Pallets): Frontend นับ qty รวม 1 ครั้ง ไม่วน breakdown
        # ต้องทำเหมือนกันใน Backend มิฉะนั้นยอดจะพองขึ้นถ้า breakdown มีหลาย part
        if prefix in DIRECT_QTY_PREFIXES:
            totals["m"] += qty
            continue
        breakdown = item.get("color_breakdown") or []
        if isinstance(breakdown, str):
            parsed = []
            for part in breakdown.split("|"):
                bits = part.split("~", 2)
                if len(bits) >= 2: parsed.append({"color": bits[0], "qty": _history_int(bits[1]), "type": bits[2] if len(bits) > 2 else scan_type})
            breakdown = parsed
        if not breakdown:
            add(item.get("color"), scan_type, qty, lpn)
        else:
            for part in breakdown: add(part.get("color"), part.get("type"), _history_int(part.get("qty")), lpn)
    first = items[0] if items else {}
    scanned_items = [item for item in items if item.get("status") == "Scanned"]
    pallet_nos = {int(item.get("pallet_no") or 0) for item in scanned_items if int(item.get("pallet_no") or 0) > 0}
    if not pallet_nos:
        pallet_nos = {int(no) for item in scanned_items for no in (item.get("branch_pallet_nos") or []) if int(no) > 0}
    wave_key = str(int(str(wave_data.get("wave_no") or 0)))
    assignment = get_booking_branch_assignments().get((wave_key, branch))
    current_booking = str((assignment or {}).get("Assigned_Booking") or wave_data.get("booking_no") or "").strip().upper()
    return {"wave": wave_key, "booking": current_booking, "branch": branch,
            "branch_name": first.get("branch_name") or branch, "bu": member_data_bu(first.get("owner")),
            "label_count": len({str(item.get("lpn") or "") for item in items if item.get("lpn")}),
            **totals, "total": sum(totals.values()), "pallet": len(pallet_nos)}


def apply_document_override_to_summary(summary: dict) -> dict:
    """Apply only an intentional document override to a calculated scanner summary."""
    result = copy.deepcopy(summary)
    wave = str(result.get("wave") or "").strip()
    branch = str(result.get("branch") or "").strip().upper()
    if not wave or not branch:
        return result
    override = (get_document_overrides_for_wave(wave, result.get("booking")) or {}).get(branch) or {}
    if not override:
        return result
    for field in ("m", "red", "blue", "green", "black", "pallet"):
        if override.get(field) is not None:
            result[field] = max(0, int(override.get(field) or 0))
    result["total"] = sum(int(result.get(field) or 0) for field in ("m", "red", "blue", "green", "black"))
    result["is_hidden"] = bool(override.get("is_hidden", False))
    result["allow_zero_update"] = True
    return result


# ==================== RELIABLE REPORT SYNC COORDINATOR ====================
# API requests acknowledge the scanner immediately. A single background worker then
# coalesces rapid changes and writes the latest totals to both operational Sheets.
REPORT_SYNC_FAST_DELAY_SECONDS = 0.15
REPORT_SYNC_RECONCILE_DELAY_SECONDS = 1.75
REPORT_SYNC_MAX_DEBOUNCE_SECONDS = 3.0
report_sync_pending = {}
report_sync_pending_lock = Lock()
report_sync_wakeup = threading.Event()
report_sync_worker_started = False
report_sync_worker_start_lock = Lock()
REPORT_BOX_FIELDS = ("m", "red", "blue", "green", "black")


def normalize_report_summary(raw: dict, wave: str = "", branch: str = "") -> dict:
    """Normalize one report snapshot and always recalculate the box total."""
    summary = copy.deepcopy(raw or {})
    clean_wave = re.sub(r"\D", "", str(wave or summary.get("wave") or ""))
    summary["wave"] = str(int(clean_wave)) if clean_wave else ""
    summary["branch"] = str(branch or summary.get("branch") or "").strip().upper()
    for field in ("label_count", *REPORT_BOX_FIELDS, "pallet"):
        try:
            summary[field] = max(0, int(float(summary.get(field) or 0)))
        except (TypeError, ValueError):
            summary[field] = 0
    summary["total"] = sum(summary[field] for field in REPORT_BOX_FIELDS)
    summary["booking"] = str(summary.get("booking") or "").strip().upper()
    summary["branch_name"] = str(summary.get("branch_name") or summary["branch"]).strip()
    summary["bu"] = member_data_bu(summary.get("bu"))
    return summary




def _report_sync_key(wave: str, branch: str, mode: str, booking: str = "") -> tuple:
    clean_wave = re.sub(r"\D", "", str(wave or ""))
    booking_key = re.sub(r"\s+", "", str(booking or "").upper())
    return (str(int(clean_wave)) if clean_wave else "", str(branch or "").strip().upper(), mode, booking_key)


def queue_report_summary_snapshots(summaries: list, delay_seconds: float = REPORT_SYNC_FAST_DELAY_SECONDS):
    """Queue exact report totals; split Booking rows remain separate for one Wave+Branch."""
    now = time.time()
    with report_sync_pending_lock:
        for raw in summaries or []:
            summary = normalize_report_summary(raw)
            # Automatic zero snapshots are ignored; an intentional zero correction may clear an existing row.
            if summary.get("total", 0) <= 0 and not summary.get("allow_zero_update"):
                continue
            key = _report_sync_key(summary.get("wave"), summary.get("branch"), "snapshot", summary.get("booking"))
            if not key[0] or not key[1]:
                continue
            previous = report_sync_pending.get(key) or {}
            first_at = float(previous.get("first_at") or now)
            report_sync_pending[key] = {
                "mode": "snapshot",
                "wave": key[0],
                "branch": key[1],
                "booking": key[3],
                "summary": summary,
                "first_at": first_at,
                "due_at": min(now + max(0.0, delay_seconds), first_at + REPORT_SYNC_MAX_DEBOUNCE_SECONDS),
                "attempts": int(previous.get("attempts") or 0),
            }
    report_sync_wakeup.set()


def queue_delivery_report_snapshots(summaries: list, delay_seconds: float = 0.0):
    """Queue a verified document-open snapshot for Delivery report only."""
    now = time.time()
    with report_sync_pending_lock:
        for raw in summaries or []:
            summary = normalize_report_summary(raw)
            if (summary.get("total", 0) <= 0 and not summary.get("allow_zero_update")
                    and not summary.get("is_hidden")):
                continue
            key = _report_sync_key(summary.get("wave"), summary.get("branch"),
                                   "report_snapshot", summary.get("booking"))
            if not key[0] or not key[1]:
                continue
            previous = report_sync_pending.get(key) or {}
            first_at = float(previous.get("first_at") or now)
            report_sync_pending[key] = {
                "mode": "report_snapshot",
                "wave": key[0],
                "branch": key[1],
                "booking": key[3],
                "summary": summary,
                "first_at": first_at,
                "due_at": min(now + max(0.0, delay_seconds), first_at + REPORT_SYNC_MAX_DEBOUNCE_SECONDS),
                "attempts": int(previous.get("attempts") or 0),
            }
    report_sync_wakeup.set()


def queue_branch_totals_reconciliation(wave_branch_pairs, delay_seconds: float = REPORT_SYNC_RECONCILE_DELAY_SECONDS):
    """Queue a server-side recalculation from the Sheets sources."""
    now = time.time()
    with report_sync_pending_lock:
        for wave, branch in wave_branch_pairs or []:
            key = _report_sync_key(wave, branch, "reconcile")
            if not key[0] or not key[1]:
                continue
            previous = report_sync_pending.get(key) or {}
            first_at = float(previous.get("first_at") or now)
            report_sync_pending[key] = {
                "mode": "reconcile",
                "wave": key[0],
                "branch": key[1],
                "summary": None,
                "first_at": first_at,
                "due_at": min(now + max(0.0, delay_seconds), first_at + REPORT_SYNC_MAX_DEBOUNCE_SECONDS),
                "attempts": int(previous.get("attempts") or 0),
            }
    report_sync_wakeup.set()


def queue_wave_totals_reconciliation(waves, delay_seconds: float = REPORT_SYNC_RECONCILE_DELAY_SECONDS):
    """Rebuild every branch in a Wave, used after clearing document overrides."""
    now = time.time()
    with report_sync_pending_lock:
        for wave in waves or []:
            key = _report_sync_key(wave, "*", "reconcile_wave")
            if not key[0]:
                continue
            report_sync_pending[key] = {
                "mode": "reconcile_wave", "wave": key[0], "branch": "*", "summary": None,
                "first_at": now, "due_at": now + max(0.0, delay_seconds), "attempts": 0,
            }
    report_sync_wakeup.set()


def _build_reconciled_summaries(entries: list) -> list:
    summaries = []
    entries_by_wave = {}
    assignments = get_booking_branch_assignments()
    split_records = get_booking_branch_splits()
    actual_records = get_booking_branch_actuals()
    actuals_by_pair = {}
    for (actual_wave, actual_branch, _actual_booking), actual in actual_records.items():
        actuals_by_pair.setdefault((actual_wave, actual_branch), []).append(actual)
    for entry in entries:
        entries_by_wave.setdefault(entry["wave"], []).append(entry)
    for wave, wave_entries in entries_by_wave.items():
        # One fresh Sheet read per Wave, even when many branches changed together.
        fresh = get_wave_data_internal(wave, force_refresh=True)
        fresh = apply_local_overlay(wave, fresh)
        available_branches = sorted({str(item.get("branch") or "").strip().upper()
                                     for item in fresh.get("lpn_list", []) if item.get("branch")})
        requested = set()
        for entry in wave_entries:
            if entry["mode"] == "reconcile_wave":
                requested.update(available_branches)
            else:
                requested.add(entry["branch"])
        for branch in sorted(requested):
            branch_items = [item for item in fresh.get("lpn_list", [])
                            if str(item.get("branch") or "").strip().upper() == branch]
            # Google Sheets เป็นรายงานงานที่ปิดจบแล้วเท่านั้น ห้ามสร้างแถว 0/ยอดระหว่างทำงาน
            if not any(item.get("branch_closed_at") for item in branch_items):
                continue
            base = normalize_report_summary(summarize_branch_for_member_data(fresh, branch), wave, branch)
            pair_actuals = actuals_by_pair.get((wave, branch)) or []
            if pair_actuals:
                for actual in pair_actuals:
                    actual_summary = copy.deepcopy(base)
                    actual_summary.update({
                        "booking": str(actual.get("Booking_No") or "").strip().upper(),
                        "booking_actual": True,
                        **{field: _history_int(actual.get(ACTUAL_VALUE_COLUMNS[field])) for field in ACTUAL_FIELDS},
                        "is_hidden": str(actual.get("Is_Hidden") or "").strip().lower() in ("1", "true", "yes"),
                        "allow_zero_update": True,
                    })
                    actual_summary["total"] = sum(actual_summary[field] for field in REPORT_BOX_FIELDS)
                    if actual_summary["total"] <= 0:
                        actual_summary["is_hidden"] = True
                    summaries.append(normalize_report_summary(actual_summary, wave, branch))
                continue
            assignment = assignments.get((wave, branch)) or {}
            assigned_booking = str(assignment.get("Assigned_Booking") or "").strip().upper()
            if assigned_booking:
                base["booking"] = assigned_booking
                summary = normalize_report_summary(apply_document_override_to_summary(base), wave, branch)
                if summary.get("total", 0) > 0 or summary.get("allow_zero_update") or summary.get("is_hidden"):
                    summaries.append(summary)
                continue

            active_splits = [split for (split_wave, split_branch, _target), split in split_records.items()
                             if split_wave == wave and split_branch == branch
                             and _uat_event_is_active(split.get("Is_Active", True))]
            if active_splits:
                preview = {
                    "totals": {field: int(base.get(field) or 0) for field in (*REPORT_BOX_FIELDS, "pallet")},
                    "branch_name": base.get("branch_name") or branch,
                    "bu": base.get("bu"),
                    "lpn_total": base.get("label_count", len(branch_items)),
                    "closed_at": next((item.get("branch_closed_at") for item in branch_items
                                        if item.get("branch_closed_at")), ""),
                }
                source_booking = str(active_splits[0].get("Source_Booking") or base.get("booking") or "").strip().upper()
                target_bookings = sorted({str(split.get("Target_Booking") or "").strip().upper()
                                          for split in active_splits
                                          if str(split.get("Target_Booking") or "").strip()})
                report_rows_by_key = {}
                for target_booking in target_bookings:
                    split = next((item for item in active_splits
                                  if str(item.get("Target_Booking") or "").strip().upper() == target_booking), {})
                    requested = {
                        field: _history_int(split.get({"m": "M_Count", "red": "Red_Count", "blue": "Blue_Count",
                                                       "green": "Green_Count", "black": "Black_Count", "pallet": "Pallet_Count"}[field]))
                        for field in (*REPORT_BOX_FIELDS, "pallet")
                    }
                    for summary in _build_booking_split_report_summaries(
                            wave, branch, source_booking, target_booking, preview, requested, split_records):
                        summary = normalize_report_summary(
                            apply_document_override_to_summary(summary), wave, branch
                        )
                        if summary.get("booking") == source_booking and summary.get("total", 0) <= 0:
                            summary["is_hidden"] = True
                        if (summary.get("total", 0) > 0 or summary.get("allow_zero_update")
                                or summary.get("is_hidden")):
                            key = _uat_report_key(summary.get("booking"), wave, branch)
                            report_rows_by_key[key] = summary
                summaries.extend(report_rows_by_key.values())
                continue

            # Use the latest assignment where present; otherwise keep the Wave's native Booking.
            summary = normalize_report_summary(apply_document_override_to_summary(base), wave, branch)
            if summary.get("total", 0) > 0 or summary.get("allow_zero_update") or summary.get("is_hidden"):
                summaries.append(summary)
    return summaries


def _requeue_failed_report_entries(entries: list):
    now = time.time()
    with report_sync_pending_lock:
        for entry in entries:
            attempts = int(entry.get("attempts") or 0) + 1
            retry = copy.deepcopy(entry)
            retry["attempts"] = attempts
            retry["first_at"] = now
            retry["due_at"] = now + min(60.0, 3.0 * (2 ** min(attempts, 4)))
            key = _report_sync_key(retry["wave"], retry["branch"], retry["mode"], retry.get("booking", ""))
            # Never replace a newer change that arrived while this write was running.
            report_sync_pending.setdefault(key, retry)
    report_sync_wakeup.set()


def report_sync_worker_loop():
    """Serialize Sheet writes, batch branches, retry failures, and keep scanner requests fast."""
    while True:
        report_sync_wakeup.wait(timeout=0.5)
        report_sync_wakeup.clear()
        now = time.time()
        due_entries = []
        with report_sync_pending_lock:
            for key, entry in list(report_sync_pending.items()):
                if float(entry.get("due_at") or 0) <= now:
                    due_entries.append(entry)
                    report_sync_pending.pop(key, None)
        if not due_entries:
            continue
        try:
            snapshots = [copy.deepcopy(entry["summary"]) for entry in due_entries
                         if entry["mode"] == "snapshot" and entry.get("summary")]
            report_snapshots = [copy.deepcopy(entry["summary"]) for entry in due_entries
                                if entry["mode"] == "report_snapshot" and entry.get("summary")]
            reconciles = [entry for entry in due_entries
                          if entry["mode"] in ("reconcile", "reconcile_wave")]
            # Snapshot gives users a fast update; reconciliation re-reads the Sheet after.
            if snapshots:
                sync_document_summary_reports(snapshots)
            if report_snapshots:
                sync_uat_delivery_report_summaries(report_snapshots)
            if reconciles:
                sync_document_summary_reports(_build_reconciled_summaries(reconciles))
            print(f"✅ REPORT SYNC | snapshots={len(snapshots)} report_only={len(report_snapshots)} reconciles={len(reconciles)}")
        except Exception as exc:
            print(f"🚨 REPORT SYNC RETRY | entries={len(due_entries)} | {exc}")
            _requeue_failed_report_entries(due_entries)


def ensure_report_sync_worker_started():
    global report_sync_worker_started
    with report_sync_worker_start_lock:
        if report_sync_worker_started:
            return
        threading.Thread(target=report_sync_worker_loop, daemon=True, name="report-sync-worker").start()
        report_sync_worker_started = True

def _history_int(value) -> int:
    try:
        return max(0, int(float(str(value or "0").replace(",", "").strip() or 0)))
    except (TypeError, ValueError):
        return 0

_NON_DIGIT_RE = re.compile(r"\D")


def _parse_member_history_rows(line_source, recent_only: bool = False) -> dict:
    """Turn Member Data CSV lines into {(wave, branch): summary}.

    Takes an *iterator of lines*, never one big string. Measured on the real
    sheet (143,681 usable rows / 27 MB of CSV), the old
    csv.reader(io.StringIO(fetch_gviz_text(url))) shape held the 4 MB gzip
    payload, the 27 MB decompressed bytes, the 46.5 MB decoded str and a second
    46.5 MB copy inside StringIO all at once - about 120 MB of pure transport
    overhead on a 512 MB instance, on top of the 123 MB the parsed rows occupy.
    Streaming keeps only the current line.

    date/time/bu/branch repeat across tens of thousands of rows, so they are
    shared through sys.intern instead of allocating a new str per row: measured
    123 MB -> 92 MB retained for the same data.
    """
    history = {}
    shared = {}

    def share(value):
        text = str(value or "").strip()
        cached = shared.get(text)
        if cached is None:
            cached = sys.intern(text)
            shared[text] = cached
        return cached

    rows = csv.reader(line_source)
    next(rows, None)
    seen = 0
    cutoff = ((datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=7))).date()
               - datetime.timedelta(days=MEMBER_HISTORY_RECENT_DAYS)).isoformat() if recent_only else "")
    for row in rows:
        # Hand the CPU back periodically. Render Free gives this container 0.1 CPU
        # as a hard quota, and a ~144,000-iteration loop burns through it fast
        # enough to get cgroup-throttled, which freezes everything in the
        # container - not just this thread. Sleeping stops consuming quota and
        # lets the budget refill. ~36 pauses x 5 ms costs under 0.2 s.
        #
        # Honest caveat: this is a cheap hedge, not a measured fix. It could not
        # be reproduced locally (a dev machine has no CPU quota, and the parse
        # takes 1.7 s there instead of tens of seconds), so treat it as insurance.
        # The measured cause of the two-minute stalls was the boot-time download
        # below, which is now skipped when the snapshot is still recent.
        seen += 1
        if seen % 4000 == 0:
            time.sleep(0.005)
        if len(row) < 16:
            row = list(row) + [""] * (16 - len(row))
        if recent_only:
            row_day = _member_history_row_date({"date": row[0]})
            if row_day and row_day < cutoff:
                continue
        wave_digits = _NON_DIGIT_RE.sub("", row[2])
        branch = str(row[3] or "").strip().upper()
        if not wave_digits or not branch:
            continue
        wave = share(str(int(wave_digits)))
        branch = share(branch)
        history[(wave, branch)] = {
            "date": share(row[0]), "time": share(row[1]),
            "wave": wave, "branch": branch, "branch_name": clean_branch_display_name(row[4]),
            "bu": share(row[5]) or "Unknown", "label_count": _history_int(row[6]),
            "m": _history_int(row[8]), "red": _history_int(row[9]), "blue": _history_int(row[10]),
            "green": _history_int(row[11]), "black": _history_int(row[12]),
            "total": _history_int(row[13]), "pallet": _history_int(row[14])
        }
    return history


def _parse_member_history_csv(csv_text: str) -> dict:
    """String entry point kept for callers that already hold the whole export."""
    return _parse_member_history_rows(io.StringIO(csv_text))


# Member Data's date column mixes Buddhist and Gregorian years: 2568/2569 and
# 2026 both appear, and 7/9/2026 and 7/9/2569 are the SAME day in the live sheet.
# A year past 2400 is therefore BE and must lose 543 before anything groups by it.
MEMBER_HISTORY_RECENT_DAYS = 45
_member_history_date_iso = {}


def _member_history_row_date(row) -> str:
    """ISO date for one Member Data row. Memoised: 144k rows share ~320 dates."""
    raw = str(row.get("date") or "").strip()
    if not raw:
        return ""
    cached = _member_history_date_iso.get(raw)
    if cached is not None:
        return cached
    iso = ""
    parts = re.split(r"[/\-.]", raw)
    if len(parts) == 3:
        try:
            day, month, year = (int(part) for part in parts)
            if year > 2400:
                year -= 543
            elif year < 100:
                year += 2000
            iso = datetime.date(year, month, day).isoformat()
        except ValueError:
            iso = ""
    if len(_member_history_date_iso) < 4096:
        _member_history_date_iso[raw] = iso
    return iso


def member_history_branches_by_date() -> dict:
    """{ISO date: {(wave, branch), ...}} for recent days, copied so callers can iterate."""
    with member_history_lock:
        source = member_history_cache.get("by_date_keys") or {}
        return {day: set(keys) for day, keys in source.items()}


def _store_member_history(history: dict, ttl_seconds: float, read_started_at: float = None):
    """Publish a loaded history plus the per-Wave index every read needs.

    Without the index, every Wave lookup scanned all ~39k rows; a Booking with
    Waves did that five times per request.
    """
    by_wave = {}
    by_date_keys = {}
    # Only recent days are indexed: the dashboard never looks back more than 30
    # days, and keeping all ~320 dates would hold 144k extra tuples on a 512 MB
    # instance for numbers nothing reads.
    recent_cutoff = (datetime.date.today() - datetime.timedelta(days=MEMBER_HISTORY_RECENT_DAYS)).isoformat()
    for row in history.values():
        by_wave.setdefault(row["wave"], []).append(row)
        row_day = _member_history_row_date(row)
        if row_day and row_day >= recent_cutoff:
            by_date_keys.setdefault(row_day, set()).add((row["wave"], row["branch"]))
    carried = 0
    with member_history_lock:
        # Rows that arrived through fetch_member_history_rows_for_wave() are
        # usually appended to the sheet AFTER this download started. Assigning
        # both dicts wholesale used to drop them, so a Wave the operator had just
        # found disappeared again on the next refresh and every later request had
        # to re-query Google for it - the "it worked a second ago" flapping
        # behind the transfer 404s. Fresh rows still win whenever the download
        # does contain that Wave.
        previous = member_history_cache.get("by_wave") or {}
        for wave_key, direct_at in list(member_history_direct_waves.items()):
            if wave_key in by_wave and (read_started_at is None or direct_at < read_started_at):
                member_history_direct_waves.pop(wave_key, None)
                continue
            kept = previous.get(wave_key)
            if not kept:
                member_history_direct_waves.pop(wave_key, None)
                continue
            if wave_key in by_wave:
                # A direct read that finished after this export began can
                # contain newer values or branches than the in-flight export.
                merged = {row["branch"]: row for row in by_wave[wave_key]}
                merged.update({row["branch"]: row for row in kept})
                by_wave[wave_key] = list(merged.values())
            else:
                by_wave[wave_key] = kept
            for row in kept:
                history[(row["wave"], row["branch"])] = row
                row_day = _member_history_row_date(row)
                if row_day and row_day >= recent_cutoff:
                    by_date_keys.setdefault(row_day, set()).add((row["wave"], row["branch"]))
            carried += 1
        member_history_cache["data"] = history
        member_history_cache["by_wave"] = by_wave
        member_history_cache["by_date_keys"] = by_date_keys
        member_history_cache["expires_at"] = time.time() + ttl_seconds
        member_history_cache["loaded_at"] = time.time()
        member_history_cache["generation"] = int(member_history_cache.get("generation") or 0) + 1
        member_history_items_cache.clear()
    if carried:
        print(f"⚡ Member Data refresh kept {carried} directly-read Wave(s)")


def _save_member_history_snapshot(history: dict):
    """Keep a compressed copy on local disk so a worker restart skips the download.

    Written in chunks with json.dumps rather than one json.dump(handle) call:
    json.dump streams through json's *pure-Python* encoder (iterencode with
    _one_shot=False never reaches the C encoder), which on 143k dicts is several
    times slower - real CPU time on a 0.1 CPU instance, every refresh. json.dumps
    uses the C encoder, and chunking keeps the encoded string small instead of
    building one ~59 MB blob.
    """
    chunk = 5000
    try:
        rows = list(history.values())
        with gzip.open(MEMBER_HISTORY_SNAPSHOT_PATH, "wt", encoding="utf-8", compresslevel=1) as handle:
            handle.write("[")
            for start in range(0, len(rows), chunk):
                if start:
                    handle.write(",")
                part = json.dumps(rows[start:start + chunk], ensure_ascii=False, separators=(",", ":"))
                handle.write(part[1:-1])  # strip this chunk's own brackets
            handle.write("]")
    except Exception as exc:
        print(f"⚠️ Member Data snapshot not saved: {exc}")


def _load_member_history_snapshot():
    """Read the local snapshot if it is recent enough to serve while refreshing.

    Returns (history, age_seconds). The age matters to the caller: a snapshot
    written two minutes ago does not justify re-downloading 144k rows.
    """
    try:
        age = time.time() - os.path.getmtime(MEMBER_HISTORY_SNAPSHOT_PATH)
        if age > MEMBER_HISTORY_SNAPSHOT_MAX_AGE_SECONDS:
            return {}, None
        with gzip.open(MEMBER_HISTORY_SNAPSHOT_PATH, "rt", encoding="utf-8") as handle:
            rows = json.load(handle)
        # json.load shares object KEYS but allocates a fresh str for every VALUE,
        # so a restored dataset used to cost ~43% more RAM than the same data
        # coming from the CSV parser (measured 119.8 MB vs 83.9 MB retained).
        # The restore path is exactly the cold-start path, so it is the one that
        # least of all can afford to be the heavy one. Share the repeating cells
        # the same way _parse_member_history_rows does.
        shared = {}

        def share(value):
            text = value if isinstance(value, str) else str(value or "")
            cached = shared.get(text)
            if cached is None:
                cached = sys.intern(text)
                shared[text] = cached
            return cached

        history = {}
        for row in rows:
            wave = row.get("wave")
            branch = row.get("branch")
            if not wave or not branch:
                continue
            wave = share(wave)
            branch = share(branch)
            row["wave"] = wave
            row["branch"] = branch
            for field in ("date", "time", "bu", "branch_name"):
                if field in row:
                    row[field] = share(row[field])
            history[(wave, branch)] = row
        if len(history) < MEMBER_HISTORY_MIN_VALID_ROWS:
            raise ValueError(
                f"snapshot has only {len(history)} rows; expected at least {MEMBER_HISTORY_MIN_VALID_ROWS}"
            )
        if history:
            print(f"⚡ Member Data restored from local snapshot: {len(history)} rows ({int(age)}s old)")
        return history, age
    except FileNotFoundError:
        return {}, None
    except Exception as exc:
        print(f"⚠️ Member Data snapshot unreadable: {exc}")
        return {}, None


def _refresh_member_history(requested_at=None, must_download: bool = False) -> dict:
    """Download and publish Member Data. Only one thread does this at a time.

    The refresh lock also collapses concurrent bursts: whoever arrives second
    finds the cache already fresh and returns that read instead of downloading
    the sheet again.
    """
    global member_history_refreshing
    with member_history_refresh_lock:
        # The reset must cover EVERY exit from this function, including the
        # "someone else already refreshed" early return below. It used to sit on
        # the download's own try/finally, so the early return leaked the flag and
        # permanently disabled background refresh for the rest of the worker's
        # life: load_member_history() only spawns a refresh when the flag is
        # False. The snapshot path hit that leak on every restart, because it
        # publishes a fresh 30s cache *before* spawning this thread, so the
        # thread always took the early return. Symptom on the live service:
        # /api/health reported member_data.fresh=false for as long as the worker
        # lived, and only force=true (a synchronous full reload) ever refreshed.
        try:
            now = time.time()
            with member_history_lock:
                cached = member_history_cache.get("data") or {}
                # must_download is the snapshot-warm path: the cache looks fresh
                # only because a 30s TTL was just published from the local file,
                # so the early return would skip the download this thread exists
                # to perform and leave the worker serving up-to-6-hour-old rows
                # for its whole life.
                if cached and not must_download and (
                    (requested_at is None and member_history_cache.get("expires_at", 0) > now)
                    or (requested_at is not None and member_history_cache.get("loaded_at", 0) >= requested_at)
                ):
                    return cached
            # The gviz endpoint inherits the sheet's active filter and can
            # return thousands of valid-looking rows while hiding whole Waves.
            # The CSV export reads every row independently of that filter.
            url = (
                f"https://docs.google.com/spreadsheets/d/{MEMBER_HISTORY_SPREADSHEET_ID}"
                f"/export?format=csv&gid={MEMBER_HISTORY_GID}"
            )
            try:
                started = time.time()
                # Keep the recent working window in memory on the 512 MB
                # service. Older Waves remain available through direct reads.
                history = _parse_member_history_rows(
                    stream_gviz_lines(url, timeout=MEMBER_HISTORY_HTTP_TIMEOUT), recent_only=True
                )
                if len(history) < MEMBER_HISTORY_MIN_VALID_ROWS:
                    raise ValueError(
                        f"Member Data response was incomplete ({len(history)} rows; "
                        f"expected at least {MEMBER_HISTORY_MIN_VALID_ROWS}); keeping the last known-good cache"
                    )
                _store_member_history(history, MEMBER_HISTORY_CACHE_TTL_SECONDS, read_started_at=started)
                _save_member_history_snapshot(history)
                print(f"✅ Member Data loaded: {len(history)} branch summaries in {time.time() - started:.1f}s")
                return history
            except Exception as exc:
                print(f"⚠️ Member Data load failed, keeping previous rows: {exc}")
                with member_history_lock:
                    # Retry soon, but do not hammer Google while it is unhappy.
                    member_history_cache["expires_at"] = time.time() + MEMBER_HISTORY_ERROR_BACKOFF_SECONDS
                    return member_history_cache.get("data") or {}
        finally:
            with member_history_lock:
                member_history_refreshing = False


def load_member_history(force: bool = False) -> dict:
    """Member Data as {(wave, branch): summary}, served without ever blocking on Google.

    Stale-while-revalidate: an expired cache is returned immediately and refreshed
    in the background. Only a genuinely empty cache waits for the download, and it
    tries the local snapshot first. This is what stops a 10-minute cache expiry from
    turning one unlucky user's search into a 45-second wait.

    force=True is the refresh button and the "data is still arriving" retry: it
    always blocks on a real read, because the caller specifically wants new rows.
    """
    global member_history_refreshing
    if force:
        # force no longer downloads 144k rows inside the request thread.
        # Measured: one force=true request peaked past the 512 MB limit and the
        # worker was killed (HTTP 502 after 13.3s), taking every other handheld's
        # in-flight request with it, because -w 1 means one process serves
        # everyone. The refresh is now scheduled in the background and the caller
        # gets the current rows immediately; a Wave that is genuinely missing is
        # read on its own through fetch_member_history_rows_for_wave(), which
        # costs ~300 bytes instead of 27 MB.
        schedule_member_history_refresh()
        now = time.time()
        with member_history_lock:
            cached = member_history_cache.get("data") or {}
        if cached:
            return cached
        return _refresh_member_history()
    now = time.time()
    with member_history_lock:
        cached = member_history_cache.get("data") or {}
        fresh = member_history_cache.get("expires_at", 0) > now
        if cached and fresh:
            return cached
        should_refresh = bool(cached) and not member_history_refreshing
        if should_refresh:
            member_history_refreshing = True

    if cached:
        if should_refresh:
            threading.Thread(target=_refresh_member_history, daemon=True,
                             name="member-history-refresh").start()
        return cached

    # Cold cache: a snapshot from this container lets the first request answer now.
    #
    # Single-flighted, and it MUST be. Downloads were already serialized by
    # member_history_refresh_lock, but the snapshot restore below used to run
    # with no lock at all, and member_history_refreshing was only set after it
    # finished. Every request arriving in the cold window therefore ran its own
    # json.load of all 143k rows and built its own full dataset. That window is
    # not rare: --max-requests 400 recycles this worker every 300-500 requests,
    # and Render Free spins the instance down after 15 idle minutes, so a fresh
    # empty cache happens many times a day. Three handhelds scanning in the same
    # few seconds after a recycle came to ~3 x 135 MB plus the gunicorn master
    # plus the interpreter - past 512 MB, and the worker was OOM-killed before a
    # single byte had been downloaded. Now one thread restores and the others
    # wait here and reuse what it published.
    with member_history_cold_lock:
        with member_history_lock:
            cached = member_history_cache.get("data") or {}
        if cached:
            return cached
        snapshot, snapshot_age = _load_member_history_snapshot()
        if snapshot:
            # Publish it for whatever is LEFT of a normal cache lifetime instead
            # of a flat 30 s. A snapshot written two minutes before this worker
            # started is as good as a fresh read, and giving it 30 s meant the
            # very next search kicked off a full 144k-row download.
            #
            # That download is not free on 0.1 CPU: parsing saturates the CPU
            # quota and, under the GIL, starves every other request on the single
            # worker. Measured on the live service: /api/health timed out twice in
            # a row for over two minutes on an instance that had already been up
            # for 10 minutes, then answered in 63 s, then in 0.1 s once the
            # refresh finished. So only pay for it when the snapshot is genuinely
            # past its useful life, and let the normal stale-while-revalidate
            # cycle drive it from there.
            remaining = MEMBER_HISTORY_CACHE_TTL_SECONDS - (snapshot_age or 0)
            _store_member_history(snapshot, max(MEMBER_HISTORY_SNAPSHOT_TTL_SECONDS, remaining))
            if remaining <= 0:
                schedule_member_history_refresh(must_download=True)
            return snapshot
        return _refresh_member_history()


def schedule_member_history_refresh(must_download: bool = False) -> bool:
    """Start at most one background Member Data refresh. Never blocks the caller."""
    global member_history_refreshing
    with member_history_lock:
        if member_history_refreshing:
            return False
        member_history_refreshing = True
    threading.Thread(target=_refresh_member_history, daemon=True,
                     kwargs={"must_download": must_download},
                     name="member-history-refresh").start()
    return True


# A Wave the cache has not seen is looked up on its own instead of re-reading the
# whole sheet. Negative answers are remembered briefly so a Wave that genuinely
# does not exist cannot turn a mistyped number into one Google query per request.
MEMBER_HISTORY_WAVE_MISS_TTL_SECONDS = 60
member_history_wave_miss = {}
# A failed read and a Wave that genuinely has no rows both produce an empty list.
# Remembering which one happened is what lets build_uat_wave_data() answer
# "read failed, try again" (503, which the handheld retries) instead of
# "this Wave does not exist" (404, which the scan queue dead-letters).
MEMBER_HISTORY_READ_ERROR_TTL_SECONDS = 120
member_history_wave_read_error = {}
# Waves resolved one at a time are normally rows appended to the sheet after the
# last full download started, so a completed refresh must not drop them.
member_history_direct_waves = {}
# gviz answers a rejected or throttled query with HTTP 200, Content-Type
# text/csv and a ONE-LINE JSON error body. _parse_member_history_rows() skips
# its first line as the header, so that body used to be swallowed whole: a live
# Wave looked empty and was cached as missing for 60 s with no log line at all.
GVIZ_ERROR_BODY_MARKERS = ('"status":"error"', '"errors":[')
# One single-Wave read costs ~300 bytes and 2-5 s, so an explicit user action
# can afford to repeat it rather than report a Wave that exists as missing.
MEMBER_HISTORY_DIRECT_READ_ATTEMPTS = 3
# Repeating a query Google just refused, with no pause, is how a throttled read
# stays throttled. 3 attempts x ~5 s + pauses still fits the caller's budget.
MEMBER_HISTORY_DIRECT_READ_RETRY_DELAY = 0.3
# by_wave เก็บสาขาของแต่ละ Wave เป็นก้อนเดียว เมื่อ Wave นั้นมีแถวแล้วจะไม่มีใคร
# กลับไปดูอีกว่ามีสาขาเพิ่มเข้ามาภายหลังหรือไม่ สาขาที่ถูก Append ลง Member Data
# หลังการโหลดเต็มครั้งล่าสุดจึงหายไปจากหน้าจอจนกว่าจะโหลดเต็มรอบใหม่ (นานได้ถึง
# 10 นาที หรือ 6 ชั่วโมงถ้าฟื้นจาก snapshot) ระหว่างนั้นหน้างานเห็นยอดไม่ครบ
# การอ่าน Wave เดียวมีค่าใช้จ่ายราว 300 ไบต์ จึงตรวจซ้ำให้เป็นระยะได้
MEMBER_HISTORY_WAVE_REVALIDATE_SECONDS = 30
member_history_wave_checked_at = {}
# Only the Wave column is indexed; row contents are fetched fresh on demand.
# Sharing a short-lived index prevents several simultaneous Booking requests
# from downloading the same column repeatedly.
member_history_wave_row_index = {"expires_at": 0.0, "rows": {}}
member_history_wave_row_index_lock = Lock()


def _member_history_rows_via_sheets(wave_key: str) -> dict:
    """Read all physical rows of a Wave, including rows hidden by sheet filters."""
    with member_history_wave_row_index_lock:
        if member_history_wave_row_index["expires_at"] <= time.time():
            values = _sheet_values(get_sheets_session(), MEMBER_HISTORY_SPREADSHEET_ID, "'Member Data'!C2:C")
            if len(values) < MEMBER_HISTORY_MIN_VALID_ROWS:
                raise ValueError("Member Data Wave index is incomplete")
            index = {}
            for row_number, cells in enumerate(values, start=2):
                digits = re.sub(r"\D", "", str(cells[0] if cells else ""))
                if digits:
                    index.setdefault(str(int(digits)), []).append(row_number)
            del values
            member_history_wave_row_index.update({"rows": index, "expires_at": time.time() + 15})
        row_numbers = list(member_history_wave_row_index["rows"].get(wave_key) or [])
    if not row_numbers:
        return {}
    base = f"https://sheets.googleapis.com/v4/spreadsheets/{MEMBER_HISTORY_SPREADSHEET_ID}/values:batchGet"
    lines = io.StringIO(newline="")
    writer = csv.writer(lines)
    writer.writerow(["header"] * 16)
    session = get_sheets_session()
    for start in range(0, len(row_numbers), 100):
        ranges = [("ranges", f"'Member Data'!A{row}:P{row}") for row in row_numbers[start:start + 100]]
        response = session.get(base, params=ranges, timeout=SHEETS_HTTP_TIMEOUT)
        response.raise_for_status()
        for item in response.json().get("valueRanges") or []:
            for row in item.get("values") or []:
                writer.writerow(row)
    lines.seek(0)
    return _parse_member_history_rows(lines)


def _member_history_csv_lines(url: str, timeout: int):
    """Yield Member Data CSV lines, refusing a gviz error delivered as HTTP 200."""
    stream = stream_gviz_lines(url, timeout=timeout)
    first = next(stream, None)
    if first is None:
        raise ValueError("gviz returned an empty body")
    head = first.strip()
    if head.startswith("/*O_o*/"):
        head = head[len("/*O_o*/"):].strip()
    if head.startswith("{") or any(marker in head for marker in GVIZ_ERROR_BODY_MARKERS):
        raise ValueError(f"gviz error response: {head[:200]}")
    yield first
    for line in stream:
        yield line


def _record_member_history_read_error(wave_key: str, message: str):
    with member_history_lock:
        if len(member_history_wave_read_error) > 512:
            member_history_wave_read_error.clear()
        member_history_wave_read_error[wave_key] = (time.time(), message)


def member_history_unavailable_error(wave) -> HTTPException:
    """The answer for "the Wave may well exist, Google just did not tell us".

    503 and not 404 on purpose: the handheld retries a 503 and permanently
    dead-letters a queued scan on a 404 (index.html, processQueue).
    """
    return HTTPException(status_code=503, detail=f"อ่านข้อมูล Wave [{wave}] จาก Member Data ไม่สำเร็จ กรุณาลองใหม่อีกครั้ง")


def member_history_read_error_for_wave(wave) -> str:
    """The recent read failure for this Wave, or '' when the read really worked."""
    wave_key = str(wave).strip()
    with member_history_lock:
        entry = member_history_wave_read_error.get(wave_key)
        if not entry:
            return ""
        recorded_at, message = entry
        if time.time() - recorded_at > MEMBER_HISTORY_READ_ERROR_TTL_SECONDS:
            member_history_wave_read_error.pop(wave_key, None)
            return ""
    return message


def fetch_member_history_rows_for_wave(wave: str) -> list:
    """Read one Wave's rows straight from Member Data and fold them into the cache.

    The Wave index normalizes padded and bare numbers, and the Sheets API reads
    physical rows regardless of any filter currently active in the spreadsheet.
    """
    wave_key = str(wave).strip()
    if not wave_key.isdigit():
        return []
    now = time.time()
    with member_history_lock:
        missed_at = member_history_wave_miss.get(wave_key, 0)
    if now - missed_at < MEMBER_HISTORY_WAVE_MISS_TTL_SECONDS:
        return []

    try:
        found = _member_history_rows_via_sheets(wave_key)
    except Exception as exc:
        # Never cache a miss here: the Wave may well exist and Google simply did
        # not answer. Callers report "try again" instead of "not found".
        _record_member_history_read_error(wave_key, str(exc))
        print(f"⚠️ Member Data single-Wave read failed for {wave_key}: {exc}")
        return []

    rows = [row for row in found.values() if str(row.get("wave") or "") == wave_key]
    if not rows:
        # The query really did answer, and answered "no such Wave".
        with member_history_lock:
            if len(member_history_wave_miss) > 512:
                member_history_wave_miss.clear()
            member_history_wave_miss[wave_key] = time.time()
            member_history_wave_read_error.pop(wave_key, None)
        return []

    with member_history_lock:
        data = member_history_cache.get("data")
        by_wave = member_history_cache.get("by_wave")
        if isinstance(data, dict) and isinstance(by_wave, dict):
            for key, row in found.items():
                data[key] = row
            by_wave[wave_key] = rows
            date_index = member_history_cache.get("by_date_keys")
            if isinstance(date_index, dict):
                for row in rows:
                    row_day = _member_history_row_date(row)
                    if row_day:
                        date_index.setdefault(row_day, set()).add((row["wave"], row["branch"]))
            # Survive the next full refresh, which rebuilds by_wave from the
            # download alone (see _store_member_history).
            if len(member_history_direct_waves) > 256:
                member_history_direct_waves.clear()
            member_history_direct_waves[wave_key] = time.time()
            # build_member_history_items() memoises per (wave, generation), so the
            # generation must move or it would keep serving the empty list it just
            # cached for this Wave.
            member_history_cache["generation"] = int(member_history_cache.get("generation") or 0) + 1
            member_history_items_cache.clear()
        member_history_wave_miss.pop(wave_key, None)
        member_history_wave_read_error.pop(wave_key, None)
    print(f"⚡ Member Data Wave {wave_key} read directly: {len(rows)} branches")
    return rows


def _revalidate_member_wave(wave_key: str):
    """อ่าน Wave เดียวใหม่แล้วแทนที่แถวของ Wave นั้นในแคช"""
    try:
        with member_history_lock:
            member_history_wave_miss.pop(wave_key, None)
            member_history_wave_read_error.pop(wave_key, None)
        fetch_member_history_rows_for_wave(wave_key)
    except Exception as exc:
        print(f"\u26a0\ufe0f Member Data wave {wave_key} revalidate failed: {exc}")


def schedule_member_wave_revalidate(wave_key: str) -> bool:
    """Re-read one Wave in the background, at most once per throttle window.

    Serving the cached rows stays instant; the next read sees the complete Wave.
    """
    now = time.time()
    with member_history_lock:
        if now - float(member_history_wave_checked_at.get(wave_key) or 0) < MEMBER_HISTORY_WAVE_REVALIDATE_SECONDS:
            return False
        if len(member_history_wave_checked_at) > 512:
            member_history_wave_checked_at.clear()
        member_history_wave_checked_at[wave_key] = now
    threading.Thread(target=_revalidate_member_wave, args=(wave_key,), daemon=True,
                     name=f"member-wave-revalidate-{wave_key}").start()
    return True


def refresh_member_wave_now(wave_no) -> bool:
    """Read one Wave straight from Member Data before answering this request.

    This is what the refresh button must do. load_member_history(force=True) only
    schedules the full download and hands back the rows it already had, so a Wave
    that is present but missing a branch stayed wrong no matter how many times the
    operator pressed refresh.
    """
    try:
        wave_key = str(int(str(wave_no).strip()))
    except (TypeError, ValueError):
        return False
    with member_history_lock:
        member_history_wave_checked_at[wave_key] = time.time()
    _revalidate_member_wave(wave_key)
    return not bool(member_history_read_error_for_wave(wave_key))


def refresh_member_wave_if_due(wave_no):
    digits = re.sub(r"\D", "", str(wave_no or ""))
    if not digits:
        return
    wave_key = str(int(digits))
    with member_history_lock:
        last_checked = float(member_history_wave_checked_at.get(wave_key) or 0)
    if time.time() - last_checked >= MEMBER_HISTORY_WAVE_REVALIDATE_SECONDS:
        refresh_member_wave_now(wave_key)


def member_history_rows_for_wave(wave: str) -> list:
    """All Member Data rows for one Wave, via the index instead of a full scan."""
    load_member_history()
    wave_key = str(wave)
    with member_history_lock:
        rows = list((member_history_cache.get("by_wave") or {}).get(wave_key) or [])
    if rows:
        # แถวชุดนี้อาจไม่ครบ (มีสาขาเพิ่มเข้า Wave หลังโหลดเต็มครั้งล่าสุด)
        # ตอบด้วยของที่มีทันทีแล้วอ่าน Wave นี้ใหม่เบื้องหลัง คำขอถัดไปจะได้ครบ
        schedule_member_wave_revalidate(wave_key)
        return rows
    # Not in this worker's snapshot: read just this Wave rather than everything.
    return fetch_member_history_rows_for_wave(wave_key)


def build_member_history_items(wave_no: str) -> list:
    wave = str(int(str(wave_no).strip()))
    with member_history_lock:
        generation = int(member_history_cache.get("generation") or 0)
    cache_key = (wave, generation)
    cached_items = member_history_items_cache.get(cache_key)
    if cached_items is not None:
        return cached_items
    rows = member_history_rows_for_wave(wave)
    items = []
    for row in rows:
        values = [("M", "None", "Carton", row["m"]), ("RED", "Red", "TOTE", row["red"]),
                  ("BLUE", "Blue", "TOTE", row["blue"]), ("GREEN", "Green", "TOTE", row["green"]),
                  ("BLACK", "Black", "TOTE", row["black"])]
        component_total = sum(qty for _, _, _, qty in values)
        if component_total == 0 and row["total"] > 0:
            values[0] = ("M", "None", "Carton", row["total"])
        pallet_nos = list(range(1, row["pallet"] + 1))
        if not any(qty > 0 for _, _, _, qty in values):
            # Keep a real zero-quantity Member Data branch visible in the
            # complete document instead of silently dropping it from the list.
            items.append({
                "lpn": f"SUMMARY-{wave}-{row['branch']}-EMPTY", "zone": "HISTORY",
                "branch": row["branch"], "branch_name": row["branch_name"] or row["branch"],
                "status": "Scanned", "total_qty": 0, "qty": 0, "scan_type": "Carton",
                "owner": row["bu"], "color": "None", "color_breakdown": [],
                "pallet_breakdown": [], "pallet_no": 0, "branch_pallet_nos": pallet_nos,
                "pallet_color": "", "branch_submitted_pallet_nos": pallet_nos,
                "branch_closed_at": f"{row['date']} {row['time']}".strip(),
                "branch_closed_by": "Member Data", "wave_no": f"{int(wave):010d}",
                "historical_summary": True, "historical_label_count": row["label_count"],
                "historical_date": row["date"],
            })
            continue
        for category, color, scan_type, qty in values:
            if qty <= 0:
                continue
            items.append({
                "lpn": f"SUMMARY-{wave}-{row['branch']}-{category}", "zone": "HISTORY",
                "branch": row["branch"], "branch_name": row["branch_name"] or row["branch"],
                "status": "Scanned", "total_qty": qty, "qty": qty, "scan_type": scan_type,
                "owner": row["bu"], "color": color,
                "color_breakdown": [{"color": color, "qty": qty, "type": scan_type}],
                "pallet_breakdown": [], "pallet_no": 0, "branch_pallet_nos": pallet_nos,
                "pallet_color": "", "branch_submitted_pallet_nos": pallet_nos,
                "branch_closed_at": f"{row['date']} {row['time']}".strip(), "branch_closed_by": "Member Data",
                "wave_no": f"{int(wave):010d}", "historical_summary": True,
                "historical_label_count": row["label_count"], "historical_date": row["date"]
            })
    # Callers treat these items as read-only, and one Wave is rebuilt several
    # times per request (document build, overlay merge, Booking fan-out).
    # Keyed by history generation so a refresh invalidates it automatically.
    #
    # An empty result is never memoised: it usually means the single-Wave read
    # was rate-limited or timed out, and caching that would keep answering
    # "Wave not found" until the next full refresh (up to 10 minutes) even after
    # the rows became readable.
    if not items:
        return items
    if len(member_history_items_cache) > MEMBER_HISTORY_ITEMS_CACHE_MAX:
        member_history_items_cache.clear()
    member_history_items_cache[cache_key] = items
    return items

def merge_member_history(raw_data: dict, wave_no: str) -> dict:
    history_items = build_member_history_items(wave_no)
    if not history_items:
        return raw_data
    result = copy.deepcopy(raw_data)
    existing = list(result.get("lpn_list") or [])
    history_branches = {item["branch"] for item in history_items}
    live_branches = {
        str(item.get("branch") or "").strip().upper() for item in existing
        if item.get("status") == "Scanned" and not item.get("historical_summary")
    }
    replace_branches = history_branches - live_branches
    existing = [item for item in existing if str(item.get("branch") or "").strip().upper() not in replace_branches]
    existing.extend(item for item in history_items if item["branch"] in replace_branches)
    result["lpn_list"] = existing
    result["historical_summary_source"] = "Member Data"
    return result


def build_uat_wave_data(wave_no: str) -> dict:
    """Build the UAT document model entirely from Member Data + Booking & Wave Sheets."""
    try:
        wave = str(int(str(wave_no).strip()))
    except ValueError:
        raise HTTPException(status_code=400, detail="รหัส Wave ต้องเป็นตัวเลขเท่านั้น")
    # This model may append overrides and callers may edit nested fields.
    # Never mutate the reusable per-Wave cache.
    items = copy.deepcopy(build_member_history_items(wave))
    meta = get_sheet_meta_for_wave(wave)
    booking = str(meta.get("booking") or "").strip().upper()
    overrides = get_document_overrides_for_wave(wave, booking)
    existing_branches = {str(item.get("branch") or "").strip().upper() for item in items}
    # A manual correction is durable UAT source data too.  Do not make the
    # document disappear (or snap back) merely because Member Data is delayed
    # or temporarily unreadable.
    for branch, override in overrides.items():
        if branch in existing_branches or bool(override.get("is_hidden")):
            continue
        values = [("M", "None", "Carton", "m"), ("RED", "Red", "TOTE", "red"),
                  ("BLUE", "Blue", "TOTE", "blue"), ("GREEN", "Green", "TOTE", "green"),
                  ("BLACK", "Black", "TOTE", "black")]
        for category, color, scan_type, field in values:
            qty = _history_int(override.get(field))
            if qty <= 0:
                continue
            items.append({
                "lpn": f"OVERRIDE-{wave}-{branch}-{category}", "zone": "OVERRIDE",
                "branch": branch,
                "branch_name": str(override.get("branch_name") or branch),
                "status": "Scanned", "total_qty": qty, "qty": qty,
                "scan_type": scan_type, "owner": str(override.get("bu") or "Unknown"),
                "color": color, "color_breakdown": [{"color": color, "qty": qty, "type": scan_type}],
                "pallet_breakdown": [], "pallet_no": 0,
                "branch_pallet_nos": list(range(1, _history_int(override.get("pallet")) + 1)),
                "pallet_color": "", "branch_submitted_pallet_nos": [],
                "branch_closed_at": str(override.get("updated_at") or ""),
                "branch_closed_by": str(override.get("emp_id") or "Manual override"),
                "wave_no": f"{int(wave):010d}", "historical_summary": True,
                "historical_label_count": _history_int(override.get("label_count")),
            })
    if not items:
        # "Google did not answer" and "this Wave is not in the sheet" both land
        # here, and they need different answers: the handheld retries a 503 and
        # dead-letters a 404. Reporting a read failure as "not found" is what
        # made a Wave that exists look missing to the operator.
        read_error = member_history_read_error_for_wave(wave)
        if read_error:
            print(f"⚠️ Wave {wave} unavailable, Member Data read failed: {read_error}")
            raise member_history_unavailable_error(wave)
        raise HTTPException(status_code=404, detail=f"ไม่พบ Wave [{wave}] ใน Member Data")
    return {
        "wave_no": f"{int(wave):010d}",
        "booking_no": str(meta.get("booking") or "").strip().upper(),
        "license_plate": str(meta.get("plate") or "").strip(),
        "carrier": str(meta.get("carrier") or "").strip(),
        "sender": str(meta.get("sender") or "").strip(),
        "lpn_list": items,
        "zone_summary": [],
        "document_overrides": overrides,
        "source": "Google Sheets UAT",
        "scan_feature_enabled": SCAN_FEATURE_ENABLED,
    }

DIRECT_QTY_PREFIXES = ("PP", "SP")

def is_direct_qty_lpn_value(lpn: str) -> bool:
    return str(lpn or "").strip().upper().startswith(DIRECT_QTY_PREFIXES)

# Compiled once: these three run on every one of ~39k Member Data rows, so
# re-compiling them per row was a measurable slice of parse time on 0.1 CPU.
_BRANCH_PREFIX_RE = re.compile(
    r"^\s*(?:ห้างหุ้นส่วนสามัญนิติบุคคล|ห้างหุ้นส่วนจำกัด|หจก\.?|บริษัทจำกัด|บริษัท|บจก\.?)\s*",
    re.IGNORECASE,
)
_BRANCH_SUFFIX_RE = re.compile(
    r"\s*(?:จำกัด\s*\(มหาชน\)|จำกัด|\(มหาชน\)|มหาชน|บจก\.?|หจก\.?)\s*$",
    re.IGNORECASE,
)
_WHITESPACE_RE = re.compile(r"\s+")
_BRANCH_NAME_BLANKS = {"unknown", "null", "none", "-", "ไม่ระบุ", ""}
_branch_name_cache = {}


def clean_branch_display_name(value) -> str:
    """Return a short operational branch name instead of a legal-entity name."""
    name = str(value or "").strip()
    # The same few hundred branch names repeat across tens of thousands of rows,
    # so memoizing turns three regex passes per row into one dict lookup.
    cached = _branch_name_cache.get(name)
    if cached is not None:
        return cached
    if name.lower() in _BRANCH_NAME_BLANKS:
        _branch_name_cache[name] = "Unknown"
        return "Unknown"

    cleaned = _BRANCH_PREFIX_RE.sub("", name)
    cleaned = _BRANCH_SUFFIX_RE.sub("", cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip(" -") or "Unknown"
    if len(_branch_name_cache) < 20000:
        _branch_name_cache[name] = cleaned
    return cleaned

PENDING_WAVES_CACHE_TTL_SECONDS = 300
PENDING_WAVES_BOOTSTRAP = [
    {"wave_no": "0000054949"},
    {"wave_no": "0000054978"},
    {"wave_no": "0000055026"},
    {"wave_no": "0000055027"},
    {"wave_no": "0000055031"},
    {"wave_no": "0000055002"},
    {"wave_no": "0000054992"},
]
pending_waves_cache = {
    "data": {"success": True, "waves": PENDING_WAVES_BOOTSTRAP, "cached": True, "bootstrap": True},
    "expires_at": 0
}
pending_waves_cache_lock = Lock()
is_refreshing_pending_waves = False
is_refreshing_pending_waves_lock = Lock()


BOOKING_WAVES_CACHE_TTL = 1800  # 30 นาที cache
BOOKING_FORCE_REFRESH_COOLDOWN_SECONDS = 5.0
booking_waves_cache = {}  # booking_clean -> {"mapping": dict, "expires_at": float, "fetched_at": float}
booking_waves_cache_lock = Lock()
booking_waves_query_locks = {}
booking_waves_query_locks_guard = Lock()
# 60s, not 15s: the underlying event rows are themselves cached for
# UAT_EVENT_CACHE_TTL_SECONDS (45s), so a 15s TTL re-derived these maps from the
# same cached rows several times per minute - and whichever search landed on the
# expiry paid a Sheets read. Measured on the live service, an identical
# check-booking cost 0.15s with these maps hot and ~3.4s right after they
# expired. Staleness is not a risk: move_booking_branch and split_booking_branch
# both reset expires_at to 0.0 on write, so an operator's own change is visible
# immediately regardless of this TTL.
BOOKING_METADATA_CACHE_TTL_SECONDS = 60
booking_assignments_cache = {"data": {}, "expires_at": 0.0}
booking_assignments_cache_lock = Lock()
booking_splits_cache = {"data": {}, "expires_at": 0.0}
booking_splits_cache_lock = Lock()
booking_split_write_lock = Lock()
booking_actuals_cache = {"data": {}, "expires_at": 0.0}
booking_actuals_cache_lock = Lock()
booking_actual_write_lock = RLock()
booking_override_table_ready = False
booking_override_table_lock = Lock()
booking_split_table_ready = False
booking_split_table_lock = Lock()

# Local scans overlay to ensure instant read-after-write across all users.
# Key: wave_clean -> {(lpn_upper, branch_upper): latest scan state including qty/color/pallet_no}
local_scans_overlay = {}
local_scans_lock = Lock()
processed_transaction_ids = {}
processed_transaction_lock = Lock()
device_pending_states = {}
device_pending_states_lock = Lock()
TRANSACTION_TTL_SECONDS = 86400
DEVICE_STATE_TTL_SECONDS = 90
pallet_allocation_lock = Lock()
pallet_counter_cache = {}
pallet_shared_state = {}
pallet_shared_state_lock = Lock()

def record_shared_pallet_state(wave_ids, branch_code: str, pallet_no: int, color: str = "", submitted: bool = False):
    """Keep pallet color/submission visible to every handheld before the Sheet cache catches up."""
    branch = str(branch_code or "").strip().upper()
    no = int(pallet_no or 0)
    if not branch or no <= 0:
        return
    with pallet_shared_state_lock:
        for wave in wave_ids:
            try:
                wave_clean = str(int(str(wave).strip()))
            except ValueError:
                continue
            branch_state = pallet_shared_state.setdefault(wave_clean, {}).setdefault(branch, {
                "colors": {},
                "submitted": set(),
                "closed_at": "",
                "closed_by": "",
                "updated_at": 0.0,
            })
            if color:
                branch_state["colors"][no] = str(color).strip().title()
            if submitted:
                branch_state["submitted"].add(no)
            branch_state["updated_at"] = time.time()

def record_shared_branch_closed(wave_no: str, branch_code: str, completed_at: str, emp_id: str):
    try:
        wave_clean = str(int(str(wave_no).strip()))
    except ValueError:
        return
    branch = str(branch_code or "").strip().upper()
    if not branch:
        return
    with pallet_shared_state_lock:
        branch_state = pallet_shared_state.setdefault(wave_clean, {}).setdefault(branch, {
            "colors": {}, "submitted": set(), "closed_at": "", "closed_by": "", "updated_at": 0.0
        })
        branch_state["closed_at"] = completed_at or datetime.datetime.now(datetime.timezone.utc).isoformat()
        branch_state["closed_by"] = str(emp_id or "").strip()
        branch_state["updated_at"] = time.time()

def record_local_scan(wave_no: str, lpn: str, branch_code: str, qty: int, scan_type: str, color: str, pallet_no: int = 0, base_pallet_breakdown=None):
    try:
        wave_clean = str(int(wave_no.strip()))
    except ValueError:
        return

    lpn_upper = lpn.strip().upper()
    branch_upper = branch_code.strip().upper()

    status = "Pending"
    if qty == 0 or scan_type in ("RESET_BOX", "CANCEL_COMBINE"):
        status = "Pending"
        qty = 0
    else:
        status = "Scanned"

    with local_scans_lock:
        if wave_clean not in local_scans_overlay:
            local_scans_overlay[wave_clean] = {}

        lpn_key = (lpn_upper, branch_upper)
        if status == "Pending":
            local_scans_overlay[wave_clean][lpn_key] = {
                "qty": 0,
                "scan_type": scan_type,
                "color": color,
                "color_breakdown": [],
                "pallet_breakdown": [],
                "status": status,
                "pallet_no": 0,
                "timestamp": time.time()
            }
            return

        current = local_scans_overlay[wave_clean].get(lpn_key, {})
        pallet_parts = list(current.get("pallet_breakdown") or base_pallet_breakdown or [])
        if not pallet_parts and int(current.get("qty", 0) or 0) > 0:
            pallet_parts = [{"pallet_no": int(current.get("pallet_no", 0) or 0), "color": current.get("color") or "None", "qty": int(current.get("qty") or 0), "type": current.get("scan_type") or "TOTE"}]
        part_key = (int(pallet_no or 0), color.upper())
        pallet_map = {(int(part.get("pallet_no", 0) or 0), str(part.get("color") or "None").upper()): part for part in pallet_parts}
        
        if (scan_type == "Carton" or is_direct_qty_lpn_value(lpn_upper)) and part_key in pallet_map:
            prev_pallet_qty = int(pallet_map[part_key].get("qty", 0) or 0)
            pallet_map[part_key] = {"pallet_no": int(pallet_no or 0), "color": color, "qty": prev_pallet_qty + qty, "type": scan_type}
        else:
            pallet_map[part_key] = {"pallet_no": int(pallet_no or 0), "color": color, "qty": qty, "type": scan_type}

        pallet_breakdown = list(pallet_map.values())
        color_map = {}
        for part in pallet_breakdown:
            color_key = str(part.get("color") or "None").upper()
            aggregate = color_map.setdefault(color_key, {"color": part.get("color") or "None", "qty": 0, "type": part.get("type") or "TOTE"})
            aggregate["qty"] += int(part.get("qty", 0) or 0)
        color_breakdown = list(color_map.values())
        total_qty = sum(int(part.get("qty", 0) or 0) for part in pallet_breakdown)

        local_scans_overlay[wave_clean][lpn_key] = {
            "qty": total_qty,
            "scan_type": scan_type if len(color_breakdown) == 1 else "TOTE_MULTI",
            "color": color if len(color_breakdown) == 1 else "Multiple",
            "color_breakdown": color_breakdown,
            "pallet_breakdown": pallet_breakdown,
            "status": status,
            "pallet_no": int(pallet_no or 0),
            "timestamp": time.time()
        }

def apply_local_overlay(wave_detail_str: str, raw_data: dict) -> dict:
    try:
        search_wave_id = int(wave_detail_str.strip())
        wave_clean = str(search_wave_id)
        wave_detail_str = f"{search_wave_id:010d}"
    except ValueError:
        return raw_data

    with local_scans_lock:
        scans_copy = dict(local_scans_overlay.get(wave_clean) or {})
    with pallet_shared_state_lock:
        shared_pallet_copy = copy.deepcopy(pallet_shared_state.get(wave_clean) or {})
    if not scans_copy and not shared_pallet_copy:
        return raw_data

    data = copy.deepcopy(raw_data)
    lpn_list = data.get("lpn_list", [])

    for item in lpn_list:
        lpn_key = (item["lpn"].strip().upper(), item["branch"].strip().upper())
        if lpn_key in scans_copy:
            scan_info = scans_copy[lpn_key]
            item["status"] = scan_info["status"]
            item["qty"] = scan_info["qty"]
            item["scan_type"] = scan_info["scan_type"]
            item["color"] = scan_info["color"]
            item["color_breakdown"] = scan_info.get("color_breakdown", [])
            item["pallet_breakdown"] = scan_info.get("pallet_breakdown", [])
            item["pallet_no"] = int(scan_info.get("pallet_no", 0) or 0)

        branch = str(item.get("branch") or "").strip().upper()
        pallet_state = shared_pallet_copy.get(branch) or {}
        pallet_no = int(item.get("pallet_no") or 0)
        shared_color = (pallet_state.get("colors") or {}).get(pallet_no)
        if shared_color:
            item["pallet_color"] = shared_color
        shared_submitted = set(item.get("branch_submitted_pallet_nos") or [])
        shared_submitted.update(pallet_state.get("submitted") or set())
        item["branch_submitted_pallet_nos"] = sorted(int(no) for no in shared_submitted if int(no) > 0)
        if pallet_state.get("closed_at"):
            item["branch_closed_at"] = pallet_state["closed_at"]
            item["branch_closed_by"] = pallet_state.get("closed_by") or ""

    # Recalculate zone_summary
    zones_calc = {}
    for item in lpn_list:
        z = item.get("zone") or "N/A"
        if z not in zones_calc:
            zones_calc[z] = {"zone": z, "scanned": 0, "total": 0}
        zones_calc[z]["total"] += 1
        if item["status"] == "Scanned":
            zones_calc[z]["scanned"] += 1

    data["zone_summary"] = list(zones_calc.values())
    return data

def get_wave_data_internal(wave_no: str, force_refresh: bool = False) -> dict:
    """Build one Wave's document model from the Sheets caches.

    force_refresh expires the two source caches so the next read reloads them;
    build_uat_wave_data() then works from freshly loaded rows.
    """
    if force_refresh:
        # force must actually re-read: load_member_history() alone would return the
        # stale rows and refresh in background, which is wrong for a refresh button.
        load_member_history(force=True)
        load_booking_wave_sheet_meta(force=True)
    return build_uat_wave_data(wave_no)


def fetch_booking_waves(booking_no: str) -> dict:
    """Resolve a Booking to its Waves and transport details from the Booking & Wave sheet.

    The cached sheet answers first. A forced re-read costs a full gviz download,
    so it is worth paying only when the Booking is genuinely missing — typically a
    row added minutes ago that the 10-minute cache has not picked up yet.
    """
    sheet_meta = get_sheet_meta_for_booking(booking_no)
    if not sheet_meta or not sheet_meta.get("waves"):
        sheet_meta = get_sheet_meta_for_booking(booking_no, force=True)
    # Some newer bookings are present in Wave_Monitoring (Column I) before
    # the auxiliary Booking & Wave tab is updated. Resolve them from the
    # authoritative monitoring rows instead of reporting a false 404.
    if not sheet_meta or not sheet_meta.get("waves"):
        requested = re.sub(r"\s+", "", str(booking_no or "").upper())
        requested_compact = requested.replace("-", "")
        requested_key = normalize_booking_key(requested)
        exact, _, _ = load_wave_monitoring_pick_dates(force=True)
        monitoring_waves = sorted({
            wave for (book, wave), _pick_date in exact.items()
            if book in (requested, requested_compact, requested_key)
            or normalize_booking_key(book) == requested_key
        }, key=lambda value: int(value))
        if monitoring_waves:
            sheet_meta = {
                "booking": requested,
                "waves": monitoring_waves,
                "carrier": "", "sender": "", "plate": "",
            }
    if not sheet_meta or not sheet_meta.get("waves"):
        raise HTTPException(status_code=404, detail=f"ไม่พบ Booking [{booking_no}] ใน Sheet Booking & Wave")
    return {
        "waves": list(sheet_meta.get("waves") or []),
        "license_plate": str(sheet_meta.get("plate") or ""),
        "vehicle_type": str(sheet_meta.get("vehicle_type") or ""),
        "carrier": str(sheet_meta.get("carrier") or ""),
        "sender": str(sheet_meta.get("sender") or ""),
        "booking_split_family": copy.deepcopy(sheet_meta.get("booking_split_family")),
    }

def get_booking_waves_mapping(booking_no: str, force_refresh: bool = False) -> dict:
    clean_booking = booking_no.strip().upper()
    now = time.time()
    with booking_waves_cache_lock:
        cached = booking_waves_cache.get(clean_booking)
        if cached:
            cache_fresh = float(cached.get("expires_at") or 0) > now
            fetched_recently = now - float(cached.get("fetched_at") or 0) < BOOKING_FORCE_REFRESH_COOLDOWN_SECONDS
            if (not force_refresh and cache_fresh) or (force_refresh and cache_fresh and fetched_recently):
                return cached["mapping"]
                
    with booking_waves_query_locks_guard:
        query_lock = booking_waves_query_locks.setdefault(clean_booking, Lock())
    with query_lock:
        with booking_waves_cache_lock:
            cached = booking_waves_cache.get(clean_booking)
            current_time = time.time()
            if cached:
                cache_fresh = float(cached.get("expires_at") or 0) > current_time
                fetched_recently = current_time - float(cached.get("fetched_at") or 0) < BOOKING_FORCE_REFRESH_COOLDOWN_SECONDS
                if (not force_refresh and cache_fresh) or (force_refresh and cache_fresh and fetched_recently):
                    return cached["mapping"]
        mapping = fetch_booking_waves(booking_no)
        fetched_at = time.time()
        with booking_waves_cache_lock:
            booking_waves_cache[clean_booking] = {
                "mapping": mapping,
                "expires_at": fetched_at + BOOKING_WAVES_CACHE_TTL,
                "fetched_at": fetched_at,
            }
        return mapping

def get_booking_data_internal(booking_no: str, force_refresh: bool = False) -> dict:
    mapping = get_booking_waves_mapping(booking_no, force_refresh)
    booking_clean = booking_no.strip().upper()
    wave_force_refresh = force_refresh
    if force_refresh:
        # Refresh Booking metadata once, then re-read only the Waves in this
        # Booking. A full Member Data download for one refresh was slow and
        # could exhaust the Free API worker's memory.
        load_booking_wave_sheet_meta(force=True)
        wave_force_refresh = False
    assignments = get_booking_branch_assignments(force_refresh=force_refresh)
    splits = get_booking_branch_splits(force_refresh=force_refresh)
    actuals = get_booking_branch_actuals(force_refresh=force_refresh)
    override_waves = [wave for (wave, branch), move in assignments.items()
                      if str(move.get("Assigned_Booking") or "").strip().upper() == booking_clean]
    split_waves = [wave for (wave, branch, target), split in splits.items()
                   if target == booking_clean or str(split.get("Source_Booking") or "").strip().upper() == booking_clean]
    actual_waves = [key[0] for key, actual in actuals.items()
                    if key[2] == re.sub(r"\s+", "", booking_clean)]
    waves = list(dict.fromkeys(
        str(int(re.sub(r"\D", "", str(wave)))) for wave in (list(mapping["waves"]) + override_waves + split_waves + actual_waves)
        if re.sub(r"\D", "", str(wave or ""))
    ))
    license_plate = mapping["license_plate"]
    split_family = mapping.get("booking_split_family") or None
    native_waves = {
        str(int(re.sub(r"\D", "", str(wave))))
        for wave in (mapping.get("waves") or [])
        if re.sub(r"\D", "", str(wave or ""))
    }
    
    lpn_list = []
    waves_included = set()
    wave_results = []
    
    # Every Wave is now built from the in-memory Sheets caches, so this loop is
    # CPU-bound under the GIL: a thread pool added contention and peak RAM on a
    # 0.1 CPU instance without overlapping any real I/O.
    for wave in waves:
        try:
            if force_refresh:
                refresh_member_wave_now(wave)
            wave_data = get_wave_data_internal(wave, wave_force_refresh)
            wave_results.append(merge_member_history(apply_local_overlay(wave, wave_data), wave))
        except HTTPException as e:
            # A stale/failed branch-move record can reference a foreign Wave
            # that is not part of this Booking's real mapping. Persisted actuals
            # can also be the only surviving source while Member Data catches up.
            has_booking_actual = any(
                actual_key[0] == wave
                and actual_key[2] == re.sub(r"\s+", "", booking_clean)
                for actual_key in actuals
            )
            if e.status_code in (404, 503) and (wave not in native_waves or has_booking_actual):
                if has_booking_actual:
                    wave_results.append({
                        "wave_no": f"{int(wave):010d}", "booking_no": booking_clean,
                        "license_plate": "", "lpn_list": [], "zone_summary": [],
                    })
                print(f"⚠️ Preserving saved Booking actuals for unavailable Wave {wave} ({e.status_code})")
                continue
            raise
        except Exception as e:
            print(f"🚨 Error fetching wave {wave} in booking {booking_no}: {e}")
            raise

    for wave_data_overlaid in wave_results:
        wave_key = str(int(str(wave_data_overlaid["wave_no"]).strip()))
        native_booking = str(wave_data_overlaid.get("booking_no") or "").strip().upper()
        is_native_wave = (wave_key in native_waves) or (bool(native_booking) and native_booking == booking_clean)
        # A truck Booking can list the same Wave as its no-truck parent. Its
        # Wave mapping identifies the job, while Booking Branch Splits identify
        # the quantities assigned to this truck. Never treat a child as a
        # second native source of the full Wave quantities.
        if split_family and split_family.get("role") == "child":
            is_native_wave = False
        items_by_branch = {}
        for item in wave_data_overlaid.get("lpn_list", []):
            items_by_branch.setdefault(str(item.get("branch") or "").strip().upper(), []).append(item)
        wave_has_items = False
        for branch, branch_items in items_by_branch.items():
            assignment = assignments.get((wave_key, branch))
            assigned_booking = str((assignment or {}).get("Assigned_Booking") or "").strip().upper()
            actual_pair = {
                actual_key[2]: actual_row for actual_key, actual_row in actuals.items()
                if actual_key[0] == wave_key and actual_key[1] == branch
            }
            if actual_pair:
                source_booking = str(next(iter(actual_pair.values())).get("Source_Booking") or native_booking).strip().upper()
                source_key = re.sub(r"\s+", "", source_booking)
                current_record = actual_pair.get(re.sub(r"\s+", "", booking_clean))
                baseline_row = next(iter(actual_pair.values()))
                if current_record:
                    actual_totals = {
                        field: _history_int(current_record.get(ACTUAL_VALUE_COLUMNS[field]))
                        for field in ACTUAL_FIELDS
                    }
                    hidden = str(current_record.get("Is_Hidden") or "").strip().lower() in ("1", "true", "yes")
                elif re.sub(r"\s+", "", booking_clean) == source_key:
                    actual_totals = {
                        field: max(0, _history_int(baseline_row.get(ACTUAL_BASELINE_COLUMNS[field])) - sum(
                            _history_int(row.get(ACTUAL_VALUE_COLUMNS[field]))
                            for actual_booking, row in actual_pair.items() if actual_booking != source_key
                        ))
                        for field in ACTUAL_FIELDS
                    }
                    hidden = False
                else:
                    continue
                actual_summary = {
                    **actual_totals,
                    "total": sum(actual_totals[field] for field in REPORT_BOX_FIELDS),
                    "is_hidden": hidden,
                    "source_booking": source_booking,
                    "booking": booking_clean,
                }
                if re.sub(r"\s+", "", booking_clean) == source_key and branch_items:
                    for item_index, original_item in enumerate(branch_items):
                        item = copy.deepcopy(original_item)
                        if item_index == 0:
                            item["booking_actual_summary"] = actual_summary
                        lpn_list.append(item)
                else:
                    source_item = copy.deepcopy(branch_items[0]) if branch_items else {}
                    source_item.update({
                        "lpn": f"ยอดขนจริงจาก {source_booking}", "zone": "TRANSFER", "status": "Scanned",
                        "qty": actual_summary["total"], "total_qty": actual_summary["total"],
                        "scan_type": "BOOKING_ACTUAL", "color": "None", "historical_summary": True,
                        "booking_actual_summary": actual_summary,
                    })
                    source_item.setdefault("branch", branch)
                    source_item.setdefault("branch_name", str(baseline_row.get("Branch_Name") or branch))
                    source_item.setdefault("owner", str(baseline_row.get("BU") or "Unknown"))
                    source_item["wave_no"] = wave_key
                    lpn_list.append(source_item)
                wave_has_items = True
                continue

            branch_splits = [split for (split_wave, split_branch, target), split in splits.items()
                             if split_wave == wave_key and split_branch == branch
                             and _uat_event_is_active(split.get("Is_Active", True))]
            if assigned_booking:
                if assigned_booking != booking_clean:
                    continue
                for item in branch_items:
                    item = copy.deepcopy(item)
                    item["booking_override"] = {
                        "previous_booking": assignment.get("Previous_Booking") or native_booking,
                        "assigned_booking": assigned_booking,
                        "reason": assignment.get("Reason") or "",
                        "emp_id": assignment.get("Emp_ID") or "",
                        "created_at": (
                            assignment.get("Created_At").isoformat()
                            if assignment.get("Created_At") and hasattr(assignment.get("Created_At"), "isoformat")
                            else str(assignment.get("Created_At") or "")
                        )
                    }
                    lpn_list.append(item)
                    wave_has_items = True
                continue

            if branch_splits:
                base_summary = summarize_branch_for_member_data(
                    {"wave_no": wave_key, "booking_no": native_booking, "lpn_list": branch_items}, branch
                )
                fields = ("m", "red", "blue", "green", "black", "pallet")
                split_columns = {"m": "M_Count", "red": "Red_Count", "blue": "Blue_Count",
                                 "green": "Green_Count", "black": "Black_Count", "pallet": "Pallet_Count"}
                outgoing = {field: sum(int(split.get(split_columns[field]) or 0) for split in branch_splits)
                            for field in fields}
                target_split = next((split for split in branch_splits
                                     if str(split.get("Target_Booking") or "").strip().upper() == booking_clean), None)

                if is_native_wave:
                    visible_totals = {field: max(0, int(base_summary.get(field) or 0) - outgoing[field]) for field in fields}
                    for item in branch_items:
                        item = copy.deepcopy(item)
                        item["booking_split_summary"] = visible_totals
                        item["booking_split_outgoing"] = True
                        lpn_list.append(item)
                        wave_has_items = True
                elif target_split:
                    visible_totals = {field: max(0, int(target_split.get(split_columns[field]) or 0)) for field in fields}
                    first = copy.deepcopy(branch_items[0])
                    first.update({
                        "lpn": f"แบ่งยอดจาก {native_booking}", "zone": "TRANSFER", "status": "Scanned",
                        "qty": sum(visible_totals[field] for field in ("m", "red", "blue", "green", "black")),
                        "total_qty": sum(visible_totals[field] for field in ("m", "red", "blue", "green", "black")),
                        "scan_type": "BOOKING_SPLIT", "color": "None", "historical_summary": True,
                        "booking_split_summary": visible_totals,
                        "booking_split_source": native_booking,
                        "booking_split_target": booking_clean,
                    })
                    lpn_list.append(first)
                    wave_has_items = True
            else:
                # สาขาที่ไม่มีการย้ายหรือแบ่งยอด จะต้องอยู่ใน Booking นี้เฉพาะเมื่อ Wave นี้เป็น Wave ดั้งเดิมของ Booking เท่านั้น
                # ป้องกันไม่ให้ Wave อื่นที่ถูกดึงเข้ามาเพราะย้ายแค่บางสาขา เอาสาขาอื่นทั้งหมดใน Wave นั้นติดมาด้วย
                if is_native_wave:
                    for item in branch_items:
                        lpn_list.append(item)
                        wave_has_items = True
        if wave_has_items:
            waves_included.add(wave_data_overlaid["wave_no"])

    # A durable actual allocation can outlive the Member Data row it was
    # created from (or arrive before that row). Always materialize the saved
    # Booking allocation so reloads show the same branch and cannot appear
    # "already added" while missing from the document.
    normalized_booking = re.sub(r"\s+", "", booking_clean)
    visible_actual_pairs = {
        (str(int(re.sub(r"\D", "", str(item.get("wave_no") or "")))),
         str(item.get("branch") or "").strip().upper())
        for item in lpn_list
        if re.sub(r"\D", "", str(item.get("wave_no") or "")) and item.get("branch")
    }
    for (actual_wave, actual_branch, actual_booking), actual in actuals.items():
        if actual_booking != normalized_booking or (actual_wave, actual_branch) in visible_actual_pairs:
            continue
        actual_totals = {
            field: _history_int(actual.get(ACTUAL_VALUE_COLUMNS[field]))
            for field in ACTUAL_FIELDS
        }
        actual_summary = {
            **actual_totals,
            "total": sum(actual_totals[field] for field in REPORT_BOX_FIELDS),
            "is_hidden": str(actual.get("Is_Hidden") or "").strip().lower() in ("1", "true", "yes"),
            "source_booking": str(actual.get("Source_Booking") or "").strip().upper(),
            "booking": booking_clean,
        }
        wave_padded = f"{int(actual_wave):010d}"
        pallet_nos = list(range(1, actual_totals["pallet"] + 1))
        components = [
            ("m", "Carton", "None"),
            ("red", "TOTE", "Red"),
            ("blue", "TOTE", "Blue"),
            ("green", "TOTE", "Green"),
            ("black", "TOTE", "Black"),
        ]
        positive_components = [component for component in components if actual_totals[component[0]] > 0]
        if not positive_components:
            positive_components = [("m", "Carton", "None")]
        for index, (field, scan_type, color) in enumerate(positive_components):
            qty = actual_totals[field]
            row_item = {
                "lpn": f"ACTUAL-{actual_wave}-{actual_branch}-{field.upper()}",
                "zone": "TRANSFER",
                "branch": actual_branch,
                "branch_name": str(actual.get("Branch_Name") or actual_branch),
                "status": "Scanned",
                "total_qty": qty,
                "qty": qty,
                "scan_type": scan_type,
                "owner": member_data_bu(actual.get("BU")),
                "color": color,
                "color_breakdown": ([{"color": color, "qty": qty, "type": scan_type}] if qty else []),
                "pallet_breakdown": [],
                "pallet_no": 0,
                "branch_pallet_nos": pallet_nos,
                "pallet_color": "",
                "branch_submitted_pallet_nos": pallet_nos,
                "branch_closed_at": str(actual.get("Updated_At") or actual.get("Created_At") or ""),
                "branch_closed_by": str(actual.get("Emp_ID") or "Booking actual"),
                "wave_no": wave_padded,
                "historical_summary": True,
            }
            if index == 0:
                row_item["booking_actual_summary"] = actual_summary
            lpn_list.append(row_item)
        waves_included.add(wave_padded)
        visible_actual_pairs.add((actual_wave, actual_branch))

    zones_calc = {}
    for item in lpn_list:
        z = item.get("zone") or "N/A"
        if z not in zones_calc:
            zones_calc[z] = {"zone": z, "scanned": 0, "total": 0}
        zones_calc[z]["total"] += 1
        if item["status"] == "Scanned":
            zones_calc[z]["scanned"] += 1
            
    combined_overrides = {}
    for wave_no_inc in waves_included:
        clean_w = re.sub(r"\D", "", str(wave_no_inc))
        if clean_w:
            combined_overrides.update(get_document_overrides_for_wave(clean_w, booking_clean))
    normalized_booking = re.sub(r"\s+", "", booking_clean)
    included_wave_keys = {
        str(int(digits)) for wave_value in waves_included
        if (digits := re.sub(r"\D", "", str(wave_value or "")))
    }
    for (actual_wave, actual_branch, actual_booking), actual in actuals.items():
        if actual_booking != normalized_booking or actual_wave not in included_wave_keys:
            continue
        combined_overrides[actual_branch] = {
            **{field: _history_int(actual.get(ACTUAL_VALUE_COLUMNS[field])) for field in ACTUAL_FIELDS},
            "total": sum(_history_int(actual.get(ACTUAL_VALUE_COLUMNS[field])) for field in REPORT_BOX_FIELDS),
            "is_hidden": str(actual.get("Is_Hidden") or "").strip().lower() in ("1", "true", "yes"),
            "booking": booking_clean,
            "branch_name": str(actual.get("Branch_Name") or actual_branch),
            "bu": member_data_bu(actual.get("BU")),
        }

    return {
        "booking_no": booking_no,
        "license_plate": license_plate,
        "vehicle_type": str(mapping.get("vehicle_type") or ""),
        "carrier": str(mapping.get("carrier") or ""),
        "sender": str(mapping.get("sender") or ""),
        "booking_split_family": copy.deepcopy(split_family),
        "waves": list(waves_included),
        "lpn_list": lpn_list,
        "zone_summary": list(zones_calc.values()),
        "document_overrides": combined_overrides
    }


# ==================== DATA MODELS ====================
class ScanData(BaseModel):
    wave_no: str
    branch_code: Optional[str] = None
    branch_name: Optional[str] = None
    lpn: str
    type: str
    color: str
    qty: int = 1
    emp_id: Optional[str] = None
    pallet_no: Optional[int] = 0   # ✅ เลขพาเลทที่ LPN นี้อยู่ (sync ข้ามเครื่อง)
    expected_previous_qty: Optional[int] = None  # optimistic concurrency: กันหลายเครื่องเขียน LPN เดียวกันทับกัน
    transaction_id: Optional[str] = None  # idempotency key จากเครื่องสแกน ป้องกัน request สำเร็จแต่ response หลุดแล้วบันทึกซ้ำ

ScanData.model_rebuild()   # ← เพิ่มบรรทัดนี้

class ScanBatchData(BaseModel):
    scans: List[ScanData]

ScanBatchData.model_rebuild()

class DeviceStateData(BaseModel):
    device_id: str
    waves: List[str] = []
    branch_code: Optional[str] = None
    pending_count: int = 0
    pending_lpns: List[str] = []
    emp_id: Optional[str] = None


class CombineData(BaseModel):
    master_lpn: str
    child_lpns: List[str]

class CloseData(BaseModel):
    wave_no: str
    branch_code: str = "ALL"
    close_type: str

class PalletStartData(BaseModel):
    waves: List[str]
    booking_no: Optional[str] = None
    branch_code: str
    branch_name: Optional[str] = None
    color: str
    emp_id: Optional[str] = None

class PalletSubmitData(BaseModel):
    waves: List[str]
    booking_no: Optional[str] = None
    branch_code: str
    branch_name: Optional[str] = None
    pallet_no: int
    color: Optional[str] = None
    emp_id: Optional[str] = None

class CorrectionData(BaseModel):
    correction_id: Optional[str] = None
    wave_no: str
    branch_code: str
    branch_name: Optional[str] = None
    lpn: str
    new_qty: int
    reason: str
    note: Optional[str] = None
    emp_id: Optional[str] = None
    pallet_no: Optional[int] = 0
    scan_type: Optional[str] = "Carton"
    color: Optional[str] = "None"

class BookingBranchMoveData(BaseModel):
    target_booking: str
    wave_no: str
    branch_code: str
    reason: str
    note: Optional[str] = None
    emp_id: str

class BookingBranchSplitData(BookingBranchMoveData):
    m: int = 0
    red: int = 0
    blue: int = 0
    green: int = 0
    black: int = 0
    pallet: int = 0
    allow_overage: bool = False

class BookingBranchSplitBatchItem(BaseModel):
    wave_no: str
    branch_code: str
    m: int = 0
    red: int = 0
    blue: int = 0
    green: int = 0
    black: int = 0
    pallet: int = 0
    expected_target_exists: Optional[bool] = None
    expected_target: Optional[dict[str, int]] = None
    expected_available: Optional[dict[str, int]] = None

class BookingBranchSplitBatchData(BaseModel):
    target_booking: str
    emp_id: str
    reason: str = "SPLIT_BOOKING_TO_TRUCK"
    note: Optional[str] = None
    allow_overage: bool = False
    branches: List[BookingBranchSplitBatchItem]

class BookingBranchActualData(BaseModel):
    target_booking: str
    wave_no: str
    branch_code: str
    m: int = 0
    red: int = 0
    blue: int = 0
    green: int = 0
    black: int = 0
    pallet: int = 0
    emp_id: Optional[str] = None

class DocumentSummaryData(BaseModel):
    wave: str
    booking: Optional[str] = None
    branch: str
    branch_name: Optional[str] = None
    bu: Optional[str] = None
    label_count: int = 0
    m: int = 0
    red: int = 0
    blue: int = 0
    green: int = 0
    black: int = 0
    total: int = 0
    pallet: int = 0
    is_hidden: Optional[bool] = False
    is_closed: Optional[bool] = False
    booking_split: Optional[bool] = False
    edited_fields: Optional[List[str]] = None

class DocumentSummaryBatchData(BaseModel):
    summaries: List[DocumentSummaryData]
    emp_id: Optional[str] = None
    # False = snapshot ยอดอัตโนมัติจากหน้าจอ (ใช้ซิงก์รายงานเท่านั้น)
    # True = ผู้ใช้แก้ยอด/ซ่อนสาขาเอง จึงค่อยบันทึกเป็น override ถาวร
    persist_overrides: bool = False
    # Shipping-document edits store actual quantities per Booking and aggregate them to Member Data.
    booking_actuals: bool = False
    # Explicit opt-in after a verified document open; this touches only Delivery report.
    sync_report: bool = False
    reason: Optional[str] = None

class ResetDocumentOverridesData(BaseModel):
    wave: Optional[str] = None
    booking: Optional[str] = None
    emp_id: Optional[str] = None

class UsageEventData(BaseModel):
    event_id: Optional[str] = None
    event_type: str
    emp_id: Optional[str] = None
    emp_name: Optional[str] = None
    wave: Optional[str] = None
    booking: Optional[str] = None
    branch: Optional[str] = None
    status: Optional[str] = "SUCCESS"
    duration_ms: Optional[int] = 0
    detail: Optional[str] = None
    client_time: Optional[str] = None

class ClientDebugEvent(BaseModel):
    event_id: str = Field(default="", max_length=80)
    event_type: str = Field(..., max_length=40)
    app_version: str = Field(default="", max_length=40)
    api_version: str = Field(default="", max_length=40)
    request_id: str = Field(default="", max_length=80)
    page_path: str = Field(default="", max_length=300)
    endpoint: str = Field(default="", max_length=300)
    http_method: str = Field(default="", max_length=12)
    http_status: Optional[int] = None
    error_name: str = Field(default="", max_length=100)
    message: str = Field(default="", max_length=600)
    stack: str = Field(default="", max_length=4000)
    source_file: str = Field(default="", max_length=300)
    line: Optional[int] = None
    column: Optional[int] = None
    client_time: str = Field(default="", max_length=60)

class CloseJobData(BaseModel):
    wave: str
    branch: str
    emp_id: Optional[str] = None
    completed_at: Optional[str] = None
    summary: Optional[DocumentSummaryData] = None

def ensure_booking_override_table():
    global booking_override_table_ready
    if booking_override_table_ready:
        return
    with booking_override_table_lock:
        if booking_override_table_ready:
            return
        ensure_uat_event_sheets()
        booking_override_table_ready = True

def get_booking_branch_assignments(force_refresh: bool = False) -> dict:
    now = time.time()
    with booking_assignments_cache_lock:
        if not force_refresh and booking_assignments_cache["expires_at"] > now:
            return {key: dict(row) for key, row in booking_assignments_cache["data"].items()}
        try:
            ensure_booking_override_table()
            rows = read_uat_event_records("Booking Branch Moves", force=force_refresh)
            data = {}
            for row in reversed(rows):
                key = (str(row.get("Wave_Number") or "").strip(), str(row.get("Branch_Code") or "").strip().upper())
                if all(key) and key not in data:
                    data[key] = row
            booking_assignments_cache.update({
                "data": data,
                "expires_at": time.time() + BOOKING_METADATA_CACHE_TTL_SECONDS,
            })
            return {key: dict(row) for key, row in data.items()}
        except Exception as exc:
            print(f"BOOKING OVERRIDE READ ERROR: {exc}")
            return {key: dict(row) for key, row in booking_assignments_cache["data"].items()}

def ensure_booking_split_table():
    global booking_split_table_ready
    if booking_split_table_ready:
        return
    with booking_split_table_lock:
        if booking_split_table_ready:
            return
        ensure_uat_event_sheets()
        booking_split_table_ready = True

def get_booking_branch_splits(force_refresh: bool = False) -> dict:
    now = time.time()
    with booking_splits_cache_lock:
        if not force_refresh and booking_splits_cache["expires_at"] > now:
            return {key: dict(row) for key, row in booking_splits_cache["data"].items()}
        try:
            ensure_booking_split_table()
            rows = read_uat_event_records("Booking Branch Splits", force=force_refresh)
            data = {}
            for row in reversed(rows):
                key = (str(row.get("Wave_Number") or "").strip(), str(row.get("Branch_Code") or "").strip().upper(),
                       str(row.get("Target_Booking") or "").strip().upper())
                if all(key) and key not in data:
                    data[key] = row
            booking_splits_cache.update({
                "data": data,
                "expires_at": time.time() + BOOKING_METADATA_CACHE_TTL_SECONDS,
            })
            return {key: dict(row) for key, row in data.items()}
        except Exception as exc:
            print(f"BOOKING SPLIT READ ERROR: {exc}")
            return {key: dict(row) for key, row in booking_splits_cache["data"].items()}


def booking_split_reconciliation_warnings(booking_data: dict, parent_data: Optional[dict] = None) -> list:
    """Warn when TMS has truck child Bookings but the parent still has unallocated branches."""
    family = (booking_data or {}).get("booking_split_family") or {}
    children = [item for item in family.get("children") or [] if str(item.get("booking") or "").strip()]
    if not children:
        return []

    parent_booking = str(family.get("parent_booking") or "").strip().upper()
    if not parent_booking:
        if family.get("role") != "parent":
            return []
        parent_booking = str((booking_data or {}).get("booking_no") or "").strip().upper()
    if not parent_booking:
        return []

    try:
        # The parent view carries the remaining quantities after durable child splits.
        # Reading it also makes this check work when the user opened a child Booking.
        if parent_data is None:
            parent_data = get_booking_data_internal(parent_booking)
    except Exception as exc:
        # This is only a print warning. A temporary split-check read must not block printing.
        print(f"⚠️ Booking split print warning unavailable for {parent_booking}: {str(exc)[:160]}")
        return []

    grouped = {}
    document_overrides = parent_data.get("document_overrides") or {}
    for item in parent_data.get("lpn_list") or []:
        wave_digits = re.sub(r"\D", "", str(item.get("wave_no") or ""))
        branch = str(item.get("branch") or "").strip().upper()
        if not wave_digits or not branch:
            continue
        wave = str(int(wave_digits))
        grouped.setdefault((wave, branch), []).append(item)

    pending = []
    for (wave, branch), items in sorted(grouped.items()):
        override = (get_document_overrides_for_wave(wave, parent_booking).get(branch)
                    or document_overrides.get(branch) or {})
        remaining_summary = next((item.get("booking_split_summary") for item in items
                                  if isinstance(item.get("booking_split_summary"), dict)), None)
        if remaining_summary is None:
            remaining_summary = next((item.get("booking_actual_summary") for item in items
                                      if isinstance(item.get("booking_actual_summary"), dict)), None)
        if override.get("is_hidden") or (remaining_summary and remaining_summary.get("is_hidden")):
            continue
        # No saved split/actual snapshot means the full branch is still only
        # attached to the no-vehicle parent, even if the branch is not scanned yet.
        remaining = sum(max(0, _history_int(remaining_summary.get(field)))
                        for field in ("m", "red", "blue", "green", "black", "pallet")) if remaining_summary else 1
        if remaining > 0:
            pending.append({"wave": wave, "branch": branch})

    if not pending:
        return []
    child_bookings = sorted({str(item.get("booking") or "").strip().upper() for item in children})
    return [{
        "code": "TMS_CHILD_BOOKING_UNALLOCATED",
        "parent_booking": parent_booking,
        "child_bookings": child_bookings,
        "missing_branch_count": len(pending),
        "missing_branches": pending,
    }]


ACTUAL_FIELDS = ("m", "red", "blue", "green", "black", "pallet")
ACTUAL_BASELINE_COLUMNS = {
    "m": "Baseline_M", "red": "Baseline_Red", "blue": "Baseline_Blue",
    "green": "Baseline_Green", "black": "Baseline_Black", "pallet": "Baseline_Pallet",
}
ACTUAL_VALUE_COLUMNS = {
    "m": "Actual_M", "red": "Actual_Red", "blue": "Actual_Blue",
    "green": "Actual_Green", "black": "Actual_Black", "pallet": "Actual_Pallet",
}


def _booking_actual_key(wave, branch, booking):
    wave_digits = re.sub(r"\D", "", str(wave or ""))
    return (str(int(wave_digits)) if wave_digits else "",
            str(branch or "").strip().upper(),
            re.sub(r"\s+", "", str(booking or "").strip().upper()))


def get_booking_branch_actuals(force_refresh: bool = False) -> dict:
    now = time.time()
    with booking_actuals_cache_lock:
        if not force_refresh and booking_actuals_cache["expires_at"] > now:
            return {key: dict(row) for key, row in booking_actuals_cache["data"].items()}
    rows = read_uat_event_records("Booking Branch Actuals", force=force_refresh)
    latest = {}
    for row in reversed(rows):
        key = _booking_actual_key(row.get("Wave_Number"), row.get("Branch_Code"), row.get("Booking_No"))
        if all(key) and key not in latest:
            latest[key] = row
    with booking_actuals_cache_lock:
        booking_actuals_cache.update({"data": latest, "expires_at": time.time() + BOOKING_METADATA_CACHE_TTL_SECONDS})
        return {key: dict(row) for key, row in latest.items()}


def _actual_pair_context(wave: str, branch: str, target_booking: str = "",
                         monitoring_rows: Optional[dict] = None, actuals: Optional[dict] = None,
                         history: Optional[dict] = None) -> dict:
    wave_key, branch_key = _booking_actual_key(wave, branch, "")[:2]
    pair_records = {
        key[2]: row for key, row in (actuals or get_booking_branch_actuals()).items()
        if key[0] == wave_key and key[1] == branch_key
    }
    monitor_row = (monitoring_rows or {}).get((wave_key, branch_key)) or {}
    source = next((str(row.get("Source_Booking") or "").strip().upper()
                   for row in pair_records.values() if row.get("Source_Booking")), "")
    if not source:
        assignment = get_booking_branch_assignments().get((wave_key, branch_key)) or {}
        source = str(assignment.get("Assigned_Booking") or "").strip().upper()
    if not source:
        source = str(monitor_row.get("booking") or "").strip().upper()
    if not source:
        source = get_wave_monitoring_booking(wave_key, branch_key)
    if not source:
        assignment = get_booking_branch_assignments().get((wave_key, branch_key)) or {}
        source = str(assignment.get("Previous_Booking") or "").strip().upper()

    baseline_row = next(iter(pair_records.values()), None)
    history = history if history is not None else load_member_history()
    member_row = history.get((wave_key, branch_key)) or {}
    if baseline_row:
        baseline = {field: _history_int(baseline_row.get(ACTUAL_BASELINE_COLUMNS[field])) for field in ACTUAL_FIELDS}
    elif member_row:
        baseline_summary = _member_history_report_summary(member_row)
        baseline = {field: _history_int(baseline_summary.get(field)) for field in ACTUAL_FIELDS}
    else:
        baseline = {field: 0 for field in ACTUAL_FIELDS}

    reserved = {field: 0 for field in ACTUAL_FIELDS}
    for booking_key, row in pair_records.items():
        if booking_key == re.sub(r"\s+", "", str(target_booking or "").strip().upper()):
            continue
        for field in ACTUAL_FIELDS:
            reserved[field] += _history_int(row.get(ACTUAL_VALUE_COLUMNS[field]))
    normalized_target = re.sub(r"\s+", "", str(target_booking or "").strip().upper())
    normalized_source = re.sub(r"\s+", "", source)
    if normalized_source and normalized_source not in pair_records and normalized_source != normalized_target:
        # Until the native Booking explicitly records its actual load, its full
        # source amount remains assigned to it. This prevents a second Booking
        # from silently duplicating boxes the first truck has not released.
        for field in ACTUAL_FIELDS:
            reserved[field] += baseline[field]
    available = {field: max(0, baseline[field] - reserved[field]) for field in ACTUAL_FIELDS}
    return {
        "wave": wave_key, "branch": branch_key, "source_booking": source,
        "monitoring_row": monitor_row, "member_row": member_row,
        "baseline": baseline, "records": pair_records, "available": available,
    }


def persist_booking_branch_actuals(summaries: list, emp_id: str, reason: str = "",
                                  allow_overage: bool = False) -> list:
    """Append actual Booking allocations, optionally recording count differences as warnings."""
    if not summaries:
        return []
    with booking_actual_write_lock:
        latest = get_booking_branch_actuals(force_refresh=True)
        history = load_member_history()
        now_iso = _uat_now_iso()
        events = []
        pairs = []
        pending = {}
        for summary in summaries:
            wave, branch, booking = _booking_actual_key(
                summary.get("wave"), summary.get("branch"), summary.get("booking")
            )
            if not wave or not branch or not booking or branch in INVALID_BRANCH_STRINGS:
                raise HTTPException(status_code=400, detail="ข้อมูล Wave, Booking หรือสาขาไม่ครบ")
            pair_key = (wave, branch)
            if pair_key not in pending:
                context = _actual_pair_context(
                    wave, branch, booking, actuals=latest, history=history
                )
                if not context["records"] and summary.get("booking"):
                    context["source_booking"] = str(summary.get("booking") or "").strip().upper()
                if not context["source_booking"]:
                    context["source_booking"] = str(summary.get("booking") or "").strip().upper()
                if not context["source_booking"]:
                    raise HTTPException(status_code=409, detail=f"ไม่พบ Booking ต้นทางของ {branch} ใน Wave {wave}")
                pending[pair_key] = context
            context = pending[pair_key]
            source = context["source_booking"]
            if booking != re.sub(r"\s+", "", source):
                source_key = _booking_actual_key(wave, branch, source)[2]
                if source_key not in context["records"]:
                    raise HTTPException(status_code=409, detail=f"กรุณาบันทึกยอดจริงของ Booking {source} ก่อนเพิ่มสาขานี้เข้า Booking อื่น")
            current_key = (wave, branch, booking)
            is_hidden = bool(summary.get("is_hidden"))
            edited_fields = summary.get("edited_fields")
            if edited_fields is not None:
                edited_fields = set(edited_fields)
                current_record = context["records"].get(booking)
                latest_override = None
                if current_record is None:
                    latest_override = (get_document_overrides_for_wave(wave, booking) or {}).get(branch) or {}
                for field in ACTUAL_FIELDS:
                    if field in edited_fields:
                        continue
                    if current_record is not None:
                        summary[field] = _history_int(current_record.get(ACTUAL_VALUE_COLUMNS[field]))
                    elif latest_override.get(field) is not None:
                        summary[field] = _history_int(latest_override[field])
            requested = {field: 0 if is_hidden else _history_int(summary.get(field)) for field in ACTUAL_FIELDS}
            other_reserved = {field: 0 for field in ACTUAL_FIELDS}
            for other_booking, record in context["records"].items():
                if other_booking == booking:
                    continue
                for field in ACTUAL_FIELDS:
                    other_reserved[field] += _history_int(record.get(ACTUAL_VALUE_COLUMNS[field]))
            for field in ACTUAL_FIELDS:
                remaining = max(0, context["baseline"][field] - other_reserved[field])
                if requested[field] > remaining:
                    if not allow_overage:
                        raise HTTPException(
                            status_code=409,
                            detail=f"{branch} / Wave {wave}: ยอด {field} {requested[field]} เกินยอดที่ยังจัดสรรได้ {remaining}"
                        )
                if allow_overage:
                    excess = max(0, other_reserved[field] + requested[field] - context["baseline"][field])
                    if excess:
                        summary.setdefault("_actual_overages", {})[field] = {
                            "entered": requested[field],
                            "inspected": context["baseline"][field],
                            "allocated_before": other_reserved[field],
                            "allocated_after": other_reserved[field] + requested[field],
                            "excess": excess,
                        }
                    warning_fields = summary.get("edited_fields")
                    if warning_fields is None:
                        warning_fields = ACTUAL_FIELDS
                    if not is_hidden and field in warning_fields and requested[field] != remaining:
                        difference = requested[field] - remaining
                        summary.setdefault("_actual_warnings", {})[field] = {
                            "entered": requested[field],
                            "expected": remaining,
                            "difference": abs(difference),
                            "direction": "over" if difference > 0 else "short",
                            "inspected": context["baseline"][field],
                            "allocated_before": other_reserved[field],
                            "allocated_after": other_reserved[field] + requested[field],
                        }
            # Keep the sheet override/report payload aligned with the final
            # merged Booking actual, including values retained from another device.
            for field in ACTUAL_FIELDS:
                summary[field] = requested[field]
            summary["total"] = sum(requested[field] for field in REPORT_BOX_FIELDS)
            event = {
                "Event_ID": str(uuid.uuid4()), "Wave_Number": wave, "Branch_Code": branch,
                "Source_Booking": source, "Booking_No": booking,
                "Branch_Name": str(summary.get("branch_name") or context["member_row"].get("branch_name") or branch),
                "BU": member_data_bu(summary.get("bu") or context["member_row"].get("bu")),
                "Label_Count": _history_int(summary.get("label_count") or context["member_row"].get("label_count")),
                **{ACTUAL_BASELINE_COLUMNS[field]: context["baseline"][field] for field in ACTUAL_FIELDS},
                **{ACTUAL_VALUE_COLUMNS[field]: requested[field] for field in ACTUAL_FIELDS},
                "Is_Hidden": 1 if is_hidden else 0,
                "Emp_ID": str(emp_id or "").strip(),
                "Reason": str(summary.get("reason") or reason or "").strip(),
                "Created_At": now_iso,
            }
            events.append(event)
            latest[current_key] = event
            context["records"][booking] = event
            if pair_key not in pairs:
                pairs.append(pair_key)
        append_uat_event_rows("Booking Branch Actuals", events)
        with booking_actuals_cache_lock:
            booking_actuals_cache.update({"data": latest, "expires_at": time.time() + BOOKING_METADATA_CACHE_TTL_SECONDS})
        return pairs


def reconcile_booking_actual_member_data(pairs: list, actuals: Optional[dict] = None,
                                         history: Optional[dict] = None) -> int:
    """Repair Member Data from the durable actual ledger when values differ."""
    if not pairs:
        return 0
    with booking_actual_write_lock:
        actuals = actuals if actuals is not None else get_booking_branch_actuals(force_refresh=True)
        history = history if history is not None else load_member_history()
        member_summaries = []
        for wave, branch in dict.fromkeys(pairs):
            context = _actual_pair_context(wave, branch, actuals=actuals, history=history)
            records = context["records"]
            if not records:
                continue
            # Hidden Booking records carry zero actuals. When every Booking
            # is hidden, the goods may still go on an unplanned Booking: keep
            # the existing Member Data quantities for that Wave and branch.
            # An explicit edit to zero on a visible Booking is still saved.
            if all(str(row.get("Is_Hidden") or "").strip().lower() in ("1", "true", "yes")
                   for row in records.values()):
                continue
            member_row = context["member_row"]
            aggregate = {
                "wave": wave, "branch": branch,
                "branch_name": str(next(iter(records.values())).get("Branch_Name") or branch),
                "bu": member_data_bu(next(iter(records.values())).get("BU") or member_row.get("bu")),
                "label_count": max([_history_int(row.get("Label_Count")) for row in records.values()]
                                    + [_history_int(member_row.get("label_count"))]),
            }
            for field in ACTUAL_FIELDS:
                aggregate[field] = sum(_history_int(row.get(ACTUAL_VALUE_COLUMNS[field])) for row in records.values())
            aggregate["total"] = sum(aggregate[field] for field in REPORT_BOX_FIELDS)
            # Never overwrite Member Data ("Control Outbound แก้ไข") with zero:
            # operators rely on this sheet for original Wave/branch totals even
            # when a Booking is hidden, reset, or goods move to an unplanned Booking.
            if aggregate["total"] <= 0:
                continue
            aggregate["allow_zero_update"] = False
            same = member_row and all(
                _history_int(member_row.get(field)) == _history_int(aggregate.get(field))
                for field in (*ACTUAL_FIELDS, "total")
            )
            if not same:
                member_summaries.append(aggregate)
        if member_summaries:
            write_member_history_summaries(member_summaries)
        return len(member_summaries)


def sync_booking_actual_pairs(pairs: list):
    """Recompute Member Data from actual Booking totals and reconcile report rows."""
    if not pairs:
        return
    reconcile_booking_actual_member_data(pairs)
    actuals = get_booking_branch_actuals(force_refresh=True)
    history = load_member_history()
    report_summaries = []
    for wave, branch in dict.fromkeys(pairs):
        context = _actual_pair_context(wave, branch, actuals=actuals, history=history)
        records = context["records"]
        if not records:
            continue
        member_row = context["member_row"]
        aggregate = {
            "wave": wave, "branch": branch,
            "branch_name": str(next(iter(records.values())).get("Branch_Name") or branch),
            "bu": member_data_bu(next(iter(records.values())).get("BU") or member_row.get("bu")),
            "label_count": max([_history_int(row.get("Label_Count")) for row in records.values()]
                                + [_history_int(member_row.get("label_count"))]),
        }
        for field in ACTUAL_FIELDS:
            aggregate[field] = sum(_history_int(row.get(ACTUAL_VALUE_COLUMNS[field])) for row in records.values())
        aggregate["total"] = sum(aggregate[field] for field in REPORT_BOX_FIELDS)
        aggregate["allow_zero_update"] = True
        for booking_key, row in records.items():
            candidate = {
                "wave": wave, "branch": branch,
                "booking": str(row.get("Booking_No") or booking_key).strip().upper(),
                "branch_name": str(row.get("Branch_Name") or aggregate["branch_name"]),
                "bu": member_data_bu(row.get("BU") or aggregate["bu"]),
                "label_count": _history_int(row.get("Label_Count") or aggregate["label_count"]),
                **{field: _history_int(row.get(ACTUAL_VALUE_COLUMNS[field])) for field in ACTUAL_FIELDS},
                "is_hidden": str(row.get("Is_Hidden") or "").strip().lower() in ("1", "true", "yes"),
                "allow_zero_update": True, "booking_actual": True,
            }
            candidate["total"] = sum(candidate[field] for field in REPORT_BOX_FIELDS)
            if candidate["total"] <= 0:
                candidate["is_hidden"] = True
            report_summaries.append(candidate)
    if report_summaries:
        sync_uat_delivery_report_summaries(report_summaries)
    # The exact affected report rows were synchronized above. Avoid launching
    # an additional full-sheet repair after every allocation; the periodic
    # reconciler still repairs missed rows after restarts or transient failures.
    request_uat_report_reconcile()


def _build_booking_split_report_summaries(wave: str, branch: str, source: str, target: str,
                                          preview: dict, requested: dict, split_records: dict) -> list:
    """Build both Booking rows from one Wave total and the latest active split events."""
    split_columns = {"m": "M_Count", "red": "Red_Count", "blue": "Blue_Count",
                     "green": "Green_Count", "black": "Black_Count", "pallet": "Pallet_Count"}
    active = [
        split for (split_wave, split_branch, _split_target), split in split_records.items()
        if split_wave == wave and split_branch == branch
        and _uat_event_is_active(split.get("Is_Active", True))
    ]
    allocated = {
        field: sum(_history_int(split.get(column)) for split in active)
        for field, column in split_columns.items()
    }
    available = preview.get("totals") or {}
    source_totals = {
        field: max(0, _history_int(available.get(field)) - allocated[field])
        for field in split_columns
    }
    target_split = next((
        split for (split_wave, split_branch, split_target), split in split_records.items()
        if split_wave == wave and split_branch == branch and split_target == target
        and _uat_event_is_active(split.get("Is_Active", True))
    ), None)
    target_totals = {
        field: _history_int((target_split or {}).get(column, requested.get(field, 0)))
        for field, column in split_columns.items()
    }
    common = {
        "wave": wave,
        "branch": branch,
        "branch_name": str(preview.get("branch_name") or branch),
        "bu": preview.get("bu"),
        "label_count": _history_int(preview.get("lpn_total")),
        "booking_split": True,
        "is_closed": bool(preview.get("closed_at")),
    }
    source_summary = normalize_report_summary({
        **common, "booking": source, **source_totals, "allow_zero_update": True,
        "is_hidden": sum(source_totals[field] for field in REPORT_BOX_FIELDS) <= 0,
    })
    target_summary = normalize_report_summary({
        **common, "booking": target, **target_totals,
    })
    return [source_summary, target_summary]


def persist_target_booking_split_edits(summaries: list, emp_id: str, reason: str = "") -> list:
    """Make manual edits to a split target authoritative for both booking views."""
    splits = get_booking_branch_splits(force_refresh=True)
    rows = []
    affected_sources = []
    split_value_columns = {"m": "M_Count", "red": "Red_Count", "blue": "Blue_Count",
                           "green": "Green_Count", "black": "Black_Count", "pallet": "Pallet_Count"}
    now_iso = _uat_now_iso()
    for item in summaries or []:
        if not item.get("booking_split"):
            continue
        key = (str(item.get("wave") or ""), str(item.get("branch") or "").strip().upper(),
               str(item.get("booking") or "").strip().upper())
        current = splits.get(key)
        if not current or not bool(current.get("Is_Active", True)):
            # The native/source side also carries booking_split_summary. Only
            # a target allocation row may be edited directly here.
            continue
        source = str(current.get("Source_Booking") or "").strip().upper()
        edited_fields = item.get("edited_fields")
        if edited_fields is not None:
            edited_fields = set(edited_fields)
            for field, column in split_value_columns.items():
                if field not in edited_fields:
                    item[field] = _history_int(current.get(column))
            item["total"] = sum(_history_int(item.get(field)) for field in REPORT_BOX_FIELDS)
        if not item.get("is_hidden"):
            warning_fields = item.get("edited_fields")
            if warning_fields is None:
                warning_fields = ACTUAL_FIELDS
            for field, column in split_value_columns.items():
                if field not in warning_fields:
                    continue
                expected = _history_int(current.get(column))
                entered = _history_int(item.get(field))
                if entered == expected:
                    continue
                difference = entered - expected
                item.setdefault("_actual_warnings", {})[field] = {
                    "entered": entered,
                    "expected": expected,
                    "difference": abs(difference),
                    "direction": "over" if difference > 0 else "short",
                    "inspected": expected,
                    "allocated_before": 0,
                    "allocated_after": entered,
                }
        rows.append({
            "Event_ID": str(uuid.uuid4()), "Wave_Number": key[0], "Branch_Code": key[1],
            "Source_Booking": source, "Target_Booking": key[2],
            "M_Count": item["m"], "Red_Count": item["red"], "Blue_Count": item["blue"],
            "Green_Count": item["green"], "Black_Count": item["black"],
            "Pallet_Count": item["pallet"], "Is_Active": True,
            "Reason": str(reason or "MANUAL_TOTAL_SAVE").strip(),
            "Note": "Updated from UAT shipping document", "Emp_ID": str(emp_id or "").strip(),
            "Created_At": now_iso,
        })
        affected_sources.append((source, key[0], key[1]))
    if rows:
        append_uat_event_rows("Booking Branch Splits", rows)
        with booking_splits_cache_lock:
            booking_splits_cache["expires_at"] = 0.0
        with booking_waves_cache_lock:
            for source, _, _ in affected_sources:
                booking_waves_cache.pop(source, None)
            for item in rows:
                booking_waves_cache.pop(item["Target_Booking"], None)
    return affected_sources

# ==================== ROUTES & APIs ====================

@app.get("/")
async def read_root():
    return {
        "status": "ok",
        "message": "Scanner API UAT is running",
        "environment": APP_ENV,
        "data_source": "google_sheets",
        "legacy_transport_workbook": "read_only",
        "scan_feature_enabled": SCAN_FEATURE_ENABLED,
        "scan_demo_only": SCAN_DEMO_ONLY,
    }

# ✅ Health Check Endpoint: ตอบสนองเร็ว <5ms สำหรับ keep-alive heartbeat
@app.get("/api/health")
def health_check(response: Response, deep: bool = False):
    """Cheap by default so the keep-alive ping costs nothing; ?deep=1 verifies Google auth.

    Not async: this takes the blocking member_history_lock, and ?deep=1 does a
    Google token round-trip. On an async route both would run on the event loop
    and stall every other in-flight request on the single worker.
    """
    response.headers["Cache-Control"] = "no-store"
    response.headers["Connection"] = "keep-alive"
    if os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip():
        creds_source = "GOOGLE_SERVICE_ACCOUNT_JSON"
    elif os.path.exists(os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "")):
        creds_source = f"file:{os.environ.get('GOOGLE_APPLICATION_CREDENTIALS')}"
    else:
        creds_source = "default_adc"
    creds_ok = None
    creds_error = None
    if deep:
        # Building the session touches the token endpoint, so only do it on request.
        try:
            get_sheets_session()
            creds_ok = True
        except Exception as e:
            creds_ok = False
            creds_error = str(e)[:200]
    with member_history_lock:
        history_rows = len(member_history_cache.get("data") or {})
        history_fresh = member_history_cache.get("expires_at", 0) > time.time()
    return {
        "status": "ok", "version": APP_VERSION, "timestamp": time.time(),
        "environment": APP_ENV,
        "data_source": "google_sheets",
        "legacy_transport_workbook": "read_only",
        "scan_feature_enabled": SCAN_FEATURE_ENABLED,
        "uptime_seconds": int(time.time() - PROCESS_STARTED_AT),
        "member_data": {"rows": history_rows, "fresh": history_fresh},
        "google_credentials": {
            "source": creds_source,
            "ok": creds_ok,
            "error": creds_error,
            "checked": bool(deep),
        },
    }

@app.get("/api/employee")
def employee_lookup(emp_id: str, response: Response):
    """Proxy employee verification so new devices do not depend on browser CORS to Apps Script.

    Deliberately NOT `async def`: the Apps Script call below is a blocking
    urlopen with an 8 second timeout. On an async route that runs *on the event
    loop*, so one slow login froze every other request on this service - there
    is only one worker and every handheld shares it. A plain `def` route is run
    in FastAPI's threadpool, where blocking I/O belongs.
    """
    response.headers["Cache-Control"] = "no-store"
    clean_id = str(emp_id or "").strip()[:80]
    if not clean_id:
        raise HTTPException(status_code=400, detail="emp_id is required")

    # แท็บรายชื่อพนักงานมาก่อน Apps Script สองเหตุผล:
    #   1. ช่อง "เจ้าหน้าที่" บนใบคุมส่งสินค้าต้องเป็นชื่อ-นามสกุลจริงจากแท็บนี้
    #      ค่าที่ Apps Script คืนมาบางรหัสเป็นคำว่า "พนักงาน" เฉย ๆ
    #   2. Apps Script ล่มได้ (วัดเมื่อ 21 ก.ย.: ตอบ 503 ทุกรหัส และยิงตรงก็
    #      timeout ที่ 45 วิ) ซึ่งเดิมทำให้ล็อกอินไม่ได้เลยทั้งที่รายชื่ออยู่ในแท็บ
    # ยังเรียก Apps Script ต่อสำหรับรหัสที่ไม่มีในแท็บ จึงไม่มีใครล็อกอินได้น้อยลง
    roster_name = staff_display_name(clean_id)
    if roster_name:
        return {
            "success": True,
            "emp_id": clean_id,
            "emp_name": roster_name,
            "emp_name_source": "staff_directory",
        }

    url = EMPLOYEE_LOOKUP_URL + "?emp_id=" + urllib.parse.quote(clean_id, safe="")
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "Pro-Scanner-UAT/1.4"})
        with urllib.request.urlopen(request, timeout=8) as upstream:
            payload = json.loads(upstream.read().decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"employee service unavailable: {type(exc).__name__}")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=502, detail="invalid employee service response")
    return payload


@app.get("/api/test-sheets-write")
def test_sheets_write():
    """ทดสอบการเขียน Google Sheets จริงๆ — ใช้สำหรับ debug เท่านั้น"""
    results = {}
    # ทดสอบ auth
    try:
        session = get_sheets_session()
        results["auth"] = "ok"
    except Exception as e:
        results["auth"] = f"FAIL: {e}"
        return {"success": False, "results": results}
    # ทดสอบ read Member Data
    try:
        lookup_range = urllib.parse.quote("Member Data!A1:D3", safe="")
        read_res = session.get(
            f"https://sheets.googleapis.com/v4/spreadsheets/{MEMBER_HISTORY_SPREADSHEET_ID}/values/{lookup_range}",
            timeout=SHEETS_HTTP_TIMEOUT
        )
        read_res.raise_for_status()
        results["member_data_read"] = f"ok ({len(read_res.json().get('values', []))} rows)"
    except Exception as e:
        results["member_data_read"] = f"FAIL: {e}"
    # ทดสอบ read UAT Report
    try:
        lookup_range = urllib.parse.quote(f"'{UAT_REPORT_TEST_SHEET_NAME}'!A1:D3", safe="")
        read_res = session.get(
            f"https://sheets.googleapis.com/v4/spreadsheets/{UAT_REPORT_TEST_SPREADSHEET_ID}/values/{lookup_range}",
            timeout=SHEETS_HTTP_TIMEOUT
        )
        read_res.raise_for_status()
        results["uat_report_read"] = f"ok ({len(read_res.json().get('values', []))} rows)"
    except Exception as e:
        results["uat_report_read"] = f"FAIL: {e}"
    return {
        "success": all("FAIL" not in str(v) for v in results.values()),
        "spreadsheets": {
            "member_data": f"https://docs.google.com/spreadsheets/d/{MEMBER_HISTORY_SPREADSHEET_ID}",
            "uat_report": f"https://docs.google.com/spreadsheets/d/{UAT_REPORT_TEST_SPREADSHEET_ID}",
        },
        "results": results
    }



@app.get("/api/branch-provinces")
def get_branch_provinces(force: bool = False):
    """Serve the branch master using authenticated Google Sheets access."""
    session = get_sheets_session()
    province_map = load_branch_province_map(session, force=force)
    return {
        "success": True,
        "source": BRANCH_MASTER_SHEET_NAME,
        "count": len(province_map),
        "branches": province_map,
    }


USAGE_EVENT_TYPES = {
    "LOGIN", "LOGOUT", "SEARCH", "OPEN_DOCUMENT", "PRINT_DOCUMENT",
    "SAVE_DOCUMENT", "VIEW_DASHBOARD"
}


def _parse_event_datetime(value):
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=7)))
        return parsed.astimezone(datetime.timezone.utc)
    except (TypeError, ValueError):
        return None


def _parse_report_date(value):
    raw = str(value or "").strip().split(" ")[0]
    for pattern in ("%Y-%m-%d", "%d/%m/%Y", "%d/%m/%y"):
        try:
            parsed = datetime.datetime.strptime(raw, pattern).date()
            if parsed.year > 2400:
                parsed = parsed.replace(year=parsed.year - 543)
            return parsed
        except ValueError:
            continue
    return None


def load_dashboard_operations_rows() -> list:
    """Read the isolated UAT Delivery report at most once every five minutes."""
    now = time.time()
    if dashboard_operations_cache["expires_at"] > now:
        return copy.deepcopy(dashboard_operations_cache["rows"])
    with dashboard_operations_lock:
        now = time.time()
        if dashboard_operations_cache["expires_at"] > now:
            return copy.deepcopy(dashboard_operations_cache["rows"])
        values = _sheet_values(
            get_sheets_session(), UAT_REPORT_TEST_SPREADSHEET_ID,
            f"'{UAT_REPORT_TEST_SHEET_NAME}'!C:T"
        )
        rows = []
        for raw in values[1:]:
            row = list(raw) + [""] * max(0, 18 - len(raw))
            pick_date = _parse_report_date(row[0])
            if not pick_date:
                continue
            numbers = []
            for value in row[12:18]:
                try:
                    numbers.append(max(0, int(float(str(value or 0).replace(",", "")))))
                except (TypeError, ValueError):
                    numbers.append(0)
            rows.append({
                "date": pick_date.isoformat(), "booking": str(row[5] or "0").strip() or "0",
                "wave": str(row[7] or "").strip(), "branch": str(row[8] or "").strip(),
                "m": numbers[0], "red": numbers[1], "blue": numbers[2],
                "green": numbers[3], "black": numbers[4], "total": numbers[5],
            })
        dashboard_operations_cache.update({"expires_at": time.time() + 300, "rows": rows})
        return copy.deepcopy(rows)


def _dashboard_reference_matches(row: dict, query: str) -> bool:
    """Match a Booking, Wave, or branch code without issuing another Sheets read."""
    if not query:
        return True
    return any(query in str(row.get(field) or "").upper()
               for field in ("booking", "wave", "branch"))


# The document page sends a full quantity payload for show/hide actions too, so
# these reasons must never be read as a hand-edited total.
DOCUMENT_VISIBILITY_REASONS = {"hide_branch", "restore_branch", "restore_all_branches"}


def _dashboard_correction_metrics(range_from, range_to, query: str, include_branches: bool = False) -> dict:
    """Daily data-entry accuracy: branches counted vs branches whose totals were hand-edited.

    The denominator comes from Member Data: one row per (Wave, branch) carries
    the date its totals were recorded, so "reviewed" is the work that actually
    happened that day. Branch Close Status cannot be the baseline on this
    deployment - /api/close-job is held behind SCAN_FEATURE_ENABLED (HTTP 423),
    so that tab holds 0 rows and every single day used to report 0 reviewed /
    0 corrected while the override log held 658 real edits.

    The numerator counts a branch once per day when someone saved a manual
    total for it. The document page only sends branches the operator actually
    edited, so one row is one hand correction. Visibility actions and branches
    moved or split between Bookings are excluded: that is transport
    re-planning, not a data-entry mistake.
    """
    definition = ("แก้ไขยอด = สาขาที่พนักงานกดบันทึกแก้ยอดกล่องเองในเอกสาร "
                  "เทียบกับสาขาที่บันทึกยอดใน Member Data วันนั้น "
                  "(ไม่รวมซ่อน/แสดงสาขา, ย้ายทั้งสาขา, แบ่งบางส่วน)")
    empty = {"summary": {"reviewed_branch_count": 0, "corrected_branch_count": 0,
                          "correct_branch_count": 0, "correction_rate_pct": 0},
             "daily": [], "definition": definition}
    try:
        overrides = read_uat_event_records("Document Overrides")
        moves = read_uat_event_records("Booking Branch Moves")
        splits = read_uat_event_records("Booking Branch Splits")
    except Exception as exc:
        print(f"Dashboard corrections unavailable: {str(exc)[:160]}")
        return empty

    def norm(value):
        return re.sub(r"\s+", "", str(value or "").strip().upper())

    def wave_of(value):
        digits = re.sub(r"\D", "", str(value or ""))
        return str(int(digits)) if digits else ""

    def branch_key(row, booking_field="Booking_No"):
        return (wave_of(row.get("Wave_Number")), norm(row.get(booking_field)), norm(row.get("Branch_Code")))

    excluded = set()
    for row in moves:
        key = branch_key(row)
        if key[0] and key[2]:
            excluded.add((key[0], key[2]))
    for row in splits:
        key = branch_key(row, "Source_Booking")
        if key[0] and key[2]:
            excluded.add((key[0], key[2]))

    # Read the baseline from the warm cache only. A supervisor opening the
    # dashboard must never trigger the cold 144k-row download: that is the
    # request that used to take the whole worker past 512 MB.
    try:
        with member_history_lock:
            warm = bool(member_history_cache.get("data"))
        if warm:
            load_member_history()
        else:
            schedule_member_history_refresh()
            print("Dashboard corrections baseline not warm yet; reporting edits only")
    except Exception as exc:
        print(f"Dashboard corrections baseline unavailable: {str(exc)[:160]}")
    reviewed_by_day = {}
    reviewed_keys = set()
    for day_iso, keys in member_history_branches_by_date().items():
        try:
            day = datetime.date.fromisoformat(day_iso)
        except ValueError:
            continue
        if not (range_from <= day <= range_to):
            continue
        matched = {key for key in keys if _dashboard_reference_matches(
            {"wave": key[0], "booking": "", "branch": key[1]}, query)}
        if matched:
            reviewed_by_day[day_iso] = len(matched)
            reviewed_keys.update(matched)

    corrected_by_day = {}
    corrected_keys = set()
    # Boxes are read from the override row itself. A "before vs after"
    # difference is not available: Member Data is upserted with the edited
    # figure (write_member_history_summaries), so the pre-edit total is gone
    # by the time anything could compare against it.
    day_branch_boxes = {}
    branch_detail = {}
    for row in overrides:
        if norm(row.get("Action")) != "UPSERT":
            continue
        if str(row.get("Is_Hidden") or "").strip().lower() in ("1", "true", "yes"):
            continue
        if str(row.get("Reason") or "").strip().lower() in DOCUMENT_VISIBILITY_REASONS:
            continue
        key = branch_key(row)
        if not key[0] or not key[2] or (key[0], key[2]) in excluded:
            continue
        if not _dashboard_reference_matches({"wave": key[0], "booking": key[1], "branch": key[2]}, query):
            continue
        created = _parse_event_datetime(row.get("Created_At"))
        if not created:
            continue
        day = created.astimezone(datetime.timezone(datetime.timedelta(hours=7))).date()
        if not (range_from <= day <= range_to):
            continue
        # One branch edited three times in a day is one branch, not three,
        # and the boxes that count are the ones it was left on.
        unique = (day.isoformat(), key[0], key[2])
        boxes = 0
        try:
            boxes = max(0, int(float(str(row.get("Total_Count") or 0).replace(",", ""))))
        except (TypeError, ValueError):
            boxes = 0
        previous = day_branch_boxes.get(unique)
        if previous is None or created >= previous[0]:
            day_branch_boxes[unique] = (created, boxes)
            if include_branches:
                def _count(field):
                    try:
                        return max(0, int(float(str(row.get(field) or 0).replace(",", ""))))
                    except (TypeError, ValueError):
                        return 0
                branch_detail[unique] = {
                    "date": day.isoformat(),
                    "saved_at": created.astimezone(datetime.timezone(datetime.timedelta(hours=7))).strftime("%Y-%m-%d %H:%M"),
                    "wave_no": key[0], "booking_no": key[1], "branch_code": key[2],
                    "branch_name": str(row.get("Branch_Name") or "").strip(),
                    "m": _count("M_Count"), "red": _count("Red_Count"), "blue": _count("Blue_Count"),
                    "green": _count("Green_Count"), "black": _count("Black_Count"),
                    "total": boxes, "pallet": _count("Pallet_Count"),
                    "reason": str(row.get("Reason") or "").strip(),
                    "emp_id": str(row.get("Emp_ID") or "").strip(),
                }
        if unique in corrected_keys:
            continue
        corrected_keys.add(unique)
        corrected_by_day[day.isoformat()] = corrected_by_day.get(day.isoformat(), 0) + 1

    boxes_by_day = {}
    for (date_key, _wave, _branch), (_created, boxes) in day_branch_boxes.items():
        boxes_by_day[date_key] = boxes_by_day.get(date_key, 0) + boxes

    daily = []
    for offset in range((range_to - range_from).days + 1):
        date_key = (range_from + datetime.timedelta(days=offset)).isoformat()
        reviewed = reviewed_by_day.get(date_key, 0)
        corrected = corrected_by_day.get(date_key, 0)
        boxes = boxes_by_day.get(date_key, 0)
        daily.append({"date": date_key, "reviewed_branch_count": reviewed,
                      "corrected_branch_count": corrected,
                      "corrected_box_count": boxes,
                      "avg_box_per_corrected_branch": round(boxes / corrected, 1) if corrected else 0,
                      "correct_branch_count": max(0, reviewed - corrected),
                      "correction_rate_pct": min(100.0, round(corrected / reviewed * 100, 1)) if reviewed else 0})
    reviewed_total = len(reviewed_keys)
    corrected_total = len(corrected_keys)
    boxes_total = sum(boxes_by_day.values())
    return {"summary": {"reviewed_branch_count": reviewed_total,
                         "corrected_branch_count": corrected_total,
                         "corrected_box_count": boxes_total,
                         "correct_branch_count": max(0, reviewed_total - corrected_total),
                         "correction_rate_pct": min(100.0, round(corrected_total / reviewed_total * 100, 1)) if reviewed_total else 0},
            "daily": daily,
            "branches": sorted(branch_detail.values(),
                               key=lambda item: (item["date"], item["branch_code"])) if include_branches else [],
            "definition": definition}


@app.get("/api/corrections-export")
def get_corrections_export(days: int = 30, q: str = "", date_from: str = "", date_to: str = ""):
    """The rows behind the daily accuracy card, for the dashboard's Excel export.

    Deliberately not part of /api/dashboard: the branch list is a few hundred
    rows that only matter once somebody clicks export, and this service runs one
    worker for every handheld on the floor.
    """
    days = max(1, min(int(days or 30), 30))
    query = re.sub(r"\s+", " ", str(q or "").strip()).upper()[:120]
    bangkok_tz = datetime.timezone(datetime.timedelta(hours=7))
    today_bkk = datetime.datetime.now(datetime.timezone.utc).astimezone(bangkok_tz).date()
    requested_from = _parse_report_date(date_from) if date_from else None
    requested_to = _parse_report_date(date_to) if date_to else None
    if date_from and not requested_from:
        raise HTTPException(status_code=400, detail="date_from must be YYYY-MM-DD")
    if date_to and not requested_to:
        raise HTTPException(status_code=400, detail="date_to must be YYYY-MM-DD")
    range_to = requested_to or today_bkk
    range_from = requested_from or (range_to - datetime.timedelta(days=days - 1))
    if range_from > range_to:
        raise HTTPException(status_code=400, detail="date_from must not be after date_to")
    result = _dashboard_correction_metrics(range_from, range_to, query, include_branches=True)
    result.update({"status": "success", "query": query,
                   "date_from": range_from.isoformat(), "date_to": range_to.isoformat()})
    return result


@app.post("/api/usage-event")
def record_usage_event(data: UsageEventData, background_tasks: BackgroundTasks):
    """Queue one lightweight UAT usage event; never block the user's document flow."""
    event_type = re.sub(r"[^A-Z_]", "", str(data.event_type or "").strip().upper())
    if event_type not in USAGE_EVENT_TYPES:
        raise HTTPException(status_code=400, detail="unsupported event_type")
    status = re.sub(r"[^A-Z_]", "", str(data.status or "SUCCESS").strip().upper())[:20] or "SUCCESS"
    row = {
        "Event_ID": str(data.event_id or uuid.uuid4())[:80],
        "Event_Type": event_type,
        "Emp_ID": str(data.emp_id or "").strip()[:40],
        "Emp_Name": str(data.emp_name or "").strip()[:120],
        "Wave_Number": str(data.wave or "").strip()[:120],
        "Booking_No": str(data.booking or "").strip().upper()[:120],
        "Branch_Code": str(data.branch or "").strip().upper()[:40],
        "Status": status,
        "Duration_Ms": max(0, min(int(data.duration_ms or 0), 600000)),
        "Detail": str(data.detail or "").strip()[:240],
        "Client_Time": str(data.client_time or "").strip()[:60],
        "Created_At": _uat_now_iso(),
    }
    background_tasks.add_task(append_uat_event_rows, "Usage Events", [row])
    return {"status": "queued", "event_id": row["Event_ID"]}


client_debug_rate_lock = Lock()
client_debug_rate_buckets = {}
CLIENT_DEBUG_RATE_LIMIT = 30
CLIENT_DEBUG_RATE_WINDOW_SECONDS = 60
CLIENT_DEBUG_EVENT_TYPES = {
    "JS_ERROR", "UNHANDLED_REJECTION", "RESOURCE_ERROR", "API_ERROR", "NETWORK_ERROR"
}


def _allow_client_debug_event(client_key: str) -> bool:
    now = time.time()
    cutoff = now - CLIENT_DEBUG_RATE_WINDOW_SECONDS
    with client_debug_rate_lock:
        recent = [stamp for stamp in client_debug_rate_buckets.get(client_key, []) if stamp > cutoff]
        if len(recent) >= CLIENT_DEBUG_RATE_LIMIT:
            client_debug_rate_buckets[client_key] = recent
            return False
        recent.append(now)
        client_debug_rate_buckets[client_key] = recent
        if len(client_debug_rate_buckets) > 1024:
            for key in [key for key, stamps in client_debug_rate_buckets.items()
                        if not stamps or stamps[-1] <= cutoff]:
                client_debug_rate_buckets.pop(key, None)
        return True


def _safe_debug_path(value, limit: int = 300) -> str:
    path = str(value or "").split("?", 1)[0].split("#", 1)[0].strip()
    if not path.startswith("/") or path.startswith("//"):
        return ""
    return _safe_debug_text(path, limit)


@app.post("/api/client-error", status_code=202)
def capture_client_error(data: ClientDebugEvent, request: Request):
    """Persist a bounded, redacted browser diagnostic in the isolated UAT log."""
    event_type = re.sub(r"[^A-Z_]", "", str(data.event_type or "").strip().upper())
    if event_type not in CLIENT_DEBUG_EVENT_TYPES:
        raise HTTPException(status_code=400, detail="unsupported diagnostic event")
    client_key = request.client.host if request.client else "unknown"
    if not _allow_client_debug_event(client_key):
        raise HTTPException(status_code=429, detail="diagnostic rate limit reached")

    def safe_int(value, maximum=999999):
        try:
            return max(0, min(int(value or 0), maximum))
        except (TypeError, ValueError):
            return 0

    event_id = _safe_debug_text(data.event_id or uuid.uuid4(), 80)
    row = {
        "Event_ID": event_id,
        "Event_Type": event_type,
        "App_Version": _safe_debug_text(data.app_version or "unknown", 40),
        "API_Version": _safe_debug_text(data.api_version or "", 40),
        "Request_ID": _safe_debug_text(data.request_id or "", 80),
        "Ingest_Request_ID": _safe_debug_text(getattr(request.state, "request_id", ""), 80),
        "Page_Path": _safe_debug_path(data.page_path),
        "Endpoint": _safe_debug_path(data.endpoint),
        "HTTP_Method": _safe_debug_text(data.http_method or "", 12).upper(),
        "HTTP_Status": safe_int(data.http_status, 599),
        "Error_Name": _safe_debug_text(data.error_name or "", 100),
        "Error_Message": _safe_debug_text(data.message or "", 600),
        "Stack": _safe_debug_text(data.stack or "", 4000),
        "Source_File": _safe_debug_path(data.source_file),
        "Line": safe_int(data.line),
        "Column": safe_int(data.column),
        "User_Agent": _safe_debug_text(request.headers.get("user-agent", ""), 240),
        "Client_Time": _safe_debug_text(data.client_time or "", 60),
        "Created_At": _uat_now_iso(),
    }
    try:
        append_uat_event_rows("Debug Events", [row])
    except Exception as exc:
        # The browser keeps this event in its local queue when the API returns 5xx.
        print(json.dumps({
            "event": "debug_event_persist_failed",
            "request_id": getattr(request.state, "request_id", ""),
            "error": _safe_debug_text(exc, 800),
        }, ensure_ascii=False), flush=True)
        raise HTTPException(status_code=503, detail="diagnostic storage unavailable")
    return {"status": "stored", "event_id": event_id}


@app.get("/api/dashboard")
def get_usage_dashboard(response: Response, days: int = 7, q: str = "", employee: str = "",
                        date_from: str = "", date_to: str = ""):
    """Aggregate UAT usage without exposing raw Sheet access to the browser."""
    days = max(1, min(int(days or 7), 30))
    query = re.sub(r"\s+", " ", str(q or "").strip()).upper()[:120]
    employee_filter = str(employee or "").strip().upper()[:40]
    started = time.perf_counter()
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    bangkok_tz = datetime.timezone(datetime.timedelta(hours=7))
    today_bkk = now_utc.astimezone(bangkok_tz).date()
    requested_from = _parse_report_date(date_from) if date_from else None
    requested_to = _parse_report_date(date_to) if date_to else None
    if date_from and not requested_from:
        raise HTTPException(status_code=400, detail="date_from must be YYYY-MM-DD")
    if date_to and not requested_to:
        raise HTTPException(status_code=400, detail="date_to must be YYYY-MM-DD")
    range_to = requested_to or today_bkk
    range_from = requested_from or (range_to - datetime.timedelta(days=days - 1))
    if range_from > range_to:
        raise HTTPException(status_code=400, detail="date_from must not be after date_to")
    if (range_to - range_from).days >= 366:
        raise HTTPException(status_code=400, detail="date range must not exceed 366 days")
    period_days = (range_to - range_from).days + 1
    records = read_uat_event_records("Usage Events")
    events = []
    employee_options_map = {}
    for row in records:
        created = _parse_event_datetime(row.get("Created_At"))
        created_day = created.astimezone(bangkok_tz).date() if created else None
        if not created_day or created_day < range_from or created_day > range_to:
            continue
        try:
            duration = max(0, int(float(row.get("Duration_Ms") or 0)))
        except (TypeError, ValueError):
            duration = 0
        event = {
            "event_type": str(row.get("Event_Type") or "").strip().upper(),
            "emp_id": str(row.get("Emp_ID") or "").strip(),
            "emp_name": str(row.get("Emp_Name") or "").strip(),
            "wave": str(row.get("Wave_Number") or "").strip(),
            "booking": str(row.get("Booking_No") or "").strip(),
            "branch": str(row.get("Branch_Code") or "").strip(),
            "status": str(row.get("Status") or "SUCCESS").strip().upper(),
            "duration_ms": duration,
            "detail": str(row.get("Detail") or "").strip(),
            "created_at": created.isoformat(),
        }
        events.append(event)
        employee_key = event["emp_id"].upper()
        if employee_key:
            option = employee_options_map.setdefault(employee_key, {
                "emp_id": event["emp_id"], "emp_name": event["emp_name"],
            })
            if event["emp_name"]:
                option["emp_name"] = event["emp_name"]

    employee_options = sorted(employee_options_map.values(),
                              key=lambda item: ((item["emp_name"] or item["emp_id"]).casefold(), item["emp_id"].casefold()))
    events = [event for event in events
              if _dashboard_reference_matches(event, query)
              and (not employee_filter or event["emp_id"].upper() == employee_filter)]

    type_counts = {event_type: 0 for event_type in sorted(USAGE_EVENT_TYPES)}
    user_map = {}
    date_keys = []
    daily_map = {}
    for offset in range(period_days):
        key = (range_from + datetime.timedelta(days=offset)).isoformat()
        date_keys.append(key)
        daily_map[key] = {"date": key, "actions": 0, "searches": 0, "prints": 0, "errors": 0, "users": set()}

    successful = 0
    search_durations = []
    for event in events:
        event_type = event["event_type"]
        type_counts[event_type] = type_counts.get(event_type, 0) + 1
        is_error = event["status"] in {"ERROR", "FAILED", "NOT_FOUND", "TIMEOUT"}
        if not is_error:
            successful += 1
        if event_type == "SEARCH" and event["duration_ms"] > 0:
            search_durations.append(event["duration_ms"])

        parsed_created = _parse_event_datetime(event["created_at"])
        day_key = parsed_created.astimezone(bangkok_tz).date().isoformat() if parsed_created else ""
        if day_key in daily_map:
            daily = daily_map[day_key]
            daily["actions"] += 1
            daily["searches"] += 1 if event_type == "SEARCH" else 0
            daily["prints"] += 1 if event_type == "PRINT_DOCUMENT" else 0
            daily["errors"] += 1 if is_error else 0
            if event["emp_id"]:
                daily["users"].add(event["emp_id"])

        emp_id = event["emp_id"] or "ไม่ระบุ"
        user = user_map.setdefault(emp_id, {
            "emp_id": emp_id, "emp_name": event["emp_name"] or "", "actions": 0,
            "searches": 0, "documents_opened": 0, "prints": 0, "saves": 0,
            "errors": 0, "search_duration_total": 0, "search_duration_count": 0,
            "last_active": event["created_at"],
        })
        if event["emp_name"]:
            user["emp_name"] = event["emp_name"]
        user["actions"] += 1
        user["searches"] += 1 if event_type == "SEARCH" else 0
        user["documents_opened"] += 1 if event_type == "OPEN_DOCUMENT" else 0
        user["prints"] += 1 if event_type == "PRINT_DOCUMENT" else 0
        user["saves"] += 1 if event_type == "SAVE_DOCUMENT" else 0
        user["errors"] += 1 if is_error else 0
        if event_type == "SEARCH" and event["duration_ms"] > 0:
            user["search_duration_total"] += event["duration_ms"]
            user["search_duration_count"] += 1
        if event["created_at"] > user["last_active"]:
            user["last_active"] = event["created_at"]

    users = []
    for user in user_map.values():
        count = user.pop("search_duration_count")
        total = user.pop("search_duration_total")
        user["avg_search_ms"] = round(total / count) if count else 0
        users.append(user)
    users.sort(key=lambda item: (-item["prints"], -item["documents_opened"], -item["actions"], item["emp_id"]))

    operations_error = None
    try:
        operation_rows = load_dashboard_operations_rows()
    except Exception as exc:
        operations_error = str(exc)[:160]
        operation_rows = []
        print(f"Dashboard operations unavailable: {operations_error}")

    operation_daily_map = {}
    operation_bookings = set()
    operation_waves = set()
    operation_branches = set()
    operation_totals = {key: 0 for key in ("m", "red", "blue", "green", "black", "total")}
    for row in operation_rows:
        if not _dashboard_reference_matches(row, query):
            continue
        pick_date = _parse_report_date(row.get("date"))
        if not pick_date or pick_date < range_from or pick_date > range_to:
            continue
        key = pick_date.isoformat()
        if key not in daily_map:
            continue
        item = operation_daily_map.setdefault(key, {
            "date": key, "m": 0, "red": 0, "blue": 0, "green": 0,
            "black": 0, "total": 0, "bookings": set(), "waves": set(), "branches": set()
        })
        for field in operation_totals:
            value = max(0, int(row.get(field) or 0))
            item[field] += value
            operation_totals[field] += value
        if row.get("booking"):
            item["bookings"].add(row["booking"])
            operation_bookings.add(row["booking"])
        if row.get("wave"):
            item["waves"].add(row["wave"])
            operation_waves.add(row["wave"])
        if row.get("branch"):
            item["branches"].add(row["branch"])
            operation_branches.add(row["branch"])

    operation_daily = []
    for key in date_keys:
        item = operation_daily_map.get(key, {
            "date": key, "m": 0, "red": 0, "blue": 0, "green": 0,
            "black": 0, "total": 0, "bookings": set(), "waves": set(), "branches": set()
        })
        item["booking_count"] = len(item.pop("bookings"))
        item["wave_count"] = len(item.pop("waves"))
        item["branch_count"] = len(item.pop("branches"))
        operation_daily.append(item)
    peak_day = max(operation_daily, key=lambda item: item["total"], default=None)
    tote_total = sum(operation_totals[key] for key in ("red", "blue", "green", "black"))
    operation_summary = {
        **operation_totals,
        "tote_total": tote_total,
        "booking_count": len(operation_bookings),
        "wave_count": len(operation_waves),
        "branch_count": len(operation_branches),
        "avg_boxes_per_booking": round(operation_totals["total"] / len(operation_bookings), 1) if operation_bookings else 0,
        "m_share_pct": round(operation_totals["m"] / operation_totals["total"] * 100, 1) if operation_totals["total"] else 0,
        "tote_share_pct": round(tote_total / operation_totals["total"] * 100, 1) if operation_totals["total"] else 0,
        "peak_date": peak_day["date"] if peak_day and peak_day["total"] else None,
        "peak_total": peak_day["total"] if peak_day else 0,
    }
    correction_metrics = _dashboard_correction_metrics(range_from, range_to, query)

    daily = []
    for key in date_keys:
        item = daily_map[key]
        item["active_users"] = len(item.pop("users"))
        daily.append(item)
    events.sort(key=lambda item: item["created_at"], reverse=True)
    searches = type_counts.get("SEARCH", 0)
    avg_search_ms = round(sum(search_durations) / len(search_durations)) if search_durations else 0
    success_rate = round((successful / len(events)) * 100, 1) if events else 0
    payload = {
        "success": True,
        "generated_at": now_utc.isoformat(),
        "period_days": period_days,
        "summary": {
            "active_users": len([user for user in users if user["emp_id"] != "ไม่ระบุ"]),
            "actions": len(events),
            "searches": searches,
            "documents_opened": type_counts.get("OPEN_DOCUMENT", 0),
            "prints": type_counts.get("PRINT_DOCUMENT", 0),
            "saves": type_counts.get("SAVE_DOCUMENT", 0),
            "errors": len(events) - successful,
            "success_rate": success_rate,
            "avg_search_ms": avg_search_ms,
        },
        "event_counts": type_counts,
        "daily": daily,
        "operations": {"summary": operation_summary, "daily": operation_daily},
        "corrections": correction_metrics,
        "filters": {
            "q": query,
            "employee": employee_filter,
            "date_from": range_from.isoformat(),
            "date_to": range_to.isoformat(),
            "custom_date_range": bool(date_from or date_to),
            "employee_applies_to": "usage_only",
            "reference_search_applies_to": "usage_and_delivery",
        },
        "employee_options": employee_options,
        "users": users[:50],
        "recent_events": events[:30],
        "system": {
            "api_version": APP_VERSION,
            "environment": APP_ENV,
            "data_source": "google_sheets",
            "scan_feature_enabled": SCAN_FEATURE_ENABLED,
            "uptime_seconds": round(time.time() - PROCESS_STARTED_AT),
            "dashboard_query_ms": round((time.perf_counter() - started) * 1000),
            "operations_error": operations_error,
        },
    }
    response.headers["Cache-Control"] = "private, max-age=30"
    return payload

def sync_document_summary_reports(summaries: list):
    """Write visible totals and delete explicitly hidden rows from UAT report.

    Automatic zero snapshots are dropped here so a branch that has not been
    counted yet never creates a zero row. An intentional zero correction carries
    allow_zero_update and is allowed through, but only to clear an existing row.
    """
    normalized = [normalize_report_summary(summary) for summary in summaries or []]
    report_rows = [summary for summary in normalized
                   if summary.get("is_hidden")
                   or summary.get("total", 0) > 0
                   or summary.get("allow_zero_update")]
    visible = [summary for summary in report_rows if not summary.get("is_hidden")]
    if not report_rows:
        return
    # Member Data ไม่มีคอลัมน์ Booking จึงเก็บได้แค่ 1 แถวต่อ Wave+Branch
    # ส่วนรายงานรองรับแยก Booking และรับยอดที่แบ่งได้
    member_summaries = [summary for summary in visible if not summary.get("booking_split")]
    failures = []
    try:
        if member_summaries:
            write_member_history_summaries(member_summaries)
    except Exception as exc:
        failures.append(f"Member Data: {exc}")
    try:
        sync_uat_delivery_report_summaries(report_rows)
    except Exception as exc:
        failures.append(f"UAT Delivery report: {exc}")
    if failures:
        raise RuntimeError(" | ".join(failures))


def sync_document_summary_reports_background(base_summaries: list, affected_split_sources: list,
                                             booking_actual_pairs: Optional[list] = None):
    """Finish the two Google Sheet upserts after the save response is sent.

    The document override event and in-memory overlay are the authoritative
    parts of a manual save and are written before the response.  Delivery
    report also performs a full read, metadata check, sort, and re-number;
    doing all of that inside the request made the free Render instance exceed
    the browser timeout and show a false ``Failed to fetch``.  A single worker
    queue keeps writes ordered while allowing the operator to continue.
    """
    with document_summary_sync_lock:
        if booking_actual_pairs:
            try:
                sync_booking_actual_pairs(booking_actual_pairs)
            except Exception as exc:
                print(f"🚨 Background actual Booking report sync pending: {exc}")
        report_summaries = copy.deepcopy(base_summaries or [])
        for source_booking, split_wave, split_branch in dict.fromkeys(affected_split_sources or []):
            if not source_booking:
                continue
            try:
                source_view = get_booking_data_internal(source_booking, force_refresh=True)
                source_items = [
                    item for item in source_view.get("lpn_list", [])
                    if str(item.get("branch") or "").strip().upper() == split_branch
                    and re.sub(r"\D", "", str(item.get("wave_no") or ""))
                    and str(int(re.sub(r"\D", "", str(item.get("wave_no") or "")))) == split_wave
                ]
                if not source_items:
                    continue
                source_summary = summarize_branch_for_member_data(
                    {"wave_no": split_wave, "booking_no": source_booking, "lpn_list": source_items},
                    split_branch,
                )
                source_summary.update({
                    "booking": source_booking, "booking_split": True,
                    "is_closed": any(item.get("branch_closed_at") for item in source_items),
                    "allow_zero_update": True,
                })
                source_summary["is_hidden"] = sum(
                    _history_int(source_summary.get(field)) for field in REPORT_BOX_FIELDS
                ) <= 0
                report_summaries.append(source_summary)
            except Exception as exc:
                # The target edit is already durable.  Reconciliation will
                # retry the source side; do not turn a successful save into a
                # browser error because one source refresh was slow.
                print(f"⚠️ Split source report refresh pending | {source_booking}/{split_wave}/{split_branch}: {exc}")
        try:
            sync_document_summary_reports(report_summaries)
        except Exception as exc:
            print(f"🚨 Background document report sync pending: {exc}")

@app.post("/api/document-summary")
def save_document_summary(data: DocumentSummaryBatchData, background_tasks: BackgroundTasks):
    if not data.summaries or len(data.summaries) > 100:
        raise HTTPException(status_code=400, detail="summary count must be 1-100")
    normalized = []
    emp_id = str(data.emp_id or "").strip()
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()

    for item in data.summaries:
        try:
            wave = str(int(str(item.wave).strip()))
        except ValueError:
            raise HTTPException(status_code=400, detail=f"invalid wave: {item.wave}")
        branch = str(item.branch or "").strip().upper()
        if not branch:
            raise HTTPException(status_code=400, detail="branch is required")
        values = {key: max(0, int(getattr(item, key) or 0)) for key in
                  ("label_count", "m", "red", "blue", "green", "black", "total", "pallet")}
        calculated_total = values["m"] + values["red"] + values["blue"] + values["green"] + values["black"]
        values["total"] = calculated_total
        is_hidden = bool(getattr(item, "is_hidden", False))

        normalized.append({
            "wave": wave,
            "booking": str(item.booking or "").strip().upper(),
            "branch": branch,
            "branch_name": str(item.branch_name or branch).strip(),
            "bu": member_data_bu(item.bu),
            "is_hidden": is_hidden,
            "is_closed": bool(getattr(item, "is_closed", False)),
            "booking_split": bool(getattr(item, "booking_split", False)),
            "edited_fields": (
                None if getattr(item, "edited_fields", None) is None
                else [field for field in item.edited_fields if field in ACTUAL_FIELDS]
            ),
            **values
        })

    affected_split_sources = []
    booking_actual_pairs = []
    legacy_split_items = []
    count_warnings = []
    if data.persist_overrides:
        # The frontend sends dirty branches only. Persist zero so old totals cannot return later.
        persistent_items = normalized
        for item in persistent_items:
            item["allow_zero_update"] = True
        if data.booking_actuals:
            actual_items = [item for item in persistent_items if not item.get("booking_split")]
            legacy_split_items = [item for item in persistent_items if item.get("booking_split")]
            booking_actual_pairs = persist_booking_branch_actuals(
                actual_items, emp_id, data.reason or "MANUAL_TOTAL_SAVE", allow_overage=True
            )
            count_warnings.extend([
                {
                    "wave": item["wave"],
                    "booking": item["booking"],
                    "branch": item["branch"],
                    "fields": copy.deepcopy(item.get("_actual_warnings") or {}),
                }
                for item in actual_items if item.get("_actual_warnings")
            ])
        # If this is the target side of a split, update the allocation record
        # itself. Otherwise refresh/print would rebuild the old split amount.
        # Normal edits/hide actions do not need to read the split-event Sheet.
        # Avoiding that forced Google read removes the main source of the old
        # 20–45 second save delay.  Only a real split target can affect the
        # allocation ledger.
        split_items = legacy_split_items if data.booking_actuals else persistent_items
        if any(item.get("booking_split") for item in split_items):
            affected_split_sources = persist_target_booking_split_edits(
                split_items, emp_id, data.reason or "MANUAL_TOTAL_SAVE"
            )
        count_warnings.extend([
            {
                "wave": item["wave"],
                "booking": item["booking"],
                "branch": item["branch"],
                "fields": copy.deepcopy(item.get("_actual_warnings") or {}),
            }
            for item in split_items if item.get("_actual_warnings")
        ])
        # Apply the edit to the live web overlay first. A temporary Google auth
        # outage must never make the UI snap back to the calculated old total.
        with document_overrides_lock:
            for item in persistent_items:
                scope_key = _document_override_scope_key(item["wave"], item.get("booking"))
                wave_ov = document_overrides_overlay.setdefault(scope_key, {})
                wave_ov[item["branch"]] = {
                    **{field: item[field] for field in ("m", "red", "blue", "green", "black", "total", "pallet")},
                    "is_hidden": bool(item.get("is_hidden")),
                    "emp_id": emp_id,
                    "updated_at": now_iso,
                    "branch_name": item.get("branch_name") or item["branch"],
                    "bu": item.get("bu") or "Unknown",
                    "booking": item.get("booking") or "",
                    "label_count": item.get("label_count") or 0,
                }
        override_sheet_error = None
        try:
            record_document_overrides(copy.deepcopy(persistent_items), emp_id, data.reason or "")
        except Exception as exc:
            override_sheet_error = str(exc)
            print(f"🚨 Override Sheet pending; web overlay retained: {exc}")
    # รายงานใช้ยอดล่าสุดที่หน้าเอกสารแสดงเสมอ ไม่รอให้สาขาปิดจบก่อน
    # The expensive Google Sheet read/sort is queued below, after the overlay
    # has been accepted, so a slow free-tier request cannot fail the save.
    report_summaries = list(legacy_split_items if data.booking_actuals else normalized)
    if data.persist_overrides:
        if _sync_report_inline_enabled():
            try:
                sync_document_summary_reports_background(
                    copy.deepcopy(report_summaries),
                    list(affected_split_sources),
                    list(booking_actual_pairs),
                )
                report_sync = "synced"
            except Exception as exc:
                print(f"🚨 Inline document summary report sync pending: {exc}")
                report_sync = "sync_pending"
        else:
            background_tasks.add_task(
                sync_document_summary_reports_background,
                copy.deepcopy(report_summaries),
                list(affected_split_sources),
                list(booking_actual_pairs),
            )
            report_sync = "queued"
        sheet_warning = override_sheet_error
    elif data.sync_report:
        if _sync_report_inline_enabled():
            try:
                sync_uat_delivery_report_summaries(report_summaries)
                report_sync = "synced"
            except Exception as exc:
                print(f"🚨 Inline report snapshot sync pending: {exc}")
                report_sync = "sync_pending"
        else:
            queue_delivery_report_snapshots(report_summaries, delay_seconds=0.0)
            report_sync = "queued"
    else:
        # By default, opening or printing remains read-only. The frontend opts
        # in only after a verified shipping-document open; that path queues
        # Delivery report alone and never writes Member Data. Shortage/print
        # snapshots do not set sync_report.
        report_sync = "read_only_snapshot_skipped" if report_summaries else "waiting_for_branch_close"
    return {
        "status": "success",
        "updated": len(report_summaries),
        "report_sync": report_sync,
        "persist_overrides": bool(data.persist_overrides),
        "booking_actuals": bool(data.booking_actuals and booking_actual_pairs),
        "warnings": count_warnings,
        "sheet_warning": sheet_warning if data.persist_overrides else None,
    }

@app.post("/api/reset-document-overrides")
def reset_document_overrides(data: ResetDocumentOverridesData, background_tasks: BackgroundTasks):
    waves_to_clear = []
    if data.wave:
        for w in str(data.wave).split(","):
            digits = re.sub(r"\D", "", w.strip())
            if digits:
                waves_to_clear.append(str(int(digits)))
    if data.booking:
        clean_b = str(data.booking).strip().upper()
        mapping = get_sheet_meta_for_booking(clean_b)
        if mapping and mapping.get("waves"):
            waves_to_clear.extend(mapping["waves"])

    waves_to_clear = list(dict.fromkeys(waves_to_clear))
    if waves_to_clear:
        actual_pairs = []
        if data.booking:
            booking_key = re.sub(r"\s+", "", str(data.booking).strip().upper())
            actuals = get_booking_branch_actuals(force_refresh=True)
            actual_reset_summaries = []
            for (wave, branch, actual_booking), record in actuals.items():
                if wave not in waves_to_clear or actual_booking != booking_key:
                    continue
                source_key = _booking_actual_key(wave, branch, record.get("Source_Booking"))[2]
                values = {}
                for field in ACTUAL_FIELDS:
                    if actual_booking == source_key:
                        allocated_elsewhere = sum(
                            _history_int(other.get(ACTUAL_VALUE_COLUMNS[field]))
                            for other_key, other in actuals.items()
                            if other_key[0] == wave and other_key[1] == branch and other_key[2] != booking_key
                        )
                        values[field] = max(0, _history_int(record.get(ACTUAL_BASELINE_COLUMNS[field])) - allocated_elsewhere)
                    else:
                        values[field] = 0
                actual_reset_summaries.append({
                    "wave": wave, "booking": str(record.get("Booking_No") or data.booking).strip().upper(),
                    "branch": branch, "branch_name": str(record.get("Branch_Name") or branch),
                    "bu": member_data_bu(record.get("BU")), "label_count": _history_int(record.get("Label_Count")),
                    **values, "total": sum(values[field] for field in REPORT_BOX_FIELDS),
                    "is_hidden": actual_booking != source_key,
                })
            if actual_reset_summaries:
                actual_pairs = persist_booking_branch_actuals(
                    actual_reset_summaries, data.emp_id or "", "RESET_TO_SCANNER_TOTALS"
                )

        def tombstone_sheet_overrides(waves, emp):
            now_iso = _uat_now_iso()
            rows = [{
                    "Event_ID": str(uuid.uuid4()),
                    "Action": "RESET_ALL",
                    "Wave_Number": str(w),
                    "Booking_No": "",
                    "Branch_Code": "RESET_ALL",
                    "M_Count": 0,
                    "Red_Count": 0,
                    "Blue_Count": 0,
                    "Green_Count": 0,
                    "Black_Count": 0,
                    "Total_Count": 0,
                    "Pallet_Count": 0,
                    "Is_Hidden": 0,
                    "Reason": "RESET_OVERRIDE",
                    "Emp_ID": str(emp or "").strip(),
                    "Created_At": now_iso,
                } for w in waves]
            append_uat_event_rows("Document Overrides", rows)
            print(f"✅ Tombstoned document overrides for waves {waves} in UAT Sheet")
        # เช่นเดียวกับการแก้ยอด: reset ต้อง durable ก่อนจึงแจ้งว่าสำเร็จ
        tombstone_sheet_overrides(waves_to_clear, data.emp_id)
        with document_overrides_lock:
            for w in waves_to_clear:
                for cache_key in [key for key in document_overrides_overlay if key[0] == w]:
                    document_overrides_overlay.pop(cache_key, None)
        queue_wave_totals_reconciliation(waves_to_clear, delay_seconds=0.5)
        if actual_pairs:
            if _sync_report_inline_enabled():
                try:
                    sync_booking_actual_pairs(actual_pairs)
                except Exception as exc:
                    print(f"🚨 Inline reset report sync pending: {exc}")
            else:
                background_tasks.add_task(sync_booking_actual_pairs, actual_pairs)

    return {"status": "success", "cleared_waves": waves_to_clear}

@app.get("/api/document-overrides")
def get_document_overrides_endpoint(wave_no: str, booking: str = ""):
    clean_w = re.sub(r"\D", "", str(wave_no or ""))
    if not clean_w:
        return {"overrides": {}}
    return {"wave_no": clean_w, "booking": str(booking or "").strip().upper(),
            "overrides": get_document_overrides_for_wave(clean_w, booking)}

@app.get("/api/transport-meta")
def get_transport_meta(booking: str):
    """ข้อมูลรถและขนส่งจาก Booking & Wave source (ไม่อ่าน Delivery report เดิม)."""
    clean_booking = str(booking or "").strip().upper()
    if not clean_booking:
        return {"booking": "", "carrier": "", "driver": "", "plate": ""}
    meta = get_sheet_meta_for_booking(clean_booking)
    return {
        "booking": clean_booking,
        "carrier": str(meta.get("carrier") or ""),
        "driver": str(meta.get("sender") or ""),
        "plate": str(meta.get("plate") or ""),
    }

def transaction_already_processed(transaction_id: str) -> bool:
    tx_id = str(transaction_id or "").strip()
    if not tx_id:
        return False
    now = time.time()
    with processed_transaction_lock:
        expired = [key for key, saved_at in processed_transaction_ids.items() if now - saved_at > TRANSACTION_TTL_SECONDS]
        for key in expired:
            processed_transaction_ids.pop(key, None)
        return tx_id in processed_transaction_ids

def mark_transaction_processed(transaction_id: str):
    tx_id = str(transaction_id or "").strip()
    if tx_id:
        with processed_transaction_lock:
            processed_transaction_ids[tx_id] = time.time()

@app.post("/api/device-state")
def update_device_state(data: DeviceStateData):
    device_id = str(data.device_id or "").strip()
    if not device_id:
        raise HTTPException(status_code=400, detail="device_id is required")
    waves = sorted({str(int(str(wave).strip())) for wave in data.waves if str(wave).strip().isdigit()})
    with device_pending_states_lock:
        device_pending_states[device_id] = {
            "device_id": device_id,
            "waves": waves,
            "branch_code": str(data.branch_code or "").strip().upper(),
            "pending_count": max(0, int(data.pending_count or 0)),
            "pending_lpns": [str(lpn).strip().upper() for lpn in data.pending_lpns[:10] if str(lpn).strip()],
            "emp_id": str(data.emp_id or "").strip(),
            "updated_at": time.time(),
        }
    return {"status": "success"}

@app.get("/api/device-states")
def get_device_states(waves: str = "", branch_code: str = "", exclude_device_id: str = ""):
    requested = {str(int(part.strip())) for part in waves.split(",") if part.strip().isdigit()}
    requested_branch = str(branch_code or "").strip().upper()
    now = time.time()
    active = []
    with device_pending_states_lock:
        expired = [key for key, state in device_pending_states.items() if now - state.get("updated_at", 0) > DEVICE_STATE_TTL_SECONDS]
        for key in expired:
            device_pending_states.pop(key, None)
        for state in device_pending_states.values():
            if state["device_id"] == exclude_device_id or state["pending_count"] <= 0:
                continue
            if requested_branch and state["branch_code"] != requested_branch:
                continue
            if requested and not requested.intersection(state["waves"]):
                continue
            active.append(dict(state))
    return {"status": "success", "devices": active}

@app.post("/api/clear-device-states")
def clear_device_states(data: DeviceStateData):
    branch = str(data.branch_code or "").strip().upper()
    waves = {str(int(str(wave).strip())) for wave in data.waves if str(wave).strip().isdigit()}
    with device_pending_states_lock:
        to_del = []
        for key, state in device_pending_states.items():
            if branch and state.get("branch_code") == branch:
                to_del.append(key)
            elif waves and waves.intersection(state.get("waves") or []):
                to_del.append(key)
        for key in to_del:
            device_pending_states.pop(key, None)
    return {"status": "cleared", "count": len(to_del)}

# 🚀 [API 1] โหลดข้อมูล Wave
# 🚀 [API 1] โหลดข้อมูล Wave
def expected_branches_for_wave(wave_no: str) -> set:
    """Expected Wave branches from the dated Wave_Monitoring snapshot."""
    digits = re.sub(r"\D", "", str(wave_no or ""))
    if not digits:
        return set()
    wave = str(int(digits))
    _, _, expected_map = load_wave_monitoring_pick_dates(force=False)
    return {
        str(branch or "").strip().upper()
        for (booking, expected_wave), branches in expected_map.items()
        if expected_wave == wave
        for branch in branches
        if str(branch or "").strip()
    }


def expected_branch_name_map_for_wave(wave_no: str) -> dict:
    """Return branch display names from the same Wave_Monitoring snapshot."""
    digits = re.sub(r"\D", "", str(wave_no or ""))
    if not digits:
        return {}
    wave = str(int(digits))
    with wave_monitoring_pick_date_lock:
        names = wave_monitoring_pick_date_cache.get("branch_names") or {}
        return {
            str(branch).strip().upper(): str(name).strip()
            for (expected_wave, branch), name in names.items()
            if str(expected_wave) == wave and str(name or "").strip()
        }


def missing_branch_details(wave_no: str, missing: list) -> list:
    names = expected_branch_name_map_for_wave(wave_no)
    return [{"code": str(branch).strip().upper(), "name": names.get(str(branch).strip().upper(), "")}
            for branch in missing]


def format_missing_branch_labels(wave_no: str, missing: list) -> str:
    return ", ".join(
        f"{item['code']} — {item['name']}" if item.get("name") else item["code"]
        for item in missing_branch_details(wave_no, missing)
    )


def missing_wave_branches(wave_no: str, wave_data: dict, expected: set = None) -> list:
    expected = expected if expected is not None else expected_branches_for_wave(wave_no)
    actual = {
        str(item.get("branch") or "").strip().upper()
        for item in wave_data.get("lpn_list") or []
        if str(item.get("branch") or "").strip()
    }
    return sorted(expected - actual)


def load_complete_wave(wave_no: str, force_refresh: bool = False) -> dict:
    """Load a Wave and report monitored branches still missing after refresh attempts."""
    if not force_refresh:
        refresh_member_wave_if_due(wave_no)
    expected = expected_branches_for_wave(wave_no)
    last_error = None
    missing = sorted(expected)
    result = None
    for attempt in range(3):
        if force_refresh or attempt > 0:
            refresh_member_wave_now(wave_no)
        try:
            raw_data = get_wave_data_internal(wave_no, force_refresh=False)
        except HTTPException as exc:
            last_error = exc
            if exc.status_code not in (404, 503):
                raise
            if not expected and exc.status_code == 404:
                if attempt < 2:
                    time.sleep(1.0)
                    continue
                raise
        else:
            result = merge_member_history(apply_local_overlay(wave_no, raw_data), wave_no)
            missing = missing_wave_branches(wave_no, result, expected)
            if not missing:
                result["branch_completeness_warnings"] = []
                return result
            last_error = HTTPException(status_code=409, detail="Wave ยังโหลดสาขาได้ไม่ครบ")
        if attempt < 2:
            time.sleep(1.0)

    if result is not None and expected and missing:
        digits = re.sub(r"\D", "", str(wave_no or ""))
        result["branch_completeness_warnings"] = [{
            "wave": str(int(digits)) if digits else str(wave_no or ""),
            "missing": missing,
            "missing_branches": missing_branch_details(wave_no, missing),
            "expected": len(expected),
            "actual": len(expected) - len(missing),
        }]
        print(f"⚠️ UAT Wave [{wave_no}] returned with {len(missing)} monitored branches missing")
        return result
    if expected and missing:
        details = format_missing_branch_labels(wave_no, missing[:12])
        raise HTTPException(
            status_code=409,
            detail=f"ข้อมูล Wave {wave_no} ยังมาไม่ครบ ขาด {len(missing)} สาขา ({details}) ระบบยังไม่เปิดข้อมูลบางส่วน",
        )
    if last_error:
        raise last_error
    raise HTTPException(status_code=503, detail=f"โหลดข้อมูล Wave {wave_no} ไม่สำเร็จ กรุณาลองใหม่")


@app.get("/api/check-wave")
def check_wave(wave_no: str, force: bool = False):
    try:
        request_uat_report_reconcile()
        if force:
            with member_history_wave_row_index_lock:
                member_history_wave_row_index["expires_at"] = 0.0
        result = load_complete_wave(wave_no, force_refresh=force)
        result["booking_split_warnings"] = []
        wave_booking = str(result.get("booking_no") or "").strip().upper()
        if wave_booking:
            try:
                wave_meta = get_booking_waves_mapping(
                    wave_booking,
                    force_refresh=(force or not _booking_has_assigned_vehicle({"plate": result.get("license_plate")})),
                )
                family = wave_meta.get("booking_split_family")
                if family:
                    result["booking_split_warnings"] = booking_split_reconciliation_warnings({
                        "booking_no": wave_booking,
                        "booking_split_family": family,
                    })
            except Exception as exc:
                print(f"⚠️ Wave split print warning unavailable for {wave_booking}: {str(exc)[:160]}")
        # 1 Wave อยู่ได้หลาย Booking: ส่งตัวเลือกกลับไปให้หน้าเว็บถาม ไม่เดาให้
        result["booking_options"] = [
            str(item.get("booking") or "").strip().upper()
            for item in get_sheet_metas_for_wave(wave_no, force=force)
            if str(item.get("booking") or "").strip()
        ]
        return result
    except HTTPException:
        raise
    except Exception as e:
        print(f"🚨 CHECK WAVE ERROR: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


# 🚀 [API 1.5] โหลดข้อมูล Booking
def ensure_booking_source_complete(booking_no: str, booking_data: dict):
    """Return monitored branches missing from the Booking's visible data view."""
    booking = re.sub(r"\s+", "", str(booking_no or "").upper())
    _, _, expected_map = load_wave_monitoring_pick_dates(force=False)
    actual_records = get_booking_branch_actuals()
    assignments = get_booking_branch_assignments()
    visible_by_wave = {}
    for item in booking_data.get("lpn_list") or []:
        digits = re.sub(r"\D", "", str(item.get("wave_no") or ""))
        branch = str(item.get("branch") or "").strip().upper()
        if digits and branch:
            visible_by_wave.setdefault(str(int(digits)), set()).add(branch)

    missing = []
    mapped_waves = get_booking_waves_mapping(booking_no).get("waves") or []
    for raw_wave in dict.fromkeys(list(mapped_waves) + list(booking_data.get("waves") or [])):
        digits = re.sub(r"\D", "", str(raw_wave or ""))
        if not digits:
            continue
        wave = str(int(digits))
        expected = set(expected_map.get((booking, wave)) or set())
        if not expected:
            continue
        actual = set(visible_by_wave.get(wave) or set())
        actual.update(get_document_overrides_for_wave(wave, booking).keys())
        for branch in list(expected):
            assignment = assignments.get((wave, str(branch).strip().upper())) or {}
            assigned_booking = re.sub(r"\s+", "", str(assignment.get("Assigned_Booking") or "").upper())
            target_has_actual = (wave, str(branch).strip().upper(), booking) in actual_records
            if assigned_booking and assigned_booking != booking and not target_has_actual:
                expected.discard(branch)
        actual_count = len(expected & actual)
        absent = sorted(expected - actual)
        if absent:
            missing.append({"wave": wave, "missing": absent, "expected": len(expected), "actual": actual_count})
            missing[-1]["missing_branches"] = missing_branch_details(wave, absent)
    if missing:
        details = "; ".join(
            f"Wave {item['wave']} ขาด {len(item['missing'])} สาขา ({format_missing_branch_labels(item['wave'], item['missing'][:5])})"
            for item in missing
        )
        print(f"⚠️ UAT Booking [{booking}] incomplete: {details}")
    return missing


def load_complete_booking(booking_no: str, force_refresh: bool = False) -> dict:
    """Retry missing Waves once, then return available data with completeness warnings."""
    if not force_refresh:
        mapping = get_booking_waves_mapping(booking_no)
        for raw_wave in mapping.get("waves") or []:
            # The first open after the throttle window sees newly appended rows
            # now, rather than showing a stale snapshot until the next request.
            refresh_member_wave_if_due(raw_wave)
    booking_data = get_booking_data_internal(booking_no, force_refresh=force_refresh)
    missing = ensure_booking_source_complete(booking_no, booking_data)
    if missing:
        for wave in dict.fromkeys(item["wave"] for item in missing):
            refresh_member_wave_now(wave)
        booking_data = get_booking_data_internal(booking_no, force_refresh=False)
        missing = ensure_booking_source_complete(booking_no, booking_data)
    if missing:
        details = "; ".join(
            f"Wave {item['wave']} ขาด {format_missing_branch_labels(item['wave'], item['missing'][:8])}"
            for item in missing
        )
        print(f"⚠️ UAT Booking [{booking_no}] returned with incomplete monitored branches: {details}")
    booking_data["branch_completeness_warnings"] = missing
    return booking_data


@app.get("/api/check-booking")
def check_booking(booking_no: str, force: bool = False):
    try:
        request_uat_report_reconcile()
        if force:
            with member_history_wave_row_index_lock:
                member_history_wave_row_index["expires_at"] = 0.0
        last_error = None
        for attempt in range(3):
            try:
                # A normal retry refreshes only metadata and the missing Waves.
                # Do not force-reload the full Member Data sheet to fix one gap.
                if attempt and last_error and last_error.status_code == 404:
                    get_booking_waves_mapping(booking_no, force_refresh=True)
                booking_data = load_complete_booking(
                    booking_no,
                    force_refresh=(force and attempt == 0),
                )
                if (not booking_data.get("booking_split_family")
                        and not _booking_has_assigned_vehicle({"plate": booking_data.get("license_plate")})):
                    refreshed_mapping = get_booking_waves_mapping(booking_no, force_refresh=True)
                    if refreshed_mapping.get("booking_split_family"):
                        booking_data["booking_split_family"] = refreshed_mapping["booking_split_family"]
                parent_view = booking_data if (
                    (booking_data.get("booking_split_family") or {}).get("role") == "parent"
                    and normalize_booking_key(booking_data.get("booking_no")) == normalize_booking_key(
                        (booking_data.get("booking_split_family") or {}).get("parent_booking")
                    )
                ) else None
                booking_data["booking_split_warnings"] = booking_split_reconciliation_warnings(
                    booking_data, parent_data=parent_view
                )
                return booking_data
            except HTTPException as exc:
                last_error = exc
                incomplete = exc.status_code == 503 and "ยังมาไม่ครบ" in str(exc.detail)
                if exc.status_code not in (404, 409) and not incomplete:
                    raise
                if attempt < 2:
                    time.sleep(1.5)
        if last_error:
            raise HTTPException(status_code=409, detail=str(last_error.detail))
        raise HTTPException(status_code=503, detail=f"โหลดข้อมูล Booking {booking_no} ไม่สำเร็จ")
    except HTTPException:
        raise
    except Exception as e:
        print(f"🚨 CHECK BOOKING ERROR: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/booking-branch-preview")
def preview_booking_branch(wave_no: str, branch_code: str, target_booking: str = ""):
    wave_clean = str(int(str(wave_no).strip()))
    branch = str(branch_code or "").strip().upper()
    data = apply_local_overlay(wave_clean, get_wave_for_branch_move(wave_clean))
    items = [item for item in data.get("lpn_list", []) if str(item.get("branch") or "").strip().upper() == branch]
    if not items:
        raise HTTPException(status_code=404, detail=f"ไม่พบสาขา {branch} ใน Wave {wave_clean}")
    assignments = get_booking_branch_assignments()
    assignment = assignments.get((wave_clean, branch))
    current_booking = str((assignment or {}).get("Assigned_Booking") or data.get("booking_no") or "").strip().upper()
    if target_booking:
        family = get_booking_waves_mapping(target_booking).get("booking_split_family") or {}
        if family.get("role") == "child":
            family_waves = {str(int(w)) for w in family.get("waves") or [] if str(w).isdigit()}
            if wave_clean in family_waves and not (assignment or {}).get("Assigned_Booking"):
                current_booking = str(family.get("parent_booking") or current_booking).strip().upper()
    scanned = [item for item in items if item.get("status") == "Scanned"]
    summary = summarize_branch_for_member_data(data, branch)
    return {
        "status": "success", "wave_no": wave_clean, "branch_code": branch,
        "branch_name": items[0].get("branch_name") or "Unknown",
        "bu": summary.get("bu"), "label_count": summary.get("label_count", len(items)),
        "current_booking": current_booking, "lpn_total": len(items),
        "lpn_scanned": len(scanned), "box_qty": sum(int(item.get("qty") or 0) for item in scanned),
        "pallet_count": len({int(item.get("pallet_no") or 0) for item in scanned if int(item.get("pallet_no") or 0) > 0}),
        "totals": {field: int(summary.get(field) or 0) for field in ("m", "red", "blue", "green", "black", "pallet")},
        "closed_at": next((item.get("branch_closed_at") for item in items if item.get("branch_closed_at")), "")
    }


def get_wave_for_branch_move(wave_no: str) -> dict:
    """Load a move/split Wave without forcing a full Member Data refresh.

    Member Data is filled progressively. A Wave can therefore be absent on the
    first query and appear seconds later, while the short negative cache still
    remembers the old miss. Move/split is an explicit user action, so it should
    bypass that one stale negative result without refreshing the entire sheet.
    The normal Wave builder revalidates this Wave alone in the background; when
    it is absent, the recovery path below queries only this Wave from Sheets.
    """
    wave_clean = str(int(str(wave_no).strip()))
    try:
        return get_wave_data_internal(wave_clean, force_refresh=False)
    except HTTPException as exc:
        if exc.status_code not in (404, 503):
            raise
    # Re-read this one Wave while Google keeps failing. A read that genuinely
    # answers "no rows" stops the loop immediately, so a mistyped Wave number
    # still fails fast instead of costing three queries.
    for attempt in range(MEMBER_HISTORY_DIRECT_READ_ATTEMPTS):
        with member_history_lock:
            member_history_wave_miss.pop(wave_clean, None)
            member_history_wave_read_error.pop(wave_clean, None)
        if fetch_member_history_rows_for_wave(wave_clean):
            return get_wave_data_internal(wave_clean, force_refresh=False)
        read_error = member_history_read_error_for_wave(wave_clean)
        if not read_error:
            # The query answered, and answered "no such Wave": repeating it would
            # only spend another 5 s to hear the same thing.
            break
        if attempt + 1 < MEMBER_HISTORY_DIRECT_READ_ATTEMPTS:
            print(f"⚠️ Retrying Member Data read for Wave {wave_clean} "
                  f"(attempt {attempt + 1}): {read_error}")
            time.sleep(MEMBER_HISTORY_DIRECT_READ_RETRY_DELAY)
    if member_history_read_error_for_wave(wave_clean):
        # Reading is what failed, so say so instead of spending a further read to
        # be told the same thing by build_uat_wave_data().
        raise member_history_unavailable_error(wave_clean)
    return get_wave_data_internal(wave_clean, force_refresh=False)


@app.get("/api/wave-branch-options")
def get_wave_branch_options(wave_no: str, target_booking: str = ""):
    wave_clean = str(int(str(wave_no).strip()))
    data = apply_local_overlay(wave_clean, get_wave_for_branch_move(wave_clean))
    assignments = get_booking_branch_assignments()
    target_clean = re.sub(r"\s+", "", str(target_booking or "").strip().upper())
    target_mapping = get_booking_waves_mapping(target_clean) if target_clean else {}
    target_family = target_mapping.get("booking_split_family") or {}
    family_waves = {str(int(w)) for w in target_family.get("waves") or [] if str(w).isdigit()}
    split_records = get_booking_branch_splits() if target_family.get("role") == "child" else {}
    actual_records = get_booking_branch_actuals(force_refresh=True) if target_family.get("role") == "child" else {}
    grouped = {}
    for item in data.get("lpn_list", []):
        branch = str(item.get("branch") or "").strip().upper()
        if not branch:
            continue
        row = grouped.setdefault(branch, {
            "branch_code": branch, "branch_name": item.get("branch_name") or "Unknown",
            "lpn_total": 0, "lpn_scanned": 0, "box_qty": 0, "pallet_nos": set(),
            "closed_at": item.get("branch_closed_at") or ""
        })
        row["lpn_total"] += 1
        if item.get("status") == "Scanned":
            row["lpn_scanned"] += 1
            row["box_qty"] += int(item.get("qty") or 0)
            pallet_no = int(item.get("pallet_no") or 0)
            if pallet_no > 0:
                row["pallet_nos"].add(pallet_no)
        if item.get("branch_closed_at"):
            row["closed_at"] = item.get("branch_closed_at")
    native_booking = str(data.get("booking_no") or "").strip().upper()
    options = []
    for branch, row in grouped.items():
        assignment = assignments.get((wave_clean, branch))
        family_source = target_family.get("parent_booking") if target_family.get("role") == "child" and wave_clean in family_waves else ""
        row["current_booking"] = str((assignment or {}).get("Assigned_Booking") or family_source or native_booking).strip().upper()
        row["pallet_count"] = len(row.pop("pallet_nos"))
        summary = summarize_branch_for_member_data(data, branch)
        row["pallet_count"] = int(summary.get("pallet") or 0)
        row["totals"] = {field: int(summary.get(field) or 0) for field in ("m", "red", "blue", "green", "black", "pallet")}
        if target_family.get("role") == "child":
            columns = {"m": "M_Count", "red": "Red_Count", "blue": "Blue_Count",
                       "green": "Green_Count", "black": "Black_Count", "pallet": "Pallet_Count"}
            prior = [(split_target, split) for (split_wave, split_branch, split_target), split in split_records.items()
                     if split_wave == wave_clean and split_branch == branch
                     and _uat_event_is_active(split.get("Is_Active", True))]
            row["legacy_split"] = bool(prior)
            row["source_booking"] = str(target_family.get("parent_booking") or native_booking).strip().upper()
            source_key = re.sub(r"\s+", "", row["source_booking"].upper())
            row["target_has_legacy_split"] = any(
                re.sub(r"\s+", "", str(split_target or "").upper()) == target_clean
                for split_target, _ in prior
            )
            row["target_split_totals"] = {
                field: sum(_history_int(split.get(column)) for split_target, split in prior
                           if re.sub(r"\s+", "", str(split_target or "").upper()) == target_clean)
                for field, column in columns.items()
            }
            row["remaining_totals"] = {
                field: max(0, row["totals"][field] - sum(
                    _history_int(split.get(column)) for split_target, split in prior
                    if re.sub(r"\s+", "", str(split_target or "").upper()) != target_clean
                ))
                for field, column in columns.items()
            }
            pair_actuals = {
                actual_booking: actual for (actual_wave, actual_branch, actual_booking), actual in actual_records.items()
                if actual_wave == wave_clean and actual_branch == branch
            }
            row["target_has_actual"] = target_clean in pair_actuals
            row["allocated_to_other"] = any(
                re.sub(r"\s+", "", str(split_target or "").upper()) not in ("", target_clean, source_key)
                and any(_history_int(split.get(columns[field])) > 0 for field in REPORT_BOX_FIELDS)
                for split_target, split in prior
            ) or any(
                actual_booking not in (source_key, target_clean)
                and any(_history_int(actual.get(ACTUAL_VALUE_COLUMNS[field])) > 0 for field in REPORT_BOX_FIELDS)
                for actual_booking, actual in pair_actuals.items()
            )
            if pair_actuals and not prior:
                source_record = pair_actuals.get(source_key)
                target_record = pair_actuals.get(target_clean)
                baseline_row = next(iter(pair_actuals.values()))
                for field in ACTUAL_FIELDS:
                    current_target = _history_int((target_record or {}).get(ACTUAL_VALUE_COLUMNS[field]))
                    row["target_split_totals"][field] = current_target
                    if source_record:
                        row["remaining_totals"][field] = _history_int(source_record.get(ACTUAL_VALUE_COLUMNS[field])) + current_target
                    else:
                        others = sum(_history_int(record.get(ACTUAL_VALUE_COLUMNS[field]))
                                     for key, record in pair_actuals.items() if key != target_clean)
                        row["remaining_totals"][field] = max(0, _history_int(baseline_row.get(ACTUAL_BASELINE_COLUMNS[field])) - others)
        row["is_closed"] = bool(row["closed_at"])
        options.append(row)
    options.sort(key=lambda item: item["branch_code"])
    return {"status": "success", "wave_no": wave_clean, "branches": options}


@app.get("/api/booking-branch-lookup")
def lookup_booking_branch_actual(branch_code: str, target_booking: str, wave_no: str):
    """Find one branch in Member Data; monitoring supplies Booking/date metadata only."""
    branch = str(branch_code or "").strip().upper()
    target = re.sub(r"\s+", "", str(target_booking or "").strip().upper())
    wave_digits = re.sub(r"\D", "", str(wave_no or ""))
    if not branch or not target or not wave_digits:
        raise HTTPException(status_code=400, detail="กรุณาระบุเลข Wave รหัสสาขา และเปิดเอกสารปลายทางก่อน")
    if len(wave_digits) > 12:
        raise HTTPException(status_code=400, detail="เลข Wave ไม่ถูกต้อง")
    if branch in INVALID_BRANCH_STRINGS:
        raise HTTPException(status_code=400, detail="รหัสสาขาไม่ถูกต้อง")
    requested_wave = str(int(wave_digits))
    history = load_member_history()
    member_row = history.get((requested_wave, branch))
    if not member_row:
        # A targeted refresh avoids rejecting a branch that was added to
        # Member Data after the full snapshot was loaded.
        refresh_member_wave_now(requested_wave)
        history = load_member_history()
        member_row = history.get((requested_wave, branch))
    if not member_row:
        raise HTTPException(status_code=404, detail=f"ไม่พบสาขา {branch} ใน Wave {requested_wave} ของ Member Data")
    try:
        load_wave_monitoring_pick_dates(force=False)
        with wave_monitoring_pick_date_lock:
            monitoring_rows = copy.deepcopy(wave_monitoring_pick_date_cache.get("report_rows") or {})
        if not monitoring_rows:
            monitoring_rows = load_fresh_wave_monitoring_report_rows()
    except Exception as exc:
        # The source lookup is Member Data. If monitoring is unavailable, keep
        # the option visible but do not claim Report dates are ready.
        print(f"⚠️ Wave_Monitoring metadata unavailable during Member Data branch lookup: {exc}")
        monitoring_rows = {}
    actuals = get_booking_branch_actuals(force_refresh=False)
    monitor = monitoring_rows.get((requested_wave, branch)) or {}
    context = _actual_pair_context(requested_wave, branch, target, monitoring_rows, actuals, history)
    source_key = _booking_actual_key(requested_wave, branch, context["source_booking"])[2]
    target_record = context["records"].get(target)
    source_record = context["records"].get(source_key)
    source_balance_managed = bool(
        source_record
        and str(source_record.get("Reason") or "").strip() == "AUTO_INIT_SOURCE_BASELINE"
    )
    # If Member Data has the branch but no source Booking can be resolved, the
    # operator's explicit target Booking is still enough to record its actual.
    can_add = bool(source_key != target and not target_record)
    allocated_other = {
        field: sum(_history_int(row.get(ACTUAL_VALUE_COLUMNS[field]))
                   for booking_key, row in context["records"].items()
                   if booking_key != target and not (source_balance_managed and booking_key == source_key))
        for field in ACTUAL_FIELDS
    }
    options = [{
        "wave_no": requested_wave,
        "branch_code": branch,
        "branch_name": str(member_row.get("branch_name") or branch),
        "bu": member_data_bu(member_row.get("bu")),
        "label_count": _history_int(member_row.get("label_count")),
        "target_already_has_branch": bool(target_record),
        "is_target_source": source_key == target,
        "source_booking_available": bool(source_key),
        "can_add": can_add,
        "baseline": context["baseline"],
        "available": context["available"],
        "allocated": allocated_other,
        "existing_actual": ({field: _history_int(target_record.get(ACTUAL_VALUE_COLUMNS[field]))
                              for field in ACTUAL_FIELDS} if target_record else None),
        "pick_date": monitor.get("pick_date").isoformat() if hasattr(monitor.get("pick_date"), "isoformat") else str(monitor.get("pick_date") or ""),
        "report_dates_ready": bool(monitor),
    }]
    return {"status": "success", "target_booking": target, "wave_no": requested_wave,
            "branch_code": branch, "branches": options}


@app.post("/api/booking-branch-actual")
def add_booking_branch_actual(data: BookingBranchActualData, background_tasks: BackgroundTasks):
    target = re.sub(r"\s+", "", str(data.target_booking or "").strip().upper())
    wave, branch, _ = _booking_actual_key(data.wave_no, data.branch_code, target)
    if not target or not wave or not branch or branch in INVALID_BRANCH_STRINGS:
        raise HTTPException(status_code=400, detail="ข้อมูล Booking, Wave หรือสาขาไม่ถูกต้อง")
    try:
        target_mapping = get_booking_waves_mapping(target)
    except HTTPException:
        # This route intentionally supports target Bookings that have not yet
        # appeared in Booking & Wave; preserve that source-missing workflow.
        target_mapping = {}
    if (target_mapping.get("booking_split_family") or {}).get("role") == "child":
        raise HTTPException(status_code=409, detail="Booking รถลูกต้องบันทึกยอดผ่านการแบ่งสาขาจาก Booking ต้นทาง เพื่อให้ยอดของแต่ละคันไม่ซ้ำกัน")
    history = load_member_history()
    if (wave, branch) not in history:
        refresh_member_wave_now(wave)
        history = load_member_history()
    member_row = history.get((wave, branch))
    if not member_row:
        raise HTTPException(status_code=404, detail=f"ไม่พบสาขา {branch} ใน Wave {wave} ของ Member Data")
    try:
        monitoring_rows = load_fresh_wave_monitoring_report_rows()
    except Exception as exc:
        print(f"⚠️ Wave_Monitoring unavailable during Member Data branch add: {exc}")
        monitoring_rows = {}
    monitoring_row = monitoring_rows.get((wave, branch))
    actuals = get_booking_branch_actuals(force_refresh=True)
    context = _actual_pair_context(wave, branch, target, monitoring_rows, actuals, history)
    source = context["source_booking"]
    source_key = _booking_actual_key(wave, branch, source)[2] if source else ""
    if source_key and source_key == target:
        raise HTTPException(status_code=409, detail=f"สาขา {branch} อยู่ใน Booking {data.target_booking} แล้ว ให้แก้ยอดที่แถวเดิม")
    if target in context["records"]:
        raise HTTPException(status_code=409, detail=f"สาขา {branch} มีอยู่ใน Booking นี้แล้ว ให้แก้ยอดที่แถวเดิม")
    requested = {field: _history_int(getattr(data, field)) for field in ACTUAL_FIELDS}
    if sum(requested[field] for field in REPORT_BOX_FIELDS) <= 0:
        raise HTTPException(status_code=400, detail="กรุณาใส่ยอดกล่องที่จะนำไปอย่างน้อย 1 กล่อง")
    member_row = context["member_row"]
    summary = {
        "wave": wave, "booking": target, "branch": branch,
        "branch_name": str(member_row.get("branch_name") or branch),
        "bu": member_data_bu(member_row.get("bu")),
        "label_count": _history_int(member_row.get("label_count")),
        **requested, "total": sum(requested[field] for field in REPORT_BOX_FIELDS),
        "is_hidden": False, "allow_zero_update": True,
    }
    if not source:
        summary["reason"] = "ADD_BOOKING_BRANCH_SOURCE_UNAVAILABLE"
    actual_summaries = []
    source_record = context["records"].get(source_key) if source_key else None
    source_balance_managed = bool(
        source_record
        and str(source_record.get("Reason") or "").strip() == "AUTO_INIT_SOURCE_BASELINE"
    )
    if source and (source_record is None or source_balance_managed):
        # Until staff records an explicit actual for the source Booking, keep
        # its row as the unassigned inspected remainder. Recalculate that
        # remainder for every later Booking add so allocations never double.
        already_allocated = {
            field: sum(
                _history_int(row.get(ACTUAL_VALUE_COLUMNS[field]))
                for booking_key, row in context["records"].items()
                if booking_key not in (source_key, target)
            )
            for field in ACTUAL_FIELDS
        }
        source_remaining = {
            field: max(0, context["baseline"][field] - already_allocated[field] - requested[field])
            for field in ACTUAL_FIELDS
        }
        actual_summaries.append({
            "wave": wave, "booking": source, "branch": branch,
            "branch_name": str(member_row.get("branch_name") or branch),
            "bu": member_data_bu(member_row.get("bu")),
            "label_count": _history_int(member_row.get("label_count")),
            **source_remaining,
            "total": sum(source_remaining[field] for field in REPORT_BOX_FIELDS),
            "is_hidden": sum(source_remaining[field] for field in REPORT_BOX_FIELDS) <= 0,
            "allow_zero_update": True,
            "reason": "AUTO_INIT_SOURCE_BASELINE",
        })
    actual_summaries.append(summary)
    pairs = persist_booking_branch_actuals(
        actual_summaries, str(data.emp_id or "").strip(), "ADD_BOOKING_BRANCH", allow_overage=True
    )
    now_iso = _uat_now_iso()
    with document_overrides_lock:
        scope = _document_override_scope_key(wave, target)
        document_overrides_overlay.setdefault(scope, {})[branch] = {
            **{field: summary[field] for field in (*REPORT_BOX_FIELDS, "total", "pallet")},
            "is_hidden": False, "emp_id": str(data.emp_id or "").strip(), "updated_at": now_iso,
            "branch_name": summary["branch_name"], "bu": summary["bu"], "booking": target,
            "label_count": summary["label_count"],
        }
    try:
        record_document_overrides([summary], str(data.emp_id or "").strip(), "ADD_BOOKING_BRANCH")
    except Exception as exc:
        print(f"⚠️ Actual branch was recorded; document override mirror pending: {str(exc)[:180]}")
    report_sync = "waiting_for_complete_dates"
    if _sync_report_inline_enabled():
        try:
            sync_booking_actual_pairs(pairs)
            report_sync = "synced" if monitoring_row else "waiting_for_complete_dates"
        except Exception as exc:
            print(f"🚨 Inline branch-add report sync pending: {exc}")
            report_sync = "sync_pending"
    else:
        background_tasks.add_task(sync_booking_actual_pairs, pairs)
        report_sync = "queued" if monitoring_row else "waiting_for_complete_dates"
    return {"status": "success", "wave_no": wave, "branch_code": branch,
            "target_booking": target, "allocated": requested,
            "warnings": summary.get("_actual_overages", {}),
            "source_booking_missing": not bool(source),
            "report_sync": report_sync}


@app.post("/api/move-booking-branch")
def move_booking_branch(data: BookingBranchMoveData):
    target = str(data.target_booking or "").strip().upper()
    wave_clean = str(int(str(data.wave_no).strip()))
    branch = str(data.branch_code or "").strip().upper()
    reason = str(data.reason or "").strip()
    emp_id = str(data.emp_id or "").strip()
    if not target or not branch or not reason or not emp_id:
        raise HTTPException(status_code=400, detail="กรุณาระบุ Booking, สาขา, เหตุผล และผู้ดำเนินการให้ครบ")
    preview = preview_booking_branch(wave_clean, branch)
    previous = str(preview.get("current_booking") or "").strip().upper()
    if previous == target:
        raise HTTPException(status_code=409, detail=f"สาขา {branch} อยู่ใน Booking {target} แล้ว")
    # ปลายทางต้องเป็น Booking จริงที่มีอยู่ เพื่อป้องกันพิมพ์ผิดแล้วสาขาหายจากเอกสาร
    target_mapping = get_booking_waves_mapping(target, force_refresh=True)
    if (target_mapping.get("booking_split_family") or {}).get("role") == "child":
        raise HTTPException(status_code=409, detail="Booking รถลูกต้องแบ่งยอดผ่านรายการจัดสาขา เพื่อเก็บยอดของรถแต่ละคันและคงยอดคงเหลือของ Booking ต้นทาง")
    append_uat_event_rows("Booking Branch Moves", [{
        "Event_ID": str(uuid.uuid4()), "Wave_Number": wave_clean, "Branch_Code": branch,
        "Previous_Booking": previous, "Assigned_Booking": target, "Reason": reason,
        "Note": str(data.note or "").strip(), "Emp_ID": emp_id, "Created_At": _uat_now_iso(),
    }])
    with booking_assignments_cache_lock:
        booking_assignments_cache["expires_at"] = 0.0
    with booking_waves_cache_lock:
        booking_waves_cache.pop(previous, None)
        booking_waves_cache.pop(target, None)
    totals = preview.get("totals") or {}
    moved_summary = {
        "wave": wave_clean,
        "branch": branch,
        "branch_name": preview.get("branch_name") or branch,
        "bu": preview.get("bu"),
        "label_count": preview.get("label_count", preview.get("lpn_total", 0)),
        "m": totals.get("m", 0),
        "red": totals.get("red", 0),
        "blue": totals.get("blue", 0),
        "green": totals.get("green", 0),
        "black": totals.get("black", 0),
        "pallet": totals.get("pallet", 0),
        "is_closed": bool(preview.get("closed_at")),
    }
    obsolete_bookings = {previous} if previous else set()
    for (split_wave, split_branch, split_target), split in get_booking_branch_splits().items():
        if (split_wave == wave_clean and split_branch == branch
                and _uat_event_is_active(split.get("Is_Active", True))):
            obsolete_bookings.add(str(split.get("Source_Booking") or "").strip().upper())
            obsolete_bookings.add(str(split_target or "").strip().upper())
    old_booking_summaries = [
        {**moved_summary, "booking": old_booking, "is_hidden": True}
        for old_booking in sorted(obsolete_bookings - {"", target})
    ]
    if _sync_report_inline_enabled():
        try:
            sync_uat_delivery_report_summaries([*old_booking_summaries, {**moved_summary, "booking": target}])
        except Exception as exc:
            print(f"🚨 Inline move report sync pending: {exc}")
    else:
        if old_booking_summaries:
            queue_delivery_report_snapshots(old_booking_summaries, delay_seconds=0.0)
        queue_delivery_report_snapshots([{
            **moved_summary, "booking": target,
        }], delay_seconds=0.0)
        queue_branch_totals_reconciliation([(wave_clean, branch)], delay_seconds=0.5)
    # ส่งมุมมองปลายทางที่อ่านหลังบันทึกกลับใน response เดียว ป้องกันหน้าเว็บ
    # ยิง GET ถัดไปเร็วเกินไปแล้วเห็นข้อมูลก่อนย้าย.
    target_view = None
    refresh_warning = ""
    try:
        target_view = get_booking_data_internal(target, force_refresh=True)
    except Exception as exc:
        # The assignment above is already durable. A delayed/temporarily missing
        # Member Data row must not turn that successful write into a false error.
        refresh_warning = str(getattr(exc, "detail", exc))
        print(f"⚠️ Branch move saved; target view refresh delayed: {refresh_warning}")
    return {"status": "success", "message": "ย้ายสาขาเรียบร้อย", "previous_booking": previous,
            "target_booking": target, "preview": preview, "target_view": target_view,
            "refresh_pending": bool(refresh_warning)}

@app.post("/api/split-booking-branches")
def split_booking_branches(data: BookingBranchSplitBatchData, background_tasks: BackgroundTasks):
    """Save several truck allocations in one durable actual-ledger append."""
    target = re.sub(r"\s+", "", str(data.target_booking or "").upper())
    emp_id = str(data.emp_id or "").strip()
    reason = str(data.reason or "").strip()
    if not target or not emp_id or not reason or not data.branches or len(data.branches) > 100:
        raise HTTPException(status_code=400, detail="กรุณาเลือก 1–100 สาขาและระบุผู้บันทึก")
    mapping = get_booking_waves_mapping(target, force_refresh=True)
    family = mapping.get("booking_split_family") or {}
    if family.get("role") != "child" or not family.get("parent_booking"):
        raise HTTPException(status_code=409, detail="ไม่พบ Booking ต้นทางของรถคันนี้ กรุณาเปิด Booking อีกครั้ง")
    source = str(family["parent_booking"]).strip().upper()
    source_key = re.sub(r"\s+", "", source)
    previews = []
    seen = set()
    for item in data.branches:
        wave_text = str(item.wave_no or "").strip()
        branch = str(item.branch_code or "").strip().upper()
        if not wave_text.isdigit() or not branch or branch in INVALID_BRANCH_STRINGS:
            raise HTTPException(status_code=400, detail="เลข Wave หรือรหัสสาขาไม่ถูกต้อง")
        wave = str(int(wave_text))
        pair = (wave, branch)
        if pair in seen:
            raise HTTPException(status_code=400, detail=f"สาขา {branch} ซ้ำใน Wave {wave}")
        seen.add(pair)
        requested = {field: int(getattr(item, field) or 0) for field in ACTUAL_FIELDS}
        if any(value < 0 for value in requested.values()) or sum(requested[field] for field in REPORT_BOX_FIELDS) <= 0:
            raise HTTPException(status_code=400, detail=f"กรุณาระบุยอดกล่องของ {branch} ใน Wave {wave}")
        preview = preview_booking_branch(wave, branch, target_booking=target)
        if normalize_booking_key(preview.get("current_booking")) != normalize_booking_key(source):
            raise HTTPException(status_code=409, detail=f"{branch} / Wave {wave} ไม่ได้อยู่ใน Booking ต้นทางนี้")
        previews.append((wave, branch, requested, preview, item))
    with booking_split_write_lock:
        splits = get_booking_branch_splits(force_refresh=True)
        legacy_pairs = {(wave, branch) for (wave, branch, _), row in splits.items()
                        if _uat_event_is_active(row.get("Is_Active", True))}
        for wave, branch, _, _, _ in previews:
            if (wave, branch) in legacy_pairs:
                raise HTTPException(status_code=409, detail=f"{branch} / Wave {wave} มียอดแบ่งแบบเดิม กรุณาใช้การจัดทีละสาขาสำหรับรายการนี้")
        with booking_actual_write_lock:
            latest = get_booking_branch_actuals(force_refresh=True)
            assignments = get_booking_branch_assignments(force_refresh=True)
            by_pair = {}
            for (wave, branch, booking), row in latest.items():
                if (wave, branch) in seen:
                    by_pair.setdefault((wave, branch), {})[booking] = row
            summaries = []
            for wave, branch, requested, preview, item in previews:
                assigned = str((assignments.get((wave, branch)) or {}).get("Assigned_Booking") or "").strip().upper()
                if assigned and normalize_booking_key(assigned) != normalize_booking_key(source):
                    raise HTTPException(status_code=409, detail=f"{branch} / Wave {wave} ถูกย้ายไป Booking อื่น กรุณาค้นหาใหม่")
                records = by_pair.get((wave, branch), {})
                if any(re.sub(r"\s+", "", str(row.get("Source_Booking") or "").upper()) not in ("", source_key)
                       for row in records.values()):
                    raise HTTPException(status_code=409, detail=f"{branch} / Wave {wave} มียอดจาก Booking ต้นทางอื่น")
                source_record = records.get(source_key)
                target_record = records.get(target)
                if item.expected_target_exists is not None and bool(target_record) != item.expected_target_exists:
                    raise HTTPException(status_code=409, detail=f"{branch} / Wave {wave} มียอดเปลี่ยนจากอีกเครื่อง กรุณาเลือกสาขาใหม่")
                if item.expected_target is not None and any(
                    _history_int((target_record or {}).get(ACTUAL_VALUE_COLUMNS[field])) != int(item.expected_target.get(field, 0))
                    for field in ACTUAL_FIELDS
                ):
                    raise HTTPException(status_code=409, detail=f"{branch} / Wave {wave} มียอดเปลี่ยนจากอีกเครื่อง กรุณาเลือกสาขาใหม่")
                baseline = next(iter(records.values()), None)
                remaining = {}
                for field in ACTUAL_FIELDS:
                    previous_target = _history_int((target_record or {}).get(ACTUAL_VALUE_COLUMNS[field]))
                    if source_record:
                        available = _history_int(source_record.get(ACTUAL_VALUE_COLUMNS[field])) + previous_target
                    else:
                        base = _history_int(baseline.get(ACTUAL_BASELINE_COLUMNS[field])) if baseline else _history_int((preview.get("totals") or {}).get(field))
                        others = sum(_history_int(row.get(ACTUAL_VALUE_COLUMNS[field])) for key, row in records.items()
                                     if key not in (source_key, target))
                        available = max(0, base - others)
                    if item.expected_available is not None and available != int(item.expected_available.get(field, 0)):
                        raise HTTPException(status_code=409, detail=f"{branch} / Wave {wave} มียอดคงเหลือเปลี่ยน กรุณาค้นหาและเลือกสาขาใหม่")
                    if requested[field] > available and not data.allow_overage:
                        raise HTTPException(status_code=409, detail=f"{branch} / Wave {wave}: ยอด {field} เกินยอดคงเหลือ กรุณารีเฟรชและตรวจสอบ")
                    remaining[field] = max(0, available - requested[field])
                common = {"wave": wave, "branch": branch, "branch_name": preview.get("branch_name") or branch,
                          "bu": preview.get("bu"), "label_count": preview.get("label_count", 0)}
                source_hidden = str((source_record or {}).get("Is_Hidden") or "").strip().lower() in ("1", "true", "yes")
                summaries.extend([
                    {**common, "booking": source, **remaining, "is_hidden": source_hidden and not any(remaining.values())},
                    {**common, "booking": target, **requested, "is_hidden": False},
                ])
            pairs = persist_booking_branch_actuals(summaries, emp_id, reason, allow_overage=True)
    # The ledger is already durable. Return a view built from it before report
    # synchronization starts, so the browser can show the saved branches
    # without an immediately competing reload. A read failure is not a failed
    # save: the client can recover by reading the Booking again.
    target_view = None
    try:
        target_view = get_booking_data_internal(target, force_refresh=False)
    except Exception as exc:
        print(f"⚠️ Batch allocation saved; target view pending: {str(exc)[:180]}")
    report_sync = "queued"
    if _sync_report_inline_enabled():
        try:
            sync_booking_actual_pairs(pairs)
            report_sync = "synced"
        except Exception as exc:
            print(f"🚨 Inline batch split report sync pending: {exc}")
            report_sync = "sync_pending"
    else:
        background_tasks.add_task(sync_booking_actual_pairs, pairs)
    return {"status": "success", "target_booking": target, "source_booking": source,
            "updated": len(previews), "report_sync": report_sync, "target_view": target_view}


@app.post("/api/split-booking-branch")
def split_booking_branch(data: BookingBranchSplitData, background_tasks: BackgroundTasks):
    target = str(data.target_booking or "").strip().upper()
    wave_clean = str(int(str(data.wave_no).strip()))
    branch = str(data.branch_code or "").strip().upper()
    reason = str(data.reason or "").strip()
    emp_id = str(data.emp_id or "").strip()
    if not target or not branch or not reason or not emp_id:
        raise HTTPException(status_code=400, detail="กรุณาระบุ Booking, สาขา, เหตุผล และผู้ดำเนินการให้ครบ")
    preview = preview_booking_branch(wave_clean, branch, target_booking=target)
    source = str(preview.get("current_booking") or "").strip().upper()
    if source == target:
        raise HTTPException(status_code=409, detail=f"สาขา {branch} อยู่ใน Booking {target} แล้ว")
    if not source:
        raise HTTPException(status_code=409, detail=f"ไม่พบ Booking ต้นทางของสาขา {branch} ใน Wave {wave_clean}")
    target_mapping = get_booking_waves_mapping(target, force_refresh=True)
    target_family = target_mapping.get("booking_split_family") or {}
    if (target_family.get("role") == "child"
            and normalize_booking_key(source) != normalize_booking_key(target_family.get("parent_booking"))):
        raise HTTPException(status_code=409, detail=f"Booking รถลูก {target} ผูกกับต้นทาง {target_family.get('parent_booking')} แต่สาขานี้อยู่ใน {source}")
    requested = {field: max(0, int(getattr(data, field) or 0)) for field in
                 ("m", "red", "blue", "green", "black", "pallet")}
    if sum(requested[field] for field in ("m", "red", "blue", "green", "black")) <= 0:
        raise HTTPException(status_code=400, detail="กรุณาระบุยอดกล่องที่ต้องการแบ่งอย่างน้อย 1 กล่อง")
    available = preview.get("totals") or {}
    split_columns = {"m": "M_Count", "red": "Red_Count", "blue": "Blue_Count",
                     "green": "Green_Count", "black": "Black_Count", "pallet": "Pallet_Count"}
    with booking_split_write_lock:
        # Serialize validation and append so simultaneous allocations to two
        # target Bookings cannot both spend the same remaining source quantity.
        all_splits = get_booking_branch_splits(force_refresh=True)
        pair_splits = [split for (split_wave, split_branch, _), split in all_splits.items()
                       if split_wave == wave_clean and split_branch == branch
                       and _uat_event_is_active(split.get("Is_Active", True))]
        if target_family.get("role") == "child" and pair_splits:
            existing_actuals = get_booking_branch_actuals(force_refresh=True)
            if any(key[0] == wave_clean and key[1] == branch for key in existing_actuals):
                raise HTTPException(status_code=409, detail="สาขานี้มีข้อมูลแบ่งยอดเดิมหลายรูปแบบ กรุณาติดต่อผู้ดูแลเพื่อตรวจสอบก่อนบันทึก")
        if target_family.get("role") == "child" and not pair_splits:
            # New truck allocations use the same durable actual ledger as
            # document edits, so later report reconciliation cannot erase them.
            with booking_actual_write_lock:
                latest = get_booking_branch_actuals(force_refresh=True)
                pair_actuals = {key[2]: row for key, row in latest.items()
                                if key[0] == wave_clean and key[1] == branch}
                source_key = re.sub(r"\s+", "", source.upper())
                target_key = re.sub(r"\s+", "", target.upper())
                if any(re.sub(r"\s+", "", str(row.get("Source_Booking") or "").upper()) not in ("", source_key)
                       for row in pair_actuals.values()):
                    raise HTTPException(status_code=409, detail="สาขานี้มียอดจาก Booking ต้นทางอื่น กรุณาตรวจสอบก่อนบันทึก")
                source_record = pair_actuals.get(source_key)
                target_record = pair_actuals.get(target_key)
                baseline = next(iter(pair_actuals.values()), None)
                remaining = {}
                for field in ACTUAL_FIELDS:
                    previous_target = _history_int((target_record or {}).get(ACTUAL_VALUE_COLUMNS[field]))
                    if source_record:
                        available_for_target = _history_int(source_record.get(ACTUAL_VALUE_COLUMNS[field])) + previous_target
                    else:
                        base = _history_int(baseline.get(ACTUAL_BASELINE_COLUMNS[field])) if baseline else _history_int(available.get(field))
                        others = sum(_history_int(row.get(ACTUAL_VALUE_COLUMNS[field]))
                                     for key, row in pair_actuals.items() if key not in (source_key, target_key))
                        available_for_target = max(0, base - others)
                    if requested[field] > available_for_target and not data.allow_overage:
                        raise HTTPException(status_code=409, detail=f"ยอด {field} ที่แบ่ง ({requested[field]}) มากกว่ายอดคงเหลือ ({available_for_target})")
                    remaining[field] = max(0, available_for_target - requested[field])
                common = {"wave": wave_clean, "branch": branch,
                          "branch_name": preview.get("branch_name") or branch,
                          "bu": preview.get("bu"), "label_count": preview.get("label_count", 0)}
                source_was_hidden = str((source_record or {}).get("Is_Hidden") or "").strip().lower() in ("1", "true", "yes")
                source_summary = {**common, "booking": source, **remaining,
                                  "is_hidden": source_was_hidden and not any(remaining.values())}
                target_summary = {**common, "booking": target, **requested, "is_hidden": False}
                pairs = persist_booking_branch_actuals([source_summary, target_summary], emp_id, reason, allow_overage=True)
            if _sync_report_inline_enabled():
                try:
                    sync_booking_actual_pairs(pairs)
                except Exception as exc:
                    print(f"🚨 Inline split report sync pending: {exc}")
            else:
                background_tasks.add_task(sync_booking_actual_pairs, pairs)
            return {"status": "success", "message": "บันทึกยอดเข้ารถเรียบร้อย", "source_booking": source,
                    "target_booking": target, "allocated": requested, "target_view": None, "refresh_pending": False}
        existing_splits = [split for (split_wave, split_branch, split_target), split in all_splits.items()
                           if split_wave == wave_clean and split_branch == branch
                           and _uat_event_is_active(split.get("Is_Active", True))
                           and split_target != target]
        for field, value in requested.items():
            remaining = max(0, _history_int(available.get(field)) - sum(
                _history_int(split.get(split_columns[field])) for split in existing_splits
            ))
            if value > remaining and not data.allow_overage:
                raise HTTPException(status_code=409, detail=f"ยอด {field} ที่แบ่ง ({value}) มากกว่ายอดคงเหลือ ({remaining})")
        split_event = {
            "Event_ID": str(uuid.uuid4()), "Wave_Number": wave_clean, "Branch_Code": branch,
            "Source_Booking": source, "Target_Booking": target,
            "M_Count": requested["m"], "Red_Count": requested["red"], "Blue_Count": requested["blue"],
            "Green_Count": requested["green"], "Black_Count": requested["black"],
            "Pallet_Count": requested["pallet"], "Is_Active": True, "Reason": reason,
            "Note": str(data.note or "").strip(), "Emp_ID": emp_id, "Created_At": _uat_now_iso(),
        }
        append_uat_event_rows("Booking Branch Splits", [split_event])
        updated_splits = {key: dict(row) for key, row in all_splits.items()}
        updated_splits[(wave_clean, branch, target)] = split_event
        with booking_splits_cache_lock:
            booking_splits_cache.update({
                "data": updated_splits,
                "expires_at": time.time() + BOOKING_METADATA_CACHE_TTL_SECONDS,
            })
        with booking_waves_cache_lock:
            booking_waves_cache.pop(source, None)
            booking_waves_cache.pop(target, None)
        split_report_summaries = _build_booking_split_report_summaries(
            wave_clean, branch, source, target, preview, requested, updated_splits
        )
        # Queue both Booking rows before returning. No full Booking views or
        # report-sheet sorts are done in this request; the web refreshes its
        # target document separately after the durable event has been saved.
        if _sync_report_inline_enabled():
            try:
                sync_uat_delivery_report_summaries(split_report_summaries)
            except Exception as exc:
                print(f"🚨 Inline legacy split report sync pending: {exc}")
        else:
            queue_report_summary_snapshots(split_report_summaries, delay_seconds=0.0)
    return {"status": "success", "message": "แบ่งยอดเข้าสอง Booking เรียบร้อย",
            "source_booking": source, "target_booking": target, "allocated": requested,
            "target_view": None, "refresh_pending": False}

@app.post("/api/start-pallet")
def start_pallet(data: PalletStartData):
    """Allocate one branch-wide pallet number so multiple handhelds cannot reuse the same number."""
    if not SCAN_FEATURE_ENABLED:
        scan_hold_error()
    wave_ids = {int(str(w).strip()) for w in data.waves if str(w).strip().isdigit()}
    if (data.booking_no or "").strip():
        try:
            mapping = get_booking_waves_mapping((data.booking_no or "").strip())
            wave_ids.update(int(str(w).strip()) for w in mapping.get("waves", []) if str(w).strip().isdigit())
        except Exception:
            pass
    wave_ids = sorted(wave_ids)
    branch = (data.branch_code or "").strip().upper()
    branch_name = (data.branch_name or "").strip()
    color = (data.color or "").strip().title()
    emp_id = (data.emp_id or "").strip()
    if not wave_ids or not branch:
        raise HTTPException(status_code=400, detail="ข้อมูล Wave หรือสาขาไม่ครบ")
    if color not in ("Green", "Blue", "Red"):
        raise HTTPException(status_code=400, detail="สีพาเลทไม่ถูกต้อง")

    wave_keys = {str(w) for w in wave_ids}
    cache_key = (tuple(wave_ids), branch)
    with pallet_allocation_lock:
        prior = [] if SCAN_DEMO_ONLY else [
            row for row in read_uat_event_records("Scan Transactions")
            if str(row.get("Branch_Code") or "").strip().upper() == branch
            and str(row.get("Wave_Number") or "").strip() in wave_keys
        ]
        next_no = max([_history_int(row.get("Pallet_No")) for row in prior]
                      + [_history_int(pallet_counter_cache.get(cache_key, 0))]) + 1
        pallet_counter_cache[cache_key] = next_no
    for wave_id in wave_ids:
        save_uat_scan_event(str(wave_id), f"PALLET_{branch}_{next_no}", branch, branch_name,
                            0, "PALLET_START", color, emp_id, next_no,
                            f"uat-pallet:{wave_id}:{branch}:{next_no}")
    record_shared_pallet_state(wave_ids, branch, next_no, color=color, submitted=False)
    return {"status": "success", "pallet_no": next_no, "color": color, "allocated_by": emp_id}

@app.post("/api/submit-pallet")
def submit_pallet(data: PalletSubmitData):
    """Share a completed pallet with every handheld and keep an auditable marker."""
    if not SCAN_FEATURE_ENABLED:
        scan_hold_error()
    wave_ids = {int(str(w).strip()) for w in data.waves if str(w).strip().isdigit()}
    if (data.booking_no or "").strip():
        try:
            mapping = get_booking_waves_mapping((data.booking_no or "").strip())
            wave_ids.update(int(str(w).strip()) for w in mapping.get("waves", []) if str(w).strip().isdigit())
        except Exception:
            pass
    wave_ids = sorted(wave_ids)
    branch = (data.branch_code or "").strip().upper()
    branch_name = (data.branch_name or "").strip()
    pallet_no = int(data.pallet_no or 0)
    color = (data.color or "").strip().title()
    emp_id = (data.emp_id or "").strip()
    if not wave_ids or not branch or pallet_no <= 0:
        raise HTTPException(status_code=400, detail="ข้อมูล Wave สาขา หรือเลขพาเลทไม่ครบ")

    # The marker key comes from Wave+branch+pallet, so a network retry can never
    # append a second submission row for the same pallet.
    for wave_id in wave_ids:
        save_uat_scan_event(str(wave_id), f"PALLET_SUBMIT_{branch}_{pallet_no}", branch, branch_name,
                            0, "PALLET_SUBMIT", color or "None", emp_id, pallet_no,
                            f"uat-pallet-submit:{wave_id}:{branch}:{pallet_no}")
    record_shared_pallet_state(wave_ids, branch, pallet_no, color=color, submitted=True)
    # รายงาน Google Sheet ใช้เฉพาะยอดตอนปิดสาขา จึงไม่ต้องซิงก์ตอนส่งทุกพาเลท
    return {"status": "success", "pallet_no": pallet_no, "submitted_by": emp_id, "report_sync": "not_needed"}

def encode_correction_audit(payload: dict) -> str:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

def decode_correction_audit(scan_type: str) -> Optional[dict]:
    try:
        encoded = str(scan_type or "").split("|", 1)[1]
        encoded += "=" * (-len(encoded) % 4)
        return json.loads(base64.urlsafe_b64decode(encoded.encode("ascii")).decode("utf-8"))
    except Exception:
        return None

@app.post("/api/correct-lpn")
def correct_lpn(data: CorrectionData, background_tasks: BackgroundTasks):
    """Record an intentional quantity correction with a full audit trail in the UAT workbook."""
    if not SCAN_FEATURE_ENABLED:
        scan_hold_error()
    try:
        wave_clean = str(int((data.wave_no or "").strip()))
    except ValueError:
        raise HTTPException(status_code=400, detail="รหัส Wave ไม่ถูกต้อง")

    branch = (data.branch_code or "").strip().upper()
    lpn = (data.lpn or "").strip().upper()
    reason = (data.reason or "").strip()
    note = (data.note or "").strip()
    emp_id = (data.emp_id or "").strip()
    correction_id = (data.correction_id or str(uuid.uuid4())).strip()
    new_qty = int(data.new_qty or 0)
    pallet_no = int(data.pallet_no or 0)
    scan_type = (data.scan_type or "Carton").strip()
    color = (data.color or "None").strip()
    if not branch or not lpn or not reason:
        raise HTTPException(status_code=400, detail="กรุณาระบุ LPN สาขา และเหตุผลการแก้ไข")
    if new_qty < 0:
        raise HTTPException(status_code=400, detail="ยอดใหม่ต้องเป็น 0 ขึ้นไป")

    audit_txn = f"correction:{correction_id}"
    # A retry of the same correction must never apply the new quantity twice.
    if transaction_already_processed(audit_txn):
        queue_branch_totals_reconciliation([(wave_clean, branch)])
        return {"status": "success", "correction_id": correction_id, "duplicate": True,
                "report_sync": "queued"}

    fresh = apply_local_overlay(wave_clean, get_wave_data_internal(wave_clean))
    current = next((item for item in fresh.get("lpn_list", [])
                    if str(item.get("lpn", "")).strip().upper() == lpn
                    and str(item.get("branch", "")).strip().upper() == branch), None)
    if not current:
        raise HTTPException(status_code=404, detail=f"ไม่พบ LPN [{lpn}] ใน Wave {wave_clean} สาขา {branch}")

    old_snapshot = {
        "qty": int(current.get("qty") or 0),
        "status": current.get("status") or "Pending",
        "scan_type": current.get("scan_type") or "",
        "color": current.get("color") or "None",
        "pallet_no": int(current.get("pallet_no") or 0),
        "color_breakdown": current.get("color_breakdown") or [],
    }
    new_snapshot = {
        "qty": new_qty,
        "status": "Scanned" if new_qty > 0 else "Pending",
        "scan_type": scan_type if new_qty > 0 else "RESET_BOX",
        "color": color if new_qty > 0 else "None",
        "pallet_no": pallet_no if new_qty > 0 else 0,
    }
    audit_payload = {
        "correction_id": correction_id,
        "wave_no": wave_clean,
        "branch": branch,
        "lpn": lpn,
        "old": old_snapshot,
        "new": new_snapshot,
        "reason": reason,
        "note": note,
        "emp_id": emp_id,
        "corrected_at": _uat_now_iso(),
    }
    audit_type = "CORRECTION|" + encode_correction_audit(audit_payload)
    branch_name = (data.branch_name or "").strip()

    # Audit row first: the history must survive even if the value row is retried.
    save_uat_scan_event(wave_clean, lpn, branch, branch_name, 0, audit_type,
                        f"AUDIT:{correction_id}", emp_id,
                        int(old_snapshot["pallet_no"] or 0), audit_txn)
    if new_qty > 0:
        save_uat_scan_event(wave_clean, lpn, branch, branch_name, new_qty, scan_type,
                            color, emp_id, pallet_no, f"correction-value:{correction_id}")
    else:
        save_uat_scan_event(wave_clean, lpn, branch, branch_name, 0, "RESET_BOX",
                            "None", emp_id, 0, f"correction-reset:{correction_id}")
    queue_branch_totals_reconciliation([(wave_clean, branch)])
    return {"status": "success", "correction_id": correction_id, "audit": audit_payload,
            "report_sync": "queued"}

@app.get("/api/corrections")
def get_corrections(waves: str, branch: str, lpn: Optional[str] = None):
    """Correction history for one branch, newest first, read from the UAT scan log."""
    wave_ids = {str(int(part.strip())) for part in str(waves or "").split(",") if part.strip().isdigit()}
    branch_clean = (branch or "").strip().upper()
    lpn_clean = (lpn or "").strip().upper()
    if not wave_ids or not branch_clean:
        raise HTTPException(status_code=400, detail="ข้อมูล Wave หรือสาขาไม่ครบ")
    history = []
    for row in reversed(read_uat_event_records("Scan Transactions")):
        scan_type = str(row.get("Scan_Type") or "")
        if not scan_type.startswith("CORRECTION|"):
            continue
        wave_digits = re.sub(r"\D", "", str(row.get("Wave_Number") or ""))
        if not wave_digits or str(int(wave_digits)) not in wave_ids:
            continue
        if str(row.get("Branch_Code") or "").strip().upper() != branch_clean:
            continue
        if lpn_clean and str(row.get("LPN") or "").strip().upper() != lpn_clean:
            continue
        decoded = decode_correction_audit(scan_type)
        if decoded:
            history.append(decoded)
        if len(history) >= 200:
            break
    return {"status": "success", "history": history}

# 🚀 [API 2] บันทึกข้อมูลสแกนทีละกล่อง
# 🚀 [API 2] บันทึกข้อมูลสแกนทีละกล่อง
@app.post("/api/scan")
def process_scan(data: ScanData, background_tasks: BackgroundTasks):
    if not SCAN_FEATURE_ENABLED:
        scan_hold_error()
    try:
        wave_clean = str(int(data.wave_no))
    except ValueError:
        raise HTTPException(status_code=400, detail="รหัส Wave ไม่ถูกต้อง")

    lpn_val = (data.lpn or "").strip()
    branch_val = (data.branch_code or "").strip()
    branch_name_val = (data.branch_name or "").strip()
    emp_val = (data.emp_id or "").strip()
    type_val = (data.type or "").strip()
    color_val = (data.color or "").strip()
    transaction_id = (data.transaction_id or "").strip()
    if transaction_already_processed(transaction_id):
        return {"status": "success", "message": "Already saved", "duplicate": True}
    try:
        pallet_no_val = int(data.pallet_no or 0)
    except (ValueError, TypeError):
        pallet_no_val = 0

    # Member Data is the read-only plan for this Wave. Validate the branch there,
    # then write the scan only into the isolated UAT workbook.
    source = build_uat_wave_data(wave_clean)
    known_branches = {str(item.get("branch") or "").strip().upper()
                      for item in source.get("lpn_list") or []}
    if branch_val.upper() not in known_branches:
        raise HTTPException(status_code=400, detail=f"ไม่พบสาขา [{branch_val}] ใน Wave {wave_clean}")

    # PP/SP ใช้ยอดสะสม: ตรวจว่าระหว่างนั้นไม่มีเครื่องอื่นแก้ยอดเดียวกัน
    # ถ้าค่าเริ่มต้นไม่ตรง ให้ผู้ใช้โหลดค่าล่าสุดแทนการเขียนทับข้อมูลของอีกเครื่อง
    base_pallet_breakdown = []
    if data.expected_previous_qty is not None and type_val not in ("RESET_BOX", "CANCEL_COMBINE"):
        current_data = apply_local_overlay(wave_clean, source)
        current_item = next((item for item in current_data.get("lpn_list", [])
                             if str(item.get("lpn", "")).strip().upper() == lpn_val.upper()
                             and str(item.get("branch", "")).strip().upper() == branch_val.upper()), None)
        current_qty = int((current_item or {}).get("qty") or 0)
        base_pallet_breakdown = list((current_item or {}).get("pallet_breakdown") or [])
        expected_qty = int(data.expected_previous_qty or 0)
        if current_qty != expected_qty:
            raise HTTPException(
                status_code=409,
                detail=f"LPN [{lpn_val}] ถูกอีกเครื่องอัปเดตแล้ว (ยอดล่าสุด {current_qty} กล่อง / เครื่องนี้เริ่มจาก {expected_qty}) กรุณารอหน้าจออัปเดตแล้วสแกนใหม่"
            )

    saved = save_uat_scan_event(wave_clean, lpn_val, branch_val, branch_name_val,
                                data.qty, type_val, color_val, emp_val, pallet_no_val,
                                transaction_id, base_pallet_breakdown)
    return {"status": "success", "message": "Saved" if saved else "Already saved",
            "duplicate": not saved, "report_sync": "not_needed"}


# 🚀 [API 2.5] บันทึกข้อมูลสแกนเป็นชุด (Batch)
@app.post("/api/scan-batch")
def process_scan_batch(data: ScanBatchData, background_tasks: BackgroundTasks):
    if not SCAN_FEATURE_ENABLED:
        scan_hold_error()
    if not data.scans:
        return {"status": "success", "message": "No scans to process", "processed_count": 0}

    processed, failed, ids = 0, [], []
    branch_cache = {}
    for item in data.scans:
        txn = (item.transaction_id or "").strip()
        try:
            # A queue retry resends the same transaction_id; report it as done
            # instead of appending a second row for the same box.
            if txn and transaction_already_processed(txn):
                ids.append(txn)
                continue
            wave_clean = str(int(item.wave_no))
            if wave_clean not in branch_cache:
                branch_cache[wave_clean] = {str(row.get("branch") or "").strip().upper()
                                            for row in build_uat_wave_data(wave_clean).get("lpn_list") or []}
            branch = (item.branch_code or "").strip().upper()
            if branch not in branch_cache[wave_clean]:
                raise ValueError(f"ไม่พบสาขา [{branch}] ใน Wave {wave_clean}")
            saved = save_uat_scan_event(wave_clean, item.lpn, branch, item.branch_name,
                                        item.qty, item.type, item.color, item.emp_id,
                                        int(item.pallet_no or 0), txn)
            if saved:
                processed += 1
            if txn:
                ids.append(txn)
        except Exception as exc:
            failed.append({"lpn": item.lpn, "transaction_id": item.transaction_id, "reason": str(exc)})
    return {"status": "success" if not failed else ("partial_success" if processed else "failed"),
            "processed_count": processed, "failed_count": len(failed),
            "processed_transaction_ids": ids, "errors": failed, "report_sync": "not_needed"}

# 🚀 [API 5] ปิดจบงานสาขา
@app.post("/api/close-job")
def close_job(data: CloseJobData, background_tasks: BackgroundTasks):
    """Close one branch and record the exact totals shown on screen into the UAT workbook."""
    if not SCAN_FEATURE_ENABLED:
        scan_hold_error()
    try:
        wave_clean = str(int(data.wave.strip()))
    except ValueError:
        raise HTTPException(status_code=400, detail="รหัส Wave ไม่ถูกต้อง")

    branch = data.branch.strip().upper()
    if not branch:
        raise HTTPException(status_code=400, detail="กรุณาระบุรหัสสาขา")
    emp_id = (data.emp_id or "").strip()
    completed_at = (data.completed_at or "").strip() or _uat_now_iso()

    frontend_summary = None
    if data.summary:
        frontend_summary = normalize_report_summary(data.summary.dict(), wave_clean, branch)
        frontend_summary["is_closed"] = True
        if int(frontend_summary.get("label_count") or 0) > 0 and frontend_summary.get("total", 0) <= 0:
            raise HTTPException(
                status_code=409,
                detail="ยังปิดสาขาไม่ได้: พบรายการ LPN แต่ยอดรวมเป็น 0 กรุณารีเฟรชข้อมูลและตรวจคิวส่งก่อนกดปิดอีกครั้ง",
            )

    # The close marker must be durable before the API reports success, so a
    # restart can never lose the fact that this branch was finished.
    summary = frontend_summary or {}
    try:
        append_uat_event_rows("Branch Close Status", [{
            "Event_ID": str(uuid.uuid4()),
            "Wave_Number": wave_clean,
            "Booking_No": str(summary.get("booking") or "").strip().upper(),
            "Branch_Code": branch,
            "Branch_Name": str(summary.get("branch_name") or branch),
            "Status": "CLOSED",
            "M_Count": int(summary.get("m") or 0),
            "Red_Count": int(summary.get("red") or 0),
            "Blue_Count": int(summary.get("blue") or 0),
            "Green_Count": int(summary.get("green") or 0),
            "Black_Count": int(summary.get("black") or 0),
            "Total_Count": int(summary.get("total") or 0),
            "Pallet_Count": int(summary.get("pallet") or 0),
            "Emp_ID": emp_id,
            "Completed_At": completed_at,
            "Created_At": _uat_now_iso(),
        }])
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"บันทึกสถานะปิดสาขายังไม่สำเร็จ: {exc}")

    record_shared_branch_closed(wave_clean, branch, completed_at, emp_id)
    if frontend_summary:
        # The screen totals are authoritative; the report worker writes them next.
        queue_report_summary_snapshots([frontend_summary], delay_seconds=0.0)

    return {
        "status": "success",
        "message": f"ปิดจบงานสาขา {branch} เรียบร้อย ระบบกำลังบันทึกยอดเข้ารายงาน",
        "completed_at": completed_at,
    }

@app.get("/api/member-history-status")
def member_history_status():
    try:
        session = get_sheets_session()
        target = urllib.parse.quote("Member Data!A1:P2", safe="")
        response = session.get(
            f"https://sheets.googleapis.com/v4/spreadsheets/{MEMBER_HISTORY_SPREADSHEET_ID}/values/{target}",
            timeout=30
        )
        response.raise_for_status()
        # เขียนค่า A1 เดิมกลับที่เดิม เพื่อยืนยันสิทธิ์ Editor โดยไม่เปลี่ยนข้อมูลจริง
        first_value = ((response.json().get("values") or [[" วันที่"]])[0] or [" วันที่"])[0]
        verify_target = urllib.parse.quote("Member Data!A1", safe="")
        verify = session.put(
            f"https://sheets.googleapis.com/v4/spreadsheets/{MEMBER_HISTORY_SPREADSHEET_ID}/values/{verify_target}?valueInputOption=RAW",
            json={"values": [[first_value]]}, timeout=30
        )
        verify.raise_for_status()
        return {"status": "ready", "write_back": True}
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Google Sheet ยังเขียนไม่ได้: {exc}")


def query_pending_waves():
    """Latest 50 Waves from Member Data, newest recorded first (no extra Sheet I/O)."""
    parsed_dates = {}
    def history_sort_key(row):
        raw = (str(row.get('date') or '').strip(), str(row.get('time') or '').strip())
        if raw in parsed_dates:
            return parsed_dates[raw]
        try:
            value = datetime.datetime.strptime(
                f"{raw[0]} {raw[1]}",
                "%d/%m/%Y %H:%M",
            )
        except ValueError:
            value = datetime.datetime.min
        parsed_dates[raw] = value
        return value

    # Member Data อาจมี Wave เก่าที่กรอกเลขผิด จึงเรียงตามวัน/เวลาบันทึกจริง
    # และคืนแต่ละ Wave เพียงครั้งเดียว แทนการเรียงจากเลข Wave อย่างเดียว
    # Rank each Wave once instead of sorting every historical branch row.
    # Keep the first row on ties, matching the stable ordering of the old sort.
    latest_by_wave = {}
    for row in load_member_history().values():
        wave = str(row.get("wave") or "").strip()
        if not wave.isdigit():
            continue
        stamp = history_sort_key(row)
        previous = latest_by_wave.get(wave)
        if previous is None or stamp > previous[0]:
            latest_by_wave[wave] = (stamp, row)
    recent_rows = [row for _, row in sorted(latest_by_wave.values(), key=lambda item: item[0], reverse=True)]
    wave_ids = []
    seen = set()
    for row in recent_rows:
        wave = str(row.get("wave") or "").strip()
        if not wave.isdigit() or wave in seen:
            continue
        seen.add(wave)
        wave_ids.append(int(wave))
        if len(wave_ids) >= 50:
            break
    return {
        "success": True,
        "waves": [{"wave_no": f"{wave_id:010d}"} for wave_id in wave_ids],
        "cached": False,
        "source": "Member Data",
    }


def _startup_warm_cache():
    """Free plan: warm every Sheet cache in one background flow so the first request is fast."""
    def warm_source(label, loader):
        try:
            loader()
        except Exception as exc:
            print(f"⚠️ {label} warm-up skipped: {exc}")

    # These independent network reads used to wait behind the entire Member
    # Data download. Bound concurrency to three source downloads on Free.
    source_threads = []
    for label, loader in (("booking-meta", load_booking_wave_sheet_meta),
                          ("pick-dates", load_wave_monitoring_pick_dates)):
        worker = threading.Thread(target=warm_source, args=(label, loader),
                                  daemon=True, name=f"warm-{label}")
        worker.start()
        source_threads.append(worker)
    # 1) Member Data first: every document read depends on it, so loading it here
    #    means a request arriving during warm-up waits once instead of twice.
    try:
        load_member_history()
    except Exception as exc:
        print(f"⚠️ Member Data warm-up skipped: {exc}")

    # 2) Pending waves are derived from the history already in memory (no extra I/O).
    try:
        data = query_pending_waves()
        with pending_waves_cache_lock:
            pending_waves_cache["data"] = data
            pending_waves_cache["expires_at"] = time.time() + PENDING_WAVES_CACHE_TTL_SECONDS
        print(f"✅ Pending waves warm | {len(data.get('waves') or [])} waves")
    except Exception as exc:
        print(f"⚠️ Pending waves warm-up skipped: {exc}")

    # 3) Everything the first Wave/Booking search would otherwise load on demand.
    for label, warm in (
        ("UAT event tabs", ensure_uat_event_sheets),
        ("branch moves", get_booking_branch_assignments),
        ("branch splits", get_booking_branch_splits),
    ):
        try:
            warm()
        except Exception as exc:
            # A cold start must never fail because one Sheet is briefly unreachable.
            print(f"⚠️ {label} warm-up skipped: {exc}")
    for worker in source_threads:
        worker.join()
    print("✅ Startup warm-up complete (Google Sheets only)")


@app.on_event("startup")
async def startup_event():
    """Free plan: answer the health check immediately, then warm Sheet caches in background."""
    ensure_report_sync_worker_started()
    ensure_uat_report_reconcile_started()
    threading.Thread(target=_startup_warm_cache, daemon=True, name="startup-warm").start()

def run_pending_waves_refresh_in_background():
    global is_refreshing_pending_waves
    try:
        data = query_pending_waves()
        with pending_waves_cache_lock:
            pending_waves_cache["data"] = data
            pending_waves_cache["expires_at"] = time.time() + PENDING_WAVES_CACHE_TTL_SECONDS
    except Exception as e:
        print(f"🚨 Background refresh pending waves error: {e}")
    finally:
        with is_refreshing_pending_waves_lock:
            is_refreshing_pending_waves = False

@app.post("/api/reconcile-report")
def trigger_reconcile_report(force: bool = True):
    """Run Delivery Report reconciliation synchronously (safe on Cloud Run)."""
    return reconcile_uat_delivery_report(force=force)


# 🚀 [API] โหลดรายการ Wave
@app.get("/api/pending-waves")
def get_pending_waves(background_tasks: BackgroundTasks, force: bool = False):
    global is_refreshing_pending_waves
    now = time.time()
    with pending_waves_cache_lock:
        cached_data = pending_waves_cache["data"]
        is_fresh = pending_waves_cache["expires_at"] > now

    if cached_data and not force:
        response = {**cached_data, "cached": True, "stale": not is_fresh}
        if not is_fresh:
            should_spawn = False
            with is_refreshing_pending_waves_lock:
                if not is_refreshing_pending_waves:
                    is_refreshing_pending_waves = True
                    should_spawn = True
            if should_spawn:
                background_tasks.add_task(run_pending_waves_refresh_in_background)
        return response

    # Force load or no cache
    with is_refreshing_pending_waves_lock:
        is_refreshing_pending_waves = True
    try:
        data = query_pending_waves()
        with pending_waves_cache_lock:
            pending_waves_cache["data"] = data
            pending_waves_cache["expires_at"] = time.time() + PENDING_WAVES_CACHE_TTL_SECONDS
        return data
    except Exception as e:
        if cached_data:
            return {**cached_data, "cached": True, "stale": True, "error": str(e)}
        return {"success": False, "error": str(e)}
    finally:
        with is_refreshing_pending_waves_lock:
            is_refreshing_pending_waves = False
