import os
import re
import json
import base64
import zipfile
import importlib
import inspect
import calendar
from datetime import date, datetime, timedelta
import urllib.request
import urllib.error
import pandas as pd
import streamlit as st
import rules

importlib.reload(rules)

from parser import parse_chat
from report import generate_shareable_report, generate_monthly_shareable_report
import auth

importlib.reload(auth)

LOGO_PATH = "logo.png"
REVIEWED_FILE = "reviewed_overrides.json"
ATTENDANCE_REQUESTS_FILE = "attendance_requests.json"
LEAVE_REQUESTS_FILE = "leave_requests.json"
LEAVE_DOCS_DIR = "leave_docs"
SHARED_DATA_DIR = os.path.join("workspaces", "_shared_attendance")
SHARED_ZIP_FILENAME = "latest_attendance.zip"
REPO_SHARED_ZIP_PATH = "shared_data/latest_attendance.zip"

st.set_page_config(
    page_title="TechNaka Attendance Analyzer",
    page_icon=LOGO_PATH if os.path.exists(LOGO_PATH) else "📊",
    layout="wide",
    initial_sidebar_state="expanded",
)

if os.path.exists(LOGO_PATH):
    st.logo(LOGO_PATH, size="large")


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
    os.makedirs(os.path.dirname(path), exist_ok=True)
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
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def _safe_filename(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", (name or "document").strip())


def _expand_date_range(start_d: date, end_d: date) -> list[str]:
    if end_d < start_d:
        start_d, end_d = end_d, start_d
    days = []
    cur = start_d
    while cur <= end_d:
        days.append(cur.isoformat())
        cur += timedelta(days=1)
    return days


def _get_secret_or_env(key: str) -> str:
    try:
        if key in st.secrets:
            val = str(st.secrets[key]).strip()
            if val:
                return val
    except Exception:
        pass
    return os.environ.get(key, "").strip()


def _sync_zip_to_github(zip_bytes: bytes, uploaded_by: str) -> tuple[bool, str]:
    token = _get_secret_or_env("GITHUB_TOKEN")
    repo = _get_secret_or_env("GITHUB_REPO")
    branch = _get_secret_or_env("GITHUB_BRANCH") or "main"
    if not token or not repo:
        return False, "Saved locally in workspace (configure GITHUB_TOKEN & GITHUB_REPO in Secrets for reboot persistence)."

    api_url = f"https://api.github.com/repos/{repo}/contents/{REPO_SHARED_ZIP_PATH}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "TechNaka-Attendance-Analyzer",
    }

    existing_sha = None
    get_req = urllib.request.Request(f"{api_url}?ref={branch}", headers=headers, method="GET")
    try:
        with urllib.request.urlopen(get_req, timeout=15) as resp:
            meta = json.loads(resp.read().decode("utf-8"))
            existing_sha = meta.get("sha")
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

    put_req = urllib.request.Request(
        api_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={**headers, "Content-Type": "application/json"},
        method="PUT",
    )
    try:
        with urllib.request.urlopen(put_req, timeout=20):
            return True, "Synced to GitHub & shared workspace."
    except Exception as e:
        return False, f"GitHub upload failed: {e}"


def _restore_zip_from_github(dest_path: str) -> bool:
    token = _get_secret_or_env("GITHUB_TOKEN")
    repo = _get_secret_or_env("GITHUB_REPO")
    branch = _get_secret_or_env("GITHUB_BRANCH") or "main"
    if not token or not repo:
        return False

    api_url = f"https://api.github.com/repos/{repo}/contents/{REPO_SHARED_ZIP_PATH}?ref={branch}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "TechNaka-Attendance-Analyzer",
    }
    try:
        req = urllib.request.Request(api_url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=15) as resp:
            meta = json.loads(resp.read().decode("utf-8"))
            encoded = meta.get("content", "")
            if encoded:
                raw = base64.b64decode(encoded)
                os.makedirs(os.path.dirname(dest_path), exist_ok=True)
                with open(dest_path, "wb") as out:
                    out.write(raw)
                return True
    except Exception:
        return False
    return False


