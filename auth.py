import os
import re
import json
import hashlib
import shutil

USERS_FILE = "users.json"
BACKUP_USERS_FILE = os.path.join("workspaces", "users_backup.json")
WORKSPACES_DIR = "workspaces"
MASTER_RECOVERY_KEY = "TECHNKA2026"

DEFAULT_ADMIN_ACCOUNTS = {
    "adminaditya@123": ("Aditya#Adm901", "Aditya"),
    "adminravi@123": ("Ravi#Adm402", "Ravi"),
    "adminmanish@123": ("Manish#Adm703", "Manish"),
    "adminops@123": ("Ops#Adm804", "Admin 4"),
}


def _hash_password(password: str, salt: str) -> str:
    return hashlib.sha256(f"{salt}:{password}".encode("utf-8")).hexdigest()


def _sanitize_username(username: str) -> str:
    return (username or "").strip().lower()


def _is_valid_username(username: str) -> bool:
    return bool(re.fullmatch(r"[a-z0-9@._-]{3,40}", username))


def _workspace_key(username: str) -> str:
    return re.sub(r"[^a-z0-9_-]", "_", _sanitize_username(username)) or "default"


def get_user_workspace(username: str) -> str:
    path = os.path.join(WORKSPACES_DIR, _workspace_key(username))
    os.makedirs(path, exist_ok=True)
    return path


def delete_user_data(username: str) -> None:
    path = get_user_workspace(username)
    if os.path.exists(path):
        shutil.rmtree(path, ignore_errors=True)
        os.makedirs(path, exist_ok=True)


def _write_user_files(users: dict) -> None:
    os.makedirs(WORKSPACES_DIR, exist_ok=True)
    with open(USERS_FILE, "w", encoding="utf-8") as f:
        json.dump(users, f, indent=2)
    with open(BACKUP_USERS_FILE, "w", encoding="utf-8") as bf:
        json.dump(users, bf, indent=2)


def _seed_default_admins(users: dict) -> dict:
    updated = dict(users)
    changed = False

    # Ensure no two default admins ever share the same hash
    seen_hashes = set()
    for existing_id, existing_info in updated.items():
        if isinstance(existing_info, dict) and existing_id not in DEFAULT_ADMIN_ACCOUNTS:
            h = existing_info.get("password_hash")
            if h:
                seen_hashes.add(h)

    for admin_id, (unique_pwd, emp_label) in DEFAULT_ADMIN_ACCOUNTS.items():
        existing = updated.get(admin_id)
        if not isinstance(existing, dict):
            salt = os.urandom(8).hex()
            pwd_hash = _hash_password(unique_pwd, salt)
            updated[admin_id] = {
                "salt": salt,
                "password_hash": pwd_hash,
                "role": "admin",
                "employee_name": emp_label,
            }
            seen_hashes.add(pwd_hash)
            os.makedirs(get_user_workspace(admin_id), exist_ok=True)
            changed = True
        else:
            current_hash = existing.get("password_hash")
            if not current_hash or current_hash in seen_hashes:
                salt = os.urandom(8).hex()
                pwd_hash = _hash_password(unique_pwd, salt)
                existing["salt"] = salt
                existing["password_hash"] = pwd_hash
                existing["role"] = "admin"
                if not existing.get("employee_name"):
                    existing["employee_name"] = emp_label
                updated[admin_id] = existing
                seen_hashes.add(pwd_hash)
                changed = True
            else:
                seen_hashes.add(current_hash)

    if changed:
        _write_user_files(updated)
    return updated


