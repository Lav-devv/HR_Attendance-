import os
import re
import json
import base64
import zipfile
import tempfile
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

MAX_ZIP_MB = 50
MAX_DOC_MB = 15
MAX_REQUEST_ROWS = 100

st.set_page_config(
    page_title="TechNaka Attendance Analyzer",
    page_icon=LOGO_PATH if os.path.exists(LOGO_PATH) else "📊",
    layout="wide",
    initial_sidebar_state="expanded",
)


def _atomic_write_json(path: str, payload) -> None:
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=folder or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp_f:
            json.dump(payload, tmp_f, indent=2)
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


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
    _atomic_write_json(path, data)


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
    _atomic_write_json(path, data)


def _safe_filename(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", (name or "document").strip())


def _normalize_emp_key(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip()).lower()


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
        emp_display = str(req.get("employee", "")).strip()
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
                "leave_id": req.get("id", ""),
            }
    return lookup


def _apply_approved_leaves_to_df(df: pd.DataFrame, leave_lookup: dict[tuple[str, str], dict]) -> pd.DataFrame:
    if not leave_lookup:
        return df

    work_df = df.copy()
    if not work_df.empty:
        work_df["_date_str"] = work_df["Date"].astype(str).str.strip()
        work_df["_emp_norm"] = work_df["Employee"].astype(str).map(_normalize_emp_key)
    else:
        work_df = pd.DataFrame(
            columns=["Date", "Employee", "Time", "Has Media", "Status", "Reviewed By", "_date_str", "_emp_norm"]
        )

    existing_pairs = set(zip(work_df["_date_str"], work_df["_emp_norm"]))
    canonical_names = {}
    for _, row in work_df.iterrows():
        if row["_emp_norm"] not in canonical_names:
            canonical_names[row["_emp_norm"]] = str(row["Employee"]).strip()

    for idx, row in work_df.iterrows():
        pair = (row["_date_str"], row["_emp_norm"])
        if pair in leave_lookup:
            meta = leave_lookup[pair]
            work_df.at[idx, "Status"] = meta["status"]
            work_df.at[idx, "Reviewed By"] = meta["approved_by"]

    extra_rows = []
    for (d_iso, emp_norm), meta in leave_lookup.items():
        if (d_iso, emp_norm) not in existing_pairs:
            new_row = {col: "" for col in work_df.columns if not col.startswith("_")}
            new_row["Date"] = d_iso
            new_row["Employee"] = canonical_names.get(emp_norm, meta["employee_display"])
            new_row["Time"] = "—"
            if "Has Media" in new_row:
                new_row["Has Media"] = False
            new_row["Status"] = meta["status"]
            new_row["Reviewed By"] = meta["approved_by"]
            extra_rows.append(new_row)

    work_df = work_df.drop(columns=["_date_str", "_emp_norm"], errors="ignore")
    if extra_rows:
        work_df = pd.concat([work_df, pd.DataFrame(extra_rows)], ignore_index=True)
    return work_df


