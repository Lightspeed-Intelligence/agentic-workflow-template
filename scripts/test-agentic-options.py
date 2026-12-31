#!/usr/bin/env python3
"""Offline fixtures for reusable workflow options. No runner credentials or network."""
import base64
import hashlib
import itertools
import json
import os
from pathlib import Path
import re
import runpy
from datetime import datetime, timezone
import subprocess
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / '.github/workflows'
ROUTES = {'pr-review': ('review', 'publish'), 'question': ('answer', 'answer'),
          'issue-dispatch': ('analyze', 'dispatch'), 'implement': ('candidate', 'implement'),
          'update-llmdoc': ('candidate', 'update')}
CACHE_RESTORE = 'actions/cache/restore@55cc8345863c7cc4c66a329aec7e433d2d1c52a9 # v6.1.0'
REVIEW = (WORKFLOWS / 'pr-review.yml').read_text()
HEAD = 'a' * 40


def job(text, name):
    return re.search(rf'^  {name}:\n.*?(?=^  [\w-]+:|\Z)', text, re.M | re.S)[0]


def step_script(block, name):
    step = block.split(f'        name: {name}\n' if name == 'Read trusted cache plan'
                       else f'      - name: {name}\n', 1)[1]
    step = step.split('        run: |\n', 1)[1]
    return textwrap.dedent(re.split(r'^      - |^  \w+:', step, maxsplit=1, flags=re.M)[0])


def fixture_env(tmp):
    return dict(PATH=f'{tmp}:{os.environ["PATH"]}', HOME=str(tmp), RUNNER_TEMP=str(tmp),
                GITHUB_OUTPUT=str(tmp / 'outputs'), GITHUB_STEP_SUMMARY=str(tmp / 'summary'))


