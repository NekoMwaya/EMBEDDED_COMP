import time
import os
import requests
from dotenv import load_dotenv
import ACAD_Sign

load_dotenv()

RENDER_URL = os.getenv("RENDER_URL", "http://localhost:8000")
API_KEY = os.getenv("API_KEY", "secret123")
HEADERS = {"Authorization": f"Bearer {API_KEY}"}

def _run_playwright_acad_flow(run_action):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return {"error": "Playwright is not installed."}

    session_state = ACAD_Sign._load_session_state()
    username = os.getenv("ACAD_USERNAME") or os.getenv("MOODLE_USERNAME", "")
    password = os.getenv("ACAD_PASSWORD") or os.getenv("MOODLE_PASSWORD", "")
    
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

        import time as ptime
        for _ in range(8):
            if "lyuapServer/login" in page.url or "cas.xmu.edu.my" in page.url or "shiro-cas" in page.url or "acad.xmu.edu.my" not in page.url:
                break
            ptime.sleep(1)

        if "lyuapServer/login" in page.url or "cas.xmu.edu.my" in page.url or "shiro-cas" in page.url or "acad.xmu.edu.my" not in page.url:
            if not ACAD_Sign.cas_login(page, username, password):
                browser.close()
                return {"error": "CAS Login failed. Check ACAD credentials."}
            ACAD_Sign.navigate_to_attendance(page)
            ptime.sleep(2)
            ACAD_Sign._save_session(context, page)
        else:
            ACAD_Sign.navigate_to_attendance(page)

        ptime.sleep(2)
        token = ACAD_Sign.get_auth_token(page)
        user_info = ACAD_Sign.get_current_user(page)
        student_id = user_info.get("userId", username)
        semester = ACAD_Sign.get_current_semester(page)

        result = run_action(page, token, semester, student_id)
        
        ACAD_Sign._save_session(context, page)
        browser.close()
        return result

def handle_check_attendance():
    def fetch_action(page, token, semester, student_id):
        if not token:
            return {"error": "Could not get auth token from page"}
        activities = ACAD_Sign.fetch_sign_list(page, token, semester)
        return {
            "semester": semester,
            "student_id": student_id,
            "activities": activities
        }
    return _run_playwright_acad_flow(fetch_action)

def handle_submit_attendance(setting_id):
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

    return _run_playwright_acad_flow(submit_action)

def main():
    print(f"Starting poller, checking {RENDER_URL} every 5 seconds...")
    while True:
        try:
            resp = requests.get(f"{RENDER_URL}/tasks/pending", headers=HEADERS)
            if resp.status_code == 200:
                tasks = resp.json()
                for task in tasks:
                    print(f"Received task: {task['type']}")
                    task_id = task["_id"]
                    
                    if task["type"] == "check_attendance":
                        result = handle_check_attendance()
                        success = "error" not in result
                        msg = "Attendance checked" if success else result["error"]
                        
                    elif task["type"] == "submit_attendance":
                        setting_id = task.get("setting_id", "")
                        result = handle_submit_attendance(setting_id)
                        success = result.get("success", False)
                        msg = result.get("message", "Error submitting attendance")
                        
                    else:
                        success = False
                        msg = f"Unknown task type: {task['type']}"
                    
                    # Complete the task
                    payload = {
                        "success": success,
                        "message": msg
                    }
                    requests.post(f"{RENDER_URL}/tasks/complete/{task_id}", headers=HEADERS, json=payload)
                    print(f"Task {task_id} completed. Success: {success}")
                    
        except requests.exceptions.RequestException as e:
            print(f"Error connecting to Render: {e}")
            
        time.sleep(5)

if __name__ == "__main__":
    main()
