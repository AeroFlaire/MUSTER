"""People, roles, and enrolled keys.

EDIPI handling (SR-4): the Vault never receives a raw DoD ID. The Gatekeeper
parses the CAC barcode, calls `hash_edipi`, throws the raw string away, and
passes only the hash here.

Why a KEYED hash (HMAC) and not plain SHA-256: there are only ~10 billion
possible 10-digit EDIPIs. Plain SHA-256 of each could be precomputed in an
afternoon, turning every stored hash back into an ID. With HMAC, an attacker
also needs the secret key, which lives outside the database.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import os
import re
import sqlite3

from . import audit, clock, signatures
from .db import one, transaction
from .errors import NotFound, PermissionDenied, VaultError

_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_EDIPI_RE = re.compile(r"^\d{10}$")

ROLES = {"admin", "oic", "grader", "compiler_station", "gate_station",
         "instructor", "arms_nco"}


# ---------------------------------------------------------------------------
# EDIPI hashing (run by the Gatekeeper; lives here so both sides agree)
# ---------------------------------------------------------------------------

def load_edipi_key() -> bytes:
    key = os.environ.get("MUSTER_EDIPI_KEY")
    if not key or len(key) < 32:
        raise VaultError("set MUSTER_EDIPI_KEY to a secret of at least 32 characters")
    return key.encode("utf-8")


def hash_edipi(edipi: str, key: bytes) -> str:
    edipi = edipi.strip()
    if not _EDIPI_RE.match(edipi):
        raise ValueError("EDIPI must be exactly 10 digits")
    return hmac.new(key, edipi.encode("ascii"), hashlib.sha256).hexdigest()


def _name_part(s: str) -> str:
    return " ".join((s or "").upper().replace(",", " ").split())


def hash_match(first_name: str, last_name: str, last4: str, key: bytes) -> str:
    """Keyed hash of a cadet's name and the last four digits of the DoD ID. A grader with no
    working CAC types those three things; this is how the cadet is found again. The last four
    digits are never stored."""
    last4 = (last4 or "").strip()
    if not re.fullmatch(r"\d{4}", last4):
        raise ValueError("the last four of the DoD ID must be exactly 4 digits")
    first, last = _name_part(first_name), _name_part(last_name)
    if not first or not last:
        raise ValueError("first and last name are required")
    msg = f"NAME4|{last}|{first}|{last4}".encode("utf-8")
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def hash_manual(first_name: str, last_name: str, last4: str, key: bytes) -> str:
    """The stand-in identity for a cadet who was added without a card. Same keyed hash, a
    different label, so it can never equal a real card's hash."""
    hash_match(first_name, last_name, last4, key)          # validates
    msg = f"MANUAL|{_name_part(last_name)}|{_name_part(first_name)}|{last4.strip()}".encode("utf-8")
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def _check_hash(h: str) -> str:
    if not _HASH_RE.match(h or ""):
        raise ValueError("expected a 64-character lowercase hex EDIPI hash, not a raw ID")
    return h


# ---------------------------------------------------------------------------
# Roles
# ---------------------------------------------------------------------------

def require_role(conn: sqlite3.Connection, actor_id: int, allowed: set[str]) -> sqlite3.Row:
    """Defense in depth: the Gatekeeper checks roles too, but the Vault re-checks."""
    user = one(conn, "SELECT * FROM app_user WHERE id = ?", (actor_id,))
    if user is None or not user["active"]:
        raise PermissionDenied(f"user {actor_id} does not exist or is inactive")
    if user["role"] not in allowed:
        raise PermissionDenied(
            f"role {user['role']!r} may not do this (needs one of {sorted(allowed)})"
        )
    return user


# ---------------------------------------------------------------------------
# Users, companies, cadets
# ---------------------------------------------------------------------------

def bootstrap_admin(conn: sqlite3.Connection, display_name: str,
                    edipi_hash: str | None = None) -> int:
    """Create the very first admin. Refuses if an admin already exists."""
    with transaction(conn):
        if one(conn, "SELECT 1 FROM app_user WHERE role = 'admin'"):
            raise PermissionDenied("an admin already exists; use add_user")
        cur = conn.execute(
            "INSERT INTO app_user(edipi_hash, display_name, role, created_at) "
            "VALUES (?, ?, 'admin', ?)",
            (_check_hash(edipi_hash) if edipi_hash else None, display_name, clock.now_iso()),
        )
        audit.append(conn, function="CORE", action="ADMIN_BOOTSTRAPPED", actor_id=None,
                     entity_type="app_user", entity_id=cur.lastrowid,
                     data={"display_name": display_name})
        return cur.lastrowid


