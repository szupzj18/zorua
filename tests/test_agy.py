"""Antigravity CLI (agy): saved sign-ins that zorua lists, switches, removes and imports from
agy-auth. Isolated HOME/config, a fake `security` (tests/fake-security) on PATH with its own
JSON store, made-up credentials and a fake urlopen. Nothing here reads the real Keychain, the
real HOME or a real agy-auth store, and nothing reaches Google."""
import base64
import contextlib
import glob
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / 'tests' / 'fixtures' / 'agy-auth'
KEY = 'gemini/antigravity'           # the fake Keychain's key for agy's item
SECRET = 'agy-token-secret-123'
sys.path.insert(0, str(ROOT))
import zorua_agy_usage as zau  # noqa: E402
import zorua_vault as zv  # noqa: E402


class Resp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def iso(secs):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() + secs))


ASSIST = {'currentTier': {'id': 'free-tier'}, 'paidTier': {'id': 'g1-pro-tier'}}
SUMMARY = {'groups': [
    {'displayName': 'Gemini', 'buckets': [
        {'bucketId': 'g5', 'window': '5h', 'remainingFraction': 0.62, 'resetTime': iso(7200)},
        {'bucketId': 'gw', 'window': 'weekly', 'remainingFraction': 0.81, 'resetTime': iso(3 * 86400)}]},
    {'displayName': 'Claude', 'buckets': [
        {'bucketId': 'c5', 'window': '5h', 'remainingFraction': 0.9, 'resetTime': iso(4000)},
        {'bucketId': 'cw', 'window': 'weekly', 'remainingFraction': 0.55, 'resetTime': iso(5 * 86400)}]}]}


def jwt(claims):
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b'=').decode()
    return enc({'alg': 'RS256'}) + '.' + enc(claims) + '.sig'


def cred(sub, email, refresh=True, expiry='2030-01-01T00:00:00Z', **extra):
    """A made-up agy credential; every token string contains SECRET-<sub>."""
    tok = {'access_token': 'SECRET-access-%s' % sub, 'expiry': expiry}
    if refresh:
        tok['refresh_token'] = 'SECRET-refresh-%s' % sub
    doc = {'auth_method': 'consumer', 'id_token': jwt({'sub': sub, 'email': email}), 'token': tok}
    doc.update(extra)
    return json.dumps(doc)


def tree_hash(d):
    h = hashlib.sha256()
    for p in sorted(Path(d).rglob('*')):
        h.update(str(p.relative_to(d)).encode())
        if p.is_file():
            h.update(p.read_bytes())
            h.update(str(stat.S_IMODE(p.stat().st_mode)).encode())
    return h.hexdigest()


# Saving, switching and importing agy accounts seal credentials: they need `cryptography`
# (CI installs it; tests/test_vault.py covers what happens without it).
NEEDS_VAULT = unittest.skipUnless(zv.available(), 'needs the cryptography package')


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = self.root / 'cfg'
        self.cfg.mkdir()
        bin_dir = self.root / 'bin'
        bin_dir.mkdir()
        shutil.copy(ROOT / 'tests' / 'fake-security', bin_dir / 'security')
        (bin_dir / 'security').chmod(0o755)
        self.kc = self.root / 'keychain.json'
        env = patch.dict(os.environ, {'HOME': str(self.root), 'ZORUA_CONFIG_DIR': str(self.cfg),
                                      'ZORUA_TEST_KEYCHAIN': str(self.kc),
                                      # no real agy on PATH either: refresh() looks there for its client
                                      'PATH': str(bin_dir) + os.pathsep + '/usr/bin:/bin'})
        env.start()
        self.addCleanup(env.stop)
        for var in ('ZORUA_FULL_EMAIL', 'ZORUA_COLOR', 'CX_COLOR', 'CODEX_HOME', 'CLAUDE_CONFIG_DIR', 'GROK_HOME',
                    'ZORUA_AUTO_GROK', 'ZORUA_EVAL_FILE', 'ZORUA_USAGE_MODE', 'ZORUA_CLAUDE_PROVIDER',
                    'ZORUA_CODEX_PROVIDER', 'ZORUA_CLAUDE_MODEL', 'ZORUA_CODEX_MODEL', 'AGY_AUTH_HOME',
                    'XDG_CONFIG_HOME', 'CX_CONFIG_DIR', 'ZORUA_TEST_KEYCHAIN_FAIL', 'ZORUA_AGY_STORAGE',
                    'AGY_AUTH_CLIENT_ID', 'AGY_AUTH_CLIENT_SECRET', 'AGY_AUTH_GCP_CLIENT_ID',
                    'AGY_AUTH_GCP_CLIENT_SECRET', 'AGY_AUTH_AGY_PATH', 'AGY_AUTH_PROJECT_ID',
                    'ANTIGRAVITY_PROJECT_ID', 'GEMINI_DEFAULT_PROJECT', 'ZORUA_AGY_UNIFIED', 'AGY_AUTH_UNIFIED'):
            os.environ.pop(var, None)
        # A double that cannot run would let the real /usr/bin/security answer instead.
        self.assertEqual(shutil.which('security'), str(bin_dir / 'security'), 'the real security must not be reachable')
        self.bin = bin_dir
        zau._client_cache.clear()
        self.replies = {':loadCodeAssist': ASSIST, ':retrieveUserQuotaSummary': SUMMARY}
        spec = importlib.util.spec_from_file_location('agy_test_core', ROOT / 'zorua_core.py')
        self.c = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.c)
        self.za = self.c.za
        kc = patch.object(self.za, 'KEYCHAIN', True)          # exercise the Keychain path on every OS
        kc.start()
        self.addCleanup(kc.stop)
        self.za.reset_keychain_account()                      # the Keychain slot is chosen once per run
        self.addCleanup(self.za.reset_keychain_account)
        vkc = patch.object(zv, 'KEYCHAIN', True)              # the vault key, too (fake Keychain)
        vkc.start()
        self.addCleanup(vkc.stop)
        zv.reset()                                            # never a key cached from another temp dir
        self.addCleanup(zv.reset)
        self.c.init_registry()
        self.c.write_tsv(self.c.ACCOUNT_FILE, [])
        self.agy_dir = self.root / '.gemini' / 'antigravity-cli'
        self.token = self.agy_dir / 'antigravity-oauth-token'
        self.store = self.cfg / 'agy'
        self.requests = []

    # ---- helpers ----------------------------------------------------------------------------

    def keychain(self):
        return json.loads(self.kc.read_text()) if self.kc.exists() else {}

    def set_keychain(self, value):
        data = self.keychain()
        if value is None:
            data.pop(KEY, None)
        else:
            data[KEY] = value
        self.kc.write_text(json.dumps(data))

    def keychain_cred(self):
        v = self.keychain().get(KEY)
        if v is None:
            return None
        self.assertTrue(v.startswith('go-keyring-base64:'), 'written the way go-keyring writes')
        return base64.b64decode(v[len('go-keyring-base64:'):]).decode()

    def sign_in(self, raw, iid=None):
        """What agy does on sign-in: Keychain item (go-keyring base64) plus the token file."""
        self.agy_dir.mkdir(parents=True, exist_ok=True)
        self.set_keychain('go-keyring-base64:' + base64.b64encode(raw.encode()).decode())
        self.token.write_text(raw)
        self.token.chmod(0o600)
        if iid:
            (self.agy_dir / 'installation_id').write_text(iid)

    def run_cmd(self, *args):
        def urlopen(req, timeout=None):
            self.requests.append(req)
            for suffix, body in self.replies.items():
                if req.full_url.endswith(suffix):
                    if callable(body):              # a reply that depends on the request (its token)
                        body = body(req)
                    if isinstance(body, Exception):
                        raise body
                    return Resp(json.dumps(body).encode())
            raise AssertionError('unexpected request')
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), \
                patch.object(self.c.urllib.request, 'urlopen', side_effect=urlopen):
            rc = self.c.main(list(args))
        self.assertNotIn('SECRET', out.getvalue(), 'tokens must never be printed')
        return rc, out.getvalue()

    def ok(self, *args):
        rc, out = self.run_cmd(*args)
        self.assertEqual(rc, 0, out)
        return out

    def rows(self, out):
        return [l.split() for l in out.splitlines() if l.startswith((' ● ', '   ')) and '@' in l
                or '(not signed in)' in l]

    def registry(self):
        return json.loads((self.store / 'registry.json').read_text())

    def backups(self, kind):
        return sorted(glob.glob(str(self.store / 'backups' / (kind + '-*.json'))))

    def saved(self, path):
        """A credential file zorua wrote: sealed by the vault (never plaintext) -> its plaintext."""
        data = Path(path).read_bytes()
        self.assertTrue(data.startswith(zv.PREFIX.encode()), 'credentials are stored encrypted')
        self.assertNotIn(b'SECRET', data)
        return zv.unseal(data, 'agy-credential').decode()


