"""Saved sign-ins for the Antigravity CLI (agy).

agy keeps one sign-in per OS user: a JSON credential in the macOS Keychain (service
"gemini", account "antigravity", or "antigravity-unified" when newer agy has created that item)
mirrored to ~/.gemini/antigravity-cli/antigravity-oauth-token.
zorua saves copies of that credential and writes one back to switch accounts. The format,
account IDs and switch steps follow agy-auth (github.com/fikrilal/agy-auth), so an account has
the same ID in both tools and agy-auth's store can be imported.

Storage, all private (directories 0700, files 0600, every write via temp file + rename):

    $ZORUA_CONFIG_DIR/agy/            (default ~/.config/zorua/agy)
      registry.json                   agy-auth's registry format plus a zorua "name" per account
      accounts/<id>.json              the saved credential, byte for byte (unknown fields kept),
                                      sealed by zorua_vault (older plaintext copies still read)
      accounts/<id>.installation_id   the agy installation id restored with that account
      backups/active-*.json           the live credential before each overwrite or delete (keep 5),
                                      sealed like the snapshots
      backups/registry-*.json         registry.json before each change (keep 5)

Interface for other modules (e.g. usage):

    list_accounts() -> list[dict]     one dict per saved account: id, name, alias, email,
                                      auth_method, project_id, region, added_at, last_used_at,
                                      current (bool: it is agy's live sign-in)
    load_snapshot(account_id) -> dict the saved credential JSON of that account (id or zorua name)

Credentials are never printed or logged; errors name files and accounts, never contents.
Standard library plus zorua_vault (which needs `cryptography` only to seal or open a credential).
"""

import base64
import datetime
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid

import zorua_vault as zv

SERVICE = "gemini"
KEYCHAIN_ACCOUNT = "antigravity"
UNIFIED_ACCOUNT = "antigravity-unified"     # newer agy on macOS keeps its sign-in here
KEEP_BACKUPS = 5
KEYCHAIN_TIMEOUT = 5
# `security -i` reads each command into a 4096-byte buffer (see zorua_providers).
SECURITY_LINE_MAX = 4000
_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_SAFE_TOKEN = re.compile(r"^[A-Za-z0-9+/=:_.-]+$")
_BACKUP_RE = re.compile(r"^(active|registry)-\d{8}T\d{6}\.\d{9}Z(-\d+)?\.json$")
ENCRYPTED_PREFIX = "agy-auth-encrypted:v1:"     # agy-auth's own snapshots (import only)
VAULT_PURPOSE = "agy-credential"

# None = decide by platform (macOS only); tests set True/False.
KEYCHAIN = None
# The Keychain account this run reads, writes and deletes (keychain_account()), and the probe's
# read of the unified item, kept for the first keychain_read() so it is not asked twice.
_slot = None
_probed = None


class AgyError(RuntimeError):
    pass


# ---------------------------------------------------------------- paths

def agy_dir():
    return os.path.join(os.path.expanduser("~"), ".gemini", "antigravity-cli")


def token_path():
    return os.path.join(agy_dir(), "antigravity-oauth-token")


def live_installation_path():
    return os.path.join(agy_dir(), "installation_id")


def settings_path():
    return os.path.join(agy_dir(), "settings.json")


