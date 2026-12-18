"""Antigravity CLI (agy): one global sign-in that ls / usage show and never switch. Isolated
HOME/config, made-up files, a Keychain double on PATH and a fake urlopen: nothing reaches the real
Keychain or Google."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SECRET = 'agy-token-secret-123'
sys.path.insert(0, str(ROOT))
import zorua_agy_usage as zau  # noqa: E402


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


class Agy(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = self.root / 'cfg'
        self.cfg.mkdir()
        env = patch.dict(os.environ, {'HOME': str(self.root), 'ZORUA_CONFIG_DIR': str(self.cfg)})
        env.start()
        self.addCleanup(env.stop)
        for var in ('ZORUA_FULL_EMAIL', 'ZORUA_COLOR', 'CX_COLOR', 'CODEX_HOME', 'CLAUDE_CONFIG_DIR', 'GROK_HOME',
                    'ZORUA_AUTO_GROK', 'ZORUA_EVAL_FILE', 'ZORUA_USAGE_MODE', 'ZORUA_TEST_KEYCHAIN',
                    'AGY_AUTH_CLIENT_ID', 'AGY_AUTH_CLIENT_SECRET', 'AGY_AUTH_GCP_CLIENT_ID',
                    'AGY_AUTH_GCP_CLIENT_SECRET', 'AGY_AUTH_AGY_PATH', 'AGY_AUTH_PROJECT_ID',
                    'ANTIGRAVITY_PROJECT_ID', 'GEMINI_DEFAULT_PROJECT'):
            os.environ.pop(var, None)
        # The Keychain double fails every lookup unless a test gives it a store; agy is not on PATH.
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        shutil.copy(ROOT / 'tests/fake-security', self.bin / 'security')
        (self.bin / 'security').chmod(0o755)
        os.environ['PATH'] = str(self.bin) + os.pathsep + '/usr/bin:/bin'
        # A double that cannot run would let the real /usr/bin/security answer instead.
        self.assertEqual(shutil.which('security'), str(self.bin / 'security'))
        zau._client_cache.clear()
        self.replies = {':loadCodeAssist': ASSIST, ':retrieveUserQuotaSummary': SUMMARY}
        spec = importlib.util.spec_from_file_location('agy_test_core', ROOT / 'zorua_core.py')
        self.c = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.c)
        self.c.init_registry()
        self.c.write_tsv(self.c.ACCOUNT_FILE, [])
        self.agy_dir = self.root / '.gemini' / 'antigravity-cli'
        self.requests = []

    def install(self, signed=True):
        self.agy_dir.mkdir(parents=True)
        if signed:
            token = self.agy_dir / 'antigravity-oauth-token'
            token.write_text(json.dumps({'auth_method': 'oauth', 'id_token': SECRET, 'token': {'access_token': SECRET}}))
            token.chmod(0o600)

    def run_cmd(self, *args):
        def urlopen(req, timeout=None):
            self.requests.append(req)
            for suffix, body in self.replies.items():
                if req.full_url.endswith(suffix):
                    if isinstance(body, Exception):
                        raise body
                    return Resp(json.dumps(body).encode())
            raise AssertionError('unexpected request')
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), \
                patch.object(self.c.urllib.request, 'urlopen', side_effect=urlopen):
            rc = self.c.main(list(args))
        return rc, out.getvalue()

    def rows(self, out):
        return [l for l in out.splitlines() if l.strip().startswith('agy ')]

    # ---- discovery ----------------------------------------------------------------------

    def test_state_follows_only_the_sign_in_file(self):
        self.assertIsNone(self.c.agy_state())
        self.install(signed=False)
        self.assertEqual(self.c.agy_state(), 'none')
        (self.agy_dir / 'antigravity-oauth-token').write_text('not json at all')
        self.assertEqual(self.c.agy_state(), 'ok')

    def test_ls_never_reads_the_sign_in(self):
        self.install()
        real_open = open
        token = str(self.agy_dir / 'antigravity-oauth-token')

        def guarded(path, *a, **k):
            self.assertNotEqual(os.path.realpath(str(path)), os.path.realpath(token), 'ls must not read the agy token')
            return real_open(path, *a, **k)
        with patch('builtins.open', guarded), \
                patch.object(zau, 'read_keychain', side_effect=AssertionError('ls must not read the Keychain')):
            for cmd in (('ls',), ('ls', '-v'), ('ls', '--json')):
                rc, out = self.run_cmd(*cmd)
                self.assertEqual(rc, 0)
                self.assertNotIn(SECRET, out)
        self.assertEqual(self.requests, [])

    # ---- ls / usage -------------------------------------------------------------------

    def test_ls_shows_the_current_sign_in_with_no_plan(self):
        self.install()
        rc, out = self.run_cmd('ls')
        self.assertEqual(rc, 0)
        self.assertNotIn('Antigravity', out)     # headings only when more than one agent is listed
        self.assertEqual([r.split() for r in self.rows(out)], [['agy', '(current', 'sign-in)', '–']])
        self.assertIn('agy: one global sign-in; zorua shows it but does not switch it', out)
        self.assertNotIn(SECRET, out)
        self.c.write_tsv(self.c.ACCOUNT_FILE, [('default', str(self.root / '.codex'))])
        rc, out = self.run_cmd('ls')
        self.assertIn(' Codex\n', out)
        self.assertIn(' Antigravity\n', out)

    def test_ls_says_when_agy_is_signed_out(self):
        self.install(signed=False)
        _, out = self.run_cmd('ls')
        self.assertEqual([r.split() for r in self.rows(out)], [['agy', '(not', 'signed', 'in)', '–']])

    def test_usage_shows_plan_and_the_lowest_windows(self):
        self.install()
        rc, out = self.run_cmd('usage')
        self.assertEqual(rc, 0)
        self.assertRegex(out, r'NAME +PLAN +5H +7D +RESET')
        # 5h: Gemini has 62% left (38% used); 7d: Claude has 55% left (45% used); reset of that 7d window.
        self.assertEqual([r.split() for r in self.rows(out)], [['agy', 'Pro', '▓▓▓░░░', '38%', '▓▓▓░░░', '45%', '4d23h']])
        rc, out = self.run_cmd('usage', '--remaining')
        self.assertRegex(out, r'NAME +PLAN +5H LEFT +7D LEFT +RESET')
        self.assertEqual([r.split() for r in self.rows(out)], [['agy', 'Pro', '▓▓▓▓░░', '62%', '▓▓▓▓░░', '55%', '4d23h']])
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
        self.assertEqual(self.rows(out)[0].split(), ['agy', '–'] + 'agy sign-in was rejected (sign in again with agy)'.split())
        _, out = self.run_cmd('usage', '-v')
        self.assertIn('agy sign-in was rejected (sign in again with agy)', out)
        self.assertNotIn('%', out.split('Antigravity')[-1])
        a = json.loads(self.run_cmd('usage', '--json')[1])['agy']['usage']
        self.assertEqual((a['error'], a['windows']), ('auth', []))
        self.assertNotIn(SECRET, out)

    def test_usage_prefers_the_keychain(self):
        self.install(signed=False)
        store = self.root / 'keychain.json'
        cred = {'auth_method': 'consumer', 'id_token_email': 'kc.user@example.com',
                'token': {'access_token': 'from-keychain', 'expiry': iso(3600)}}
        store.write_text(json.dumps({'antigravity': json.dumps(cred)}))
        os.environ['ZORUA_TEST_KEYCHAIN'] = str(store)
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
        self.assertEqual([r.split() for r in self.rows(out)], [['agy', '–', '(not', 'signed', 'in)']])
        self.assertEqual(self.requests, [])

    # ---- not an account ---------------------------------------------------------------

    def test_agy_is_not_an_account(self):
        self.install()
        self.assertNotIn('agy', self.c.all_names())
        self.assertIsNone(self.c.kind_of('agy'))
        rc, out = self.run_cmd('ls', '--json')
        self.assertEqual(rc, 0)
        self.assertEqual([a['agent'] for a in json.loads(out)['accounts']], [])
        self.assertNotIn(SECRET, out)
        rc, _ = self.run_cmd('use', 'agy')
        self.assertNotEqual(rc, 0)

    def test_help_says_agy_is_only_shown(self):
        _, out = self.run_cmd('help')
        self.assertIn('agy (Antigravity CLI)', out)
        self.assertIn('never switches it', out)
        self.assertNotIn('PLAN and usage show', out)

    # ---- without agy --------------------------------------------------------------------

    def test_without_agy_other_sections_are_unchanged(self):
        self.c.write_tsv(self.c.ACCOUNT_FILE, [('default', str(self.root / '.codex'))])
        before = {cmd: self.run_cmd(*cmd)[1] for cmd in (('ls',), ('usage',), ('ls', '-v'), ('ls', '--json'))}
        for out in before.values():
            self.assertNotIn('agy', out)
            self.assertNotIn('Antigravity', out)
        self.install()
        after = self.run_cmd('ls')[1]
        self.assertTrue(after.startswith('\n Codex\n'))
        codex_table = before[('ls',)].split('\n\n')[0].lstrip('\n')          # the codex rows, as printed without agy
        self.assertIn('\n Codex\n' + codex_table + '\n', after)
        self.assertEqual(json.loads(self.run_cmd('ls', '--json')[1])['accounts'],
                         json.loads(before[('ls', '--json')])['accounts'])


if __name__ == '__main__':
    unittest.main()
