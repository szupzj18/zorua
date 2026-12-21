"""Antigravity CLI (agy) quota for `zorua usage`.

A port of agy-auth's quota reader (github.com/fikrilal/agy-auth: internal/usage, internal/oauth and
internal/agy). The endpoints, request bodies, User-Agent, plan labels and error codes follow it, so
`zorua usage` and `agy-auth` agree on what an account has left.

agy_usage(cred, timeout) is the whole interface for one credential: it takes agy's credential JSON
(as a dict), asks Google, and returns a dict. It writes none of agy's files and never touches the
Keychain itself (a unified credential is handed to agy in a throwaway HOME, see below). When
the access token has expired it is refreshed in memory and the new credential is returned in
`refreshed_credential`; saving it is up to the caller (zorua does not).

read_live_credential() reads the current agy sign-in the way agy does (Keychain service `gemini`,
account `antigravity-unified` or `antigravity`, then ~/.gemini/antigravity-cli/antigravity-oauth-token).
It only reads.

A credential marked `"unified": true` (newer agy on macOS) is not sent to Google directly: like
agy-auth, its quota comes from `agy login --status` and `agy usage --json`, run with the credential
in a throwaway HOME so the live sign-in is not switched.

Nothing here prints or logs a token, a client secret or a response body: errors are short codes
with fixed messages.
"""
import base64
import binascii
import copy
import datetime
import hashlib
import http.client
import json
import math
import os
import platform
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

ENDPOINT = "https://daily-cloudcode-pa.googleapis.com/v1internal"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
FALLBACK_PROJECT = "default-cli-project"
DEFAULT_TIMEOUT = 15.0                 # agy-auth's quota HTTP client timeout
MAX_BODY = 1 << 20                     # response bodies are read up to 1 MiB, as in agy-auth
KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT = "gemini", "antigravity"
UNIFIED_ACCOUNT = "antigravity-unified"
NATIVE_TIMEOUT = 20.0                  # each agy command for a unified credential (agy-auth native.go)
NATIVE_WAIT = 2.0                      # after killing a timed-out agy, wait this long for its output
WINDOW_SECONDS = {"5h": 5 * 3600, "weekly": 7 * 86400}
CLIENT = "zorua"                       # zorua_core sets "zorua/<version>"

# The OAuth client agy refreshes with is embedded in the installed agy binary. Like agy-auth, only
# SHA-256 fingerprints are kept here; the ID and secret are found in the binary when needed.
_CONSUMER = ("bf00c418024ba6bf606ccdc37120976e41bc429dd1d46ecf16a729aa532626ea",
             ("1d2f041093fd95aa8995a038c711d50a7960da09a505381c09a745d6ad0ecc60",
              "23d89fc5fbce73ed5b9e0cf0ca786bd0eb1bcdff8f65d03dc022d299ad2234b6"))
_GCP = ("69dee430c4e956f6b672b99a846566d6a86814999fc3b3b050697c0d65ea80c3",
        ("a2ddedc84850a9c48b7e01d61700848083bf0e10fb8d6c99c496803e8b48ced0",))
_ID_SUFFIX = b".apps.googleusercontent.com"
_SECRET_PREFIX = b"GOCSPX-"
_CARRY, _MIN_ID, _MIN_SECRET = 128, 40, 20
_MAX_WRAPPER_HOPS, _MAX_WRAPPER_BYTES = 3, 4096
_ID_CHARS = frozenset(b"abcdefghijklmnopqrstuvwxyz0123456789-")
_SECRET_CHARS = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")

# Fixed messages for agy-auth's short error codes (usage.ShortError) and its hints (cmd_usage.go).
MESSAGES = {
    "missing_auth": "no usable agy sign-in",
    "auth": "agy sign-in was rejected",
    "refresh_failed": "could not refresh the agy sign-in",
    "unsupported_location": "Antigravity is not available in this account's location",
    "forbidden": "quota access forbidden",
    "unsupported": "quota not supported for this account",
    "timeout": "quota request timed out",
    "network": "network error",
    "invalid_response": "unexpected quota response",
    "unavailable": "quota unavailable",
}
HINTS = {
    "client_discovery": "Set AGY_AUTH_AGY_PATH to the agy binary, or set AGY_AUTH_CLIENT_ID and AGY_AUTH_CLIENT_SECRET.",
    "sign_in": "Sign in again with agy.",
    "unsupported_location": "Check the Google account region and Antigravity availability.",
    "no_quota": "This account may not expose quota data.",
    "network": "Check the network or proxy.",
}


