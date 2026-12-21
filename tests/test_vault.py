"""zorua vault: AES-256-GCM (cryptography) for the secrets zorua keeps itself — saved agy sign-ins,
their backups and provider API keys outside the Keychain. Temporary HOME/config, the fake `security`
(tests/fake-security) with its own JSON store, made-up credentials. Nothing here reads the real
Keychain, the real HOME or the real ~/.config/zorua, and nothing goes on the network."""
import base64
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
import zorua_vault as zv  # noqa: E402
import zorua_providers as zp  # noqa: E402
from test_agy import Base, cred  # noqa: E402

PROVIDER_KEY = 'SECRET-provider-key-0123456789'
NEEDS = unittest.skipUnless(zv.available(), 'needs the cryptography package')


def files_hash(d):
    h = hashlib.sha256()
    for p in sorted(Path(d).rglob('*')):
        h.update(str(p.relative_to(d)).encode())
        if p.is_file():
            h.update(p.read_bytes())
    return h.hexdigest()


class VaultBase(Base):
    def setUp(self):
        super().setUp()
        self.calls = []
        real = zv._security

        def spy(args, stdin=None):
            self.calls.append(args[0])
            return real(args, stdin)
        p = patch.object(zv, '_security', side_effect=spy)
        p.start()
        self.addCleanup(p.stop)

    def providers(self):
        return json.loads((self.cfg / 'providers.json').read_text())['providers']

    def cli(self, *args):
        """run_cmd plus what zorua_core's __main__ does with a RuntimeError (VaultError, AgyError)."""
        try:
            return self.run_cmd(*args)
        except RuntimeError as e:
            return 1, 'zorua: %s\n' % e

    def doctor(self):
        """`zorua doctor --json` -> its vault section (provider endpoints are not contacted)."""
        stub = {'status': 'ok', 'http': 200, 'ms': 0, 'detail': 'stubbed'}
        with patch.object(zp, 'check_stored', return_value=stub):
            rc, out = self.run_cmd('doctor', '--json')
        return json.loads(out)['vault']

    def plaintext_setup(self):
        """What an older zorua left behind: plaintext provider keys and agy files (two snapshots and
        the "active" backup that switching makes). Built with the real commands, sealing switched off."""
        zp.save(str(self.cfg), {
            'cc': {'env': zp.build_env('https://relay.example', PROVIDER_KEY)},
            'cx': zp.build_codex('https://relay.example', PROVIDER_KEY, 'm'),
            'kc': {'kind': 'codex', 'base_url': 'https://kc.example', 'model': 'm', 'key_ref': 'keychain'},
        })
        a, b = cred('1', 'ann@example.com'), cred('2', 'bob@example.com')
        with patch.object(self.za, 'seal', side_effect=lambda raw: raw.decode() if isinstance(raw, bytes) else raw), \
                patch.object(self.za, 'require_vault', return_value=None):
            self.sign_in(a)
            self.ok('add', '--agy', 'ann')
            self.sign_in(b)
            self.ok('add', '--agy', 'bob')
            self.ok('use', 'ann')                       # backs up bob's live sign-in
        files = self.za.credential_files()
        self.assertEqual(len(files), 3)
        self.assertEqual(self.za.plaintext_files(), files)
        zv.reset()
        self.calls.clear()
        return a, b


