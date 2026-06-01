import os
import sys
import re
import json
from dotenv import load_dotenv
from MOODLE_BRAIN import MoodleBrain

# Fix Windows console emoji encoding issues
if sys.stdout.encoding != 'utf-8':
    sys.stdout.reconfigure(encoding='utf-8')

# Invalid characters for Windows file paths
INVALID_CHARS = r'[\\/*?:"<>|]'

def sanitize_filename(name: str) -> str:
    """Removes invalid characters to safely create folders and files."""
    cleaned = re.sub(INVALID_CHARS, '_', name).strip()
    return cleaned.rstrip('. ')

def classify_file_path(course_folder, module_name, file_name, is_assignment=False):
    """
    Implements the custom strict formatting logic requested by the user.
    Returns the absolute directory path where this file should be saved.
    """
    # Lowercase strings for easier regex tracking
    name_lower = f"{module_name} {file_name}".lower()
    
    classification_folder = None
    subfolder = None
    
    # Check "Lab" category (Highest priority since some assignments are actually labs)
    if 'lab' in name_lower:
        classification_folder = "Lab"
        # Try to find a specific lab number like "Lab 1", "lab 2"
        match = re.search(r'lab\s*(\d+)', name_lower)
        if match:
            subfolder = f"Lab {match.group(1)}"
        else:
            subfolder = sanitize_filename(module_name)
            
    # Check "Group Assignments" category
    elif is_assignment and 'group' in name_lower:
        classification_folder = "Group Assignments"
        # Try to extract assignment number
        match = re.search(r'(assignment|ass)\s*(\d+)', name_lower)
        if match:
            subfolder = f"Group Assignment {match.group(2)}"
        else:
            subfolder = sanitize_filename(module_name)
            
    # Check "Individual Assignments" category
    elif is_assignment:
        classification_folder = "Individual Assignments"
        # Try to extract assignment number
        match = re.search(r'(assignment|ass)\s*(\d+)', name_lower)
        if match:
            subfolder = f"Individual Assignment {match.group(2)}"
        else:
            subfolder = sanitize_filename(module_name)
            
    # Otherwise, it falls under "Chapters" structure containing lectures/tutorials
    else:
        classification_folder = "Chapters"
        subfolder = sanitize_filename(module_name)

    # Build the final directory hierarchy
    target_dir = os.path.join(course_folder, classification_folder)
    if subfolder:
        target_dir = os.path.join(target_dir, subfolder)
        
    return target_dir


def save_raw_course_json(course_id, course_contents):
    """Saves full course contents to a raw JSON file similar to raw_data_course_*.json."""
    raw_filename = f"raw_data_course_{course_id}.json"
    with open(raw_filename, "w", encoding="utf-8") as f:
        json.dump(course_contents, f, indent=4, ensure_ascii=False)
    print(f"   -> Saved full course JSON: {raw_filename}")

def download_course_materials(brain, course, session_code_safe):
    """Fetches course contents + assignments and puts them into the specified hierarchy."""
    course_name_safe = sanitize_filename(course['fullname'].split(session_code_safe)[0].strip())
    course_folder = f"{course_name_safe}_{session_code_safe.replace('/', '_')}"
    
    if not os.path.exists(course_folder):
        os.makedirs(course_folder)
        
    print(f"\n🚀 Downloading materials for: {course['fullname']}")
    
    # 1. Fetch Assignments logic (they are stored slightly differently than normal course files)
    print("   -> Scanning for Assignments...")
    assignment_data = brain.api_call('mod_assign_get_assignments', **{'courseids[0]': course['id']})
    
    if 'courses' in assignment_data and assignment_data['courses']:
        for assign in assignment_data['courses'][0].get('assignments', []):
            mod_name = assign['name']
            
            # Assignments have "introattachments" (files attached to the prompt like rubrics)
            for file_obj in assign.get('introattachments', []):
                file_name = file_obj.get('filename')
                file_url = file_obj.get('fileurl')
                
                if not file_url or not file_name: continue
                
                target_dir = classify_file_path(course_folder, mod_name, file_name, is_assignment=True)
                if not os.path.exists(target_dir):
                    os.makedirs(target_dir)
                    
                save_path = os.path.join(target_dir, sanitize_filename(file_name))
                
                if not os.path.exists(save_path):
                    print(f"      [Downloading] {file_name} -> {target_dir}")
                    brain.download_file(file_url, save_path)
                else:
                    print(f"      [Skipping] {file_name} (Already exists)")
                    
    # 2. Fetch standard course modules/files (Lectures, Tutorials, Labs not classified as assignments)
    print("   -> Scanning Course Sections (Files/Folders)...")
    course_contents = brain.get_course_contents(course['id'])
    save_raw_course_json(course['id'], course_contents)
    
    for section in course_contents:
        section_name = section.get('name', 'General')
        
        for module in section.get('modules', []):
            mod_name = module.get('name', 'Unknown Module')
            
            # Module types 'resource' (Files) or 'folder' (Folders) contain the actual files
            if module.get('modname') in ['resource', 'folder']:
                for file_obj in module.get('contents', []):
                    # We only care about files, not linked URLs
                    if file_obj.get('type') != 'file':
                        continue
                        
                    file_name = file_obj.get('filename')
                    file_url = file_obj.get('fileurl')
                    
                    if not file_url or not file_name: continue
                    
                    target_dir = classify_file_path(course_folder, section_name, file_name, is_assignment=False)
                    if not os.path.exists(target_dir):
                        os.makedirs(target_dir)

                    save_path = os.path.join(target_dir, sanitize_filename(file_name))
                    
                    if not os.path.exists(save_path):
                        print(f"      [Downloading] {file_name} -> {target_dir}")
                        brain.download_file(file_url, save_path)
                    else:
                        print(f"      [Skipping] {file_name} (Already exists)")


def main():
    load_dotenv()
    USERNAME = os.getenv('MOODLE_USERNAME')
    PASSWORD = os.getenv('MOODLE_PASSWORD')
    
    if not USERNAME or not PASSWORD:
        print("Please configure your .env file with MOODLE_USERNAME and MOODLE_PASSWORD.")
        return

    brain = MoodleBrain(USERNAME, PASSWORD)
    if not brain.authenticate(): return
        
    print("\n" + "="*50)
    print("Welcome to Moodle Course Downloader!")
    print("="*50)
    
    # 1. Ask user academic session
    session_code = input("\nEnter academic session (e.g. 2026/02): ").strip()
    
    # 2. Display all courses with that academic session
    active_courses = brain.fetch_courses_for_semester(session_code)
    
    if not active_courses:
        print("\nCould not find any courses for that semester.")
        return
        
    print("\n" + "="*50)
    print("AVAILABLE COURSES:")
    for i, course in enumerate(active_courses):
        print(f" [{i+1}] {course['fullname']}")
    print(f" [{len(active_courses)+1}] Download ALL courses")
    print("="*50)
    
    # 3. Ask user to choose
    try:
        choice = int(input("\nEnter the number of your choice: "))
    except ValueError:
        print("Invalid choice. Exiting.")
        return
        
    if choice == len(active_courses) + 1:
        # Download all
        for course in active_courses:
            download_course_materials(brain, course, session_code)
    elif 1 <= choice <= len(active_courses):
        # Download specific course
        course = active_courses[choice-1]
        download_course_materials(brain, course, session_code)
    else:
        print("Invalid choice. Exiting.")
    
    print("\n🎉 All downloads completed!")

if __name__ == '__main__':
    main()
