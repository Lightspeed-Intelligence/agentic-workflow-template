#!/usr/bin/env python3
"""Run the workflow option checks and frozen input scripts without Actions or a model."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / '.github/workflows'
ACTION = ROOT / '.github/actions/run-agent/action.yml'
HOOK = ROOT / '.github/scripts/agentic/run-setup-hook.sh'


def step_script(text, marker):
    block = text.split(marker + '\n', 1)[1].split('\n      - ', 1)[0]
    body = block.split('        run: |\n', 1)[1]
    return textwrap.dedent(re.split(r'^ {0,9}\S', body, maxsplit=1, flags=re.M)[0])


def agent_jobs(text):
    primary, backup = re.findall(r'^  (?:codex|claude)_\w+:\n(.*?)(?=^  [\w-]+:|\Z)', text, re.M | re.S)
    return primary, backup


class Workflow(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)
        self.output = self.tmp / 'outputs'
        self.env = dict(HOME=str(self.tmp), PATH=f'{self.tmp}:{os.environ["PATH"]}',
                        GIT_CONFIG_NOSYSTEM='1', GIT_ALLOW_PROTOCOL='file', GITHUB_OUTPUT=str(self.output),
                        GITHUB_WORKSPACE=str(self.tmp), RUNNER_TEMP=str(self.tmp))
        self.command('git', 'init', '-qb', 'main', 'consumer')

    def command(self, *args, ok=True, **env):
        result = subprocess.run(args, cwd=self.tmp, env=self.env | env, capture_output=True,
                                text=True, timeout=10)
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return result.stdout.strip()

    def test_options(self):
        action = ACTION.read_text()
        for key, default in [('codex_reasoning_effort', 'medium'), ('codex_service_tier', '""')]:
            self.assertRegex(action, rf'\n  {key}:\n    description: [^\n]+\n    required: false\n    default: {default}\n')
        for name, budget in [('question', 45), ('issue-dispatch', 45), ('pr-review', 45),
                             ('implement', 60), ('update-llmdoc', 60)]:
            text = (WORKFLOWS / f'{name}.yml').read_text()
            tier = 'priority' if name == 'pr-review' else '""'
            for key, kind, default in [('setup_timeout_minutes', 'number', 13),
                                       ('agent_timeout_minutes', 'number', budget),
                                       ('codex_reasoning_effort', 'string', 'medium'),
                                       ('codex_service_tier', 'string', tier)]:
                self.assertRegex(text, rf'\n      {key}:\n        description: [^\n]+\n        type: {kind}\n        default: {default}\n')
            primary, backup = agent_jobs(text)
            for job, anchor in [(primary, '&agent_options'), (backup, '*agent_options')]:
                self.assertIn('    steps:\n      - ' + anchor + '\n', job)
                self.assertIn('    timeout-minutes: ${{ inputs.agent_timeout_minutes }}\n', job)
                self.assertIn('SETUP_HOOK_TIMEOUT: ${{ inputs.setup_timeout_minutes }}m', job)
                self.assertIn('timeout-minutes: ${{ fromJSON(steps.options.outputs.setup_step) }}', job)
            for var, source in [('SETUP_MINUTES', 'setup_timeout_minutes'), ('JOB_MINUTES', 'agent_timeout_minutes'),
                                ('HAS_SETUP', "setup_script != ''"), ('EFFORT', 'codex_reasoning_effort'),
                                ('TIER', 'codex_service_tier')]:
                self.assertIn(var + ': ${{ inputs.' + source + ' }}', primary)
            if name != 'pr-review':
                codex = primary.split('provider: codex\n')[1].split('\n      - ', 1)[0]
                for key in ('codex_reasoning_effort', 'codex_service_tier'):
                    self.assertIn(key + ': ${{ inputs.' + key + ' }}', codex)
            script = step_script(primary, '- &agent_options')
            defaults = dict(SETUP_MINUTES='13', JOB_MINUTES=str(budget), HAS_SETUP='true',
                            EFFORT='medium', TIER=tier.strip('"'))
            for values, expected in [({}, 15), (dict(SETUP_MINUTES='20', JOB_MINUTES='60', EFFORT='high', TIER='priority'), 22),
                                     (dict(SETUP_MINUTES='1', JOB_MINUTES='4', EFFORT='low'), 3),
                                     (dict(SETUP_MINUTES='357', JOB_MINUTES='360', EFFORT='xhigh', TIER=''), 359),
                                     (dict(HAS_SETUP='false', JOB_MINUTES='1'), 15)]:
                self.output.write_text('')
                self.command('bash', '-eu', '-c', script, **(defaults | values))
                self.assertEqual(self.output.read_text().strip(), f'setup_step={expected}')
            for var, invalid in [('SETUP_MINUTES', ['-1', '0', '1.5', '358', '1000']),
                                 ('JOB_MINUTES', ['-1', '0', '1.5', '14', '15', '361']),
                                 ('EFFORT', ['', 'default', 'high\n']), ('TIER', ['fast', 'priority\n'])]:
                for value in invalid:
                    self.command('bash', '-eu', '-c', script, ok=False, **(defaults | {var: value}))

    def test_hook_duration(self):
        fake = self.tmp / 'timeout'
        fake.write_text('#!/bin/bash\nprintf "%s" "$3" > "$HOME/duration"\nexit 124\n')
        fake.chmod(0o755)
        (self.tmp / 'install').write_text('exit 0\n')
        prompt = self.tmp / 'prompt'
        for mode in ('review', 'change'):
            for strict in (False, True):
                for duration in ('13m', '20m'):
                    prompt.write_text('base\n')
                    self.command('bash', HOOK, 'install', self.tmp, self.tmp / 'consumer', prompt, mode,
                                 FAIL_ON_SETUP_ERROR=str(strict).lower(), SETUP_HOOK_TIMEOUT=duration, ok=not strict)
                    self.assertEqual((self.tmp / 'duration').read_text(), duration)
                    self.assertEqual('124' in prompt.read_text(), not strict)

    def commit(self, title, **env):
        self.command('git', '-C', 'consumer', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                     'commit', '--allow-empty', '-qm', title, **env)
        return self.command('git', '-C', 'consumer', 'rev-parse', 'HEAD')

    def test_frozen_range(self):
        text = (WORKFLOWS / 'update-llmdoc.yml').read_text()
        primary, backup = agent_jobs(text)
        self.assertEqual(text.count('name: update-llmdoc-input\n          path: ${{ runner.temp }}/agent-input'), 3)
        self.assertIn('range_digest: ${{ steps.meta.outputs.range_digest }}', text)
        self.assertIn('RANGE_DIGEST: ${{ needs.prepare.outputs.range_digest }}', primary)
        prepare = step_script(text, '- name: Prepare event-pinned change range')
        verify = step_script(primary, 'name: Verify frozen document inputs')
        inputs = self.tmp / 'agent-input'
        task, commits = inputs / 'task.json', inputs / 'recent-commits.txt'
        self.commit('old', GIT_COMMITTER_DATE='2000-01-01T00:00:00Z')
        base = self.commit('recent')
        for period, expected in [('24 hours ago', [base]), ('2099-01-01T00:00:00Z', [])]:
            self.output.write_text('')
            self.command('bash', '-eu', '-c', prepare, REPOSITORY='example/repo', TARGET_BRANCH='main', SINCE_PERIOD=period)
            outputs = dict(line.split('=', 1) for line in self.output.read_text().splitlines())
            env = {k.upper(): v for k, v in outputs.items()} | dict(SINCE_PERIOD=period)
            meta = json.loads(task.read_text())
            self.assertEqual((meta['base_sha'], meta['base_ref'], meta['since_period']), (base, 'main', period))
            self.assertTrue(meta['since_epoch'].isdigit())
            self.assertEqual([line.split('\t')[0] for line in commits.read_text().splitlines()], expected)
            for job, anchor in [(primary, '&verify_range'), (backup, '*verify_range')]:
                self.assertIn('ref: ${{ needs.prepare.outputs.base_sha }}', job)
                self.assertLess(job.index('id: setup'), job.index(anchor))
                self.assertLess(job.index(anchor), job.index('uses: ./runtime/.github/actions/run-agent'))
                (self.tmp / 'prompt.txt').unlink(missing_ok=True)
                self.command('bash', '-eu', '-c', step_script(job, '- name: Prepare update contract'))
                prompt = (self.tmp / 'prompt.txt').read_text()
                self.assertIn(f'1. {task}\n2. {commits}\n', prompt)
                for fragment in ('base_ref', 'base_sha', 'since_epoch', '禁止按当前时间重新筛选或扩大范围',
                                 '清单为空', 'INCOMPLETE', 'NO_CHANGES'):
                    self.assertIn(fragment, prompt)
                self.command('bash', '-eu', '-c', verify, **env)
            for field in ('BASE_SHA', 'BASE_REF', 'SINCE_PERIOD', 'RANGE_DIGEST'):
                self.command('bash', '-eu', '-c', verify, ok=False, **(env | {field: 'different'}))
            for path in (task, commits):
                saved = path.with_suffix('.saved')
                path.rename(saved)
                self.command('bash', '-eu', '-c', verify, ok=False, **env)
                path.symlink_to(saved)
                self.command('bash', '-eu', '-c', verify, ok=False, **env)
                path.unlink()
                path.write_text('' if saved.stat().st_size else 'unexpected')
                self.command('bash', '-eu', '-c', verify, ok=False, **env)
                saved.replace(path)
                if os.geteuid() != 0:
                    path.chmod(0)
                    self.command('bash', '-eu', '-c', verify, ok=False, **env)
                    path.chmod(0o600)
            self.commit('later')
            self.command('bash', '-eu', '-c', verify, ok=False, **env)
            self.command('git', '-C', 'consumer', 'checkout', '--detach', '-q', base)
            self.command('bash', '-eu', '-c', verify, **env)


if __name__ == '__main__':
    unittest.main()
