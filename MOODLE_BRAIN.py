import os
import requests
import re
from datetime import datetime
from typing import List, Dict, Optional

class MoodleBrain:
    def __init__(self, username: str, password: str, base_url: str = 'https://l.xmu.edu.my'):
        self.username = username
        self.password = password
        self.base_url = base_url
        self.token = None
        self.user_id = None
        
        # We need realistic headers because XMU's reverse proxy 
        # blocks requests that it thinks are from automated bots.
        self.headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Accept-Language': 'en-US,en;q=0.9'
        }

    def authenticate(self) -> bool:
        """Logs into Moodle Mobile API and gets an access token."""
        print("-> Authenticating with Moodle...")
        token_url = f"{self.base_url}/login/token.php"
        
        response = requests.post(token_url, headers=self.headers, data={
            'username': self.username,
            'password': self.password,
            'service': 'moodle_mobile_app'
        })
        
        try:
            data = response.json()
            if 'error' in data:
                print(f"[!] Login failed: {data['error']}")
                return False
                
            self.token = data['token']
            print(f"   Success! Token acquired ({self.token[:8]}...)")
            return True
            
        except requests.exceptions.JSONDecodeError:
            print("\n[!] Failed to connect to Moodle (Anti-Bot block or offline).")
            print(f"    Raw Response Header: {response.status_code}")
            return False

    def api_call(self, function_name: str, **kwargs) -> dict:
        """Helper to make a clean API call to Moodle Service Endpoint."""
        if not self.token:
            raise Exception("You must call authenticate() before making API calls.")
            
        url = f"{self.base_url}/webservice/rest/server.php"
        data = {
            'wstoken': self.token,
            'wsfunction': function_name,
            'moodlewsrestformat': 'json',
        }
        data.update(kwargs)
        
        # Moodle returns a 200 OK even if there's an application-level error
        return requests.post(url, data=data).json()

    def get_user_id(self) -> int:
        """Fetches and caches the logged-in User's ID."""
        if self.user_id:
            return self.user_id
            
        site_info = self.api_call('core_webservice_get_site_info')
        self.user_id = site_info['userid']
        print(f"-> Logged in as: {site_info['fullname']} (User ID: {self.user_id})")
        return self.user_id

    def fetch_courses_for_semester(self, semester_code: str) -> List[Dict]:
        """Fetches courses the user is enrolled in, strictly filtered by semester.
        Args:
            semester_code: The target semester (e.g., '2026/02')
        """
        user_id = self.get_user_id()
        print(f"\n-> Fetching courses for semester '{semester_code}'...")
        all_courses = self.api_call('core_enrol_get_users_courses', userid=user_id)
        
        active_courses = []
        for course in all_courses:
            name = course['fullname']
            if semester_code in name:
                active_courses.append(course)
                print(f"   [+] {name}")
                
        if not active_courses:
            print(f"   [!] No courses matched the semester code {semester_code}.")
            
        return active_courses

    def fetch_upcoming_assignments(self, course_ids: List[int]) -> List[tuple]:
        """Fetches upcoming assignments for the given list of Course IDs."""
        if not course_ids:
            return []
            
        # The Moodle Mobile API expects arrays like: courseids[0]=1, courseids[1]=2
        params = {}
        for i, cid in enumerate(course_ids):
            params[f'courseids[{i}]'] = cid
            
        print("\n-> Fetching assignment deadlines...")
        data = self.api_call('mod_assign_get_assignments', **params)
        
        if 'courses' not in data:
            return []

        upcoming = []
        now = datetime.now().timestamp()
        
        # We also need course names to display nicely, so we'll fetch them from the user's courses
        enrolled_courses = self.api_call('core_enrol_get_users_courses', userid=self.user_id)
        course_names = {c['id']: c['fullname'] for c in enrolled_courses}
        
        for course in data['courses']:
            c_name = course_names.get(course['id'], f"Course {course['id']}")
            for assign in course['assignments']:
                due_timestamp = assign.get('duedate', 0)
                if due_timestamp > now:
                    due_date = datetime.fromtimestamp(due_timestamp)
                    date_str = due_date.strftime('%Y-%m-%d %I:%M %p')
                    upcoming.append((c_name, assign['name'], date_str))
                    
        return upcoming

    def get_course_contents(self, course_id: int) -> List[Dict]:
        """Fetches the full hierarchical contents of a course."""
        if not self.token:
            raise Exception("You must call authenticate() before making API calls.")
            
        print(f"-> Fetching full contents for Course ID: {course_id}...")
        return self.api_call('core_course_get_contents', courseid=course_id)
        
    def download_file(self, file_url: str, save_path: str) -> bool:
        """Downloads a given Moodle file URL to the exact save_path."""
        if not self.token:
            return False
            
        # Moodle requires the wstoken appended to download files directly
        if '?' in file_url:
            download_url = f"{file_url}&token={self.token}"
        else:
            download_url = f"{file_url}?token={self.token}"
            
        try:
            # We use stream=True so we don't load massive PDFs entirely into memory
            with requests.get(download_url, stream=True, headers=self.headers) as r:
                r.raise_for_status()
                with open(save_path, 'wb') as f:
                    for chunk in r.iter_content(chunk_size=8192):
                        f.write(chunk)
            return True
        except Exception as e:
            print(f"   [!] Error downloading file: {e}")
            return False