class Format(Base):
    """Credential format, account ids and the Keychain encoding, against agy-auth's own output."""

    def test_ids_match_agy_auth(self):
        reg = json.loads((FIXTURES / 'store' / 'registry.json').read_text())
        self.assertEqual(len(reg['accounts']), 3)
        for a in reg['accounts']:
            doc = self.za.parse((FIXTURES / 'plain' / (a['id'] + '.json')).read_text())
            self.assertEqual(self.za.account_id(doc), a['id'])
            self.assertEqual(self.za.fingerprint(doc), a['fingerprint'])
            self.assertEqual(self.za.email_of(doc), a['email'])
            self.assertEqual(self.za.subject_of(doc), a.get('sub', ''))

    @NEEDS_VAULT
    def test_aes_gcm_matches_the_standard_vector(self):
        # McGrew & Viega, GCM spec test case 16 (AES-256, 60-byte plaintext, AAD), through cryptography.
        k = bytes.fromhex('feffe9928665731c6d6a8f9467308308feffe9928665731c6d6a8f9467308308')
        iv = bytes.fromhex('cafebabefacedbaddecaf888')
        aad = bytes.fromhex('feedfacedeadbeeffeedfacedeadbeefabaddad2')
        pt = bytes.fromhex('d9313225f88406e5a55909c5aff5269a86a7a9531534f7da2e4c303d8a318a721c3c0c95956809532fcf0e24'
                           '49a6b525b16aedf5aa0de657ba637b39')
        ct = bytes.fromhex('522dc1f099567d07f47f37a32a84427d643a8cdcbfe5c0c97598a2bd2555d1aa8cb08e48590dbb3da7b08b10'
                           '56828838c5f61e6393ba7a0abcc9f662')
        tag = bytes.fromhex('76fc6ece0f4e1768cddf8853bb2d551b')
        self.assertEqual(zv.open_aes_gcm(k, iv, ct + tag, aad), pt)
        with self.assertRaises(zv.VaultError):
            zv.open_aes_gcm(k, iv, ct + bytes([tag[0] ^ 1]) + tag[1:], aad)
        self.assertFalse(hasattr(self.za, 'aes_gcm_decrypt'), 'no hand-written AES left')

    def test_go_keyring_encodings_are_read(self):
        raw = cred('1', 'a@example.com')
        self.agy_dir.mkdir(parents=True)
        for stored in ('go-keyring-base64:' + base64.b64encode(raw.encode()).decode(),
                       'go-keyring-encoded:' + raw.encode().hex(), raw):
            self.set_keychain(stored)
            got = self.za.read_live()
            self.assertEqual(got[0], raw)
            self.assertEqual(got[2], 'keychain')

    def test_keychain_first_then_the_file(self):
        a, b = cred('1', 'a@example.com'), cred('2', 'b@example.com')
        self.sign_in(a)
        self.token.write_text(b)
        self.assertEqual(self.za.read_live()[0], a)
        self.set_keychain('not a credential')            # an invalid Keychain item falls back to the file
        self.assertEqual(self.za.read_live()[:3:2], (b, 'file'))
        self.set_keychain(None)
        self.assertEqual(self.za.read_live()[0], b)
        with patch.dict(os.environ, {'ZORUA_TEST_KEYCHAIN_FAIL': '1'}):
            warnings = []
            self.assertEqual(self.za.read_live(warnings)[0], b)
            self.assertTrue(warnings)

    def test_keychain_write_uses_stdin_in_go_keyring_format(self):
        raw = cred('1', 'a@example.com')
        line = self.za.keychain_line(raw)
        self.assertTrue(line.startswith('add-generic-password -U -s gemini -a antigravity -w go-keyring-base64:'))
        self.assertTrue(line.endswith('\n'))
        self.assertNotIn('SECRET', line)                  # base64, so never in plain text on the command line
        calls = []
        real = self.za.subprocess.run

        def spy(argv, **kw):
            calls.append((argv, kw.get('input')))
            return real(argv, **kw)
        with patch.object(self.za.subprocess, 'run', spy):
            self.za.keychain_write(raw)
        self.assertEqual(calls[0][0], ['security', '-i'])
        self.assertEqual(calls[0][1], line)
        self.assertEqual(self.keychain_cred(), raw)
        with self.assertRaises(self.za.AgyError):
            self.za.keychain_line('{"token":{"access_token":"%s"}}' % ('x' * 4000))

    def test_parse_validates_and_keeps_unknown_fields(self):
        for bad in ('', 'null', '[]', '{"token":{}}', '{"token":"x"}', '{"token":{"access_token":1}}', 'nope'):
            with self.assertRaises(self.za.AgyError, msg=bad):
                self.za.parse(bad)
        raw = (FIXTURES / 'plain' / 'acct_4aa6892909.json').read_text()
        self.assertIn('future_field', self.za.parse(raw))


