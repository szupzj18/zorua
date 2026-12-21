"""zorua_agy_usage: agy-auth's quota reader ported to Python. Fake urlopen, a Keychain double on
PATH and an isolated HOME: nothing reaches Google, the real Keychain or the real home."""
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import socket
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import zorua_agy_usage as zau  # noqa: E402

NOW = 1_800_000_000.0
ACCESS, REFRESH, NEW_ACCESS = 'access-secret-111', 'refresh-secret-222', 'new-access-secret-333'
CLIENT_ID = '1234567890-abcdefghijklmnopqrstuvwxyz0123456789.apps.googleusercontent.com'
CLIENT_SECRET = 'GOCSPX-fakeSecretValue_0123456789'
SECRETS = (ACCESS, REFRESH, NEW_ACCESS, CLIENT_SECRET)


def iso(secs):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(NOW + secs))


def cred(expiry=3600, **extra):
    c = {'token': {'access_token': ACCESS, 'token_type': 'Bearer', 'refresh_token': REFRESH,
                   'expiry': iso(expiry)}, 'auth_method': 'consumer'}
    c.update(extra)
    return c


class Resp(io.BytesIO):
    def __init__(self, body, status=200):
        io.BytesIO.__init__(self, body if isinstance(body, bytes) else json.dumps(body).encode())
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def http_error(code, body=b''):
    return urllib.error.HTTPError('https://example.invalid', code, 'error', {}, io.BytesIO(body))


SUMMARY = {'description': 'Quota', 'groups': [
    {'displayName': 'Gemini', 'buckets': [
        {'bucketId': 'gemini-5h', 'window': '5h', 'remainingFraction': 0.625, 'resetTime': iso(3600)},
        {'bucketId': 'gemini-weekly', 'window': 'weekly', 'remainingFraction': 0.4, 'resetTime': iso(86400)},
        {'bucketId': 'gemini-none', 'window': 'weekly', 'remainingFraction': None}]},
    {'displayName': 'Claude', 'buckets': [
        {'bucketId': 'claude-five-hour', 'window': 'Five_Hour', 'remainingFraction': 0.5, 'resetTime': iso(7200)},
        {'bucketId': 'claude-weekly-a', 'window': '', 'remainingFraction': 0.4, 'resetTime': iso(43200)}]}]}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        shutil.copy(ROOT / 'tests/fake-security', self.bin / 'security')
        (self.bin / 'security').chmod(0o755)
        env = patch.dict(os.environ, {'HOME': str(self.root), 'PATH': str(self.bin) + os.pathsep + '/usr/bin:/bin'})
        env.start()
        self.addCleanup(env.stop)
        for var in ('ZORUA_TEST_KEYCHAIN', 'AGY_AUTH_CLIENT_ID', 'AGY_AUTH_CLIENT_SECRET', 'AGY_AUTH_GCP_CLIENT_ID',
                    'AGY_AUTH_GCP_CLIENT_SECRET', 'AGY_AUTH_AGY_PATH', 'AGY_AUTH_PROJECT_ID',
                    'ANTIGRAVITY_PROJECT_ID', 'GEMINI_DEFAULT_PROJECT', 'ZORUA_AGY_UNIFIED', 'AGY_AUTH_UNIFIED'):
            os.environ.pop(var, None)
        self.assertEqual(shutil.which('security'), str(self.bin / 'security'))
        zau._client_cache.clear()
        self.requests = []
        self.replies = {':loadCodeAssist': {'currentTier': {'id': 'standard-tier'}},
                        ':retrieveUserQuotaSummary': SUMMARY,
                        'oauth2.googleapis.com/token': {'access_token': NEW_ACCESS, 'expires_in': 1800}}

    def urlopen(self, req, timeout=None):
        self.requests.append((req, timeout))
        for key, reply in self.replies.items():
            if key in req.full_url:
                if isinstance(reply, BaseException):
                    raise reply
                return reply if isinstance(reply, Resp) else Resp(reply)
        raise AssertionError('unexpected request')

    def usage(self, c, timeout=7.0):
        with patch('urllib.request.urlopen', self.urlopen):
            out = zau.agy_usage(c, timeout, now=NOW)
        text = json.dumps({k: v for k, v in out.items() if k != 'refreshed_credential'})
        for s in SECRETS:
            self.assertNotIn(s, text)
        return out

    def assert_error(self, out, code, hint_part=None):
        self.assertEqual(out['error'], code)
        self.assertEqual(out['message'], zau.message(code))
        self.assertIsNone(out['five_hour'])
        self.assertIsNone(out['weekly'])
        self.assertEqual(out['groups'], [])
        if hint_part:
            self.assertIn(hint_part, out['hint'])