def store_dir():
    cfg = (os.environ.get("ZORUA_CONFIG_DIR") or os.environ.get("CX_CONFIG_DIR")
           or os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config"), "zorua"))
    return os.path.join(cfg, "agy")


def registry_path():
    return os.path.join(store_dir(), "registry.json")


def _check_id(account_id):
    if not isinstance(account_id, str) or not _ID_RE.match(account_id):
        raise AgyError("invalid agy account id")
    return account_id


def snapshot_path(account_id):
    return os.path.join(store_dir(), "accounts", _check_id(account_id) + ".json")


def installation_path(account_id):
    return os.path.join(store_dir(), "accounts", _check_id(account_id) + ".installation_id")


# ---------------------------------------------------------------- files

def _mkdir_private(path):
    os.makedirs(path, mode=0o700, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def write_atomic(path, data, private_dir=True):
    """Write bytes/str via a same-directory temp file + fsync + rename; the file is 0600."""
    if isinstance(data, str):
        data = data.encode()
    d = os.path.dirname(path)
    if private_dir:
        _mkdir_private(d)
    else:
        os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix="." + os.path.basename(path) + ".", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_bytes(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def require_vault():
    """Fail before any change when saved credentials cannot be sealed (no `cryptography`)."""
    if not zv.available():
        raise AgyError(zv.MISSING)


def seal(raw):
    """A credential as it is stored on disk (zorua-vault value); never falls back to plaintext."""
    try:
        return zv.seal(raw, VAULT_PURPOSE)
    except zv.VaultError as e:
        raise AgyError(str(e))


def read_saved(path):
    """A saved credential (snapshot or backup) as text: sealed or older plaintext. None when missing."""
    data = _read_bytes(path)
    if data is None:
        return None
    try:
        return zv.reveal(data, VAULT_PURPOSE).decode("utf-8", "replace")
    except zv.VaultError as e:
        raise AgyError(str(e))


# ---------------------------------------------------------------- credential format

def _s(v):
    return v if isinstance(v, str) else ""


def parse(raw):
    """Validate a credential the way agy-auth's ParseTokenFile does; return the JSON object.
    Unknown fields stay in the object (and in the raw bytes zorua stores)."""
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            raise AgyError("agy credential is not UTF-8")
    if not raw or not raw.strip():
        raise AgyError("agy credential is empty")
    try:
        doc = json.loads(raw)
    except ValueError:
        raise AgyError("agy credential is not valid JSON")
    if not isinstance(doc, dict):
        raise AgyError("agy credential is not a JSON object")
    tok = doc.get("token")
    if tok is None:
        tok = {}
    if not isinstance(tok, dict):
        raise AgyError("agy credential has a malformed token")
    for k in ("access_token", "token_type", "refresh_token", "expiry"):
        if tok.get(k) is not None and not isinstance(tok.get(k), str):
            raise AgyError("agy credential has a malformed token")
    for k in ("auth_method", "id_token", "id_token_email", "project_id", "region", "user_tier",
              "tier_display_name", "writer_id", "wif_provider", "saved_wif_provider"):
        if doc.get(k) is not None and not isinstance(doc.get(k), str):
            raise AgyError("agy credential has a malformed %s" % k)
    if not (_s(tok.get("access_token")) or _s(tok.get("refresh_token"))):
        raise AgyError("agy credential has no access or refresh token")
    return doc


def _token(doc):
    t = doc.get("token")
    return t if isinstance(t, dict) else {}


def claims(doc):
    """The id_token payload (unverified), or {} when it does not decode."""
    parts = _s(doc.get("id_token")).split(".")
    if len(parts) < 2 or "=" in parts[1]:
        return {}
    p = parts[1]
    try:
        payload = json.loads(base64.b64decode(p + "=" * (-len(p) % 4), altchars=b"-_", validate=True))
    except (ValueError, TypeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    for k in ("iss", "azp", "email", "sub"):
        if payload.get(k) is not None and not isinstance(payload[k], str):
            return {}
    return payload


def email_of(doc):
    return _s(claims(doc).get("email")).strip() or _s(doc.get("id_token_email")).strip()


def subject_of(doc):
    return _s(claims(doc).get("sub"))


def fingerprint(doc):
    t = _token(doc)
    secret = _s(t.get("refresh_token")) or _s(t.get("access_token"))
    return hashlib.sha256(secret.encode()).hexdigest()[:16] if secret else ""


def is_gcp_method(m):
    return _s(m).strip().lower() == "gcp"


def account_id_for(subject, fp, auth_method, project_id):
    """agy-auth's accountIDFor: acct_ + 10 hex of sha256(sub | fingerprint [+ :gcp:<project>])."""
    key = subject or fp or str(time.time_ns())
    if is_gcp_method(auth_method) and _s(project_id).strip():
        key += ":gcp:" + project_id.strip().lower()
    return "acct_" + hashlib.sha256(key.encode()).hexdigest()[:10]


def account_id(doc):
    return account_id_for(subject_of(doc), fingerprint(doc), _s(doc.get("auth_method")), _s(doc.get("project_id")).strip())


def _parse_time(v):
    v = _s(v).strip()
    if not v:
        return None
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?\s*(Z|[+-]\d{2}:?\d{2})?", v)
    if not m:
        return None
    frac = (m.group(3) or "")[:6].ljust(6, "0")
    tz = m.group(4) or "Z"
    if tz == "Z":
        off = datetime.timezone.utc
    else:
        sign = -1 if tz[0] == "-" else 1
        hh, mm = int(tz[1:3]), int(tz[-2:])
        off = datetime.timezone(sign * datetime.timedelta(hours=hh, minutes=mm))
    try:
        return datetime.datetime.strptime("%s %s %s" % (m.group(1), m.group(2), frac), "%Y-%m-%d %H:%M:%S %f").replace(tzinfo=off)
    except ValueError:
        return None


def expiry(doc):
    return _parse_time(_token(doc).get("expiry"))


def is_expired(doc, now=None):
    e = expiry(doc)
    return e is not None and e <= (now or datetime.datetime.now(datetime.timezone.utc))


def has_refresh(doc):
    return bool(_s(_token(doc).get("refresh_token")).strip())


# ---------------------------------------------------------------- keychain

def keychain_available():
    if KEYCHAIN is not None:
        return KEYCHAIN
    return sys.platform == "darwin" and os.environ.get("ZORUA_AGY_STORAGE") != "file"


def _security(args, stdin=None):
    # Never expose stderr or argv in errors: security can echo what it failed on.
    try:
        return subprocess.run(["security"] + args, input=stdin, capture_output=True, text=True, timeout=KEYCHAIN_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None


def _not_found(r):
    return r.returncode == 44 or "could not be found" in (r.stderr or "")


def unified_override():
    """ZORUA_AGY_UNIFIED, else agy-auth's AGY_AUTH_UNIFIED: "1" = antigravity-unified, "0" = antigravity,
    "" = decide (keychain_account)."""
    for var in ("ZORUA_AGY_UNIFIED", "AGY_AUTH_UNIFIED"):
        v = os.environ.get(var, "").strip()
        if v in ("0", "1"):
            return v
    return ""


def reset_keychain_account():
    global _slot, _probed
    _slot = _probed = None


def keychain_account():
    """The Keychain account agy uses, chosen once per run so reads, writes and deletes agree
    (agy-auth selectKeyringUser). On macOS an antigravity-unified item wins unless it is definitely
    missing: one that cannot be read may still be the one agy reads. Elsewhere: antigravity."""
    global _slot, _probed
    if _slot is None:
        o = unified_override()
        if o:
            _slot = UNIFIED_ACCOUNT if o == "1" else KEYCHAIN_ACCOUNT
        elif sys.platform == "darwin" and keychain_available():
            try:
                _probed = (_keychain_get(UNIFIED_ACCOUNT), None)
            except AgyError as e:
                _probed = (None, e)
            if _probed == (None, None):
                _probed = None
                _slot = KEYCHAIN_ACCOUNT
            else:
                _slot = UNIFIED_ACCOUNT
        else:
            _slot = KEYCHAIN_ACCOUNT
    return _slot


def _keychain_get(account):
    r = _security(["find-generic-password", "-s", SERVICE, "-wa", account])
    if r is None:
        raise AgyError("macOS Keychain unavailable")
    if r.returncode:
        if _not_found(r):
            return None
        raise AgyError("macOS Keychain read failed (exit %d)" % r.returncode)
    return r.stdout.strip()


def keychain_read():
    """Return the stored credential text, None when there is no item; raise when the Keychain fails."""
    global _probed
    account = keychain_account()
    if _probed is not None and account == UNIFIED_ACCOUNT:
        (v, err), _probed = _probed, None
        if err is not None:
            raise err
    else:
        v = _keychain_get(account)
    if v is None:
        return None
    # go-keyring's encodings.
    try:
        if v.startswith("go-keyring-encoded:"):
            return bytes.fromhex(v[len("go-keyring-encoded:"):]).decode()
        if v.startswith("go-keyring-base64:"):
            return base64.b64decode(v[len("go-keyring-base64:"):], validate=True).decode()
    except (ValueError, UnicodeDecodeError):
        raise AgyError("macOS Keychain item is not decodable")
    return v


def keychain_line(raw):
    """The `security -i` command go-keyring sends: the secret never appears in any argv."""
    if isinstance(raw, str):
        raw = raw.encode()
    value = "go-keyring-base64:" + base64.b64encode(raw).decode()
    line = "add-generic-password -U -s %s -a %s -w %s\n" % (SERVICE, keychain_account(), value)
    assert _SAFE_TOKEN.match(value)
    if len(line) > SECURITY_LINE_MAX:
        raise AgyError("credential is too long for the macOS Keychain (%d bytes)" % len(raw))
    return line


def keychain_write(raw):
    r = _security(["-i"], keychain_line(raw))
    if r is None or r.returncode:
        raise AgyError("macOS Keychain write failed")


def keychain_delete():
    r = _security(["delete-generic-password", "-s", SERVICE, "-a", keychain_account()])
    if r is None:
        raise AgyError("macOS Keychain unavailable")
    if r.returncode and not _not_found(r):
        raise AgyError("macOS Keychain delete failed (exit %d)" % r.returncode)


# ---------------------------------------------------------------- live credential

def _valid(raw):
    try:
        return parse(raw)
    except AgyError:
        return None


def read_live(warnings=None):
    """agy's current credential as (raw text, parsed doc, source) or None.
    Keychain first, then the file, the first one that parses wins (agy-auth Storage.Read)."""
    if keychain_available():
        try:
            raw = keychain_read()
        except AgyError as e:
            raw = None
            if warnings is not None:
                warnings.append(str(e))
        doc = _valid(raw) if raw else None
        if doc is not None:
            return raw, doc, "keychain"
    data = _read_bytes(token_path())
    if data:
        try:
            raw = data.decode()
        except UnicodeDecodeError:
            raw = None
        doc = _valid(raw) if raw else None
        if doc is not None:
            return raw, doc, "file"
    return None


def _backup_live_except(raw):
    """Back up each stored copy that is valid and differs from what is about to be written."""
    seen = []
    if keychain_available():
        try:
            k = keychain_read()
        except AgyError:
            k = None
        if k:
            seen.append(k)
    f = _read_bytes(token_path())
    if f:
        try:
            seen.append(f.decode())
        except UnicodeDecodeError:
            pass
    for cur in seen:
        if cur != raw and cur.strip() and _valid(cur) is not None:
            backup("active", cur.encode())


def write_live(raw):
    """Make `raw` agy's credential (Keychain + file). Back up the old one first.
    Returns (written stores, warnings); raises when nothing could be written."""
    parse(raw)
    try:
        _backup_live_except(raw)
    except OSError as e:
        raise AgyError("could not back up the current agy credential: %s" % e.strerror)
    written, warnings = [], []
    if keychain_available():
        try:
            keychain_write(raw)
            written.append("keychain")
        except AgyError as e:
            warnings.append(str(e))
            # A stale Keychain item would win over the new file: remove it so the file is read.
            try:
                keychain_delete()
                warnings.append("removed the old Keychain item so agy reads the credential file")
            except AgyError as e2:
                warnings.append(str(e2))
    try:
        _mkdir_private(agy_dir())
        write_atomic(token_path(), raw)
        written.append("file")
    except OSError as e:
        warnings.append("could not write %s: %s" % (token_path(), e.strerror))
    if not written:
        raise AgyError("could not write the agy credential: %s" % "; ".join(warnings))
    return written, warnings


def delete_live():
    """Sign agy out (Keychain item + file), backing up the current credential first."""
    require_vault()
    _backup_live_except(None)
    if keychain_available():
        keychain_delete()
    try:
        os.unlink(token_path())
    except FileNotFoundError:
        pass


# ---------------------------------------------------------------- backups

def backup(kind, data):
    """Save `data` as backups/<kind>-<UTC time>.json unless an identical one exists; keep 5 per kind.
    "active" backups hold a credential, so they are sealed; "registry" ones hold no secret."""
    d = os.path.join(store_dir(), "backups")
    _mkdir_private(d)
    mine = sorted((p for p in glob.glob(os.path.join(d, kind + "-*.json")) if _BACKUP_RE.match(os.path.basename(p))), reverse=True)
    for p in mine:
        try:
            same = (read_saved(p).encode() if kind == "active" else _read_bytes(p)) == data
        except (AgyError, AttributeError):
            same = False        # unreadable (other key, deleted meanwhile): keep a fresh copy
        if same:
            return None
    if kind == "active":
        data = seal(data).encode()
    now = datetime.datetime.now(datetime.timezone.utc)
    stamp = now.strftime("%Y%m%dT%H%M%S") + ".%09dZ" % (now.microsecond * 1000 + time.time_ns() % 1000)
    path = os.path.join(d, "%s-%s.json" % (kind, stamp))
    n = 1
    while os.path.exists(path):
        path = os.path.join(d, "%s-%s-%d.json" % (kind, stamp, n))
        n += 1
    write_atomic(path, data)
    mine = sorted((p for p in glob.glob(os.path.join(d, kind + "-*.json")) if _BACKUP_RE.match(os.path.basename(p))), reverse=True)
    for old in mine[KEEP_BACKUPS:]:
        try:
            os.unlink(old)
        except OSError:
            pass
    return path


# ---------------------------------------------------------------- vault migration

def credential_files():
    """Every file in the store that holds a credential: snapshots, then "active" backups."""
    snaps = sorted(p for p in glob.glob(os.path.join(store_dir(), "accounts", "*.json"))
                   if _ID_RE.match(os.path.basename(p)[:-len(".json")]))
    backs = sorted(p for p in glob.glob(os.path.join(store_dir(), "backups", "active-*.json"))
                   if _BACKUP_RE.match(os.path.basename(p)))
    return snaps + backs


def plaintext_files():
    """Credential files still in the clear (written before zorua sealed them)."""
    out = []
    for p in credential_files():
        data = _read_bytes(p)
        if data and data.strip() and not zv.is_sealed(data):
            out.append(p)
    return out


def migration_backups():
    """Folders `seal_plaintext` left behind (they hold plaintext until the user deletes them)."""
    return sorted(glob.glob(os.path.join(store_dir(), "vault-migrate-*.bak")))


def seal_plaintext(dry_run=False):
    """`zorua vault migrate`: seal every plaintext credential file in place. Copies the originals
    to agy/vault-migrate-<UTC time>.bak/ (0700/0600) first; each file is rewritten atomically.
    -> (paths, backup folder or None)"""
    paths = plaintext_files()
    if dry_run or not paths:
        return paths, None
    require_vault()
    plain = {p: _read_bytes(p) for p in paths}
    sealed = {p: seal(data) for p, data in plain.items()}       # fails before any write
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    root = os.path.join(store_dir(), "vault-migrate-%s.bak" % stamp)
    n = 1
    while os.path.exists(root):
        root = os.path.join(store_dir(), "vault-migrate-%s-%d.bak" % (stamp, n))
        n += 1
    _mkdir_private(root)
    for p, data in plain.items():
        write_atomic(os.path.join(root, os.path.relpath(p, store_dir())), data)
    for p in paths:
        write_atomic(p, sealed[p])
    return paths, root


# ---------------------------------------------------------------- registry

def _now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def load_registry():
    data = _read_bytes(registry_path())
    if not data:
        return {"version": 2, "accounts": []}
    try:
        reg = json.loads(data)
    except ValueError:
        raise AgyError("agy account registry is corrupt: %s" % registry_path())
    if not isinstance(reg, dict) or not isinstance(reg.get("accounts", []), list):
        raise AgyError("agy account registry is corrupt: %s" % registry_path())
    reg.setdefault("version", 2)
    reg["accounts"] = [a for a in reg.get("accounts") or [] if isinstance(a, dict) and _ID_RE.match(_s(a.get("id")))]
    return reg


def _sort_key(reg):
    active = reg.get("active")

    def k(a):
        e = _s(a.get("email")).lower()
        return (a.get("id") != active, e == "", e, _s(a.get("alias")).lower(), a.get("id"))
    return k


def save_registry(reg):
    reg["accounts"].sort(key=_sort_key(reg))
    for k in ("active", "previous"):
        if not reg.get(k):
            reg.pop(k, None)
    data = (json.dumps(reg, indent=2) + "\n").encode()
    old = _read_bytes(registry_path())
    if old == data:
        return
    if old:
        try:
            backup("registry", old)
        except OSError as e:
            raise AgyError("could not back up the agy account registry: %s" % e.strerror)
    write_atomic(registry_path(), data)


def find(reg, query):
    """An account by zorua name, id, alias or email (case-insensitive), or None."""
    q = _s(query).strip()
    if not q:
        return None
    for field in ("name", "id", "alias"):
        for a in reg["accounts"]:
            if _s(a.get(field)) and _s(a.get(field)).lower() == q.lower():
                return a
    hits = [a for a in reg["accounts"] if _s(a.get("email")).lower() == q.lower()]
    return hits[0] if len(hits) == 1 else None


def _is_gcp_account(a):
    return is_gcp_method(a.get("auth_method")) or bool(_s(a.get("project_id")).strip())


def _same_scope(a, auth_method, project_id):
    incoming = is_gcp_method(auth_method) or bool(project_id.strip())
    if _is_gcp_account(a) != incoming:
        return False
    if not incoming:
        return True
    return _s(a.get("project_id")).strip().lower() == project_id.strip().lower()


def match(reg, doc):
    """The saved account a credential belongs to (agy-auth's findAccountIndex), or None."""
    aid, sub, fp, email = account_id(doc), subject_of(doc), fingerprint(doc), email_of(doc)
    method, project = _s(doc.get("auth_method")), _s(doc.get("project_id")).strip()
    accts = reg["accounts"]
    for a in accts:
        if a.get("id") == aid:
            return a
    if sub:
        for a in accts:
            if a.get("sub") == sub and _same_scope(a, method, project):
                return a
    if fp:
        for a in accts:
            if a.get("fingerprint") == fp and _same_scope(a, method, project):
                return a
    if email:
        hits = [a for a in accts if _s(a.get("email")).lower() == email.lower() and _same_scope(a, method, project)
                and not (sub and a.get("sub") and a.get("sub") != sub)]
        if len(hits) == 1:
            return hits[0]
    return None


def valid_alias(alias):
    a = _s(alias).strip()
    return bool(a) and len(a) <= 32 and not re.match(r"^[+-]?\d+$", a) and not a.startswith("-") and not re.search(r"\s", a)


_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _suggest_name(a, taken, reg):
    """A zorua name for an account: its alias, else the email's local part, else its id."""
    used = {n.lower() for n in taken} | {_s(x.get("name")).lower() for x in reg["accounts"] if x is not a and x.get("name")}
    for base in (_s(a.get("alias")), re.sub(r"[^A-Za-z0-9_-]+", "-", _s(a.get("email")).split("@")[0]).strip("-"), a["id"]):
        if not base or not _NAME_RE.match(base):
            continue
        name, n = base, 2
        while name.lower() in used:
            name, n = "%s-%d" % (base, n), n + 1
        return name
    return a["id"]


def _upsert(reg, raw, doc, name=None, now=None):
    """Add or refresh the account of `doc` in `reg` (agy-auth Store.Upsert, minus activation).
    Returns (account, created)."""
    now = now or _now()
    aid = account_id(doc)
    a = match(reg, doc)
    created = a is None
    if created:
        a = {"id": aid, "added_at": now, "last_used_at": now}
        reg["accounts"].append(a)
    method, project, region = _s(doc.get("auth_method")), _s(doc.get("project_id")).strip(), _s(doc.get("region")).strip()
    email, sub, fp = email_of(doc), subject_of(doc), fingerprint(doc)
    if email:
        a["email"] = email
    if sub:
        a["sub"] = sub
    if method:
        a["auth_method"] = method
    if project or method == "gcp":
        a["project_id"] = project
    if region or method == "gcp":
        a["region"] = region
    if fp:
        a["fingerprint"] = fp
    a["has_cli"] = True
    a["last_used_at"] = now
    a.setdefault("added_at", now)
    if name:
        a["name"] = name
    write_atomic(snapshot_path(a["id"]), seal(raw))
    return a, created


def _activate(reg, aid):
    old = reg.get("active")
    if old and old != aid:
        reg["previous"] = old
    if reg.get("previous") == aid:
        reg.pop("previous", None)
    reg["active"] = aid


# ---------------------------------------------------------------- installation id

def normalize_installation_id(v):
    v = _s(v).strip().lower()
    if len(v) != 36 or any(v[i] != "-" for i in (8, 13, 18, 23)):
        return ""
    if not re.match(r"^[0-9a-f]+$", v.replace("-", "")):
        return ""
    return v


def _read_iid(path):
    data = _read_bytes(path)
    return normalize_installation_id(data.decode("utf-8", "replace")) if data else ""


def _owner_of(iid):
    for p in glob.glob(os.path.join(store_dir(), "accounts", "*.installation_id")):
        if _read_iid(p) == iid:
            return os.path.basename(p)[:-len(".installation_id")]
    return None


def _save_iid(aid, iid):
    owner = _owner_of(iid)
    if owner and owner != aid:
        raise AgyError("installation id already belongs to another account")
    write_atomic(installation_path(aid), iid)


def _retain_live_installation_id(reg, warnings):
    """Before replacing the credential: give the live installation id to the account that owns
    the live sign-in, so switching back restores it. Returns whether the next account may claim it."""
    live = _read_iid(live_installation_path())
    if not live or _owner_of(live):
        return True
    cur = read_live()
    a = match(reg, cur[1]) if cur else None
    if a is None:
        warnings.append("the current agy sign-in is not saved; its installation id was left unassigned")
        return False
    if _read_iid(installation_path(a["id"])):
        return True
    try:
        _save_iid(a["id"], live)
        return True
    except (AgyError, OSError):
        return False


def _ensure_live_installation_id(aid, claim_live):
    iid = _read_iid(installation_path(aid))
    if not iid:
        live = _read_iid(live_installation_path())
        if claim_live and live and _owner_of(live) in (None, aid):
            iid = live
        else:
            iid = str(uuid.uuid4())
        _save_iid(aid, iid)
    _mkdir_private(agy_dir())
    write_atomic(live_installation_path(), iid)


# ---------------------------------------------------------------- settings.json

def sync_settings(auth_method, project, region):
    """Point agy's settings.json at the account's Google Cloud project, or drop the gcp block."""
    auth, project, region = _s(auth_method).strip().lower(), _s(project).strip(), _s(region).strip().lower()
    gcp = auth == "gcp" or bool(project)
    data = _read_bytes(settings_path())
    if data is None:
        if not gcp:
            return
        doc = {}
    else:
        try:
            doc = json.loads(data) if data.strip() else {}
        except ValueError:
            raise AgyError("%s is not valid JSON; left unchanged" % settings_path())
        if not isinstance(doc, dict):
            raise AgyError("%s is not a JSON object; left unchanged" % settings_path())
    if gcp:
        block = doc.get("gcp") if isinstance(doc.get("gcp"), dict) else {}
        block["project"] = project
        block["location"] = region or "global"
        doc["gcp"] = block
    elif "gcp" in doc:
        del doc["gcp"]
    else:
        return
    _mkdir_private(agy_dir())
    write_atomic(settings_path(), json.dumps(doc, indent=2) + "\n")


# ---------------------------------------------------------------- commands

def has_state():
    """Whether agy is installed or zorua holds agy accounts (else nothing touches the Keychain)."""
    return os.path.isdir(agy_dir()) or os.path.exists(registry_path())


def names():
    try:
        return [a["name"] for a in load_registry()["accounts"] if a.get("name")]
    except AgyError:
        return []


def entries():
    """[(account dict, current?)] plus the live credential's state:
    "saved" / "unsaved" (signed in, not saved; then a pseudo-entry describes it) / "none" / "absent"."""
    reg = load_registry()
    live = read_live() if has_state() else None
    cur = match(reg, live[1]) if live else None
    out = [(a, a is cur) for a in reg["accounts"]]
    if live and cur is None:
        doc = live[1]
        state = {"id": account_id(doc), "email": email_of(doc), "auth_method": _s(doc.get("auth_method")),
                 "project_id": _s(doc.get("project_id")).strip()}
        return out, "unsaved", state
    if live:
        return out, "saved", None
    return out, ("none" if os.path.isdir(agy_dir()) else "absent"), None


def list_accounts():
    out, _, _ = entries()
    keys = ("id", "name", "alias", "email", "auth_method", "project_id", "region", "added_at", "last_used_at")
    return [dict({k: a.get(k, "") for k in keys}, current=cur) for a, cur in out]


def load_snapshot(account_id):
    """The saved credential JSON of an account (by id or zorua name)."""
    reg = load_registry()
    a = find(reg, account_id)
    if a is None:
        raise AgyError("unknown agy account '%s'" % account_id)
    raw = read_saved(snapshot_path(a["id"]))
    if raw is None:
        raise AgyError("saved credential missing for agy account %s" % (a.get("name") or a["id"]))
    return parse(raw)


def save_current(name):
    """Save agy's current sign-in under `name` (zorua add --agy). Returns (account, created, warnings)."""
    require_vault()
    warnings = []
    live = read_live(warnings)
    if live is None:
        raise AgyError("agy is not signed in; run `agy` and sign in first" + ("" if not warnings else " (%s)" % "; ".join(warnings)))
    raw, doc, _ = live
    reg = load_registry()
    a = match(reg, doc)
    if a is not None and a.get("name") and a["name"] != name:
        raise AgyError("this agy sign-in is already saved as '%s'" % a["name"])
    other = next((x for x in reg["accounts"] if x is not a and _s(x.get("name")).lower() == name.lower()), None)
    if other is not None:
        raise AgyError("'%s' already names another agy account (%s); pick a different name" % (name, other["id"]))
    a, created = _upsert(reg, raw, doc, name=name)
    _activate(reg, a["id"])
    save_registry(reg)
    try:
        _ensure_live_installation_id(a["id"], True)
    except (AgyError, OSError):
        warnings.append("could not record the agy installation id")
    return a, created, warnings


def switch(query):
    """Make a saved account agy's sign-in (agy-auth switchAccount). Returns (account, notes)."""
    require_vault()
    reg = load_registry()
    a = find(reg, query)
    if a is None:
        raise AgyError("unknown agy account '%s'" % query)
    raw = read_saved(snapshot_path(a["id"]))
    if raw is None:
        raise AgyError("saved credential missing for agy account %s; save it again with zorua add --agy" % a.get("name"))
    doc = parse(raw)
    notes = []
    if is_expired(doc):
        if not has_refresh(doc):
            raise AgyError("saved agy credential for %s has expired and cannot refresh; sign in with agy and save it again" % a.get("name"))
        notes.append("access token expired; agy refreshes it on next start")
    elif not has_refresh(doc):
        notes.append("saved credential has no refresh token; agy will ask to sign in once it expires")
    claim = _retain_live_installation_id(reg, notes)
    _, warnings = write_live(raw)
    notes += warnings
    method = _s(doc.get("auth_method")).strip() or _s(a.get("auth_method"))
    project = _s(doc.get("project_id")).strip() or _s(a.get("project_id"))
    region = _s(doc.get("region")).strip() or _s(a.get("region"))
    try:
        sync_settings(method, project, region)
    except (AgyError, OSError) as e:
        notes.append("settings: %s" % e)
    try:
        _ensure_live_installation_id(a["id"], claim)
    except (AgyError, OSError):
        notes.append("could not set the agy installation id")
    reg = load_registry()
    a = find(reg, a["id"]) or a
    a["last_used_at"] = _now()
    _activate(reg, a["id"])
    save_registry(reg)
    notes.append("restart running agy sessions to pick up the new sign-in")
    return a, notes


def remove(query):
    """Forget a saved account. agy's live sign-in is kept. Returns (account, was_live)."""
    reg = load_registry()
    a = find(reg, query)
    if a is None:
        raise AgyError("unknown agy account '%s'" % query)
    live = read_live()
    was_live = bool(live) and match(reg, live[1]) is a
    for p in (snapshot_path(a["id"]), installation_path(a["id"])):
        try:
            os.unlink(p)
        except FileNotFoundError:
            pass
    reg["accounts"] = [x for x in reg["accounts"] if x is not a]
    for k in ("active", "previous"):
        if reg.get(k) == a["id"]:
            reg.pop(k)
    save_registry(reg)
    return a, was_live


def rename(query, name):
    reg = load_registry()
    a = find(reg, query)
    if a is None:
        raise AgyError("unknown agy account '%s'" % query)
    a["name"] = name
    save_registry(reg)


# ---------------------------------------------------------------- import from agy-auth

def agy_auth_dirs():
    """Where agy-auth may keep its store: $AGY_AUTH_HOME, the OS config dir, ~/.config/agy-auth."""
    home = os.path.expanduser("~")
    out = []
    if os.environ.get("AGY_AUTH_HOME"):
        out.append(os.environ["AGY_AUTH_HOME"])
    if sys.platform == "darwin":
        out.append(os.path.join(home, "Library", "Application Support", "agy-auth"))
    elif os.name == "nt":
        if os.environ.get("APPDATA"):
            out.append(os.path.join(os.environ["APPDATA"], "agy-auth"))
    else:
        out.append(os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config"), "agy-auth"))
    out.append(os.path.join(home, ".config", "agy-auth"))
    seen, uniq = set(), []
    for d in out:
        if d not in seen:
            seen.add(d)
            uniq.append(d)
    return uniq


def find_agy_auth_dir(explicit=None):
    if explicit:
        if not os.path.isfile(os.path.join(explicit, "registry.json")):
            raise AgyError("no agy-auth registry.json in %s" % explicit)
        return explicit
    for d in agy_auth_dirs():
        if os.path.isfile(os.path.join(d, "registry.json")):
            return d
    raise AgyError("no agy-auth store found (looked in %s); pass --from DIR" % ", ".join(agy_auth_dirs()))


def _read_snapshot(src, aid):
    data = _read_bytes(os.path.join(src, "accounts", aid + ".json"))
    if data is None:
        raise AgyError("snapshot missing")
    text = data.decode("utf-8", "replace").strip()
    if not text.startswith(ENCRYPTED_PREFIX):
        return data.decode("utf-8", "replace")
    key_data = _read_bytes(os.path.join(src, "encryption.key"))
    if not key_data:
        raise AgyError("snapshot is encrypted and encryption.key is missing")
    try:
        key = base64.b64decode(key_data.strip(), validate=True)
        blob = base64.b64decode(text[len(ENCRYPTED_PREFIX):], validate=True)
    except ValueError:
        raise AgyError("encrypted snapshot or key is malformed")
    if len(key) != 32 or len(blob) < 12 + 16:
        raise AgyError("encrypted snapshot or key is malformed")
    try:
        return zv.open_aes_gcm(key, blob[:12], blob[12:], ENCRYPTED_PREFIX.encode()).decode("utf-8", "replace")
    except zv.VaultError as e:
        raise AgyError(str(e))


def _newer(doc, aid):
    """Whether `doc` should replace the saved snapshot of `aid` (missing, unreadable or older)."""
    try:
        data = read_saved(snapshot_path(aid))
        mine = parse(data) if data is not None else None
    except AgyError:
        mine = None
    if mine is None:
        return True
    a, b = expiry(doc), expiry(mine)
    return a is not None and (b is None or a > b)


def import_agy_auth(src, taken, dry_run=False):
    """Copy agy-auth's saved accounts into zorua. `src` is only read.
    `taken`: names used by other zorua accounts. Returns [(status, name, account dict, reason)]
    with status "added", "updated" or "skipped"."""
    if not dry_run:
        require_vault()
    try:
        sreg = json.loads(_read_bytes(os.path.join(src, "registry.json")) or b"{}")
    except ValueError:
        raise AgyError("agy-auth registry.json is not valid JSON")
    if not isinstance(sreg, dict) or not isinstance(sreg.get("accounts", []), list):
        raise AgyError("agy-auth registry.json is not a registry")
    reg = load_registry()
    results = []
    taken = set(taken)
    for sa in sreg.get("accounts") or []:
        if not isinstance(sa, dict):
            continue
        aid = _s(sa.get("id"))
        label = _s(sa.get("alias")) or aid      # not the email: the who column masks that one
        if not _ID_RE.match(aid):
            results.append(("skipped", label, sa, "invalid id"))
            continue
        try:
            raw = _read_snapshot(src, aid)
            doc = parse(raw)
        except AgyError as e:
            results.append(("skipped", label, sa, str(e)))
            continue
        existing = find(reg, aid) or match(reg, doc)
        if existing is not None and existing["id"] != aid:
            results.append(("skipped", existing.get("name") or label, sa, "same sign-in already saved as %s" % existing["id"]))
            continue
        if existing is None:
            a = {"id": aid}
            for k in ("email", "sub", "alias", "auth_method", "project_id", "region", "fingerprint", "added_at", "last_used_at"):
                if sa.get(k):
                    a[k] = sa[k]
            if a.get("alias") and not valid_alias(a["alias"]):
                a.pop("alias")
            a["name"] = _suggest_name(a, taken, reg)
            reg["accounts"].append(a)
            status = "added"
        else:
            a = existing
            for k in ("email", "sub", "auth_method", "project_id", "region", "fingerprint"):
                if sa.get(k):
                    a[k] = sa[k]
            if not a.get("alias") and sa.get("alias") and valid_alias(sa["alias"]):
                a["alias"] = sa["alias"]
            if not a.get("name"):
                a["name"] = _suggest_name(a, taken, reg)
            status = "updated"
        a["has_cli"] = True
        a.setdefault("added_at", _now())
        if status == "updated" and not _newer(doc, aid):
            reason = "kept zorua's copy (it is as new or newer)"
        else:
            reason = ""
        if not dry_run:
            if not reason:
                write_atomic(snapshot_path(aid), seal(raw))
            iid = _read_iid(os.path.join(src, "accounts", aid + ".installation_id"))
            if iid and not _read_iid(installation_path(aid)) and _owner_of(iid) in (None, aid):
                write_atomic(installation_path(aid), iid)
        results.append((status, a["name"], a, reason))
    if not dry_run and any(r[0] != "skipped" for r in results):
        save_registry(reg)
    return results