class AgyError(Exception):
    """A failure with agy-auth's short code; `reason` only picks a hint (e.g. client_discovery)."""

    def __init__(self, code, reason=None):
        Exception.__init__(self, code)
        self.code, self.reason = code, reason


def message(code):
    if code and code.startswith("http_"):
        return "quota request failed (HTTP %s)" % code[5:]
    return MESSAGES.get(code, MESSAGES["unavailable"])


def hint(code, reason=None):
    if reason == "client_discovery":
        return HINTS["client_discovery"]
    if code in ("missing_auth", "refresh_failed", "auth"):
        return HINTS["sign_in"]
    if code == "unsupported_location":
        return HINTS["unsupported_location"]
    if code in ("forbidden", "unsupported"):
        return HINTS["no_quota"]
    if code in ("timeout", "network"):
        return HINTS["network"]
    return None


# ---------------------------------------------------------------------------------------------
# Credential (agy.TokenFile)
# ---------------------------------------------------------------------------------------------

def _s(v):
    return v.strip() if isinstance(v, str) else ""


def _token(cred):
    t = cred.get("token") if isinstance(cred, dict) else None
    return t if isinstance(t, dict) else {}


def parse_credential(raw):
    """agy.ParseTokenFile: a JSON object whose token has an access or a refresh token, else None."""
    try:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        if not raw or not raw.strip():
            return None
        cred = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(cred, dict):
        return None
    t = _token(cred)
    if not (t.get("access_token") or t.get("refresh_token")):
        return None
    return cred


def email_of(cred):
    """agy TokenFile.Email: the id_token's email claim (unverified), else id_token_email."""
    idt = _s(cred.get("id_token")) if isinstance(cred, dict) else ""
    parts = idt.split(".")
    if len(parts) >= 2:
        try:
            p = parts[1] + "=" * (-len(parts[1]) % 4)
            claims = json.loads(base64.urlsafe_b64decode(p.encode()).decode("utf-8"))
            if isinstance(claims, dict) and _s(claims.get("email")):
                return _s(claims.get("email"))
        except (ValueError, binascii.Error, UnicodeDecodeError):
            pass
    return _s(cred.get("id_token_email")) if isinstance(cred, dict) else ""


def is_gcp(cred):
    return _s(cred.get("auth_method")).lower() == "gcp"


def parse_time(value):
    """Epoch seconds for RFC 3339 (and the other layouts agy-auth accepts for token expiry), or None.

    Written out by hand: Python 3.8's fromisoformat takes neither 'Z' nor nanoseconds."""
    v = _s(value)
    if len(v) < 19 or v[4] != "-" or v[7] != "-" or v[10] not in "Tt " or v[13] != ":" or v[16] != ":":
        return None
    try:
        y, mo, d, h, mi, s = (int(v[0:4]), int(v[5:7]), int(v[8:10]), int(v[11:13]), int(v[14:16]), int(v[17:19]))
        rest, frac = v[19:], 0.0
        if rest.startswith("."):
            n = 1
            while n < len(rest) and rest[n].isdigit():
                n += 1
            if n == 1:
                return None
            frac, rest = float("0" + rest[:n]), rest[n:]
        rest = rest.strip()
        zone = rest.split(" ")[0] if rest else ""
        if zone in ("Z", "z"):
            off = 0
        elif zone[:1] in ("+", "-") and len(zone.replace(":", "")) == 5 and zone.replace(":", "")[1:].isdigit():
            z = zone.replace(":", "")
            off = (int(z[1:3]) * 3600 + int(z[3:5]) * 60) * (1 if z[0] == "+" else -1)
        else:
            return None
        base = datetime.datetime(y, mo, d, h, mi, s, tzinfo=datetime.timezone.utc).timestamp()
    except (ValueError, OverflowError):
        return None
    return base - off + frac


def _rfc3339(epoch):
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def expired(cred, now):
    """agy TokenFile.Expired(now + 30s): an unreadable or missing expiry counts as not expired."""
    exp = parse_time(_token(cred).get("expiry"))
    return exp is not None and exp <= now + 30


# ---------------------------------------------------------------------------------------------
# Reading the live sign-in (agy.Storage.Read): Keychain first, then the file mirror
# ---------------------------------------------------------------------------------------------

def credential_file():
    return os.path.join(os.path.expanduser("~"), ".gemini", "antigravity-cli", "antigravity-oauth-token")