@NEEDS_VAULT
class Commands(Base):
    def test_add_saves_the_sign_in_privately(self):
        raw = cred('1', 'dana@example.com', extra_field={'kept': True})
        self.sign_in(raw)
        out = self.ok('add', '--agy', 'dana')
        self.assertIn('added agy account: dana', out)
        aid = self.za.account_id(json.loads(raw))
        self.assertIn(aid, out)
        snap = self.store / 'accounts' / (aid + '.json')
        self.assertEqual(self.saved(snap), raw)            # byte for byte, unknown fields included
        for d in (self.store, self.store / 'accounts'):
            self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700)
        for f in self.store.rglob('*'):
            if f.is_file():
                self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600, f)
            self.assertFalse(f.name.endswith('.tmp'), 'no temp files left behind')
        reg = self.registry()
        self.assertEqual(reg['active'], aid)
        self.assertEqual([(a['id'], a['name'], a['email']) for a in reg['accounts']], [(aid, 'dana', 'dana@example.com')])
        self.assertIn('dana', self.c.all_names())
        self.assertEqual(self.c.kind_of('dana'), 'agy')
        self.assertIn('updated agy account: dana', self.ok('add', '--agy', 'dana'))

    def test_add_refuses_conflicting_names(self):
        self.sign_in(cred('1', 'dana@example.com'))
        self.ok('add', '--agy', 'dana')
        rc, out = self.run_cmd('add', '--agy', 'other')
        self.assertEqual(rc, 1)
        self.assertIn("already saved as 'dana'", out)
        self.sign_in(cred('2', 'erin@example.com'))
        rc, out = self.run_cmd('add', '--agy', 'dana')
        self.assertEqual(rc, 1)
        self.assertIn('already names another agy account', out)
        self.c.write_tsv(self.c.ACCOUNT_FILE, [('work', str(self.root / '.codex-work'))])
        rc, out = self.run_cmd('add', '--agy', 'work')
        self.assertEqual(rc, 1)
        self.assertIn("'work' already exists (codex)", out)
        rc, out = self.run_cmd('add', '--agy', 'x', '--grok')
        self.assertEqual(rc, 1)
        self.assertEqual(len(self.registry()['accounts']), 1)

    def test_add_without_a_sign_in(self):
        rc, out = self.run_cmd('add', '--agy', 'dana')
        self.assertEqual(rc, 1)
        self.assertIn('agy is not signed in', out)
        self.assertFalse((self.store / 'registry.json').exists())

    def test_ls_marks_the_live_account_and_an_unsaved_sign_in(self):
        self.sign_in(cred('1', 'dana@example.com'))
        self.ok('add', '--agy', 'dana')
        self.sign_in(cred('2', 'erin@example.com'))
        out = self.ok('ls')
        self.assertEqual(self.rows(out), [['dana', 'd***a@example.com', '–'], ['●', '(unsaved)', 'e***n@example.com', '–']])
        self.assertIn('save it with  zorua add --agy <name>', out)
        self.ok('add', '--agy', 'erin')
        out = self.ok('ls')
        self.assertEqual(self.rows(out), [['●', 'erin', 'e***n@example.com', '–'], ['dana', 'd***a@example.com', '–']])
        self.assertIn("agy: ● is agy's sign-in for every shell; zorua use <name> switches it", out)
        self.assertNotIn('Antigravity', out)        # headings only when more than one agent is listed
        self.c.write_tsv(self.c.ACCOUNT_FILE, [('default', str(self.root / '.codex'))])
        out = self.ok('ls')
        self.assertIn(' Codex\n', out)
        self.assertIn(' Antigravity\n', out)

    def test_signed_out_and_unreadable(self):
        self.agy_dir.mkdir(parents=True)
        self.assertEqual(self.rows(self.ok('ls')), [['agy', '(not', 'signed', 'in)', '–']])
        self.assertIn('sign in with agy, then save the sign-in', self.ok('ls'))
        self.token.write_text('not json at all')
        self.assertEqual(self.rows(self.ok('ls')), [['agy', '(not', 'signed', 'in)', '–']])

    def test_use_switches_keychain_file_installation_id_and_settings(self):
        a = cred('1', 'dana@example.com')
        b = json.dumps({'auth_method': 'gcp', 'project_id': 'My-Proj', 'region': 'us',
                        'id_token': jwt({'sub': '2', 'email': 'erin@example.com'}),
                        'token': {'access_token': 'SECRET-a2', 'refresh_token': 'SECRET-r2'}})
        iid_a = '0f1e2d3c-4b5a-4968-8776-a5b4c3d2e1f0'
        self.sign_in(a, iid=iid_a)
        self.ok('add', '--agy', 'dana')
        self.sign_in(b)
        self.ok('add', '--agy', 'erin')
        iid_b = (self.agy_dir / 'installation_id').read_text()
        self.assertNotEqual(iid_b, iid_a)                    # erin got its own installation id
        settings = self.agy_dir / 'settings.json'
        settings.write_text(json.dumps({'theme': 'dark'}))

        out = self.ok('use', 'dana')
        self.assertIn('agy (all shells) -> account: dana', out)
        self.assertIn('restart running agy', out)
        self.assertEqual(self.keychain_cred(), a)
        self.assertEqual(self.token.read_text(), a)
        self.assertEqual(stat.S_IMODE(self.token.stat().st_mode), 0o600)
        self.assertEqual((self.agy_dir / 'installation_id').read_text(), iid_a)
        self.assertEqual(json.loads(settings.read_text()), {'theme': 'dark'})
        self.assertEqual([self.saved(p) for p in self.backups('active')], [b])   # erin's sign-in, before overwrite
        self.assertEqual(self.registry()['active'], self.za.account_id(json.loads(a)))

        self.ok('use', 'erin')
        self.assertEqual(self.keychain_cred(), b)
        self.assertEqual((self.agy_dir / 'installation_id').read_text(), iid_b)
        self.assertEqual(json.loads(settings.read_text()), {'theme': 'dark', 'gcp': {'project': 'My-Proj', 'location': 'us'}})
        self.ok('use', 'dana')
        self.assertEqual(json.loads(settings.read_text()), {'theme': 'dark'})
        self.assertEqual(self.rows(self.ok('ls'))[0], ['●', 'dana', 'd***a@example.com', '–'])

    def test_use_refuses_a_dead_credential_and_changes_nothing(self):
        self.sign_in(cred('1', 'dana@example.com', refresh=False, expiry='2020-01-01T00:00:00Z'))
        self.ok('add', '--agy', 'dana')
        live = cred('2', 'erin@example.com')
        self.sign_in(live)
        self.ok('add', '--agy', 'erin')
        rc, out = self.run_cmd('use', 'dana')
        self.assertEqual(rc, 1)
        self.assertIn('has expired and cannot refresh', out)
        self.assertEqual(self.keychain_cred(), live)
        self.assertEqual(self.token.read_text(), live)

    def test_use_without_a_working_keychain_still_writes_the_file(self):
        self.sign_in(cred('1', 'dana@example.com'))
        self.ok('add', '--agy', 'dana')
        b = cred('2', 'erin@example.com')
        self.sign_in(b)
        self.ok('add', '--agy', 'erin')
        with patch.object(self.za, 'keychain_write', side_effect=self.za.AgyError('macOS Keychain write failed')):
            out = self.ok('use', 'dana')
        self.assertIn('macOS Keychain write failed', out)
        self.assertIn('removed the old Keychain item', out)
        self.assertIsNone(self.keychain().get(KEY))     # a stale item would win over the file
        self.assertEqual(self.za.read_live()[2], 'file')
        self.assertEqual(self.rows(self.ok('ls'))[0][:2], ['●', 'dana'])

    def test_rm_deletes_the_copy_and_keeps_the_live_sign_in(self):
        live = cred('1', 'dana@example.com')
        self.sign_in(live)
        self.ok('add', '--agy', 'dana')
        self.ok('tag', 'dana', '+x')
        aid = self.za.account_id(json.loads(live))
        out = self.ok('rm', 'dana')
        self.assertIn('removed agy account: dana', out)
        self.assertIn('agy is still signed in to it', out)
        self.assertFalse((self.store / 'accounts' / (aid + '.json')).exists())
        self.assertFalse((self.store / 'accounts' / (aid + '.installation_id')).exists())
        self.assertEqual(self.registry()['accounts'], [])
        self.assertNotIn('active', self.registry())
        self.assertNotIn('dana', self.c.load_tags())
        self.assertEqual(self.keychain_cred(), live)
        self.assertEqual(self.token.read_text(), live)
        self.assertIn('(unsaved)', self.ok('ls'))
        self.assertTrue(self.backups('registry'))

    def test_login_bind_and_one_shot_are_refused(self):
        self.sign_in(cred('1', 'dana@example.com'))
        self.ok('add', '--agy', 'dana')
        for args, msg in ((('login', 'dana'), 'agy signs in inside agy'), (('bind', 'dana'), 'cannot follow a directory'),
                          (('dana', 'chat'), 'zorua use dana, then run agy')):
            rc, out = self.run_cmd(*args)
            self.assertEqual(rc, 1, args)
            self.assertIn(msg, out)
        rc, out = self.run_cmd('use', 'dana:model')
        self.assertEqual(rc, 1)

    def test_json_lists_agy_accounts(self):
        self.sign_in(cred('1', 'dana@example.com'))
        self.ok('add', '--agy', 'dana')
        self.sign_in(cred('2', 'erin@example.com'))
        doc = json.loads(self.ok('ls', '--json'))
        agy = [a for a in doc['accounts'] if a['agent'] == 'agy']
        self.assertEqual([(a['name'], a['email'], a['current'], a['home'], a['plan'], a['usage']['windows'])
                          for a in agy], [('dana', 'd***a@example.com', False, None, None, [])])
        self.assertEqual({k: doc['agy'][k] for k in ('live', 'error', 'unsaved', 'usage')},
                         {'live': 'unsaved', 'error': None, 'usage': None,
                          'unsaved': {'id': self.za.account_id(json.loads(cred('2', 'e'))), 'email': 'e***n@example.com'}})
        self.assertIn('erin@example.com', self.ok('ls', '--json', '--full'))

    def test_list_accounts_and_load_snapshot_interface(self):
        raw = cred('1', 'dana@example.com')
        self.sign_in(raw)
        self.ok('add', '--agy', 'dana')
        accts = self.za.list_accounts()
        self.assertEqual(len(accts), 1)
        self.assertEqual({k: accts[0][k] for k in ('name', 'email', 'current')},
                         {'name': 'dana', 'email': 'dana@example.com', 'current': True})
        self.assertEqual(self.za.load_snapshot(accts[0]['id']), json.loads(raw))
        self.assertEqual(self.za.load_snapshot('dana'), json.loads(raw))
        with self.assertRaises(self.za.AgyError):
            self.za.load_snapshot('nobody')

    def test_backups_keep_five_and_skip_duplicates(self):
        for i in range(7):
            self.za.backup('active', b'{"n": %d}' % i)
        self.za.backup('active', b'{"n": 6}')
        files = self.backups('active')
        self.assertEqual(len(files), 5)
        self.assertEqual(sorted(self.saved(p).encode() for p in files), [b'{"n": %d}' % i for i in range(2, 7)])
        for p in files:
            self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
        self.assertEqual(self.backups('registry'), [])

    def test_help_describes_agy_accounts(self):
        out = self.ok('help')
        for s in ('agy (Antigravity CLI)', 'zorua add --agy <name>', 'zorua import agy-auth'):
            self.assertIn(s, out)
        self.assertNotIn('never switches it', out)

    def test_without_agy_nothing_changes_and_the_keychain_is_not_touched(self):
        self.c.write_tsv(self.c.ACCOUNT_FILE, [('default', str(self.root / '.codex'))])
        with patch.object(self.za, '_security', side_effect=AssertionError('Keychain touched without agy')):
            for cmd in (('ls',), ('usage',), ('ls', '-v'), ('ls', '--json'), ('names',)):
                out = self.ok(*cmd)
                self.assertNotIn('agy', out)
                self.assertNotIn('Antigravity', out)
            self.assertNotIn('agy', json.loads(self.ok('ls', '--json')))
        self.assertFalse(self.store.exists())



