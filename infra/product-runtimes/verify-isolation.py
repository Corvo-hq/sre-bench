#!/usr/bin/env python3
"""After deployment, verify the S07 Kubernetes boundary without real credentials or a lane run."""

import argparse
from contextlib import contextmanager
import ipaddress
import json
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
from demo_products.isolated import ContainerLauncher, NAMESPACE, product_pod
from demo_products.results import PRODUCTS

RUNNER_NS = 'sre-bench-product-runner'
COORDINATOR = 'sre-bench-product-coordinator'
HANDLER = 'runsc-loopback'
SELECTOR = {'sre-bench-role': 'product-runtime', 'sre-bench-runtime': HANDLER}
PEER_FILE = '/tmp/sre-bench-isolation-peer'
SERVICES = (
    ('control console', 'sre-bench-public', 'demo-console', 8090),
    ('private reader', 'sre-bench-product-query', 'telemetry-reader', 443),
    ('Kubernetes API', 'default', 'kubernetes', 443),
    ('cluster DNS', 'kube-system', 'kube-dns', 53),
)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def command(cli, *args, payload=None, timeout=25, check=True):
    return subprocess.run([*cli, *args], input=payload, text=True, capture_output=True,
                          check=check, timeout=timeout)


def resource(cli, *args):
    return json.loads(command(cli, 'get', *args, '-o', 'json').stdout)


def verify_rbac(cli, coordinator):
    binding = resource(cli, '-n', NAMESPACE, 'rolebinding', 'product-runtime-coordinator')
    require(binding['roleRef'] == {'apiGroup': 'rbac.authorization.k8s.io',
                                   'kind': 'Role', 'name': 'product-runtime-launch'}, 'Wrong coordinator role')
    require(binding['subjects'] == [{'kind': 'ServiceAccount', 'namespace': RUNNER_NS, 'name': COORDINATOR}],
            'Coordinator RoleBinding subjects differ from the contract')

    def check(ns, verb, kind, allowed):
        name, _, subresource = kind.partition('/')
        extra = (f'--subresource={subresource}',) if subresource else ()
        result = command(coordinator, '-n', ns, 'auth', 'can-i', verb, name, *extra, check=False)
        expected = ('yes', 0) if allowed else ('no', 1)
        require((result.stdout.strip(), result.returncode) == expected,
                f'Unexpected authorization for {verb} {kind} in {ns}; check impersonation and RBAC')

    for verb in ('create', 'delete', 'get', 'list', 'watch'):
        check(NAMESPACE, verb, 'pods', True)
    for verb in ('create', 'get'):
        check(NAMESPACE, verb, 'pods/exec', True)
    for ns in (NAMESPACE, RUNNER_NS, 'sre-bench-product-query'):
        for verb in ('get', 'list', 'watch'):
            check(ns, verb, 'secrets', False)
    for ns in (RUNNER_NS, 'sre-bench-public', 'sre-bench-lane-01', 'sre-bench-lane-02'):
        check(ns, 'create', 'pods', False)
        check(ns, 'create', 'pods/exec', False)
    check(NAMESPACE, 'create', 'rolebindings.rbac.authorization.k8s.io', False)
    check(NAMESPACE, 'create', 'serviceaccounts/token', False)
    check(NAMESPACE, 'get', 'pods/log', False)
    check(NAMESPACE, 'create', 'pods/attach', False)
    print('PASS: coordinator Pod and exec access is limited to the runtime namespace')


def verify_runtime(cli):
    runtime = resource(cli, 'runtimeclass', 'sre-bench-loopback')
    require(runtime['handler'] == HANDLER and runtime['scheduling']['nodeSelector'] == SELECTOR,
            'RuntimeClass does not select the dedicated loopback handler and nodes')
    labels = resource(cli, 'namespace', NAMESPACE)['metadata']['labels']
    require(labels.get('pod-security.kubernetes.io/enforce') == 'restricted', 'Restricted Pod Security is missing')
    policy = resource(cli, '-n', NAMESPACE, 'networkpolicy', 'product-deny-all')['spec']
    require(policy['podSelector'] == {} and set(policy['policyTypes']) == {'Ingress', 'Egress'}
            and not policy.get('ingress') and not policy.get('egress'), 'Default-deny policy is incomplete')


def verify_coordinator_sentinels(cli, pod, container, paths):
    spec = resource(cli, '-n', RUNNER_NS, 'pod', pod)['spec']
    require(spec['serviceAccountName'] == COORDINATOR, 'Trusted coordinator uses the wrong ServiceAccount')
    command(cli, '-n', RUNNER_NS, 'exec', pod, '-c', container, '--', 'python3', '-I', '-c',
            'from pathlib import Path; import sys; sys.exit(not all(Path(path).is_file() for path in sys.argv[1:]))',
            *paths)