def _keyring_value(out):
    """go-keyring stores some values with a prefix; undo it."""
    if out.startswith("go-keyring-base64:"):
        return base64.b64decode(out[len("go-keyring-base64:"):]).decode("utf-8")
    if out.startswith("go-keyring-encoded:"):
        return binascii.unhexlify(out[len("go-keyring-encoded:"):]).decode("utf-8")
    return out


def unified_override():
    """ZORUA_AGY_UNIFIED, else agy-auth's AGY_AUTH_UNIFIED: "1" / "0" / "" (see zorua_agy.unified_override)."""
    for var in ("ZORUA_AGY_UNIFIED", "AGY_AUTH_UNIFIED"):
        v = os.environ.get(var, "").strip()
        if v in ("0", "1"):
            return v
    return ""


def _find_keychain(account):
    """-> ("ok", text) / ("missing", None) / ("error", None) for one Keychain account."""
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", account, "-w"],
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return "error", None
    if r.returncode != 0:
        missing = r.returncode == 44 or b"could not be found" in (r.stderr or b"")
        return ("missing" if missing else "error"), None
    try:
        return "ok", _keyring_value(r.stdout.decode("utf-8").rstrip("\n"))
    except (ValueError, binascii.Error, UnicodeDecodeError):
        return "ok", None


def read_keychain():
    """agy's Keychain item, or None. macOS only, through `security` on PATH (tests put a double there).
    The antigravity-unified item is used unless it is definitely missing (agy-auth selectKeyringUser)."""
    if sys.platform != "darwin":
        return None
    o = unified_override()
    accounts = [UNIFIED_ACCOUNT] if o == "1" else [KEYCHAIN_ACCOUNT] if o == "0" else [UNIFIED_ACCOUNT, KEYCHAIN_ACCOUNT]
    for account in accounts:
        state, value = _find_keychain(account)
        if state != "missing":
            return value
    return None


def read_live_credential():
    """-> (credential dict, "keychain" | "file") or (None, None). Read only."""
    cred = parse_credential(read_keychain())
    if cred is not None:
        return cred, "keychain"
    try:
        with open(credential_file(), "rb") as f:
            cred = parse_credential(f.read(MAX_BODY))
    except OSError:
        cred = None
    return (cred, "file") if cred is not None else (None, None)


# ---------------------------------------------------------------------------------------------
# OAuth client discovery and token refresh (internal/oauth)
# ---------------------------------------------------------------------------------------------

def _split_shell_tokens(line):
    tokens, cur, in_tok, quote, i = [], [], False, None, 0
    while i < len(line):
        c = line[i]
        if quote:
            if c == "\\" and quote == '"' and i + 1 < len(line):
                i += 1
                cur.append(line[i])
            elif c == quote:
                quote = None
            else:
                cur.append(c)
        elif c in "'\"":
            quote, in_tok = c, True
        elif c in " \t\r;&|":
            if in_tok:
                tokens.append("".join(cur))
                cur, in_tok = [], False
        else:
            if c == "#" and not in_tok:
                return tokens
            if c == "\\" and i + 1 < len(line):
                i += 1
                c = line[i]
            cur.append(c)
            in_tok = True
        i += 1
    if in_tok:
        tokens.append("".join(cur))
    return tokens


def _is_env_assignment(tok):
    eq = tok.find("=")
    if eq <= 0 or tok[0].isdigit():
        return False
    return all(c in _NAME_CHARS for c in tok[:eq])


_NAME_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_")


def _wrapper_target(script, base):
    for raw in script.split("\n"):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        toks = _split_shell_tokens(line)
        i = 0
        while i < len(toks):
            if _is_env_assignment(toks[i]):
                i += 1
                continue
            if toks[i] != "exec":
                break
            i += 1
            while i < len(toks):
                a = toks[i]
                if a == "--":
                    i += 1
                    break
                if a == "-a":
                    i += 2
                    continue
                if a.startswith("-"):
                    i += 1
                    continue
                break
            if i >= len(toks):
                break
            cand = toks[i].strip()
            if not cand or "$" in cand:
                break
            if not os.path.isabs(cand) and base:
                cand = os.path.join(base, cand)
            return cand
    return ""


