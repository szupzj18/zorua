import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SHELLS = {"bash": ["--noprofile", "--norc"], "zsh": ["-f"], "fish": ["-N"]}


class RememberTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.saved = self.home / "last-selection.json"
        self.env = dict(HOME=str(self.home), PATH=os.environ["PATH"], TERM="dumb",
                        ZORUA_CONFIG_DIR=str(self.home), ZORUA_REMEMBER="1")
        (self.home / "work").mkdir()
        (self.home / "project").mkdir()
        (self.home / "accounts.tsv").write_text("work\t%s\n" % (self.home / "work"))
        providers = {name: {"env": {"ANTHROPIC_BASE_URL": "https://example.invalid",
                                   "ANTHROPIC_AUTH_TOKEN": "not-for-storage"},
                            "models": {"fast": "test/fast", "slow": "test/slow"}}
                     for name in ("relay", "other")}
        (self.home / "providers.json").write_text(json.dumps({"providers": providers}))

    def shell(self, command, shell="bash", interactive=True, cwd=None, **env):
        args = [shell] + SHELLS[shell] + (["-i"] if interactive else [])
        args += ["-c", 'source "$WRAPPER"; ' + command]
        settings = dict(self.env, WRAPPER=str(ROOT / ("zorua." + shell)), **env)
        result = subprocess.run(args, cwd=cwd or self.home, env=settings, capture_output=True,
                                text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_opt_in_and_interactive_only(self):
        self.shell("zorua use work", ZORUA_REMEMBER="0")
        self.shell("zorua use work", interactive=False)
        self.assertFalse(self.saved.exists())
        self.shell("zorua use work")
        self.assertEqual(self.shell("zorua prompt", ZORUA_REMEMBER="0"), "")
        self.assertEqual(self.shell("zorua prompt; zorua off >/dev/null", interactive=False), "")
        self.assertEqual(self.shell("zorua prompt"), "[codex:work]")

    def test_fresh_shells(self):
        for shell in SHELLS:
            if not shutil.which(shell):
                continue
            with self.subTest(shell=shell):
                self.shell("zorua use relay:fast", shell)
                self.assertEqual(self.shell("zorua prompt", shell), "[claude-provider:relay/fast]")
                self.shell("zorua off", shell)
                self.assertEqual(self.shell("zorua prompt", shell), "")

    def test_independent_slots_and_resets(self):
        self.shell("zorua use work; zorua use relay:fast")
        self.shell("zorua model slow")
        self.assertEqual(json.loads(self.saved.read_text()), {"codex": "work", "claude_provider": "relay:slow"})
        self.assertEqual(self.saved.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.shell('echo "$ZORUA_CLAUDE_KEY"'), "")
        self.shell("zorua use other:missing || true")
        self.assertEqual(self.shell("zorua prompt"), "[codex:work claude-provider:relay/slow]")
        self.shell("zorua model -")
        self.assertEqual(self.shell("zorua prompt"), "[codex:work claude-provider:relay]")
        self.shell("zorua off providers")
        self.assertEqual(self.shell("zorua prompt"), "[codex:work]")
        self.shell("zorua use -")
        self.assertEqual(json.loads(self.saved.read_text()), {})

    def test_binding_is_temporary_and_inherited_choice_wins(self):
        self.shell("zorua use relay:fast")
        project = self.home / "project"
        (self.home / "bindings.tsv").write_text("other\t%s\n" % project)
        self.assertEqual(self.shell("zorua prompt", cwd=project), "[claude-provider:other:auto]")
        self.assertEqual(self.shell('cd ..; _zorua_run apply "$PWD"; zorua prompt', cwd=project),
                         "[claude-provider:relay/fast]")
        self.assertEqual(self.shell("zorua prompt", ZORUA_CLAUDE_PROVIDER="other"), "[claude-provider:other]")
        self.assertEqual(self.shell("zorua prompt"), "[claude-provider:relay/fast]")

    def test_stale_or_broken_state(self):
        self.saved.write_text("not JSON")
        self.assertEqual(self.shell("zorua prompt"), "")
        self.saved.write_text(json.dumps({"codex": "gone", "claude_provider": "relay:gone"}))
        self.assertEqual(self.shell("zorua prompt"), "[claude-provider:relay]")
