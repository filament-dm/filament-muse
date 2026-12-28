import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


HOOK = Path(__file__).resolve().parents[1] / 'skill/hooks/filament-probe.sh'


@unittest.skipUnless(shutil.which('jq'), 'jq is required for hook tests')
class ProbeHookTests(unittest.TestCase):
    def run_hook(self, check, code=0):
        with tempfile.TemporaryDirectory() as root:
            runtime = Path(root) / 'runtime.sh'
            runtime.write_text('silent() { echo "silent:$1"; exit 0; }\n'
                               'wake() { echo "wake:$2"; exit 0; }\n')
            cli = Path(root) / 'workspace/skills/filament/bin/filament'
            cli.parent.mkdir(parents=True)
            cli.write_text('#!/bin/bash\nprintf "%s" "$CHECK"\nexit "$CODE"\n')
            cli.chmod(0o755)
            result = subprocess.run(
                ['/bin/bash', str(HOOK)], capture_output=True, text=True,
                env=dict(os.environ, HOME=root, HATCH_HOOK_RUNTIME=str(runtime),
                         CHECK=check, CODE=str(code)))
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_wakes_only_when_due(self):
        self.assertEqual(self.run_hook('{"due": false}'), 'silent:no probe due')
        out = self.run_hook('{"due": true, "id": "7", "status": 200, "pending": 0}')
        self.assertEqual(json.loads(out.removeprefix('wake:')),
                         {'event': 'probe', 'id': '7', 'status': 200, 'error': None})

    def test_a_failed_or_broken_check_stays_silent(self):
        self.assertEqual(self.run_hook('', 1), 'silent:probe check failed')
        self.assertEqual(self.run_hook('not json'), 'silent:invalid probe JSON')


if __name__ == '__main__':
    unittest.main()
