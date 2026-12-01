"""The commit-msg hook in .githooks: it guards history that cannot be rewritten once pushed."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[1] / '.githooks' / 'commit-msg'
MAX_LEN = 120

pytestmark = pytest.mark.skipif(shutil.which('bash') is None, reason='the hook is a bash script')


def _verdict(tmp_path, message: str) -> subprocess.CompletedProcess:
    msg = tmp_path / 'COMMIT_EDITMSG'
    msg.write_text(message, encoding='utf-8')
    return subprocess.run(['bash', str(HOOK), str(msg)], capture_output=True, text=True)


@pytest.mark.parametrize('message', [
    'BUGFIX: cache; a thing no longer breaks\n',
    'TESTS: demo; add tools/make_demo.py\n\nBody line.\n',
    'Merge branch dev\n',
    'Revert "BUGFIX: something"\n',
    'fixup! BUGFIX: cache; a thing no longer breaks\n',
    'CHORE: x\n\n# ' + 'c' * 200 + '\n',                        # comment lines are stripped by git
    'CHORE: x\n\n# ------------------------ >8 ------------------------\n' + 'd' * 200 + '\n',
    'CHORE: ' + 'x' * (MAX_LEN - len('CHORE: ')) + '\n',
])
def test_accepted(tmp_path, message):
    assert _verdict(tmp_path, message).returncode == 0


@pytest.mark.parametrize('message', [
    'ESTS: demo; add tools/make_demo.py\n',                     # a lost first letter
    'fix the cache\n',
    'BUGFIX:no space after the colon\n',
    'BUGFIX: café\n',
    'CHORE: ' + 'x' * (MAX_LEN - len('CHORE: ') + 1) + '\n',
    'CHORE: x\n\n' + 'y' * (MAX_LEN + 1) + '\n',
])
def test_refused(tmp_path, message):
    assert _verdict(tmp_path, message).returncode != 0