SUMMARY_FREE = {'groups': [
    {'displayName': 'Gemini', 'buckets': [
        {'bucketId': 'g5', 'window': '5h', 'remainingFraction': 0.2, 'resetTime': iso(3600)},
        {'bucketId': 'gw', 'window': 'weekly', 'remainingFraction': 0.9, 'resetTime': iso(6 * 86400)}]}]}


@NEEDS_VAULT
class SavedUsage(Base):
    """Saved agy accounts: usage reads each saved copy's plan and quota, read-only, a few at a time
    and within one overall deadline (as agy-auth's usage)."""

    def setUp(self):
        super().setUp()
        # dana's token gets the Pro reply, every other one a Free plan with its own windows
        self.replies = {':loadCodeAssist': lambda r: ASSIST if self.bearer(r) == 'SECRET-access-1' else {'currentTier': {'id': 'free-tier'}},
                        ':retrieveUserQuotaSummary': lambda r: SUMMARY if self.bearer(r) == 'SECRET-access-1' else SUMMARY_FREE}

    def bearer(self, req):
        return req.get_header('Authorization')[len('Bearer '):]

    def save(self, sub, name, **kw):
        raw = cred(sub, name + '@example.com', **kw)
        self.sign_in(raw)
        self.ok('add', '--agy', name)
        return raw

    def urows(self, out, *names):
        return [l.split() for l in out.splitlines() if l.split()[:2] and (l.split()[0] in names or l.split()[1] in names)]

    def test_usage_reads_every_saved_account(self):
        self.save('1', 'dana')
        self.save('2', 'erin')
        out = self.ok('usage')
        self.assertRegex(out, r'NAME +PLAN +5H +7D +RESET')
        self.assertEqual(self.urows(out, 'dana', 'erin'), [
            ['●', 'erin', 'Free', '▓▓▓▓▓░', '80%', '▓░░░░░', '10%', '5d23h'],     # ● = agy's current sign-in
            ['dana', 'Pro', '▓▓▓░░░', '38%', '▓▓▓░░░', '45%', '4d23h']])
        self.assertEqual(sorted({self.bearer(r) for r in self.requests}), ['SECRET-access-1', 'SECRET-access-2'])
        self.assertEqual(len(self.requests), 4)
        out = self.ok('usage', '-r')
        self.assertRegex(out, r'NAME +PLAN +5H LEFT +7D LEFT +RESET')
        self.assertEqual(self.urows(out, 'dana', 'erin'), [
            ['●', 'erin', 'Free', '▓▓░░░░', '20%', '▓▓▓▓▓▓', '90%', '5d23h'],
            ['dana', 'Pro', '▓▓▓▓░░', '62%', '▓▓▓▓░░', '55%', '4d23h']])
        self.requests.clear()
        self.ok('ls')
        self.ok('ls', '--json')
        self.assertEqual(self.requests, [], 'ls never reads quota')

    def test_usage_verbose_and_json(self):
        self.save('1', 'dana')
        self.save('2', 'erin')
        out = self.ok('usage', '-v')
        dana = out[out.index(' dana '):]
        self.assertRegex(dana, r'^ dana +d\*\*\*a@example\.com +Pro')
        self.assertRegex(dana, r'5h +▓+░+ +38% +resets in 1h59m')
        self.assertIn('Gemini: 5h 38%  7d 19%', dana)
        self.assertRegex(out, r'● erin +e\*\*\*n@example\.com +Free')
        self.assertIn('Gemini: 5h 80%  7d 10%', out)
        self.assertNotIn('usage not available', out)
        doc = json.loads(self.ok('usage', '--json'))
        agy = {a['name']: a for a in doc['accounts'] if a['agent'] == 'agy'}
        self.assertEqual({n: (a['current'], a['plan'], a['usage']['error']) for n, a in agy.items()},
                         {'dana': (False, 'Pro', None), 'erin': (True, 'Free', None)})
        self.assertEqual([(w['window_seconds'], w['used_percent'], w['remaining_percent'], w['group'])
                          for w in agy['dana']['usage']['windows']], [(18000, 38, 62, 'Gemini'), (604800, 45, 55, 'Claude')])
        self.assertEqual([g['name'] for g in agy['dana']['usage']['groups']], ['Gemini', 'Claude'])
        self.assertIsNone(doc['agy']['usage'])                  # the one-row reader is only for no saved account

    def test_an_unsaved_sign_in_is_read_too(self):
        self.save('1', 'dana')
        self.sign_in(cred('2', 'erin@example.com'))
        out = self.ok('usage')
        self.assertEqual(self.urows(out, 'dana', '(unsaved)'), [
            ['dana', 'Pro', '▓▓▓░░░', '38%', '▓▓▓░░░', '45%', '4d23h'],
            ['●', '(unsaved)', 'Free', '▓▓▓▓▓░', '80%', '▓░░░░░', '10%', '5d23h']])
        un = json.loads(self.ok('usage', '--json'))['agy']['unsaved']
        self.assertEqual((un['email'], un['plan'], un['usage']['windows'][0]['used_percent']), ('e***n@example.com', 'Free', 80))

    def test_a_refreshed_token_is_never_saved(self):
        # agy-auth's usage refreshes an expired token in memory only; so does zorua.
        old = self.save('1', 'dana', expiry='2020-01-01T00:00:00Z')
        self.replies['oauth2.googleapis.com/token'] = {'access_token': 'SECRET-access-1', 'expires_in': 3600}
        env = patch.dict(os.environ, {'AGY_AUTH_CLIENT_ID': 'test-client.apps.googleusercontent.com',
                                      'AGY_AUTH_CLIENT_SECRET': 'test-client-secret'})
        env.start()
        self.addCleanup(env.stop)
        before = (tree_hash(self.store), tree_hash(self.agy_dir), self.kc.read_bytes())
        for _ in range(2):
            out = self.ok('usage')
            self.assertEqual(self.urows(out, 'dana')[0], ['●', 'dana', 'Pro', '▓▓▓░░░', '38%', '▓▓▓░░░', '45%', '4d23h'])
        self.assertEqual([r.full_url for r in self.requests].count('https://oauth2.googleapis.com/token'), 2)
        self.assertEqual((tree_hash(self.store), tree_hash(self.agy_dir), self.kc.read_bytes()), before)
        self.assertEqual(self.za.load_snapshot('dana'), json.loads(old))
        self.assertEqual(self.token.read_text(), old)

    def test_a_missing_saved_copy_is_an_error_row(self):
        raw = self.save('1', 'dana')
        self.save('2', 'erin')
        (self.store / 'accounts' / (self.za.account_id(json.loads(raw)) + '.json')).unlink()
        out = self.ok('usage')
        self.assertEqual(self.urows(out, 'dana')[0][:4], ['dana', '–', 'saved', 'credential'])
        self.assertEqual(self.urows(out, 'erin')[0][2], 'Free')
        dana = [a for a in json.loads(self.ok('usage', '--json'))['accounts'] if a['name'] == 'dana'][0]
        self.assertEqual((dana['plan'], dana['usage']['error'], dana['usage']['windows']), (None, 'missing_auth', []))

    def test_at_most_four_at_a_time(self):
        for i, n in enumerate(('ann', 'bob', 'cat', 'dan', 'eve', 'fay')):
            self.save(str(i + 3), n)
        busy, peak, lock = [0], [0], __import__('threading').Lock()

        def slow(req):
            with lock:
                busy[0] += 1
                peak[0] = max(peak[0], busy[0])
            time.sleep(0.05)
            with lock:
                busy[0] -= 1
            return SUMMARY_FREE
        self.replies[':retrieveUserQuotaSummary'] = slow
        out = self.ok('usage')
        self.assertEqual(len([r for r in self.urows(out, 'ann', 'bob', 'cat', 'dan', 'eve', 'fay') if '80%' in r]), 6)
        self.assertLessEqual(peak[0], 4)
        self.assertGreater(peak[0], 1)

    def test_the_overall_deadline_caps_the_wait(self):
        self.save('1', 'dana')
        self.save('2', 'erin')
        gate = __import__('threading').Event()
        self.addCleanup(gate.set)
        stuck = self.replies[':loadCodeAssist']

        def hang(req):                      # erin's request never answers before the deadline
            if self.bearer(req) != 'SECRET-access-2':
                return stuck(req)
            gate.wait(10)
            import socket
            return socket.timeout()
        self.replies[':loadCodeAssist'] = hang
        with patch.object(self.c, 'AGY_USAGE_DEADLINE', 0.5):
            t = time.monotonic()
            out = self.ok('usage')
            self.assertLess(time.monotonic() - t, 3)
        self.assertEqual(self.urows(out, 'erin')[0], ['●', 'erin', '–'] + 'quota request timed out (check the network or proxy)'.split())
        self.assertEqual(self.urows(out, 'dana')[0][1:3], ['Pro', '▓▓▓░░░'])
        gate.set()


