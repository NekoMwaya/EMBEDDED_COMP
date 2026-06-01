import os
import sys
from dotenv import load_dotenv
from MOODLE_BRAIN import MoodleBrain

# Fix Windows console emoji encoding issues
if sys.stdout.encoding != 'utf-8':
    sys.stdout.reconfigure(encoding='utf-8')

def main():
    load_dotenv()
    
    USERNAME = os.getenv('MOODLE_USERNAME')
    PASSWORD = os.getenv('MOODLE_PASSWORD')
    
    if not USERNAME or not PASSWORD:
        print("====== ERROR ======")
        print("Please configure your .env file with MOODLE_USERNAME and MOODLE_PASSWORD.")
        return

    # Initialize our Moodle Wrapper
    brain = MoodleBrain(USERNAME, PASSWORD)
    
    # 1. Authenticate
    if not brain.authenticate():
        print("Exiting...")
        return
        
    print("\n" + "="*50)
    print("Welcome to Moodle Auto-Tracker!")
    print("="*50)
    
    # 2. Get the Semester context from the UI
    print("Academic courses usually contain a semester code (e.g. 2025/09 or 2026/02)")
    semester_code = input("Enter your current academic session code: ").strip()
    
    # 3. Fetch courses ONLY matching that semester
    active_courses = brain.fetch_courses_for_semester(semester_code)
    
    if not active_courses:
        print("\nCould not find any courses for that semester. Double check the format!")
        return
        
    # 4. Extract IDs and fetch deadlines
    course_ids = [c['id'] for c in active_courses]
    deadlines = brain.fetch_upcoming_assignments(course_ids)
    
    print("\n" + "="*50)
    print(f"      UPCOMING DEADLINES ({semester_code})")
    print("="*50)
    
    if not deadlines:
        print("🎉 Great job! You have no upcoming assignment deadlines!")
    else:
        for course_name, task_name, due_date in deadlines:
            print(f"📚 Course: {course_name}")
            print(f"📌 Task:   {task_name}")
            print(f"⏰ Due:    {due_date}")
            print("-" * 50)
            
if __name__ == '__main__':
    main()