class Options(unittest.TestCase):
    def test_scope_and_policy(self):
        for name, default in [('review_drafts', 'false'), ('same_repo_only', 'false'),
                              ('fail_on_blocker', 'true')]:
            self.assertRegex(REVIEW, rf'\n      {name}:\n        description: [^\n]+\n        type: boolean\n        default: {default}\n')
        scope = ("(inputs.review_drafts || github.event.pull_request.draft == false) && "
                 "(!inputs.same_repo_only || github.event.pull_request.head.repo.full_name == github.repository)")
        for name in ('codex_review', 'claude_review', 'publish'):
            header = job(REVIEW, name).split('    steps:', 1)[0]
            self.assertIn(scope, re.search(r'^    if: (.*)$', header, re.M)[1])
        self.assertIn("if: steps.result.outcome == 'success' && inputs.fail_on_blocker", job(REVIEW, 'publish'))

    def test_step_outcomes_and_selection(self):
        for name, (role, final) in ROUTES.items():
            workflow = (WORKFLOWS / f'{name}.yml').read_text()
            producers = [f'claude_{role}', f'codex_{role}']
            if role == 'candidate':
                producers += ['validate_claude', 'validate_codex']
            for producer in producers:
                block = job(workflow, producer)
                self.assertIn("ready: ${{ steps.artifact.outcome == 'success' }}", block)
                self.assertNotIn('    continue-on-error:', block.split('    steps:', 1)[0])
                steps = {m[1]: m[2] for m in re.finditer(
                    r'^        id: (\w+)\n(.*?)(?=^      - |^  \w+:|\Z)', block, re.S | re.M)}
                self.assertIn('uses: actions/upload-artifact@', steps['artifact'])
                self.assertIn('if-no-files-found: error', steps['artifact'])
                if 'claude' in producer:
                    chain = (['install', 'run_review'] if role == 'review' else
                             ['execute'] if producer.startswith('validate_') else ['execute', 'normalize'])
                    for i, key in enumerate([*chain, 'artifact']):
                        self.assertIn('continue-on-error: true', steps[key])
                        if i:
                            self.assertIn(f"if: steps.{chain[i-1]}.outcome == 'success'", steps[key])
                    self.assertIn('GITHUB_STEP_SUMMARY', block)
                else:
                    self.assertNotIn('continue-on-error: true', steps['artifact'])
            publisher = job(workflow, final)
            for producer in producers:
                self.assertNotIn(f'needs.{producer}.result', publisher)
            # Evaluate the actual publisher conditions with every ready/missing combination.
            conditions = re.findall(r'^        if: (.*outputs.ready.*)$', publisher, re.M)
            self.assertIn(len(conditions), (4, 5))
            for flags in itertools.product([False, True], repeat=len(producers)):
                values = dict(zip(producers, flags))
                def truth(expression):
                    for producer, ready in values.items():
                        for op in ('==', '!='):
                            expression = expression.replace(f"needs.{producer}.outputs.ready {op} 'true'",
                                                            str(ready == (op == '==')).lower())
                    expression = expression.replace('always()', 'true')
                    # Only booleans and grouping/logic operators may reach the evaluator.
                    self.assertFalse(re.sub(r'true|false|&&|\|\||[!() ]', '', expression))
                    program = expression.replace('&&', ' and ').replace('||', ' or ').replace('!', 'not ')
                    program = program.replace('true', 'True').replace('false', 'False')
                    return eval(program, {'__builtins__': {}}, {})
                a, b = flags[:2]
                if role == 'candidate':
                    a, b = a and flags[2], b and flags[3]
                expected = [a, not a and b] + [a or b] * (len(conditions) - 3) + [not (a or b)]
                self.assertEqual([truth(c) for c in conditions], expected, (name, flags))
            self.assertIn('exit 1', publisher.split('      - name: Fail when no ', 1)[1])

    def test_cache_wiring(self):
        plans = set()
        for name, (role, _) in ROUTES.items():
            text = (WORKFLOWS / f'{name}.yml').read_text()
            self.assertRegex(text, r'\n      restore_setup_caches:\n        description: [^\n]+\n        type: boolean\n        default: false')
            primary = job(text, f'claude_{role}')
            backup = job(text, f'codex_{role}')
            plan = primary[primary.index('      - &cache_plan'):primary.index('      - name: Run repository setup script')]
            source = '.trusted-base' if name == 'pr-review' else 'consumer'
            self.assertIn(f'SOURCE: {source}\n', plan)
            self.assertNotIn('secrets.', plan)
            self.assertNotRegex(text, r'uses: actions/cache(?:@|/save)')
            self.assertEqual(text.count('uses: actions/cache/restore@'), 3, name)
            self.assertIn('if: inputs.restore_setup_caches\n', plan)
            runtime = '.trusted-policy' if name == 'pr-review' else 'runtime'
            self.assertIn(f'CACHE_RUNTIME: {runtime}\n', plan)
            self.assertIn('python3 -I -B "$GITHUB_WORKSPACE/$CACHE_RUNTIME/.github/scripts/agentic/cache-plan.py"', plan)
            plans.add(plan.replace(f'SOURCE: {source}', 'SOURCE: repo')
                      .replace(f'CACHE_RUNTIME: {runtime}', 'CACHE_RUNTIME: runtime'))
            self.assertLess(primary.index('- name: Prepare '), primary.index('- &cache_plan'))
            self.assertLess(backup.index('- name: Prepare '), backup.index('- *cache_plan'))
            for i in range(3):
                step = plan.split(f'      - &restore_{i}\n', 1)[1].split('\n      - ', 1)[0]
                self.assertIn(f'        uses: {CACHE_RESTORE}\n', step, name)
                self.assertIn('if: inputs.restore_setup_caches &&', step)
                for field in ('path', 'key', 'prefixes'):
                    self.assertIn(f'outputs.groups)[{i}].{field}', step)
                self.assertNotIn('lookup-only:', step)
                self.assertNotIn('fail-on-cache-miss:', step)
                self.assertLess(backup.index(f'- *restore_{i}'), backup.index('- name: Run repository setup script'))
        self.assertEqual(len(plans), 1)

    def test_trusted_cache_manifest(self):
        script = step_script(job(REVIEW, 'claude_review'), 'Read trusted cache plan')
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            base = tmp / '.trusted-base'
            base.mkdir()
            (tmp / '.trusted-policy').symlink_to(ROOT, target_is_directory=True)
            def git(*args):
                subprocess.run(['git', *args], cwd=base, check=True, capture_output=True, env=fixture_env(tmp))
            git('init', '-q')
            (base / 'setup.sh').write_text('exit 0\n')
            (base / 'alias.sh').symlink_to('setup.sh')
            manifest = base / '.github/agentic/caches.json'
            manifest.parent.mkdir(parents=True)
            groups = [dict(key=f'{group}-v1', path=f'~/.cache/{group}', restore_keys=['v1-', 'v0-'])
                      for group in ('deps', 'tools', 'assets')]
            def check(data, setup='setup.sh', ok=False):
                manifest.write_text(data)
                git('add', '-A')
                git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                    '-c', 'commit.gpgsign=false', 'commit', '--allow-empty', '-qm', 'fixture')
                manifest.write_text('untrusted working copy')
                env = fixture_env(tmp) | {'SOURCE': '.trusted-base', 'SETUP': setup,
                                          'GITHUB_WORKSPACE': str(tmp), 'CACHE_RUNTIME': '.trusted-policy',
                                          'RUNNER_OS': 'Linux'}
                result = subprocess.run(['bash', '-c', script], env=env, cwd=tmp, capture_output=True)
                self.assertEqual(result.returncode == 0, ok, result.stderr)
            check(json.dumps(groups), ok=True)
            output = (tmp / 'outputs').read_text().splitlines()
            self.assertEqual(len(output), 1)
            self.assertEqual(json.loads(output[0].removeprefix('groups=')), [
                dict(key=g['key'], path=g['path'], prefixes='v1-\nv0-') for g in groups])
            for setup in ['', 'missing', '../setup.sh', 'alias.sh']:
                check(json.dumps(groups), setup)
            for bad in [[], groups * 2, [{'path': '~/.cache/../escape', 'key': 'a'}],
                        [dict(groups[0], key='a\nb')], [dict(groups[0], restore_keys=['a\nb'])]]:
                check(json.dumps(bad))
            check(json.dumps(groups) * 2)
            check(json.dumps(groups[:1]), ok=True)

    def test_cache_roots_and_keys(self):
        script = step_script(job(REVIEW, 'claude_review'), 'Read trusted cache plan')
        runtime = ROOT / '.github/scripts/agentic/cache-plan.py'
        plan = runpy.run_path(str(runtime))
        self.assertEqual(plan['iso_week'](datetime(2021, 1, 1, tzinfo=timezone.utc)), '2020-W53')
        self.assertEqual(plan['iso_week'](datetime.fromisoformat('2024-12-30T01:00:00+02:00')), '2024-W52')
        self.assertEqual(plan['iso_week'](datetime(2024, 12, 30, tzinfo=timezone.utc)), '2025-W01')
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d).resolve()
            ws, temp = tmp / 'work', tmp / 'temp'
            base = ws / '.trusted-base'
            temp.mkdir()
            (base / '.github/agentic').mkdir(parents=True)
            (ws / '.trusted-policy').symlink_to(ROOT, target_is_directory=True)
            env = fixture_env(tmp) | dict(SOURCE='.trusted-base', SETUP='setup.sh',
                CACHE_RUNTIME='.trusted-policy', GITHUB_WORKSPACE=str(ws), RUNNER_TEMP=str(temp), RUNNER_OS='Linux')
            manifest = base / '.github/agentic/caches.json'
            (base / 'setup.sh').write_text('exit 0\n')
            (base / 'deps.lock').write_bytes(b'trusted\n')
            (base / 'link.lock').symlink_to('deps.lock')
            (ws / 'deps.lock').write_bytes(b'PR head\n')
            (ws / 'setup.sh').write_text('project script\n')
            (ws / '.occupied').mkdir()
            (ws / '.alias').symlink_to(temp, target_is_directory=True)
            (temp / '.dangling').symlink_to(tmp / 'absent')
            (tmp / '.cache').mkdir()
            (tmp / '.cache/bad').symlink_to(ws)

            def git(*args):
                subprocess.run(['git', *args], cwd=base, env=env, capture_output=True, check=True)

            git('init', '-q')
            git('add', 'deps.lock', 'link.lock', 'setup.sh')
            def resolve(groups, valid=True):
                manifest.write_text(json.dumps(groups))
                git('add', '.github/agentic/caches.json')
                git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', '-c',
                    'commit.gpgsign=false', 'commit', '--allow-empty', '-qm', 'fixture')
                (base / 'deps.lock').write_bytes(b'modified checkout\n')
                output = tmp / 'outputs'
                output.unlink(missing_ok=True)
                r = subprocess.run(['bash', '-c', script], env=env, cwd=ws, capture_output=True)
                if not valid:
                    self.assertNotEqual(r.returncode, 0, groups)
                    self.assertFalse(output.exists())
                    return
                self.assertEqual(r.returncode, 0, r.stderr)
                return json.loads(output.read_text().removeprefix('groups='))

            groups = [dict(root='runner.temp', path='.tools/v2', key='{runner.os}-v2-{hashFiles:deps.lock}',
                           restore_keys=['{runner.os}-v2-', '{runner.os}-{hashFiles:deps.lock}-']),
                      dict(root='github.workspace', path='.assets', key='res-{iso_week}'),
                      dict(root='github.workspace', path='build/.deps', relative=True, key='deps-v1')]
            got = resolve(groups)
            digest = hashlib.sha256(hashlib.sha256(b'trusted\n').digest()).hexdigest()
            self.assertEqual(got[0]['key'], 'Linux-v2-' + digest)
            self.assertEqual(got[0]['prefixes'], 'Linux-v2-\nLinux-' + digest + '-')
            self.assertRegex(got[1]['key'], r'^res-\d{4}-W\d{2}$')
            # Cache versions depend on the original path strings, not just resolved locations.
            def version(path):
                return hashlib.sha256('|'.join([path, 'zstd-without-long', '1.0']).encode()).hexdigest()
            saved = [str(temp / '.tools/v2'), str(ws / '.assets'), 'build/.deps']
            self.assertEqual([g['path'] for g in got], saved)
            self.assertEqual([version(g['path']) for g in got], list(map(version, saved)))
            self.assertNotEqual(version(got[2]['path']), version(str(ws / 'build/.deps')))
            for name in ('', '.', '..', './dir', '/abs', 'a/../b', 'a//b', 'a/', 'a*', 'a?b',
                         '.alias/x', '.occupied', '.git/config', '.trusted-base', 'consumer',
                         'runtime', 'setup.sh', 'review-output', 'a\nb', '../temp', '_actions'):
                resolve([dict(groups[1], path=name)], False)
            for name in ('_runner_file_commands', 'codex-home', 'agent-input', '.dangling/x', 'prompt.txt'):
                resolve([dict(groups[0], path=name)], False)
            for key in ('{env.HOME}', '{hashFiles:../deps.lock}', '{hashFiles:link.lock}',
                        '{hashFiles:missing}', '{hashFiles:*.lock}', '$(id)', 'x'*513):
                resolve([dict(groups[1], key=key)], False)
            for invalid in ([dict(groups[0], relative=True)], [dict(groups[0], root='other')],
                            [dict(path='~/.cache/bad/x', key='v1')],
                            [groups[1], dict(groups[1], path='.assets/fonts')]):
                resolve(invalid, False)

    def test_example_installer(self):
        example = (ROOT / 'docs/agentic-options.md').read_text().split('```bash\n', 1)[1].split('```', 1)[0]
        digest = hashlib.sha256(b'verified').hexdigest()
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            env = fixture_env(tmp)
            fake = tmp / 'curl'
            fake.write_text('#!/bin/bash\nset -eu\nwhile [[ $1 != --output ]]; do shift; done\nprintf \'%s\' "${PAYLOAD:-verified}" > "$2"\nprintf x >> "$HOME/downloads"\n')
            fake.chmod(0o755)
            target = tmp / '.cache/resources/data.bin'
            def install(valid=True):
                result = subprocess.run(['bash', '-c', example.replace('<SHA256>', digest)],
                                        cwd=tmp, env=env, capture_output=True)
                self.assertEqual(result.returncode == 0, valid)
            # A hit must supply usable bytes without invoking the installer.
            target.parent.mkdir(parents=True)
            target.write_bytes(b'verified')
            install()
            self.assertEqual(target.read_bytes(), b'verified')
            self.assertFalse((tmp / 'downloads').exists())

            target.unlink()
            install()
            self.assertEqual(target.read_bytes(), b'verified')
            self.assertEqual((tmp / 'downloads').read_text(), 'x')
            target.write_bytes(b'stale')
            env['PAYLOAD'] = 'wrong'
            install(False)
            self.assertEqual(target.read_bytes(), b'stale')
            del env['PAYLOAD']
            install()
            self.assertEqual(target.read_bytes(), b'verified')
            self.assertEqual((tmp / 'downloads').read_text(), 'xxx')

    def test_comment_upsert(self):
        publisher = job(REVIEW, 'publish')
        self.assertIn('github.event.pull_request.head.sha', publisher.split('    runs-on:', 1)[0])
        body = step_script(publisher, 'Validate and publish review comment')
        script = body.replace('${{ github.event.pull_request.head.sha }}', HEAD)
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            fake = tmp / 'gh'
            fake.write_text('''#!/bin/bash
set -eu
case "$*" in
  'api --paginate --slurp repos/org/project/issues/7/comments?per_page=100') cat pages ;;
  'api --method PATCH repos/org/project/issues/comments/'*) printf '%s' "$4" > target ;;
  'pr comment 7 --repo org/project --body-file '*) printf 'new' > target ;;
  *) exit 9 ;;
esac
''')
            fake.chmod(0o755)
            env = fixture_env(tmp) | dict(PR_NUMBER='7', REVIEW_HEAD=HEAD,
                GITHUB_REPOSITORY='org/project', REVIEW_FILE='input.json',
                GITHUB_RUN_NUMBER='10', GITHUB_RUN_ID='110', GITHUB_RUN_ATTEMPT='2')
            result = dict(description='review', review_status='COMPLETE', conclusion='COMMENT',
                          critical_count=0, important_count=0, suggestion_count=1,
                          comment_body='updated', reviewer='codex', model='gpt-6.3-astra')
            (tmp / 'input.json').write_text(json.dumps(result))
            def publish(pages, target):
                (tmp / 'target').unlink(missing_ok=True)
                (tmp / 'outputs').unlink(missing_ok=True)
                (tmp / 'pages').write_text(json.dumps(pages))
                r = subprocess.run(['bash', '-e', '-c', script], cwd=tmp, env=env, capture_output=True)
                if target == 'stale':
                    self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertFalse((tmp / 'target').exists())
                    self.assertEqual((tmp / 'outputs').read_text().splitlines(), ['stale=true'])
                elif target is None:
                    self.assertNotEqual(r.returncode, 0)
                    self.assertFalse((tmp / 'target').exists())
                else:
                    self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertEqual((tmp / 'target').read_text(), target)
            publish([[]], 'new')
            posted = (tmp / 'review-comment.md').read_text()
            marker = re.search(r'<!-- pr-review-state:v1:(\S+) -->\s*\Z', posted)[1]
            state = json.loads(base64.b64decode(marker))
            self.assertEqual(state['head'], HEAD)
            order = ('run_number', 'run_id', 'run_attempt')
            self.assertEqual(tuple(state[k] for k in order), (10, 110, 2))
            self.assertEqual(publisher.count("steps.result.outputs.stale != 'true'"), 2)
            trusted = dict(id=12, body=posted, user=dict(type='Bot', login='github-actions[bot]'),
                           performed_via_github_app=dict(slug='github-actions'))
            other = base64.b64encode(json.dumps(state | {'head': 'b'*40}).encode()).decode()
            decoys = [dict(trusted, id=20, user=dict(type='User', login='person')),
                      dict(trusted, id=21, performed_via_github_app=None),
                      dict(trusted, id=22, body=posted.replace(marker, other)),
                      dict(trusted, id=23, body=posted + 'quote'),
                      dict(trusted, id=24, body=posted.replace(marker, 'invalid'))]
            publish([decoys], 'new')
            publish([[dict(trusted, id=1)], [trusted, *decoys]], 'repos/org/project/issues/comments/12')
            self.assertEqual(json.loads((tmp / 'patch.json').read_text())['body'], posted)
            def previous(fields, cid=12):
                old = {k: v for k, v in state.items() if k not in order}
                old.update(fields)
                encoded = base64.b64encode(json.dumps(old).encode()).decode()
                return dict(trusted, id=cid, body=posted.replace(marker, encoded))

            existing = 'repos/org/project/issues/comments/12'
            publish([[previous({})]], existing)  # legacy marker
            publish([[previous(dict(run_number=10, run_id=110, run_attempt=1))]], existing)
            publish([[previous(dict(run_number=9, run_id=109, run_attempt=99))]], existing)
            publish([[previous(dict(run_number=10))]], None)
            # Run 10 reported a major issue; a late approval must never replace it.
            major = previous(dict(run_number=10, run_id=110, run_attempt=2,
                                  conclusion='REQUEST_CHANGES', important_count=1, suggestion_count=0))
            (tmp / 'input.json').write_text(json.dumps(dict(result, conclusion='APPROVE', suggestion_count=0)))
            env.update(GITHUB_RUN_NUMBER='9', GITHUB_RUN_ID='109', GITHUB_RUN_ATTEMPT='1')
            publish([[major]], 'stale')
            env['GITHUB_RUN_ATTEMPT'] = '99'
            publish([[major], [previous({}, cid=99)]], 'stale')
            env.update(GITHUB_RUN_NUMBER='10', GITHUB_RUN_ID='110', GITHUB_RUN_ATTEMPT='1')
            publish([[major]], 'stale')
            env['GITHUB_RUN_ATTEMPT'] = '3'
            publish([[major]], existing)
            publish([], None)
            publish([{'error': True}], None)


if __name__ == '__main__':
    unittest.main()