def _resolve_active_zip(primary_workspace_zip: str, shared_zip_path: str) -> str | None:
    if os.path.exists(shared_zip_path):
        return shared_zip_path
    if os.path.exists(primary_workspace_zip):
        os.makedirs(os.path.dirname(shared_zip_path), exist_ok=True)
        with open(primary_workspace_zip, "rb") as src, open(shared_zip_path, "wb") as dst:
            dst.write(src.read())
        return shared_zip_path

    # Check any admin workspace if a ZIP was uploaded there
    for adm in auth.list_admin_usernames():
        adm_zip = os.path.join(auth.get_user_workspace(adm), SHARED_ZIP_FILENAME)
        if os.path.exists(adm_zip):
            os.makedirs(os.path.dirname(shared_zip_path), exist_ok=True)
            with open(adm_zip, "rb") as src, open(shared_zip_path, "wb") as dst:
                dst.write(src.read())
            return shared_zip_path

    if _restore_zip_from_github(shared_zip_path):
        return shared_zip_path

    return None


st.markdown(
    """
<style>
    .stApp {
        background: radial-gradient(circle at top left, #0E2923 0%, #071714 65%);
        color: #EAF4F1;
    }
    section[data-testid="stSidebar"] {
        background-color: #091D19;
        border-right: 1px solid #173B33;
    }
    .block-container {
        padding-top: 1.4rem;
        padding-bottom: 2rem;
    }
    .kpi-card {
        background: #0B211C;
        border: 1.5px solid #1C473D;
        border-radius: 14px;
        padding: 14px 16px;
        min-height: 105px;
    }
    .kpi-green {
        border-color: #2E7D32;
    }
    .kpi-gold {
        border-color: #C99A2E;
    }
    .kpi-title {
        font-size: 0.85rem;
        color: #B7CEC8;
        margin-bottom: 6px;
    }
    .kpi-value {
        font-size: 2rem;
        font-weight: 700;
        color: #FFFFFF;
        line-height: 1.1;
    }
    .cal-box {
        background: #0A1F1A;
        border: 1.5px solid #1B4239;
        border-radius: 14px;
        padding: 12px 14px;
        font-size: 0.78rem;
    }
    .user-meta {
        text-align: right;
        font-size: 0.82rem;
        color: #9EB8B1;
        margin-top: 4px;
    }
    .role-badge-admin {
        display: inline-block;
        background: #1B4332;
        color: #95D5B2;
        border: 1px solid #40916C;
        padding: 2px 8px;
        border-radius: 999px;
        font-size: 0.75rem;
        font-weight: 600;
    }
    .role-badge-viewer {
        display: inline-block;
        background: #1E293B;
        color: #CBD5E1;
        border: 1px solid #475569;
        padding: 2px 8px;
        border-radius: 999px;
        font-size: 0.75rem;
        font-weight: 600;
    }
    div.stDownloadButton > button {
        background-color: #FFFFFF !important;
        color: #081A16 !important;
        font-weight: 600 !important;
        border-radius: 8px !important;
        border: none !important;
    }
</style>
""",
    unsafe_allow_html=True,
)

if "authenticated" not in st.session_state:
    st.session_state.authenticated = False
if "username" not in st.session_state:
    st.session_state.username = None
if "role" not in st.session_state:
    st.session_state.role = "viewer"
if "employee_name" not in st.session_state:
    st.session_state.employee_name = ""


def render_calendar_widget(focus_date: date):
    cal = calendar.Calendar(firstweekday=6)
    month_days = cal.monthdayscalendar(focus_date.year, focus_date.month)
    month_label = focus_date.strftime("%b %d, %Y")

    rows_html = ""
    for week in month_days:
        cells = ""
        for day_num in week:
            if day_num == 0:
                cells += "<td style='padding:3px;color:#3B5B53;text-align:center;'>·</td>"
            elif day_num == focus_date.day:
                cells += (
                    f"<td style='padding:3px;background:#2E7D32;color:#FFFFFF;"
                    f"border-radius:5px;font-weight:700;text-align:center;'>{day_num}</td>"
                )
            else:
                cells += f"<td style='padding:3px;color:#D4E6E1;text-align:center;'>{day_num}</td>"
        rows_html += f"<tr>{cells}</tr>"

    st.markdown(
        f"""
    <div class="cal-box">
        <div style="display:flex;justify-content:space-between;font-weight:600;margin-bottom:6px;">
            <span>&lt;</span>
            <span>{month_label}</span>
            <span>&gt;</span>
        </div>
        <table style="width:100%;border-collapse:collapse;">
            <thead>
                <tr style="color:#85A39B;">
                    <th>Su</th><th>Mo</th><th>Tu</th><th>We</th><th>Th</th><th>Fr</th><th>Sa</th>
                </tr>
            </thead>
            <tbody>{rows_html}</tbody>
        </table>
    </div>
    """,
        unsafe_allow_html=True,
    )


