#!/usr/bin/env python3
"""Authentication primitives and CLI for petivity-local.

Security model
--------------
* Credentials: single admin account.  Only a salted, memory-hard **scrypt** hash
  is stored (``/data/auth.json``, mode 0600); the plaintext password is never
  written to disk, logs or state.
* Sessions: random 256-bit tokens.  The server stores only sha256(token); the
  raw token lives in an HttpOnly, SameSite=Lax cookie (Secure when HTTPS).
  Sessions expire after an absolute TTL and an idle TTL; changing the password
  invalidates all existing sessions.
* CSRF: cookie-authenticated POSTs must send the session's CSRF token in the
  ``X-CSRF-Token`` header (double-submit cookie ``petivity_csrf``).
* HTTP Basic auth is accepted for read-only GET/HEAD requests (Home Assistant
  camera, curl) using the same admin credentials; successful Basic auth is
  cached in memory for a short time so image/snapshot polls stay cheap.
* Failed logins are rate limited per client IP.

CLI (inside the container)::

    python petivity_auth.py set-password [--username admin]
    python petivity_auth.py status

``set-password`` prompts for the password without echo (or reads it from
stdin with --password-stdin).  A running server picks up a new/changed
auth.json without a restart.
"""
from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import hmac
import json
import os
import secrets
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

SCRYPT_N = 2 ** 15
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
SCRYPT_MAXMEM = 128 * 1024 * 1024
MIN_PASSWORD_LENGTH = 12
DEFAULT_USERNAME = "admin"
DEFAULT_AUTH_FILE = Path(os.environ.get("DATA_DIR", "/data")) / "auth.json"


# ------------------------------------------------------------------ hashing
def _b64e(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"), validate=True)


def _scrypt_params(params: dict[str, Any] | None) -> tuple[int, int, int, int]:
    p = params if isinstance(params, dict) else {}
    n = int(p.get("n", SCRYPT_N))
    r = int(p.get("r", SCRYPT_R))
    pp = int(p.get("p", SCRYPT_P))
    dklen = int(p.get("dklen", SCRYPT_DKLEN))
    if not (1024 <= n <= 2 ** 20 and (n & (n - 1)) == 0):
        raise ValueError("invalid scrypt N")
    if not (1 <= r <= 32):
        raise ValueError("invalid scrypt r")
    if not (1 <= pp <= 16):
        raise ValueError("invalid scrypt p")
    if not (16 <= dklen <= 128):
        raise ValueError("invalid scrypt dklen")
    return n, r, pp, dklen


def _derive(password: str, salt: bytes, n: int, r: int, p: int, dklen: int) -> bytes:
    return hashlib.scrypt(
        str(password).encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        dklen=dklen,
        maxmem=SCRYPT_MAXMEM,
    )


def hash_password(
    username: str,
    password: str,
    *,
    n: int = SCRYPT_N,
    r: int = SCRYPT_R,
    p: int = SCRYPT_P,
    dklen: int = SCRYPT_DKLEN,
) -> dict[str, Any]:
    """Return an auth record containing a fresh salt and scrypt hash."""
    if not str(username or "").strip():
        raise ValueError("username must not be empty")
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"password must be at least {MIN_PASSWORD_LENGTH} characters")
    salt = secrets.token_bytes(16)
    digest = _derive(password, salt, int(n), int(r), int(p), int(dklen))
    return {
        "version": 1,
        "username": str(username).strip(),
        "algorithm": "scrypt",
        "params": {"n": int(n), "r": int(r), "p": int(p), "dklen": int(dklen)},
        "salt": _b64e(salt),
        "hash": _b64e(digest),
        "updated_at": round(time.time(), 3),
    }