class Requests(Base):
    def test_requests_match_agy_auth(self):
        out = self.usage(cred(project_id='proj-1'))
        self.assertIsNone(out['error'])
        (assist, t1), (summary, t2) = self.requests
        self.assertEqual((t1, t2), (7.0, 7.0))
        self.assertEqual(assist.full_url, 'https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist')
        self.assertEqual(assist.get_method(), 'POST')
        self.assertEqual(json.loads(assist.data), {'cloudaicompanionProject': 'proj-1', 'metadata': {
            'ideType': 'IDE_UNSPECIFIED', 'platform': 'PLATFORM_UNSPECIFIED', 'pluginType': 'GEMINI',
            'duetProject': 'proj-1'}})
        self.assertEqual(summary.full_url, 'https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary')
        self.assertEqual(json.loads(summary.data), {'project': 'proj-1'})
        for r in (assist, summary):
            self.assertEqual(r.get_header('Authorization'), 'Bearer ' + ACCESS)
            self.assertEqual(r.get_header('Content-type'), 'application/json')
            self.assertEqual(r.get_header('Accept'), 'application/json')
            self.assertRegex(r.get_header('User-agent'),
                             r'^antigravity/cli/1\.4\.5 \(zorua\S*; os_type=\w+; arch=\w+; auth_method=consumer\)$')

    def test_project_order(self):
        cache = self.root / '.gemini' / 'antigravity-cli' / 'cache'
        cache.mkdir(parents=True)
        (cache / 'default_project_id.txt').write_text(' cached-proj \n')
        self.usage(cred())
        self.assertEqual(json.loads(self.requests[-1][0].data), {'project': 'cached-proj'})
        os.environ['GEMINI_DEFAULT_PROJECT'] = 'gemini-proj'
        self.usage(cred())
        self.assertEqual(json.loads(self.requests[-1][0].data), {'project': 'gemini-proj'})
        os.environ['AGY_AUTH_PROJECT_ID'] = 'env-proj'
        self.usage(cred())
        self.assertEqual(json.loads(self.requests[-1][0].data), {'project': 'env-proj'})
        self.usage(cred(project_id='token-proj'))
        self.assertEqual(json.loads(self.requests[-1][0].data), {'project': 'token-proj'})
        (cache / 'default_project_id.txt').unlink()
        del os.environ['GEMINI_DEFAULT_PROJECT'], os.environ['AGY_AUTH_PROJECT_ID']
        self.usage(cred())
        self.assertEqual(json.loads(self.requests[-1][0].data), {'project': 'default-cli-project'})


