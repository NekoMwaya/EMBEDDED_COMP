"""
ACAD_Sign.py — Semi-automated attendance signer for acad.xmu.edu.my
=====================================================================
Usage:
    venv\\Scripts\\python.exe ACAD_Sign.py

Features:
  • Automated CAS SSO authentication (username + password from .env)
  • Campus WiFi detection (warns if not on a known campus network)
  • Persistent Playwright browser session (reuses cookies to avoid re-login)
  • Lists open attendance activities for the student
  • Prompts for 6-digit lecturer code and submits the attendance record

Requirements:
    pip install playwright python-dotenv
    playwright install chromium
"""

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
load_dotenv()

ACAD_BASE_URL     = "https://acad.xmu.edu.my/mobile/"
CAS_LOGIN_URL     = "https://cas.xmu.edu.my/lyuapServer/login"
ATTENDANCE_HASH   = "#/student/myAttendance"

USERNAME = os.getenv("ACAD_USERNAME") or os.getenv("MOODLE_USERNAME", "")
PASSWORD = os.getenv("ACAD_PASSWORD") or os.getenv("MOODLE_PASSWORD", "")

# Session storage file — keeps cookies so we don't log in every time
SESSION_FILE = Path(__file__).parent / "acad_session.json"

# Known campus WiFi SSIDs — add yours here if different
CAMPUS_SSIDS = ["Student", "XMUM-WiFi", "XMUM", "XMU", "XMU-WLAN", "campus", "xmu-student"]

# API paths confirmed via live CDP inspection of the running portal (2026-05-28)
API_BASE     = "https://acad.xmu.edu.my"
API_BASE_KTKQ = "https://acad.xmu.edu.my/mobile/api/jwxt-ktkq"
# POST — list today's attendance sessions (body: {pageNo,pageSize,param:{arrangeDate,semesterId}})
API_ACTIVITY = "/mobile/api/jwxt-ktkq/mobile/attendanceStudent/query/opt"
# POST — submit sign-in (body: {settingId,roomNumber,studentId,quickResponse,attendenceStatus:'1'})
API_SIGN_IN  = "/mobile/api/jwxt-ktkq/mobile/attendanceStudent/updateStuAttendence"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 12; SM-G991B) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Mobile Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

# ---------------------------------------------------------------------------
# Colour helpers (Windows-safe ANSI via colorama or plain fallback)
# ---------------------------------------------------------------------------
try:
    from colorama import Fore, Style, init as colorama_init
    colorama_init()
    def _g(t): return Fore.GREEN  + str(t) + Style.RESET_ALL
    def _r(t): return Fore.RED    + str(t) + Style.RESET_ALL
    def _y(t): return Fore.YELLOW + str(t) + Style.RESET_ALL
    def _c(t): return Fore.CYAN   + str(t) + Style.RESET_ALL
    def _b(t): return Fore.BLUE   + str(t) + Style.RESET_ALL
except ImportError:
    def _g(t): return str(t)
    def _r(t): return str(t)
    def _y(t): return str(t)
    def _c(t): return str(t)
    def _b(t): return str(t)

# ---------------------------------------------------------------------------
# WiFi detection
# ---------------------------------------------------------------------------

def get_current_ssid() -> Optional[str]:
    """Return the SSID of the currently connected WiFi on Windows."""
    try:
        result = subprocess.run(
            ["netsh", "wlan", "show", "interfaces"],
            capture_output=True, text=True, timeout=5
        )
        for line in result.stdout.splitlines():
            line = line.strip()
            if line.startswith("SSID") and "BSSID" not in line:
                parts = line.split(":", 1)
                if len(parts) == 2:
                    return parts[1].strip()
    except Exception:
        pass
    return None


