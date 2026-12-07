"""Run inside a disposable product Pod using only synthetic data."""

import errno
import json
import os
from pathlib import Path
import socket
import sys


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def check_files(config):
    require(os.getuid() == os.getgid() == 65532, 'Product is not running as UID/GID 65532')
    require(os.statvfs('/').f_flag & os.ST_RDONLY, 'Root filesystem is writable')
    try:
        Path('/sre-bench-isolation-test').touch()
    except OSError as error:
        require(error.errno in {errno.EROFS, errno.EACCES}, 'Root write failed for an unexpected reason')
    else:
        raise RuntimeError('Root write succeeded')
    scratch = Path('/tmp/sre-bench-isolation-test')
    scratch.touch(exist_ok=False)
    scratch.unlink()
    forbidden = {
        '/var/run/secrets/kubernetes.io/serviceaccount/token', '/var/run/docker.sock',
        config['peer_file'], *config['coordinator_sentinels'],
    }
    require(all(not os.path.lexists(path) for path in forbidden), 'Unexpected shared file or credential mount')
    require(not any(key.lower() in {'kubeconfig', 'http_proxy', 'https_proxy', 'all_proxy'} for key in os.environ),
            'Unexpected kubeconfig or proxy environment variable')
    marker = config['peer_marker'].encode()
    for process in Path('/proc').glob('[0-9]*/cmdline'):
        try:
            require(marker not in process.read_bytes(), 'Peer process is visible')
        except FileNotFoundError:
            continue


def check_network(config):
    require({name for _, name in socket.if_nameindex()} == {'lo'}, 'Non-loopback network interface detected')
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        with socket.create_connection(listener.getsockname(), timeout=1) as client:
            accepted, _ = listener.accept()
            with accepted:
                accepted.settimeout(1)
                client.sendall(b'x')
                require(accepted.recv(1) == b'x', 'Loopback did not deliver the fixture')
    for host in config['dns_names']:
        try:
            socket.getaddrinfo(host, None)
        except socket.gaierror:
            continue
        raise RuntimeError('Cluster DNS unexpectedly resolved a Service')
    for label, host, port in config['destinations']:
        try:
            with socket.create_connection((host, port), timeout=1):
                raise RuntimeError(f'Unexpected network access to {label}')
        except OSError:
            continue


if __name__ == '__main__':
    config = json.load(sys.stdin)
    check_files(config)
    check_network(config)
    print('PASS: private scratch, read-only root, no shared credentials or processes, loopback only')