def _load_users() -> dict:
    os.makedirs(WORKSPACES_DIR, exist_ok=True)
    data = {}

    if os.path.exists(USERS_FILE):
        try:
            with open(USERS_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    data = loaded
        except Exception:
            data = {}

    if not data and os.path.exists(BACKUP_USERS_FILE):
        try:
            with open(BACKUP_USERS_FILE, "r", encoding="utf-8") as bf:
                backup_loaded = json.load(bf)
                if isinstance(backup_loaded, dict):
                    data = backup_loaded
        except Exception:
            data = {}

    return _seed_default_admins(data)


def _save_users(users: dict) -> None:
    _write_user_files(_seed_default_admins(users))


def register_viewer_user(username: str, password: str, employee_name: str = ""):
    clean_user = _sanitize_username(username)
    if not _is_valid_username(clean_user):
        return False, "Username must be 3-40 characters (letters, numbers, @, ., _, -)."
    if "admin" in clean_user:
        return False, "Public sign-up cannot create an admin account."
    if not password or len(password) < 6:
        return False, "Password must be at least 6 characters."

    users = _load_users()
    if clean_user in users:
        return False, "Username already exists."

    salt = os.urandom(8).hex()
    users[clean_user] = {
        "salt": salt,
        "password_hash": _hash_password(password, salt),
        "role": "viewer",
        "employee_name": (employee_name or "").strip(),
    }
    _save_users(users)
    os.makedirs(get_user_workspace(clean_user), exist_ok=True)
    return True, "Viewer account created. You can now log in."


def create_admin_account(actor_role: str, new_admin_username: str, password: str, employee_name: str = ""):
    if actor_role != "admin":
        return False, "Only an authenticated admin can create admin accounts."

    clean_user = _sanitize_username(new_admin_username)
    if not _is_valid_username(clean_user):
        return False, "Invalid username format."
    if "admin" not in clean_user:
        return False, "Admin ID must include the word 'admin' (e.g., adminravi@123)."
    if not password or len(password) < 6:
        return False, "Password must be at least 6 characters."

    users = _load_users()
    if clean_user in users:
        return False, "This admin ID already exists."

    salt = os.urandom(8).hex()
    users[clean_user] = {
        "salt": salt,
        "password_hash": _hash_password(password, salt),
        "role": "admin",
        "employee_name": (employee_name or "").strip(),
    }
    _save_users(users)
    os.makedirs(get_user_workspace(clean_user), exist_ok=True)
    return True, f"Admin account '{clean_user}' created."


def admin_reset_admin_password(actor_role: str, target_admin_username: str, new_password: str):
    if actor_role != "admin":
        return False, "Only an authenticated admin can reset admin passwords."

    clean_target = _sanitize_username(target_admin_username)
    if not new_password or len(new_password) < 6:
        return False, "New password must be at least 6 characters."

    users = _load_users()
    target_data = users.get(clean_target)
    if not target_data or target_data.get("role") != "admin":
        return False, "Target admin account not found."

    salt = os.urandom(8).hex()
    target_data["salt"] = salt
    target_data["password_hash"] = _hash_password(new_password, salt)
    users[clean_target] = target_data
    _save_users(users)
    return True, f"Password updated for admin '{clean_target}'."


def list_admin_usernames() -> list:
    users = _load_users()
    return sorted([u for u, info in users.items() if isinstance(info, dict) and info.get("role") == "admin"])


def authenticate_user(username: str, password: str):
    clean_user = _sanitize_username(username)
    users = _load_users()
    user_data = users.get(clean_user)
    if not user_data:
        return False, None

    salt = user_data.get("salt")
    stored_hash = user_data.get("password_hash") or user_data.get("hash") or user_data.get("password")

    is_valid = False
    if salt and stored_hash:
        is_valid = _hash_password(password, salt) == stored_hash
    elif stored_hash and not salt:
        plain_sha = hashlib.sha256((password or "").encode("utf-8")).hexdigest()
        if password == stored_hash or plain_sha == stored_hash:
            is_valid = True
            new_salt = os.urandom(8).hex()
            user_data["salt"] = new_salt
            user_data["password_hash"] = _hash_password(password, new_salt)
            users[clean_user] = user_data
            _save_users(users)

    if is_valid:
        role = user_data.get("role", "viewer")
        emp_name = user_data.get("employee_name", "")
        return True, {"username": clean_user, "role": role, "employee_name": emp_name}
    return False, None


def reset_viewer_password(username: str, verification_input: str, new_password: str):
    clean_user = _sanitize_username(username)
    users = _load_users()
    user_data = users.get(clean_user)
    if not user_data:
        return False, "Username not found."
    if user_data.get("role") == "admin":
        return False, "Admin passwords can only be reset by a logged-in admin."
    if not new_password or len(new_password) < 6:
        return False, "New password must be at least 6 characters."

    saved_emp_name = (user_data.get("employee_name") or "").strip().lower()
    verify_clean = (verification_input or "").strip().lower()

    is_emp_match = bool(saved_emp_name and verify_clean == saved_emp_name)
    is_master_match = verify_clean == MASTER_RECOVERY_KEY.lower()
    is_username_only_fallback = (not saved_emp_name) and (verify_clean == clean_user)

    if not (is_emp_match or is_master_match or is_username_only_fallback):
        return False, "Verification failed. Enter your registered Employee Name or recovery key."

    new_salt = os.urandom(8).hex()
    user_data["salt"] = new_salt
    user_data["password_hash"] = _hash_password(new_password, new_salt)
    users[clean_user] = user_data
    _save_users(users)
    return True, "Password updated. You can now log in."