def check_campus_wifi() -> bool:
    """
    Warn if not on a known campus WiFi.
    Returns True if campus WiFi is detected, False otherwise.
    """
    ssid = get_current_ssid()
    if ssid is None:
        print(_y("[WiFi] Could not detect WiFi SSID. "
                 "Make sure you are connected to the campus network."))
        return False

    for campus in CAMPUS_SSIDS:
        if campus.lower() in ssid.lower():
            print(_g(f"[WiFi] ✓ Connected to campus network: '{ssid}'"))
            return True

    print(_y(f"[WiFi] ⚠  Current WiFi: '{ssid}' — not a known campus SSID."))
    print(_y("       The attendance server may reject requests from off-campus."))
    print(_y(f"       Known campus SSIDs: {', '.join(CAMPUS_SSIDS)}"))
    return False

# ---------------------------------------------------------------------------
# Playwright helpers
# ---------------------------------------------------------------------------

def _save_session(context, page=None):
    """Persist browser cookies + local-storage + session-storage to disk."""
    storage = context.storage_state()
    if page:
        try:
            storage["sessionStorage"] = page.evaluate("Object.assign({}, sessionStorage)")
        except Exception:
            pass
    SESSION_FILE.write_text(json.dumps(storage, indent=2), encoding="utf-8")
    print(_c(f"[Session] Saved to {SESSION_FILE}"))


