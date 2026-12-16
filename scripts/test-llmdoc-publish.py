#!/usr/bin/env python3
"""Offline publication and setup tests with a file-only Git remote and a fake gh."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / '.github/scripts/agentic'
WORKFLOWS = ROOT / '.github/workflows'
BRANCH = 'agentic/update-llmdoc-main'
REF = 'refs/heads/' + BRANCH
MARKER = '<!-- agentic-update-llmdoc:main -->'


class Publication(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.repo = self.tmp / 'source'
        self.remote = self.tmp / 'org/project.git'
        self.env = dict(PATH=f'{self.tmp}:{os.environ["PATH"]}', HOME=str(self.tmp),
                        GIT_CONFIG_NOSYSTEM='1', GIT_ALLOW_PROTOCOL='file', GH_TOKEN='fixture',
                        GITHUB_SERVER_URL=str(self.tmp), REMOTE=str(self.remote), REF=REF)
        self.git(self.tmp, 'init', '--bare', '-q', '-b', 'main', str(self.remote))
        self.git(self.tmp, 'init', '-q', '-b', 'main', str(self.repo))
        (self.repo / 'llmdoc').mkdir()
        self.page = self.repo / 'llmdoc/notes.md'
        self.page.write_text('original\n')
        self.git(self.repo, 'add', '.')
        self.git(self.repo, '-c', 'user.name=Fixture', '-c', 'user.email=test@example.invalid',
                 'commit', '-qm', 'initial')
        self.base = self.git(self.repo, 'rev-parse', 'HEAD')
        self.git(self.repo, 'push', str(self.remote), 'HEAD:main')
        self.env['PRS'] = '[]'
        fake = self.tmp / 'gh'
        fake.write_text('''#!/bin/bash
set -eu
case "$1 $2" in
  'auth setup-git') ;;
  'pr list')
    if [[ -n ${RACE:-} ]]; then git -C "$REMOTE" update-ref "$REF" "$RACE"; fi
    printf '%s\\n' "$PRS" ;;
  'pr create')
    echo create >> "$HOME/calls"
    [[ ! -f "$HOME/fail" ]] || exit 17
    printf '%s\\n' 'https://example.invalid/org/project/pull/1' ;;
  'pr edit') echo edit >> "$HOME/calls" ;;
  'pr view') echo 1 ;;
  *) exit 99 ;;
esac
''')
        fake.chmod(0o755)

    def git(self, cwd, *args):
        return subprocess.run(['git', *args], cwd=cwd, env=self.env, capture_output=True,
                              check=True, text=True).stdout.strip()

    def candidate(self, label, outcome='READY'):
        self.git(self.repo, 'reset', '-q', '--hard', self.base)
        if outcome == 'READY':
            self.page.write_text(label + '\n')
        raw = self.tmp / 'raw.json'
        raw.write_text(json.dumps(dict(description=label, outcome=outcome,
                                       commit_message=label, pr_title=label, pr_body=label, comment_body=label)))
        artifact = self.tmp / label
        subprocess.run(['bash', SCRIPTS / 'package-change-result.sh', raw, self.repo, artifact,
                        self.base, 'codex', 'gpt-6.3-astra', 'update-llmdoc'], cwd=self.tmp,
                       env=self.env, check=True, capture_output=True)
        self.git(self.repo, 'reset', '-q', '--hard', self.base)
        subprocess.run(['bash', SCRIPTS / 'validate-change-artifact.sh', artifact, self.repo,
                        'update-llmdoc'], cwd=self.tmp, env=self.env | {'RUNNER_TEMP': str(self.tmp)},
                       check=True, capture_output=True)
        return json.loads((artifact / 'manifest.json').read_text()).get('candidate_sha')

    def publish(self, label, success=True):
        runner = Path(tempfile.mkdtemp(dir=self.tmp))
        result = subprocess.run(['bash', SCRIPTS / 'publish-change.sh', self.tmp / label,
                                 'org/project', 'main', BRANCH, 'update-llmdoc', runner / 'public.json'],
                                cwd=self.tmp, env=self.env | {'RUNNER_TEMP': str(runner)},
                                capture_output=True, text=True)
        self.assertEqual(result.returncode == 0, success, (result.stdout, result.stderr))
        if success:
            return json.loads((runner / 'public.json').read_text())
        return result.stdout + result.stderr

    def head(self):
        return self.git(self.remote, 'rev-parse', REF)

    def calls(self):
        path = self.tmp / 'calls'
        return path.read_text().splitlines() if path.exists() else []

    def open_pr(self, sha, **overrides):
        pr = dict(number=1, url='https://example.invalid/org/project/pull/1', body='description\n' + MARKER + '\n',
                  baseRefName='main', headRefName=BRANCH, headRefOid=sha, isCrossRepository=False)
        self.env['PRS'] = json.dumps([pr | overrides])

    def test_pending_head_is_not_replaced_even_when_live_base_moves(self):
        first = self.candidate('A')
        self.publish('A')
        self.open_pr(first)
        self.candidate('B')
        for advanced in (False, True):
            if advanced:
                self.git(self.remote, 'update-ref', 'refs/heads/main', first)
            self.assertIn('not merged into frozen base', self.publish('B', False))
            self.assertEqual(self.head(), first)
            self.assertEqual(self.calls(), ['create'])

    def test_retry_repairs_failed_create_then_edits_the_owned_pr(self):
        first = self.candidate('A')
        (self.tmp / 'fail').touch()
        self.publish('A', False)
        self.assertEqual(self.head(), first)
        (self.tmp / 'fail').unlink()
        self.assertEqual(self.publish('A')['pr_number'], 1)
        self.assertEqual(self.head(), first)
        self.open_pr(first)
        self.publish('A')
        self.assertEqual(self.calls(), ['create', 'create', 'edit'])

    def test_merged_branch_is_reusable(self):
        first = self.candidate('A')
        self.publish('A')
        self.git(self.repo, 'checkout', '-q', '--detach', first)
        self.git(self.repo, 'commit', '-qm', 'advance', '--allow-empty')
        self.base = self.git(self.repo, 'rev-parse', 'HEAD')
        self.git(self.repo, 'push', str(self.remote), 'HEAD:main')
        second = self.candidate('B')
        self.publish('B')
        self.assertEqual(self.head(), second)
        self.assertEqual(self.calls(), ['create', 'create'])

    def test_unowned_or_mismatched_pr(self):
        first = self.candidate('A')
        self.publish('A')
        self.candidate('B')
        self.publish('B', False)
        for props in [dict(body='manual'), dict(baseRefName='other'), dict(isCrossRepository=True),
                      dict(headRefName='other'), dict(headRefOid=self.base)]:
            self.open_pr(first, **props)
            self.publish('A', False)
            self.assertEqual(self.head(), first)
        self.assertEqual(self.calls(), ['create'])

    def test_lease_rejects_concurrent_branch_creation_and_movement(self):
        self.candidate('A')
        self.env['RACE'] = self.base
        self.publish('A', False)
        self.assertEqual(self.head(), self.base)
        self.assertEqual(self.calls(), [])
        del self.env['RACE']
        first = self.candidate('B')
        self.git(self.repo, 'push', str(self.remote), f'{first}:refs/heads/other')
        self.env['RACE'] = first
        self.publish('A', False)
        self.assertEqual(self.head(), first)
        self.assertEqual(self.calls(), [])

    def test_notification_status(self):
        workflow = (WORKFLOWS / 'update-llmdoc.yml').read_text()
        self.assertIn('      status: ${{ steps.publish.outputs.status }}', workflow)
        self.assertIn("status: ${{ needs.update.result == 'success' && needs.update.outputs.status == 'success' && 'success' || 'warning' }}", workflow)
        step = workflow.split('      - name: Validate and publish llmdoc update', 1)[1]
        outputs = textwrap.dedent(step[step.index('          public_result='):step.index('          {\n')])
        for name, status in [('READY', 'success'), ('NO_CHANGES', 'success'), ('BLOCKED', 'blocked')]:
            self.candidate(name, name)
            result = self.publish(name)
            self.assertEqual(result['status'], status)
            (self.tmp / 'public-result.json').write_text(json.dumps(result))
            target = self.tmp / 'outputs'
            target.write_text('')
            subprocess.run(['bash', '-eu', '-c', outputs], cwd=self.tmp, check=True,
                           env=self.env | dict(RUNNER_TEMP=str(self.tmp), GITHUB_OUTPUT=str(target)))
            self.assertIn('status=' + status, target.read_text().splitlines())

    def test_setup_modes(self):
        prompt = self.tmp / 'prompt'
        for mode in ('review', 'change'):
            for strict in (False, True):
                env = self.env | dict(FAIL_ON_SETUP_ERROR=str(strict).lower(), SETUP_HOOK_TIMEOUT='0.2s',
                                      RUNNER_TEMP=str(self.tmp))
                for name, body, ok in [('', None, True), ('missing', None, not strict),
                                       ('ok', 'exit 0', True), ('bad', 'exit 7', not strict),
                                       ('slow', 'sleep 2', not strict), ('../invalid', None, False),
                                       ('dirty', 'touch residue; exit 7', False)]:
                    with self.subTest(mode=mode, strict=strict, script=name):
                        if body is not None:
                            (self.tmp / name).write_text(body)
                        prompt.write_text('base\n')
                        result = subprocess.run(['bash', SCRIPTS / 'run-setup-hook.sh', name, self.tmp,
                                                 self.repo, prompt, mode], env=env, cwd=self.tmp,
                                                capture_output=True, text=True, timeout=10)
                        self.assertEqual(result.returncode == 0, ok, result.stderr)
                        if name == 'slow':
                            self.assertIn('124', result.stdout + result.stderr + prompt.read_text())
                        (self.repo / 'residue').unlink(missing_ok=True)

    def test_setup_wiring(self):
        for name in ('pr-review', 'issue-dispatch', 'question', 'implement', 'update-llmdoc'):
            text = (WORKFLOWS / f'{name}.yml').read_text()
            self.assertRegex(text, r'\n      fail_on_setup_error:\n        description: [^\n]+\n        type: boolean\n        default: false\n')
            self.assertIn('setup_outcome: ${{ steps.setup.outcome }}', text)
            self.assertIn("outputs.setup_outcome != 'failure'", text)
            self.assertIn("(!inputs.fail_on_setup_error || inputs.setup_script == '' || needs.claude_", text)
            agents = re.findall(r'^  (?:codex|claude)_\w+:\n(.*?)(?=^  [\w-]+:|\Z)', text, re.M | re.S)
            self.assertEqual(len(agents), 2)
            for agent in agents:
                hook, remainder = agent.split('      - name: Run repository setup script\n')[1].split('      - ', 1)
                self.assertIn('id: setup', hook)
                self.assertIn('FAIL_ON_SETUP_ERROR: ${{ inputs.fail_on_setup_error }}', hook)
                self.assertNotIn('continue-on-error:', hook)
                before_upload = remainder.split('      - name: Upload ', 1)[0]
                self.assertNotIn('if: always()', before_upload)


if __name__ == '__main__':
    unittest.main()
