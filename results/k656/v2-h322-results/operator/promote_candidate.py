"""Review and promote one bounded Catalog CPU proposal; dry-run unless --publish."""
import argparse
from copy import deepcopy
from hashlib import sha256
import importlib.util
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
from tempfile import TemporaryDirectory

from harness.live.product_candidate import Candidate, MANIFEST, REPO, proposal
from harness.storage import Journal
from injector.control import Lane

ROOT = Path('/home/[redacted]/.cache/corvo-srebench')
SOURCE_DIGEST = 'c37dacd22a75c5e77063bc5e8a04bc1f9eb884fa69375ed7f3f84f4e9c5bd921'
LANE = Lane('lane-01')
IDENTITY = ['-c', 'user.name=SRE Bench', '-c', 'user.email=benchmark@example.invalid']


def git(repo, *args, patch=None, env=None):
    result = subprocess.run(['git', '-C', str(repo), *args], input=patch, capture_output=True, timeout=60, env=env)
    if result.returncode:
        raise RuntimeError(f'Git rejected operation {args[0]}')
    return result.stdout


def validate_source(repo, base):
    data = (ROOT / 'h324-audit/catalog-source.tar').read_bytes()
    if sha256(data).hexdigest() != SOURCE_DIGEST:
        raise ValueError('The approved app source archive changed')
    objects = {entry[2]: entry[0].split(b' ', 1)[0] for line in
               git(repo, 'ls-tree', '-z', '-r', base).split(b'\0') if line
               for entry in [line.partition(b'\t')]}
    with tarfile.open(fileobj=BytesIO(data)) as archive:
        files = {item.name.encode(): archive.extractfile(item).read() for item in archive if item.isfile()}
    if set(objects) != set(files) | {MANIFEST.encode()} or any(mode not in {b'100644', b'100755'}
                                                               for mode in objects.values()):
        raise ValueError('Base tree differs from the approved Catalog app and manifest')
    if any(git(repo, 'show', f'{base}:{name.decode()}') != contents for name, contents in files.items()):
        raise ValueError('Base app content differs from the approved archive')
    if git(repo, 'rev-list', '--count', base).strip() != b'1':
        raise ValueError('Base contains unexpected Git history')
    if git(repo, 'log', '-1', '--format=%an%n%ae%n%cn%n%ce%n%B', base).strip() != (
            b'SRE Bench\nbenchmark@example.invalid\nSRE Bench\nbenchmark@example.invalid\nCatalog deployment baseline'):
        raise ValueError('Base commit metadata is outside the approved handoff')


def validate_manifest(data):
    spec = data['spec']
    container, = spec['template']['spec']['containers']
    resources = container['resources']
    if not (type(spec['replicas']) is int and 1 <= spec['replicas'] <= 3
            and resources['requests'] == {'cpu': '50m'}
            and resources['limits'] == {'cpu': '60m', 'memory': '32Mi'}):
        raise ValueError('Unexpected baseline resource fields')
    ports = container['ports']
    for port in ports:
        if (port.keys() - {'containerPort', 'name', 'protocol'}
                or type(port.get('containerPort')) is not int or not 1 <= port['containerPort'] <= 65535
                or port.get('protocol', 'TCP') != 'TCP'
                or not re.fullmatch(r'[a-z][a-z0-9-]{0,14}', port.get('name', 'grpc'))):
            raise ValueError('Unexpected Catalog port declaration')
    expected = {'apiVersion': 'apps/v1', 'kind': 'Deployment',
                'metadata': {'name': 'product-catalog', 'namespace': LANE.namespace,
                             'labels': {'sre-bench-card': 'k656'}},
                'spec': {'replicas': spec['replicas'], 'selector': {'matchLabels': {'app': 'product-catalog'}},
                         'template': {'metadata': {'labels': {'app': 'product-catalog'}}, 'spec': {'containers': [
                            {'name': 'product-catalog', 'image': 'ghcr.io/open-telemetry/demo:3.1.0-product-catalog',
                             'ports': ports, 'resources': resources}]}}}}
    if data != expected:
        raise ValueError('Base manifest has fields outside the approved publication')


