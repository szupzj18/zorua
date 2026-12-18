"""Zorua vault: encryption for the secrets zorua itself keeps (saved agy sign-ins, their backups,
provider API keys stored in providers.json).

Format of one sealed value (a single ASCII line):

    zorua-vault:v1:<base64(nonce || ciphertext || tag)>

AES-256-GCM via the `cryptography` package; a fresh random 96-bit nonce per value, a 128-bit tag,
and associated data "zorua-vault:v1:<purpose>" (purpose: "agy-credential" or "provider-key"), so a
value sealed for one purpose does not open as another. Same layout as agy-auth's
"agy-auth-encrypted:v1:" snapshots (which use the bare prefix as associated data).

The data key is 32 random bytes, stored base64-encoded:
  * macOS: a Keychain generic password, service "zorua", account "zorua-vault.key"
    (provider names cannot contain a dot, so it never collides with a provider's own item);
  * elsewhere, or when the Keychain cannot be used: $ZORUA_CONFIG_DIR/vault.key (0600, dir 0700).
It is created on the first write and read at most once per run. Values sealed with either key
open as long as that key is still there.

Without `cryptography`, nothing is ever written in the clear instead: seal/unseal raise VaultError
with a fixed message. Plaintext written by older versions is still readable (is_sealed() says
which is which); `zorua vault migrate` seals it. Errors never contain key material or secrets.
"""
import base64
import os
import subprocess
import sys
import tempfile

PREFIX = "zorua-vault:v1:"
KEYCHAIN_SERVICE = "zorua"
KEYCHAIN_ACCOUNT = "zorua-vault.key"
KEY_FILE = "vault.key"
NONCE_BYTES = 12
TAG_BYTES = 16
PURPOSES = ("agy-credential", "provider-key")
INSTALL_HINT = "python3 -m pip install --user cryptography"
MISSING = ("the Python package 'cryptography' is needed to read or write zorua's encrypted secrets; "
           "install it with: " + INSTALL_HINT)
_ERR_KEY = "the zorua vault key is unavailable (macOS Keychain locked or denied, or vault.key missing)"
_ERR_OPEN = "cannot decrypt a zorua secret (wrong or missing vault key, or the value was altered)"
_ERR_FORMAT = "a zorua secret is not in the zorua-vault:v1 format"
_ERR_KEYFORMAT = "the zorua vault key is malformed"
_ERR_CREATE = "could not create the zorua vault key"

# None = decide by platform (macOS only); tests set True/False.
KEYCHAIN = None

_KEYS = None        # [(source, key bytes)], loaded once per run
_KC_STATE = None    # "ok", "missing", "unavailable" or "off"


class VaultError(RuntimeError):
    pass


def _aesgcm():
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        return None
    return AESGCM


def available():
    """Whether `cryptography` can be imported (nothing else is checked)."""
    return _aesgcm() is not None


def require():
    if not available():
        raise VaultError(MISSING)