@NEEDS
class Format(VaultBase):
    def test_seal_round_trip_and_format(self):
        sealed = zv.seal('hello', 'agy-credential')
        self.assertTrue(sealed.startswith('zorua-vault:v1:'))
        blob = base64.b64decode(sealed[len(zv.PREFIX):], validate=True)
        self.assertEqual(len(blob), 12 + len('hello') + 16)          # nonce || ciphertext || tag
        self.assertEqual(zv.unseal(sealed, 'agy-credential'), b'hello')
        self.assertEqual(zv.reveal(sealed, 'agy-credential'), 'hello')
        self.assertEqual(zv.reveal('plain', 'agy-credential'), 'plain')        # old plaintext passes through
        self.assertNotEqual(zv.seal('hello', 'agy-credential'), sealed)       # random nonce every time

    def test_purpose_and_tampering_fail_with_fixed_messages(self):
        sealed = zv.seal('SECRET-x', 'provider-key')
        with self.assertRaises(zv.VaultError) as cm:
            zv.unseal(sealed, 'agy-credential')                 # the AAD binds a value to its use
        self.assertEqual(str(cm.exception), zv._ERR_OPEN)
        blob = bytearray(base64.b64decode(sealed[len(zv.PREFIX):]))
        blob[-1] ^= 1
        with self.assertRaises(zv.VaultError) as cm:
            zv.unseal(zv.PREFIX + base64.b64encode(bytes(blob)).decode(), 'provider-key')
        self.assertEqual(str(cm.exception), zv._ERR_OPEN)
        for bad in ('zorua-vault:v1:%%%', 'zorua-vault:v1:' + base64.b64encode(b'short').decode(), 'nope'):
            with self.assertRaises(zv.VaultError) as cm:
                zv.unseal(bad, 'provider-key')
            self.assertEqual(str(cm.exception), zv._ERR_FORMAT)
            self.assertNotIn('SECRET', str(cm.exception))