class Summary(Base):
    def test_lowest_window_per_kind_and_groups(self):
        out = self.usage(cred())
        self.assertEqual(out['plan'], 'Standard')
        self.assertEqual(out['description'], 'Quota')
        self.assertIsNone(out['credits'])
        f, w = out['five_hour'], out['weekly']
        self.assertEqual((f['remaining_percent'], f['used_percent'], f['group'], f['reset_after_seconds'], f['window_seconds']),
                         (50, 50, 'Claude', 7200, 18000))
        # 40% in both groups: the earlier reset (Claude's, found through its bucket id) wins.
        self.assertEqual((w['remaining_percent'], w['group'], w['reset_after_seconds'], w['window_seconds']),
                         (40, 'Claude', 43200, 604800))
        g = {x['name']: x for x in out['groups']}
        self.assertEqual(g['Gemini']['five_hour']['remaining_percent'], 63)          # 62.5 rounds half away from zero
        self.assertEqual(g['Gemini']['weekly']['remaining_percent'], 40)
        self.assertEqual([b['id'] for b in g['Gemini']['buckets']], ['gemini-5h', 'gemini-weekly'])
        self.assertEqual(g['Claude']['five_hour']['remaining_percent'], 50)
        self.assertIsNone(g['Claude']['weekly'])                                   # per group: the window field only
        self.assertIsNone(out['refreshed_credential'])

    def test_percent_clamps_and_rounds(self):
        self.assertEqual([zau.percent(x) for x in (-0.2, 0.0, 0.005, 0.994, 0.995, 1.0, 1.7)], [0, 0, 1, 99, 100, 100, 100])

    def test_plan_labels(self):
        cases = [({'currentTier': {'id': 'free-tier'}}, cred(), 'Free'),
                 ({'currentTier': {'id': 'free-tier'}, 'paidTier': {'id': 'g1-pro-tier'}}, cred(), 'Pro'),
                 ({'currentTier': {'id': 'G1-ULTRA-TIER'}}, cred(), 'Ultra'),
                 ({'currentTier': {'id': 'x-tier', 'name': 'Team'}}, cred(), 'Team'),
                 ({'currentTier': {'id': 'x-tier'}}, cred(), 'x-tier'),
                 ({}, cred(), None),
                 ({'currentTier': {'id': 'free-tier'}}, cred(auth_method='GCP', project_id='p'), 'PayGo'),
                 ({}, cred(auth_method='gcp', project_id='p'), 'PayGo'),
                 ({'paidTier': {'id': 'g1-pro-tier'}}, cred(auth_method='gcp', project_id='p'), 'Pro'),
                 ({'currentTier': {'id': 'free-tier'}}, cred(auth_method='gcp'), 'Free')]
        for assist, c, want in cases:
            self.assertEqual(zau.plan_label(assist, c), want, assist)


class Errors(Base):
    def test_location_from_ineligible_tiers(self):
        self.replies[':loadCodeAssist'] = {'ineligibleTiers': [{'reasonCode': 'UNSUPPORTED_LOCATION'}],
                                           'currentTier': {'id': 'g1-pro-tier'}}
        out = self.usage(cred())
        self.assert_error(out, 'unsupported_location', 'region')
        self.assertIsNone(out['plan'])
        self.assertEqual(len(self.requests), 1)                    # ADR 0006: no quota request after a denial

    def test_location_from_a_403_body(self):
        for body in ({'error': {'code': 403, 'details': [{'reason': 'UNSUPPORTED_LOCATION'}]}},
                     {'error': {'message': 'Your location is not eligible for this service.'}},
                     {'error': {'message': 'Gemini is not currently available in your location'}}):
            self.replies[':loadCodeAssist'] = http_error(403, json.dumps(body).encode())
            self.assert_error(self.usage(cred()), 'unsupported_location', 'Antigravity availability')

    def test_status_codes(self):
        for code, want, hint_part in ((401, 'auth', 'Sign in'), (403, 'forbidden', 'quota data'),
                                      (404, 'unsupported', 'quota data'), (500, 'http_500', None)):
            self.replies[':retrieveUserQuotaSummary'] = http_error(code, b'{"error": {"message": "nope ' + ACCESS.encode() + b'"}}')
            out = self.usage(cred())
            self.assert_error(out, want, hint_part)
            self.assertEqual(out['plan'], 'Standard')
        self.assertEqual(zau.message('http_500'), 'quota request failed (HTTP 500)')

    def test_transport_and_body(self):
        for exc, want in ((urllib.error.URLError(socket.timeout('timed out')), 'timeout'), (socket.timeout(), 'timeout'),
                          (urllib.error.URLError(OSError('refused')), 'network'), (ConnectionResetError(), 'network')):
            self.replies[':loadCodeAssist'] = exc
            self.assert_error(self.usage(cred()), want, 'network')
        for body in (b'not json', b'[1, 2]'):
            self.replies[':loadCodeAssist'] = Resp(body)
            self.assert_error(self.usage(cred()), 'invalid_response')

    def test_missing_credential(self):
        for c in (None, {}, {'token': {}}, {'token': 'x'}):
            self.assert_error(self.usage(c), 'missing_auth', 'Sign in again')
        self.assertEqual(self.requests, [])