def add_user(conn: sqlite3.Connection, actor_id: int, display_name: str, role: str,
             edipi_hash: str | None = None) -> int:
    if role not in ROLES:
        raise ValueError(f"unknown role {role!r}")
    with transaction(conn):
        require_role(conn, actor_id, {"admin"})
        cur = conn.execute(
            "INSERT INTO app_user(edipi_hash, display_name, role, created_at) "
            "VALUES (?, ?, ?, ?)",
            (_check_hash(edipi_hash) if edipi_hash else None, display_name, role,
             clock.now_iso()),
        )
        audit.append(conn, function="CORE", action="USER_ADDED", actor_id=actor_id,
                     entity_type="app_user", entity_id=cur.lastrowid,
                     data={"display_name": display_name, "role": role})
        return cur.lastrowid


def set_user_active(conn: sqlite3.Connection, actor_id: int, user_id: int,
                    active: bool) -> None:
    with transaction(conn):
        require_role(conn, actor_id, {"admin"})
        conn.execute("UPDATE app_user SET active = ? WHERE id = ?", (int(active), user_id))
        audit.append(conn, function="CORE", action="USER_ACTIVE_SET", actor_id=actor_id,
                     entity_type="app_user", entity_id=user_id, data={"active": active})


def add_company(conn: sqlite3.Connection, actor_id: int, name: str) -> int:
    with transaction(conn):
        require_role(conn, actor_id, {"admin"})
        cur = conn.execute("INSERT INTO company(name) VALUES (?)", (name,))
        audit.append(conn, function="CORE", action="COMPANY_ADDED", actor_id=actor_id,
                     entity_type="company", entity_id=cur.lastrowid, data={"name": name})
        return cur.lastrowid


def add_cadet(conn: sqlite3.Connection, actor_id: int, edipi_hash: str, last_name: str,
              first_name: str, company_id: int | None = None,
              class_year: int | None = None) -> int:
    with transaction(conn):
        require_role(conn, actor_id, {"admin"})
        cur = conn.execute(
            "INSERT INTO cadet(edipi_hash, last_name, first_name, company_id, class_year, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (_check_hash(edipi_hash), last_name, first_name, company_id, class_year,
             clock.now_iso()),
        )
        audit.append(conn, function="CORE", action="CADET_ADDED", actor_id=actor_id,
                     entity_type="cadet", entity_id=cur.lastrowid,
                     data={"last_name": last_name, "first_name": first_name,
                           "company_id": company_id, "class_year": class_year})
        return cur.lastrowid


ENROLL_ROLES = {"admin", "oic", "grader"}


def enroll_cadet(conn: sqlite3.Connection, actor_id: int, edipi_hash: str, last_name: str,
                 first_name: str, match_hash: str, method: str, birth_date: str | None = None,
                 sex: str | None = None) -> int:
    """A grader or the OIC adds a cadet at the moment they are first graded (no separate sign-up
    step). `method` says how the person was identified: 'cac' (card scanned) or 'manual' (name and
    last four typed). The audit entry records both who did it and how."""
    if method not in ("cac", "manual"):
        raise ValueError("method must be 'cac' or 'manual'")
    birth_date, sex = check_birth_date(birth_date), check_sex(sex)
    with transaction(conn):
        require_role(conn, actor_id, ENROLL_ROLES)
        cur = conn.execute(
            "INSERT INTO cadet(edipi_hash, last_name, first_name, created_at, match_hash, "
            "birth_date, sex) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (_check_hash(edipi_hash), last_name, first_name, clock.now_iso(),
             _check_hash(match_hash), birth_date, sex),
        )
        audit.append(conn, function="CORE", action="CADET_ENROLLED", actor_id=actor_id,
                     entity_type="cadet", entity_id=cur.lastrowid,
                     data={"last_name": last_name, "first_name": first_name, "method": method,
                           "birth_date": birth_date, "sex": sex})
        return cur.lastrowid


