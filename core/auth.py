"""
Authentication module — multi-user password hashing, session tokens, config persistence.
Config stored in data/auth.json. Uses bcrypt directly.
"""

import enum
import hashlib
import json
import os
import secrets
import threading
import time
import logging
from pathlib import Path
from typing import Optional, Dict, Any, List

import bcrypt
import pyotp

logger = logging.getLogger(__name__)


from core.atomic_io import atomic_write_json as _atomic_write_json  # noqa: E402

DEFAULT_PRIVILEGES = {
    "can_use_agent": True,
    "can_use_browser": True,
    "can_use_bash": False,
    "can_use_documents": True,
    "can_use_research": True,
    "can_generate_images": True,
    "can_manage_memory": True,
    "max_messages_per_day": 0,
    "allowed_models": [],
    "allowed_models_restricted": False,
    # Explicit "block every model" sentinel. An empty `allowed_models` list is
    # ambiguous — it's also what gets sent when the admin clicks "[All]" — so
    # we need a dedicated flag to express "this user may use no models at all"
    # distinctly from "this user has no restriction".
    "block_all_models": False,
}

# Admins get everything
ADMIN_PRIVILEGES = {k: (True if isinstance(v, bool) else (0 if isinstance(v, int) else [])) for k, v in DEFAULT_PRIVILEGES.items()}
ADMIN_PRIVILEGES["allowed_models_restricted"] = False
# Admins must never be blocked from using models — the generic dict
# comprehension above flips every boolean default to True, which would be
# backwards for this sentinel.
ADMIN_PRIVILEGES["block_all_models"] = False

# ---------------------------------------------------------------------------
# SIH26117 MRPL Industrial Departmental Roles & Clearance Levels
# ---------------------------------------------------------------------------
DEPARTMENT_ROLES = (
    "PROCESS_ENGINEERING",
    "MECHANICAL_INTEGRITY_NDT",
    "OPERATIONS_TAR",
    "HSE_SAFETY",
    "EXECUTIVE_MANAGEMENT",
    "GENERAL_OPERATIONS",
)

CLEARANCE_LEVELS = {
    "UNCLASSIFIED": 1,
    "CONFIDENTIAL_INTERNAL": 2,
    "RESTRICTED_ENGINEERING": 3,
    "SECRET_EXECUTIVE": 4,
}

DEPARTMENT_PERMISSIONS = {
    "PROCESS_ENGINEERING": {
        "allowed_tools": {
            "calc_vessel_thickness_api510",
            "calc_pipe_thickness_api570",
            "calc_pump_hydraulics",
            "calc_heat_exchanger_duty",
            "optimize_crude_blend",
            "plan_refinery_turnaround",
            "inspect_pid_drawing",
            "verify_audit_log",
            "read_file",
            "create_document",
            "edit_document",
            "manage_documents",
        },
        "max_clearance": "RESTRICTED_ENGINEERING",
        "allowed_vaults": ["pids", "heat_mass_balances", "crude_assays", "general_sops"],
    },
    "MECHANICAL_INTEGRITY_NDT": {
        "allowed_tools": {
            "calc_vessel_thickness_api510",
            "calc_pipe_thickness_api570",
            "inspect_pid_drawing",
            "verify_audit_log",
            "read_file",
            "create_document",
            "edit_document",
            "manage_documents",
        },
        "max_clearance": "CONFIDENTIAL_INTERNAL",
        "allowed_vaults": ["ndt_logs", "corrosion_loops", "vessel_registers", "api_standards"],
    },
    "OPERATIONS_TAR": {
        "allowed_tools": {
            "plan_refinery_turnaround",
            "inspect_pid_drawing",
            "calc_pump_hydraulics",
            "verify_audit_log",
            "read_file",
            "create_document",
            "edit_document",
            "manage_documents",
        },
        "max_clearance": "CONFIDENTIAL_INTERNAL",
        "allowed_vaults": ["turnaround_schedules", "blind_lists", "permits_jsa"],
    },
    "HSE_SAFETY": {
        "allowed_tools": {
            "inspect_pid_drawing",
            "verify_audit_log",
            "read_file",
            "create_document",
            "edit_document",
            "manage_documents",
        },
        "max_clearance": "RESTRICTED_ENGINEERING",
        "allowed_vaults": ["hazop_studies", "moc_records", "incident_reports"],
    },
    "EXECUTIVE_MANAGEMENT": {
        "allowed_tools": {
            "optimize_crude_blend",
            "plan_refinery_turnaround",
            "verify_audit_log",
            "read_file",
            "create_document",
            "edit_document",
            "manage_documents",
        },
        "max_clearance": "SECRET_EXECUTIVE",
        "allowed_vaults": ["board_memos", "capex_proposals", "audit_reports", "general_sops"],
    },
    "GENERAL_OPERATIONS": {
        "allowed_tools": {
            "read_file",
            "create_document",
            "manage_documents",
        },
        "max_clearance": "UNCLASSIFIED",
        "allowed_vaults": ["general_sops"],
    },
}

