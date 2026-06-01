import base64
import json
import os
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv
from groq import Groq
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from MOODLE_BRAIN import MoodleBrain

import ACAD_Sign

DEFAULT_GROQ_MODEL = "llama-3.1-70b-versatile"
DEFAULT_DAYS_AHEAD = 7
DEFAULT_MAX_RESULTS = 10
MAX_RESULTS_LIMIT = 50
INVALID_CHARS = r'[\\/*?:"<>|]'

GOOGLE_SCOPES = [
    "https://www.googleapis.com/auth/calendar.readonly",
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/documents",
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/presentations",
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/contacts.readonly",
    "https://www.googleapis.com/auth/tasks",
]

SYSTEM_PROMPT = (
    "You are a local assistant with tool access. "
    "Use tools to answer questions about Google Calendar, Google Drive, Google Docs, Sheets, Slides, Gmail, Google Contacts, Google Tasks, Moodle, and ACAD Attendance. "
    "For ACAD Attendance: if 'activities' is returned as an empty list [], it means there are no open attendance sessions right now. Tell the user there are no sessions. Do NOT say you lack access. "
    "For Gmail, use search_gmail_messages with include_headers=true to list subject/from/date without showing IDs, then ask which one to open; only call read_gmail_message after the user asks. "
    "When the user asks about 'today', 'yesterday', or 'tomorrow', use those relative terms instead of guessing absolute dates. "
    "If a tool is required, call it instead of guessing. "
    "Call at most one tool per step, then wait for results before calling the next tool. "
    "Use the tool-calling mechanism with valid JSON arguments only; do not output function tags. "
    "Ask follow-up questions when required inputs are missing. "
    "Keep responses short and practical."
)