def verify_password(record: Any, username: str, password: str) -> bool:
    """Constant-time check of username + password against a stored record."""
    try:
        if not isinstance(record, dict) or record.get("algorithm") != "scrypt":
            return False
        n, r, p, dklen = _scrypt_params(record.get("params"))
        salt = _b64d(str(record.get("salt", "")))
        expected = _b64d(str(record.get("hash", "")))
        if len(salt) < 8 or len(expected) != dklen:
            return False
        actual = _derive(str(password), salt, n, r, p, dklen)
        pass_ok = hmac.compare_digest(actual, expected)
        user_ok = hmac.compare_digest(
            str(record.get("username", "")).encode("utf-8"), str(username).encode("utf-8")
        )
        return bool(pass_ok and user_ok)
    except Exception:  # noqa: BLE001
        return False


def _record_fingerprint(record: dict[str, Any]) -> str:
    raw = json.dumps(
        {
            "u": record.get("username"),
            "h": record.get("hash"),
            "s": record.get("salt"),
            "p": record.get("params"),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def load_auth_file(path: Path | str) -> dict[str, Any] | None:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(data, dict):
        return None
    if data.get("algorithm") != "scrypt" or not data.get("username") or not data.get("hash") or not data.get("salt"):
        return None
    return data


def save_auth_file(path: Path | str, record: dict[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + f".{secrets.token_hex(4)}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(record, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _token_hash(token: str) -> str:
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


# ------------------------------------------------------------------ manager
class AuthManager:
    """In-memory sessions + rate limiting on top of a hashed auth file."""

    def __init__(
        self,
        auth_file: Path | str = DEFAULT_AUTH_FILE,
        *,
        session_ttl: float = 7 * 86400.0,
        idle_ttl: float = 24 * 3600.0,
        max_failures: int = 10,
        failure_window: float = 900.0,
        basic_cache_ttl: float = 300.0,
    ) -> None:
        self.auth_file = Path(auth_file)
        self.session_ttl = float(session_ttl)
        self.idle_ttl = float(idle_ttl)
        self.max_failures = max(1, int(max_failures))
        self.failure_window = float(failure_window)
        self.basic_cache_ttl = float(basic_cache_ttl)
        self._lock = threading.RLock()
        self._sessions: dict[str, dict[str, Any]] = {}
        self._failures: dict[str, deque[float]] = {}
        self._basic_cache: dict[str, float] = {}
        self._record: dict[str, Any] | None = None
        self._record_mtime_ns: int | None = None
        self._record_loaded = False
        # Dummy record (same scrypt cost) so unknown-user attempts take the same
        # time as wrong-password attempts.
        dummy_salt = b"petivity-dummy-salt"
        self._dummy = {
            "version": 1,
            "username": "-",
            "algorithm": "scrypt",
            "params": {"n": SCRYPT_N, "r": SCRYPT_R, "p": SCRYPT_P, "dklen": SCRYPT_DKLEN},
            "salt": _b64e(dummy_salt),
            "hash": _b64e(_derive("dummy-password", dummy_salt, SCRYPT_N, SCRYPT_R, SCRYPT_P, SCRYPT_DKLEN)),
        }

    # -- auth file
    def _load_record_locked(self) -> dict[str, Any] | None:
        try:
            st = self.auth_file.stat()
        except OSError:
            self._record = None
            self._record_mtime_ns = None
            self._record_loaded = True
            return None
        if (not self._record_loaded) or st.st_mtime_ns != self._record_mtime_ns:
            record = load_auth_file(self.auth_file)
            self._record = record
            self._record_mtime_ns = st.st_mtime_ns
            self._record_loaded = True
        return self._record

    def configured(self) -> bool:
        with self._lock:
            return self._load_record_locked() is not None

    def current_username(self) -> str | None:
        with self._lock:
            record = self._load_record_locked()
            return str(record["username"]) if record else None

    def _dummy_verify(self, password: str) -> None:
        try:
            verify_password(self._dummy, "-", password)
        except Exception:  # noqa: BLE001
            pass

    # -- pruning / rate limiting
    def _prune_sessions_locked(self, now: float) -> None:
        expired = [
            k
            for k, s in self._sessions.items()
            if now - float(s["created"]) > self.session_ttl or now - float(s["last_seen"]) > self.idle_ttl
        ]
        for k in expired:
            self._sessions.pop(k, None)
        if len(self._sessions) > 128:
            # Keep the most recently used sessions only.
            ordered = sorted(self._sessions.items(), key=lambda kv: float(kv[1]["last_seen"]))
            for k, _ in ordered[: len(self._sessions) - 128]:
                self._sessions.pop(k, None)

    def _prune_failures_locked(self, now: float) -> None:
        cutoff = now - self.failure_window
        for key in list(self._failures.keys()):
            dq = self._failures[key]
            while dq and dq[0] < cutoff:
                dq.popleft()
            if not dq:
                del self._failures[key]

    def _rate_limited_locked(self, ip: str, now: float) -> float:
        dq = self._failures.get(ip)
        if not dq:
            return 0.0
        cutoff = now - self.failure_window
        while dq and dq[0] < cutoff:
            dq.popleft()
        if not dq:
            del self._failures[ip]
            return 0.0
        if len(dq) >= self.max_failures:
            return max(1.0, (dq[0] + self.failure_window) - now)
        return 0.0

    def _record_failure_locked(self, ip: str, now: float) -> None:
        dq = self._failures.setdefault(ip, deque())
        dq.append(now)
        while len(dq) > self.max_failures * 2:
            dq.popleft()

    # -- login / sessions
    def login(self, username: str, password: str, client_ip: str = "", now: float | None = None) -> dict[str, Any]:
        now_f = time.time() if now is None else float(now)
        ip = client_ip or "unknown"
        username_s = str(username or "").strip()
        password_s = str(password or "")
        with self._lock:
            self._prune_failures_locked(now_f)
            retry = self._rate_limited_locked(ip, now_f)
            if retry > 0:
                return {"ok": False, "error": "rate_limited", "retry_after": int(retry + 0.999)}
            record = self._load_record_locked()
            self._prune_sessions_locked(now_f)
        if record is None:
            self._dummy_verify(password_s)
            ok = False
        else:
            ok = verify_password(record, username_s, password_s)
        with self._lock:
            if not ok:
                self._record_failure_locked(ip, now_f)
                return {"ok": False, "error": "invalid"}
            self._failures.pop(ip, None)
            record = self._load_record_locked()
            if record is None:  # removed while hashing
                return {"ok": False, "error": "invalid"}
            token = secrets.token_urlsafe(32)
            csrf = secrets.token_urlsafe(24)
            self._sessions[_token_hash(token)] = {
                "username": record["username"],
                "created": now_f,
                "last_seen": now_f,
                "pw_fp": _record_fingerprint(record),
                "csrf": csrf,
            }
            return {
                "ok": True,
                "token": token,
                "csrf": csrf,
                "username": record["username"],
                "max_age": int(self.session_ttl),
            }

    def authenticate(self, token: str | None, now: float | None = None) -> dict[str, Any] | None:
        if not token:
            return None
        now_f = time.time() if now is None else float(now)
        th = _token_hash(token)
        with self._lock:
            self._prune_sessions_locked(now_f)
            sess = self._sessions.get(th)
            if not sess:
                return None
            record = self._load_record_locked()
            if record is None or _record_fingerprint(record) != sess.get("pw_fp"):
                self._sessions.pop(th, None)
                return None
            if now_f - float(sess["created"]) > self.session_ttl or now_f - float(sess["last_seen"]) > self.idle_ttl:
                self._sessions.pop(th, None)
                return None
            sess["last_seen"] = now_f
            return {"username": sess["username"], "csrf": sess["csrf"], "token_hash": th, "created": sess["created"]}

    def logout(self, token: str | None) -> None:
        if not token:
            return
        with self._lock:
            self._sessions.pop(_token_hash(token), None)

    def verify_basic(self, username: str, password: str, client_ip: str = "", now: float | None = None) -> bool:
        now_f = time.time() if now is None else float(now)
        ip = client_ip or "unknown"
        username_s = str(username or "")
        password_s = str(password or "")
        with self._lock:
            self._prune_failures_locked(now_f)
            if self._rate_limited_locked(ip, now_f) > 0:
                return False
            record = self._load_record_locked()
            fp = _record_fingerprint(record) if record else ""
            cache_key = hashlib.sha256(
                (fp + "\x00" + username_s + "\x00" + password_s).encode("utf-8")
            ).hexdigest()
            exp = self._basic_cache.get(cache_key)
            if exp is not None and exp > now_f:
                return True
        if record is None:
            self._dummy_verify(password_s)
            ok = False
        else:
            ok = verify_password(record, username_s, password_s)
        with self._lock:
            if ok:
                if len(self._basic_cache) > 64:
                    for k in [k for k, v in self._basic_cache.items() if v <= now_f]:
                        self._basic_cache.pop(k, None)
                    if len(self._basic_cache) > 64:
                        self._basic_cache.clear()
                self._basic_cache[cache_key] = now_f + self.basic_cache_ttl
                self._failures.pop(ip, None)
                return True
            self._record_failure_locked(ip, now_f)
            return False


# ------------------------------------------------------------------ CLI
def _read_new_password(password_stdin: bool) -> str:
    if password_stdin:
        line = sys.stdin.readline()
        if not line:
            raise ValueError("no password on stdin")
        return line.rstrip("\r\n")
    if sys.stdin.isatty():
        for _ in range(3):
            p1 = getpass.getpass("New password: ")
            p2 = getpass.getpass("Confirm password: ")
            if p1 != p2:
                print("Passwords do not match; try again.", file=sys.stderr)
                continue
            return p1
        raise ValueError("passwords did not match")
    lines = sys.stdin.read().splitlines()
    if len(lines) >= 2:
        if lines[0] != lines[1]:
            raise ValueError("passwords do not match")
        return lines[0]
    if len(lines) == 1:
        return lines[0]
    raise ValueError("no password on stdin")


def cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="petivity-local account management")
    parser.add_argument("--auth-file", default=str(DEFAULT_AUTH_FILE), help="path to auth.json")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("set-password", help="create or update the admin login (scrypt hash only)")
    sp.add_argument("--username", default="", help=f"username (default: existing user or {DEFAULT_USERNAME})")
    sp.add_argument("--password-stdin", action="store_true", help="read the password from stdin (scripts)")
    sub.add_parser("status", help="show whether an account is configured")
    args = parser.parse_args(argv)
    auth_path = Path(args.auth_file)

    if args.cmd == "status":
        record = load_auth_file(auth_path)
        if not record:
            print(f"No account configured ({auth_path} missing or invalid).")
            return 1
        params = record.get("params") or {}
        updated = record.get("updated_at")
        print(f"Account configured: user={record.get('username')!r} file={auth_path} algorithm=scrypt")
        print(f"  params: n={params.get('n')} r={params.get('r')} p={params.get('p')} dklen={params.get('dklen')}")
        if updated:
            print("  updated_at: " + time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(updated))))
        return 0

    existing = load_auth_file(auth_path)
    if args.username:
        username = args.username.strip()
    elif existing and existing.get("username"):
        username = str(existing["username"])
    elif sys.stdin.isatty():
        entered = input(f"Username [{DEFAULT_USERNAME}]: ").strip()
        username = entered or DEFAULT_USERNAME
    else:
        username = DEFAULT_USERNAME
    try:
        password = _read_new_password(bool(args.password_stdin))
        if len(password) < MIN_PASSWORD_LENGTH:
            raise ValueError(f"password must be at least {MIN_PASSWORD_LENGTH} characters")
        if password.strip().lower() == username.strip().lower():
            raise ValueError("password must not equal the username")
        record = hash_password(username, password)
        save_auth_file(auth_path, record)
    except Exception as exc:  # noqa: BLE001
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"Password set for user {username!r} in {auth_path}")
    print("Stored as a salted scrypt hash (N=32768, r=8, p=1); plaintext was not saved.")
    print("The running backend picks it up automatically on the next login attempt.")
    return 0


if __name__ == "__main__":
    raise SystemExit(cli_main())