class Refresh(Base):
    def test_expired_token_is_refreshed_in_memory(self):
        os.environ.update(AGY_AUTH_CLIENT_ID=CLIENT_ID, AGY_AUTH_CLIENT_SECRET=CLIENT_SECRET)
        old = cred(expiry=20, id_token='keep')                        # inside the 30 s margin
        snapshot = json.dumps(old)
        out = self.usage(old)
        self.assertIsNone(out['error'])
        self.assertEqual(json.dumps(old), snapshot, 'the caller\'s credential is not changed')
        tok_req = self.requests[0][0]
        self.assertEqual(tok_req.full_url, 'https://oauth2.googleapis.com/token')
        self.assertEqual(urllib.parse.parse_qs(tok_req.data.decode()), {
            'client_id': [CLIENT_ID], 'client_secret': [CLIENT_SECRET], 'refresh_token': [REFRESH],
            'grant_type': ['refresh_token']})
        new = out['refreshed_credential']
        self.assertEqual(new['token'], {'access_token': NEW_ACCESS, 'token_type': 'Bearer', 'refresh_token': REFRESH,
                                        'expiry': iso(1800)})
        self.assertEqual(new['id_token'], 'keep')
        self.assertEqual(self.requests[1][0].get_header('Authorization'), 'Bearer ' + NEW_ACCESS)

    def test_fresh_or_unreadable_expiry_is_not_refreshed(self):
        for expiry in (iso(31), 'garbage', ''):
            c = cred()
            c['token']['expiry'] = expiry
            out = self.usage(c)
            self.assertIsNone(out['refreshed_credential'])
        self.assertFalse(any('oauth2' in r.full_url for r, _ in self.requests))

    def test_empty_access_token_is_refreshed(self):
        os.environ.update(AGY_AUTH_CLIENT_ID=CLIENT_ID, AGY_AUTH_CLIENT_SECRET=CLIENT_SECRET)
        c = cred()
        c['token']['access_token'] = ''
        self.replies['oauth2.googleapis.com/token'] = {'access_token': NEW_ACCESS, 'refresh_token': 'rotated',
                                                       'token_type': 'bearer', 'id_token': 'new-id'}
        new = self.usage(c)['refreshed_credential']
        self.assertEqual((new['token']['refresh_token'], new['token']['token_type'], new['token']['expiry'], new['id_token']),
                         ('rotated', 'bearer', iso(3600), 'new-id'))

    def test_refresh_failures(self):
        os.environ.update(AGY_AUTH_CLIENT_ID=CLIENT_ID, AGY_AUTH_CLIENT_SECRET=CLIENT_SECRET)
        for reply in (http_error(400, b'{"error": "invalid_grant"}'), {'token_type': 'Bearer'}, Resp(b'oops'),
                      urllib.error.URLError(OSError('down'))):
            self.replies['oauth2.googleapis.com/token'] = reply
            out = self.usage(cred(expiry=-10))
            self.assert_error(out, 'refresh_failed', 'Sign in again')
            self.assertIsNone(out['refreshed_credential'])
        c = cred(expiry=-10)
        c['token']['refresh_token'] = ''
        self.assert_error(self.usage(c), 'missing_auth')

    def test_no_client_found(self):
        out = self.usage(cred(expiry=-10))                           # no env, no agy on PATH
        self.assert_error(out, 'refresh_failed', 'AGY_AUTH_AGY_PATH')
        self.assertEqual(self.requests, [])

    def fake_agy(self):
        blob = b'\x7fELF' + b'\x00' * 3000 + CLIENT_ID.encode() + b'\x00junk\x00' + CLIENT_SECRET.encode() + b'\x00tail'
        real = self.root / 'libexec' / 'agy-real'
        real.parent.mkdir()
        real.write_bytes(blob)
        wrapper = self.bin / 'agy'
        wrapper.write_text('#!/bin/sh\n# Homebrew-style wrapper\nFOO=1 exec "../libexec/agy-real" "$@"\n'
                           .replace('../libexec/agy-real', str(real)))
        wrapper.chmod(0o755)
        fp = (hashlib.sha256(CLIENT_ID.encode()).hexdigest(), (hashlib.sha256(CLIENT_SECRET.encode()).hexdigest(),))
        return real, fp

    def test_client_found_in_the_agy_binary_through_a_wrapper(self):
        real, fp = self.fake_agy()
        with patch.object(zau, '_CONSUMER', fp):
            self.assertEqual(zau.resolve_agy_binary(str(self.bin / 'agy')), str(real))
            out = self.usage(cred(expiry=-10))
            self.assertIsNone(out['error'])
            self.assertEqual(urllib.parse.parse_qs(self.requests[0][0].data.decode())['client_id'], [CLIENT_ID])
            # A GCP sign-in needs the GCP client, which this binary does not have.
            zau._client_cache.clear()
            self.assert_error(self.usage(cred(expiry=-10, auth_method='gcp')), 'refresh_failed', 'AGY_AUTH_AGY_PATH')

    def test_secret_split_across_scan_chunks(self):
        real, fp = self.fake_agy()
        pad = (1 << 20) - 10
        real.write_bytes(b'\x00' * pad + CLIENT_SECRET.encode() + b'\x00' + CLIENT_ID.encode() + b'\x00')
        os.environ['AGY_AUTH_AGY_PATH'] = str(real)
        with patch.object(zau, '_CONSUMER', fp):
            self.assertEqual(zau.oauth_client(False), (CLIENT_ID, CLIENT_SECRET))

    def test_partial_env_is_filled_from_the_binary(self):
        real, fp = self.fake_agy()
        os.environ['AGY_AUTH_CLIENT_ID'] = 'env-id.apps.googleusercontent.com'
        with patch.object(zau, '_CONSUMER', fp):
            self.assertEqual(zau.oauth_client(False), ('env-id.apps.googleusercontent.com', CLIENT_SECRET))