class LiveUsage(Base):
    """No saved agy account: usage reads the current sign-in's quota for one "agy" row
    (the szupzj18/agy-usage behaviour, kept)."""

    def install(self, signed=True):
        self.agy_dir.mkdir(parents=True)
        if signed:
            self.token.write_text(json.dumps({'auth_method': 'oauth', 'id_token': SECRET, 'token': {'access_token': SECRET}}))
            self.token.chmod(0o600)

    def arows(self, out):
        return [l for l in out.splitlines() if l.strip().startswith('agy ')]

    def test_ls_sends_no_request_and_skips_the_usage_reader(self):
        # ls reads the sign-in locally to mark ● (zorua_agy), but never the usage reader or Google.
        self.install()
        with patch.object(zau, 'read_keychain', side_effect=AssertionError('ls must not read the Keychain for usage')):
            for cmd in (('ls',), ('ls', '-v'), ('ls', '--json')):
                rc, out = self.run_cmd(*cmd)
                self.assertEqual(rc, 0)
                self.assertNotIn(SECRET, out)
        self.assertEqual(self.requests, [])

    def test_usage_shows_plan_and_the_lowest_windows(self):
        self.install()
        rc, out = self.run_cmd('usage')
        self.assertEqual(rc, 0)
        self.assertRegex(out, r'NAME +PLAN +5H +7D +RESET')
        # 5h: Gemini has 62% left (38% used); 7d: Claude has 55% left (45% used); reset of that 7d window.
        self.assertEqual([r.split() for r in self.arows(out)], [['agy', 'Pro', '▓▓▓░░░', '38%', '▓▓▓░░░', '45%', '4d23h']])
        rc, out = self.run_cmd('usage', '--remaining')
        self.assertRegex(out, r'NAME +PLAN +5H LEFT +7D LEFT +RESET')
        self.assertEqual([r.split() for r in self.arows(out)], [['agy', 'Pro', '▓▓▓▓░░', '62%', '▓▓▓▓░░', '55%', '4d23h']])
        self.assertNotIn(SECRET, out)
        req = self.requests[0]
        self.assertEqual(req.full_url, 'https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist')
        self.assertEqual(req.get_header('Authorization'), 'Bearer ' + SECRET)
        self.assertTrue(req.get_header('User-agent').startswith('antigravity/cli/1.4.5 (zorua/'))
        self.assertEqual(json.loads(self.requests[1].data), {'project': 'default-cli-project'})

    def test_usage_verbose_shows_windows_and_groups(self):
        self.install()
        rc, out = self.run_cmd('usage', '-v')
        self.assertEqual(rc, 0)
        self.assertIn('~/.gemini/antigravity-cli', out)
        self.assertRegex(out, r'agy +\(current sign-in\) +Pro')
        self.assertRegex(out, r'5h +▓+░+ +38% +resets in 1h59m')
        self.assertRegex(out, r'7d +▓+░+ +45% +resets in 4d23h')
        self.assertIn('Gemini: 5h 38%  7d 19%', out)
        self.assertIn('Claude: 5h 10%  7d 45%', out)
        _, out = self.run_cmd('usage', '-v', '-r')
        self.assertIn('Gemini: 5h 62% left  7d 81% left', out)

    def test_usage_json(self):
        self.install()
        rc, out = self.run_cmd('usage', '--json')
        self.assertEqual(rc, 0)
        a = json.loads(out)['agy']
        self.assertEqual((a['state'], a['plan'], a['source'], a['email']), ('ok', 'Pro', 'file', None))
        self.assertEqual([(w['window_seconds'], w['used_percent'], w['remaining_percent'], w['group'])
                          for w in a['usage']['windows']], [(18000, 38, 62, 'Gemini'), (604800, 45, 55, 'Claude')])
        self.assertEqual([g['name'] for g in a['usage']['groups']], ['Gemini', 'Claude'])
        self.assertIsNone(a['usage']['error'])
        self.assertNotIn(SECRET, out)
        a = json.loads(self.run_cmd('ls', '--json')[1])['agy']
        self.assertEqual((a['state'], a['usage']), ('ok', None))

    def test_usage_errors_are_fixed_text(self):
        self.install()
        import urllib.error
        self.replies[':loadCodeAssist'] = urllib.error.HTTPError('u', 401, 'no', {}, io.BytesIO(SECRET.encode()))
        _, out = self.run_cmd('usage')
        self.assertEqual(self.arows(out)[0].split(), ['agy', '–'] + 'agy sign-in was rejected (sign in again with agy)'.split())
        _, out = self.run_cmd('usage', '-v')
        self.assertIn('agy sign-in was rejected (sign in again with agy)', out)
        self.assertNotIn('%', out.split('Antigravity')[-1])
        a = json.loads(self.run_cmd('usage', '--json')[1])['agy']['usage']
        self.assertEqual((a['error'], a['windows']), ('auth', []))
        self.assertNotIn(SECRET, out)

    def test_usage_prefers_the_keychain(self):
        self.install(signed=False)
        c = {'auth_method': 'consumer', 'id_token_email': 'kc.user@example.com',
             'token': {'access_token': 'from-keychain', 'expiry': iso(3600)}}
        self.set_keychain(json.dumps(c))
        if sys.platform != 'darwin':
            self.skipTest('the Keychain is read on macOS only')
        _, out = self.run_cmd('usage', '-v')
        self.assertRegex(out, r'agy +kc\S*@example\.com +Pro')
        self.assertNotIn('kc.user@example.com', out)                 # masked like every other address
        self.assertEqual(self.requests[0].get_header('Authorization'), 'Bearer from-keychain')
        self.assertEqual(json.loads(self.run_cmd('usage', '--json')[1])['agy']['source'], 'keychain')

    def test_usage_signed_out(self):
        self.install(signed=False)
        _, out = self.run_cmd('usage')
        self.assertEqual([r.split() for r in self.arows(out)], [['agy', '–', '(not', 'signed', 'in)']])
        self.assertEqual(self.requests, [])