from src.constants import AUTH_FILE, PASSWORD_MIN_LENGTH
from src.owner_identity import RESERVED_AUTH_USERNAMES
DEFAULT_AUTH_PATH = AUTH_FILE
TOKEN_TTL = 60 * 60 * 24 * 7  # 7 days

# Usernames the auth + middleware layer reserves for request sentinels and
# internal storage owners; they must never belong to a real login account.
# "internal-tool" is the most dangerous because `core.middleware.require_admin`
# treats it as the in-process tool loopback. "api" collides with bearer-token
# attribution. "demo"/"system" are synthetic owners already special-cased by
# scheduler/assistant/research paths. The Default/Local owner is a storage
# bucket for explicit auth-disabled no-login mode, not a login username.
RESERVED_USERNAMES = frozenset(RESERVED_AUTH_USERNAMES)


def normalize_known_username(users: Dict[str, Any], username: str | None) -> Optional[str]:
    """Return a normalized username only when it exists in the auth user map."""
    key = str(username or "").strip().lower()
    if not key or key not in users:
        return None
    return key


def _hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def _verify_password(password: str, hashed: str) -> bool:
    return bcrypt.checkpw(password.encode("utf-8"), hashed.encode("utf-8"))


class SetAdminResult(enum.Enum):
    """Outcome of AuthManager.set_admin, so callers can map each case to a
    precise response instead of guessing from a bare bool."""
    OK = "ok"
    USER_NOT_FOUND = "user_not_found"
    NOT_AUTHORIZED = "not_authorized"   # requester is not an admin
    LAST_ADMIN = "last_admin"           # would remove the last remaining admin