class LiveCredential(Base):
    def setUp(self):
        Base.setUp(self)
        self.dir = self.root / '.gemini' / 'antigravity-cli'
        self.dir.mkdir(parents=True)
        self.file = self.dir / 'antigravity-oauth-token'
        self.store = self.root / 'keychain.json'

    def keychain(self, value):
        self.store.write_text(json.dumps({'gemini/antigravity': value}))   # tests/fake-security keys service/account
        os.environ['ZORUA_TEST_KEYCHAIN'] = str(self.store)

    def test_file_when_the_keychain_has_nothing(self):
        self.assertEqual(zau.read_live_credential(), (None, None))
        self.file.write_text(json.dumps(cred()))
        c, source = zau.read_live_credential()
        self.assertEqual((c['token']['access_token'], source), (ACCESS, 'file'))
        self.file.write_text(json.dumps({'token': {'token_type': 'Bearer'}}))
        self.assertEqual(zau.read_live_credential(), (None, None))

    @unittest.skipUnless(sys.platform == 'darwin', 'the Keychain is read on macOS only')
    def test_keychain_first_with_go_keyring_prefixes(self):
        self.file.write_text(json.dumps(cred()))
        kc = cred()
        kc['token']['access_token'] = 'from-keychain'
        raw = json.dumps(kc)
        for value in (raw, 'go-keyring-base64:' + base64.b64encode(raw.encode()).decode(),
                      'go-keyring-encoded:' + raw.encode().hex()):
            self.keychain(value)
            c, source = zau.read_live_credential()
            self.assertEqual((c['token']['access_token'], source), ('from-keychain', 'keychain'))
        self.keychain('not json')                                     # unusable item: fall back to the file
        self.assertEqual(zau.read_live_credential()[1], 'file')

    def test_email(self):
        payload = base64.urlsafe_b64encode(json.dumps({'email': 'a@example.com'}).encode()).decode().rstrip('=')
        self.assertEqual(zau.email_of({'id_token': 'h.' + payload + '.s'}), 'a@example.com')
        self.assertEqual(zau.email_of({'id_token': 'garbage', 'id_token_email': 'b@example.com'}), 'b@example.com')
        self.assertEqual(zau.email_of({}), '')

    def test_live_usage_writes_nothing(self):
        os.environ.update(AGY_AUTH_CLIENT_ID=CLIENT_ID, AGY_AUTH_CLIENT_SECRET=CLIENT_SECRET)
        c = cred(id_token_email='c@example.com')
        c['token']['expiry'] = '2000-01-01T00:00:00Z'                  # live_usage uses the real clock
        self.file.write_text(json.dumps(c))
        self.keychain('')
        # agy's files and the Keychain store (the Python running the double caches .pyc under ~/Library)
        def snap():
            return {p: p.read_bytes() for p in list(self.root.joinpath('.gemini').rglob('*')) + [self.store] if p.is_file()}
        before = snap()
        with patch('urllib.request.urlopen', self.urlopen):
            out = zau.live_usage(5)
        self.assertNotIn('refreshed_credential', out)
        self.assertEqual((out['source'], out['email'], out['error']), ('file', 'c@example.com', None))
        self.assertTrue(any('oauth2' in r.full_url for r, _ in self.requests))   # it did refresh
        self.assertEqual(snap(), before)
        for s in SECRETS:
            self.assertNotIn(s, json.dumps(out))