@NEEDS
class KeyStorage(VaultBase):
    def test_keychain_first_and_read_once(self):
        sealed = [zv.seal('v%d' % i, 'provider-key') for i in range(5)]
        self.assertEqual(self.calls, ['find-generic-password', '-i', 'find-generic-password'])   # read, create, re-read
        self.assertIn('zorua-vault.key', self.keychain())
        self.assertEqual(len(base64.b64decode(self.keychain()['zorua-vault.key'])), 32)
        self.assertFalse((self.cfg / 'vault.key').exists())
        self.assertIn('macOS Keychain (service zorua, account zorua-vault.key)', zv.key_location())
        zv.reset()                                              # a new run
        self.calls.clear()
        for i, v in enumerate(sealed):
            self.assertEqual(zv.unseal(v, 'provider-key'), b'v%d' % i)
        zv.seal('more', 'provider-key')
        self.assertEqual(self.calls, ['find-generic-password'], 'one Keychain read per run')

    def test_the_key_never_goes_into_an_argv(self):
        argvs = []
        real = subprocess.run

        def run(argv, **kw):
            argvs.append(' '.join(argv))
            return real(argv, **kw)
        with patch.object(zv.subprocess, 'run', side_effect=run):
            zv.seal('x', 'provider-key')
        key = self.keychain()['zorua-vault.key']
        for a in argvs:
            self.assertNotIn(key, a)
            self.assertNotIn(key.encode().hex(), a)

    def test_file_fallback_is_private(self):
        for setup in ({'KEYCHAIN': False}, {'env': {'ZORUA_TEST_KEYCHAIN_FAIL': '1'}}):
            shutil.rmtree(self.cfg)
            zv.reset()
            with patch.object(zv, 'KEYCHAIN', setup.get('KEYCHAIN', True)), patch.dict(os.environ, setup.get('env', {})):
                sealed = zv.seal('x', 'agy-credential')
                self.assertEqual(stat.S_IMODE((self.cfg / 'vault.key').stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(self.cfg.stat().st_mode), 0o700)
                self.assertEqual(zv.key_location(), str(self.cfg / 'vault.key'))
                zv.reset()
                self.assertEqual(zv.unseal(sealed, 'agy-credential'), b'x')
            self.assertNotIn('zorua-vault.key', self.keychain())
            self.assertEqual([f.name for f in self.cfg.iterdir() if f.name.startswith('.')], [], 'no temp files left')

    def test_an_existing_key_is_never_replaced(self):
        self.assertFalse(zv._keychain_add(b'\1' * 32) and zv._keychain_add(b'\2' * 32))   # no -U: the second add fails
        self.assertEqual(base64.b64decode(self.keychain()['zorua-vault.key']), b'\1' * 32)
        self.assertEqual(zv._create_key_file(b'\3' * 32), b'\3' * 32)
        self.assertEqual(zv._create_key_file(b'\4' * 32), b'\3' * 32)

    def test_values_sealed_under_either_key_open(self):
        with patch.object(zv, 'KEYCHAIN', False):
            old = zv.seal('from-file', 'provider-key')        # Keychain was off: the file key
        zv.reset()
        zv._keychain_add(b'\5' * 32)                           # later a Keychain key exists, too
        self.assertEqual(zv.unseal(old, 'provider-key'), b'from-file')
        self.assertEqual(zv._load()[0][0], 'keychain')

    def test_a_malformed_key_is_refused(self):
        with patch.object(zv, 'KEYCHAIN', False):
            self.cfg.joinpath('vault.key').write_text('not base64!')
            with self.assertRaises(zv.VaultError) as cm:
                zv.seal('x', 'provider-key')
            self.assertEqual(str(cm.exception), zv._ERR_KEYFORMAT)


@NEEDS
class Storage(VaultBase):
    def test_agy_snapshots_and_backups_are_sealed_and_plaintext_still_reads(self):
        a, b = cred('1', 'ann@example.com'), cred('2', 'bob@example.com')
        self.sign_in(a)
        self.ok('add', '--agy', 'ann')
        self.sign_in(b)
        self.ok('add', '--agy', 'bob')
        self.ok('use', 'ann')
        for f in self.za.credential_files():
            self.saved(f)                                       # asserts: sealed, no token in the clear
        self.assertEqual(self.za.plaintext_files(), [])
        # A snapshot an older zorua wrote in the clear still switches; it is not rewritten.
        snap = self.store / 'accounts' / (self.za.account_id(json.loads(b)) + '.json')
        snap.write_text(b)
        self.ok('use', 'bob')
        self.assertEqual(self.token.read_text(), b)
        self.assertEqual(snap.read_text(), b, 'ordinary commands never rewrite a file they only read')

    @patch.object(sys, 'platform', 'darwin')    # provider keys use the Keychain only on macOS
    def test_provider_keys_outside_the_keychain_are_sealed(self):
        with patch.dict(os.environ, {'ZORUA_TEST_KEYCHAIN_FAIL': '1'}):
            p = zp.store_key('cx', zp.build_codex('https://relay.example', PROVIDER_KEY, 'm'), PROVIDER_KEY)
        zp.save(str(self.cfg), {'cx': p})
        raw = (self.cfg / 'providers.json').read_text()
        self.assertNotIn(PROVIDER_KEY, raw)
        self.assertTrue(self.providers()['cx']['key'].startswith(zv.PREFIX))
        self.assertEqual(zp.secret(zp.resolve_key('cx', p)), PROVIDER_KEY)
        out = self.ok('provider', 'show', 'cx')
        self.assertIn('key_storage=providers.json, encrypted (zorua vault)', out)
        self.assertNotIn(zv.PREFIX, out)
        # Moving it to the Keychain later opens it first.
        self.assertEqual(zp.migrate_keys(str(self.cfg)), ['cx'])
        stored = zp.load(str(self.cfg))['cx']
        self.assertEqual(stored['key_ref'], 'keychain')
        self.assertEqual(zp.secret(zp.resolve_key('cx', stored)), PROVIDER_KEY)

    def test_launch_opens_a_sealed_key(self):
        with patch.dict(os.environ, {'ZORUA_TEST_KEYCHAIN_FAIL': '1'}):
            p = zp.store_key('cc', {'env': zp.build_env('https://relay.example', PROVIDER_KEY)}, PROVIDER_KEY)
        zp.save(str(self.cfg), {'cc': p})
        self.assertEqual(self.c._provider_for('claude', 'cc')['env']['ANTHROPIC_AUTH_TOKEN'], PROVIDER_KEY)
        with patch.object(self.c, '_exec_agent', return_value=0) as launch:
            self.c.launch_claude('cc', [])
        settings = launch.call_args[0][1][1]
        self.assertEqual(stat.S_IMODE(os.stat(settings).st_mode), 0o600)


@NEEDS
class Migrate(VaultBase):
    def test_dry_run_then_migrate_then_nothing_left(self):
        a, b = self.plaintext_setup()
        before = files_hash(self.cfg)
        doctor = self.doctor()
        self.assertEqual(doctor['providers'], {'plaintext': ['cc', 'cx'], 'encrypted': [], 'keychain': ['kc']})
        self.assertEqual(len(doctor['agy']['plaintext']), 3)
        self.assertEqual([c['status'] for c in doctor['checks']], ['ok', 'warn'])

        out = self.ok('vault', 'migrate', '--dry-run')
        self.assertIn('would encrypt provider key: cc', out)
        self.assertIn('would encrypt provider key: cx', out)
        self.assertEqual(out.count('would encrypt agy file:'), 3)
        self.assertIn('dry run: nothing changed', out)
        self.assertEqual(files_hash(self.cfg), before, 'a dry run writes nothing')
        self.assertNotIn('zorua-vault.key', self.keychain(), 'a dry run creates no key')
        self.assertNotIn(PROVIDER_KEY, out)

        out = self.ok('vault', 'migrate')
        self.assertIn('encrypted provider key: cc', out)
        self.assertEqual(out.count('encrypted agy file:'), 3)
        self.assertIn('vault key: macOS Keychain (service zorua, account zorua-vault.key)', out)
        self.assertNotIn(PROVIDER_KEY, out)
        raw = (self.cfg / 'providers.json').read_text()
        self.assertNotIn(PROVIDER_KEY, raw)
        provs = self.providers()
        self.assertEqual(provs['kc'], {'kind': 'codex', 'base_url': 'https://kc.example', 'model': 'm', 'key_ref': 'keychain'})
        for n in ('cc', 'cx'):
            self.assertTrue(zp.secret(provs[n]).startswith(zv.PREFIX))
            self.assertEqual(zp.secret(zp.resolve_key(n, provs[n])), PROVIDER_KEY)
        for f in self.za.credential_files():
            self.saved(f)
            self.assertEqual(stat.S_IMODE(os.stat(f).st_mode), 0o600)
        # Backups of the originals, private.
        pbak, = self.cfg.glob('providers.json.migrate-*.bak')
        self.assertIn(PROVIDER_KEY, pbak.read_text())
        self.assertEqual(stat.S_IMODE(pbak.stat().st_mode), 0o600)
        abak, = self.store.glob('vault-migrate-*.bak')
        self.assertEqual(stat.S_IMODE(abak.stat().st_mode), 0o700)
        copies = sorted(p for p in abak.rglob('*') if p.is_file())
        self.assertEqual(len(copies), 3)
        for p in copies:
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
        self.assertEqual(sorted(p.read_text() for p in copies if 'accounts' in p.parts), sorted([a, b]))
        self.assertEqual([p for p in self.cfg.rglob('*') if p.name.startswith('.')], [], 'no temp files left')

        doctor = self.doctor()
        self.assertEqual(doctor['providers']['plaintext'], [])
        self.assertEqual(doctor['agy']['plaintext'], [])
        self.assertEqual(len(doctor['plaintext_backups']), 2)
        self.assertEqual([c['check'] for c in doctor['checks'] if c['status'] != 'ok'], ['backups'])
        status = self.ok('vault')
        self.assertIn('provider keys: 2 encrypted, 1 in the macOS Keychain, 0 plaintext', status)
        self.assertIn('agy accounts and backups: 3 encrypted, 0 plaintext', status)
        self.assertEqual(status.count('plaintext backup (delete once everything works)'), 2)
        # A copy made by hand counts too; one without a plaintext key, or not named as a backup, does not.
        extra = {'.bak-20261024-local': pbak.read_text(), '.bak-sealed': raw, '.copy': pbak.read_text()}
        for suffix, text in extra.items():
            (self.cfg / ('providers.json' + suffix)).write_text(text)
        self.assertEqual(sorted(os.path.basename(p) for p in self.doctor()['plaintext_backups']),
                         sorted([pbak.name, 'providers.json.bak-20261024-local', abak.name]))
        for suffix in extra:
            (self.cfg / ('providers.json' + suffix)).unlink()
        self.assertIn('nothing to encrypt', self.ok('vault', 'migrate'))
        self.assertEqual(len(list(self.cfg.glob('providers.json.migrate-*.bak'))), 1, 'a no-op run makes no backup')

        # Still works: switch to a migrated agy account, launch a migrated provider.
        self.ok('use', 'bob')
        self.assertEqual(json.loads(self.token.read_text())['token']['access_token'], 'SECRET-access-2')
        self.assertEqual(self.c._provider_for('codex', 'cx')['key'], PROVIDER_KEY)
        with patch.object(self.c, '_exec_agent', return_value=0) as launch:
            self.c.launch_codex('cx', [], '')
        self.assertEqual(launch.call_args[0][2]['ZORUA_CODEX_KEY'], PROVIDER_KEY)

    def test_rollback_from_the_backups(self):
        self.plaintext_setup()
        before = files_hash(self.cfg)
        originals = {p: p.read_bytes() for p in self.cfg.rglob('*') if p.is_file()}
        self.ok('vault', 'migrate')
        pbak, = self.cfg.glob('providers.json.migrate-*.bak')
        abak, = self.store.glob('vault-migrate-*.bak')
        # The documented rollback: copy the backups back, then delete them.
        shutil.copy2(pbak, self.cfg / 'providers.json')
        for p in abak.rglob('*'):
            if p.is_file():
                shutil.copy2(p, self.store / p.relative_to(abak))
        pbak.unlink()
        shutil.rmtree(abak)
        self.assertEqual({p: p.read_bytes() for p in self.cfg.rglob('*') if p.is_file() and p.name != 'vault.key'}, originals)
        self.assertEqual(files_hash(self.cfg), before)

    def test_usage_errors(self):
        for args in (('vault', 'migrate', '--force'), ('vault', 'nope'), ('vault', 'status', '-x')):
            rc, out = self.run_cmd(*args)
            self.assertEqual(rc, 1, args)
            self.assertIn('usage: zorua vault', out)

    def test_reserved_and_documented(self):
        self.assertIn('vault', self.c.RESERVED)
        out = self.ok('help')
        self.assertIn('zorua vault migrate [--dry-run]', out)


class MissingCryptography(VaultBase):
    """Without cryptography: commands that need no secret work; secret commands stop with one fixed
    message; nothing is ever written in the clear."""

    def setUp(self):
        super().setUp()
        p = patch.object(zv, '_aesgcm', return_value=None)
        p.start()
        self.addCleanup(p.stop)

    def assertMissing(self, rc, out):
        self.assertEqual(rc, 1, out)
        self.assertIn("the Python package 'cryptography' is needed", out)
        self.assertIn('python3 -m pip install --user cryptography', out)
        self.assertNotIn('Traceback', out)

    def test_seal_and_unseal_refuse(self):
        self.assertFalse(zv.available())
        with self.assertRaises(zv.VaultError) as cm:
            zv.seal('x', 'provider-key')
        self.assertEqual(str(cm.exception), zv.MISSING)
        with self.assertRaises(zv.VaultError):
            zv.unseal(zv.PREFIX + base64.b64encode(b'\0' * 40).decode(), 'provider-key')
        self.assertEqual(self.calls, [], 'no key is read or created')

    def test_agy_commands_stop_without_writing(self):
        self.sign_in(cred('1', 'ann@example.com'))
        self.assertMissing(*self.cli('add', '--agy', 'ann'))
        self.assertFalse((self.store / 'accounts').exists() and any((self.store / 'accounts').iterdir()))
        self.assertEqual(self.za.plaintext_files(), [])

    def test_provider_key_outside_the_keychain_is_not_stored_in_the_clear(self):
        zp.save(str(self.cfg), {'cx': zp.build_codex('https://relay.example', 'old-dummy', 'm')})
        before = (self.cfg / 'providers.json').read_bytes()
        with patch.dict(os.environ, {'ZORUA_TEST_KEYCHAIN_FAIL': '1'}), \
                patch.object(sys, 'stdin', io.StringIO(PROVIDER_KEY + '\n')):
            rc, out = self.cli('provider', 'set-key', 'cx')
        self.assertMissing(rc, out)
        self.assertEqual((self.cfg / 'providers.json').read_bytes(), before)

    @patch.object(sys, 'platform', 'darwin')    # provider keys use the Keychain only on macOS
    def test_keychain_provider_keys_and_other_accounts_still_work(self):
        p = zp.store_key('cx', zp.build_codex('https://relay.example', PROVIDER_KEY, 'm'), PROVIDER_KEY)
        self.assertEqual(p['key_ref'], 'keychain')
        zp.save(str(self.cfg), {'cx': p})
        self.c.write_tsv(self.c.ACCOUNT_FILE, [('work', str(self.root / '.codex-work'))])
        (self.root / '.codex-work').mkdir()
        self.ok('ls')
        self.ok('use', 'work')
        self.ok('use', 'cx')
        with patch.object(self.c, '_exec_agent', return_value=0) as launch:
            self.c.launch_codex('cx', [], '')
        self.assertEqual(launch.call_args[0][2]['ZORUA_CODEX_KEY'], PROVIDER_KEY)

    def test_migrate_dry_run_lists_real_run_stops_and_doctor_reports(self):
        self.plaintext_setup()
        before = files_hash(self.cfg)
        out = self.ok('vault', 'migrate', '--dry-run')
        self.assertIn('would encrypt provider key: cc', out)
        self.assertIn('note: the real run needs cryptography', out)
        self.assertMissing(*self.cli('vault', 'migrate'))
        self.assertEqual(files_hash(self.cfg), before, 'nothing written, no backup made')
        self.assertIn('cryptography: missing', self.ok('vault'))
        self.assertEqual(self.doctor()['checks'][0]['status'], 'warn')
        # A sealed secret that cannot be opened now makes doctor fail.
        snap = Path(self.za.credential_files()[0])
        snap.write_text(zv.PREFIX + base64.b64encode(b'\0' * 40).decode())
        self.assertEqual(self.doctor()['checks'][0]['status'], 'fail')
        self.assertMissing(*self.cli('use', 'bob'))

    def test_import_failure_end_to_end(self):
        """A real failing `import cryptography` in a fresh interpreter, through the top-level handler."""
        self.plaintext_setup()
        env = dict(os.environ, ZORUA_SHELL='zsh')
        env.pop('ZORUA_EVAL_FILE', None)
        code = ("import sys, runpy; sys.modules['cryptography'] = None; sys.path.insert(0, %r); "
                "sys.argv = ['zorua_core.py'] + sys.argv[1:]; runpy.run_path(%r, run_name='__main__')"
                % (str(ROOT), str(ROOT / 'zorua_core.py')))
        def run(*args):
            return subprocess.run([sys.executable, '-c', code] + list(args), capture_output=True, text=True,
                                  env=env, timeout=60)
        r = run('vault', 'migrate')
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stderr.strip(), 'zorua: ' + zv.MISSING)
        self.assertEqual(run('ls').returncode, 0)
        self.assertEqual(run('vault', 'migrate', '--dry-run').returncode, 0)


if __name__ == '__main__':
    unittest.main()