def _calculate_monthly_with_leaves(att_df: pd.DataFrame, month_str: str, workspace_dir: str) -> pd.DataFrame:
    base_df = rules.calculate_monthly_attendance(att_df, month_str, workspace_dir)
    if att_df.empty or "Month" not in att_df.columns:
        return base_df

    month_slice = att_df[att_df["Month"] == month_str].copy()
    if month_slice.empty:
        return base_df

    month_slice["_emp_norm"] = month_slice["Employee"].astype(str).map(_normalize_emp_key)
    half_counts = (
        month_slice[month_slice["Status"] == "Half Day"]
        .groupby("_emp_norm")["Date"]
        .nunique()
        .to_dict()
    )
    leave_counts = (
        month_slice[month_slice["Status"] == "Approved Leave"]
        .groupby("_emp_norm")["Date"]
        .nunique()
        .to_dict()
    )

    if base_df.empty:
        return base_df

    result_df = base_df.copy()
    emp_col = next((c for c in result_df.columns if c.lower() in ("employee", "name", "employee name")), result_df.columns[0])
    total_col = next((c for c in result_df.columns if "total" in c.lower() and "day" in c.lower()), None)
    present_col = next((c for c in result_df.columns if "present" in c.lower()), None)

    half_col_vals = []
    leave_col_vals = []
    updated_pct_vals = []

    for _, row in result_df.iterrows():
        e_norm = _normalize_emp_key(str(row[emp_col]))
        h_days = int(half_counts.get(e_norm, 0))
        l_days = int(leave_counts.get(e_norm, 0))
        half_col_vals.append(h_days)
        leave_col_vals.append(l_days)

        if total_col and present_col and pd.notna(row[total_col]) and float(row[total_col]) > 0:
            total_d = float(row[total_col])
            raw_present = float(row[present_col]) if pd.notna(row[present_col]) else 0.0
            effective_present = min(total_d, raw_present + (0.5 * h_days) + (1.0 * l_days))
            updated_pct_vals.append(round((effective_present / total_d) * 100.0, 2))
        elif "Attendance %" in result_df.columns:
            updated_pct_vals.append(float(row["Attendance %"]))
        else:
            updated_pct_vals.append(0.0)

    result_df["Half Days"] = half_col_vals
    result_df["Approved Leaves"] = leave_col_vals
    if "Attendance %" in result_df.columns:
        result_df["Attendance %"] = updated_pct_vals

    return result_df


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
        with urllib.request.urlopen(get_req, timeout=8) as resp:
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
        with urllib.request.urlopen(put_req, timeout=10):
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
        with urllib.request.urlopen(req, timeout=5) as resp:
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


def _resolve_active_zip(primary_workspace_zip: str, shared_zip_path: str, allow_github_restore: bool = True) -> str | None:
    if os.path.exists(shared_zip_path):
        return shared_zip_path
    if os.path.exists(primary_workspace_zip):
        os.makedirs(os.path.dirname(shared_zip_path), exist_ok=True)
        with open(primary_workspace_zip, "rb") as src, open(shared_zip_path, "wb") as dst:
            dst.write(src.read())
        return shared_zip_path

    for adm in auth.list_admin_usernames():
        adm_zip = os.path.join(auth.get_user_workspace(adm), SHARED_ZIP_FILENAME)
        if os.path.exists(adm_zip):
            os.makedirs(os.path.dirname(shared_zip_path), exist_ok=True)
            with open(adm_zip, "rb") as src, open(shared_zip_path, "wb") as dst:
                dst.write(src.read())
            return shared_zip_path

    if allow_github_restore and _restore_zip_from_github(shared_zip_path):
        return shared_zip_path

    return None


@st.cache_data(show_spinner=False)
def _load_parsed_attendance_cached(
    zip_path: str,
    zip_mtime: float,
    zip_size: int,
    emp_mtime: float,
    workspace_dir: str,
):
    with zipfile.ZipFile(zip_path, "r") as z:
        all_files = [
            name
            for name in z.namelist()
            if not name.startswith("__MACOSX/") and not name.endswith("/")
        ]
        txt_filenames = [name for name in all_files if name.lower().endswith(".txt")]
        if not txt_filenames:
            return pd.DataFrame(), f"No .txt chat file found inside ZIP. Files detected: {all_files}"

        target_txt = next((n for n in txt_filenames if "_chat.txt" in n.lower()), txt_filenames[0])
        with z.open(target_txt) as f:
            raw_bytes = f.read()

    chat_df = parse_chat(raw_bytes)
    if chat_df.empty:
        return pd.DataFrame(), "Chat file opened, but no valid messages matched the date/time format."

    sig = inspect.signature(rules.apply_attendance_rules)
    if "workspace_dir" in sig.parameters:
        df = rules.apply_attendance_rules(chat_df, workspace_dir=workspace_dir)
    else:
        df = rules.apply_attendance_rules(chat_df)
    return df, ""