class Times(unittest.TestCase):
    def test_parse_time(self):
        base = 1_800_000_000
        self.assertEqual(zau.parse_time(time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(base))), base)
        stamp = time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(base))
        self.assertAlmostEqual(zau.parse_time(stamp + '.123456789Z'), base + 0.123456789, places=5)
        self.assertEqual(zau.parse_time(stamp + '+02:00'), base - 7200)
        self.assertEqual(zau.parse_time(stamp.replace('T', ' ') + ' -0130 PST'), base + 5400)
        for bad in ('', 'tomorrow', stamp, stamp + 'X', None, 5):
            self.assertIsNone(zau.parse_time(bad), bad)


NATIVE = {'status': 'SUCCESS', 'command': {'name': 'usage', 'data': {'description': 'Antigravity quota', 'groups': [
    {'name': 'Gemini', 'description': 'Gemini models', 'buckets': [
        {'id': 'gemini-5h', 'name': 'Gemini 5h', 'window': '5h', 'remaining_fraction': 0.7, 'reset_time': iso(3600)},
        {'id': 'gemini-weekly', 'name': 'Gemini week', 'window': 'weekly', 'remaining_fraction': 0.9,
         'reset_time': iso(86400)},
        {'id': 'gemini-other', 'window': 'daily', 'remaining_fraction': 0.1},       # no 5h/weekly window
        {'id': 'gemini-none', 'window': '5h'}]},                                    # no fraction
    {'name': 'Claude', 'buckets': [
        {'id': 'claude-five-hour', 'window': '', 'remaining_fraction': 0.4, 'reset_time': iso(1800)},
        {'id': 'claude-weekly', 'window': 'week', 'remaining_fraction': 0.95, 'reset_time': iso(5 * 86400)}]},
    {'name': 'Empty', 'buckets': [{'id': 'x', 'window': 'daily', 'remaining_fraction': 0.5}]}]}}}