def config_dir():
    return (os.environ.get("ZORUA_CONFIG_DIR") or os.environ.get("CX_CONFIG_DIR")
            or os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config"), "zorua"))


def key_file():
    return os.path.join(config_dir(), KEY_FILE)


def is_sealed(value):
    """Whether `value` (str or bytes) is a zorua-vault value (it may still fail to open)."""
    if isinstance(value, bytes):
        return value.lstrip().startswith(PREFIX.encode())
    return isinstance(value, str) and value.lstrip().startswith(PREFIX)


def _aad(purpose):
    if purpose not in PURPOSES:
        raise ValueError("unknown vault purpose")
    return (PREFIX + purpose).encode()


# ---------------------------------------------------------------- key storage

def _use_keychain():
    return sys.platform == "darwin" if KEYCHAIN is None else KEYCHAIN


def _security(args, stdin=None):
    # Never pass on stderr: security errors can echo the command they failed on.
    try:
        return subprocess.run(["security"] + args, input=stdin, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _keychain():
    """Test-only: ZORUA_TEST_KEYCHAIN_FILE points security at a throwaway keychain file."""
    path = os.environ.get("ZORUA_TEST_KEYCHAIN_FILE")
    return [path] if path else []


def _decode_key(text):
    try:
        key = base64.b64decode(text.strip(), validate=True)
    except ValueError:
        raise VaultError(_ERR_KEYFORMAT)
    if len(key) != 32:
        raise VaultError(_ERR_KEYFORMAT)
    return key


def _keychain_read():
    """-> (state, key or None). state: ok, missing (no item yet), unavailable (locked, denied, no tool)."""
    r = _security(["find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", KEYCHAIN_ACCOUNT, "-w"] + _keychain())
    if r is None:
        return "unavailable", None
    if r.returncode == 44:          # errSecItemNotFound
        return "missing", None
    if r.returncode or not r.stdout.strip():
        return "unavailable", None
    return "ok", _decode_key(r.stdout)


def _keychain_add(key):
    """Create the Keychain item (no -U: a concurrent run's key is never replaced). The key goes in
    on stdin as hex (`security -i`), never in an argv."""
    line = " ".join(["add-generic-password", "-s", KEYCHAIN_SERVICE, "-a", KEYCHAIN_ACCOUNT,
                     "-X", base64.b64encode(key).hex()]
                    + ['"%s"' % k.replace("\\", "\\\\").replace('"', '\\"') for k in _keychain()])
    r = _security(["-i"], line + "\n")
    return r is not None and r.returncode == 0


def _read_key_file():
    try:
        with open(key_file()) as f:
            return _decode_key(f.read())
    except FileNotFoundError:
        return None


def _create_key_file(key):
    """Write vault.key (0600; directory 0700) atomically; a key another run created first wins."""
    d = config_dir()
    os.makedirs(d, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix="." + KEY_FILE + ".", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(base64.b64encode(key).decode() + "\n")
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp, key_file())         # fails if it exists: never replace a key
        except FileExistsError:
            pass
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    return _read_key_file()


def _load():
    global _KEYS, _KC_STATE
    if _KEYS is None:
        keys = []
        if _use_keychain():
            _KC_STATE, k = _keychain_read()
            if k:
                keys.append(("keychain", k))
        else:
            _KC_STATE = "off"
        k = _read_key_file()
        if k:
            keys.append(("file", k))
        _KEYS = keys
    return _KEYS


def _primary():
    """The key new values are sealed with; created on first use."""
    global _KEYS
    keys = _load()
    if keys:
        return keys[0][1]
    key = os.urandom(32)
    if _KC_STATE == "missing" and _keychain_add(key):
        state, k = _keychain_read()          # a concurrent run may have added its own first
        if k:
            _KEYS = [("keychain", k)]
            return k
    try:
        k = _create_key_file(key)
    except OSError:
        raise VaultError(_ERR_CREATE)
    if not k:
        raise VaultError(_ERR_CREATE)
    _KEYS = [("file", k)]
    return k


def key_location():
    """Where the key is (or would be created) — for status output; reads the Keychain once."""
    keys = _load()
    if keys:
        return "macOS Keychain (service %s, account %s)" % (KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT) if keys[0][0] == "keychain" else key_file()
    if _KC_STATE == "missing":
        return "not created yet (will be the macOS Keychain, service %s, account %s)" % (KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)
    return "not created yet (will be %s)" % key_file()


def reset():
    """Forget the cached key (tests)."""
    global _KEYS, _KC_STATE
    _KEYS = _KC_STATE = None


# ---------------------------------------------------------------- seal / open

def seal(plaintext, purpose):
    """-> "zorua-vault:v1:..." for `plaintext` (str or bytes)."""
    aead = _aesgcm()
    if aead is None:
        raise VaultError(MISSING)
    if isinstance(plaintext, str):
        plaintext = plaintext.encode()
    nonce = os.urandom(NONCE_BYTES)
    blob = nonce + aead(_primary()).encrypt(nonce, plaintext, _aad(purpose))
    return PREFIX + base64.b64encode(blob).decode()


def unseal(value, purpose):
    """Open a sealed value (str or bytes) -> bytes. Raises VaultError (fixed messages)."""
    if isinstance(value, bytes):
        try:
            value = value.decode("ascii")
        except UnicodeDecodeError:
            raise VaultError(_ERR_FORMAT)
    value = value.strip()
    if not value.startswith(PREFIX):
        raise VaultError(_ERR_FORMAT)
    aead = _aesgcm()
    if aead is None:
        raise VaultError(MISSING)
    try:
        blob = base64.b64decode(value[len(PREFIX):], validate=True)
    except ValueError:
        raise VaultError(_ERR_FORMAT)
    if len(blob) < NONCE_BYTES + TAG_BYTES:
        raise VaultError(_ERR_FORMAT)
    keys = _load()
    if not keys:
        raise VaultError(_ERR_KEY)
    from cryptography.exceptions import InvalidTag
    for _, key in keys:
        try:
            return aead(key).decrypt(blob[:NONCE_BYTES], blob[NONCE_BYTES:], _aad(purpose))
        except InvalidTag:
            continue
    raise VaultError(_ERR_OPEN)


def reveal(value, purpose):
    """Plaintext of `value`: sealed values are opened, anything else is returned as it is.
    str in -> str out, bytes in -> bytes out."""
    if not is_sealed(value):
        return value
    out = unseal(value, purpose)
    return out if isinstance(value, bytes) else out.decode("utf-8")


def open_aes_gcm(key, nonce, sealed, aad):
    """Open a foreign AES-GCM value (agy-auth snapshots). -> bytes; VaultError on any failure."""
    aead = _aesgcm()
    if aead is None:
        raise VaultError(MISSING)
    from cryptography.exceptions import InvalidTag
    try:
        return aead(key).decrypt(nonce, sealed, aad)
    except (InvalidTag, ValueError):
        raise VaultError("encrypted snapshot failed authentication (wrong encryption.key?)")