if not st.session_state.authenticated or not st.session_state.username:
    _, mid, _ = st.columns([1, 1.15, 1])
    with mid:
        with st.container(border=True):
            if os.path.exists(LOGO_PATH):
                st.image(LOGO_PATH, width=140)
            else:
                st.warning("Place logo.png in the project folder to display the TechNaka logo.")
            st.markdown("### TechNaka Attendance Analyzer")
            st.caption("View-only accounts can register or reset passwords here. Admin accounts are managed by admins.")

        tab_login, tab_register, tab_forgot = st.tabs(["Login", "Create View Account", "Forgot Password"])

        with tab_login:
            with st.form("login_form"):
                login_user = st.text_input("Username / Admin ID")
                login_pass = st.text_input("Password", type="password")
                submitted = st.form_submit_button("Login", use_container_width=True)
                if submitted:
                    ok, user_info = auth.authenticate_user(login_user, login_pass)
                    if ok and user_info:
                        st.session_state.authenticated = True
                        st.session_state.username = user_info["username"]
                        st.session_state.role = user_info["role"]
                        st.session_state.employee_name = user_info["employee_name"]
                        st.rerun()
                    else:
                        st.error("Invalid username or password.")

        with tab_register:
            with st.form("register_form"):
                new_user = st.text_input("Choose Viewer Username")
                new_pass = st.text_input("Choose Password (min 6 chars)", type="password")
                emp_display_name = st.text_input("Employee Name (optional, for password recovery)")
                reg_submitted = st.form_submit_button("Create View Account", use_container_width=True)
                if reg_submitted:
                    ok, msg = auth.register_viewer_user(new_user, new_pass, employee_name=emp_display_name)
                    if ok:
                        st.success(msg)
                    else:
                        st.error(msg)

        with tab_forgot:
            with st.form("forgot_password_form"):
                fp_user = st.text_input("Viewer Username")
                fp_verify = st.text_input(
                    "Registered Employee Name (or Recovery Key)",
                    help="Enter your registered Employee Name or recovery key TECHNKA2026.",
                )
                fp_new_pass = st.text_input("New Password (min 6 chars)", type="password")
                fp_submitted = st.form_submit_button("Reset Viewer Password", use_container_width=True)
                if fp_submitted:
                    ok, msg = auth.reset_viewer_password(fp_user, fp_verify, fp_new_pass)
                    if ok:
                        st.success(msg)
                    else:
                        st.error(msg)