@NEEDS_VAULT
class Import(Base):
    def setUp(self):
        super().setUp()
        self.src = self.root / 'agy-auth'
        shutil.copytree(FIXTURES / 'store', self.src)
        self.before = tree_hash(self.src)

    def tearDown(self):
        self.assertEqual(tree_hash(self.src), self.before, 'the agy-auth store must never change')

    def test_dry_run_writes_nothing(self):
        out = self.ok('import', 'agy-auth', '--from', str(self.src), '--dry-run')
        self.assertIn('dry run', out)
        self.assertEqual([l.split()[:2] for l in out.splitlines()[1:]],
                         [['added', 'alice'], ['added', 'work'], ['added', 'carol']])
        self.assertFalse(self.store.exists())

    def test_import_decrypts_and_keeps_ids(self):
        self.c.write_tsv(self.c.ACCOUNT_FILE, [('carol', str(self.root / '.codex-carol'))])
        out = self.ok('import', 'agy-auth', '--from', str(self.src))
        self.assertIn('imported from agy-auth', out)
        self.assertIn('ca***l@example.com [My-Proj]', out)
        reg = self.registry()
        self.assertEqual(sorted((a['id'], a['name']) for a in reg['accounts']),
                         [('acct_07d8af71da', 'carol-2'), ('acct_4aa6892909', 'alice'), ('acct_adb2d2f7f0', 'work')])
        for a in reg['accounts']:
            self.assertEqual(self.saved(self.store / 'accounts' / (a['id'] + '.json')).encode(),
                             (FIXTURES / 'plain' / (a['id'] + '.json')).read_bytes())
        self.assertEqual((self.store / 'accounts' / 'acct_4aa6892909.installation_id').read_text(),
                         '0f1e2d3c-4b5a-4968-8776-a5b4c3d2e1f0')
        self.assertNotIn('active', reg)                 # importing does not change agy's sign-in
        self.assertFalse(self.token.exists())
        self.assertIsNone(self.keychain().get(KEY))
        self.assertIn('alias', [k for a in reg['accounts'] if a['name'] == 'alice' for k in a])

        out = self.ok('import', 'agy-auth', '--from', str(self.src))   # again: nothing new
        self.assertEqual([l.split()[:2] for l in out.splitlines()[1:4]],
                         [['updated', 'alice'], ['updated', 'work'], ['updated', 'carol-2']])
        self.assertEqual(len(self.registry()['accounts']), 3)

        out = self.ok('use', 'carol-2')
        self.assertEqual(self.token.read_bytes(), (FIXTURES / 'plain' / 'acct_07d8af71da.json').read_bytes())
        self.assertEqual(json.loads((self.agy_dir / 'settings.json').read_text()),
                         {'gcp': {'project': 'My-Proj', 'location': 'us'}})
        out = self.ok('use', 'work')
        self.assertIn('access token expired; agy refreshes it on next start', out)

    def test_found_through_agy_auth_home_and_errors(self):
        with patch.dict(os.environ, {'AGY_AUTH_HOME': str(self.src)}):
            self.assertIn('added    alice', self.ok('import', 'agy-auth', '--dry-run'))
        for d in self.za.agy_auth_dirs():
            self.assertTrue(d.startswith(str(self.root)), d)       # never the real HOME
        rc, out = self.run_cmd('import', 'agy-auth')
        self.assertEqual(rc, 1)
        self.assertIn('no agy-auth store found', out)
        rc, out = self.run_cmd('import', 'elsewhere')
        self.assertEqual(rc, 1)
        self.assertIn('usage: zorua import agy-auth', out)

    def test_bad_snapshots_are_skipped(self):
        bad = self.root / 'bad'
        shutil.copytree(self.src, bad)
        (bad / 'encryption.key').write_text(base64.b64encode(b'\0' * 32).decode())
        rc, out = self.run_cmd('import', 'agy-auth', '--from', str(bad))
        self.assertEqual(rc, 1, 'nothing imported')
        self.assertEqual([l.split()[:2] for l in out.splitlines()[1:]],
                         [['skipped', 'alice'], ['skipped', 'work'], ['skipped', 'acct_07d8af71da']])
        self.assertIn('failed authentication', out)
        self.assertNotIn('carol@example.com', out)       # emails stay masked
        self.assertFalse(self.store.exists())