# ---- birth date and sex (they fill in the AFT age group and the scoring column) -------
# A grader supplies them once: the birth date from the front of the card (or typed for No
# CAC), the sex picked on screen the first time. After that the Gatekeeper uses the stored
# values and the grader is not asked again. A grader can only fill an empty field; changing
# a stored value is the OIC's job (correct_profile), with a reason, and the old value stays
# in the audit log.

SEXES = ("male", "female")
PROFILE_FIX_ROLES = {"oic", "admin"}


def check_birth_date(value: str | None) -> str | None:
    """None, or a real date YYYY-MM-DD from 1900 up to today."""
    if value is None:
        return None
    try:
        d = _dt.date.fromisoformat(str(value).strip())
    except ValueError:
        raise ValueError("Field 'birth_date': must be a real date, YYYY-MM-DD") from None
    if d.year < 1900 or d > _dt.date.today():
        raise ValueError("Field 'birth_date': must be between 1900 and today")
    return d.isoformat()


def check_sex(value: str | None) -> str | None:
    if value is None:
        return None
    if value not in SEXES:
        raise ValueError("Field 'sex': must be 'male' or 'female'")
    return value


def age_on(birth_date: str, day: str) -> int:
    """Whole years old on `day` (both YYYY-MM-DD). Someone born on 29 February turns a year
    older on 1 March in a year with no 29 February."""
    b, t = _dt.date.fromisoformat(birth_date), _dt.date.fromisoformat(day)
    return t.year - b.year - ((t.month, t.day) < (b.month, b.day))


def cadet_profile_fields(conn: sqlite3.Connection, cadet_id: int) -> dict:
    row = one(conn, "SELECT birth_date, sex FROM cadet WHERE id = ?", (cadet_id,))
    if row is None:
        raise NotFound(f"cadet {cadet_id} not found")
    return {"birth_date": row["birth_date"], "sex": row["sex"]}


def fill_profile(conn: sqlite3.Connection, actor_id: int, cadet_id: int,
                 birth_date: str | None = None, sex: str | None = None) -> dict:
    """Grader or OIC: fill in a birth date or sex that is not on file yet. A value that is
    already on file is never changed here (a different one is reported back as a conflict,
    so the screen can say so). Returns {"set": [...], "conflicts": [...]}."""
    birth_date, sex = check_birth_date(birth_date), check_sex(sex)
    with transaction(conn):
        require_role(conn, actor_id, ENROLL_ROLES)
        row = one(conn, "SELECT birth_date, sex FROM cadet WHERE id = ?", (cadet_id,))
        if row is None:
            raise NotFound(f"cadet {cadet_id} not found")
        new, conflicts = {}, []
        for field, value in (("birth_date", birth_date), ("sex", sex)):
            if value is None:
                continue
            if row[field] is None:
                new[field] = value
            elif row[field] != value:
                conflicts.append(field)
        if new:
            conn.execute(f"UPDATE cadet SET {', '.join(f'{k} = ?' for k in new)} WHERE id = ?",
                         (*new.values(), cadet_id))
            audit.append(conn, function="CORE", action="CADET_PROFILE_SET", actor_id=actor_id,
                         entity_type="cadet", entity_id=cadet_id, data=new)
        return {"set": sorted(new), "conflicts": conflicts}


def correct_profile(conn: sqlite3.Connection, actor_id: int, cadet_id: int, reason: str,
                    birth_date: str | None = None, sex: str | None = None) -> dict:
    """OIC or admin: change a stored birth date or sex (a misread card, a wrong tap). The audit
    entry keeps the old and new values and the reason. Scores already saved keep the points
    they were given; correct them with fitness.supersede if they need re-scoring."""
    if not (reason or "").strip():
        raise ValueError("Field 'reason': required")
    birth_date, sex = check_birth_date(birth_date), check_sex(sex)
    if birth_date is None and sex is None:
        raise ValueError("send birth_date, sex, or both")
    with transaction(conn):
        require_role(conn, actor_id, PROFILE_FIX_ROLES)
        row = one(conn, "SELECT birth_date, sex FROM cadet WHERE id = ?", (cadet_id,))
        if row is None:
            raise NotFound(f"cadet {cadet_id} not found")
        new = {k: v for k, v in (("birth_date", birth_date), ("sex", sex)) if v is not None}
        conn.execute(f"UPDATE cadet SET {', '.join(f'{k} = ?' for k in new)} WHERE id = ?",
                     (*new.values(), cadet_id))
        audit.append(conn, function="CORE", action="CADET_PROFILE_CORRECTED", actor_id=actor_id,
                     entity_type="cadet", entity_id=cadet_id,
                     data={"reason": reason.strip(), "old": {k: row[k] for k in new}, "new": new})
        return {"cadet_id": cadet_id, **{k: row[k] for k in ("birth_date", "sex")}, **new}