def resolve_agy_binary(path):
    """Follow shell wrappers (e.g. Homebrew's) that exec the real agy binary, up to 3 hops."""
    cur, seen = path.strip(), set()
    if not cur:
        return path
    for _ in range(_MAX_WRAPPER_HOPS):
        clean = os.path.normpath(cur)
        if clean in seen:
            break
        seen.add(clean)
        try:
            with open(cur, "rb") as f:
                head = f.read(_MAX_WRAPPER_BYTES)
        except OSError:
            break
        if len(head) < 2:
            break
        if head.startswith(b"\xef\xbb\xbf"):
            head = head[3:]
        if not head.startswith(b"#!"):
            break
        target = _wrapper_target(head.decode("utf-8", "replace"), os.path.dirname(cur))
        if not target or not os.path.isfile(target):
            break
        cur = target
    return cur


def _collect(chunk, ids, secrets):
    off = 0
    while True:
        start = chunk.find(_SECRET_PREFIX, off)
        if start < 0:
            break
        end = start + len(_SECRET_PREFIX)
        while end < len(chunk) and chunk[end] in _SECRET_CHARS:
            end += 1
        run = chunk[start:end][:_CARRY]
        for n in range(_MIN_SECRET, len(run) + 1):
            secrets.add(run[:n])
        off = end
    off = 0
    while True:
        suffix = chunk.find(_ID_SUFFIX, off)
        if suffix < 0:
            break
        start = suffix
        while start > 0 and chunk[start - 1] in _ID_CHARS:
            start -= 1
        run = chunk[start:suffix][-_CARRY:]
        for n in range(_MIN_ID, len(run) + 1):
            ids.add(run[len(run) - n:] + _ID_SUFFIX)
        off = suffix + len(_ID_SUFFIX)


def scan_clients(f):
    """-> {(id_hash, secret_hashes): (client_id, client_secret)} for every known client found in f."""
    ids, secrets, carry = set(), set(), b""
    while True:
        buf = f.read(1 << 20)
        if not buf:
            break
        chunk = carry + buf
        _collect(chunk, ids, secrets)
        carry = chunk[-_CARRY:]
    found = {}
    for want in (_CONSUMER, _GCP):
        cid = next((c for c in ids if hashlib.sha256(c).hexdigest() == want[0]), None)
        sec = next((s for s in secrets if hashlib.sha256(s).hexdigest() in want[1]), None)
        if cid and sec:
            found[want] = (cid.decode(), sec.decode())
    return found


_client_cache = {}


def oauth_client(gcp):
    """(client_id, client_secret) for refreshing: env overrides, else found in the agy binary.
    Raises AgyError('refresh_failed', 'client_discovery')."""
    pre = "AGY_AUTH_GCP_CLIENT_" if gcp else "AGY_AUTH_CLIENT_"
    cid, sec = os.environ.get(pre + "ID", ""), os.environ.get(pre + "SECRET", "")
    if cid and sec:
        return cid, sec
    path = os.environ.get("AGY_AUTH_AGY_PATH", "").strip() or shutil.which("agy") or ""
    if not path:
        raise AgyError("refresh_failed", "client_discovery")
    path = resolve_agy_binary(path)
    if path not in _client_cache:
        try:
            with open(path, "rb") as f:
                _client_cache[path] = scan_clients(f)
        except OSError:
            raise AgyError("refresh_failed", "client_discovery")
    dcid, dsec = _client_cache[path].get(_GCP if gcp else _CONSUMER, ("", ""))
    cid, sec = cid or dcid, sec or dsec
    if not (cid and sec):
        raise AgyError("refresh_failed", "client_discovery")
    return cid, sec


def _read_body(r):
    return r.read(MAX_BODY)