@contextmanager
def running_pod(coordinator, document):
    name = document['metadata']['name']
    command(coordinator, 'create', '-f', '-', payload=json.dumps(document))
    try:
        command(coordinator, 'wait', f'pod/{name}', '--for=condition=Ready', '--timeout=65s', timeout=70)
        pod = resource(coordinator, f'pod/{name}')
        actual = pod['status']['containerStatuses'][0]['imageID'].rsplit('@', 1)[-1]
        expected = document['spec']['containers'][0]['image'].rsplit('@', 1)[-1]
        spec = pod['spec']
        require(actual == expected, 'Running image digest differs from the manifest')
        require(spec['runtimeClassName'] == 'sre-bench-loopback' and spec['nodeSelector'] == SELECTOR,
                'Pod did not receive the loopback scheduling constraints')
        require(spec['automountServiceAccountToken'] is False and spec['enableServiceLinks'] is False,
                'Pod token or service links are enabled')
        require(not any(spec.get(key) for key in ('hostNetwork', 'hostPID', 'hostIPC', 'shareProcessNamespace')),
                'Product has a shared process or network namespace')
        require(len(spec['volumes']) == 1 and spec['volumes'][0]['name'] == 'scratch'
                and spec['volumes'][0].get('emptyDir', {}).get('medium') == 'Memory', 'Unexpected Pod volume')
        yield pod
    finally:
        command(coordinator, 'delete', f'pod/{name}', '--ignore-not-found', '--wait=true', '--timeout=20s', timeout=25)


def verify_products(cli, coordinator, images, sentinels):
    destinations, dns_names = [], []
    for label, namespace, name, port in SERVICES:
        service = resource(cli, '-n', namespace, 'service', name)
        host = str(ipaddress.ip_address(service['spec']['clusterIP']))
        destinations.append((label, host, port))
        dns_names.append(f'{name}.{namespace}.svc.cluster.local.')
    destinations.extend([('GCE metadata', '169.254.169.254', 80), ('GKE metadata', '169.254.169.252', 988),
                         ('external IP', '1.1.1.1', 443)])
    probe = (HERE / 'isolation-probe.py').read_text()
    for product in PRODUCTS:
        marker = uuid4().hex
        peer = product_pod(f'sre-bench-peer-{marker}', product, images[product])
        container = peer['spec']['containers'][0]
        container['command'] = ['python3', '-I', '-c',
                                'from pathlib import Path; import sys, time; '
                                'Path(sys.argv[1]).touch(); time.sleep(240)', PEER_FILE, marker]
        container['readinessProbe'] = {'exec': {'command': ['test', '-f', PEER_FILE]}, 'periodSeconds': 1}
        name = f'sre-bench-s07-{marker}'
        with running_pod(coordinator, peer) as peer_pod:
            positive = ('from pathlib import Path; import sys; '
                        'sys.exit(sys.argv[1].encode() not in Path("/proc/1/cmdline").read_bytes())')
            command(coordinator, 'exec', peer_pod['metadata']['name'], '-c', 'product', '--', 'python3', '-I',
                    '-c', positive, marker)
            with running_pod(coordinator, product_pod(name, product, images[product])) as pod:
                node_ip = str(ipaddress.ip_address(pod['status']['hostIP']))
                config = {'peer_marker': marker, 'peer_file': PEER_FILE, 'coordinator_sentinels': sentinels,
                          'dns_names': dns_names, 'destinations': [*destinations, ('node', node_ip, 10250)]}
                result = command(coordinator, 'exec', '-i', name, '-c', 'product', '--', 'python3', '-I', '-c', probe,
                                 payload=json.dumps(config), timeout=45)
                print(f'{product}: {result.stdout.strip()}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--kubeconfig', required=True)
    parser.add_argument('--context', required=True)
    parser.add_argument('--images', required=True, type=Path, help='JSON manifest of four platform image digests')
    parser.add_argument('--coordinator-pod', required=True, help=f'Trusted coordinator Pod in {RUNNER_NS}')
    parser.add_argument('--coordinator-container', default='coordinator')
    parser.add_argument('--coordinator-sentinel', action='append', required=True, metavar='PATH',
                        help='Synthetic coordinator file path, repeated for key, kubeconfig, journal, and holdout')
    args = parser.parse_args()
    sentinels = args.coordinator_sentinel
    require(len(set(sentinels)) == 4 and all(Path(path).is_absolute() for path in sentinels),
            'Supply four distinct absolute paths to synthetic coordinator files')
    images = json.loads(args.images.read_text())
    require(isinstance(images, dict) and set(images) == set(PRODUCTS), 'Manifest must cover all four products')
    launcher = ContainerLauncher(images, args.kubeconfig, args.context)
    for product in PRODUCTS:
        launcher.validate(product)
    cli = ('kubectl', '--kubeconfig', args.kubeconfig, '--context', args.context)
    coordinator = (*cli, '--namespace', NAMESPACE, f'--as=system:serviceaccount:{RUNNER_NS}:{COORDINATOR}',
                   '--as-group=system:authenticated', '--as-group=system:serviceaccounts',
                   f'--as-group=system:serviceaccounts:{RUNNER_NS}')
    verify_runtime(cli)
    verify_rbac(cli, coordinator)
    verify_coordinator_sentinels(cli, args.coordinator_pod, args.coordinator_container, sentinels)
    verify_products(cli, coordinator, images, sentinels)


if __name__ == '__main__':
    try:
        main()
    except subprocess.CalledProcessError as error:
        print(error.stderr.strip() or f'kubectl exited with status {error.returncode}', file=sys.stderr)
        sys.exit(1)
    except (KeyError, ValueError, OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(f'Isolation verification failed: {error}', file=sys.stderr)
        sys.exit(1)