else:
    current_user = st.session_state.username
    current_role = st.session_state.role
    is_admin = current_role == "admin"

    os.makedirs(SHARED_DATA_DIR, exist_ok=True)
    data_workspace = SHARED_DATA_DIR
    user_workspace = auth.get_user_workspace(current_user)

    private_emp_path = os.path.join(data_workspace, "employees.csv")
    uploaded_zip_path = os.path.join(data_workspace, SHARED_ZIP_FILENAME)
    user_zip_path = os.path.join(user_workspace, SHARED_ZIP_FILENAME)
    reviewed_path = os.path.join(data_workspace, REVIEWED_FILE)
    att_req_path = os.path.join(data_workspace, ATTENDANCE_REQUESTS_FILE)
    leave_req_path = os.path.join(data_workspace, LEAVE_REQUESTS_FILE)
    leave_docs_path = os.path.join(data_workspace, LEAVE_DOCS_DIR)
    os.makedirs(leave_docs_path, exist_ok=True)

    reviewed_map = _load_json_dict(reviewed_path)
    attendance_requests = _load_json_list(att_req_path)
    leave_requests = _load_json_list(leave_req_path)

    uploaded_zip = None

    with st.sidebar:
        badge_cls = "role-badge-admin" if is_admin else "role-badge-viewer"
        badge_txt = "ADMIN ACCESS" if is_admin else "VIEW-ONLY ACCESS"
        st.markdown(f"<span class='{badge_cls}'>{badge_txt}</span>", unsafe_allow_html=True)
        st.markdown("<br>", unsafe_allow_html=True)

        if is_admin:
            st.markdown("### Upload Employees (.csv)")
            emp_upload = st.file_uploader("Upload Employees (.csv)", type=["csv"], key="emp_csv", label_visibility="collapsed")
            if emp_upload is not None:
                with open(private_emp_path, "wb") as f:
                    f.write(emp_upload.getbuffer())
                st.success("Saved to workspace")

            if os.path.exists(private_emp_path):
                st.markdown("<span style='color:#66BB6A;font-size:0.85rem;'>✓ employees.csv active</span>", unsafe_allow_html=True)
            else:
                st.caption("Using names detected from chat")

            st.markdown("---")
            st.markdown("### Upload Attendance (.zip)")
            zip_file_input = st.file_uploader("Upload Attendance (.zip)", type=["zip"], key="att_zip", label_visibility="collapsed")
            if zip_file_input is not None:
                zip_bytes = zip_file_input.getbuffer().tobytes()
                with open(uploaded_zip_path, "wb") as f:
                    f.write(zip_bytes)
                with open(user_zip_path, "wb") as uf:
                    uf.write(zip_bytes)
                synced_ok, sync_msg = _sync_zip_to_github(zip_bytes, current_user)
                if synced_ok:
                    st.success(sync_msg)
                else:
                    st.info(sync_msg)
                uploaded_zip = uploaded_zip_path
            else:
                uploaded_zip = _resolve_active_zip(user_zip_path, uploaded_zip_path)

            st.markdown("---")
            with st.expander("Admin Account Management", expanded=False):
                st.caption("Admin IDs must contain 'admin' (e.g., adminravi@123).")
                with st.form("create_admin_form"):
                    adm_id_input = st.text_input("New Admin ID (must include 'admin')")
                    adm_pass_input = st.text_input("Admin Password (min 6 chars)", type="password")
                    adm_label_input = st.text_input("Display Name (e.g., Aditya, Ravi, Manish)")
                    adm_create_btn = st.form_submit_button("Create Admin ID", use_container_width=True)
                    if adm_create_btn:
                        ok, msg = auth.create_admin_account(
                            current_role, adm_id_input, adm_pass_input, employee_name=adm_label_input
                        )
                        if ok:
                            st.success(msg)
                            st.rerun()
                        else:
                            st.error(msg)

                st.markdown("---")
                current_admins = auth.list_admin_usernames()
                with st.form("reset_admin_pass_form"):
                    target_adm = st.selectbox("Select Admin Account", options=current_admins)
                    new_adm_pass = st.text_input("New Admin Password (min 6 chars)", type="password")
                    adm_reset_btn = st.form_submit_button("Reset Admin Password", use_container_width=True)
                    if adm_reset_btn:
                        ok, msg = auth.admin_reset_admin_password(current_role, target_adm, new_adm_pass)
                        if ok:
                            st.success(msg)
                        else:
                            st.error(msg)

            st.markdown("---")
            if st.button("Wipe My Private Data", use_container_width=True):
                auth.delete_user_data(current_user)
                st.success("Workspace files wiped (registered accounts kept safe).")
                st.rerun()
        else:
            st.info("You have 24/7 view-only access to all published attendance records.")
            uploaded_zip = _resolve_active_zip(user_zip_path, uploaded_zip_path)

    h_logo, h_title, h_right = st.columns([1.3, 6.2, 2.5])
    with h_logo:
        if os.path.exists(LOGO_PATH):
            st.image(LOGO_PATH, use_container_width=True)
        else:
            st.caption("logo.png missing")

    with h_title:
        workspace_label = "(Admin Workspace)" if is_admin else "(All Attendance View-Only)"
        st.markdown(
            f"<h1 style='margin:0;font-size:2rem;line-height:1.15;'>TechNaka Attendance Analyzer<br>"
            f"<span style='font-size:1.55rem;font-weight:600;'>{workspace_label}</span></h1>",
            unsafe_allow_html=True,
        )

    with h_right:
        _, btn_col = st.columns([1, 1.3])
        with btn_col:
            if st.button("↪ Logout", use_container_width=True):
                st.session_state.clear()
                st.rerun()
        st.markdown(
            f"<div class='user-meta'>Logged in as: <b>{current_user}</b> ({current_role})</div>",
            unsafe_allow_html=True,
        )

    st.markdown("<br>", unsafe_allow_html=True)

    cal_focus_date = date.today()
    attendance_df = pd.DataFrame()
    daily_report = pd.DataFrame()
    selected_date = None

    if uploaded_zip is not None and os.path.exists(uploaded_zip):
        try:
            with zipfile.ZipFile(uploaded_zip, "r") as z:
                all_files = [
                    name
                    for name in z.namelist()
                    if not name.startswith("__MACOSX/") and not name.endswith("/")
                ]
                txt_filenames = [name for name in all_files if name.lower().endswith(".txt")]

                if not txt_filenames:
                    st.error(f"No .txt chat file found inside ZIP. Files detected: {all_files}")
                else:
                    target_txt = next((n for n in txt_filenames if "_chat.txt" in n.lower()), txt_filenames[0])
                    with z.open(target_txt) as f:
                        raw_bytes = f.read()

                    chat_df = parse_chat(raw_bytes)
                    if not chat_df.empty:
                        sig = inspect.signature(rules.apply_attendance_rules)
                        if "workspace_dir" in sig.parameters:
                            attendance_df = rules.apply_attendance_rules(chat_df, workspace_dir=data_workspace)
                        else:
                            attendance_df = rules.apply_attendance_rules(chat_df)

                        open_req_keys = {
                            f"{r.get('date')}|{str(r.get('employee')).strip()}"
                            for r in attendance_requests
                            if r.get("status") == "Pending"
                        }

                        def _apply_status_and_reviewer(row):
                            key = f"{row['Date']}|{str(row['Employee']).strip()}"
                            entry = reviewed_map.get(key)
                            if entry:
                                reviewer = entry.get("reviewed_by", "Admin") if isinstance(entry, dict) else "Admin"
                                return pd.Series(["Reviewed", reviewer])
                            if key in open_req_keys:
                                return pd.Series(["Pending review", ""])
                            return pd.Series([row["Status"], ""])

                        attendance_df[["Status", "Reviewed By"]] = attendance_df.apply(_apply_status_and_reviewer, axis=1)
                    else:
                        st.warning("Chat file opened, but no valid messages matched the date/time format.")
        except Exception as e:
            st.error(f"Error reading ZIP file: {e}")

    if not attendance_df.empty and "Date" in attendance_df.columns:
        attendance_df["Month"] = pd.to_datetime(attendance_df["Date"]).dt.to_period("M").astype(str)

    # --- KPI ROW + MINI CALENDAR ---
    k1, k2, k3, k4, kcal = st.columns([1.4, 1.4, 1.4, 1.4, 2.2])

    if not attendance_df.empty:
        dates = sorted(attendance_df["Date"].unique(), reverse=True)
        default_dt = dates[0]
        if isinstance(default_dt, pd.Timestamp):
            cal_focus_date = default_dt.date()
        elif isinstance(default_dt, date):
            cal_focus_date = default_dt

    with k1:
        staff_val = 0 if attendance_df.empty else len(attendance_df["Employee"].unique())
        st.markdown(
            f"""
        <div class="kpi-card kpi-green">
            <div class="kpi-title">Total Active Staff</div>
            <div class="kpi-value">{staff_val}</div>
        </div>""",
            unsafe_allow_html=True,
        )

    with k2:
        p_val = 0 if attendance_df.empty else int(attendance_df["Status"].isin(["Present", "Reviewed"]).sum())
        st.markdown(
            f"""
        <div class="kpi-card kpi-green">
            <div class="kpi-title">Present Today</div>
            <div class="kpi-value">{p_val}</div>
        </div>""",
            unsafe_allow_html=True,
        )

    with k3:
        l_val = 0 if attendance_df.empty else int((attendance_df["Status"] == "Late").sum())
        st.markdown(
            f"""
        <div class="kpi-card kpi-gold">
            <div class="kpi-title">Late</div>
            <div class="kpi-value">{l_val} <span style="color:#F8B81D;font-size:1.3rem;">⚠</span></div>
        </div>""",
            unsafe_allow_html=True,
        )

    with k4:
        pend_val = 0 if attendance_df.empty else int((attendance_df["Status"] == "Pending review").sum())
        st.markdown(
            f"""
        <div class="kpi-card">
            <div class="kpi-title">Pending Review</div>
            <div class="kpi-value">{pend_val} <span style="color:#8CA69F;font-size:1.3rem;">◔</span></div>
        </div>""",
            unsafe_allow_html=True,
        )

    with kcal:
        render_calendar_widget(cal_focus_date)

    st.markdown("<br>", unsafe_allow_html=True)

    # --- MAIN WORKSPACE GRID ---
    main_left, main_right = st.columns([6.3, 3.7])

    with main_left:
        with st.container(border=True):
            if not attendance_df.empty:
                dates = sorted(attendance_df["Date"].unique(), reverse=True)
                selected_date = st.selectbox("Date-picker", dates, key="selected_date_box")
                st.markdown(f"### Daily Attendance ({selected_date})")

                daily_report = attendance_df[attendance_df["Date"] == selected_date].reset_index(drop=True)
                daily_report.index = daily_report.index + 1

                display_df = daily_report.drop(columns=["Timestamp", "Month"], errors="ignore").copy()
                display_df.insert(0, "S.No", display_df.index)
                st.dataframe(display_df, use_container_width=True, hide_index=True)

                if is_admin:
                    pending_rows = daily_report[daily_report["Status"] == "Pending review"]
                    if not pending_rows.empty:
                        st.markdown("#### Mark Pending as Reviewed")
                        pending_choices = [
                            f"{row['Employee']} ({row['Time']})"
                            for _, row in pending_rows.iterrows()
                        ]
                        selected_pending = st.multiselect(
                            "Select employees to mark as Reviewed (records who reviewed it)",
                            options=pending_choices,
                            key=f"pending_review_{selected_date}",
                        )
                        b_col1, b_col2 = st.columns([1.2, 1.8])
                        with b_col1:
                            if st.button("✅ Mark Selected as Reviewed", use_container_width=True, disabled=not selected_pending):
                                now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
                                for item in selected_pending:
                                    emp_name = item.rsplit(" (", 1)[0].strip()
                                    reviewed_map[f"{selected_date}|{emp_name}"] = {
                                        "status": "Reviewed",
                                        "reviewed_by": current_user,
                                        "reviewed_at": now_str,
                                    }
                                    for req in attendance_requests:
                                        if req.get("date") == str(selected_date) and req.get("employee") == emp_name and req.get("status") == "Pending":
                                            req["status"] = "Reviewed"
                                            req["action_by"] = current_user
                                            req["action_at"] = now_str
                                _save_json_dict(reviewed_path, reviewed_map)
                                _save_json_list(att_req_path, attendance_requests)
                                st.rerun()
                        with b_col2:
                            if st.button("✓ Mark All Pending Today as Reviewed", use_container_width=True):
                                now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
                                for _, row in pending_rows.iterrows():
                                    emp_name = str(row["Employee"]).strip()
                                    reviewed_map[f"{selected_date}|{emp_name}"] = {
                                        "status": "Reviewed",
                                        "reviewed_by": current_user,
                                        "reviewed_at": now_str,
                                    }
                                    for req in attendance_requests:
                                        if req.get("date") == str(selected_date) and req.get("employee") == emp_name and req.get("status") == "Pending":
                                            req["status"] = "Reviewed"
                                            req["action_by"] = current_user
                                            req["action_at"] = now_str
                                _save_json_dict(reviewed_path, reviewed_map)
                                _save_json_list(att_req_path, attendance_requests)
                                st.rerun()
            else:
                st.markdown("### Daily Attendance")
                if is_admin:
                    st.info("Upload your WhatsApp Attendance (.zip) file from the sidebar to view daily records.")
                else:
                    st.info("No attendance data uploaded yet. Ask the Admin to upload the attendance ZIP.")