def refresh(cred, timeout, now):
    """oauth.RefreshForMethod. -> the credential with a new access token (a copy; nothing is saved)."""
    t = _token(cred)
    rt = _s(t.get("refresh_token"))
    if not rt:
        raise AgyError("missing_auth")
    cid, sec = oauth_client(is_gcp(cred))
    form = urllib.parse.urlencode({"client_id": cid, "client_secret": sec, "refresh_token": rt,
                                   "grant_type": "refresh_token"}).encode()
    req = urllib.request.Request(TOKEN_ENDPOINT, data=form, method="POST", headers={
        "Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, body = r.status, _read_body(r)
    except urllib.error.HTTPError as e:
        status, body = e.code, b""
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):
        raise AgyError("refresh_failed")
    if status != 200:
        raise AgyError("refresh_failed")
    try:
        resp = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise AgyError("refresh_failed")
    if not isinstance(resp, dict) or not _s(resp.get("access_token")):
        raise AgyError("refresh_failed")
    expires_in = resp.get("expires_in")
    expires_in = expires_in if isinstance(expires_in, (int, float)) and expires_in > 0 else 3600
    new = copy.deepcopy(cred)
    nt = new.setdefault("token", {})
    if not isinstance(nt, dict):
        new["token"] = nt = {}
    nt["access_token"] = resp["access_token"]
    nt["token_type"] = _s(resp.get("token_type")) or "Bearer"
    nt["refresh_token"] = _s(resp.get("refresh_token")) or rt
    nt["expiry"] = _rfc3339(now + expires_in)
    if _s(resp.get("id_token")):
        new["id_token"] = resp["id_token"]
    return new


# ---------------------------------------------------------------------------------------------
# Quota (internal/usage)
# ---------------------------------------------------------------------------------------------

def _ua():
    goos = {"darwin": "darwin", "win32": "windows"}.get(sys.platform, "linux" if sys.platform.startswith("linux") else sys.platform)
    m = platform.machine().lower()
    goarch = {"x86_64": "amd64", "amd64": "amd64", "arm64": "arm64", "aarch64": "arm64"}.get(m, m)
    # The backend sends every quota group only to the agy CLI's User-Agent family; agy-auth puts
    # its own name where zorua puts CLIENT.
    return "antigravity/cli/1.4.5 (%s; os_type=%s; arch=%s; auth_method=consumer)" % (CLIENT, goos, goarch)


def default_project():
    for k in ("AGY_AUTH_PROJECT_ID", "ANTIGRAVITY_PROJECT_ID", "GEMINI_DEFAULT_PROJECT"):
        if os.environ.get(k, "").strip():
            return os.environ[k].strip()
    p = os.path.join(os.path.expanduser("~"), ".gemini", "antigravity-cli", "cache", "default_project_id.txt")
    try:
        with open(p) as f:
            v = f.read(4096).strip()
        if v:
            return v
    except (OSError, UnicodeDecodeError):
        pass
    return FALLBACK_PROJECT


def _location_denied(body):
    """Only explicit region denials; a generic 403 can also be an IAM failure (ADR 0006)."""
    try:
        err = json.loads(body.decode("utf-8")).get("error") or {}
    except (ValueError, UnicodeDecodeError, AttributeError):
        return False
    if not isinstance(err, dict):
        return False
    for d in err.get("details") or []:
        if isinstance(d, dict) and d.get("reason") == "UNSUPPORTED_LOCATION":
            return True
    msg = err.get("message") if isinstance(err.get("message"), str) else ""
    return "Your location is not eligible for this service" in msg or "not currently available in your location" in msg


def _status_error(status):
    return {401: "auth", 403: "forbidden", 404: "unsupported"}.get(status, "http_%d" % status)


def _post(method, body, access_token, timeout):
    req = urllib.request.Request(ENDPOINT + ":" + method, data=json.dumps(body).encode(), method="POST", headers={
        "Authorization": "Bearer " + access_token, "Content-Type": "application/json",
        "Accept": "application/json", "User-Agent": _ua()})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, raw = r.status, _read_body(r)
    except urllib.error.HTTPError as e:
        try:
            raw = e.read(MAX_BODY) if e.fp else b""
        except OSError:
            raw = b""
        if e.code == 403 and _location_denied(raw):
            raise AgyError("unsupported_location")
        raise AgyError(_status_error(e.code))
    except urllib.error.URLError as e:
        raise AgyError("timeout" if isinstance(e.reason, socket.timeout) else "network")
    except socket.timeout:
        raise AgyError("timeout")
    except (OSError, ValueError, http.client.HTTPException):
        raise AgyError("network")
    if not 200 <= status <= 299:
        raise AgyError(_status_error(status))
    try:
        out = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise AgyError("invalid_response")
    if not isinstance(out, dict):
        raise AgyError("invalid_response")
    return out


_TIERS = {"free-tier": "Free", "standard-tier": "Standard", "g1-pro-tier": "Pro", "g1-ultra-tier": "Ultra"}


def plan_label(assist, cred):
    """planLabelForToken: paid tier before current tier; a GCP project account is PayGo unless it
    reports a paid tier (ADR 0005)."""
    label = ""
    for key in ("paidTier", "currentTier"):
        tier = assist.get(key)
        if not isinstance(tier, dict):
            continue
        label = _TIERS.get(_s(tier.get("id")).lower()) or _s(tier.get("name")) or _s(tier.get("id"))
        if label:
            break
    if is_gcp(cred) and _s(cred.get("project_id")):
        return label if label and label.lower() != "free" else "PayGo"
    return label or None


def percent(fraction):
    """remainingFraction -> whole percent, rounded half away from zero like Go's math.Round."""
    return int(math.floor(min(1.0, max(0.0, fraction)) * 100 + 0.5))


def normalize_window(window):
    return {"5h": "5h", "5-hour": "5h", "five_hour": "5h", "five-hour": "5h",
            "weekly": "weekly", "week": "weekly"}.get(_s(window).lower(), "")


def _bucket_window(window, bucket_id):
    w = normalize_window(window)
    if w:
        return w
    i = bucket_id.lower() if isinstance(bucket_id, str) else ""
    return "weekly" if "weekly" in i else "5h" if "5h" in i or "five" in i else ""


def _lower(cur, cand):
    """lowerWindow: less remaining wins; on a tie the earlier reset wins."""
    if cur is None or cand["remaining_percent"] < cur["remaining_percent"]:
        return cand
    if cand["remaining_percent"] == cur["remaining_percent"] and cand["resets_at"] is not None:
        if cur["resets_at"] is None or cand["resets_at"] < cur["resets_at"]:
            return cand
    return cur


def _window(w, remaining, reset, group, now):
    return {"window": w, "window_seconds": WINDOW_SECONDS.get(w), "remaining_percent": remaining,
            "used_percent": 100 - remaining, "resets_at": reset,
            "reset_after_seconds": max(0, int(reset - now)) if reset is not None else None, "group": group}


def _summarize(summary, now):
    """applySummary + groupsFromSummary: the lowest 5h / weekly window over every group, and the groups."""
    lowest, groups = {"5h": None, "weekly": None}, []
    for g in summary.get("groups") or []:
        if not isinstance(g, dict):
            continue
        name = g.get("displayName") if isinstance(g.get("displayName"), str) else ""
        group = {"name": name, "description": g.get("description") if isinstance(g.get("description"), str) else "",
                 "buckets": []}
        best = {}                                      # cmd_usage groupBucket: per group, by window only
        for b in g.get("buckets") or []:
            if not isinstance(b, dict):
                continue
            frac = b.get("remainingFraction")
            if not isinstance(frac, (int, float)) or isinstance(frac, bool):
                continue
            rem = percent(float(frac))
            reset = parse_time(b.get("resetTime"))
            bucket = {"id": b.get("bucketId") or "", "name": b.get("displayName") or "",
                      "description": b.get("description") or "", "window": b.get("window") or "",
                      "remaining_fraction": float(frac), "remaining_percent": rem, "used_percent": 100 - rem,
                      "reset_time": b.get("resetTime") or "", "resets_at": reset,
                      "reset_after_seconds": max(0, int(reset - now)) if reset is not None else None}
            group["buckets"].append(bucket)
            w = _bucket_window(b.get("window"), b.get("bucketId"))
            if w:
                lowest[w] = _lower(lowest[w], _window(w, rem, reset, name, now))
            nw = normalize_window(b.get("window"))
            if nw and (nw not in best or bucket["remaining_fraction"] < best[nw]["remaining_fraction"]):
                best[nw] = bucket
        group["five_hour"] = _window("5h", best["5h"]["remaining_percent"], best["5h"]["resets_at"], name, now) if "5h" in best else None
        group["weekly"] = _window("weekly", best["weekly"]["remaining_percent"], best["weekly"]["resets_at"], name, now) if "weekly" in best else None
        groups.append(group)
    return lowest["5h"], lowest["weekly"], groups


# ---------------------------------------------------------------------------------------------
# Unified credentials: ask agy itself (internal/usage/native.go)
# ---------------------------------------------------------------------------------------------

# Variables that would point agy at the real home, project or account, or change its output.
_NATIVE_STRIP = frozenset((
    "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS",
    "AGY_CLI_DISABLE_AUTO_UPDATE", "FORCE_COLOR", "CLICOLOR_FORCE", "NO_COLOR", "ANTIGRAVITY_PROJECT_ID",
    "GEMINI_DEFAULT_PROJECT", "GOOGLE_CLOUD_PROJECT", "CLOUDSDK_CORE_PROJECT", "GEMINI_API_KEY",
    "GOOGLE_APPLICATION_CREDENTIALS", "AGY_AUTH_UNIFIED", "ZORUA_AGY_UNIFIED"))


def is_unified(cred):
    return isinstance(cred, dict) and cred.get("unified") is True


def native_env(home):
    env = {k: v for k, v in os.environ.items() if k.upper() not in _NATIVE_STRIP}
    env.update({
        "HOME": home, "USERPROFILE": home,
        "APPDATA": os.path.join(home, "AppData", "Roaming"), "LOCALAPPDATA": os.path.join(home, "AppData", "Local"),
        "XDG_CONFIG_HOME": os.path.join(home, ".config"), "XDG_CACHE_HOME": os.path.join(home, ".cache"),
        "XDG_DATA_HOME": os.path.join(home, ".local", "share"),
        "XDG_STATE_HOME": os.path.join(home, ".local", "state"), "XDG_RUNTIME_DIR": "",
        # A socket that does not exist: an empty value makes D-Bus fall back to the user's session bus.
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=" + os.path.join(home, "disabled-dbus"),
        "AGY_CLI_DISABLE_AUTO_UPDATE": "1", "NO_COLOR": "1"})
    return env


def _run_native(binary, home, *args):
    """stdout of one agy command in the throwaway home. Raises AgyError timeout / unavailable /
    invalid_response; stderr is dropped (it may echo account details)."""
    try:
        p = subprocess.Popen([binary] + list(args), cwd=home, env=native_env(home), stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
    except (OSError, ValueError):
        raise AgyError("unavailable")
    try:
        out, _ = p.communicate(timeout=NATIVE_TIMEOUT)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)          # agy and anything it started
        except OSError:
            p.kill()
        try:
            p.communicate(timeout=NATIVE_WAIT)
        except subprocess.TimeoutExpired:
            pass
        raise AgyError("timeout")
    if len(out) > MAX_BODY:
        raise AgyError("invalid_response")
    if p.returncode != 0:
        raise AgyError("unavailable")
    return out.decode("utf-8", "replace")


def native_identity_matches(output, email):
    """agy login --status names the credential's account: a line "Signed in as <email> ..."."""
    email = email.strip()
    if not email:
        return False
    for line in output.split("\n"):
        line = line.strip()
        if not line.startswith("Signed in as"):
            continue
        rest = line[len("Signed in as"):]
        if not rest or rest[0] not in " \t" or not rest.split():
            continue
        if rest.split()[0].strip("<>.,;:)").lower() == email.lower():
            return True
    return False


def parse_native(payload):
    """agy usage --json -> a quota summary in the shape retrieveUserQuotaSummary returns."""
    try:
        doc = json.loads(payload)
    except ValueError:
        raise AgyError("invalid_response")
    if not isinstance(doc, dict):
        raise AgyError("invalid_response")
    command = doc.get("command") if isinstance(doc.get("command"), dict) else {}
    if doc.get("status") != "SUCCESS" or command.get("name") != "usage":
        raise AgyError("unavailable")
    data = command.get("data") if isinstance(command.get("data"), dict) else {}
    groups = []
    for g in data.get("groups") or []:
        if not isinstance(g, dict):
            continue
        buckets = []
        for b in g.get("buckets") or []:
            if not isinstance(b, dict):
                continue
            frac = b.get("remaining_fraction")
            w = _bucket_window(b.get("window"), b.get("id"))
            if not isinstance(frac, (int, float)) or isinstance(frac, bool) or not w:
                continue
            buckets.append({"bucketId": _s(b.get("id")), "displayName": _s(b.get("name")),
                            "description": _s(b.get("description")), "window": w,
                            "remainingFraction": frac, "resetTime": _s(b.get("reset_time"))})
        if buckets:
            groups.append({"displayName": _s(g.get("name")), "description": _s(g.get("description")),
                           "buckets": buckets})
    if not groups:
        raise AgyError("unavailable")
    return {"description": _s(data.get("description")), "groups": groups}


def native_plan(cred):
    """nativeSnapshot's plan: the credential's own tier, PayGo for a free GCP project account."""
    tier = _s(cred.get("user_tier"))
    plan = _TIERS.get(tier.lower()) or _s(cred.get("tier_display_name"))
    if plan.startswith("Google AI "):
        plan = plan[len("Google AI "):]
    plan = plan or tier
    if is_gcp(cred) and _s(cred.get("project_id")) and (not plan or plan.lower() == "free"):
        plan = "PayGo"
    return plan or None


def native_summary(cred):
    """Quota for a unified credential from agy itself, with the credential in a throwaway HOME
    (removed afterwards). Raises AgyError."""
    email = email_of(cred)
    if not email:
        raise AgyError("missing_auth")
    found = shutil.which(os.environ.get("AGY_AUTH_AGY_PATH", "").strip() or "agy")
    if not found:
        raise AgyError("unavailable")
    binary = os.path.abspath(found)
    try:
        home = tempfile.mkdtemp(prefix="zorua-agy-quota-")       # 0700
    except OSError:
        raise AgyError("unavailable")
    try:
        cli = os.path.join(home, ".gemini", "antigravity-cli")
        try:
            os.makedirs(cli, 0o700)
            _write_private(os.path.join(cli, "antigravity-oauth-token"), json.dumps(cred, indent=2) + "\n")
            project, auth = _s(cred.get("project_id")), _s(cred.get("auth_method")).lower()
            if auth == "gcp" or project:                         # zorua_agy.sync_settings, from empty
                _write_private(os.path.join(cli, "settings.json"), json.dumps(
                    {"gcp": {"project": project, "location": _s(cred.get("region")).lower() or "global"}},
                    indent=2) + "\n")
        except OSError:
            raise AgyError("unavailable")
        if not native_identity_matches(_run_native(binary, home, "login", "--status"), email):
            raise AgyError("auth")
        return parse_native(_run_native(binary, home, "usage", "--json"))
    finally:
        shutil.rmtree(home, ignore_errors=True)


def _write_private(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)


def agy_usage(cred, timeout=DEFAULT_TIMEOUT, now=None):
    """One agy credential -> its plan and quota. Never raises for a network or credential problem.

    Returns:
      plan                  "Free" / "Standard" / "Pro" / "Ultra" / "PayGo" / the tier name, or None
      five_hour, weekly     the lowest window of that kind over all groups, or None:
                            {window, window_seconds, remaining_percent, used_percent,
                             resets_at (epoch), reset_after_seconds, group}
      groups                [{name, description, five_hour, weekly, buckets: [{id, name, description,
                             window, remaining_fraction, remaining_percent, used_percent, reset_time,
                             resets_at, reset_after_seconds}]}]
      description           the summary's description
      credits               None: the quota summary reports no credits
      error                 None or agy-auth's short code (missing_auth, auth, refresh_failed,
                            unsupported_location, forbidden, unsupported, timeout, network,
                            invalid_response, http_<status>, unavailable)
      message, hint         fixed text for error (None without one)
      refreshed_credential  a copy of cred with a fresh access token when it was refreshed, else None
    """
    now = time.time() if now is None else now
    out = {"plan": None, "five_hour": None, "weekly": None, "groups": [], "description": "",
           "credits": None, "error": None, "message": None, "hint": None, "refreshed_credential": None}
    try:
        if not isinstance(cred, dict) or not _token(cred):
            raise AgyError("missing_auth")
        if is_unified(cred):
            out["plan"] = native_plan(cred)
            summary = native_summary(cred)
            out["five_hour"], out["weekly"], out["groups"] = _summarize(summary, now)
            out["description"] = summary["description"]
            return out
        access = _s(_token(cred).get("access_token"))
        if not access or expired(cred, now):
            new = refresh(cred, timeout, now)
            out["refreshed_credential"], cred = new, new
            access = _s(_token(new).get("access_token"))
        if not access:
            raise AgyError("missing_auth")
        project = _s(cred.get("project_id")) or default_project()
        assist = _post("loadCodeAssist", {"cloudaicompanionProject": project, "metadata": {
            "ideType": "IDE_UNSPECIFIED", "platform": "PLATFORM_UNSPECIFIED", "pluginType": "GEMINI",
            "duetProject": project}}, access, timeout)
        for t in assist.get("ineligibleTiers") or []:
            if isinstance(t, dict) and t.get("reasonCode") == "UNSUPPORTED_LOCATION":
                raise AgyError("unsupported_location")      # ADR 0006: no quota for a denied location
        out["plan"] = plan_label(assist, cred)
        summary = _post("retrieveUserQuotaSummary", {"project": project}, access, timeout)
        out["five_hour"], out["weekly"], out["groups"] = _summarize(summary, now)
        out["description"] = summary.get("description") if isinstance(summary.get("description"), str) else ""
    except AgyError as e:
        out.update(error=e.code, message=message(e.code), hint=hint(e.code, e.reason))
    return out


def live_usage(timeout=DEFAULT_TIMEOUT):
    """The current agy sign-in's quota: agy_usage of read_live_credential(), plus `source`
    ("keychain" / "file" / None) and `email`. The refreshed credential is dropped, not saved."""
    cred, source = read_live_credential()
    if cred is None:
        out = agy_usage(None, timeout)
        email = ""
    else:
        out = agy_usage(cred, timeout)
        email = email_of(cred)
    out.pop("refreshed_credential", None)
    out.update(source=source, email=email or None)
    return out