def cadet_by_match_hash(conn: sqlite3.Connection, match_hash: str):
    return one(conn, "SELECT * FROM cadet WHERE match_hash = ? AND active = 1",
               (_check_hash(match_hash),))


def set_match_hash(conn: sqlite3.Connection, actor_id: int, cadet_id: int,
                   match_hash: str) -> None:
    """Fill in the name+last-four hash for a cadet registered before it existed (only when empty)."""
    with transaction(conn):
        require_role(conn, actor_id, ENROLL_ROLES)
        cur = conn.execute("UPDATE cadet SET match_hash = ? WHERE id = ? AND match_hash IS NULL",
                           (_check_hash(match_hash), cadet_id))
        if cur.rowcount:
            audit.append(conn, function="CORE", action="CADET_MATCH_SET", actor_id=actor_id,
                         entity_type="cadet", entity_id=cadet_id, data={})


def cadet_by_hash(conn: sqlite3.Connection, edipi_hash: str) -> sqlite3.Row:
    row = one(conn, "SELECT * FROM cadet WHERE edipi_hash = ? AND active = 1",
              (_check_hash(edipi_hash),))
    if row is None:
        raise NotFound("no active cadet enrolled with that CAC")
    return row


def get_cadet(conn: sqlite3.Connection, cadet_id: int) -> sqlite3.Row:
    row = one(conn, "SELECT * FROM cadet WHERE id = ?", (cadet_id,))
    if row is None:
        raise NotFound(f"cadet {cadet_id} not found")
    return row


# ---------------------------------------------------------------------------
# Key enrollment (the CAC's PIV Authentication public key)
# ---------------------------------------------------------------------------

def enroll_key(conn: sqlite3.Connection, actor_id: int, edipi_hash: str, pem: str,
               algorithm: str | None = None) -> int:
    """Record a person's CAC public key. Re-issued CAC -> revoke_key, then enroll again."""
    pub_pem = signatures.public_key_pem(pem)
    fp = signatures.fingerprint(pub_pem)
    alg = algorithm or signatures.default_algorithm(pub_pem)
    if alg not in signatures.ALGORITHMS:
        raise ValueError(f"unsupported algorithm {alg!r}")
    with transaction(conn):
        require_role(conn, actor_id, {"admin"})
        cur = conn.execute(
            "INSERT INTO enrolled_key(edipi_hash, public_key_pem, key_fingerprint, "
            "algorithm, enrolled_by, enrolled_at) VALUES (?, ?, ?, ?, ?, ?)",
            (_check_hash(edipi_hash), pub_pem, fp, alg, actor_id, clock.now_iso()),
        )
        audit.append(conn, function="CORE", action="KEY_ENROLLED", actor_id=actor_id,
                     entity_type="enrolled_key", entity_id=cur.lastrowid,
                     data={"edipi_hash": edipi_hash, "key_fingerprint": fp,
                           "algorithm": alg})
        return cur.lastrowid


def revoke_key(conn: sqlite3.Connection, actor_id: int, key_id: int, reason: str) -> None:
    with transaction(conn):
        require_role(conn, actor_id, {"admin"})
        row = one(conn, "SELECT * FROM enrolled_key WHERE id = ?", (key_id,))
        if row is None:
            raise NotFound(f"key {key_id} not found")
        if row["revoked_at"]:
            return
        conn.execute("UPDATE enrolled_key SET revoked_at = ? WHERE id = ?",
                     (clock.now_iso(), key_id))
        audit.append(conn, function="CORE", action="KEY_REVOKED", actor_id=actor_id,
                     entity_type="enrolled_key", entity_id=key_id,
                     data={"reason": reason, "key_fingerprint": row["key_fingerprint"]})


def active_key(conn: sqlite3.Connection, edipi_hash: str) -> sqlite3.Row:
    row = one(conn, "SELECT * FROM enrolled_key WHERE edipi_hash = ? AND revoked_at IS NULL",
              (edipi_hash,))
    if row is None:
        raise NotFound("no enrolled signing key for this person")
    return row
