"""Build read-only restore inputs in a trusted, event-pinned checkout."""
import hashlib
import json
import os
import re
import subprocess
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path


def require(ok, message):
    if not ok:
        raise SystemExit('::error::Invalid cache plan: ' + message)


def parts(value):
    require(isinstance(value, str) and len(value) <= 512 and
            all(re.fullmatch(r'[a-zA-Z0-9._+-]+', x) and x not in ('.', '..')
                for x in value.split('/')), 'expected normalized relative path')
    return value.split('/')


def blob(name):
    parts(name)

    def git(*args):
        return subprocess.check_output(['git', '--literal-pathspecs', *args], stderr=subprocess.DEVNULL)

    try:
        entry = git('ls-tree', '-z', 'HEAD', '--', name)
        require(entry.startswith((b'100644 blob ', b'100755 blob ')), 'expected trusted regular file')
        return git('cat-file', 'blob', 'HEAD:' + name)
    except subprocess.CalledProcessError:
        require(False, 'trusted file unavailable')


@lru_cache(maxsize=16)
def native_hash(name):
    # hashFiles folds binary file digests into an outer SHA-256, even for one file.
    return hashlib.sha256(hashlib.sha256(blob(name)).digest()).hexdigest()


def iso_week(now):
    return now.astimezone(timezone.utc).strftime('%G-W%V')


def expand(value, week):
    require(isinstance(value, str) and 0 < len(value) <= 1024, 'expected a key template')
    value = value.replace('{runner.os}', os.environ.get('RUNNER_OS', '{runner.os}')).replace('{iso_week}', week)
    value = re.sub(r'\{hashFiles:([^{}]+)\}', lambda m: native_hash(m[1]), value)
    require(re.fullmatch(r'[A-Za-z0-9_.+-]{1,512}', value), 'unknown placeholder or invalid key')
    return value


def location(group):
    name = group.get('path')
    root = group.get('root', 'home.cache')
    require(isinstance(name, str), 'expected a cache path')
    if root == 'home.cache':
        require(name.startswith('~/.cache/'), 'expected ~/.cache/ subdirectory')
        item = parts(name[len('~/.cache/'):])
        parent = Path.home() / '.cache'
        # actions/cache uses the literal path input in its version digest.
        display = name
        require(not parent.is_symlink(), 'cache root is a symbolic link')
    else:
        require(root in ('runner.temp', 'github.workspace'), 'unknown root')
        item = parts(name)
        variable = 'RUNNER_TEMP' if root == 'runner.temp' else 'GITHUB_WORKSPACE'
        parent = Path(os.environ[variable])
        require(parent.is_absolute() and parent.is_dir() and parent.resolve() == parent, 'invalid runner root')
        first = item[0].lower()
        reserved = {
            'consumer', 'runtime', 'review-output', 'agent-input', 'agent-result', 'candidate',
            'public-result.json', 'raw-result.json', 'pr.json', 'result-schema.json', 'prompt.txt',
            'validated-candidate', 'setup-hook.log', 'patch.json', 'payload.json', 'comment.md',
            'github_env', 'github_output', 'github_path', 'github_state', 'github_step_summary',
        }
        require(first not in reserved and not first.startswith(('_', '.git', '.trusted', '.review', '.ssh',
                '.aws', '.config', '.gnupg', '.claude', '.codex', 'codex-', 'claude-', 'agentic-',
                'review-', 'cache-plan.', 'pr-', 'result-', '.runner', '.actions', '.env', '.docker', '.azure', '.kube')),
                'reserved path')
        # Never restore into a pre-existing tree controlled by the checkout or the runner.
        require(not os.path.lexists(parent / item[0]), 'new roots require a vacant top-level directory')
        display = str(parent / name)
    relative = group.get('relative', False)
    require(type(relative) is bool and (not relative or root == 'github.workspace'), 'invalid relative mode')
    current = parent
    for part in item:
        current /= part
        require(not current.is_symlink() and (not current.exists() or current.is_dir()), 'unsafe cache path')
    require(current.resolve().is_relative_to(parent.resolve()), 'escaped root')
    require(not any(ch in display for ch in '\r\n*?[]!'), 'unsafe expanded root')
    return current, name if relative else display


def build_plan(manifest, now):
    require(isinstance(manifest, list) and 1 <= len(manifest) <= 3, 'expected one to three groups')
    week = iso_week(now)
    paths, plan = [], []
    for group in manifest:
        require(isinstance(group, dict), 'expected a group object')
        path, display = location(group)
        require(not any(path.is_relative_to(p) or p.is_relative_to(path) for p in paths), 'overlapping groups')
        paths.append(path)
        prefixes = group.get('restore_keys', [])
        require(isinstance(prefixes, list) and len(prefixes) < 10, 'expected fewer than ten restore keys')
        plan.append(dict(path=display, key=expand(group.get('key'), week),
                         prefixes='\n'.join(expand(prefix, week) for prefix in prefixes)))
    return plan


def main():
    setup = os.environ['SETUP']
    parts(setup)
    script = Path.cwd() / setup
    require(script.is_file() and script.resolve() == script and script.read_bytes() == blob(setup),
            'expected a trusted setup script')
    manifest = json.loads(blob('.github/agentic/caches.json'))
    plan = build_plan(manifest, datetime.now(timezone.utc))
    with open(os.environ['GITHUB_OUTPUT'], 'a') as out:
        print('groups=' + json.dumps(plan, separators=(',', ':')), file=out)


if __name__ == '__main__':
    main()