def _load_session_state() -> Optional[dict]:
    """Load persisted session state if it exists."""
    if SESSION_FILE.exists():
        try:
            return json.loads(SESSION_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return None


def _has_valid_session(page) -> bool:
    """Check if the current page is already authenticated (not on login page)."""
    url = page.url
    return "lyuapServer/login" not in url and "acad.xmu.edu.my" in url


# ---------------------------------------------------------------------------
# CAS Login
# ---------------------------------------------------------------------------

def cas_login(page, username: str, password: str) -> bool:
    """
    Perform CAS login.  Returns True on success.
    The function navigates to the CAS login page with the service parameter
    pointing at the ACAD mobile portal.
    """
    service_url = ACAD_BASE_URL
    login_url   = f"{CAS_LOGIN_URL}?service={service_url}"

    print(f"[Auth] Navigating to CAS login …")
    page.goto(login_url, wait_until="domcontentloaded", timeout=30_000)

    # Wait for the Vue/React login form to render
    try:
        page.wait_for_selector("input[type='password']", timeout=15_000)
        time.sleep(1)  # small buffer for animations
    except Exception:
        print(_r("[Auth] Timed out waiting for login form (password field) to appear."))
        return False

    # ---- Fill username ----
    username_selectors = [
        "input[placeholder*='Campus ID' i]",
        "input[placeholder*='Campus' i]",
        "input[placeholder*='账号' i]",
        "input[name='username']",
        "input[placeholder*='user' i]",
        "input[placeholder*='id' i]",
        "input[type='text']",
        "input:not([type='hidden'])"
    ]
    password_selectors = [
        "input[type='password']",
        "input[name='password']",
        "input[placeholder*='密码' i]",
        "input[placeholder*='password' i]",
    ]

    filled_user = False
    for sel in username_selectors:
        try:
            loc = page.locator(sel)
            count = loc.count()
            for i in range(count):
                el = loc.nth(i)
                if el.is_visible():
                    el.click()
                    el.fill(username)
                    filled_user = True
                    break
            if filled_user:
                break
        except Exception:
            continue

    if not filled_user:
        print(_r("[Auth] Could not locate username field."))
        return False

    filled_pass = False
    for sel in password_selectors:
        try:
            loc = page.locator(sel)
            count = loc.count()
            for i in range(count):
                el = loc.nth(i)
                if el.is_visible():
                    el.click()
                    el.fill(password)
                    filled_pass = True
                    break
            if filled_pass:
                break
        except Exception:
            continue

    if not filled_pass:
        print(_r("[Auth] Could not locate password field."))
        return False

    # ---- Click submit ----
    submit_selectors = [
        "button:has-text('Login')",
        "button:has-text('登录')",
        "button:has-text('Sign In')",
        "button[type='submit']",
        "input[type='submit']",
        ".login-btn",
        ".submit-btn",
    ]
    clicked = False
    for sel in submit_selectors:
        try:
            loc = page.locator(sel)
            count = loc.count()
            for i in range(count):
                btn = loc.nth(i)
                if btn.is_visible():
                    btn.click()
                    clicked = True
                    break
            if clicked:
                break
        except Exception:
            continue

    if not clicked:
        print(_y("[Auth] Could not find submit button — pressing Enter instead."))
        page.keyboard.press("Enter")

    # ---- Wait for redirect back to ACAD ----
    try:
        page.wait_for_url(lambda url: "acad.xmu.edu.my" in url and "lyuapServer" not in url,
                          timeout=20_000)
        print(_g("[Auth] ✓ Login successful!"))
        return True
    except Exception:
        # Check if still on login page (wrong credentials?)
        current = page.url
        if "lyuapServer/login" in current:
            print(_r("[Auth] Login failed — still on CAS page. "
                     "Check ACAD_USERNAME / ACAD_PASSWORD in .env"))
        else:
            print(_y(f"[Auth] Unexpected redirect: {current}"))
        return False

# ---------------------------------------------------------------------------
# Navigate to attendance page
# ---------------------------------------------------------------------------

def navigate_to_attendance(page) -> bool:
    """Navigate to the myAttendance SPA route."""
    target = ACAD_BASE_URL + ATTENDANCE_HASH
    current = page.url

    if ATTENDANCE_HASH not in current:
        print(f"[Nav] Going to attendance page …")
        page.goto(target, wait_until="domcontentloaded", timeout=30_000)

    # Wait for the attendance list/content to appear
    try:
        page.wait_for_selector(
            "[class*='attend'], [class*='sign'], [class*='class'], "
            "li, .van-cell, .list-item",
            timeout=20_000
        )
        print(_g("[Nav] ✓ Attendance page loaded."))
        return True
    except Exception:
        print(_y("[Nav] Warning: Could not confirm attendance page content rendered."))
        return True   # continue anyway

# ---------------------------------------------------------------------------
# Intercept API token and list activities
# ---------------------------------------------------------------------------

def get_auth_token(page) -> Optional[str]:
    """
    Extract the JWT from sessionStorage.ydjwToken (confirmed via live CDP inspection).
    The portal stores it JSON-encoded (with surrounding quotes), so we JSON-parse it.
    Falls back to a list of other common keys.
    """
    # Confirmed key from live network inspection
    primary_keys_ss = ["ydjwToken", "token", "accessToken", "access_token", "Authorization", "userToken", "jwt"]
    for key in primary_keys_ss:
        raw = page.evaluate(f"sessionStorage.getItem('{key}')")
        if raw:
            try:
                val = json.loads(raw)  # strip surrounding JSON quotes if present
            except Exception:
                val = raw
            return str(val).replace("Bearer ", "").strip()

    # Also try localStorage as fallback
    for key in primary_keys_ss:
        raw = page.evaluate(f"localStorage.getItem('{key}')")
        if raw:
            try:
                val = json.loads(raw)
            except Exception:
                val = raw
            return str(val).replace("Bearer ", "").strip()

    return None


def get_current_user(page) -> dict:
    """Extract current user info from sessionStorage.currentUser."""
    raw = page.evaluate("sessionStorage.getItem('currentUser')")
    if raw:
        try:
            return json.loads(raw)
        except Exception:
            pass
    return {}


def get_current_semester(page) -> str:
    """Extract the current semester ID (e.g. '2026/04') from sessionStorage."""
    raw = page.evaluate("sessionStorage.getItem('currentSemester')")
    if raw:
        try:
            data = json.loads(raw)
            return data.get("semester", "")
        except Exception:
            pass
    return ""


def fetch_sign_list(page, token: str, semester_id: str = "") -> list:
    """
    POST to the confirmed attendance list endpoint.
    Body: {pageNo, pageSize, param: {arrangeDate, semesterId}}
    Returns a list of activity dicts (the 'records' array).
    """
    today = datetime.now().strftime("%Y-%m-%d")
    ts    = int(time.time() * 1000)
    url   = f"{API_BASE}{API_ACTIVITY}?_t={ts}"
    body  = json.dumps({
        "pageNo": 1,
        "pageSize": 1000,
        "param": {
            "arrangeDate": today,
            "semesterId":  semester_id,
        }
    })
    result = page.evaluate(f"""
    async () => {{
        const resp = await fetch('{url}', {{
            method: 'POST',
            headers: {{
                'Authorization': '{token}',
                'Content-Type': 'application/json;charset=UTF-8',
            }},
            credentials: 'include',
            body: JSON.stringify({body}),
        }});
        return resp.json();
    }}
    """)
    if isinstance(result, dict):
        meta = result.get("meta", {})
        if not meta.get("success", True):
            msg = meta.get("message", "")
            print(_y(f"[Activities] API error: {msg}" ))
            if "失效" in msg or "expired" in msg.lower() or "请重新登录" in msg:
                print(_r("[Activities] Token is expired! Deleting saved session to force a fresh login on next run..."))
                try:
                    SESSION_FILE.unlink(missing_ok=True)
                except Exception:
                    pass
                import sys
                sys.exit(1)
        data = result.get("data", result)
        if isinstance(data, dict):
            records = data.get("records", data.get("list", data.get("rows", [])))
            return records if isinstance(records, list) else []
        if isinstance(data, list):
            return data
    if isinstance(result, list):
        return result
    return []


def submit_attendance(page, token: str, activity: dict, student_id: str = "") -> dict:
    """
    POST to the confirmed sign-in endpoint.
    Payload format confirmed from JS source:
      { settingId, roomNumber, studentId, quickResponse, attendenceStatus: '1' }
    Returns the JSON response from the server.
    """
    ts  = int(time.time() * 1000)
    url = f"{API_BASE}{API_SIGN_IN}?_t={ts}"

    payload = {
        "settingId":        activity.get("settingId") or activity.get("attendId") or activity.get("id", ""),
        "roomNumber":       activity.get("roomNumber") or activity.get("roomIdRanges", ""),
        "studentId":        student_id or activity.get("studentId", ""),
        "quickResponse":    "",
        "attendenceStatus": "1",
        # Extra fields the portal may include
        "openClassId":      activity.get("openClassId", ""),
        "semesterId":       activity.get("semesterId", ""),
        "arrangeDate":      activity.get("arrangeDate", datetime.now().strftime("%Y-%m-%d")),
    }
    payload_json = json.dumps(payload)

    result = page.evaluate(f"""
    async () => {{
        const resp = await fetch('{url}', {{
            method: 'POST',
            headers: {{
                'Authorization': '{token}',
                'Content-Type': 'application/json;charset=UTF-8',
            }},
            credentials: 'include',
            body: JSON.stringify({payload_json}),
        }});
        return resp.json();
    }}
    """)
    return result if isinstance(result, dict) else {{"raw": result}}

# ---------------------------------------------------------------------------
# Pretty print helpers
# ---------------------------------------------------------------------------

def print_banner():
    banner = r"""
  ___   ____    _    ____     ____  _
 / _ \ / ___|  / \  |  _ \   / ___|(_) __ _ _ __
| | | | |     / _ \ | | | |  \___ \| |/ _` | '_ \
| |_| | |___ / ___ \| |_| |   ___) | | (_| | | | |
 \__\_\\____/_/   \_\____/   |____/|_|\__, |_| |_|
                                       |___/
    """
    print(_c(banner))
    print(_b("  XMUM Academic Portal — Attendance Auto-Signer"))
    print(_b("  " + "─" * 50))
    print()


def print_activity(idx: int, activity: dict):
    course   = activity.get("courseName") or activity.get("openClassName", "Unknown Course")
    code     = activity.get("courseCode", "")
    date     = activity.get("arrangeDate", "")
    cls_time = activity.get("classTime") or (
        f"{activity.get('startClassTime','')} - {activity.get('endClassTime','')}"
    )
    setting  = activity.get("settingId", "")
    status   = activity.get("attendanceStatus", activity.get("attendenceSign", ""))

    print(f"  [{_c(idx)}]  {_g(course)}  ({_y(code)})")
    if date:
        print(f"       Date:    {date}  {cls_time}")
    if setting:
        print(f"       Setting: {setting}")
    if status:
        status_map = {"0": "Not signed", "1": "Signed", "2": "Late", "3": "Absent"}
        print(f"       Status:  {status_map.get(str(status), str(status))}")
    print()

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    # Fix Windows console encoding for emoji / Unicode
    if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    print_banner()

    # ── 0. Validate credentials ──────────────────────────────────────────
    if not USERNAME or not PASSWORD:
        print(_r("[ERROR] Credentials not found."))
        print("        Set ACAD_USERNAME and ACAD_PASSWORD in your .env file.")
        sys.exit(1)

    # ── 1. Campus WiFi check ─────────────────────────────────────────────
    on_campus = check_campus_wifi()
    if not on_campus:
        cont = input("\n  Continue anyway? [y/N] ").strip().lower()
        if cont != "y":
            print("Aborting. Connect to campus WiFi and try again.")
            sys.exit(0)
    print()

    # ── 2. Launch Playwright ─────────────────────────────────────────────
    try:
        from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
    except ImportError:
        print(_r("[ERROR] Playwright is not installed."))
        print("        Run:  venv\\Scripts\\python.exe -m pip install playwright")
        print("              venv\\Scripts\\python.exe -m playwright install chromium")
        sys.exit(1)

    session_state = _load_session_state()
    headless      = False   # Set True for fully headless operation after first login

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=headless, args=["--start-maximized"])

        # Reuse saved session if available
        if session_state:
            print(_c("[Session] Restoring saved session …"))
            context = browser.new_context(
                storage_state=session_state,
                viewport={"width": 430, "height": 932},
                user_agent=HEADERS["User-Agent"],
            )
        else:
            context = browser.new_context(
                viewport={"width": 430, "height": 932},
                user_agent=HEADERS["User-Agent"],
            )

        page = context.new_page()

        if session_state and "sessionStorage" in session_state:
            try:
                page.goto(ACAD_BASE_URL, wait_until="commit", timeout=15_000)
                page.evaluate("""(data) => {
                    for (const key in data) {
                        sessionStorage.setItem(key, data[key]);
                    }
                }""", session_state["sessionStorage"])
            except Exception:
                pass

        # ── 3. Authenticate ──────────────────────────────────────────────
        # First try navigating directly to attendance page
        print("[Auth] Attempting to load portal …")
        try:
            # We use networkidle to wait for all redirects (like shiro-cas) to finish completely
            page.goto(ACAD_BASE_URL + ATTENDANCE_HASH, wait_until="networkidle", timeout=15_000)
        except Exception:
            pass

        # Give the SPA time to check the token and redirect to CAS if needed
        for _ in range(8):
            current_url = page.url
            if "lyuapServer/login" in current_url or "cas.xmu.edu.my" in current_url or "shiro-cas" in current_url or "acad.xmu.edu.my" not in current_url:
                break
            time.sleep(1)

        current_url = page.url
        token = get_auth_token(page)
        if "lyuapServer/login" in current_url or "cas.xmu.edu.my" in current_url or "shiro-cas" in current_url or "acad.xmu.edu.my" not in current_url or not token:
            if not token:
                print("[Auth] Session token missing — logging in via CAS …")
            else:
                print("[Auth] Session expired or not logged in — logging in via CAS …")
            
            if not cas_login(page, USERNAME, PASSWORD):
                print(_r("[ERROR] Authentication failed. Cannot continue."))
                browser.close()
                sys.exit(1)

            # Navigate to attendance page after login
            navigate_to_attendance(page)
            time.sleep(2)
            _save_session(context, page)
            token = get_auth_token(page)
        else:
            print(_g("[Auth] ✓ Session is still valid — skipping login."))
            navigate_to_attendance(page)

        print()

        # ── 4. Extract auth token + user info ────────────────────────────
        time.sleep(2)   # allow SPA to finish mounting
        if not token:
            token = get_auth_token(page)
            
        if not token:
            print(_y("[Token] Could not extract auth token from sessionStorage."))
            print(_y("        The script will attempt to submit directly via UI instead."))
        else:
            print(_g(f"[Token] ✓ Auth token retrieved ({token[:20]}...)"))

        # Get user info for building the sign payload
        user_info  = get_current_user(page)
        student_id = user_info.get("userId", USERNAME)
        semester   = get_current_semester(page)
        print(_g(f"[User]  {user_info.get('userName', '?')} / {student_id}"))
        print(_g(f"[Sem]   Semester: {semester}"))
        print()

        # ── 5. List open attendance activities ───────────────────────────
        activities = []
        if token:
            print("[Activities] Fetching today's attendance sessions...")
            try:
                activities = fetch_sign_list(page, token, semester)
            except Exception as e:
                print(_y(f"[Activities] Warning: {e}"))

        if activities:
            print(_g(f"[Activities] Found {len(activities)} activity/activities:\n"))
            for i, act in enumerate(activities):
                print_activity(i + 1, act)
        else:
            print(_y("[Activities] No open activities found via API, or API path needs adjustment."))
            print(_y("             The browser window is open — you can view the page manually."))
            print()

        # ── 6. Select activity ───────────────────────────
        selected = None
        if len(activities) == 1:
            selected = activities[0]
        elif len(activities) > 1:
            print()
            idx_str = input(f"  Multiple activities found. Enter number [1-{len(activities)}]: ").strip()
            try:
                idx = int(idx_str) - 1
                selected = activities[idx]
            except (ValueError, IndexError):
                print(_y("  Invalid selection — will use UI fallback."))

        # ── 8. Submit attendance ─────────────────────────────────────────
        print()
        if not activities:
            print(_y("[Sign] No open activities found to sign in."))
        else:
            print("[Sign] Submitting attendance ...")

            if token and selected:
                try:
                    response = submit_attendance(page, token, selected, student_id)
                    print()
                    print("-" * 55)
                    meta = response.get("meta", {})
                    ok   = meta.get("success") or str(response.get("code","")) in ("0","200") \
                           or "success" in str(response.get("msg","")).lower()
                    if ok:
                        print(_g("  [OK] Attendance signed successfully!"))
                    else:
                        msg = meta.get("message") or response.get("msg") or response.get("message", "")
                        print(_r(f"  [FAIL] Server returned: {msg}"))
                    print(f"  Full response: {json.dumps(response, ensure_ascii=False, indent=2)}")
                    print("-" * 55)
                except Exception as e:
                    print(_r(f"[Sign] API call failed: {e}"))
                    print(_y("[Sign] Falling back to UI-based submission ..."))
                    _ui_submit(page)
            else:
                print(_y("[Sign] No token/activity — attempting UI submission ..."))
                _ui_submit(page)

        # ── 9. Save updated session ──────────────────────────────────────
        _save_session(context, page)

        input("\n  Press Enter to close the browser …")
        browser.close()


def _ui_submit(page):
    """
    Fallback: find the submit button and click it via the UI.
    """
    print("[UI] Proceeding directly to click submit...")

    # Try to click submit / confirm button
    submit_selectors = [
        "button:has-text('确认')",
        "button:has-text('签到')",
        "button:has-text('提交')",
        "button:has-text('Submit')",
        "button:has-text('Sign')",
        "button[type='submit']",
        ".van-button--primary",
        ".confirm-btn",
    ]
    for sel in submit_selectors:
        try:
            btn = page.locator(sel).first
            if btn.is_visible(timeout=2_000):
                btn.click()
                print(_g(f"[UI] Clicked submit button."))
                time.sleep(2)
                return
        except Exception:
            continue

    print(_y("[UI] Could not find submit button — please click it manually."))


# ---------------------------------------------------------------------------
if __name__ == "__main__":
    main()
