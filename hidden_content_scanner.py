import os
import json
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
        print("Please configure your .env file with MOODLE_USERNAME and MOODLE_PASSWORD.")
        return

    brain = MoodleBrain(USERNAME, PASSWORD)
    if not brain.authenticate(): 
        return
    
    session_code = input("\nEnter academic session (e.g. 2026/02): ").strip()
    active_courses = brain.fetch_courses_for_semester(session_code)
    
    if not active_courses:
        print("No courses found.")
        return
        
    print("\nAVAILABLE COURSES:")
    for i, course in enumerate(active_courses):
        print(f" [{i+1}] {course['fullname']}")
    print(f" [{len(active_courses)+1}] Scan ALL courses")
        
    try:
        choice = int(input("\nEnter the number of your choice: "))
    except ValueError:
        print("Invalid choice. Exiting.")
        return

    courses_to_scan = []
    if choice == len(active_courses) + 1:
        courses_to_scan = active_courses
    elif 1 <= choice <= len(active_courses):
        courses_to_scan = [active_courses[choice-1]]
    else:
        print("Invalid choice. Exiting.")
        return

    total_hidden_count = 0
    total_hidden_courses = 0

    for course in courses_to_scan:
        print(f"\n" + "="*50)
        print(f"🔍 Scanning {course['fullname']}...")
        print("="*50)
        
        contents = brain.get_course_contents(course['id'])

        # Save full raw payload for the selected course, similar to raw_data_course_*.json
        raw_filename = f"raw_data_course_{course['id']}.json"
        with open(raw_filename, "w", encoding="utf-8") as f:
            json.dump(contents, f, indent=4, ensure_ascii=False)
        print(f"💾 Saved full course JSON to '{raw_filename}'.")
        
        hidden_items = []
        hidden_count = 0
        
        for section in contents:
            section_name = section.get('name', 'General')
            section_visible = section.get('visible', 1)
            modules = section.get('modules', [])
            
            hidden_modules = []
            
            for mod in modules:
                mod_name = mod.get('name', 'Unknown Module')
                
                # A module is hidden if the module itself is marked visible=0, 
                # uservisible=false, or if its parent section is hidden.
                is_mod_visible = mod.get('visible', 1)
                is_user_visible = mod.get('uservisible', True)
                
                is_hidden = (is_mod_visible == 0) or (not is_user_visible) or (section_visible == 0)
                
                if is_hidden:
                    hidden_modules.append(mod)
                    hidden_count += 1
                    total_hidden_count += 1
                    print(f"\n📂 Section: {section_name}")
                    print(f"  🚨 [HIDDEN ON Moodle UI] Module: {mod_name}")
                    
                    for file_obj in mod.get('contents', []):
                        file_type = file_obj.get('type')
                        file_name = file_obj.get('filename')
                        file_url = file_obj.get('fileurl')
                        
                        if file_type == 'file' and file_url:
                            print(f"     -> File: {file_name}")
                            print(f"     -> Link: {file_url}")
                            
            if hidden_modules:
                section_copy = section.copy()
                section_copy['modules'] = hidden_modules
                hidden_items.append(section_copy)
                
        if hidden_count > 0:
            hidden_filename = f"hidden_data_course_{course['id']}.json"
            with open(hidden_filename, "w", encoding="utf-8") as f:
                json.dump(hidden_items, f, indent=4)
            print(f"\n🎉 Scan complete for this course! Found {hidden_count} hidden modules.")
            print(f"💾 Saved filtered JSON payload with ONLY hidden modules to '{hidden_filename}'.")
            total_hidden_courses += 1
        else:
            print("\n✅ Scan complete! No hidden modules found in this course.")

    print("\n" + "="*80)
    print("FINAL SUMMARY:")
    if total_hidden_count > 0:
        print(f"Found {total_hidden_count} hidden modules across {total_hidden_courses} courses.")
        print("Checked courses with saved JSON files for the Links to download them!")
    else:
        print("Scanned all selected courses. Zero hidden modules found.")
    print("="*80)

if __name__ == '__main__':
    main()