class AuthManager:
    """Manages multi-user password + session-token auth system."""

    def __init__(self, auth_path: str = DEFAULT_AUTH_PATH):
        self.auth_path = auth_path
        self._sessions_path = os.path.join(os.path.dirname(auth_path), "sessions.json")
        self._config: Dict[str, Any] = {}
        self._sessions: Dict[str, Dict[str, Any]] = {}  # token -> {username, expiry}
        # Guards mutations of self._sessions and the on-disk sessions.json.
        # Validate/create/revoke run concurrently from the FastAPI threadpool.
        self._sessions_lock = threading.RLock()
        # Guards all mutations of self._config and the on-disk auth.json so
        # concurrent create/delete/rename/privilege operations don't interleave
        # and corrupt the user database.
        self._config_lock = threading.Lock()
        # Guards the first-run setup check-and-write so concurrent requests
        # cannot both observe is_configured==False and both create admin accounts.
        self._setup_lock = threading.Lock()
        self._load()
        self._load_sessions()
        self._migrate_single_user()
        self._drop_reserved_loaded_users()
        self._migrate_legacy_admin_role()

    def _load(self):
        try:
            if os.path.exists(self.auth_path):
                with open(self.auth_path, "r", encoding="utf-8") as f:
                    self._config = json.load(f)
                # Normalize all stored usernames to lowercase so they match
                # the .strip().lower() applied at login/verify time. Fixes
                # "Invalid credentials" when auth.json was written with
                # mixed-case keys (e.g. via manual edit or a future migration).
                if "users" in self._config:
                    self._config["users"] = {
                        k.strip().lower(): v
                        for k, v in self._config["users"].items()
                    }
                logger.info("Auth config loaded")
            else:
                self._config = {}
                logger.info("No auth config found — first-run setup required")
        except Exception as e:
            logger.error(f"Failed to load auth config: {e}")
            self._config = {}

    def _load_sessions(self):
        """Load persisted session tokens from disk, pruning expired ones."""
        try:
            if os.path.exists(self._sessions_path):
                with open(self._sessions_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                now = time.time()
                self._sessions = {k: v for k, v in data.items() if v.get("expiry", 0) > now}
                pruned = len(data) - len(self._sessions)
                if pruned > 0:
                    self._save_sessions()
                logger.info(f"Loaded {len(self._sessions)} session(s) from disk")
        except Exception as e:
            logger.error(f"Failed to load sessions: {e}")
            self._sessions = {}

    def _save_sessions(self):
        """Persist session tokens to disk (atomic, lock-guarded)."""
        try:
            with self._sessions_lock:
                snapshot = dict(self._sessions)
            _atomic_write_json(self._sessions_path, snapshot)
        except Exception as e:
            logger.error(f"Failed to save sessions: {e}")

    def _migrate_single_user(self):
        """Migrate old single-user format to multi-user format."""
        if "password_hash" in self._config and "users" not in self._config:
            old_user = str(self._config.get("username", "admin") or "admin").strip().lower()
            if old_user in RESERVED_USERNAMES:
                logger.warning(
                    "Migrating legacy single-user reserved username '%s' to 'admin'",
                    old_user,
                )
                old_user = "admin"
            old_hash = self._config["password_hash"]
            with self._config_lock:
                self._config = {
                    "users": {
                        old_user: {
                            "password_hash": old_hash,
                            "created": time.time(),
                            "is_admin": True,
                        }
                    }
                }
                self._save()
            logger.info(f"Migrated single-user auth to multi-user (admin: {old_user})")

    def _drop_reserved_loaded_users(self):
        """Fail closed for legacy/manual auth rows that collide with sentinels."""
        users = self._config.get("users")
        if not isinstance(users, dict):
            return
        normalized = {}
        removed = []
        for username, data in users.items():
            key = str(username or "").strip().lower()
            if not key:
                continue
            if key in RESERVED_USERNAMES:
                removed.append(key)
                continue
            normalized[key] = data
        if removed or normalized != users:
            with self._config_lock:
                self._config["users"] = normalized
                self._save()
        if removed:
            logger.warning(
                "Removed reserved username(s) from auth config: %s",
                ", ".join(sorted(set(removed))),
            )

    def _migrate_legacy_admin_role(self):
        """Normalize setup.py's old role='admin' marker to is_admin=True."""
        changed = False
        for username, user in self.users.items():
            if user.get("role") == "admin" and "is_admin" not in user:
                user["is_admin"] = True
                changed = True
                logger.info(f"Migrated legacy admin role for '{username}'")
        if changed:
            self._save()

    def _save(self):
        _atomic_write_json(self.auth_path, self._config, indent=2)

    @property
    def users(self) -> Dict[str, Any]:
        return self._config.get("users", {})

    @property
    def signup_enabled(self) -> bool:
        return self._config.get("signup_enabled", False)

    @signup_enabled.setter
    def signup_enabled(self, value: bool):
        with self._config_lock:
            self._config["signup_enabled"] = value
            self._save()

    @property
    def is_configured(self) -> bool:
        return len(self.users) > 0

    def policy(self) -> dict:
        """Return public auth policy constants for the frontend."""
        return {
            "password_min_length": PASSWORD_MIN_LENGTH,
            "reserved_usernames": sorted(RESERVED_USERNAMES),
            "signup_enabled": self.signup_enabled,
            "session_days": TOKEN_TTL // 86400,
            "department_roles": list(DEPARTMENT_ROLES),
            "clearance_levels": list(CLEARANCE_LEVELS.keys()),
            "available_vaults": self.all_known_vaults(),
        }

    # ------------------------------------------------------------------
    # Account management
    # ------------------------------------------------------------------

    def setup(self, username: str, password: str) -> bool:
        """First-run admin setup. Only works if no users exist."""
        with self._setup_lock:
            if self.is_configured:
                return False
            return self.create_user(username, password, is_admin=True)

    def create_user(
        self,
        username: str,
        password: str,
        is_admin: bool = False,
        department: Optional[str] = None,
        clearance: Optional[str] = None,
        must_change_password: bool = False,
    ) -> bool:
        """Create a new user account with optional industrial department and clearance."""
        username = username.strip().lower()
        if not username:
            return False
        if username in RESERVED_USERNAMES:
            logger.warning("Refused to create reserved username '%s'", username)
            return False
        with self._config_lock:
            if username in self.users:
                return False
            if "users" not in self._config:
                self._config["users"] = {}

            dept = (department or ("EXECUTIVE_MANAGEMENT" if is_admin else "GENERAL_OPERATIONS")).upper()
            if dept not in DEPARTMENT_ROLES:
                dept = "GENERAL_OPERATIONS"

            clr = (clearance or ("SECRET_EXECUTIVE" if is_admin else "UNCLASSIFIED")).upper()
            if clr not in CLEARANCE_LEVELS:
                clr = "UNCLASSIFIED"

            self._config["users"][username] = {
                "password_hash": _hash_password(password),
                "created": time.time(),
                "is_admin": is_admin,
                "department": dept,
                "clearance": clr,
                "must_change_password": bool(must_change_password),
                "privileges": dict(ADMIN_PRIVILEGES if is_admin else DEFAULT_PRIVILEGES),
            }
            self._save()
        logger.info(f"Created user '{username}' (admin={is_admin}, dept={dept}, clr={clr})")
        return True

    def delete_user(self, username: str, requesting_user: str) -> bool:
        """Delete a user. Only admins can delete, and can't delete themselves.

        SECURITY: also revoke every active session token belonging to this
        user so any open browser tab they have gets kicked back to /login
        on the next request. Without this the user kept full access until
        their cookie expired naturally (default ~30 days).
        """
        username = username.strip().lower()
        with self._config_lock:
            if username not in self.users:
                return False
            if username == requesting_user:
                return False
            if not self.users.get(requesting_user, {}).get("is_admin"):
                return False
            # Revoke API bearer tokens before removing the auth row. The bearer
            # path authenticates from ApiToken rows and does not require the
            # owner to still exist, so a successful delete must not leave active
            # rows behind. If the token store is unavailable, fail closed and
            # keep the user/session state intact so the admin can retry.
            try:
                from core.database import get_db_session, ApiToken
                with get_db_session() as db:
                    removed_tokens = db.query(ApiToken).filter(ApiToken.owner == username).delete()
                if removed_tokens:
                    logger.info(
                        f"Revoked {removed_tokens} API token(s) owned by deleted user '{username}'"
                    )
            except Exception:
                logger.warning(f"Failed to revoke API tokens for deleted user '{username}'")
                return False
            del self._config["users"][username]
            self._save()
        # Purge all sessions belonging to this user. validate_token doesn't
        # cross-check `self.users`, so without this step a deleted user's
        # cookie keeps authenticating.
        revoked = 0
        with self._sessions_lock:
            to_drop = [tok for tok, sess in self._sessions.items()
                       if (sess or {}).get("username") == username]
            for tok in to_drop:
                self._sessions.pop(tok, None)
                revoked += 1
        if revoked:
            self._save_sessions()
        logger.info(f"Deleted user '{username}' (by {requesting_user}); revoked {revoked} active session(s)")
        return True

    def rename_user(self, old_username: str, new_username: str, requesting_user: str) -> bool:
        """Rename a user in auth config and active sessions. Admin only."""
        old_username = old_username.strip().lower()
        new_username = new_username.strip().lower()
        requesting_user = (requesting_user or "").strip().lower()
        if not old_username or not new_username:
            return False
        if new_username in RESERVED_USERNAMES:
            logger.warning("Refused to rename '%s' into reserved username '%s'", old_username, new_username)
            return False
        with self._config_lock:
            if old_username not in self.users:
                return False
            if new_username in self.users:
                return False
            if not self.users.get(requesting_user, {}).get("is_admin"):
                return False
            self._config.setdefault("users", {})[new_username] = self._config["users"].pop(old_username)
            self._save()

        renamed_sessions = 0
        with self._sessions_lock:
            for sess in self._sessions.values():
                sess_user = str((sess or {}).get("username") or "").strip().lower()
                if sess_user == old_username:
                    sess["username"] = new_username
                    renamed_sessions += 1
        if renamed_sessions:
            self._save_sessions()
        logger.info(
            "Renamed user '%s' -> '%s' (by %s); updated %d active session(s)",
            old_username, new_username, requesting_user, renamed_sessions,
        )
        return True

    def is_admin(self, username: str) -> bool:
        return self.users.get(username, {}).get("is_admin", False)

    def list_users(self) -> List[Dict[str, Any]]:
        return [
            {
                "username": u,
                "is_admin": d.get("is_admin", False),
                "privileges": self.get_privileges(u),
                "department": self.get_user_department(u),
                "clearance": self.get_user_clearance(u),
                "must_change_password": bool(d.get("must_change_password", False)),
            }
            for u, d in self.users.items()
        ]

    def get_privileges(self, username: str) -> Dict[str, Any]:
        """Get privileges for a user. Admins get all privileges."""
        user = self.users.get(username, {})
        if user.get("is_admin"):
            return dict(ADMIN_PRIVILEGES)
        # Merge stored privileges with defaults (in case new privileges were added)
        stored = user.get("privileges", {})
        return {**DEFAULT_PRIVILEGES, **stored}

    def set_privileges(self, username: str, privileges: Dict[str, Any]) -> bool:
        """Update privileges for a user. Can't modify admin privileges."""
        username = username.strip().lower()
        with self._config_lock:
            if username not in self.users:
                return False
            if self.users[username].get("is_admin"):
                return False  # admins always have full access
            # Only allow known privilege keys
            current = self.get_privileges(username)
            for k, v in privileges.items():
                if k in DEFAULT_PRIVILEGES:
                    current[k] = v
            self._config["users"][username]["privileges"] = current
            self._save()
        logger.info(f"Updated privileges for '{username}': {current}")
        return True

    def set_admin(self, username: str, is_admin: bool,
                  requesting_user: str) -> SetAdminResult:
        """Promote/demote an existing user to/from admin. Admin only.

        Refuses to remove the last remaining admin so the instance can never
        be locked out of admin access; self-demotion is allowed as long as
        another admin remains. Admin status is re-checked live on every
        request, so unlike delete/rename no session or token revocation is
        needed — a demoted admin simply fails the next is_admin() gate.

        Promotion stashes the user's current privilege map and demotion
        restores it, so a temporary admin stint can't silently broaden a
        user's non-admin access; users without a stash (created as admin,
        or promoted before stashing existed) demote to DEFAULT_PRIVILEGES.

        Counting admins and flipping the flag happen in one critical section
        so two concurrent demotions can't race the admin count to zero.
        """
        username = (username or "").strip().lower()
        requesting_user = (requesting_user or "").strip().lower()
        is_admin = bool(is_admin)
        with self._config_lock:
            target = self._config.get("users", {}).get(username)
            if target is None:
                return SetAdminResult.USER_NOT_FOUND
            if not self.users.get(requesting_user, {}).get("is_admin"):
                return SetAdminResult.NOT_AUTHORIZED
            currently_admin = bool(target.get("is_admin"))
            if currently_admin == is_admin:
                return SetAdminResult.OK  # no-op; leave privileges untouched
            if currently_admin and not is_admin:
                admin_count = sum(1 for d in self.users.values() if d.get("is_admin"))
                if admin_count <= 1:
                    return SetAdminResult.LAST_ADMIN
            # Write order matters for lock-free readers: get_privileges()
            # reads without _config_lock and trusts is_admin, so the admin
            # flag must be flipped while the stored map is safe to expose —
            # before writing admin privileges on promote, after restoring
            # the pre-admin map on demote.
            if is_admin:
                target["is_admin"] = True
                # Stash the pre-admin map so a later demotion can restore it.
                # While is_admin is set the stored map is inert: get_privileges
                # short-circuits to ADMIN_PRIVILEGES and set_privileges refuses
                # admins, so only set_admin ever touches the stash.
                target["privileges_before_admin"] = dict(
                    target.get("privileges") or DEFAULT_PRIVILEGES
                )
                target["privileges"] = dict(ADMIN_PRIVILEGES)
            else:
                # Restore the stashed pre-admin map. Fall back to defaults for
                # users created as admins (their stored map is ADMIN_PRIVILEGES,
                # which must not leak past demotion — e.g. can_use_bash) and
                # for admins promoted before the stash existed.
                target["privileges"] = dict(
                    target.pop("privileges_before_admin", None)
                    or DEFAULT_PRIVILEGES
                )
                target["is_admin"] = False
            self._save()
        logger.info("Set is_admin=%s for '%s' (by '%s')", is_admin, username, requesting_user)
        return SetAdminResult.OK

    def change_password(self, username: str, current_password: str, new_password: str) -> bool:
        username = username.strip().lower()
        if username not in self.users:
            return False
        if not _verify_password(current_password, self.users[username]["password_hash"]):
            return False
        with self._config_lock:
            self._config["users"][username]["password_hash"] = _hash_password(new_password)
            self._config["users"][username]["must_change_password"] = False
            self._save()
        return True

    def must_change_password(self, username: Optional[str]) -> bool:
        if not username:
            return False
        return bool(self.users.get(username.strip().lower(), {}).get("must_change_password", False))

    # ------------------------------------------------------------------
    # TOTP two-factor authentication
    # ------------------------------------------------------------------

    def totp_enabled(self, username: str) -> bool:
        """Check if 2FA is enabled for a user."""
        user = self.users.get(username.strip().lower(), {})
        return bool(user.get("totp_enabled"))

    def totp_generate_secret(self, username: str) -> Optional[str]:
        """Generate a new TOTP secret for a user. Returns the secret (not yet enabled)."""
        username = username.strip().lower()
        if username not in self.users:
            return None
        secret = pyotp.random_base32()
        with self._config_lock:
            self._config["users"][username]["totp_secret_pending"] = secret
            self._save()
        return secret

    def totp_get_provisioning_uri(self, username: str, secret: str) -> str:
        """Get the otpauth:// URI for QR code generation."""
        totp = pyotp.TOTP(secret)
        return totp.provisioning_uri(name=username, issuer_name="Odin")

    def totp_confirm_enable(self, username: str, code: str) -> bool:
        """Verify a TOTP code against the pending secret, then enable 2FA."""
        username = username.strip().lower()
        user = self.users.get(username, {})
        secret = user.get("totp_secret_pending")
        if not secret:
            return False
        totp = pyotp.TOTP(secret)
        if not totp.verify(code, valid_window=1):
            return False
        # Enable 2FA
        with self._config_lock:
            self._config["users"][username]["totp_secret"] = secret
            self._config["users"][username]["totp_enabled"] = True
            self._config["users"][username].pop("totp_secret_pending", None)
            # Generate backup codes
            backup = [secrets.token_hex(4) for _ in range(8)]
            self._config["users"][username]["totp_backup_codes"] = backup
            self._save()
        logger.info(f"2FA enabled for '{username}'")
        return True

    def totp_verify(self, username: str, code: str) -> bool:
        """Verify a TOTP code for login."""
        username = username.strip().lower()
        user = self.users.get(username, {})
        if not user.get("totp_enabled"):
            return True  # 2FA not enabled, always pass
        secret = user.get("totp_secret")
        if not secret:
            # 2FA is enabled but no secret is stored (corrupt/partially-written
            # auth.json). Fail closed — returning True here bypassed the second
            # factor entirely.
            return False
        # Check backup codes first
        backup = user.get("totp_backup_codes", [])
        if code in backup:
            with self._config_lock:
                backup.remove(code)
                self._config["users"][username]["totp_backup_codes"] = backup
                self._save()
            logger.info(f"Backup code used for '{username}' ({len(backup)} remaining)")
            return True
        totp = pyotp.TOTP(secret)
        return totp.verify(code, valid_window=1)

    def totp_disable(self, username: str, password: str) -> bool:
        """Disable 2FA for a user. Requires password confirmation."""
        username = username.strip().lower()
        if not self.verify_password(username, password):
            return False
        with self._config_lock:
            self._config["users"][username].pop("totp_secret", None)
            self._config["users"][username].pop("totp_secret_pending", None)
            self._config["users"][username].pop("totp_backup_codes", None)
            self._config["users"][username]["totp_enabled"] = False
            self._save()
        logger.info(f"2FA disabled for '{username}'")
        return True

    # ------------------------------------------------------------------
    # Login / logout / session tokens
    # ------------------------------------------------------------------

    def verify_password(self, username: str, password: str) -> bool:
        username = username.strip().lower()
        if username not in self.users:
            return False
        return _verify_password(password, self.users[username]["password_hash"])

    def create_session(self, username: str, password: str) -> Optional[str]:
        """Verify credentials and return a session token, or None."""
        username = username.strip().lower()
        if not self.verify_password(username, password):
            return None
        return self.create_session_trusted(username)

    def create_session_trusted(self, username: str) -> Optional[str]:
        """Issue a session token for an already-verified user.
        Call only after verify_password (and TOTP if enabled) have passed."""
        username = username.strip().lower()
        token = secrets.token_hex(32)
        with self._config_lock:
            if username not in self.users:
                logger.warning("Refused to issue session for missing user '%s'", username)
                return None
            with self._sessions_lock:
                self._sessions[token] = {
                    "username": username,
                    "expiry": time.time() + TOKEN_TTL,
                }
        self._save_sessions()
        return token

    def validate_token(self, token: Optional[str]) -> bool:
        if not token:
            return False
        expired = False
        deleted_user = False
        with self._sessions_lock:
            session = self._sessions.get(token)
            if session is None:
                return False
            if time.time() > session["expiry"]:
                self._sessions.pop(token, None)
                expired = True
            else:
                # SECURITY: if the user record has since been removed (admin
                # deleted them while their cookie was still valid), drop the
                # session so the next request kicks them out instead of
                # silently authenticating against a non-existent account.
                if session.get("username") not in self.users:
                    self._sessions.pop(token, None)
                    deleted_user = True
        if expired or deleted_user:
            self._save_sessions()
            return False
        return True

    def get_username_for_token(self, token: Optional[str]) -> Optional[str]:
        """Return the username associated with a valid token."""
        if not token:
            return None
        expired = False
        deleted_user = False
        with self._sessions_lock:
            session = self._sessions.get(token)
            if session is None:
                return None
            if time.time() > session["expiry"]:
                self._sessions.pop(token, None)
                expired = True
            else:
                _u = session["username"]
                # SECURITY: orphan check — same rationale as validate_token.
                if _u not in self.users:
                    self._sessions.pop(token, None)
                    deleted_user = True
                else:
                    return _u
        if expired or deleted_user:
            self._save_sessions()
        return None

    def revoke_token(self, token: str):
        with self._sessions_lock:
            self._sessions.pop(token, None)
        self._save_sessions()

    def revoke_user_sessions(self, username: str, except_token: Optional[str] = None) -> int:
        """Revoke active browser sessions for a user, optionally preserving one."""
        username = username.strip().lower()
        revoked = 0
        with self._sessions_lock:
            to_drop = [
                token for token, session in self._sessions.items()
                if token != except_token and (session or {}).get("username") == username
            ]
            for token in to_drop:
                self._sessions.pop(token, None)
                revoked += 1
            if revoked:
                self._save_sessions()
        return revoked

    def status(self, token: Optional[str]) -> Dict[str, Any]:
        username = self.get_username_for_token(token)
        authenticated = username is not None
        result = {
            "configured": self.is_configured,
            "authenticated": authenticated,
            "username": username,
            "is_admin": self.is_admin(username) if username else False,
        }
        if authenticated:
            result["privileges"] = self.get_privileges(username)
            result["department"] = self.get_user_department(username)
            result["clearance"] = self.get_user_clearance(username)
            result["must_change_password"] = self.must_change_password(username)
        return result

    def get_user_department(self, username: Optional[str]) -> str:
        """Return the departmental role assigned to a user."""
        if not username:
            return "GENERAL_OPERATIONS"
        user_rec = self.users.get(username.strip().lower(), {})
        if user_rec.get("is_admin"):
            return user_rec.get("department") or "EXECUTIVE_MANAGEMENT"
        return user_rec.get("department") or "GENERAL_OPERATIONS"

    def get_user_clearance(self, username: Optional[str]) -> str:
        """Return the document clearance level assigned to a user."""
        if not username:
            return "UNCLASSIFIED"
        user_rec = self.users.get(username.strip().lower(), {})
        if user_rec.get("is_admin"):
            return user_rec.get("clearance") or "SECRET_EXECUTIVE"
        return user_rec.get("clearance") or "UNCLASSIFIED"

    def set_user_department(
        self,
        username: str,
        department: str,
        clearance: Optional[str] = None,
    ) -> bool:
        """Update a user's departmental assignment and clearance."""
        username = username.strip().lower()
        dept = department.upper()
        if dept not in DEPARTMENT_ROLES:
            return False

        with self._config_lock:
            if username not in self.users:
                return False
            self._config["users"][username]["department"] = dept
            if clearance:
                clr = clearance.upper()
                if clr in CLEARANCE_LEVELS:
                    self._config["users"][username]["clearance"] = clr
            self._save()
        return True

    def check_department_tool_access(self, username: Optional[str], tool_name: str) -> bool:
        """Verify if a user's department is permitted to execute an industrial tool."""
        if not username:
            return False
        if self.is_admin(username):
            return True
        dept = self.get_user_department(username)
        dept_cfg = DEPARTMENT_PERMISSIONS.get(dept, {})
        allowed_tools = dept_cfg.get("allowed_tools", set())
        allowed = tool_name in allowed_tools
        try:
            from core.audit_merkle import get_audit_log
            get_audit_log().record_event(
                user=username,
                department=dept,
                action="TOOL_RBAC_CHECK",
                details={"tool": tool_name, "granted": allowed},
            )
        except Exception as ex:
            logger.debug("Failed to record tool access audit: %s", ex)
        return allowed

    def check_document_clearance(self, username: Optional[str], doc_classification: str) -> bool:
        """Verify if a user's clearance level permits accessing a document classification."""
        if not username:
            return doc_classification.upper() == "UNCLASSIFIED"
        if self.is_admin(username):
            return True
        user_clr = self.get_user_clearance(username)
        user_rank = CLEARANCE_LEVELS.get(user_clr, 1)
        required_rank = CLEARANCE_LEVELS.get(doc_classification.upper(), 4)
        passed = user_rank >= required_rank
        try:
            from core.audit_merkle import get_audit_log
            get_audit_log().record_event(
                user=username,
                department=self.get_user_department(username),
                action="DOCUMENT_CLEARANCE_CHECK",
                details={
                    "classification": doc_classification.upper(),
                    "user_clearance": user_clr,
                    "granted": passed,
                },
            )
        except Exception as ex:
            logger.debug("Failed to record doc clearance audit: %s", ex)
        return passed

    @staticmethod
    def all_known_vaults() -> List[str]:
        """Return sorted list of all defined departmental vaults."""
        vaults = set()
        for cfg in DEPARTMENT_PERMISSIONS.values():
            vaults.update(cfg.get("allowed_vaults", []))
        return sorted(vaults)

    def get_user_allowed_vaults(self, username: Optional[str]) -> Optional[set[str]]:
        """Return allowed document vaults for a user, or None for unrestricted admins."""
        if not username:
            return {"general_sops"}
        if self.is_admin(username):
            return None
        dept = self.get_user_department(username)
        return set(DEPARTMENT_PERMISSIONS.get(dept, {}).get("allowed_vaults", []))

    def check_chunk_access(self, username: Optional[str], metadata: Optional[Dict[str, Any]]) -> bool:
        """Fast, side-effect-free check whether ``username`` can read a RAG chunk."""
        if not metadata or not isinstance(metadata, dict):
            return True
        if username and self.is_admin(username):
            return True

        doc_clr = str(metadata.get("clearance") or metadata.get("classification") or "UNCLASSIFIED").strip().upper()
        if doc_clr and doc_clr != "UNCLASSIFIED":
            user_clr = self.get_user_clearance(username)
            user_rank = CLEARANCE_LEVELS.get(user_clr, 1)
            required_rank = CLEARANCE_LEVELS.get(doc_clr, 4)
            if user_rank < required_rank:
                return False

        vault = str(metadata.get("vault") or "").strip().lower()
        if vault and vault not in ("general", "public", "unrestricted"):
            allowed_vaults = self.get_user_allowed_vaults(username)
            if allowed_vaults is not None and vault not in allowed_vaults:
                return False

        return True

    # ------------------------------------------------------------------
    # Employee Invite Onboarding
    # ------------------------------------------------------------------

    @staticmethod
    def _hash_invite_token(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def create_invite(
        self,
        created_by: str,
        department: Optional[str] = None,
        clearance: Optional[str] = None,
        expires_hours: int = 72,
        max_uses: int = 1,
        note: str = "",
    ) -> Dict[str, Any]:
        """Create a hashed employee onboarding invite link token."""
        dept = (department or "GENERAL_OPERATIONS").strip().upper()
        if dept not in DEPARTMENT_ROLES:
            dept = "GENERAL_OPERATIONS"
        clr = (clearance or "UNCLASSIFIED").strip().upper()
        if clr not in CLEARANCE_LEVELS:
            clr = "UNCLASSIFIED"
        expires_hours = max(1, min(int(expires_hours or 72), 24 * 30))
        max_uses = max(1, min(int(max_uses or 1), 100))

        raw_token = f"odyinv_{secrets.token_urlsafe(24)}"
        token_hash = self._hash_invite_token(raw_token)
        invite_id = secrets.token_hex(8)
        now = time.time()
        record = {
            "id": invite_id,
            "created_by": (created_by or "admin").strip().lower(),
            "created_at": now,
            "expires_at": now + expires_hours * 3600,
            "max_uses": max_uses,
            "uses": 0,
            "revoked": False,
            "department": dept,
            "clearance": clr,
            "note": (note or "").strip()[:120],
        }
        with self._config_lock:
            invites = self._config.setdefault("invites", {})
            invites[token_hash] = record
            self._save()
        return {
            "id": invite_id,
            "token": raw_token,
            "department": dept,
            "clearance": clr,
            "expires_at": record["expires_at"],
            "max_uses": max_uses,
            "note": record["note"],
        }

    def list_invites(self) -> List[Dict[str, Any]]:
        """List non-secret metadata for active and recent employee invites."""
        now = time.time()
        invites = self._config.get("invites", {})
        if not isinstance(invites, dict):
            return []
        rows = []
        for rec in invites.values():
            if not isinstance(rec, dict):
                continue
            expired = now > float(rec.get("expires_at", 0))
            exhausted = int(rec.get("uses", 0)) >= int(rec.get("max_uses", 1))
            revoked = bool(rec.get("revoked", False))
            rows.append({
                "id": rec.get("id", ""),
                "created_by": rec.get("created_by", ""),
                "created_at": rec.get("created_at", 0),
                "expires_at": rec.get("expires_at", 0),
                "max_uses": rec.get("max_uses", 1),
                "uses": rec.get("uses", 0),
                "revoked": revoked,
                "expired": expired,
                "exhausted": exhausted,
                "active": not (revoked or expired or exhausted),
                "department": rec.get("department", "GENERAL_OPERATIONS"),
                "clearance": rec.get("clearance", "UNCLASSIFIED"),
                "note": rec.get("note", ""),
            })
        rows.sort(key=lambda r: r.get("created_at", 0), reverse=True)
        return rows

    def revoke_invite(self, invite_id: str) -> bool:
        """Revoke an employee invite by ID."""
        with self._config_lock:
            invites = self._config.get("invites", {})
            if not isinstance(invites, dict):
                return False
            for rec in invites.values():
                if isinstance(rec, dict) and rec.get("id") == invite_id:
                    rec["revoked"] = True
                    self._save()
                    return True
        return False

    def validate_invite(self, token: str) -> Optional[Dict[str, Any]]:
        """Return invite metadata if the token is valid and active, else None."""
        if not token or not isinstance(token, str):
            return None
        token_hash = self._hash_invite_token(token.strip())
        invites = self._config.get("invites", {})
        if not isinstance(invites, dict):
            return None
        rec = invites.get(token_hash)
        if not isinstance(rec, dict):
            return None
        if rec.get("revoked"):
            return None
        if time.time() > float(rec.get("expires_at", 0)):
            return None
        if int(rec.get("uses", 0)) >= int(rec.get("max_uses", 1)):
            return None
        return {
            "id": rec.get("id", ""),
            "department": rec.get("department", "GENERAL_OPERATIONS"),
            "clearance": rec.get("clearance", "UNCLASSIFIED"),
            "expires_at": rec.get("expires_at", 0),
            "note": rec.get("note", ""),
        }

    def consume_invite(self, token: str, username: str, password: str) -> tuple[bool, str]:
        """Atomically redeem an invite token to create a non-admin employee account."""
        username_norm = (username or "").strip().lower()
        if not username_norm:
            return False, "Username is required"
        if username_norm in RESERVED_USERNAMES:
            return False, "Username is reserved"
        if not token or not isinstance(token, str):
            return False, "Invalid or expired invite"

        token_hash = self._hash_invite_token(token.strip())
        with self._config_lock:
            invites = self._config.get("invites", {})
            rec = invites.get(token_hash) if isinstance(invites, dict) else None
            if not isinstance(rec, dict) or rec.get("revoked"):
                return False, "Invalid or expired invite"
            if time.time() > float(rec.get("expires_at", 0)):
                return False, "Invite has expired"
            if int(rec.get("uses", 0)) >= int(rec.get("max_uses", 1)):
                return False, "Invite has already been used"
            if username_norm in self.users:
                return False, "Username already taken"

            dept = str(rec.get("department") or "GENERAL_OPERATIONS").upper()
            if dept not in DEPARTMENT_ROLES:
                dept = "GENERAL_OPERATIONS"
            clr = str(rec.get("clearance") or "UNCLASSIFIED").upper()
            if clr not in CLEARANCE_LEVELS:
                clr = "UNCLASSIFIED"

            self._config.setdefault("users", {})[username_norm] = {
                "password_hash": _hash_password(password),
                "created": time.time(),
                "is_admin": False,
                "department": dept,
                "clearance": clr,
                "must_change_password": False,
                "privileges": dict(DEFAULT_PRIVILEGES),
            }
            rec["uses"] = int(rec.get("uses", 0)) + 1
            self._save()
        logger.info("Employee '%s' onboarded via invite (dept=%s, clr=%s)", username_norm, dept, clr)
        return True, dept
