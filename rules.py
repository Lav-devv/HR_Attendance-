from pathlib import Path

PHONE_BLOCK = '''
PHONE_TO_EMPLOYEE_MAP = {
    "9284206795": "Jayshri Waghmare",
    "9307769577": "Afreen Jahangir",
    "9225184110": "Vishal Kunthe",
    "9225184109": "Shivam Pandey",
    "9225184106": "Aditya Ojha",
    "7355056545": "Lav Kumar Pandey",
}

def map_phone_to_employee(val):
    raw = str(val or "").strip()
    digits = "".join(ch for ch in raw if ch.isdigit())
    last10 = digits[-10:] if len(digits) >= 10 else ""
    if last10 in PHONE_TO_EMPLOYEE_MAP and not any(ch.isalpha() for ch in raw):
        return PHONE_TO_EMPLOYEE_MAP[last10]
    return raw
'''

p = Path("rules.py")
src = p.read_text(encoding="utf-8")
if "def map_phone_to_employee" not in src:
    src = src + "\n" + PHONE_BLOCK
    target = "def apply_attendance_rules("
    idx = src.find(target)
    if idx != -1:
        ret_idx = src.rfind("\n    return ")
        if ret_idx != -1:
            src = src[:ret_idx] + '\n    if "Employee" in df.columns:\n        df["Employee"] = df["Employee"].map(map_phone_to_employee)' + src[ret_idx:]
    p.write_text(src, encoding="utf-8")
    print("Patched rules.py")
else:
    print("Already patched")