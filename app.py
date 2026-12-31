import os
import re
import json
import time
import base64
import hashlib
import zipfile
import inspect
import calendar
from datetime import date, datetime, timedelta
import urllib.request
import urllib.error
import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

import rules
from parser import parse_chat
from report import generate_shareable_report
import auth

LOGO_PATH = "logo.png"
REVIEWED_FILE = "reviewed_overrides.json"
ATTENDANCE_REQUESTS_FILE = "attendance_requests.json"
LEAVE_REQUESTS_FILE = "leave_requests.json"
SHARED_DATA_DIR = os.path.join("workspaces", "_shared_attendance")
REQUEST_UPLOADS_DIR = os.path.join(SHARED_DATA_DIR, "request_uploads")
SHARED_ZIP_FILENAME = "latest_attendance.zip"
REPO_SHARED_ZIP_PATH = "shared_data/latest_attendance.zip"
ADMIN_ACCOUNTS_FALLBACK_FILE = os.path.join("workspaces", "_auth_admins.json")

MAX_ZIP_MB = 50
MAX_PROOF_MB = 15
MAX_REQUEST_ROWS = 100

PHONE_TO_EMPLOYEE_MAP = {
    "9284206795": "Jayshri Waghmare",
    "9307769577": "Afreen Jahangir",
    "9225184110": "Vishal Kunthe",
    "9225184109": "Shivam Pandey",
    "9225184106": "Aditya Ojha",
    "7355056545": "Lav Kumar Pandey",
    "9284206700": "Abhishek Satendra Singh",
}

NAME_ALIAS_TO_EMPLOYEE_MAP = {
    "jayshri waghmare": "Jayshri Waghmare",
    "jaishree": "Jayshri Waghmare",
    "jayshri": "Jayshri Waghmare",
    "afreen jahangir": "Afreen Jahangir",
    "afreen": "Afreen Jahangir",
    "sumaira": "Afreen Jahangir",
    "vishal kunthe": "Vishal Kunthe",
    "vishal tn": "Vishal Kunthe",
    "vishal": "Vishal Kunthe",
    "shivam pandey": "Shivam Pandey",
    "shivam tn": "Shivam Pandey",
    "shivam": "Shivam Pandey",
    "aditya ojha": "Aditya Ojha",
    "aditya tyagi tn": "Aditya Ojha",
    "aditya tyagi": "Aditya Ojha",
    "aditya": "Aditya Ojha",
    "lav kumar pandey": "Lav Kumar Pandey",
    "lav pandey": "Lav Kumar Pandey",
    "lav": "Lav Kumar Pandey",
    "you": "Lav Kumar Pandey",
    "abhishek satendra singh": "Abhishek Satendra Singh",
    "abhishek singh": "Abhishek Satendra Singh",
    "abhishek": "Abhishek Satendra Singh",
}

_MAPPING_VERSION = hashlib.sha256(
    json.dumps(
        {"phone": PHONE_TO_EMPLOYEE_MAP, "alias": NAME_ALIAS_TO_EMPLOYEE_MAP},
        sort_keys=True,
    ).encode("utf-8")
).hexdigest()[:12]

EMPLOYEE_ID_MAP = {
    "shivam pandey": "TN001",
    "vishal kunthe": "TN003",
    "jayshri waghmare": "TN004",
    "abhishek satendra singh": "TN007",
    "afreen jahangir": "TN010",
}

DAILY_REGISTER_STATUS_TO_CODE = {
    "Present": "P",
    "Reviewed": "P",
    "Late": "P",
    "Half Day": "PL",
    "Approved Leave": "AL",
    "Weekly Off": "WO",
    "Weekly off": "WO",
    "Worked Off": "WOW",
    "Worked off": "WOW",
    "Annual Leave": "AL",
    "Annual leave": "AL",
    "Saved Off": "CO",
    "Saved off": "CO",
    "Unpaid": "LWP",
    "Absent": "LWP",
    "Holiday": "H",
    "Other Paid Leave": "PL",
    "Other paid leave": "PL",
    "Pending review": "—",
    "Pending Review": "—",
}

DAILY_REGISTER_LEGENDS = [
    ("P", "Present"),
    ("WO", "Weekly off"),
    ("WOW", "Worked off"),
    ("AL", "Annual leave"),
    ("CO", "Saved off"),
    ("LWP", "Unpaid"),
    ("H", "Holiday"),
    ("PL", "Other paid leave"),
]

SHIFT_CUTOFF_MINUTES = 9 * 60 + 30

st.set_page_config(
    page_title="TechNaka Attendance Analyzer",
    page_icon=LOGO_PATH if os.path.exists(LOGO_PATH) else "📊",
    layout="wide",
    initial_sidebar_state="collapsed",
)


def _extract_last10_phone(raw_value) -> str:
    digits = re.sub(r"\D", "", str(raw_value or ""))
    return digits[-10:] if len(digits) >= 10 else ""


def _resolve_sender_display_name(sender_val) -> str:
    raw = str(sender_val or "").strip()
    if not raw:
        return raw

    raw_clean = re.sub(r"[\u200e\u200f\u202a-\u202e\u202f\xa0]", "", raw).strip()

    last10 = _extract_last10_phone(raw_clean)
    if last10 in PHONE_TO_EMPLOYEE_MAP:
        return PHONE_TO_EMPLOYEE_MAP[last10]

    m = re.search(r"(?<!\d)(?:91)?([6-9]\d{9})(?!\d)", raw_clean)
    if m and m.group(1) in PHONE_TO_EMPLOYEE_MAP:
        return PHONE_TO_EMPLOYEE_MAP[m.group(1)]

    norm = re.sub(r"\s+", " ", raw_clean).strip().lower()
    if norm in NAME_ALIAS_TO_EMPLOYEE_MAP:
        return NAME_ALIAS_TO_EMPLOYEE_MAP[norm]

    return raw_clean