def _as_rfc3339(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _normalize_rfc3339(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return _as_rfc3339(parsed)
    except ValueError:
        return value


def _coerce_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _coerce_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned in {"true", "1", "yes", "y", "on"}:
            return True
        if cleaned in {"false", "0", "no", "n", "off", ""}:
            return False
    return default


def _ensure_parent_dir(path: str) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)


def _build_drive_query(query: str) -> str:
    query = query.strip()
    if not query:
        return ""

    lowered = query.lower()
    is_advanced = any(
        token in lowered
        for token in [
            "name",
            "mime",
            "fulltext",
            "modifiedtime",
            "trashed",
            " and ",
            " or ",
            " not ",
            "=",
        ]
    )

    if is_advanced:
        return query

    safe_query = query.replace("'", "\\'")
    return f"(name contains '{safe_query}' or fullText contains '{safe_query}') and trashed = false"


def _sanitize_filename(name: str) -> str:
    cleaned = re.sub(INVALID_CHARS, "_", name).strip()
    return cleaned.rstrip(". ")


def _classify_file_path(course_folder: str, module_name: str, file_name: str, is_assignment: bool = False) -> str:
    name_lower = f"{module_name} {file_name}".lower()

    classification_folder = None
    subfolder = None

    if "lab" in name_lower:
        classification_folder = "Lab"
        match = re.search(r"lab\s*(\d+)", name_lower)
        if match:
            subfolder = f"Lab {match.group(1)}"
        else:
            subfolder = _sanitize_filename(module_name)
    elif is_assignment and "group" in name_lower:
        classification_folder = "Group Assignments"
        match = re.search(r"(assignment|ass)\s*(\d+)", name_lower)
        if match:
            subfolder = f"Group Assignment {match.group(2)}"
        else:
            subfolder = _sanitize_filename(module_name)
    elif is_assignment:
        classification_folder = "Individual Assignments"
        match = re.search(r"(assignment|ass)\s*(\d+)", name_lower)
        if match:
            subfolder = f"Individual Assignment {match.group(2)}"
        else:
            subfolder = _sanitize_filename(module_name)
    else:
        classification_folder = "Chapters"
        subfolder = _sanitize_filename(module_name)

    target_dir = os.path.join(course_folder, classification_folder)
    if subfolder:
        target_dir = os.path.join(target_dir, subfolder)

    return target_dir


def _save_raw_course_json(course_id: int, course_contents: List[Dict[str, Any]], output_dir: str) -> str:
    raw_filename = os.path.join(output_dir, f"raw_data_course_{course_id}.json")
    _ensure_parent_dir(raw_filename)
    with open(raw_filename, "w", encoding="utf-8") as handle:
        json.dump(course_contents, handle, indent=4, ensure_ascii=False)
    return raw_filename


def _extract_doc_text(doc: Dict[str, Any], max_chars: int) -> str:
    chunks: List[str] = []
    total = 0
    body = doc.get("body", {}).get("content", [])
    for element in body:
        paragraph = element.get("paragraph")
        if not paragraph:
            continue
        for run in paragraph.get("elements", []):
            text = run.get("textRun", {}).get("content")
            if not text:
                continue
            chunks.append(text)
            total += len(text)
            if max_chars and total >= max_chars:
                return "".join(chunks)[:max_chars]
    return "".join(chunks)


def _extract_slide_text(slide: Dict[str, Any]) -> str:
    chunks: List[str] = []
    for element in slide.get("pageElements", []):
        shape = element.get("shape")
        if not shape:
            continue
        text = shape.get("text", {})
        for text_element in text.get("textElements", []):
            run = text_element.get("textRun", {})
            content = run.get("content")
            if content:
                chunks.append(content)
    return "".join(chunks).strip()


def _decode_base64url(data: Optional[str]) -> str:
    if not data:
        return ""
    try:
        padded = data + "=" * (-len(data) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode("utf-8"))
        return decoded.decode("utf-8", errors="replace")
    except Exception:
        return ""


def _strip_html(text: str) -> str:
    cleaned = re.sub(r"<[^>]+>", " ", text or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _collect_gmail_parts(payload: Dict[str, Any], parts: List[Dict[str, Any]]) -> None:
    if not payload:
        return
    nested = payload.get("parts")
    if nested:
        for part in nested:
            _collect_gmail_parts(part, parts)
        return
    parts.append(payload)


def _extract_gmail_body(payload: Dict[str, Any], max_chars: int) -> str:
    parts: List[Dict[str, Any]] = []
    _collect_gmail_parts(payload, parts)
    text_parts: List[str] = []
    html_parts: List[str] = []
    for part in parts:
        mime_type = (part.get("mimeType") or "").lower()
        decoded = _decode_base64url(part.get("body", {}).get("data"))
        if not decoded:
            continue
        if mime_type.startswith("text/plain"):
            text_parts.append(decoded)
        elif mime_type.startswith("text/html"):
            html_parts.append(decoded)
    if text_parts:
        body = "\n".join(text_parts).strip()
    else:
        body = _strip_html("\n".join(html_parts))
    if max_chars and len(body) > max_chars:
        body = body[:max_chars]
    return body


def _headers_to_dict(headers: List[Dict[str, str]]) -> Dict[str, str]:
    result: Dict[str, str] = {}
    for header in headers or []:
        name = header.get("name")
        value = header.get("value")
        if name and value and name not in result:
            result[name] = value
    return result


def _filter_gmail_headers(headers: Dict[str, str]) -> Dict[str, str]:
    allowed = ["From", "To", "Cc", "Bcc", "Subject", "Date", "Reply-To"]
    filtered = {key: headers[key] for key in allowed if key in headers}
    return filtered if filtered else headers


def _clean_gmail_body(text: str) -> str:
    if not text:
        return ""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")

    def _shorten_url(match: re.Match) -> str:
        url = match.group(0)
        domain_match = re.match(r"https?://([^/\s)]+)", url)
        if domain_match:
            return f"[link:{domain_match.group(1)}]"
        return "[link]"

    cleaned = re.sub(r"https?://[^\s)]+", _shorten_url, cleaned)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\n\s+\n", "\n\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _normalize_gmail_date(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if re.fullmatch(r"\d{4}/\d{2}/\d{2}", cleaned):
        return cleaned
    try:
        parsed = datetime.fromisoformat(cleaned)
        return parsed.date().isoformat().replace("-", "/")
    except ValueError:
        pass
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", cleaned):
        return cleaned.replace("-", "/")
    return cleaned


def _gmail_range_from_label(label: str) -> Optional[tuple[str, str]]:
    bounds = _relative_day_bounds(label)
    if not bounds:
        return None
    start, end = bounds
    start_date = start.date().isoformat().replace("-", "/")
    end_date = end.date().isoformat().replace("-", "/")
    return start_date, end_date


def _gmail_quote(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        return ""
    if any(ch.isspace() for ch in cleaned) or "\"" in cleaned:
        safe = cleaned.replace("\"", "\\\"")
        return f"\"{safe}\""
    return cleaned


def _normalize_gmail_query_dates(query: str) -> str:
    if not query:
        return query

    def _replace_after(match: re.Match) -> str:
        label = match.group(1).lower()
        label_range = _gmail_range_from_label(label)
        if not label_range:
            return match.group(0)
        after, _ = label_range
        return f"after:{after}"

    def _replace_before(match: re.Match) -> str:
        label = match.group(1).lower()
        label_range = _gmail_range_from_label(label)
        if not label_range:
            return match.group(0)
        _, before = label_range
        return f"before:{before}"

    updated = re.sub(r"\bafter:(today|yesterday|tomorrow)\b", _replace_after, query, flags=re.IGNORECASE)
    updated = re.sub(r"\bbefore:(today|yesterday|tomorrow)\b", _replace_before, updated, flags=re.IGNORECASE)

    if re.search(r"\bafter:\d{4}/\d{2}/\d{2}\b", updated) and "before:" not in updated:
        match = re.search(r"\bafter:(\d{4}/\d{2}/\d{2})\b", updated)
        if match:
            after_date = match.group(1)
            label_range = _gmail_range_from_label("today")
            if label_range and label_range[0] == after_date:
                updated = f"{updated} before:{label_range[1]}"
    return updated


def _build_gmail_query(params: Dict[str, Any]) -> str:
    base = (params.get("query") or "").strip()
    if base.lower() == "inbox":
        base = "in:inbox"
    elif base.lower() in {"today", "yesterday", "tomorrow"}:
        base = f"after:{base.lower()}"
    from_addr = (params.get("from") or "").strip()
    subject = (params.get("subject") or "").strip()
    after_raw = (params.get("after") or "").strip()
    before_raw = (params.get("before") or "").strip()
    after = _normalize_gmail_date(after_raw) if after_raw else None
    before = _normalize_gmail_date(before_raw) if before_raw else None

    if after_raw and not before_raw:
        label_range = _gmail_range_from_label(after_raw)
        if label_range:
            after, before = label_range
    if before_raw and not after_raw:
        label_range = _gmail_range_from_label(before_raw)
        if label_range:
            after, before = label_range

    parts: List[str] = []
    if base:
        parts.append(base)
    if from_addr:
        parts.append(f"from:{_gmail_quote(from_addr)}")
    if subject:
        parts.append(f"subject:{_gmail_quote(subject)}")
    if after:
        parts.append(f"after:{after}")
    if before:
        parts.append(f"before:{before}")
    query = " ".join(parts).strip()
    return _normalize_gmail_query_dates(query)


def _calendar_time_payload(value: str, tz: Optional[str]) -> Dict[str, str]:
    value = (value or "").strip()
    if not value:
        return {}
    if len(value) == 10 and value[4] == "-" and value[7] == "-":
        return {"date": value}

    normalized = _normalize_rfc3339(value) or value
    payload = {"dateTime": normalized}
    if tz:
        payload["timeZone"] = tz
    return payload


def _relative_day_bounds(label: str) -> Optional[tuple[datetime, datetime]]:
    if not label:
        return None

    key = label.strip().lower()
    now = datetime.now().astimezone()
    start_today = now.replace(hour=0, minute=0, second=0, microsecond=0)

    if key == "today":
        start = start_today
        end = start_today + timedelta(days=1)
        return start, end
    if key == "tomorrow":
        start = start_today + timedelta(days=1)
        end = start + timedelta(days=1)
        return start, end
    if key == "yesterday":
        start = start_today - timedelta(days=1)
        end = start_today
        return start, end

    return None


def _to_utc_iso(dt_value: datetime) -> str:
    return dt_value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _drive_time_range(time_filter: Optional[str]) -> Dict[str, Optional[str]]:
    if not time_filter:
        return {"after": None, "before": None}

    now = datetime.now().astimezone()
    start_of_today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    tf = time_filter.strip().lower()

    if tf == "today":
        return {"after": _to_utc_iso(start_of_today), "before": _to_utc_iso(now)}
    if tf == "yesterday":
        start = start_of_today - timedelta(days=1)
        end = start_of_today
        return {"after": _to_utc_iso(start), "before": _to_utc_iso(end)}
    if tf in {"past_week", "last_week"}:
        start = now - timedelta(days=7)
        return {"after": _to_utc_iso(start), "before": _to_utc_iso(now)}
    if tf in {"past_month", "last_month"}:
        start = now - timedelta(days=30)
        return {"after": _to_utc_iso(start), "before": _to_utc_iso(now)}

    return {"after": None, "before": None}


def _drive_mime_from_type(file_type: Optional[str]) -> Optional[str]:
    if not file_type:
        return None
    key = file_type.strip().lower()
    return {
        "doc": "application/vnd.google-apps.document",
        "sheet": "application/vnd.google-apps.spreadsheet",
        "slides": "application/vnd.google-apps.presentation",
        "folder": "application/vnd.google-apps.folder",
    }.get(key)


def _resolve_id(value: Optional[str], fallback: Optional[str]) -> Optional[str]:
    if not value:
        return fallback
    cleaned = value.strip()
    lowered = cleaned.lower()
    if lowered in {
        "example_sheet_id",
        "example_doc_id",
        "example_presentation_id",
        "sheet_id",
        "doc_id",
        "presentation_id",
        "spreadsheet_id",
        "document_id",
    }:
        return fallback
    return cleaned


def _auth_details(creds: Optional[Credentials]) -> Dict[str, Any]:
    if not creds:
        return {"has_creds": False}
    expiry = None
    if getattr(creds, "expiry", None):
        try:
            expiry = creds.expiry.isoformat()
        except Exception:
            expiry = str(creds.expiry)
    try:
        scopes_count = len(creds.scopes or [])
    except Exception:
        scopes_count = None
    return {
        "has_creds": True,
        "has_refresh_token": bool(creds.refresh_token),
        "expiry": expiry,
        "scopes_count": scopes_count,
    }


def _auth_debug(message: str, details: Dict[str, Any]) -> None:
    if os.getenv("DEBUG_AUTH", "0") != "1":
        return
    print(f"[AUTH] {message}")
    try:
        print(json.dumps(details, indent=2))
    except TypeError:
        print(details)


class ToolContext:
    def __init__(self) -> None:
        base_dir = os.path.dirname(os.path.abspath(__file__))
        self.google_client_secrets = os.getenv(
            "GOOGLE_CLIENT_SECRETS", os.path.join(base_dir, "client_secret.json")
        )
        self.google_token_path = os.getenv(
            "GOOGLE_TOKEN_PATH", os.path.join(base_dir, ".tokens", "google_token.json")
        )
        self.moodle_username = os.getenv("MOODLE_USERNAME")
        self.moodle_password = os.getenv("MOODLE_PASSWORD")
        self.moodle_base_url = os.getenv("MOODLE_BASE_URL", "https://l.xmu.edu.my")
        self.acad_username = os.getenv("ACAD_USERNAME") or self.moodle_username
        self.acad_password = os.getenv("ACAD_PASSWORD") or self.moodle_password

        self._google_creds: Optional[Credentials] = None
        self._calendar_service = None
        self._drive_service = None
        self._docs_service = None
        self._sheets_service = None
        self._slides_service = None
        self._gmail_service = None
        self._people_service = None
        self._tasks_service = None
        self._moodle: Optional[MoodleBrain] = None
        self._moodle_authenticated = False

        self.last_drive_file_id: Optional[str] = None
        self.last_doc_id: Optional[str] = None
        self.last_sheet_id: Optional[str] = None
        self.last_slides_id: Optional[str] = None
        self.last_calendar_event_id: Optional[str] = None
        self.last_gmail_message_id: Optional[str] = None
        self.last_gmail_draft_id: Optional[str] = None
        self.last_tasklist_id: Optional[str] = None
        self.last_task_id: Optional[str] = None

    def get_google_creds(self) -> Credentials:
        _auth_debug(
            "token_path",
            {"token_path": self.google_token_path, "exists": os.path.exists(self.google_token_path)},
        )
        if self._google_creds and self._google_creds.valid:
            return self._google_creds

        if os.path.exists(self.google_token_path):
            self._google_creds = Credentials.from_authorized_user_file(
                self.google_token_path, GOOGLE_SCOPES
            )
            _auth_debug("token_loaded", _auth_details(self._google_creds))

        if self._google_creds and self._google_creds.expired and self._google_creds.refresh_token:
            self._google_creds.refresh(Request())
            _auth_debug("token_refreshed", _auth_details(self._google_creds))
        elif not self._google_creds or not self._google_creds.valid:
            if not os.path.exists(self.google_client_secrets):
                raise FileNotFoundError(
                    f"Google client secrets not found at {self.google_client_secrets}"
                )
            flow = InstalledAppFlow.from_client_secrets_file(
                self.google_client_secrets, GOOGLE_SCOPES
            )
            self._google_creds = flow.run_local_server(port=0)
            _auth_debug("token_created", _auth_details(self._google_creds))

        _ensure_parent_dir(self.google_token_path)
        with open(self.google_token_path, "w", encoding="utf-8") as token_file:
            token_file.write(self._google_creds.to_json())
        _auth_debug("token_saved", {"token_path": self.google_token_path})

        return self._google_creds

    def get_calendar_service(self):
        if self._calendar_service is None:
            creds = self.get_google_creds()
            self._calendar_service = build(
                "calendar", "v3", credentials=creds, cache_discovery=False
            )
        return self._calendar_service

    def get_drive_service(self):
        if self._drive_service is None:
            creds = self.get_google_creds()
            self._drive_service = build(
                "drive", "v3", credentials=creds, cache_discovery=False
            )
        return self._drive_service

    def get_docs_service(self):
        if self._docs_service is None:
            creds = self.get_google_creds()
            self._docs_service = build(
                "docs", "v1", credentials=creds, cache_discovery=False
            )
        return self._docs_service

    def get_sheets_service(self):
        if self._sheets_service is None:
            creds = self.get_google_creds()
            self._sheets_service = build(
                "sheets", "v4", credentials=creds, cache_discovery=False
            )
        return self._sheets_service

    def get_slides_service(self):
        if self._slides_service is None:
            creds = self.get_google_creds()
            self._slides_service = build(
                "slides", "v1", credentials=creds, cache_discovery=False
            )
        return self._slides_service

    def get_gmail_service(self):
        if self._gmail_service is None:
            creds = self.get_google_creds()
            self._gmail_service = build("gmail", "v1", credentials=creds, cache_discovery=False)
        return self._gmail_service

    def get_people_service(self):
        if self._people_service is None:
            creds = self.get_google_creds()
            self._people_service = build("people", "v1", credentials=creds, cache_discovery=False)
        return self._people_service

    def get_tasks_service(self):
        if self._tasks_service is None:
            creds = self.get_google_creds()
            self._tasks_service = build("tasks", "v1", credentials=creds, cache_discovery=False)
        return self._tasks_service

    def get_moodle(self) -> MoodleBrain:
        if not self.moodle_username or not self.moodle_password:
            raise ValueError("Missing MOODLE_USERNAME or MOODLE_PASSWORD in .env")
        if self._moodle is None:
            self._moodle = MoodleBrain(
                self.moodle_username,
                self.moodle_password,
                base_url=self.moodle_base_url,
            )
        if not self._moodle_authenticated:
            if not self._moodle.authenticate():
                raise RuntimeError("Moodle authentication failed")
            self._moodle_authenticated = True
        return self._moodle


def tool_get_calendar_events(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    days_ahead = _coerce_int(params.get("days_ahead"), DEFAULT_DAYS_AHEAD)
    max_results = _coerce_int(params.get("max_results"), DEFAULT_MAX_RESULTS)
    max_results = min(max_results, MAX_RESULTS_LIMIT)

    raw_time_min = (params.get("time_min") or "").strip()
    raw_time_max = (params.get("time_max") or "").strip()
    relative_bounds = _relative_day_bounds(raw_time_min)

    time_min = _normalize_rfc3339(raw_time_min) if raw_time_min else None
    time_max = _normalize_rfc3339(raw_time_max) if raw_time_max else None

    if relative_bounds and not raw_time_max:
        time_min = _as_rfc3339(relative_bounds[0])
        time_max = _as_rfc3339(relative_bounds[1])
    else:
        now = datetime.now(timezone.utc)
        if not time_min:
            time_min = _as_rfc3339(now)
        if not time_max:
            time_max = _as_rfc3339(now + timedelta(days=days_ahead))

    service = ctx.get_calendar_service()
    events_result = (
        service.events()
        .list(
            calendarId="primary",
            timeMin=time_min,
            timeMax=time_max,
            maxResults=max_results,
            singleEvents=True,
            orderBy="startTime",
        )
        .execute()
    )

    items = events_result.get("items", [])
    events = []
    for event in items:
        start = event.get("start", {})
        end = event.get("end", {})
        events.append(
            {
                "summary": event.get("summary", "(No title)"),
                "start": start.get("dateTime") or start.get("date"),
                "end": end.get("dateTime") or end.get("date"),
                "location": event.get("location"),
                "htmlLink": event.get("htmlLink"),
            }
        )

    return {
        "time_min": time_min,
        "time_max": time_max,
        "count": len(events),
        "events": events,
    }


def tool_create_calendar_event(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    summary = (params.get("summary") or "").strip()
    start_time = (params.get("start_time") or "").strip()
    end_time = (params.get("end_time") or "").strip()
    if not summary or not start_time or not end_time:
        return {"error": "summary, start_time, and end_time are required"}

    calendar_id = (params.get("calendar_id") or "primary").strip()
    tz = params.get("time_zone")
    body = {
        "summary": summary,
        "description": params.get("description"),
        "location": params.get("location"),
        "start": _calendar_time_payload(start_time, tz),
        "end": _calendar_time_payload(end_time, tz),
    }

    service = ctx.get_calendar_service()
    event = service.events().insert(calendarId=calendar_id, body=body).execute()
    ctx.last_calendar_event_id = event.get("id")

    return {
        "id": event.get("id"),
        "summary": event.get("summary"),
        "htmlLink": event.get("htmlLink"),
        "start": event.get("start"),
        "end": event.get("end"),
    }


def tool_delete_calendar_event(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    event_id = _resolve_id(params.get("event_id"), ctx.last_calendar_event_id)
    if not event_id:
        return {"error": "event_id is required"}
    calendar_id = (params.get("calendar_id") or "primary").strip()

    service = ctx.get_calendar_service()
    service.events().delete(calendarId=calendar_id, eventId=event_id).execute()
    return {"deleted": True, "event_id": event_id}


def tool_search_drive_files(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    query = params.get("query", "")
    page_size = _coerce_int(params.get("page_size"), DEFAULT_MAX_RESULTS)
    page_size = min(page_size, MAX_RESULTS_LIMIT)

    file_type = params.get("file_type")
    mime_type = params.get("mime_type") or _drive_mime_from_type(file_type)
    time_filter = params.get("time_filter")
    modified_after = params.get("modified_after")
    modified_before = params.get("modified_before")
    order_by = (params.get("order_by") or "modifiedTime desc").strip()

    q = _build_drive_query(query) if query.strip() else "trashed = false"

    filters = []
    if mime_type:
        filters.append(f"mimeType = '{mime_type}'")

    range_filter = _drive_time_range(time_filter)
    after_value = _normalize_rfc3339(modified_after) or range_filter["after"]
    before_value = _normalize_rfc3339(modified_before) or range_filter["before"]
    if after_value:
        filters.append(f"modifiedTime >= '{after_value}'")
    if before_value:
        filters.append(f"modifiedTime <= '{before_value}'")

    if filters:
        q = " and ".join([q] + filters)

    if not q:
        return {"error": "query or filters are required"}

    service = ctx.get_drive_service()
    results = (
        service.files()
        .list(
            q=q,
            pageSize=page_size,
            orderBy=order_by,
            fields="files(id, name, mimeType, modifiedTime, size, webViewLink)",
        )
        .execute()
    )

    files = results.get("files", [])
    return {"query": q, "count": len(files), "files": files}


def tool_create_drive_file(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    name = (params.get("name") or "").strip()
    file_type = (params.get("file_type") or "").strip().lower()
    if not name or not file_type:
        return {"error": "name and file_type are required"}

    mime_types = {
        "doc": "application/vnd.google-apps.document",
        "sheet": "application/vnd.google-apps.spreadsheet",
        "slides": "application/vnd.google-apps.presentation",
        "folder": "application/vnd.google-apps.folder",
    }
    mime_type = mime_types.get(file_type)
    if not mime_type:
        return {"error": "file_type must be doc, sheet, slides, or folder"}

    parents = params.get("parent_id")
    body: Dict[str, Any] = {"name": name, "mimeType": mime_type}
    if parents:
        body["parents"] = [parents]

    service = ctx.get_drive_service()
    created = (
        service.files()
        .create(body=body, fields="id, name, mimeType, webViewLink")
        .execute()
    )
    file_id = created.get("id")
    ctx.last_drive_file_id = file_id
    if file_type == "doc":
        ctx.last_doc_id = file_id
    elif file_type == "sheet":
        ctx.last_sheet_id = file_id
    elif file_type == "slides":
        ctx.last_slides_id = file_id
    return created


def tool_read_doc(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    document_id = _resolve_id(params.get("document_id"), ctx.last_doc_id)
    max_chars = _coerce_int(params.get("max_chars"), 4000)
    if not document_id:
        return {"error": "document_id is required"}

    service = ctx.get_docs_service()
    doc = service.documents().get(documentId=document_id).execute()
    text = _extract_doc_text(doc, max_chars)
    return {"document_id": document_id, "title": doc.get("title"), "text": text}


def tool_update_doc(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    document_id = _resolve_id(params.get("document_id"), ctx.last_doc_id)
    text = params.get("text")
    if not document_id or text is None:
        return {"error": "document_id and text are required"}

    service = ctx.get_docs_service()
    doc = service.documents().get(documentId=document_id).execute()
    body = doc.get("body", {}).get("content", [])
    end_index = body[-1].get("endIndex", 1) if body else 1
    insert_index = max(1, end_index - 1)

    requests = [
        {
            "insertText": {
                "location": {"index": insert_index},
                "text": str(text),
            }
        }
    ]

    response = (
        service.documents()
        .batchUpdate(documentId=document_id, body={"requests": requests})
        .execute()
    )
    return {"document_id": document_id, "updated": True, "reply": response.get("replies", [])}


def tool_read_sheet(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    spreadsheet_id = _resolve_id(params.get("spreadsheet_id"), ctx.last_sheet_id)
    range_name = (params.get("range") or "").strip()
    if not spreadsheet_id or not range_name:
        return {"error": "spreadsheet_id and range are required"}

    service = ctx.get_sheets_service()
    result = (
        service.spreadsheets()
        .values()
        .get(spreadsheetId=spreadsheet_id, range=range_name)
        .execute()
    )
    return {
        "spreadsheet_id": spreadsheet_id,
        "range": result.get("range"),
        "values": result.get("values", []),
    }


def tool_update_sheet(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    spreadsheet_id = _resolve_id(params.get("spreadsheet_id"), ctx.last_sheet_id)
    range_name = (params.get("range") or "").strip()
    values = params.get("values")
    if not spreadsheet_id or not range_name or values is None:
        return {"error": "spreadsheet_id, range, and values are required"}
    if not isinstance(values, list):
        return {"error": "values must be a 2D array"}

    service = ctx.get_sheets_service()
    result = (
        service.spreadsheets()
        .values()
        .update(
            spreadsheetId=spreadsheet_id,
            range=range_name,
            valueInputOption="USER_ENTERED",
            body={"values": values},
        )
        .execute()
    )
    return {
        "spreadsheet_id": spreadsheet_id,
        "updated_range": result.get("updatedRange"),
        "updated_cells": result.get("updatedCells"),
    }


def tool_read_slides(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    presentation_id = _resolve_id(params.get("presentation_id"), ctx.last_slides_id)
    include_images = bool(params.get("include_images", False))
    max_slides = _coerce_int(params.get("max_slides"), 10)
    max_slides = min(max_slides, 50)
    if not presentation_id:
        return {"error": "presentation_id is required"}

    service = ctx.get_slides_service()
    presentation = service.presentations().get(presentationId=presentation_id).execute()
    slides = presentation.get("slides", [])[:max_slides]

    slide_data = []
    for slide in slides:
        slide_id = slide.get("objectId")
        entry: Dict[str, Any] = {
            "slide_id": slide_id,
            "text": _extract_slide_text(slide),
        }
        if include_images and slide_id:
            try:
                thumb = (
                    service.presentations()
                    .pages()
                    .getThumbnail(
                        presentationId=presentation_id,
                        pageObjectId=slide_id,
                        thumbnailProperties={
                            "mimeType": "PNG",
                            "thumbnailSize": "LARGE",
                        },
                    )
                    .execute()
                )
                entry["thumbnail_url"] = thumb.get("contentUrl")
            except Exception as exc:
                entry["thumbnail_error"] = str(exc)
        slide_data.append(entry)

    return {
        "presentation_id": presentation_id,
        "title": presentation.get("title"),
        "slides": slide_data,
    }


def tool_update_slides(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    presentation_id = _resolve_id(params.get("presentation_id"), ctx.last_slides_id)
    text = params.get("text")
    slide_id = (params.get("slide_id") or "").strip()
    if not presentation_id or text is None:
        return {"error": "presentation_id and text are required"}

    service = ctx.get_slides_service()
    if not slide_id:
        presentation = service.presentations().get(presentationId=presentation_id).execute()
        slides = presentation.get("slides", [])
        if not slides:
            return {"error": "presentation has no slides"}
        slide_id = slides[0].get("objectId", "")

    shape_id = f"textbox_{int(datetime.now(timezone.utc).timestamp())}"
    requests = [
        {
            "createShape": {
                "objectId": shape_id,
                "shapeType": "TEXT_BOX",
                "elementProperties": {
                    "pageObjectId": slide_id,
                    "size": {
                        "height": {"magnitude": 80, "unit": "PT"},
                        "width": {"magnitude": 400, "unit": "PT"},
                    },
                    "transform": {
                        "scaleX": 1,
                        "scaleY": 1,
                        "translateX": 50,
                        "translateY": 50,
                        "unit": "PT",
                    },
                },
            }
        },
        {
            "insertText": {
                "objectId": shape_id,
                "insertionIndex": 0,
                "text": str(text),
            }
        },
    ]

    response = (
        service.presentations()
        .batchUpdate(presentationId=presentation_id, body={"requests": requests})
        .execute()
    )
    return {
        "presentation_id": presentation_id,
        "slide_id": slide_id,
        "shape_id": shape_id,
        "updated": True,
        "reply": response.get("replies", []),
    }


def tool_search_gmail_messages(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    query = _build_gmail_query(params)
    max_results = _coerce_int(params.get("max_results"), DEFAULT_MAX_RESULTS)
    max_results = min(max_results, MAX_RESULTS_LIMIT)
    page_token = (params.get("page_token") or "").strip()
    include_headers = _coerce_bool(params.get("include_headers"), False)

    service = ctx.get_gmail_service()
    request_kwargs: Dict[str, Any] = {
        "userId": "me",
        "q": query or None,
        "maxResults": max_results,
    }
    if page_token:
        request_kwargs["pageToken"] = page_token
    request = service.users().messages().list(**request_kwargs)
    results = request.execute()

    messages = [
        {"id": item.get("id"), "thread_id": item.get("threadId")}
        for item in results.get("messages", [])
    ]
    count_estimate = results.get("resultSizeEstimate")
    if count_estimate is None:
        count_estimate = len(messages)

    if messages:
        ctx.last_gmail_message_id = messages[0].get("id")

    if not include_headers:
        return {
            "query": query,
            "count_estimate": count_estimate,
            "returned_count": len(messages),
            "messages": messages,
            "next_page_token": results.get("nextPageToken"),
        }

    summaries = []
    for item in messages:
        msg = (
            service.users()
            .messages()
            .get(
                userId="me",
                id=item.get("id"),
                format="metadata",
                metadataHeaders=["Subject", "From", "Date"],
            )
            .execute()
        )
        headers = _headers_to_dict(msg.get("payload", {}).get("headers", []))
        summaries.append(
            {
                "id": msg.get("id"),
                "thread_id": msg.get("threadId"),
                "subject": headers.get("Subject"),
                "from": headers.get("From"),
                "date": headers.get("Date"),
            }
        )

    return {
        "query": query,
        "count_estimate": count_estimate,
        "returned_count": len(summaries),
        "messages": summaries,
        "next_page_token": results.get("nextPageToken"),
    }


def tool_read_gmail_message(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    message_id = _resolve_id(params.get("message_id"), ctx.last_gmail_message_id)
    max_chars = _coerce_int(params.get("max_chars"), 4000)
    if not message_id:
        return {"error": "message_id is required"}

    service = ctx.get_gmail_service()
    message = (
        service.users()
        .messages()
        .get(userId="me", id=message_id, format="full")
        .execute()
    )

    payload = message.get("payload", {})
    headers = _headers_to_dict(payload.get("headers", []))
    body = _extract_gmail_body(payload, max_chars)
    if not body:
        body = message.get("snippet", "")
        if max_chars and len(body) > max_chars:
            body = body[:max_chars]

    ctx.last_gmail_message_id = message_id
    return {
        "id": message_id,
        "thread_id": message.get("threadId"),
        "headers": headers,
        "body": body,
    }


def tool_create_gmail_draft(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    to_addr = (params.get("to") or "").strip()
    subject = (params.get("subject") or "").strip()
    body = params.get("body")
    if not to_addr or body is None:
        return {"error": "to and body are required"}

    message = EmailMessage()
    message["To"] = to_addr
    if subject:
        message["Subject"] = subject
    cc = (params.get("cc") or "").strip()
    bcc = (params.get("bcc") or "").strip()
    if cc:
        message["Cc"] = cc
    if bcc:
        message["Bcc"] = bcc
    message.set_content(str(body))

    raw = base64.urlsafe_b64encode(message.as_bytes()).decode("utf-8")
    service = ctx.get_gmail_service()
    draft = (
        service.users()
        .drafts()
        .create(userId="me", body={"message": {"raw": raw}})
        .execute()
    )

    ctx.last_gmail_draft_id = draft.get("id")
    message_obj = draft.get("message", {})
    if message_obj.get("id"):
        ctx.last_gmail_message_id = message_obj.get("id")

    return {
        "draft_id": draft.get("id"),
        "message_id": message_obj.get("id"),
        "thread_id": message_obj.get("threadId"),
    }


def tool_send_gmail_message(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    confirm = bool(params.get("confirm", False))
    if not confirm:
        return {
            "error": "confirmation_required",
            "message": "Set confirm=true to send the email.",
        }

    draft_id = _resolve_id(params.get("draft_id"), ctx.last_gmail_draft_id)
    raw = params.get("raw")
    if not draft_id and not raw:
        return {"error": "draft_id or raw is required"}

    service = ctx.get_gmail_service()
    if draft_id:
        sent = service.users().drafts().send(userId="me", body={"id": draft_id}).execute()
    else:
        sent = service.users().messages().send(userId="me", body={"raw": raw}).execute()

    ctx.last_gmail_message_id = sent.get("id")
    return {
        "sent": True,
        "id": sent.get("id"),
        "thread_id": sent.get("threadId"),
        "label_ids": sent.get("labelIds", []),
    }


def _format_person(person: Dict[str, Any]) -> Dict[str, Any]:
    names = person.get("names", [])
    emails = person.get("emailAddresses", [])
    phones = person.get("phoneNumbers", [])
    return {
        "resource_name": person.get("resourceName"),
        "display_name": names[0].get("displayName") if names else None,
        "emails": [entry.get("value") for entry in emails if entry.get("value")],
        "phones": [entry.get("value") for entry in phones if entry.get("value")],
    }


def tool_search_contacts(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    query = (params.get("query") or "").strip()
    if not query:
        return {"error": "query is required"}

    max_results = _coerce_int(params.get("max_results"), DEFAULT_MAX_RESULTS)
    max_results = min(max_results, MAX_RESULTS_LIMIT)

    service = ctx.get_people_service()
    response = (
        service.people()
        .searchContacts(
            query=query,
            readMask="names,emailAddresses,phoneNumbers",
            pageSize=max_results,
        )
        .execute()
    )

    contacts = [
        _format_person(item.get("person", {})) for item in response.get("results", [])
    ]

    return {
        "query": query,
        "count": len(contacts),
        "contacts": contacts,
        "next_page_token": response.get("nextPageToken"),
    }


def tool_get_contact(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    resource_name = (params.get("resource_name") or "").strip()
    if not resource_name:
        return {"error": "resource_name is required"}

    service = ctx.get_people_service()
    person = (
        service.people()
        .get(resourceName=resource_name, personFields="names,emailAddresses,phoneNumbers")
        .execute()
    )
    return _format_person(person)


def _resolve_tasklist_id(
    tasklist_id: Optional[str],
    ctx: ToolContext,
    service,
) -> Optional[str]:
    if tasklist_id:
        return tasklist_id.strip()
    if ctx.last_tasklist_id:
        return ctx.last_tasklist_id
    results = service.tasklists().list(maxResults=1).execute()
    items = results.get("items", [])
    if items:
        ctx.last_tasklist_id = items[0].get("id")
        return ctx.last_tasklist_id
    return None


def _format_task(task: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": task.get("id"),
        "title": task.get("title"),
        "status": task.get("status"),
        "notes": task.get("notes"),
        "due": task.get("due"),
        "completed": task.get("completed"),
        "updated": task.get("updated"),
    }


def tool_list_tasklists(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    max_results = _coerce_int(params.get("max_results"), DEFAULT_MAX_RESULTS)
    max_results = min(max_results, MAX_RESULTS_LIMIT)

    service = ctx.get_tasks_service()
    response = service.tasklists().list(maxResults=max_results).execute()
    items = response.get("items", [])
    if items:
        ctx.last_tasklist_id = items[0].get("id")

    tasklists = [
        {"id": item.get("id"), "title": item.get("title")}
        for item in items
    ]
    return {
        "count": len(tasklists),
        "tasklists": tasklists,
        "next_page_token": response.get("nextPageToken"),
    }


def tool_create_tasklist(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    title = (params.get("title") or "").strip()
    if not title:
        return {"error": "title is required"}

    service = ctx.get_tasks_service()
    created = service.tasklists().insert(body={"title": title}).execute()
    ctx.last_tasklist_id = created.get("id")
    return {"id": created.get("id"), "title": created.get("title")}


def tool_list_tasks(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    max_results = _coerce_int(params.get("max_results"), DEFAULT_MAX_RESULTS)
    max_results = min(max_results, MAX_RESULTS_LIMIT)
    show_completed = bool(params.get("show_completed", False))
    show_deleted = bool(params.get("show_deleted", False))
    show_hidden = bool(params.get("show_hidden", False))
    due_min = _normalize_rfc3339(params.get("due_min"))
    due_max = _normalize_rfc3339(params.get("due_max"))

    service = ctx.get_tasks_service()
    tasklist_id = _resolve_tasklist_id(params.get("tasklist_id"), ctx, service)
    if not tasklist_id:
        return {"error": "tasklist_id is required"}

    request_kwargs: Dict[str, Any] = {
        "tasklist": tasklist_id,
        "maxResults": max_results,
        "showCompleted": show_completed,
        "showDeleted": show_deleted,
        "showHidden": show_hidden,
    }
    if due_min:
        request_kwargs["dueMin"] = due_min
    if due_max:
        request_kwargs["dueMax"] = due_max

    response = service.tasks().list(**request_kwargs).execute()
    tasks = [_format_task(task) for task in response.get("items", [])]
    ctx.last_tasklist_id = tasklist_id
    if tasks:
        ctx.last_task_id = tasks[0].get("id")
    return {
        "tasklist_id": tasklist_id,
        "count": len(tasks),
        "tasks": tasks,
        "next_page_token": response.get("nextPageToken"),
    }


def tool_create_task(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    title = (params.get("title") or "").strip()
    if not title:
        return {"error": "title is required"}

    service = ctx.get_tasks_service()
    tasklist_id = _resolve_tasklist_id(params.get("tasklist_id"), ctx, service)
    if not tasklist_id:
        return {"error": "tasklist_id is required"}

    due = _normalize_rfc3339(params.get("due"))
    body: Dict[str, Any] = {"title": title}
    if params.get("notes") is not None:
        body["notes"] = str(params.get("notes"))
    if due:
        body["due"] = due

    created = service.tasks().insert(tasklist=tasklist_id, body=body).execute()
    ctx.last_tasklist_id = tasklist_id
    ctx.last_task_id = created.get("id")
    return _format_task(created)


def tool_update_task(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    task_id = _resolve_id(params.get("task_id"), ctx.last_task_id)
    if not task_id:
        return {"error": "task_id is required"}

    service = ctx.get_tasks_service()
    tasklist_id = _resolve_tasklist_id(params.get("tasklist_id"), ctx, service)
    if not tasklist_id:
        return {"error": "tasklist_id is required"}

    body: Dict[str, Any] = {}
    if params.get("title") is not None:
        body["title"] = str(params.get("title"))
    if params.get("notes") is not None:
        body["notes"] = str(params.get("notes"))
    if params.get("status") is not None:
        body["status"] = str(params.get("status"))
    due = _normalize_rfc3339(params.get("due"))
    if due:
        body["due"] = due
    if body.get("status") == "completed" and not body.get("completed"):
        body["completed"] = _as_rfc3339(datetime.now(timezone.utc))

    if not body:
        return {"error": "No fields provided to update"}

    updated = (
        service.tasks()
        .patch(tasklist=tasklist_id, task=task_id, body=body)
        .execute()
    )
    ctx.last_tasklist_id = tasklist_id
    ctx.last_task_id = task_id
    return _format_task(updated)


def tool_complete_task(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    task_id = _resolve_id(params.get("task_id"), ctx.last_task_id)
    if not task_id:
        return {"error": "task_id is required"}

    service = ctx.get_tasks_service()
    tasklist_id = _resolve_tasklist_id(params.get("tasklist_id"), ctx, service)
    if not tasklist_id:
        return {"error": "tasklist_id is required"}

    body = {
        "status": "completed",
        "completed": _as_rfc3339(datetime.now(timezone.utc)),
    }
    updated = (
        service.tasks()
        .patch(tasklist=tasklist_id, task=task_id, body=body)
        .execute()
    )
    ctx.last_tasklist_id = tasklist_id
    ctx.last_task_id = task_id
    return _format_task(updated)


def tool_delete_task(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    task_id = _resolve_id(params.get("task_id"), ctx.last_task_id)
    if not task_id:
        return {"error": "task_id is required"}

    service = ctx.get_tasks_service()
    tasklist_id = _resolve_tasklist_id(params.get("tasklist_id"), ctx, service)
    if not tasklist_id:
        return {"error": "tasklist_id is required"}

    service.tasks().delete(tasklist=tasklist_id, task=task_id).execute()
    return {"deleted": True, "task_id": task_id, "tasklist_id": tasklist_id}


def tool_list_moodle_courses(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    semester_code = (params.get("semester_code") or "").strip()
    if not semester_code:
        return {"error": "semester_code is required"}

    brain = ctx.get_moodle()
    courses = brain.fetch_courses_for_semester(semester_code)
    course_list = [
        {"id": course.get("id"), "name": course.get("fullname")} for course in courses
    ]
    return {
        "semester_code": semester_code,
        "count": len(course_list),
        "courses": course_list,
    }


def tool_get_moodle_assignments(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    semester_code = (params.get("semester_code") or "").strip()
    if not semester_code:
        return {"error": "semester_code is required"}

    brain = ctx.get_moodle()
    courses = brain.fetch_courses_for_semester(semester_code)
    if not courses:
        return {"semester_code": semester_code, "count": 0, "assignments": []}

    course_ids = [course.get("id") for course in courses if course.get("id")]
    assignments = brain.fetch_upcoming_assignments(course_ids)

    formatted = [
        {"course": course_name, "task": task_name, "due": due_date}
        for course_name, task_name, due_date in assignments
    ]

    return {
        "semester_code": semester_code,
        "count": len(formatted),
        "assignments": formatted,
    }


def _summarize_course_contents(
    contents: List[Dict[str, Any]],
    include_files: bool,
    include_urls: bool,
    include_hidden: bool,
    max_modules: int,
    max_files: int,
) -> Dict[str, Any]:
    section_entries = []
    module_total = 0
    file_total = 0

    for section in contents:
        section_name = section.get("name", "General")
        section_visible = section.get("visible", 1)
        if not include_hidden and section_visible == 0:
            continue

        modules = section.get("modules", [])
        section_module_count = 0
        section_file_count = 0
        module_entries = []

        for mod in modules:
            mod_name = mod.get("name", "Unknown Module")
            mod_type = mod.get("modname")
            is_mod_visible = mod.get("visible", 1)
            is_user_visible = mod.get("uservisible", True)
            is_hidden = (is_mod_visible == 0) or (not is_user_visible) or (section_visible == 0)
            if not include_hidden and is_hidden:
                continue

            files = [
                file_obj
                for file_obj in mod.get("contents", [])
                if file_obj.get("type") == "file"
            ]

            section_module_count += 1
            module_total += 1
            section_file_count += len(files)
            file_total += len(files)

            if len(module_entries) < max_modules:
                entry: Dict[str, Any] = {
                    "name": mod_name,
                    "type": mod_type,
                    "visible": not is_hidden,
                    "file_count": len(files),
                }

                if include_files:
                    file_entries = []
                    for file_obj in files[:max_files]:
                        file_entry = {"name": file_obj.get("filename")}
                        file_size = file_obj.get("filesize")
                        if file_size is not None:
                            file_entry["size"] = file_size
                        if include_urls:
                            file_entry["url"] = file_obj.get("fileurl")
                        file_entries.append(file_entry)
                    entry["files"] = file_entries

                module_entries.append(entry)

        if section_module_count == 0 and not include_hidden:
            continue

        section_entries.append(
            {
                "section": section_name,
                "visible": section_visible == 1,
                "module_count": section_module_count,
                "file_count": section_file_count,
                "modules": module_entries,
            }
        )

    return {
        "section_count": len(section_entries),
        "module_count": module_total,
        "file_count": file_total,
        "notes_count": file_total,
        "sections": section_entries,
    }


def tool_get_moodle_course_contents(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    semester_code = (params.get("semester_code") or "").strip()
    if not semester_code:
        return {"error": "semester_code is required"}

    course_id = params.get("course_id")
    course_name = params.get("course_name")
    scan_all = bool(params.get("scan_all", False))
    include_files = bool(params.get("include_files", False))
    include_urls = bool(params.get("include_urls", False))
    include_hidden = bool(params.get("include_hidden", False))

    max_modules = _coerce_int(params.get("max_modules"), 40)
    max_modules = min(max_modules, 200)
    max_files = _coerce_int(params.get("max_files"), 50)
    max_files = min(max_files, 400)

    if course_id is not None:
        try:
            course_id = int(course_id)
        except (TypeError, ValueError):
            return {"error": "course_id must be an integer"}

    brain = ctx.get_moodle()
    courses = brain.fetch_courses_for_semester(semester_code)
    selected = _select_moodle_courses(courses, course_id, course_name, scan_all)
    if not selected:
        return {"error": "No matching courses found for that selection"}

    results = []
    for course in selected:
        contents = brain.get_course_contents(course["id"])
        summary = _summarize_course_contents(
            contents,
            include_files,
            include_urls,
            include_hidden,
            max_modules,
            max_files,
        )
        summary.update(
            {
                "course_id": course.get("id"),
                "course_name": course.get("fullname"),
                "include_files": include_files,
                "include_urls": include_urls,
                "include_hidden": include_hidden,
                "max_modules": max_modules,
                "max_files": max_files,
            }
        )
        results.append(summary)

    return {"semester_code": semester_code, "results": results}


def _select_moodle_courses(
    courses: List[Dict[str, Any]],
    course_id: Optional[int],
    course_name: Optional[str],
    download_all: bool,
) -> List[Dict[str, Any]]:
    if download_all:
        return courses

    if course_id is not None:
        return [course for course in courses if course.get("id") == course_id]

    if course_name:
        name_lower = course_name.lower()
        return [
            course
            for course in courses
            if name_lower in (course.get("fullname") or "").lower()
        ]

    return []


def _download_course_materials(
    brain: MoodleBrain,
    course: Dict[str, Any],
    session_code_safe: str,
    output_dir: str,
    save_raw: bool,
) -> Dict[str, Any]:
    course_name = course.get("fullname", "Course")
    course_base = course_name.split(session_code_safe)[0].strip() or course_name
    course_name_safe = _sanitize_filename(course_base)
    course_folder = os.path.join(
        output_dir, f"{course_name_safe}_{session_code_safe.replace('/', '_')}"
    )

    os.makedirs(course_folder, exist_ok=True)

    counts = {"downloaded": 0, "skipped": 0, "errors": 0}

    assignment_data = brain.api_call(
        "mod_assign_get_assignments", **{"courseids[0]": course["id"]}
    )
    if "courses" in assignment_data and assignment_data["courses"]:
        for assign in assignment_data["courses"][0].get("assignments", []):
            mod_name = assign.get("name", "Assignment")
            for file_obj in assign.get("introattachments", []):
                file_name = file_obj.get("filename")
                file_url = file_obj.get("fileurl")
                if not file_url or not file_name:
                    continue
                target_dir = _classify_file_path(
                    course_folder, mod_name, file_name, is_assignment=True
                )
                os.makedirs(target_dir, exist_ok=True)
                save_path = os.path.join(target_dir, _sanitize_filename(file_name))
                if os.path.exists(save_path):
                    counts["skipped"] += 1
                    continue
                if brain.download_file(file_url, save_path):
                    counts["downloaded"] += 1
                else:
                    counts["errors"] += 1

    course_contents = brain.get_course_contents(course["id"])
    if save_raw:
        _save_raw_course_json(course["id"], course_contents, course_folder)

    for section in course_contents:
        section_name = section.get("name", "General")
        for module in section.get("modules", []):
            mod_name = module.get("name", "Unknown Module")
            if module.get("modname") in ["resource", "folder"]:
                for file_obj in module.get("contents", []):
                    if file_obj.get("type") != "file":
                        continue
                    file_name = file_obj.get("filename")
                    file_url = file_obj.get("fileurl")
                    if not file_url or not file_name:
                        continue

                    target_dir = _classify_file_path(
                        course_folder, section_name, file_name, is_assignment=False
                    )
                    os.makedirs(target_dir, exist_ok=True)
                    save_path = os.path.join(target_dir, _sanitize_filename(file_name))
                    if os.path.exists(save_path):
                        counts["skipped"] += 1
                        continue
                    if brain.download_file(file_url, save_path):
                        counts["downloaded"] += 1
                    else:
                        counts["errors"] += 1

    return {
        "course_id": course.get("id"),
        "course_name": course_name,
        "output_dir": course_folder,
        **counts,
    }


def tool_download_moodle_materials(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    semester_code = (params.get("semester_code") or "").strip()
    if not semester_code:
        return {"error": "semester_code is required"}

    course_id = params.get("course_id")
    course_name = params.get("course_name")
    download_all = bool(params.get("download_all", False))
    confirm = bool(params.get("confirm", False))
    output_dir = params.get("output_dir") or os.getcwd()
    save_raw = bool(params.get("save_raw", True))

    if course_id is not None:
        try:
            course_id = int(course_id)
        except (TypeError, ValueError):
            return {"error": "course_id must be an integer"}

    brain = ctx.get_moodle()
    courses = brain.fetch_courses_for_semester(semester_code)
    selected = _select_moodle_courses(courses, course_id, course_name, download_all)
    if not selected:
        return {"error": "No matching courses found for that selection"}

    if not confirm:
        return {
            "error": "confirmation_required",
            "message": "Set confirm=true to start downloading files.",
            "course_count": len(selected),
            "courses": [
                {"id": course.get("id"), "name": course.get("fullname")}
                for course in selected
            ],
        }

    results = []
    for course in selected:
        results.append(
            _download_course_materials(brain, course, semester_code, output_dir, save_raw)
        )

    return {"semester_code": semester_code, "results": results}


def tool_scan_hidden_moodle(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    semester_code = (params.get("semester_code") or "").strip()
    if not semester_code:
        return {"error": "semester_code is required"}

    course_id = params.get("course_id")
    course_name = params.get("course_name")
    scan_all = bool(params.get("scan_all", False))
    output_dir = params.get("output_dir") or os.getcwd()
    save_raw = bool(params.get("save_raw", True))
    save_hidden = bool(params.get("save_hidden", True))
    max_items = _coerce_int(params.get("max_items"), 25)

    if course_id is not None:
        try:
            course_id = int(course_id)
        except (TypeError, ValueError):
            return {"error": "course_id must be an integer"}

    brain = ctx.get_moodle()
    courses = brain.fetch_courses_for_semester(semester_code)
    selected = _select_moodle_courses(courses, course_id, course_name, scan_all)
    if not selected:
        return {"error": "No matching courses found for that selection"}

    results = []
    total_hidden = 0
    for course in selected:
        contents = brain.get_course_contents(course["id"])
        if save_raw:
            _save_raw_course_json(course["id"], contents, output_dir)

        hidden_items = []
        hidden_count = 0
        hidden_sections = []
        for section in contents:
            section_name = section.get("name", "General")
            section_visible = section.get("visible", 1)
            modules = section.get("modules", [])
            hidden_modules = []

            for mod in modules:
                mod_name = mod.get("name", "Unknown Module")
                is_mod_visible = mod.get("visible", 1)
                is_user_visible = mod.get("uservisible", True)
                is_hidden = (is_mod_visible == 0) or (not is_user_visible) or (section_visible == 0)

                if is_hidden:
                    hidden_modules.append(mod)
                    hidden_count += 1
                    total_hidden += 1
                    if len(hidden_items) < max_items:
                        hidden_items.append(
                            {
                                "section": section_name,
                                "module": mod_name,
                                "files": [
                                    {
                                        "name": file_obj.get("filename"),
                                        "url": file_obj.get("fileurl"),
                                    }
                                    for file_obj in mod.get("contents", [])
                                    if file_obj.get("type") == "file"
                                ],
                            }
                        )

            if hidden_modules:
                section_copy = dict(section)
                section_copy["modules"] = hidden_modules
                hidden_sections.append(section_copy)

        if hidden_sections and save_hidden:
            hidden_filename = os.path.join(
                output_dir, f"hidden_data_course_{course['id']}.json"
            )
            _ensure_parent_dir(hidden_filename)
            with open(hidden_filename, "w", encoding="utf-8") as handle:
                json.dump(hidden_sections, handle, indent=4)

        results.append(
            {
                "course_id": course.get("id"),
                "course_name": course.get("fullname"),
                "hidden_count": hidden_count,
                "hidden_items": hidden_items,
            }
        )

    return {
        "semester_code": semester_code,
        "total_hidden": total_hidden,
        "results": results,
    }


def _run_playwright_acad_flow(ctx: ToolContext, run_action):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return {"error": "Playwright is not installed. Run `pip install playwright` and `playwright install chromium`."}

    session_state = ACAD_Sign._load_session_state()
    
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=False)
        if session_state:
            context = browser.new_context(
                storage_state=session_state,
                viewport={"width": 430, "height": 932},
                user_agent=ACAD_Sign.HEADERS["User-Agent"],
            )
        else:
            context = browser.new_context(
                viewport={"width": 430, "height": 932},
                user_agent=ACAD_Sign.HEADERS["User-Agent"],
            )

        page = context.new_page()

        if session_state and "sessionStorage" in session_state:
            try:
                page.goto(ACAD_Sign.ACAD_BASE_URL, wait_until="commit", timeout=15_000)
                page.evaluate("""(data) => {
                    for (const key in data) {
                        sessionStorage.setItem(key, data[key]);
                    }
                }""", session_state["sessionStorage"])
            except Exception:
                pass

        try:
            page.goto(ACAD_Sign.ACAD_BASE_URL + ACAD_Sign.ATTENDANCE_HASH, wait_until="networkidle", timeout=15_000)
        except Exception:
            pass

        import time
        for _ in range(8):
            if "lyuapServer/login" in page.url or "cas.xmu.edu.my" in page.url or "shiro-cas" in page.url or "acad.xmu.edu.my" not in page.url:
                break
            time.sleep(1)

        if "lyuapServer/login" in page.url or "cas.xmu.edu.my" in page.url or "shiro-cas" in page.url or "acad.xmu.edu.my" not in page.url:
            if not ACAD_Sign.cas_login(page, ctx.acad_username, ctx.acad_password):
                browser.close()
                return {"error": "CAS Login failed. Check ACAD credentials."}
            ACAD_Sign.navigate_to_attendance(page)
            time.sleep(2)
            ACAD_Sign._save_session(context, page)
        else:
            ACAD_Sign.navigate_to_attendance(page)

        time.sleep(2)
        token = ACAD_Sign.get_auth_token(page)
        user_info = ACAD_Sign.get_current_user(page)
        student_id = user_info.get("userId", ctx.acad_username)
        semester = ACAD_Sign.get_current_semester(page)

        result = run_action(page, token, semester, student_id)
        
        ACAD_Sign._save_session(context, page)
        browser.close()
        return result


def tool_check_attendance(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    def fetch_action(page, token, semester, student_id):
        if not token:
            return {"error": "Could not get auth token from page"}
        activities = ACAD_Sign.fetch_sign_list(page, token, semester)
        return {
            "semester": semester,
            "student_id": student_id,
            "activities": activities
        }
    
    return _run_playwright_acad_flow(ctx, fetch_action)


def tool_submit_attendance(params: Dict[str, Any], ctx: ToolContext) -> Dict[str, Any]:
    setting_id = str(params.get("setting_id", "")).strip()
    if not setting_id:
        return {"error": "setting_id is required"}

    def submit_action(page, token, semester, student_id):
        if not token:
            return {"error": "Could not get auth token from page"}
        
        activities = ACAD_Sign.fetch_sign_list(page, token, semester)
        selected = None
        for act in activities:
            if str(act.get("settingId")) == setting_id or str(act.get("attendId")) == setting_id or str(act.get("id")) == setting_id:
                selected = act
                break
        
        if not selected:
            return {"error": f"Could not find activity with setting_id {setting_id}"}

        resp = ACAD_Sign.submit_attendance(page, token, selected, student_id)
        meta = resp.get("meta", {})
        ok = meta.get("success") or str(resp.get("code","")) in ("0","200") or "success" in str(resp.get("msg","")).lower()
        return {
            "success": ok,
            "message": meta.get("message") or resp.get("msg") or resp.get("message", ""),
            "raw_response": resp
        }

    return _run_playwright_acad_flow(ctx, submit_action)


TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": "get_calendar_events",
            "description": "List upcoming Google Calendar events for a time window.",
            "parameters": {
                "type": "object",
                "properties": {
                    "time_min": {
                        "type": "string",
                        "description": "RFC3339 start time. If omitted, uses now (UTC).",
                    },
                    "time_max": {
                        "type": "string",
                        "description": "RFC3339 end time. If omitted, uses now + days_ahead.",
                    },
                    "days_ahead": {
                        "type": "integer",
                        "description": "Days ahead if time_max is not set. Default 7.",
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Max events to return. Default 10.",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_calendar_event",
            "description": "Create a Google Calendar event on the primary calendar by default.",
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {"type": "string", "description": "Event title."},
                    "start_time": {"type": "string", "description": "Start time (RFC3339 or YYYY-MM-DD)."},
                    "end_time": {"type": "string", "description": "End time (RFC3339 or YYYY-MM-DD)."},
                    "description": {"type": "string", "description": "Event description."},
                    "location": {"type": "string", "description": "Event location."},
                    "time_zone": {"type": "string", "description": "Optional timezone like Asia/Kuala_Lumpur."},
                    "calendar_id": {"type": "string", "description": "Calendar ID, default primary."}
                },
                "required": ["summary", "start_time", "end_time"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_calendar_event",
            "description": "Delete a Google Calendar event by ID.",
            "parameters": {
                "type": "object",
                "properties": {
                    "event_id": {"type": "string", "description": "Event ID to delete."},
                    "calendar_id": {"type": "string", "description": "Calendar ID, default primary."}
                },
                "required": ["event_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_drive_files",
            "description": "Search Google Drive files by name, type, and time filters.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Search text or Drive query. Example: report or name contains 'report'.",
                    },
                    "file_type": {
                        "type": "string",
                        "description": "Optional file type: doc, sheet, slides, folder.",
                    },
                    "mime_type": {
                        "type": "string",
                        "description": "Optional MIME type override.",
                    },
                    "time_filter": {
                        "type": "string",
                        "description": "Time filter: today, yesterday, past_week, past_month.",
                    },
                    "modified_after": {
                        "type": "string",
                        "description": "RFC3339 or YYYY-MM-DD start time.",
                    },
                    "modified_before": {
                        "type": "string",
                        "description": "RFC3339 or YYYY-MM-DD end time.",
                    },
                    "page_size": {
                        "type": "integer",
                        "description": "Max files to return. Default 10.",
                    },
                    "order_by": {
                        "type": "string",
                        "description": "Drive orderBy string. Default modifiedTime desc.",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_drive_file",
            "description": "Create a Google Doc, Sheet, Slides, or folder in Drive.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "File name."},
                    "file_type": {"type": "string", "description": "doc, sheet, slides, or folder."},
                    "parent_id": {"type": "string", "description": "Optional parent folder ID."}
                },
                "required": ["name", "file_type"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_doc",
            "description": "Read plain text from a Google Doc.",
            "parameters": {
                "type": "object",
                "properties": {
                    "document_id": {"type": "string", "description": "Google Doc ID."},
                    "max_chars": {"type": "integer", "description": "Max characters to return."}
                },
                "required": ["document_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_doc",
            "description": "Append text to a Google Doc.",
            "parameters": {
                "type": "object",
                "properties": {
                    "document_id": {"type": "string", "description": "Google Doc ID."},
                    "text": {"type": "string", "description": "Text to append."}
                },
                "required": ["document_id", "text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_sheet",
            "description": "Read values from a Google Sheet.",
            "parameters": {
                "type": "object",
                "properties": {
                    "spreadsheet_id": {"type": "string", "description": "Spreadsheet ID."},
                    "range": {"type": "string", "description": "A1 notation range, e.g. Sheet1!A1:C10."}
                },
                "required": ["spreadsheet_id", "range"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_sheet",
            "description": "Write values to a Google Sheet.",
            "parameters": {
                "type": "object",
                "properties": {
                    "spreadsheet_id": {"type": "string", "description": "Spreadsheet ID."},
                    "range": {"type": "string", "description": "A1 notation range, e.g. Sheet1!A1:C10."},
                    "values": {"type": "array", "description": "2D array of values."}
                },
                "required": ["spreadsheet_id", "range", "values"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_slides",
            "description": "Read text (and optionally thumbnails) from a Google Slides presentation.",
            "parameters": {
                "type": "object",
                "properties": {
                    "presentation_id": {"type": "string", "description": "Presentation ID."},
                    "include_images": {"type": "boolean", "description": "Return slide thumbnail URLs."},
                    "max_slides": {"type": "integer", "description": "Max slides to return."}
                },
                "required": ["presentation_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_slides",
            "description": "Insert a text box into a Google Slides presentation.",
            "parameters": {
                "type": "object",
                "properties": {
                    "presentation_id": {"type": "string", "description": "Presentation ID."},
                    "text": {"type": "string", "description": "Text to insert."},
                    "slide_id": {"type": "string", "description": "Target slide ID (optional)."}
                },
                "required": ["presentation_id", "text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_gmail_messages",
            "description": "Search Gmail messages and return IDs only (use read_gmail_message to open one).",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Gmail search query, e.g. from:boss subject:report",
                    },
                    "from": {
                        "type": "string",
                        "description": "Filter by sender email or name (converted to from: filter).",
                    },
                    "subject": {
                        "type": "string",
                        "description": "Filter by subject (converted to subject: filter).",
                    },
                    "after": {
                        "type": "string",
                        "description": "Start date (YYYY-MM-DD or RFC3339).",
                    },
                    "before": {
                        "type": "string",
                        "description": "End date (YYYY-MM-DD or RFC3339).",
                    },
                    "max_results": {
                        "type": ["integer", "string"],
                        "description": "Max messages to return.",
                    },
                    "include_headers": {
                        "type": ["boolean", "string"],
                        "description": "Return subject/from/date for each message.",
                    },
                    "page_token": {"type": "string", "description": "Pagination token from a previous call."}
                }
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_gmail_message",
            "description": "Open a Gmail message by ID and return full headers/body.",
            "parameters": {
                "type": "object",
                "properties": {
                    "message_id": {"type": "string", "description": "Gmail message ID."},
                    "max_chars": {"type": "integer", "description": "Max characters to return."}
                },
                "required": ["message_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_gmail_draft",
            "description": "Create a Gmail draft message.",
            "parameters": {
                "type": "object",
                "properties": {
                    "to": {"type": "string", "description": "Recipient email address(es)."},
                    "cc": {"type": "string", "description": "CC recipient(s)."},
                    "bcc": {"type": "string", "description": "BCC recipient(s)."},
                    "subject": {"type": "string", "description": "Email subject."},
                    "body": {"type": "string", "description": "Plain text email body."}
                },
                "required": ["to", "body"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_gmail_message",
            "description": "Send a Gmail message or draft. Requires confirm=true.",
            "parameters": {
                "type": "object",
                "properties": {
                    "draft_id": {"type": "string", "description": "Draft ID to send."},
                    "raw": {"type": "string", "description": "Raw RFC822 message (base64url)."},
                    "confirm": {"type": "boolean", "description": "Set true to confirm sending."}
                },
                "required": ["confirm"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_contacts",
            "description": "Search Google Contacts by name, email, or phone.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Name, email, or phone query."},
                    "max_results": {"type": "integer", "description": "Max contacts to return."}
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_contact",
            "description": "Get a Google Contact by resource name.",
            "parameters": {
                "type": "object",
                "properties": {
                    "resource_name": {"type": "string", "description": "Contact resource name."}
                },
                "required": ["resource_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_tasklists",
            "description": "List Google Tasks tasklists.",
            "parameters": {
                "type": "object",
                "properties": {
                    "max_results": {"type": "integer", "description": "Max tasklists to return."}
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_tasklist",
            "description": "Create a new Google Tasks tasklist.",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Tasklist title."}
                },
                "required": ["title"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_tasks",
            "description": "List tasks in a Google Tasks tasklist.",
            "parameters": {
                "type": "object",
                "properties": {
                    "tasklist_id": {"type": "string", "description": "Tasklist ID (optional)."},
                    "max_results": {"type": "integer", "description": "Max tasks to return."},
                    "show_completed": {"type": "boolean", "description": "Include completed tasks."},
                    "show_deleted": {"type": "boolean", "description": "Include deleted tasks."},
                    "show_hidden": {"type": "boolean", "description": "Include hidden tasks."},
                    "due_min": {"type": "string", "description": "RFC3339 due date min."},
                    "due_max": {"type": "string", "description": "RFC3339 due date max."}
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_task",
            "description": "Create a task in a Google Tasks tasklist.",
            "parameters": {
                "type": "object",
                "properties": {
                    "tasklist_id": {"type": "string", "description": "Tasklist ID (optional)."},
                    "title": {"type": "string", "description": "Task title."},
                    "notes": {"type": "string", "description": "Task notes."},
                    "due": {"type": "string", "description": "Due date (RFC3339 or YYYY-MM-DD)."}
                },
                "required": ["title"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_task",
            "description": "Update a task in a Google Tasks tasklist.",
            "parameters": {
                "type": "object",
                "properties": {
                    "tasklist_id": {"type": "string", "description": "Tasklist ID (optional)."},
                    "task_id": {"type": "string", "description": "Task ID."},
                    "title": {"type": "string", "description": "Task title."},
                    "notes": {"type": "string", "description": "Task notes."},
                    "due": {"type": "string", "description": "Due date (RFC3339 or YYYY-MM-DD)."},
                    "status": {"type": "string", "description": "Task status, e.g. needsAction or completed."}
                },
                "required": ["task_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "complete_task",
            "description": "Mark a task as completed.",
            "parameters": {
                "type": "object",
                "properties": {
                    "tasklist_id": {"type": "string", "description": "Tasklist ID (optional)."},
                    "task_id": {"type": "string", "description": "Task ID."}
                },
                "required": ["task_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_task",
            "description": "Delete a task from a Google Tasks tasklist.",
            "parameters": {
                "type": "object",
                "properties": {
                    "tasklist_id": {"type": "string", "description": "Tasklist ID (optional)."},
                    "task_id": {"type": "string", "description": "Task ID."}
                },
                "required": ["task_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_moodle_courses",
            "description": "List Moodle courses for a semester code.",
            "parameters": {
                "type": "object",
                "properties": {
                    "semester_code": {
                        "type": "string",
                        "description": "Semester code like 2026/02.",
                    }
                },
                "required": ["semester_code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_moodle_assignments",
            "description": "Get upcoming Moodle assignment deadlines for a semester code.",
            "parameters": {
                "type": "object",
                "properties": {
                    "semester_code": {
                        "type": "string",
                        "description": "Semester code like 2026/02.",
                    }
                },
                "required": ["semester_code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_moodle_course_contents",
            "description": "List Moodle course sections/modules and count files (notes).",
            "parameters": {
                "type": "object",
                "properties": {
                    "semester_code": {
                        "type": "string",
                        "description": "Semester code like 2026/02.",
                    },
                    "course_id": {"type": "integer", "description": "Course ID (optional)."},
                    "course_name": {"type": "string", "description": "Course name match (optional)."},
                    "scan_all": {"type": "boolean", "description": "List contents for all matched courses."},
                    "include_files": {"type": "boolean", "description": "Include per-module file lists."},
                    "include_urls": {"type": "boolean", "description": "Include file URLs when include_files is true."},
                    "include_hidden": {"type": "boolean", "description": "Include hidden sections/modules."},
                    "max_modules": {"type": "integer", "description": "Max modules to list per section."},
                    "max_files": {"type": "integer", "description": "Max files to list per module."}
                },
                "required": ["semester_code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "download_moodle_materials",
            "description": "Download Moodle course materials using the downloader logic.",
            "parameters": {
                "type": "object",
                "properties": {
                    "semester_code": {"type": "string", "description": "Semester code like 2026/02."},
                    "course_id": {"type": "integer", "description": "Course ID (optional)."},
                    "course_name": {"type": "string", "description": "Course name match (optional)."},
                    "download_all": {"type": "boolean", "description": "Download all matched courses."},
                    "confirm": {"type": "boolean", "description": "Set true to confirm downloads."},
                    "output_dir": {"type": "string", "description": "Output directory path."},
                    "save_raw": {"type": "boolean", "description": "Save raw course JSON payloads."}
                },
                "required": ["semester_code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scan_hidden_moodle",
            "description": "Scan Moodle courses for hidden modules and file links.",
            "parameters": {
                "type": "object",
                "properties": {
                    "semester_code": {"type": "string", "description": "Semester code like 2026/02."},
                    "course_id": {"type": "integer", "description": "Course ID (optional)."},
                    "course_name": {"type": "string", "description": "Course name match (optional)."},
                    "scan_all": {"type": "boolean", "description": "Scan all matched courses."},
                    "output_dir": {"type": "string", "description": "Output directory path."},
                    "save_raw": {"type": "boolean", "description": "Save raw course JSON payloads."},
                    "save_hidden": {"type": "boolean", "description": "Save hidden modules to JSON."},
                    "max_items": {"type": "integer", "description": "Max hidden items to return."}
                },
                "required": ["semester_code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_attendance",
            "description": "Check open ACAD attendance sessions/activities for today.",
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "submit_attendance",
            "description": "Submit attendance sign-in for a specific activity (no code required).",
            "parameters": {
                "type": "object",
                "properties": {
                    "setting_id": {"type": "string", "description": "The settingId or attendId of the activity to sign in to."},
                },
                "required": ["setting_id"],
            },
        },
    },
]

TOOL_REGISTRY = {
    "get_calendar_events": tool_get_calendar_events,
    "create_calendar_event": tool_create_calendar_event,
    "delete_calendar_event": tool_delete_calendar_event,
    "search_drive_files": tool_search_drive_files,
    "create_drive_file": tool_create_drive_file,
    "read_doc": tool_read_doc,
    "update_doc": tool_update_doc,
    "read_sheet": tool_read_sheet,
    "update_sheet": tool_update_sheet,
    "read_slides": tool_read_slides,
    "update_slides": tool_update_slides,
    "search_gmail_messages": tool_search_gmail_messages,
    "read_gmail_message": tool_read_gmail_message,
    "create_gmail_draft": tool_create_gmail_draft,
    "send_gmail_message": tool_send_gmail_message,
    "search_contacts": tool_search_contacts,
    "get_contact": tool_get_contact,
    "list_tasklists": tool_list_tasklists,
    "create_tasklist": tool_create_tasklist,
    "list_tasks": tool_list_tasks,
    "create_task": tool_create_task,
    "update_task": tool_update_task,
    "complete_task": tool_complete_task,
    "delete_task": tool_delete_task,
    "list_moodle_courses": tool_list_moodle_courses,
    "get_moodle_assignments": tool_get_moodle_assignments,
    "get_moodle_course_contents": tool_get_moodle_course_contents,
    "download_moodle_materials": tool_download_moodle_materials,
    "scan_hidden_moodle": tool_scan_hidden_moodle,
    "check_attendance": tool_check_attendance,
    "submit_attendance": tool_submit_attendance,
}


def _debug_print(enabled: bool, label: str, payload: Any) -> None:
    if not enabled:
        return
    print(f"[DEBUG] {label}")
    try:
        print(json.dumps(payload, indent=2))
    except TypeError:
        print(payload)


def _parse_tool_arguments(arguments: Optional[str]) -> Dict[str, Any]:
    if not arguments:
        return {}
    try:
        parsed = json.loads(arguments)
    except json.JSONDecodeError:
        return {"_raw": arguments, "_error": "invalid_json"}
    if isinstance(parsed, dict):
        return parsed
    return {"_raw": parsed, "_error": "invalid_json"}


def _extract_failed_generation(exc: Exception) -> Optional[str]:
    response = getattr(exc, "response", None)
    if response is not None:
        try:
            data = response.json()
            failed = data.get("error", {}).get("failed_generation")
            if failed:
                return failed
        except Exception:
            pass

    text = str(exc)
    patterns = [
        r"failed_generation':\s*'(.+?)'\}\}",
        r'"failed_generation"\s*:\s*"(.+?)"',
    ]
    for pattern in patterns:
        match = re.search(pattern, text, re.DOTALL)
        if match:
            return match.group(1)
    return None


def _parse_tool_call_text(payload: Optional[str], known_tools: Optional[set[str]] = None) -> Optional[Dict[str, Any]]:
    if not payload:
        return None
    text = payload.strip()
    if not text:
        return None

    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
        text = text.strip()

    match = re.search(
        r"<function\s*=\s*([a-zA-Z0-9_]+)\s*\((.*)\)\s*</function>",
        text,
        re.DOTALL,
    )
    if match:
        name = match.group(1)
        if known_tools and name not in known_tools:
            return None
        args_blob = match.group(2).strip()
        args = _parse_tool_arguments(args_blob) if args_blob else {}
        return {"name": name, "arguments": args}

    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        return None

    if isinstance(obj, dict):
        name = obj.get("name")
        if obj.get("type") == "function" and name:
            if known_tools and name not in known_tools:
                return None
            args = obj.get("parameters") or obj.get("arguments") or {}
            if not isinstance(args, dict):
                args = {"_raw": args, "_error": "invalid_json"}
            return {"name": name, "arguments": args}
        if name and "arguments" in obj:
            if known_tools and name not in known_tools:
                return None
            args = obj.get("arguments") or {}
            if not isinstance(args, dict):
                args = {"_raw": args, "_error": "invalid_json"}
            return {"name": name, "arguments": args}

    return None


def _build_tool_call_message(tool_name: str, arguments: Dict[str, Any]) -> Any:
    call_id = f"call_{uuid.uuid4().hex}"
    if not isinstance(arguments, dict):
        arguments = {"_raw": arguments, "_error": "invalid_json"}
    tool_call = SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(name=tool_name, arguments=json.dumps(arguments)),
    )
    return SimpleNamespace(content=None, tool_calls=[tool_call])


def _build_fake_chat_response(message: Any) -> Any:
    return SimpleNamespace(choices=[SimpleNamespace(message=message)])


def _tool_calls_to_message(tool_calls) -> Dict[str, Any]:
    normalized = []
    for call in tool_calls:
        normalized.append(
            {
                "id": call.id,
                "type": "function",
                "function": {
                    "name": call.function.name,
                    "arguments": call.function.arguments,
                },
            }
        )
    return {"role": "assistant", "content": None, "tool_calls": normalized}


def _create_chat_completion(client: Groq, model: str, messages: list, tools: list):
    try:
        return client.chat.completions.create(
            model=model,
            messages=messages,
            tools=tools,
            tool_choice="auto",
        )
    except Exception as exc:
        if "tool_use_failed" not in str(exc):
            raise
        failed_generation = _extract_failed_generation(exc)
        recovered = _parse_tool_call_text(failed_generation, set(TOOL_REGISTRY.keys()))
        if recovered:
            recovered_message = _build_tool_call_message(
                recovered["name"], recovered["arguments"]
            )
            return _build_fake_chat_response(recovered_message)
        if failed_generation:
            message = SimpleNamespace(content=failed_generation, tool_calls=None)
            return _build_fake_chat_response(message)
        raise


def run_chat_turn(
    messages: list,
    client: Groq,
    tools: list,
    ctx: ToolContext,
    debug: bool,
    model: str,
) -> str:
    response = _create_chat_completion(client, model, messages, tools)

    message = response.choices[0].message

    tool_iterations = 0
    while True:
        _debug_print(
            debug,
            "raw_assistant_message",
            {
                "content": message.content,
                "tool_calls": [
                    {
                        "id": tc.id,
                        "name": tc.function.name,
                        "arguments": tc.function.arguments,
                    }
                    for tc in (message.tool_calls or [])
                ],
            },
        )

        if not message.tool_calls:
            recovered = _parse_tool_call_text(message.content, set(TOOL_REGISTRY.keys()))
            if recovered:
                message = _build_tool_call_message(
                    recovered["name"], recovered["arguments"]
                )
            else:
                messages.append({"role": "assistant", "content": message.content})
                return message.content or ""

        tool_iterations += 1
        if tool_iterations > 6:
            return "Tool execution stopped after too many steps. Please rephrase."

        if len(message.tool_calls) > 1:
            _debug_print(
                debug,
                "tool_call_notice",
                {
                    "message": "Multiple tool calls requested; executing the first and continuing.",
                    "count": len(message.tool_calls),
                },
            )

        call = message.tool_calls[0]
        messages.append(_tool_calls_to_message([call]))

        tool_name = call.function.name
        args = _parse_tool_arguments(call.function.arguments)
        _debug_print(debug, f"tool_call:{tool_name}", args)

        handler = TOOL_REGISTRY.get(tool_name)
        if not handler:
            tool_result = {"error": f"Unknown tool: {tool_name}"}
        else:
            try:
                tool_result = handler(args, ctx)
            except Exception as exc:
                tool_result = {"error": str(exc)}

        _debug_print(debug, f"tool_result:{tool_name}", tool_result)
        messages.append(
            {
                "role": "tool",
                "tool_call_id": call.id,
                "name": tool_name,
                "content": json.dumps(tool_result),
            }
        )

        follow_up = _create_chat_completion(client, model, messages, tools)
        message = follow_up.choices[0].message


def main() -> None:
    load_dotenv()

    if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    groq_key = os.getenv("GROQ_API_KEY")
    if not groq_key:
        print("Missing GROQ_API_KEY in .env")
        return

    model = os.getenv("GROQ_MODEL", DEFAULT_GROQ_MODEL)
    debug = os.getenv("DEBUG_TOOL_CALLS", "1") == "1"

    client = Groq(api_key=groq_key)
    ctx = ToolContext()

    messages = [{"role": "system", "content": SYSTEM_PROMPT}]

    print("Local AI backend chat")
    print("Type 'exit' to quit.")
    print("Examples: 'What is on my calendar tomorrow?' or 'Find my AI notes in Drive'.")

    while True:
        user_input = input("You> ").strip()
        if not user_input:
            continue
        if user_input.lower() in {"exit", "quit"}:
            break

        messages.append({"role": "user", "content": user_input})
        assistant_reply = run_chat_turn(
            messages,
            client,
            TOOL_DEFINITIONS,
            ctx,
            debug,
            model,
        )
        print(f"AI> {assistant_reply}")


if __name__ == "__main__":
    main()