UNIFIED = 'gemini/antigravity-unified'


@NEEDS_VAULT
class UnifiedKeychain(Base):
    """Newer agy on macOS keeps its sign-in in the Keychain account antigravity-unified
    (agy-auth selectKeyringUser): zorua reads, writes and deletes that item when it exists."""

    def setUp(self):
        Base.setUp(self)
        mac = patch.object(sys, 'platform', 'darwin')
        mac.start()
        self.addCleanup(mac.stop)
        self.a = cred('1', 'alice@example.com', unified=True)
        self.b = cred('2', 'bob@example.com', unified=True)

    def put(self, key, raw):
        data = self.keychain()
        data[key] = 'go-keyring-base64:' + base64.b64encode(raw.encode()).decode()
        self.kc.write_text(json.dumps(data))

    def get(self, key):
        v = self.keychain().get(key)
        return None if v is None else base64.b64decode(v[len('go-keyring-base64:'):]).decode()

    def save_both(self):
        """alice and bob saved through the unified item; agy signed in as alice."""
        self.agy_dir.mkdir(parents=True)
        for raw, name in ((self.b, 'bob'), (self.a, 'alice')):
            self.put(UNIFIED, raw)
            self.token.write_text(raw)
            self.ok('add', '--agy', name)
            self.za.reset_keychain_account()                  # each command is a new run

    def test_switch_writes_the_unified_item_only(self):
        self.save_both()
        self.assertEqual([a['name'] for a in self.registry()['accounts'] if a['id'] == self.registry()['active']], ['alice'])
        self.ok('use', 'bob')
        self.assertEqual(self.get(UNIFIED), self.b)
        self.assertNotIn(KEY, self.keychain(), 'the legacy item is not created')
        self.assertEqual(self.token.read_text(), self.b)

    def test_unified_item_wins_over_the_legacy_one(self):
        self.save_both()
        self.put(KEY, cred('9', 'old@example.com'))
        self.za.reset_keychain_account()
        raw, doc, source = self.za.read_live()
        self.assertEqual((raw, source), (self.a, 'keychain'))
        self.ok('use', 'bob')
        self.assertEqual(self.get(UNIFIED), self.b)
        self.assertEqual(json.loads(self.get(KEY))['id_token'], json.loads(cred('9', 'old@example.com'))['id_token'])

    def test_the_probe_is_not_repeated(self):
        self.save_both()
        calls = []
        real = self.za._security

        def counting(args, stdin=None):
            calls.append(args[:1] + args[-1:])
            return real(args, stdin)
        with patch.object(self.za, '_security', counting):
            self.ok('use', 'bob')
        reads = [c for c in calls if c == ['find-generic-password', 'antigravity-unified']]
        self.assertEqual(len(reads), 1, calls)

    def test_without_a_unified_item_the_legacy_item_is_used(self):
        self.sign_in(cred('1', 'alice@example.com'))
        self.ok('add', '--agy', 'alice')
        self.assertEqual(self.za.keychain_account(), 'antigravity')
        self.assertNotIn(UNIFIED, self.keychain())

    def test_overrides(self):
        self.save_both()
        for var in ('ZORUA_AGY_UNIFIED', 'AGY_AUTH_UNIFIED'):
            with patch.dict(os.environ, {var: '0'}):
                self.za.reset_keychain_account()
                self.ok('use', 'bob')
                self.assertEqual(self.get(KEY), self.b, var)
                self.assertEqual(self.get(UNIFIED), self.a, var)
            kc = self.keychain()
            kc.pop(UNIFIED)
            kc.pop(KEY)
            self.kc.write_text(json.dumps(kc))
            with patch.dict(os.environ, {var: '1'}):
                self.za.reset_keychain_account()
                self.ok('use', 'alice')
                self.assertEqual(self.get(UNIFIED), self.a, var)
                self.assertNotIn(KEY, self.keychain(), var)
            self.put(UNIFIED, self.a)

    def test_not_on_other_systems(self):
        self.save_both()
        with patch.object(sys, 'platform', 'linux'):
            self.za.reset_keychain_account()
            self.assertEqual(self.za.keychain_account(), 'antigravity')


if __name__ == '__main__':
    unittest.main()