def _apply_phone_name_mapping(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or df.empty:
        return df
    out = df.copy()
    for col in ("Employee", "Sender", "Author", "Name"):
        if col in out.columns:
            out[col] = out[col].map(_resolve_sender_display_name)
    return out


def _ensure_default_employees_csv(emp_path: str) -> None:
    if os.path.exists(emp_path):
        return
    folder = os.path.dirname(emp_path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    default_df = pd.DataFrame(
        [{"Employee": name, "Phone": phone} for phone, name in PHONE_TO_EMPLOYEE_MAP.items()]
    )
    default_df.to_csv(emp_path, index=False)


def _load_json_dict(path: str) -> dict:
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
    return {}


def _save_json_dict(path: str, data: dict) -> None:
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def _load_json_list(path: str) -> list:
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    return data
        except Exception:
            pass
    return []


def _save_json_list(path: str, data: list) -> None:
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def _save_request_proof(uploaded_file, prefix: str) -> str:
    if uploaded_file is None:
        return ""
    if uploaded_file.size > MAX_PROOF_MB * 1024 * 1024:
        return ""
    os.makedirs(REQUEST_UPLOADS_DIR, exist_ok=True)
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", uploaded_file.name or "proof")
    fname = f"{prefix}_{date.today().isoformat()}_{int(time.time())}_{safe_name}"
    out_path = os.path.join(REQUEST_UPLOADS_DIR, fname)
    with open(out_path, "wb") as f:
        f.write(uploaded_file.getbuffer())
    return fname


def _hash_password(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest()


def _list_admins_safe() -> list[str]:
    admins = set()
    if hasattr(auth, "list_admin_usernames"):
        try:
            for u in auth.list_admin_usernames():
                if u:
                    admins.add(str(u).strip())
        except Exception:
            pass
    fallback = _load_json_dict(ADMIN_ACCOUNTS_FALLBACK_FILE)
    admins.update(fallback.keys())
    admins.add("adminops@123")
    return sorted(admins)


def _create_admin_safe(actor_role: str, admin_id: str, password: str, display_name: str = "") -> tuple[bool, str]:
    if actor_role != "admin":
        return False, "Only an admin can create another admin account."
    clean_id = (admin_id or "").strip()
    if "admin" not in clean_id.lower():
        return False, "Admin ID must include 'admin' (e.g., admin_ravi)."
    if len(password or "") < 6:
        return False, "Admin password must be at least 6 characters."

    if hasattr(auth, "create_admin_account"):
        try:
            ok, msg = auth.create_admin_account(actor_role, clean_id, password, employee_name=display_name)
            if ok:
                return True, msg
        except Exception:
            pass

    fallback = _load_json_dict(ADMIN_ACCOUNTS_FALLBACK_FILE)
    if clean_id in fallback:
        return False, "Admin ID already exists."
    fallback[clean_id] = {
        "role": "admin",
        "employee_name": display_name.strip() or clean_id,
        "password_hash": _hash_password(password),
    }
    _save_json_dict(ADMIN_ACCOUNTS_FALLBACK_FILE, fallback)
    return True, f"Admin account '{clean_id}' created."


def _reset_admin_password_safe(actor_role: str, target_admin: str, new_password: str) -> tuple[bool, str]:
    if actor_role != "admin":
        return False, "Only an admin can change another admin's password."
    clean_target = (target_admin or "").strip()
    if not clean_target:
        return False, "Select a valid admin account."
    if len(new_password or "") < 6:
        return False, "New password must be at least 6 characters."

    handled = False
    if hasattr(auth, "admin_reset_admin_password"):
        try:
            ok, msg = auth.admin_reset_admin_password(actor_role, clean_target, new_password)
            if ok:
                handled = True
        except Exception:
            handled = False

    fallback = _load_json_dict(ADMIN_ACCOUNTS_FALLBACK_FILE)
    existing = fallback.get(clean_target, {"role": "admin", "employee_name": clean_target})
    existing["password_hash"] = _hash_password(new_password)
    fallback[clean_target] = existing
    _save_json_dict(ADMIN_ACCOUNTS_FALLBACK_FILE, fallback)
    return True, f"Password updated for admin '{clean_target}'." if handled or True else "Updated."


def _authenticate_safe(username: str, password: str) -> tuple[bool, dict | None]:
    clean_user = (username or "").strip()
    fallback = _load_json_dict(ADMIN_ACCOUNTS_FALLBACK_FILE)
    if clean_user in fallback and fallback[clean_user].get("password_hash") == _hash_password(password or ""):
        return True, {
            "username": clean_user,
            "role": "admin",
            "employee_name": fallback[clean_user].get("employee_name", clean_user),
        }
    return auth.authenticate_user(clean_user, password)


def _normalize_emp_key(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip()).lower()


def _row_has_media(row) -> bool:
    for col in ("Has Media", "has_media", "Media", "media", "Attachment", "Evidence", "Selfie"):
        if col in row and row[col] is not None:
            val = row[col]
            if isinstance(val, bool):
                if val:
                    return True
            elif isinstance(val, (int, float)):
                if val > 0:
                    return True
            else:
                s = str(val).strip().lower()
                if s in ("true", "1", "yes", "y", "verified", "present", "attached"):
                    return True
                if s and s not in ("false", "0", "no", "n", "none", "nan", "missing", "—"):
                    return True

    for col in ("Message", "Raw Message", "Text", "Content"):
        if col in row and row[col]:
            txt = str(row[col]).lower()
            if any(
                tok in txt
                for tok in (
                    "<media omitted>",
                    "image omitted",
                    "video omitted",
                    "img-",
                    "vid-",
                    "stk-",
                    "ptt-",
                    "aud-",
                    "gps",
                    "maps.google",
                    "location:",
                    "lat:",
                    "lng:",
                )
            ):
                return True
    return False


def _parse_verified_employees_from_summary(summary_text: str) -> set[str]:
    verified = set()
    if not summary_text:
        return verified
    for line in str(summary_text).splitlines():
        low = line.lower()
        if "verified" in low or "📷" in line:
            clean = re.sub(r"^\s*[-*•]+\s*", "", line)
            emp = clean.split(":", 1)[0].strip()
            if emp:
                verified.add(_normalize_emp_key(_resolve_sender_display_name(emp)))
    return verified


def _parse_time_to_minutes(time_val) -> int | None:
    if time_val is None:
        return None
    s = str(time_val).strip()
    if not s or s == "—":
        return None
    s = s.replace("\u202f", " ").replace("\xa0", " ").strip()
    for fmt in ("%I:%M:%S %p", "%I:%M %p", "%H:%M:%S", "%H:%M"):
        try:
            dt = datetime.strptime(s.upper(), fmt)
            return dt.hour * 60 + dt.minute
        except ValueError:
            continue
    m = re.search(r"(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(AM|PM)?", s, flags=re.IGNORECASE)
    if not m:
        return None
    hr = int(m.group(1))
    mn = int(m.group(2))
    ampm = (m.group(4) or "").upper()
    if ampm == "PM" and hr != 12:
        hr += 12
    elif ampm == "AM" and hr == 12:
        hr = 0
    if hr > 23 or mn > 59:
        return None
    return hr * 60 + mn


def _compute_punctuality(time_val) -> str:
    mins = _parse_time_to_minutes(time_val)
    if mins is None:
        return "Unknown"
    return "Late" if mins > SHIFT_CUTOFF_MINUTES else "On time"


def _expand_date_range(start_d: date, end_d: date) -> list[str]:
    if end_d < start_d:
        start_d, end_d = end_d, start_d
    days = []
    cur = start_d
    while cur <= end_d:
        days.append(cur.isoformat())
        cur += timedelta(days=1)
    return days


def _build_approved_leave_lookup(leave_reqs: list[dict]) -> dict[tuple[str, str], dict]:
    lookup: dict[tuple[str, str], dict] = {}
    for req in leave_reqs:
        if str(req.get("status", "")).strip() != "Approved":
            continue
        emp_display = _resolve_sender_display_name(str(req.get("employee", "")).strip())
        emp_norm = _normalize_emp_key(emp_display)
        if not emp_norm:
            continue
        try:
            s_date = date.fromisoformat(str(req.get("start_date", "")).strip())
            e_date = date.fromisoformat(str(req.get("end_date", "")).strip())
        except ValueError:
            continue
        is_half = "half" in str(req.get("leave_type", "")).lower() or float(req.get("days", 1)) == 0.5
        status_label = "Half Day" if is_half else "Approved Leave"
        approver = str(req.get("action_by", "Admin")).strip() or "Admin"
        for d_iso in _expand_date_range(s_date, e_date):
            lookup[(d_iso, emp_norm)] = {
                "status": status_label,
                "approved_by": approver,
                "employee_display": emp_display,
            }
    return lookup


def _apply_approved_leaves_to_df(df: pd.DataFrame, leave_lookup: dict[tuple[str, str], dict]) -> pd.DataFrame:
    if not leave_lookup or df.empty:
        return df
    work_df = df.copy()
    work_df["_date_str"] = work_df["Date"].astype(str).str.strip()
    work_df["_emp_norm"] = work_df["Employee"].astype(str).map(_normalize_emp_key)
    for idx, row in work_df.iterrows():
        pair = (row["_date_str"], row["_emp_norm"])
        if pair in leave_lookup:
            meta = leave_lookup[pair]
            work_df.at[idx, "Status"] = meta["status"]
            work_df.at[idx, "Reviewed By"] = meta["approved_by"]
    return work_df.drop(columns=["_date_str", "_emp_norm"], errors="ignore")


def _build_monthly_percentage_df(df: pd.DataFrame, selected_month: str) -> tuple[pd.DataFrame, int, str]:
    if df.empty or "Date" not in df.columns or "Employee" not in df.columns:
        return pd.DataFrame(), 0, ""
    m_df = df[df["Date"].astype(str).str.startswith(selected_month)].copy()
    if m_df.empty:
        return pd.DataFrame(), 0, ""

    m_df["Employee"] = m_df["Employee"].map(_resolve_sender_display_name)
    unique_days = sorted(m_df["Date"].astype(str).unique())
    working_days = max(len(unique_days), int(m_df.groupby("Employee")["Date"].nunique().max()))

    rows = []
    wa_lines = [f"*Monthly Attendance Summary ({selected_month})*", f"_Total Working Days: {working_days}_", ""]
    for emp, grp in m_df.groupby("Employee", dropna=False):
        statuses = grp["Status"].astype(str)
        present = int(statuses.isin(["Present", "Reviewed"]).sum())
        late = int((statuses == "Late").sum())
        half_day = int((statuses == "Half Day").sum())
        approved_leave = int((statuses == "Approved Leave").sum())
        pending = int((statuses == "Pending review").sum())
        effective_present = present + (0.5 * half_day) + approved_leave
        absent = max(0, working_days - int(round(effective_present + pending)))
        pct = round((effective_present / working_days) * 100, 2) if working_days else 0.0
        rows.append(
            {
                "Employee": str(emp),
                "Total Working Days": working_days,
                "Present": present,
                "Late": late,
                "Approved Leave": approved_leave,
                "Pending Review": pending,
                "Absent": absent,
                "Attendance %": pct,
            }
        )
        dot = "🟢" if pct >= 75 else ("🟡" if pct >= 40 else "🔴")
        wa_lines.append(f"{dot} *{emp}*: *{pct:.1f}%* (Present: {present}, Late: {late}, Leave: {approved_leave}, Absent: {absent})")

    out = pd.DataFrame(rows).sort_values(["Attendance %", "Employee"], ascending=[False, True]).reset_index(drop=True)
    return out, working_days, "\n".join(wa_lines)


def _render_daily_register_section(df: pd.DataFrame, selected_month: str) -> None:
    try:
        year_s, month_s = str(selected_month).split("-")
        year, month = int(year_s), int(month_s)
    except Exception:
        today = date.today()
        year, month = today.year, today.month

    num_days = calendar.monthrange(year, month)[1]
    days = [date(year, month, d) for d in range(1, num_days + 1)]

    st.markdown("<div style='height:14px;'></div>", unsafe_allow_html=True)
    with st.container(border=True):
        hdr_l, hdr_r = st.columns([7.2, 2.8])
        with hdr_l:
            st.markdown(
                f"**Daily register**  \n<span style='color:#64748B;font-size:12.5px;'>"
                f"{'Daily attendance matrix for ' + calendar.month_name[month] + ' ' + str(year) if not df.empty else 'No software extract imported yet.'}"
                f"</span>",
                unsafe_allow_html=True,
            )

        lookup: dict[tuple[str, date], str] = {}
        emp_set: set[str] = set()

        if not df.empty and {"Employee", "Date"}.issubset(df.columns):
            m_df = df[df["Date"].astype(str).str.startswith(f"{year:04d}-{month:02d}")].copy()
            for _, row in m_df.iterrows():
                emp = _resolve_sender_display_name(str(row.get("Employee", "")).strip())
                if not emp:
                    continue
                try:
                    d_obj = date.fromisoformat(str(row.get("Date", "")).strip())
                except ValueError:
                    continue
                status_val = str(row.get("Status", "")).strip()
                code = DAILY_REGISTER_STATUS_TO_CODE.get(status_val, "—")
                emp_set.add(emp)
                lookup[(emp, d_obj)] = code

        if not df.empty:
            for mapped_name in PHONE_TO_EMPLOYEE_MAP.values():
                emp_set.add(mapped_name)

        all_emps = sorted(emp_set)
        with hdr_r:
            selected_emp_filter = st.selectbox(
                "Filter employees",
                options=["All employees"] + all_emps,
                index=0,
                label_visibility="collapsed",
                key=f"daily_register_emp_filter_{year}_{month}",
            )

        display_emps = all_emps if selected_emp_filter == "All employees" else [selected_emp_filter]

        thead_cells = ['<th class="dr-emp-col">Employee</th>']
        for d in days:
            wk = d.strftime("%a")
            wk_cls = "dr-wknd" if d.weekday() >= 5 else ""
            thead_cells.append(
                f'<th class="{wk_cls}"><div class="dr-day-num">{d.day}</div><div class="dr-day-wk">{wk}</div></th>'
            )

        tbody_rows = []
        if not display_emps:
            tbody_rows.append(
                f'<tr><td class="dr-emp-col">No employees</td><td colspan="{num_days}" class="dr-empty-cell">—</td></tr>'
            )
        else:
            for emp in display_emps:
                emp_id = EMPLOYEE_ID_MAP.get(_normalize_emp_key(emp), "")
                id_html = f'<div class="dr-emp-id">{emp_id}</div>' if emp_id else ""
                cells = [f'<td class="dr-emp-col"><div class="dr-emp-name">{emp}</div>{id_html}</td>']
                for d in days:
                    code = lookup.get((emp, d), "—")
                    wk_cls = "dr-wknd" if (d.weekday() >= 5 and code == "—") else ""
                    code_cls = f"dr-code-{code}" if code != "—" else "dr-code-dash"
                    cells.append(f'<td class="{wk_cls}"><span class="{code_cls}">{code}</span></td>')
                tbody_rows.append(f"<tr>{''.join(cells)}</tr>")

        legend_html = "".join(
            f'<span class="dr-legend-item"><b>{code}</b> {label}</span>'
            for code, label in DAILY_REGISTER_LEGENDS
        )

        st.markdown(
            f"""
            <div class="dr-wrap">
              <table class="dr-table">
                <thead><tr>{''.join(thead_cells)}</tr></thead>
                <tbody>{''.join(tbody_rows)}</tbody>
              </table>
            </div>
            <div class="dr-legend">{legend_html}</div>
            """,
            unsafe_allow_html=True,
        )


def _get_secret_or_env(key: str) -> str:
    try:
        if key in st.secrets:
            val = str(st.secrets[key]).strip()
            if val:
                return val
    except Exception:
        pass
    return os.environ.get(key, "").strip()


def _sync_zip_to_github(zip_bytes: bytes, uploaded_by: str, actor_role: str) -> tuple[bool, str]:
    if actor_role != "admin":
        return False, "Only admins can sync attendance ZIP files."
    token = _get_secret_or_env("GITHUB_TOKEN")
    repo = _get_secret_or_env("GITHUB_REPO")
    branch = _get_secret_or_env("GITHUB_BRANCH") or "main"
    if not token or not repo:
        return False, "Saved locally in workspace (reflected immediately)."
    api_url = f"https://api.github.com/repos/{repo}/contents/{REPO_SHARED_ZIP_PATH}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "TechNaka-Attendance-Analyzer",
    }
    existing_sha = None
    try:
        req = urllib.request.Request(f"{api_url}?ref={branch}", headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=5) as resp:
            existing_sha = json.loads(resp.read().decode("utf-8")).get("sha")
    except urllib.error.HTTPError as e:
        if e.code != 404:
            return False, f"GitHub lookup error ({e.code})"
    except Exception as e:
        return False, f"GitHub sync failed: {e}"

    payload = {
        "message": f"Update attendance ZIP by {uploaded_by}",
        "content": base64.b64encode(zip_bytes).decode("ascii"),
        "branch": branch,
    }
    if existing_sha:
        payload["sha"] = existing_sha
    try:
        put_req = urllib.request.Request(
            api_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={**headers, "Content-Type": "application/json"},
            method="PUT",
        )
        with urllib.request.urlopen(put_req, timeout=8):
            return True, "Synced to GitHub & shared workspace."
    except Exception as e:
        return False, f"GitHub upload failed: {e}"


def _resolve_active_zip(primary_workspace_zip: str, shared_zip_path: str) -> str | None:
    candidates = [shared_zip_path, primary_workspace_zip]
    for adm in _list_admins_safe():
        candidates.append(os.path.join(auth.get_user_workspace(adm), SHARED_ZIP_FILENAME))
    existing = [p for p in candidates if p and os.path.exists(p)]
    if not existing:
        return None
    newest = max(existing, key=lambda p: os.path.getmtime(p))
    if newest != shared_zip_path:
        os.makedirs(os.path.dirname(shared_zip_path), exist_ok=True)
        with open(newest, "rb") as src, open(shared_zip_path, "wb") as dst:
            dst.write(src.read())
    return shared_zip_path


def _fallback_attendance_from_chat(chat_df: pd.DataFrame) -> pd.DataFrame:
    df = chat_df.copy()
    sender_col = next((c for c in ("Employee", "Sender", "Author", "Name") if c in df.columns), None)
    if sender_col and sender_col != "Employee":
        df["Employee"] = df[sender_col]
    elif "Employee" not in df.columns:
        df["Employee"] = "Unknown"

    if "Date" not in df.columns:
        if "Timestamp" in df.columns:
            ts = pd.to_datetime(df["Timestamp"], errors="coerce")
            df["Date"] = ts.dt.strftime("%Y-%m-%d")
        else:
            df["Date"] = date.today().isoformat()

    if "Time" not in df.columns:
        if "Timestamp" in df.columns:
            ts = pd.to_datetime(df["Timestamp"], errors="coerce")
            df["Time"] = ts.dt.strftime("%I:%M:%S %p")
        else:
            df["Time"] = "—"

    df = df.dropna(subset=["Date"]).sort_values(["Date", "Employee", "Time"])
    first_df = df.groupby(["Date", "Employee"], as_index=False).first()
    if "Status" not in first_df.columns:
        first_df["Status"] = "Present"
    return first_df


@st.cache_data(show_spinner=False)
def _load_parsed_attendance_cached(
    zip_path: str,
    zip_mtime_ns: int,
    zip_size: int,
    emp_mtime_ns: int,
    workspace_dir: str,
    mapping_version: str = _MAPPING_VERSION,
):
    with zipfile.ZipFile(zip_path, "r") as z:
        all_files = [n for n in z.namelist() if not n.startswith("__MACOSX/") and not n.endswith("/")]
        txt_files = [n for n in all_files if n.lower().endswith(".txt")]
        if not txt_files:
            return pd.DataFrame(), f"No .txt chat file found inside ZIP. Files detected: {all_files}"
        target_txt = next((n for n in txt_files if "_chat.txt" in n.lower()), txt_files[0])
        with z.open(target_txt) as f:
            raw_bytes = f.read()

    chat_df = parse_chat(raw_bytes)
    if chat_df.empty:
        return pd.DataFrame(), "Chat file opened, but no valid messages matched the date/time format."

    chat_df = _apply_phone_name_mapping(chat_df)

    rule_fn = (
        getattr(rules, "apply_attendance_rules", None)
        or getattr(rules, "evaluate_attendance", None)
        or getattr(rules, "process_attendance", None)
    )
    if callable(rule_fn):
        try:
            sig = inspect.signature(rule_fn)
            df = rule_fn(chat_df, workspace_dir=workspace_dir) if "workspace_dir" in sig.parameters else rule_fn(chat_df)
        except Exception:
            df = _fallback_attendance_from_chat(chat_df)
    else:
        df = _fallback_attendance_from_chat(chat_df)

    df = _apply_phone_name_mapping(df)
    return df, ""


def _reset_auth_state() -> None:
    st.session_state.authenticated = False
    st.session_state.username = None
    st.session_state.role = "viewer"
    st.session_state.employee_name = ""
    st.session_state.admin_panel_open = False


def _pill_html(label: str, kind: str) -> str:
    palette = {
        "ok": ("#ECFDF5", "#047857", "#A7F3D0"),
        "warn": ("#FFFBEB", "#B45309", "#FDE68A"),
        "bad": ("#FEF2F2", "#BE123C", "#FECDD3"),
        "info": ("#EEF2FF", "#4338CA", "#C7D2FE"),
    }
    bg, fg, br = palette.get(kind, palette["info"])
    return (
        f"<span style='display:inline-flex;align-items:center;gap:5px;padding:3px 10px;"
        f"border-radius:999px;font-size:12px;font-weight:600;background:{bg};color:{fg};"
        f"border:1px solid {br};'>● {label}</span>"
    )


def _render_requests_html_table(rows: list[dict], kind: str = "att") -> None:
    if not rows:
        st.info("No requests.")
        return
    html_rows = []
    for i, r in enumerate(rows[-MAX_REQUEST_ROWS:], start=1):
        emp = _resolve_sender_display_name(str(r.get("employee", "")))
        requester = str(r.get("requested_by_name") or r.get("submitted_by") or "—")
        status_val = str(r.get("status", "Pending"))
        reason = str(r.get("reason", ""))
        proof = str(r.get("attachment", "") or "—")
        action_by = str(r.get("action_by", "") or "—")
        kind_pill = "info" if status_val == "Pending" else ("ok" if status_val in ("Reviewed", "Approved") else "bad")
        if kind == "att":
            dt_col = str(r.get("date", ""))
            html_rows.append(
                f"<tr><td>#{i}</td><td><b>{emp}</b></td><td>{requester}</td><td>{dt_col}</td>"
                f"<td>{reason}</td><td>{proof}</td><td>{_pill_html(status_val, kind_pill)}</td><td>{action_by}</td></tr>"
            )
        else:
            ltype = str(r.get("leave_type", ""))
            rng = f"{r.get('start_date', '')} → {r.get('end_date', '')} ({r.get('days', 1)}d)"
            html_rows.append(
                f"<tr><td>#{i}</td><td><b>{emp}</b></td><td>{requester}</td><td>{ltype}</td><td>{rng}</td>"
                f"<td>{reason}</td><td>{proof}</td><td>{_pill_html(status_val, kind_pill)}</td><td>{action_by}</td></tr>"
            )
    headers = (
        "<th>#</th><th>Employee</th><th>Raised By</th><th>Date</th><th>Reason</th><th>Attachment</th><th>Status</th><th>Action By</th>"
        if kind == "att"
        else "<th>#</th><th>Employee</th><th>Raised By</th><th>Type</th><th>Dates</th><th>Reason</th><th>Attachment</th><th>Status</th><th>Action By</th>"
    )
    st.markdown(
        f"<div style='overflow-x:auto;'><table class='tn-table'><thead><tr>{headers}</tr></thead><tbody>{''.join(html_rows)}</tbody></table></div>",
        unsafe_allow_html=True,
    )


def _render_copy_button(text: str, label: str = "Copy WhatsApp Summary", key_id: str = "tnCopyBtn") -> None:
    escaped = json.dumps(text)
    components.html(
        f"""
        <button id="{key_id}" style="
            width:100%; background:#0F2942; color:#FFFFFF; border:none; border-radius:8px;
            padding:10px 14px; font-size:13.5px; font-weight:600; cursor:pointer;
            font-family:Inter,system-ui,sans-serif;"
            onclick='navigator.clipboard.writeText({escaped}).then(() => {{
                const b = document.getElementById("{key_id}");
                const prev = b.innerText;
                b.innerText = "✓ Copied to Clipboard";
                b.style.background = "#0D9488";
                setTimeout(() => {{ b.innerText = prev; b.style.background = "#0F2942"; }}, 1800);
            }})'>{label}</button>
        """,
        height=46,
    )


def _render_admin_panel_controls(
    current_role: str,
    private_emp_path: str,
    uploaded_zip_path: str,
    user_zip_path: str,
    current_user: str,
    prefix: str,
) -> None:
    if current_role != "admin":
        st.info("View-only access: ZIP/CSV uploads and admin account controls are restricted to admins.")
        return

    emp_seq = st.session_state.get("emp_upload_seq", 0)
    emp_upload = st.file_uploader("Upload Employees (.csv)", type=["csv"], key=f"{prefix}_emp_csv_{emp_seq}")
    if emp_upload is not None:
        emp_sig = hashlib.sha256(emp_upload.getvalue()).hexdigest()
        if st.session_state.get("last_emp_sig") != emp_sig:
            os.makedirs(os.path.dirname(private_emp_path), exist_ok=True)
            with open(private_emp_path, "wb") as f:
                f.write(emp_upload.getvalue())
            os.utime(private_emp_path, None)
            st.session_state.last_emp_sig = emp_sig
            st.session_state.emp_upload_seq = emp_seq + 1
            st.cache_data.clear()
            st.rerun()

    zip_seq = st.session_state.get("zip_upload_seq", 0)
    zip_file_input = st.file_uploader("Upload Attendance (.zip)", type=["zip"], key=f"{prefix}_att_zip_{zip_seq}")
    if zip_file_input is not None:
        if zip_file_input.size > MAX_ZIP_MB * 1024 * 1024:
            st.error(f"ZIP exceeds {MAX_ZIP_MB} MB limit.")
        else:
            zip_bytes = zip_file_input.getvalue()
            zip_sig = hashlib.sha256(zip_bytes).hexdigest()
            if st.session_state.get("last_zip_sig") != zip_sig:
                os.makedirs(os.path.dirname(uploaded_zip_path), exist_ok=True)
                os.makedirs(os.path.dirname(user_zip_path), exist_ok=True)
                with open(uploaded_zip_path, "wb") as f:
                    f.write(zip_bytes)
                with open(user_zip_path, "wb") as uf:
                    uf.write(zip_bytes)
                os.utime(uploaded_zip_path, None)
                os.utime(user_zip_path, None)
                st.session_state.last_zip_sig = zip_sig
                st.session_state.zip_upload_seq = zip_seq + 1
                st.cache_data.clear()
                _sync_zip_to_github(zip_bytes, current_user, current_role)
                st.rerun()

    st.markdown("---")
    st.markdown("**Create Another Admin Account**")
    with st.form(f"{prefix}_create_admin_form"):
        adm_id_input = st.text_input("New Admin ID (must include 'admin')")
        adm_pass_input = st.text_input("New Admin Password (min 6 chars)", type="password")
        adm_label_input = st.text_input("Display Name")
        if st.form_submit_button("Create Admin Account", type="primary", use_container_width=True):
            ok, msg = _create_admin_safe(current_role, adm_id_input, adm_pass_input, adm_label_input)
            (st.success if ok else st.error)(msg)
            if ok:
                st.rerun()

    st.markdown("**Change / Reset Admin Password**")
    admin_options = _list_admins_safe()
    with st.form(f"{prefix}_change_admin_password_form"):
        target_admin = st.selectbox("Select Admin Account", options=admin_options)
        new_adm_pass = st.text_input("New Password for Selected Admin", type="password")
        if st.form_submit_button("Change Admin Password", type="primary", use_container_width=True):
            ok, msg = _reset_admin_password_safe(current_role, target_admin, new_adm_pass)
            (st.success if ok else st.error)(msg)


st.markdown(
    """
<style>
    :root { color-scheme: light; }
    .stApp, [data-testid="stAppViewContainer"] { background: #F4F7FA !important; color: #0F172A !important; }
    [data-testid="stHeader"], [data-testid="stSidebar"], [data-testid="collapsedControl"] { display: none !important; }
    .block-container { padding-top: 0 !important; padding-bottom: 2.5rem; max-width: 1380px; }

    label, .stTextInput label, .stSelectbox label, .stMultiSelect label, .stRadio label, .stDateInput label,
    [data-testid="stWidgetLabel"], [data-testid="stWidgetLabel"] p,
    [data-testid="stWidgetLabel"] label, .stTextInput label p, .stForm label p,
    .stCaption, [data-testid="stCaptionContainer"] {
        color: #0F172A !important; -webkit-text-fill-color: #0F172A !important;
        opacity: 1 !important; font-weight: 600 !important;
    }

    [data-baseweb="input"], [data-baseweb="base-input"],
    div[data-testid="stTextInput"] div[data-baseweb="input"],
    .stTextInput input, .stTextArea textarea, .stSelectbox div[data-baseweb="select"] > div,
    .stMultiSelect div[data-baseweb="select"] > div, .stDateInput input {
        background-color: #FFFFFF !important; color: #0F172A !important;
        -webkit-text-fill-color: #0F172A !important; border-color: #CBD5E1 !important; border-radius: 8px !important;
    }
    div[data-testid="stTextInput"] button, [data-baseweb="input"] button {
        background-color: #FFFFFF !important; color: #0F172A !important;
    }
    input:-webkit-autofill, input:-webkit-autofill:hover, input:-webkit-autofill:focus, textarea:-webkit-autofill {
        -webkit-box-shadow: 0 0 0 1000px #FFFFFF inset !important; -webkit-text-fill-color: #0F172A !important;
    }
    .stTextInput input::placeholder, .stTextArea textarea::placeholder {
        color: #64748B !important; -webkit-text-fill-color: #64748B !important; opacity: 1 !important;
    }

    [data-testid="stFileUploader"], [data-testid="stFileUploaderDropzone"] {
        background-color: #FFFFFF !important; border: 1px dashed #CBD5E1 !important;
        color: #0F172A !important; border-radius: 8px !important;
    }
    [data-testid="stFileUploader"] *, [data-testid="stFileUploaderDropzone"] * {
        color: #0F172A !important; -webkit-text-fill-color: #0F172A !important;
    }
    [data-testid="stFileUploaderDropzone"] button { background-color: #FFFFFF !important; border: 1px solid #CBD5E1 !important; }

    .stButton > button, .stDownloadButton > button {
        background-color: #FFFFFF !important; color: #0F172A !important;
        -webkit-text-fill-color: #0F172A !important; border: 1px solid #CBD5E1 !important;
        border-radius: 8px !important; font-weight: 600 !important;
    }

    .stAlert, [data-testid="stAlert"], [data-testid="stNotification"], div[data-baseweb="notification"] {
        background-color: #F8FAFC !important; border: 1px solid #CBD5E1 !important;
        color: #0F172A !important; border-radius: 8px !important;
    }
    .stAlert *, [data-testid="stAlert"] *, [data-testid="stNotification"] *, div[data-baseweb="notification"] * {
        color: #0F172A !important; -webkit-text-fill-color: #0F172A !important;
    }

    div[role="radiogroup"] { gap: 6px; flex-wrap: wrap; margin: 10px 0 14px 0; }
    div[role="radiogroup"] label {
        background: #FFFFFF !important; border: 1px solid #E2E8F0 !important;
        color: #0F172A !important; -webkit-text-fill-color: #0F172A !important;
        padding: 4px 12px !important; border-radius: 999px !important; font-size: 12.5px !important; font-weight: 600 !important;
    }
    div[role="radiogroup"] label[data-checked="true"] {
        background: #0F2942 !important; border-color: #0F2942 !important;
        color: #FFFFFF !important; -webkit-text-fill-color: #FFFFFF !important;
    }

    button[data-baseweb="tab"], button[data-baseweb="tab"] p, button[data-baseweb="tab"] div,
    .stTabs [data-baseweb="tab"], .stTabs [data-baseweb="tab"] * {
        color: #334155 !important; -webkit-text-fill-color: #334155 !important; opacity: 1 !important; font-weight: 600 !important;
    }
    button[data-baseweb="tab"][aria-selected="true"],
    button[data-baseweb="tab"][aria-selected="true"] p,
    button[data-baseweb="tab"][aria-selected="true"] div {
        color: #0F2942 !important; -webkit-text-fill-color: #0F2942 !important;
        font-weight: 700 !important; border-bottom: 2px solid #0D9488 !important;
    }
    .stTabs [data-baseweb="tab-list"] { gap: 8px; border-bottom: 1px solid #E2E8F0 !important; }
    [data-testid="stTabHighlight"], [data-baseweb="tab-highlight"] { background-color: #0F2942 !important; height: 2.5px !important; }

    .tn-topbar {
        background: #0F2942; color: #FFFFFF; padding: 14px 28px;
        margin: 0 -4rem 18px -4rem; display: flex; align-items: center; justify-content: space-between;
        box-shadow: 0 1px 3px rgba(15, 23, 42, 0.12);
    }
    .tn-brand { display: flex; align-items: center; gap: 12px; }
    .tn-brand-title { font-size: 18px; font-weight: 700; color: #FFFFFF; line-height: 1.15; }
    .tn-brand-sub { font-size: 10px; letter-spacing: 0.14em; color: #94A3B8; text-transform: uppercase; }
    .tn-avatar {
        width: 32px; height: 32px; border-radius: 999px; background: #0D9488;
        color: #FFFFFF; font-weight: 700; font-size: 13px; display: inline-flex;
        align-items: center; justify-content: center; margin-left: 10px;
    }

    .tn-kicker { font-size: 11px; font-weight: 700; letter-spacing: 0.08em; color: #0D9488; text-transform: uppercase; }
    .tn-h1 { font-size: 28px; font-weight: 800; color: #0F172A; margin: 2px 0 4px 0; }
    .tn-sub { font-size: 13.5px; color: #64748B; margin-bottom: 18px; }
    .kpi-grid { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 14px; margin-bottom: 20px; }
    @media (max-width: 1100px) { .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
    .kpi-card {
        background: #FFFFFF; border: 1px solid #E2E8F0; border-radius: 12px;
        padding: 16px 18px; box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
    }
    .kpi-top { display: flex; justify-content: space-between; align-items: center; font-size: 12.5px; color: #475569; font-weight: 600; }
    .kpi-icon { width: 28px; height: 28px; border-radius: 8px; display: inline-flex; align-items: center; justify-content: center; font-size: 13px; }
    .kpi-num { font-size: 30px; font-weight: 800; color: #0F172A; margin: 8px 0 4px 0; line-height: 1; }
    .kpi-hint { font-size: 11.5px; color: #94A3B8; }

    [data-testid="stVerticalBlockBorderWrapper"] {
        background: #FFFFFF !important; border: 1px solid #E2E8F0 !important;
        border-radius: 12px !important; box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04) !important;
    }

    .tn-table { width: 100%; border-collapse: collapse; font-size: 13.5px; }
    .tn-table th {
        text-align: left; font-size: 11px; text-transform: uppercase; letter-spacing: 0.06em;
        color: #64748B; border-bottom: 1px solid #E2E8F0; padding: 10px 12px; background: #F8FAFC;
    }
    .tn-table td { padding: 12px; border-bottom: 1px solid #F1F5F9; color: #0F172A; vertical-align: middle; }
    .tn-table tr:hover td { background: #F8FAFC; }
    .tn-summary-box {
        background: #F8FAFC; border: 1px solid #E2E8F0; border-left: 3px solid #0D9488;
        border-radius: 10px; padding: 14px 16px; font-size: 13px; color: #334155;
        white-space: pre-wrap; line-height: 1.55; margin-bottom: 12px;
    }

    /* Second Dashboard: Daily Register Matrix */
    .dr-wrap {
        overflow-x: auto;
        border: 1px solid #E2E8F0;
        border-radius: 10px;
        background: #FFFFFF;
    }
    table.dr-table {
        width: 100%;
        min-width: 1160px;
        border-collapse: collapse;
        font-size: 12px;
    }
    table.dr-table th, table.dr-table td {
        border-bottom: 1px solid #F1F5F9;
        border-right: 1px solid #F1F5F9;
        padding: 8px 6px;
        text-align: center;
        white-space: nowrap;
        color: #0F172A;
    }
    table.dr-table thead th {
        background: #F8FAFC;
        font-weight: 600;
        position: sticky;
        top: 0;
        z-index: 2;
    }
    table.dr-table th.dr-emp-col, table.dr-table td.dr-emp-col {
        position: sticky;
        left: 0;
        background: #FFFFFF;
        text-align: left;
        min-width: 210px;
        padding: 10px 12px;
        border-right: 1px solid #E2E8F0;
        z-index: 3;
    }
    table.dr-table thead th.dr-emp-col {
        background: #F8FAFC;
        z-index: 4;
    }
    .dr-emp-name { font-weight: 600; font-size: 13px; color: #0F172A; line-height: 1.25; }
    .dr-emp-id { font-size: 11px; color: #64748B; margin-top: 2px; }
    .dr-day-num { font-size: 12px; font-weight: 700; color: #0F172A; }
    .dr-day-wk { font-size: 10px; font-weight: 500; color: #64748B; }
    .dr-wknd { background: #FAF9F6 !important; }
    .dr-empty-cell { color: #94A3B8 !important; }
    .dr-code-dash { color: #94A3B8; font-weight: 500; }
    .dr-code-P { color: #15803D; font-weight: 700; }
    .dr-code-WO { color: #64748B; font-weight: 600; }
    .dr-code-WOW { color: #0284C7; font-weight: 700; }
    .dr-code-AL { color: #7C3AED; font-weight: 700; }
    .dr-code-CO { color: #0D9488; font-weight: 700; }
    .dr-code-LWP { color: #DC2626; font-weight: 700; }
    .dr-code-H { color: #D97706; font-weight: 700; }
    .dr-code-PL { color: #2563EB; font-weight: 700; }
    .dr-legend {
        display: flex;
        flex-wrap: wrap;
        gap: 16px;
        margin-top: 12px;
        padding: 4px 2px;
        font-size: 12px;
        color: #475569;
    }
    .dr-legend-item b { color: #0F172A; margin-right: 3px; }

    .stButton > button[kind="primary"], .stFormSubmitButton > button[kind="primary"], .stFormSubmitButton > button {
        background: #0F2942 !important; color: #FFFFFF !important; -webkit-text-fill-color: #FFFFFF !important;
        border: none !important; border-radius: 8px !important; font-weight: 600 !important;
    }
</style>
""",
    unsafe_allow_html=True,
)

if "authenticated" not in st.session_state:
    _reset_auth_state()
if "admin_panel_open" not in st.session_state:
    st.session_state.admin_panel_open = False

avatar_letter = (st.session_state.get("username") or "A")[:1].upper()
right_status = f"Logged in: {st.session_state.username}" if st.session_state.get("authenticated") else "Attendance Management"

st.markdown(
    f"""
<div class="tn-topbar">
  <div class="tn-brand">
    <div style="width:36px;height:36px;border-radius:8px;background:#0D9488;display:flex;align-items:center;justify-content:center;font-weight:800;font-size:18px;">✳</div>
    <div>
      <div class="tn-brand-title">TechNaka</div>
      <div class="tn-brand-sub">Solar Solutions · People Operations</div>
    </div>
  </div>
  <div style="display:flex;align-items:center;font-size:13px;color:#CBD5E1;">
    <span>{right_status}</span>
    <span class="tn-avatar">{avatar_letter}</span>
  </div>
</div>
""",
    unsafe_allow_html=True,
)

if not st.session_state.authenticated or not st.session_state.username:
    _, mid, _ = st.columns([1, 1.15, 1])
    with mid:
        with st.container(border=True):
            hdr_l, hdr_r = st.columns([1.4, 5.6])
            with hdr_l:
                if os.path.exists(LOGO_PATH):
                    st.image(LOGO_PATH, width=68)
            with hdr_r:
                st.markdown("<div class='tn-kicker'>People Operations Portal</div>", unsafe_allow_html=True)
                st.markdown("<h3 style='margin:2px 0 0 0;color:#0F172A;'>TechNaka Attendance</h3>", unsafe_allow_html=True)
                st.caption("Sign in to access daily attendance, reviews, and exports.")

            tab_login, tab_register, tab_forgot = st.tabs(["Login", "Create View Account", "Forgot Password"])
            with tab_login:
                with st.form("login_form"):
                    login_user = st.text_input("Username / Admin ID")
                    login_pass = st.text_input("Password", type="password")
                    if st.form_submit_button("Login", type="primary", use_container_width=True):
                        ok, user_info = _authenticate_safe(login_user, login_pass)
                        if ok and user_info:
                            st.session_state.authenticated = True
                            st.session_state.username = user_info["username"]
                            st.session_state.role = user_info["role"]
                            st.session_state.employee_name = user_info.get("employee_name", "")
                            st.session_state.admin_panel_open = user_info["role"] == "admin"
                            st.rerun()
                        else:
                            st.error("Invalid username or password.")
            with tab_register:
                with st.form("register_form"):
                    new_user = st.text_input("Choose Viewer Username")
                    new_pass = st.text_input("Choose Password (min 6 chars)", type="password")
                    emp_display_name = st.text_input("Employee Name (optional)")
                    if st.form_submit_button("Create View Account", type="primary", use_container_width=True):
                        ok, msg = auth.register_viewer_user(new_user, new_pass, employee_name=emp_display_name)
                        (st.success if ok else st.error)(msg)
            with tab_forgot:
                with st.form("forgot_password_form"):
                    fp_user = st.text_input("Viewer Username")
                    fp_verify = st.text_input("Registered Employee Name (or Recovery Key)")
                    fp_new_pass = st.text_input("New Password (min 6 chars)", type="password")
                    if st.form_submit_button("Reset Viewer Password", type="primary", use_container_width=True):
                        ok, msg = auth.reset_viewer_password(fp_user, fp_verify, fp_new_pass)
                        (st.success if ok else st.error)(msg)
    st.stop()

current_user = st.session_state.username
current_role = st.session_state.role
is_admin = current_role == "admin"

os.makedirs(SHARED_DATA_DIR, exist_ok=True)
data_workspace = SHARED_DATA_DIR
user_workspace = auth.get_user_workspace(current_user)

private_emp_path = os.path.join(data_workspace, "employees.csv")
_ensure_default_employees_csv(private_emp_path)
uploaded_zip_path = os.path.join(data_workspace, SHARED_ZIP_FILENAME)
user_zip_path = os.path.join(user_workspace, SHARED_ZIP_FILENAME)
reviewed_path = os.path.join(data_workspace, REVIEWED_FILE)
att_req_path = os.path.join(data_workspace, ATTENDANCE_REQUESTS_FILE)
leave_req_path = os.path.join(data_workspace, LEAVE_REQUESTS_FILE)

reviewed_map = _load_json_dict(reviewed_path)
attendance_requests = _load_json_list(att_req_path)
leave_requests = _load_json_list(leave_req_path)
approved_leave_lookup = _build_approved_leave_lookup(leave_requests)

uploaded_zip = _resolve_active_zip(user_zip_path, uploaded_zip_path)
attendance_df = pd.DataFrame()
if uploaded_zip and os.path.exists(uploaded_zip):
    zip_stat = os.stat(uploaded_zip)
    emp_mtime_ns = os.stat(private_emp_path).st_mtime_ns if os.path.exists(private_emp_path) else 0
    raw_att_df, parse_err = _load_parsed_attendance_cached(
        uploaded_zip,
        zip_stat.st_mtime_ns,
        zip_stat.st_size,
        emp_mtime_ns,
        data_workspace,
        _MAPPING_VERSION,
    )
    if parse_err:
        st.warning(parse_err)
    elif not raw_att_df.empty:
        attendance_df = _apply_phone_name_mapping(raw_att_df.copy())
        normalized_reviewed = {
            f"{k.split('|', 1)[0].strip()}|{_normalize_emp_key(_resolve_sender_display_name(k.split('|', 1)[1]))}": v
            for k, v in reviewed_map.items() if "|" in k
        }

        def _apply_status_and_punctuality(row):
            emp_disp = _resolve_sender_display_name(str(row["Employee"]))
            key = f"{str(row['Date']).strip()}|{_normalize_emp_key(emp_disp)}"
            has_media = _row_has_media(row)
            punct = _compute_punctuality(row.get("Time", ""))
            if key in normalized_reviewed:
                entry = normalized_reviewed[key]
                reviewer = entry.get("reviewed_by", "Admin") if isinstance(entry, dict) else "Admin"
                return pd.Series(["Reviewed", reviewer, punct, has_media])
            if not has_media:
                return pd.Series(["Pending review", "", punct, False])
            return pd.Series(["Present", "", punct, True])

        attendance_df[["Status", "Reviewed By", "Punctuality", "Has Media"]] = attendance_df.apply(
            _apply_status_and_punctuality, axis=1
        )
        attendance_df = _apply_approved_leaves_to_df(attendance_df, approved_leave_lookup)

btn_label = "« Hide Admin Panel" if st.session_state.admin_panel_open else "» Show Admin Panel"
top_bar_l, top_bar_r = st.columns([2.2, 7.8])
with top_bar_l:
    if st.button(btn_label, key="toggle_admin_panel_btn", use_container_width=True):
        st.session_state.admin_panel_open = not st.session_state.admin_panel_open
        st.rerun()

if st.session_state.admin_panel_open:
    side_col, main_col = st.columns([2.5, 7.5], gap="large")
    with side_col:
        with st.container(border=True):
            st.markdown(f"**{current_user}** · `{current_role.upper()}`")
            if st.button("Logout", key="panel_logout", use_container_width=True):
                _reset_auth_state()
                st.rerun()
            st.markdown("---")
            _render_admin_panel_controls(
                current_role=current_role,
                private_emp_path=private_emp_path,
                uploaded_zip_path=uploaded_zip_path,
                user_zip_path=user_zip_path,
                current_user=current_user,
                prefix="pnl",
            )
else:
    main_col = st.container()

with main_col:
    head_l, head_r = st.columns([7.5, 2.5])
    with head_l:
        st.markdown("<div class='tn-kicker'>HR / Daily Tracking</div>", unsafe_allow_html=True)
        st.markdown("<div class='tn-h1'>Daily Attendance Dashboard</div>", unsafe_allow_html=True)
        st.markdown("<div class='tn-sub'>9:00 AM entry · grace till 9:30 AM · selfie/geotag required for Present.</div>", unsafe_allow_html=True)

    dates = sorted(attendance_df["Date"].astype(str).unique(), reverse=True) if not attendance_df.empty and "Date" in attendance_df.columns else [date.today().isoformat()]
    with head_r:
        st.caption("SELECT DATE")
        selected_date = st.selectbox("Select Date", dates, label_visibility="collapsed")

    day_df = attendance_df[attendance_df["Date"].astype(str) == str(selected_date)].copy() if not attendance_df.empty else pd.DataFrame()
    if not day_df.empty:
        day_df["Employee"] = day_df["Employee"].map(_resolve_sender_display_name)
    summary_text = (
        generate_shareable_report(day_df, selected_date)
        if not day_df.empty
        else f"ATTENDANCE REPORT | {selected_date}\nNo records available."
    )

    if not day_df.empty:
        verified_emps = _parse_verified_employees_from_summary(summary_text)
        if verified_emps:
            for idx, r in day_df.iterrows():
                emp_key = _normalize_emp_key(_resolve_sender_display_name(str(r.get("Employee", ""))))
                if emp_key in verified_emps:
                    day_df.at[idx, "Has Media"] = True
                    if str(day_df.at[idx, "Status"]) == "Pending review":
                        day_df.at[idx, "Status"] = "Present"

    total_cnt = len(day_df)
    on_time_cnt = int((day_df["Punctuality"] == "On time").sum()) if (not day_df.empty and "Punctuality" in day_df.columns) else 0
    late_cnt = int((day_df["Punctuality"] == "Late").sum()) if (not day_df.empty and "Punctuality" in day_df.columns) else 0
    pending_cnt = int((day_df["Status"] == "Pending review").sum()) if not day_df.empty else 0
    evidence_cnt = int(day_df["Has Media"].astype(bool).sum()) if (not day_df.empty and "Has Media" in day_df.columns) else 0

    st.markdown(
        f"""
<div class="kpi-grid">
  <div class="kpi-card"><div class="kpi-top"><span>Recorded check-ins</span><span class="kpi-icon" style="background:#EFF6FF;color:#2563EB;">☰</span></div><div class="kpi-num">{total_cnt}</div><div class="kpi-hint">Records for selected date</div></div>
  <div class="kpi-card"><div class="kpi-top"><span>On time</span><span class="kpi-icon" style="background:#ECFDF5;color:#059669;">✓</span></div><div class="kpi-num">{on_time_cnt}</div><div class="kpi-hint">At or before 9:30 AM</div></div>
  <div class="kpi-card"><div class="kpi-top"><span>Late</span><span class="kpi-icon" style="background:#FFFBEB;color:#D97706;">◔</span></div><div class="kpi-num">{late_cnt}</div><div class="kpi-hint">After 9:30 AM cutoff</div></div>
  <div class="kpi-card"><div class="kpi-top"><span>Pending review</span><span class="kpi-icon" style="background:#EEF2FF;color:#4F46E5;">!</span></div><div class="kpi-num">{pending_cnt}</div><div class="kpi-hint">Missing selfie / geotag</div></div>
  <div class="kpi-card"><div class="kpi-top"><span>Evidence verified</span><span class="kpi-icon" style="background:#ECFDF5;color:#059669;">✓</span></div><div class="kpi-num">{evidence_cnt}</div><div class="kpi-hint">Selfie / geotag available</div></div>
</div>
""",
        unsafe_allow_html=True,
    )

    left_col, right_col = st.columns([6.6, 3.4], gap="medium")

    with left_col:
        with st.container(border=True):
            t_l, t_r = st.columns([7, 3])
            with t_l:
                st.markdown(f"**Employee Attendance**  \n<span style='color:#64748B;font-size:12.5px;'>{selected_date} · {total_cnt} check-ins</span>", unsafe_allow_html=True)
            with t_r:
                if not day_df.empty:
                    st.download_button("↓ Export CSV", data=day_df.to_csv(index=False).encode("utf-8"), file_name=f"attendance_{selected_date}.csv", mime="text/csv", use_container_width=True)

            filter_choice = st.radio("Filter", ["All", "On time", "Late", "Pending review"], horizontal=True, label_visibility="collapsed")

            if day_df.empty:
                st.info("No check-ins recorded for this date.")
            else:
                view_df = day_df.copy()
                if filter_choice == "On time":
                    view_df = view_df[view_df["Punctuality"] == "On time"]
                elif filter_choice == "Late":
                    view_df = view_df[view_df["Punctuality"] == "Late"]
                elif filter_choice == "Pending review":
                    view_df = view_df[view_df["Status"] == "Pending review"]

                rows_html = []
                for _, r in view_df.iterrows():
                    emp = _resolve_sender_display_name(str(r.get("Employee", "")))
                    tm = str(r.get("Time", "—"))
                    st_val = str(r.get("Status", "Present"))
                    punct_val = str(r.get("Punctuality", _compute_punctuality(tm)))
                    reviewer_val = str(r.get("Reviewed By", "") or "—")
                    has_media = bool(r.get("Has Media", False)) if "Has Media" in r else False

                    punct_pill = _pill_html("Late", "warn") if punct_val == "Late" else (_pill_html("On time", "ok") if punct_val == "On time" else _pill_html("Unknown", "info"))
                    ev_pill = _pill_html("Verified", "ok") if has_media else _pill_html("Missing", "bad")
                    rev_pill = _pill_html("Pending review", "info") if st_val == "Pending review" else _pill_html(st_val if st_val in ("Reviewed", "Approved Leave", "Half Day") else "Present", "ok")

                    rows_html.append(
                        f"<tr><td><input type='checkbox'/></td><td><b>{emp}</b></td><td>{tm}</td>"
                        f"<td>{punct_pill}</td><td>{ev_pill}</td><td>{rev_pill}</td><td>{reviewer_val}</td></tr>"
                    )
                st.markdown(
                    f"<table class='tn-table'><thead><tr><th></th><th>Employee</th><th>Check-in</th><th>Punctuality</th><th>Selfie / Geotag</th><th>Review Status</th><th>Reviewed By</th></tr></thead><tbody>{''.join(rows_html)}</tbody></table>",
                    unsafe_allow_html=True,
                )

                if is_admin:
                    pending_emps = sorted(day_df[day_df["Status"] == "Pending review"]["Employee"].astype(str).unique())
                    st.markdown("---")
                    st.markdown("**Mark Pending as Reviewed**")
                    selected_to_review = st.multiselect("Select employees to mark as Reviewed (records who reviewed it)", options=pending_emps)
                    r1, r2 = st.columns(2)
                    with r1:
                        if st.button("Mark Selected as Reviewed", disabled=not selected_to_review, use_container_width=True):
                            for emp_name in selected_to_review:
                                key = f"{selected_date}|{_normalize_emp_key(_resolve_sender_display_name(emp_name))}"
                                reviewed_map[key] = {"reviewed_by": current_user, "date": selected_date}
                            _save_json_dict(reviewed_path, reviewed_map)
                            st.rerun()
                    with r2:
                        if st.button("✓ Mark All Pending Today as Reviewed", disabled=not pending_emps, use_container_width=True):
                            for emp_name in pending_emps:
                                key = f"{selected_date}|{_normalize_emp_key(_resolve_sender_display_name(emp_name))}"
                                reviewed_map[key] = {"reviewed_by": current_user, "date": selected_date}
                            _save_json_dict(reviewed_path, reviewed_map)
                            st.rerun()

    with right_col:
        with st.container(border=True):
            st.markdown("**Daily Shareable Summary**  \n<span style='color:#64748B;font-size:12.5px;'>Ready to share with management</span>", unsafe_allow_html=True)
            st.markdown(f"<div class='tn-summary-box'>{summary_text}</div>", unsafe_allow_html=True)
            _render_copy_button(summary_text, key_id="tnDailyCopyBtn")

        with st.container(border=True):
            st.markdown("**Export Reports**")
            if not day_df.empty:
                st.download_button("Download Daily CSV", data=day_df.to_csv(index=False).encode("utf-8"), file_name=f"report_{selected_date}.csv", mime="text/csv", use_container_width=True)
            else:
                st.button("Download Daily CSV", disabled=True, use_container_width=True)

    with st.container(border=True):
        m_hdr_l, m_hdr_r = st.columns([7, 3])
        months = sorted({d[:7] for d in dates if len(d) >= 7}, reverse=True) or [date.today().strftime("%Y-%m")]
        with m_hdr_l:
            st.markdown("**Monthly Attendance Summary (%)**  \n<span style='color:#64748B;font-size:12.5px;'>Select month for overall percentage & working-day breakdown</span>", unsafe_allow_html=True)
        with m_hdr_r:
            selected_month = st.selectbox("Select Month", months, label_visibility="collapsed")

        monthly_df, working_days, monthly_wa = _build_monthly_percentage_df(attendance_df, selected_month)
        if monthly_df.empty:
            st.info(f"No monthly records found for {selected_month}.")
        else:
            m_rows_html = []
            for _, mr in monthly_df.iterrows():
                emp_n = _resolve_sender_display_name(str(mr["Employee"]))
                w_days = int(mr["Total Working Days"])
                p_cnt = int(mr["Present"])
                l_cnt = int(mr["Late"])
                lv_cnt = int(mr["Approved Leave"])
                pend_cnt = int(mr["Pending Review"])
                abs_cnt = int(mr["Absent"])
                pct_val = float(mr["Attendance %"])
                bar_color = "#16A34A" if pct_val >= 75 else ("#D97706" if pct_val >= 40 else "#DC2626")
                bar_width = max(0.0, min(100.0, pct_val))
                m_rows_html.append(
                    f"<tr><td><b>{emp_n}</b></td><td>{w_days}</td><td>{p_cnt}</td><td>{l_cnt}</td>"
                    f"<td>{lv_cnt}</td><td>{pend_cnt}</td><td>{abs_cnt}</td>"
                    f"<td style='min-width:170px;'><div style='display:flex;align-items:center;gap:8px;'>"
                    f"<div style='flex:1;height:8px;background:#E2E8F0;border-radius:999px;overflow:hidden;'>"
                    f"<div style='width:{bar_width:.1f}%;height:100%;background:{bar_color};border-radius:999px;'></div></div>"
                    f"<span style='font-weight:700;font-size:12.5px;color:#0F172A;min-width:54px;text-align:right;'>{pct_val:.2f}%</span>"
                    f"</div></td></tr>"
                )
            st.markdown(
                "<div style='overflow-x:auto;'><table class='tn-table'><thead><tr>"
                "<th>Employee</th><th>Total Working Days</th><th>Present</th><th>Late</th>"
                "<th>Approved Leave</th><th>Pending Review</th><th>Absent</th><th>Attendance %</th>"
                f"</tr></thead><tbody>{''.join(m_rows_html)}</tbody></table></div>",
                unsafe_allow_html=True,
            )
            st.markdown("<div style='height:10px;'></div>", unsafe_allow_html=True)
            c_dl, c_cp = st.columns([3, 7])
            with c_dl:
                st.download_button("% Download Monthly Summary %", data=monthly_df.to_csv(index=False).encode("utf-8"), file_name=f"monthly_attendance_{selected_month}.csv", mime="text/csv", use_container_width=True)
            with c_cp:
                _render_copy_button(monthly_wa, label="Copy Monthly WhatsApp Summary", key_id="tnMonthlyCopyBtn")
            st.markdown("**Monthly WhatsApp Summary**")
            st.markdown(f"<div class='tn-summary-box'>{monthly_wa}</div>", unsafe_allow_html=True)

    # Second Dashboard: Daily Register (added below without replacing the first dashboard)
    _render_daily_register_section(attendance_df, selected_month)

    with st.container(border=True):
        st.markdown("**Attendance Review & Leave Requests**")
        emp_choices = sorted(attendance_df["Employee"].dropna().astype(str).unique()) if (not attendance_df.empty and "Employee" in attendance_df.columns) else []
        default_emp = st.session_state.get("employee_name") or (emp_choices[0] if emp_choices else current_user)

        tab_att, tab_lv = st.tabs(["Attendance Review Requests", "Half-Day / Multi-Day Leave Requests"])
        with tab_att:
            req_proof = st.file_uploader("Upload Proof (Image / PDF)", type=["png", "jpg", "jpeg", "pdf"], key="att_req_proof")
            with st.form("submit_att_review_form"):
                c1, c2, c3 = st.columns([2, 1.5, 2.5])
                with c1:
                    req_emp = st.selectbox("Employee", options=emp_choices or [default_emp])
                with c2:
                    req_date = st.date_input("Date", value=date.fromisoformat(selected_date) if re.match(r"^\d{4}-\d{2}-\d{2}$", str(selected_date)) else date.today())
                with c3:
                    req_who = st.text_input("Who is raising this request? (Your Name)", value=default_emp)
                req_note = st.text_input("Reason / Note (e.g., selfie uploaded in group)")
                if st.form_submit_button("Submit Review Request", type="primary"):
                    saved_proof = _save_request_proof(req_proof, "att")
                    attendance_requests.append(
                        {
                            "employee": _resolve_sender_display_name(req_emp),
                            "requested_by_name": (req_who or "").strip() or current_user,
                            "date": req_date.isoformat(),
                            "reason": (req_note or "").strip() or "Requested attendance review",
                            "attachment": saved_proof,
                            "status": "Pending",
                            "submitted_by": current_user,
                            "action_by": "",
                        }
                    )
                    _save_json_list(att_req_path, attendance_requests)
                    st.success("Attendance review request submitted.")
                    st.rerun()

            vis_a = attendance_requests if is_admin else [r for r in attendance_requests if r.get("submitted_by") == current_user]
            _render_requests_html_table(vis_a, kind="att")
            if vis_a and is_admin:
                pending_indices = [i for i, r in enumerate(attendance_requests) if r.get("status") == "Pending"]
                if pending_indices:
                    sel_idx = st.selectbox(
                        "Select Pending Review Request",
                        pending_indices,
                        format_func=lambda i: f"#{i+1} · {attendance_requests[i].get('employee')} — by {attendance_requests[i].get('requested_by_name') or attendance_requests[i].get('submitted_by')} ({attendance_requests[i].get('date')})",
                    )
                    a1, a2 = st.columns(2)
                    with a1:
                        if st.button("Mark Reviewed", key="approve_att_req"):
                            r_item = attendance_requests[sel_idx]
                            r_item["status"] = "Reviewed"
                            r_item["action_by"] = current_user
                            _save_json_list(att_req_path, attendance_requests)
                            rev_key = f"{r_item.get('date')}|{_normalize_emp_key(_resolve_sender_display_name(str(r_item.get('employee'))))}"
                            reviewed_map[rev_key] = {"reviewed_by": current_user, "date": r_item.get("date")}
                            _save_json_dict(reviewed_path, reviewed_map)
                            st.rerun()
                    with a2:
                        if st.button("Reject Request", key="reject_att_req"):
                            attendance_requests[sel_idx]["status"] = "Rejected"
                            attendance_requests[sel_idx]["action_by"] = current_user
                            _save_json_list(att_req_path, attendance_requests)
                            st.rerun()

        with tab_lv:
            lv_proof = st.file_uploader("Upload Supporting Doc", type=["png", "jpg", "jpeg", "pdf"], key="lv_req_proof")
            with st.form("submit_leave_form"):
                l1, l2, l3, l4 = st.columns([2, 1.5, 1.5, 2])
                with l1:
                    lv_emp = st.selectbox("Employee", options=emp_choices or [default_emp], key="lv_emp")
                with l2:
                    lv_type = st.selectbox("Leave Type", ["Half Day", "Full Day", "Multi-Day Leave"])
                with l3:
                    lv_start = st.date_input("Start Date", value=date.today(), key="lv_start")
                with l4:
                    lv_end = st.date_input("End Date", value=date.today(), key="lv_end")
                lv_who_col, lv_reason_col = st.columns([2.5, 4.5])
                with lv_who_col:
                    lv_who = st.text_input("Who is raising this request?", value=default_emp, key="lv_who")
                with lv_reason_col:
                    lv_reason = st.text_input("Reason", key="lv_reason")
                if st.form_submit_button("Apply Leave", type="primary"):
                    if lv_type == "Half Day":
                        lv_end = lv_start
                        days_val = 0.5
                    else:
                        days_val = max(1, (lv_end - lv_start).days + 1)
                    saved_lv_proof = _save_request_proof(lv_proof, "lv")
                    leave_requests.append(
                        {
                            "employee": _resolve_sender_display_name(lv_emp),
                            "requested_by_name": (lv_who or "").strip() or current_user,
                            "leave_type": lv_type,
                            "start_date": lv_start.isoformat(),
                            "end_date": lv_end.isoformat(),
                            "days": days_val,
                            "reason": (lv_reason or "").strip() or lv_type,
                            "attachment": saved_lv_proof,
                            "status": "Pending",
                            "submitted_by": current_user,
                            "action_by": "",
                        }
                    )
                    _save_json_list(leave_req_path, leave_requests)
                    st.success("Leave request submitted.")
                    st.rerun()

            vis_l = leave_requests if is_admin else [r for r in leave_requests if r.get("submitted_by") == current_user]
            _render_requests_html_table(vis_l, kind="lv")
            if vis_l and is_admin:
                pending_lv = [i for i, r in enumerate(leave_requests) if r.get("status") == "Pending"]
                if pending_lv:
                    sel_lv = st.selectbox(
                        "Select Pending Leave",
                        pending_lv,
                        format_func=lambda i: f"#{i+1} · {leave_requests[i].get('employee')} — by {leave_requests[i].get('requested_by_name') or leave_requests[i].get('submitted_by')} ({leave_requests[i].get('leave_type')})",
                    )
                    b1, b2 = st.columns(2)
                    with b1:
                        if st.button("Approve Leave", key="approve_lv_req"):
                            leave_requests[sel_lv]["status"] = "Approved"
                            leave_requests[sel_lv]["action_by"] = current_user
                            _save_json_list(leave_req_path, leave_requests)
                            st.rerun()
                    with b2:
                        if st.button("Reject Leave", key="reject_lv_req"):
                            leave_requests[sel_lv]["status"] = "Rejected"
                            leave_requests[sel_lv]["action_by"] = current_user
                            _save_json_list(leave_req_path, leave_requests)
                            st.rerun()