class Unified(Base):
    """A credential marked "unified" (newer agy on macOS): agy itself is asked, with the credential
    in a throwaway HOME, as agy-auth's internal/usage/native.go does. Nothing goes to Google."""

    def setUp(self):
        Base.setUp(self)
        shutil.copy(ROOT / 'tests/fake-agy', self.bin / 'agy')
        (self.bin / 'agy').chmod(0o755)
        self.log = self.root / 'agy.log'
        self.payload = self.root / 'usage.json'
        self.payload.write_text(json.dumps(NATIVE))
        os.environ.update(FAKE_AGY_LOG=str(self.log), FAKE_AGY_USAGE=str(self.payload),
                          GOOGLE_CLOUD_PROJECT='real-project', NO_COLOR='0', AGY_AUTH_UNIFIED='1')
        self.addCleanup(lambda: [os.environ.pop(v, None) for v in (
            'FAKE_AGY_LOG', 'FAKE_AGY_USAGE', 'FAKE_AGY_EMAIL', 'FAKE_AGY_SLEEP', 'GOOGLE_CLOUD_PROJECT', 'NO_COLOR')])
        self.tmpdir = self.root / 'tmp'
        self.tmpdir.mkdir()
        t = patch.object(tempfile, 'tempdir', str(self.tmpdir))
        t.start()
        self.addCleanup(t.stop)

    def calls(self):
        return [json.loads(l) for l in self.log.read_text().splitlines()] if self.log.exists() else []

    def unified(self, **extra):
        return cred(expiry=-3600, unified=True, id_token_email='u@example.com', user_tier='g1-ultra-tier', **extra)

    def test_quota_from_agy_in_a_private_home(self):
        c = self.unified(kept={'field': 1})
        out = self.usage(c)
        self.assertIsNone(out['error'], out)
        self.assertEqual(self.requests, [], 'no request to Google, not even a token refresh')
        self.assertIsNone(out['refreshed_credential'])
        self.assertEqual(out['plan'], 'Ultra')
        self.assertEqual(out['description'], 'Antigravity quota')
        self.assertEqual((out['five_hour']['remaining_percent'], out['five_hour']['group']), (40, 'Claude'))
        self.assertEqual((out['weekly']['remaining_percent'], out['weekly']['group']), (90, 'Gemini'))
        self.assertEqual(out['five_hour']['resets_at'], NOW + 1800)
        self.assertEqual([g['name'] for g in out['groups']], ['Gemini', 'Claude'])
        self.assertEqual([b['id'] for b in out['groups'][0]['buckets']], ['gemini-5h', 'gemini-weekly'])
        self.assertEqual([b['window'] for b in out['groups'][1]['buckets']], ['5h', 'weekly'])
        self.assertEqual(out['groups'][0]['five_hour']['remaining_percent'], 70)
        calls = self.calls()
        self.assertEqual([x['argv'] for x in calls], [['login', '--status'], ['usage', '--json']])
        for x in calls:
            home = x['env']['HOME']
            self.assertTrue(home.startswith(str(self.tmpdir)), home)
            self.assertEqual(x['cwd'], os.path.realpath(home))
            self.assertEqual(x['token'], c, 'the credential as is, unknown fields included')
            self.assertEqual((x['token_mode'], x['home_mode']), (0o600, 0o700))
            self.assertNotIn('settings', x)
            env = x['env']
            self.assertEqual((env['NO_COLOR'], env['AGY_CLI_DISABLE_AUTO_UPDATE'], env['XDG_RUNTIME_DIR']), ('1', '1', ''))
            self.assertEqual(env['XDG_CONFIG_HOME'], os.path.join(home, '.config'))
            self.assertEqual(env['DBUS_SESSION_BUS_ADDRESS'], 'unix:path=' + os.path.join(home, 'disabled-dbus'))
            for var in ('GOOGLE_CLOUD_PROJECT', 'AGY_AUTH_UNIFIED'):
                self.assertNotIn(var, env)
        self.assertEqual(list(self.tmpdir.iterdir()), [], 'the private home is removed')

    def test_gcp_project_settings_and_plan(self):
        c = self.unified(auth_method='gcp', project_id='p-1', region='EU')
        del c['user_tier']
        out = self.usage(c)
        self.assertEqual(out['plan'], 'PayGo')
        self.assertEqual(self.calls()[0]['settings'], {'gcp': {'project': 'p-1', 'location': 'eu'}})
        self.assertEqual(zau.native_plan({'tier_display_name': 'Google AI Pro'}), 'Pro')
        self.assertEqual(zau.native_plan({'user_tier': 'custom-tier'}), 'custom-tier')
        self.assertIsNone(zau.native_plan({}))

    def test_another_account_signed_in(self):
        os.environ['FAKE_AGY_EMAIL'] = 'someone-else@example.com'
        out = self.usage(self.unified())
        self.assert_error(out, 'auth', 'Sign in again')
        self.assertEqual(len(self.calls()), 1, 'usage is not asked for the wrong account')
        self.assertEqual(out['plan'], 'Ultra')
        self.assertEqual(list(self.tmpdir.iterdir()), [])

    def test_errors(self):
        self.assert_error(self.usage(cred(unified=True)), 'missing_auth')          # no email to check
        self.payload.write_text('not json')
        self.assert_error(self.usage(self.unified()), 'invalid_response')
        for doc in ({'status': 'ERROR', 'command': {'name': 'usage'}}, {'status': 'SUCCESS', 'command': {'name': 'x'}},
                    {'status': 'SUCCESS', 'command': {'name': 'usage', 'data': {'groups': []}}}):
            self.payload.write_text(json.dumps(doc))
            self.assert_error(self.usage(self.unified()), 'unavailable')
        self.payload.write_text('x' * (zau.MAX_BODY + 1))
        self.assert_error(self.usage(self.unified()), 'invalid_response')
        (self.bin / 'agy').unlink()
        self.assert_error(self.usage(self.unified()), 'unavailable')
        self.assertEqual(list(self.tmpdir.iterdir()), [])

    def test_timeout(self):
        os.environ['FAKE_AGY_SLEEP'] = '30'
        with patch.object(zau, 'NATIVE_TIMEOUT', 0.5):
            start = time.time()
            self.assert_error(self.usage(self.unified()), 'timeout', 'network')
        self.assertLess(time.time() - start, 10)
        self.assertEqual(list(self.tmpdir.iterdir()), [])

    def test_identity_line(self):
        m = zau.native_identity_matches
        self.assertTrue(m('Signed in as U@Example.com (Google AI Ultra)', 'u@example.com'))
        self.assertTrue(m('  Signed in as <u@example.com>.', 'u@example.com'))
        self.assertFalse(m('Signed in asu@example.com', 'u@example.com'))
        self.assertFalse(m('Signed in as v@example.com', 'u@example.com'))
        self.assertFalse(m('Signed in as u@example.com', ''))

    def test_the_unified_keychain_item_is_read_first(self):
        store = self.root / 'keychain.json'
        u, legacy = self.unified(), cred()
        os.environ['ZORUA_TEST_KEYCHAIN'] = str(store)
        os.environ.pop('AGY_AUTH_UNIFIED')
        with patch.object(sys, 'platform', 'darwin'):
            store.write_text(json.dumps({'gemini/antigravity-unified': json.dumps(u), 'gemini/antigravity': json.dumps(legacy)}))
            self.assertEqual(zau.read_live_credential(), (u, 'keychain'))
            with patch.dict(os.environ, {'ZORUA_AGY_UNIFIED': '0'}):
                self.assertEqual(zau.read_live_credential(), (legacy, 'keychain'))
            store.write_text(json.dumps({'gemini/antigravity': json.dumps(legacy)}))
            self.assertEqual(zau.read_live_credential(), (legacy, 'keychain'))
            with patch.dict(os.environ, {'AGY_AUTH_UNIFIED': '1'}):
                self.assertEqual(zau.read_live_credential(), (None, None))
            # A unified item that cannot be read is still agy's: no fallback to the legacy item.
            with patch.object(zau, '_find_keychain', side_effect=lambda a: ('error', None) if a == 'antigravity-unified'
                              else ('ok', json.dumps(legacy))):
                self.assertEqual(zau.read_live_credential(), (None, None))


if __name__ == '__main__':
    unittest.main()