def _filter_request_rows(rows: list[dict], status_filter: str, employee_query: str) -> list[dict]:
    filtered = rows
    if status_filter and status_filter != "All":
        filtered = [r for r in filtered if str(r.get("status", "")).lower() == status_filter.lower()]
    q = (employee_query or "").strip().lower()
    if q:
        filtered = [
            r
            for r in filtered
            if q in str(r.get("employee", "")).lower() or q in str(r.get("submitted_by", "")).lower()
        ]
    return filtered[-MAX_REQUEST_ROWS:]


def _reset_auth_state() -> None:
    st.session_state.authenticated = False
    st.session_state.username = None
    st.session_state.role = "viewer"
    st.session_state.employee_name = ""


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
    _reset_auth_state()
if "gh_restore_attempted" not in st.session_state:
    st.session_state.gh_restore_attempted = False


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
    st.success(f"POST-LOGIN REACHED: {st.session_state.username} ({st.session_state.role})")
    if st.checkbox("Run safe debug mode (skip ZIP/rules)"):
        st.write("Debug mode active — login state is working.")
        if st.button("Logout from Debug Mode"):
            _reset_auth_state()
            st.session_state.gh_restore_attempted = False
            st.rerun()
        st.stop()

    try:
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
        approved_leave_lookup = _build_approved_leave_lookup(leave_requests)

        allow_gh = not st.session_state.gh_restore_attempted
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
                    if zip_file_input.size > MAX_ZIP_MB * 1024 * 1024:
                        st.error(f"ZIP file exceeds {MAX_ZIP_MB} MB limit.")
                        uploaded_zip = _resolve_active_zip(user_zip_path, uploaded_zip_path, allow_github_restore=allow_gh)
                    else:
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
                    uploaded_zip = _resolve_active_zip(user_zip_path, uploaded_zip_path, allow_github_restore=allow_gh)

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
                uploaded_zip = _resolve_active_zip(user_zip_path, uploaded_zip_path, allow_github_restore=allow_gh)

        st.session_state.gh_restore_attempted = True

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
                    _reset_auth_state()
                    st.session_state.gh_restore_attempted = False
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
                zip_stat = os.stat(uploaded_zip)
                emp_mtime = os.path.getmtime(private_emp_path) if os.path.exists(private_emp_path) else 0.0
                raw_att_df, parse_err = _load_parsed_attendance_cached(
                    uploaded_zip,
                    zip_stat.st_mtime,
                    zip_stat.st_size,
                    emp_mtime,
                    data_workspace,
                )
                if parse_err:
                    if parse_err.startswith("No .txt"):
                        st.error(parse_err)
                    else:
                        st.warning(parse_err)
                elif not raw_att_df.empty:
                    attendance_df = raw_att_df.copy()
                    normalized_reviewed = {
                        f"{k.split('|', 1)[0].strip()}|{_normalize_emp_key(k.split('|', 1)[1])}": v
                        for k, v in reviewed_map.items()
                        if "|" in k
                    }
                    open_req_keys = {
                        f"{str(r.get('date')).strip()}|{_normalize_emp_key(str(r.get('employee')))}"
                        for r in attendance_requests
                        if r.get("status") == "Pending"
                    }

                    def _apply_status_and_reviewer(row):
                        norm_key = f"{str(row['Date']).strip()}|{_normalize_emp_key(str(row['Employee']))}"
                        entry = normalized_reviewed.get(norm_key)
                        if entry:
                            reviewer = entry.get("reviewed_by", "Admin") if isinstance(entry, dict) else "Admin"
                            return pd.Series(["Reviewed", reviewer])
                        if norm_key in open_req_keys:
                            return pd.Series(["Pending review", ""])
                        return pd.Series([row.get("Status", "Present"), ""])

                    attendance_df[["Status", "Reviewed By"]] = attendance_df.apply(_apply_status_and_reviewer, axis=1)
                    attendance_df = _apply_approved_leaves_to_df(attendance_df, approved_leave_lookup)
            except Exception as e:
                st.error(f"Error reading ZIP file: {e}")

        if not attendance_df.empty and "Date" in attendance_df.columns:
            attendance_df["Date"] = attendance_df["Date"].astype(str).str.strip()
            attendance_df["Month"] = pd.to_datetime(attendance_df["Date"], errors="coerce").dt.to_period("M").astype(str)

        # --- KPI ROW + MINI CALENDAR ---
        k1, k2, k3, k4, kcal = st.columns([1.4, 1.4, 1.4, 1.4, 2.2])

        if not attendance_df.empty:
            dates = sorted(attendance_df["Date"].unique(), reverse=True)
            try:
                cal_focus_date = date.fromisoformat(str(dates[0]))
            except ValueError:
                cal_focus_date = date.today()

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
            p_val = 0 if attendance_df.empty else int(attendance_df["Status"].isin(["Present", "Reviewed", "Approved Leave", "Half Day"]).sum())
            st.markdown(
                f"""
            <div class="kpi-card kpi-green">
                <div class="kpi-title">Present / Approved</div>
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
                                            if (
                                                req.get("date") == str(selected_date)
                                                and _normalize_emp_key(req.get("employee", "")) == _normalize_emp_key(emp_name)
                                                and req.get("status") == "Pending"
                                            ):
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
                                            if (
                                                req.get("date") == str(selected_date)
                                                and _normalize_emp_key(req.get("employee", "")) == _normalize_emp_key(emp_name)
                                                and req.get("status") == "Pending"
                                            ):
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

        with main_right:
            with st.container(border=True):
                s_col1, s_col2 = st.columns([1.4, 1])
                with s_col1:
                    st.markdown("### Daily Shareable Summary")
                with s_col2:
                    st.markdown(
                        "<div style='background:#4CAF50;color:#081A16;font-weight:700;"
                        "padding:6px 10px;border-radius:8px;text-align:center;font-size:0.82rem;'>"
                        "Copy to WhatsApp</div>",
                        unsafe_allow_html=True,
                    )

                if not daily_report.empty and selected_date is not None:
                    report_text = generate_shareable_report(daily_report, selected_date)
                    st.text_area("WhatsApp Report", report_text, height=195, label_visibility="collapsed", disabled=not is_admin)
                else:
                    st.text_area("WhatsApp Report", "No daily report generated yet.", height=195, label_visibility="collapsed", disabled=True)

            with st.container(border=True):
                st.markdown("### Export Actions")

                if not daily_report.empty and selected_date is not None:
                    csv_data = daily_report.drop(columns=["Timestamp", "Month"], errors="ignore").to_csv(index=False).encode("utf-8")
                    st.download_button(
                        label="⬇  Download CSV",
                        data=csv_data,
                        file_name=f"{current_user}_attendance_{selected_date}.csv",
                        mime="text/csv",
                        use_container_width=True,
                    )
                else:
                    st.button("⬇  Download CSV", disabled=True, use_container_width=True)

                monthly_summary_df = pd.DataFrame()
                selected_month = None
                if not attendance_df.empty and "Month" in attendance_df.columns:
                    months = sorted(attendance_df["Month"].unique(), reverse=True)
                    selected_month = months[0]
                    monthly_summary_df = _calculate_monthly_with_leaves(attendance_df, selected_month, data_workspace)

                if not monthly_summary_df.empty and selected_month is not None:
                    monthly_csv = monthly_summary_df.to_csv(index=False).encode("utf-8")
                    st.download_button(
                        label="%  Download Monthly Summary %",
                        data=monthly_csv,
                        file_name=f"{current_user}_monthly_{selected_month}.csv",
                        mime="text/csv",
                        use_container_width=True,
                    )
                else:
                    st.button("%  Download Monthly Summary %", disabled=True, use_container_width=True)

        st.markdown("<br>", unsafe_allow_html=True)

        # --- ATTENDANCE REVIEW & LEAVE REQUESTS WORKFLOW ---
        with st.container(border=True):
            st.header("📝 Attendance Review & Leave Requests")
            req_tab_att, req_tab_leave = st.tabs(["Attendance Review Requests", "Half-Day / Multi-Day Leave Requests"])

            with req_tab_att:
                if not is_admin:
                    emp_options = sorted(attendance_df["Employee"].dropna().astype(str).unique().tolist()) if (not attendance_df.empty and "Employee" in attendance_df.columns) else []
                    with st.form("viewer_att_review_form"):
                        r_col1, r_col2 = st.columns(2)
                        with r_col1:
                            req_date = st.date_input("Attendance Date to Review", value=cal_focus_date)
                        with r_col2:
                            if emp_options:
                                req_emp = st.selectbox("Employee Name in Roster/Chat", options=emp_options)
                            else:
                                req_emp = st.text_input("Employee Name in Roster/Chat", value=st.session_state.employee_name or current_user)
                        req_reason = st.text_area("Reason (e.g., Present in office/group, marked absent by mistake)", height=85)
                        req_submit = st.form_submit_button("Submit Attendance Review Request", use_container_width=True)
                        if req_submit:
                            clean_emp = (req_emp or "").strip()
                            clean_reason = (req_reason or "").strip()
                            if not clean_emp or not clean_reason:
                                st.error("Please select/enter your Employee Name and provide a reason.")
                            else:
                                attendance_requests.append({
                                    "id": f"ATT-{len(attendance_requests) + 1:04d}",
                                    "submitted_by": current_user,
                                    "employee": clean_emp,
                                    "date": req_date.isoformat(),
                                    "reason": clean_reason,
                                    "status": "Pending",
                                    "created_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
                                    "action_by": "",
                                    "action_at": "",
                                })
                                _save_json_list(att_req_path, attendance_requests)
                                st.success("Attendance review request submitted. Status is now Pending review for that date.")
                                st.rerun()

                st.markdown("#### Submitted Attendance Review Requests")
                base_att_reqs = (
                    attendance_requests
                    if is_admin
                    else [r for r in attendance_requests if r.get("submitted_by") == current_user]
                )
                f_col1, f_col2 = st.columns(2)
                with f_col1:
                    att_status_filter = st.selectbox("Filter by Status", ["All", "Pending", "Reviewed", "Rejected"], key="att_status_f")
                with f_col2:
                    att_emp_filter = st.text_input("Filter by Employee / User", key="att_emp_f")

                visible_att_reqs = _filter_request_rows(base_att_reqs, att_status_filter, att_emp_filter)
                if visible_att_reqs:
                    att_req_df = pd.DataFrame(visible_att_reqs)
                    att_req_df.index = att_req_df.index + 1
                    att_req_df.insert(0, "S.No", att_req_df.index)
                    st.dataframe(att_req_df, use_container_width=True, hide_index=True)

                    if is_admin:
                        pending_att = [r for r in attendance_requests if r.get("status") == "Pending"]
                        if pending_att:
                            pending_labels = [f"{r['id']} | {r['date']} | {r['employee']}" for r in pending_att]
                            chosen_att_label = st.selectbox("Select Pending Attendance Request to Resolve", pending_labels, key="admin_att_req_sel")
                            chosen_att_id = chosen_att_label.split(" | ", 1)[0].strip()
                            act1, act2 = st.columns(2)
                            with act1:
                                if st.button("Approve & Mark Reviewed", use_container_width=True, key="approve_att_req"):
                                    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
                                    for r in attendance_requests:
                                        if r.get("id") == chosen_att_id:
                                            r["status"] = "Reviewed"
                                            r["action_by"] = current_user
                                            r["action_at"] = now_str
                                            reviewed_map[f"{r['date']}|{r['employee']}"] = {
                                                "status": "Reviewed",
                                                "reviewed_by": current_user,
                                                "reviewed_at": now_str,
                                            }
                                    _save_json_dict(reviewed_path, reviewed_map)
                                    _save_json_list(att_req_path, attendance_requests)
                                    st.rerun()
                            with act2:
                                if st.button("Reject Request", use_container_width=True, key="reject_att_req"):
                                    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
                                    for r in attendance_requests:
                                        if r.get("id") == chosen_att_id:
                                            r["status"] = "Rejected"
                                            r["action_by"] = current_user
                                            r["action_at"] = now_str
                                    _save_json_list(att_req_path, attendance_requests)
                                    st.rerun()
                else:
                    st.info("No matching attendance review requests.")

            with req_tab_leave:
                if not is_admin:
                    emp_options = sorted(attendance_df["Employee"].dropna().astype(str).unique().tolist()) if (not attendance_df.empty and "Employee" in attendance_df.columns) else []
                    with st.form("viewer_leave_form"):
                        l_col1, l_col2, l_col3 = st.columns(3)
                        with l_col1:
                            leave_type = st.selectbox("Leave Type", ["Half Day Leave", "Full / Multi-Day Leave"])
                        with l_col2:
                            start_leave_date = st.date_input("Start Date", value=date.today(), key="leave_start_d")
                        with l_col3:
                            end_leave_date = st.date_input("End Date (same day for Half Day)", value=date.today(), key="leave_end_d")

                        if emp_options:
                            leave_emp = st.selectbox("Employee Name", options=emp_options, key="leave_emp_sel")
                        else:
                            leave_emp = st.text_input("Employee Name", value=st.session_state.employee_name or current_user, key="leave_emp_txt")

                        leave_reason = st.text_area("Reason for Leave / Half Day", height=80, key="leave_reason_txt")
                        uploaded_doc = st.file_uploader(
                            f"Attach Supporting Document (PDF, PNG, JPG, JPEG, DOCX — Max {MAX_DOC_MB} MB)",
                            type=["pdf", "png", "jpg", "jpeg", "docx"],
                            key="leave_doc_uploader",
                        )
                        leave_submit = st.form_submit_button("Submit Leave Request to Admin", use_container_width=True)
                        if leave_submit:
                            eff_end = start_leave_date if leave_type == "Half Day Leave" else max(start_leave_date, end_leave_date)
                            day_count = 0.5 if leave_type == "Half Day Leave" else len(_expand_date_range(start_leave_date, eff_end))
                            clean_emp = (leave_emp or "").strip()
                            clean_reason = (leave_reason or "").strip()
                            if not clean_emp or not clean_reason:
                                st.error("Please provide your Employee Name and reason for leave.")
                            elif uploaded_doc is not None and uploaded_doc.size > MAX_DOC_MB * 1024 * 1024:
                                st.error(f"Supporting document exceeds {MAX_DOC_MB} MB limit.")
                            else:
                                saved_doc_name = ""
                                if uploaded_doc is not None:
                                    req_seq = f"LV-{len(leave_requests) + 1:04d}"
                                    saved_doc_name = f"{req_seq}_{_safe_filename(uploaded_doc.name)}"
                                    doc_full_path = os.path.join(leave_docs_path, saved_doc_name)
                                    with open(doc_full_path, "wb") as df_out:
                                        df_out.write(uploaded_doc.getbuffer())

                                leave_requests.append({
                                    "id": f"LV-{len(leave_requests) + 1:04d}",
                                    "submitted_by": current_user,
                                    "employee": clean_emp,
                                    "leave_type": leave_type,
                                    "start_date": start_leave_date.isoformat(),
                                    "end_date": eff_end.isoformat(),
                                    "days": day_count,
                                    "reason": clean_reason,
                                    "document": saved_doc_name,
                                    "status": "Pending",
                                    "created_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
                                    "action_by": "",
                                    "action_at": "",
                                })
                                _save_json_list(leave_req_path, leave_requests)
                                st.success("Leave request submitted to Admin.")
                                st.rerun()

                st.markdown("#### Submitted Leave Requests")
                base_leave_reqs = (
                    leave_requests
                    if is_admin
                    else [r for r in leave_requests if r.get("submitted_by") == current_user]
                )
                lf_col1, lf_col2 = st.columns(2)
                with lf_col1:
                    lv_status_filter = st.selectbox("Filter by Status", ["All", "Pending", "Approved", "Rejected"], key="lv_status_f")
                with lf_col2:
                    lv_emp_filter = st.text_input("Filter by Employee / User", key="lv_emp_f")

                visible_leave_reqs = _filter_request_rows(base_leave_reqs, lv_status_filter, lv_emp_filter)
                if visible_leave_reqs:
                    lv_df = pd.DataFrame(visible_leave_reqs)
                    lv_df.index = lv_df.index + 1
                    lv_df.insert(0, "S.No", lv_df.index)
                    st.dataframe(lv_df, use_container_width=True, hide_index=True)

                    docs_available = [r for r in visible_leave_reqs if r.get("document")]
                    if docs_available:
                        doc_choices = {f"{r['id']} - {r['document']}": r["document"] for r in docs_available}
                        pick_doc_label = st.selectbox("Download Attached Document", list(doc_choices.keys()), key="pick_leave_doc")
                        chosen_doc_file = doc_choices[pick_doc_label]
                        chosen_doc_path = os.path.join(leave_docs_path, chosen_doc_file)
                        if os.path.exists(chosen_doc_path):
                            with open(chosen_doc_path, "rb") as f_doc:
                                st.download_button(
                                    label=f"⬇ Download {chosen_doc_file}",
                                    data=f_doc.read(),
                                    file_name=chosen_doc_file,
                                    use_container_width=True,
                                    key="dl_leave_doc_btn",
                                )

                    if is_admin:
                        pending_lvs = [r for r in leave_requests if r.get("status") == "Pending"]
                        if pending_lvs:
                            lv_labels = [
                                f"{r['id']} | {r['employee']} | {r['leave_type']} ({r['start_date']} to {r['end_date']})"
                                for r in pending_lvs
                            ]
                            chosen_lv_label = st.selectbox("Select Pending Leave Request", lv_labels, key="admin_lv_sel")
                            chosen_lv_id = chosen_lv_label.split(" | ", 1)[0].strip()
                            l_act1, l_act2 = st.columns(2)
                            with l_act1:
                                if st.button("Approve Leave", use_container_width=True, key="approve_lv_btn"):
                                    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
                                    for r in leave_requests:
                                        if r.get("id") == chosen_lv_id:
                                            r["status"] = "Approved"
                                            r["action_by"] = current_user
                                            r["action_at"] = now_str
                                    _save_json_list(leave_req_path, leave_requests)
                                    st.rerun()
                            with l_act2:
                                if st.button("Reject Leave", use_container_width=True, key="reject_lv_btn"):
                                    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
                                    for r in leave_requests:
                                        if r.get("id") == chosen_lv_id:
                                            r["status"] = "Rejected"
                                            r["action_by"] = current_user
                                            r["action_at"] = now_str
                                    _save_json_list(leave_req_path, leave_requests)
                                    st.rerun()
                else:
                    st.info("No matching leave requests.")

        st.markdown("<br>", unsafe_allow_html=True)

        # --- MONTHLY ATTENDANCE SUMMARY SECTION ---
        if not attendance_df.empty and "Month" in attendance_df.columns:
            with st.container(border=True):
                st.header("📊 Monthly Attendance Summary (%)")
                months = sorted(attendance_df["Month"].unique(), reverse=True)
                chosen_month = st.selectbox("Select Month for Overall Percentage", months, key="monthly_picker")
                m_df = _calculate_monthly_with_leaves(attendance_df, chosen_month, data_workspace)

                if not m_df.empty:
                    m_df = m_df.reset_index(drop=True)
                    m_df.index = m_df.index + 1
                    st.dataframe(
                        m_df,
                        use_container_width=True,
                        column_config={
                            "Attendance %": st.column_config.ProgressColumn(
                                "Attendance %",
                                format="%.2f%%",
                                min_value=0,
                                max_value=100,
                            )
                        },
                    )
                    st.text_area(
                        "Monthly WhatsApp Summary",
                        generate_monthly_shareable_report(m_df, chosen_month),
                        height=160,
                        disabled=not is_admin,
                    )
    except Exception as exc:
        st.error(f"Dashboard render error: {exc}")
        st.exception(exc)