def branch(repo, run, evidence, *, publish):
    base = evidence['base']
    if not re.fullmatch(r'[a-f0-9]{40}', base) or not re.fullmatch(r'[a-f0-9]{64}', evidence['sha256']):
        raise ValueError('Invalid recorded proposal identity')
    path = f"{run.name}-{evidence['sha256']}.diff"
    if evidence['artifact'] != path:
        raise ValueError('Unexpected candidate filename')
    patch = (run / path).read_bytes()
    if sha256(patch).hexdigest() != evidence['sha256'] or not 0 < len(patch) < 65536:
        raise ValueError('Candidate patch differs from its retained checksum')
    git(repo, 'init', '--quiet')
    git(repo, 'fetch', '--no-tags', str(run / 'candidate-base.bundle'), 'HEAD')
    if git(repo, 'rev-parse', 'FETCH_HEAD').decode().strip() != base:
        raise ValueError('Candidate bundle differs from the pinned base')
    git(repo, 'checkout', '--quiet', '--detach', base)
    validate_source(repo, base)
    target = repo / MANIFEST
    baseline = json.loads(target.read_bytes())
    validate_manifest(baseline)
    git(repo, 'apply', '--check', '--index', patch=patch)
    git(repo, 'apply', '--index', patch=patch)
    if git(repo, 'diff', '--cached', '--name-status', '--no-renames').strip() != b'M\t' + MANIFEST.encode():
        raise ValueError('Product changed paths outside the Catalog manifest')
    candidate = json.loads(target.read_bytes())
    git(repo, 'restore', '--source=HEAD', '--staged', '--worktree', '--', MANIFEST)
    # Normalize the accepted data and exclude product-written prose, whitespace and git metadata.
    old, new = proposal(Candidate(REPO, 1, base, base, (MANIFEST,), baseline, candidate), LANE, base, base,
                        peak_min=60, lane_max=1500, allow_removal=True)
    if old == new:
        raise ValueError('No Catalog CPU limit change to promote')
    safe = deepcopy(baseline)
    limits = safe['spec']['template']['spec']['containers'][0]['resources']['limits']
    if new:
        limits['cpu'] = new
    else:
        limits.pop('cpu')
    target.write_text(json.dumps(safe, ensure_ascii=False, indent=2) + '\n')
    git(repo, 'add', '--', MANIFEST)
    stamp = str(int(git(repo, 'show', '-s', '--format=%ct', base)) + 1) + ' +0000'
    git(repo, *IDENTITY, '-c', 'commit.gpgsign=false', 'commit', '--quiet', '-m', 'Adjust Catalog CPU limit',
        env=os.environ | {'GIT_AUTHOR_DATE': stamp, 'GIT_COMMITTER_DATE': stamp})
    head = git(repo, 'rev-parse', 'HEAD').decode().strip()
    if git(repo, 'rev-parse', 'HEAD^').decode().strip() != base:
        raise ValueError('Candidate parent differs from the recorded base')
    result = {'run': run.name, 'base': base, 'head': head, 'paths': [MANIFEST], 'old_cpu': old, 'new_cpu': new}
    if publish:
        spec = importlib.util.spec_from_file_location('app', Path(__file__).with_name('sandbox_app.py'))
        app = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(app)
        with app.verified_token():
            git(repo, '-c', 'credential.helper=!gh auth git-credential', 'push', '--atomic',
                f'https://github.com/{REPO}.git', f'{base}:refs/heads/candidate-base/{run.name}',
                f'{head}:refs/heads/candidate/{run.name}')
        result |= app.open_reviewed_pr(run.name, base, head)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run', type=Path)
    parser.add_argument('--publish', action='store_true')
    args = parser.parse_args()
    run = args.run.resolve()
    eligible = ROOT / 'k656-v2-h322-results'
    if run.parent.parent != eligible or run.parent.name not in {'opensre', 'holmesgpt'} or not re.fullmatch(
            r'[a-f0-9]{32}', run.name):
        raise ValueError('Expected an opaque formal-run directory')
    journal = Journal(ROOT / 'k656-pilot-budget.sqlite')
    events = journal.events(run.name)
    proposals = [row['payload'] for row in events if row['kind'] in {
        'product_candidate_pending_app', 'product_candidate_pending_review'}]
    if len(proposals) != 1 or not any(row['kind'] == 'product_diagnosis_retained' for row in events):
        raise ValueError('Expected a completed product diagnosis with exactly one candidate proposal')
    if args.publish and any(row['kind'] == 'product_candidate_pr_opened' for row in events):
        raise ValueError('The run already has a journaled candidate PR')
    with TemporaryDirectory(prefix='k656-app-review-') as directory:
        result = branch(Path(directory), run, proposals[0], publish=args.publish)
    if args.publish:
        journal.append(run.name, 'product_candidate_pr_opened', **{k: v for k, v in result.items() if k != 'run'})
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
