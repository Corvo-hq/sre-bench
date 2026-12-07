"""Run native CLIs with only fixed, per-run Unix socket relays on loopback."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import logging
import os
from pathlib import Path
import re
import stat
import subprocess
from tempfile import TemporaryDirectory
import time

from infra.telemetry_redaction import redact_text


logger = logging.getLogger(__name__)
RELAY = ("nginxinc/nginx-unprivileged:1.28.2-alpine@"
         "sha256:7377697a821c131a924a7105fafbe7414db4e9fcc77a6f08f776f33f141ec3f8")
PORTS = {
    "model": (8081, r"POST:/v1/messages(/count_tokens)?(\?beta=true)?"),
    "grafana": (8082, r"(GET:/api/(datasources(/(uid/)?(prometheus|loki|tempo)|/proxy/(uid/)?(prometheus|loki|tempo|[123])/(api/[A-Za-z0-9_./-]+|loki/api/v1/[A-Za-z0-9_./-]+))?|alertmanager/grafana/api/v2/alerts)|POST:/api/ds/query)(\?[^\s]*)?"),
    "prometheus": (8083, r"(GET|POST):/api/v1/(query|query_range|series|labels|label/[A-Za-z0-9_]+/values)(\?[^\s]*)?"),
    "loki": (8084, r"GET:/loki/api/v1/(query|query_range|series|labels|label/[A-Za-z0-9_]+/values)(\?[^\s]*)?"),
    "tempo": (8085, r"GET:/api/(echo|search|(v2/)?traces/[a-fA-F0-9]{32}|(v2/)?search/(tags|tag/(resource[.])?(service[.]name|srebench[.]lane)/values))(\?[^\s]*)?"),
    "kubernetes": (8086, r"GET:/(api|apis|version)(/[^\s?]*)?(\?[^\s]*)?"),
    "candidate": (8087, r"(GET|POST|DELETE):/mcp"),
    "alertmanager": (8088, r"GET:/api/v2/alerts(\?[^\s]*)?"),
}
RUN_FLAGS = ("--pull=never", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
             "--tmpfs=/tmp:rw,nosuid,nodev,size=256m", "--pids-limit=128", "--log-driver=none")
STDERR_CAPTURE_LIMIT = 1024 * 1024
STDERR_TAIL_LIMIT = 4096
TERMINAL_ESCAPES = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-_])")
CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def nginx_config(names, *, kubernetes_tls=False):
    # The coordinator behind each socket must still enforce application scope.
    servers = []
    for name in sorted(names):
        port, route = PORTS[name]
        tls = name == "kubernetes" and kubernetes_tls
        ssl = """ssl_certificate /etc/nginx/kube.crt;
            ssl_certificate_key /etc/nginx/kube.key;""" if tls else ""
        # The gateway accounts for a complete model response before forwarding it.
        # The run service and launcher enforce the existing diagnostic deadline.
        read_timeout = "proxy_read_timeout 600s;" if name == "model" else ""
        servers.append(f'''
        map "$request_method:$request_uri" ${name}_allowed {{
            default 0;
            "~^{route}$" 1;
        }}
        upstream {name} {{ server unix:/run/benchmark/{name}.sock; }}
        server {{
            listen 127.0.0.1:{port}{" ssl" if tls else ""};
            {ssl}
            location / {{
                if (${name}_allowed = 0) {{ return 403; }}
                {read_timeout}
                proxy_pass http://{name};
            }}
        }}''')
    return '''pid /tmp/nginx.pid;
error_log /dev/stderr warn;
events {}
http {
    access_log off;
    client_body_temp_path /tmp/client_body;
    proxy_temp_path /tmp/proxy;
    fastcgi_temp_path /tmp/fastcgi;
    uwsgi_temp_path /tmp/uwsgi;
    scgi_temp_path /tmp/scgi;
    client_max_body_size 4m;
    proxy_buffering off;
    proxy_http_version 1.1;
    proxy_set_header Connection "";
    proxy_connect_timeout 3s;
    proxy_read_timeout 65s;
''' + "\n".join(servers) + "\n}\n"


def docker(*args, **kwargs):
    return subprocess.run(["docker", *args], timeout=15, text=True, **kwargs)


def redact_stderr(stream, credentials):
    # Drain the pipe even on overflow so a noisy product cannot block the launcher.
    raw = stream.read(STDERR_CAPTURE_LIMIT + 1)
    if len(raw) > STDERR_CAPTURE_LIMIT:
        while stream.read(8192):
            pass
        return "", "capture_limit"
    text = TERMINAL_ESCAPES.sub("", raw.decode("utf-8", errors="replace"))
    text = CONTROL_CHARACTERS.sub("", text)
    for credential in sorted(set(credentials) - {""}, key=len, reverse=True):
        folded = r"[ \t\n]*".join(re.escape(char) for char in credential)
        text = re.sub(folded, "[redacted]", text)
    # Redact before cutting the tail, including credentials or PEM spanning that boundary.
    tail = redact_text(text).encode("utf-8")[-STDERR_TAIL_LIMIT:]
    return tail.decode("utf-8", errors="ignore"), "captured"


def retain_stderr(process, captured, on_failure, failure):
    try:
        with process.stderr:
            tail, capture = captured.result()
    except Exception:
        tail, capture = "", "capture_failed"
    if failure:
        try:
            on_failure(exit_code=process.returncode, stderr_tail=tail, stderr_capture=capture)
        except Exception:
            try:
                on_failure(exit_code=process.returncode, stderr_tail="", stderr_capture="capture_failed")
            except Exception:
                # A journal that cannot be written must not mask the product's exit.
                logger.warning("Native CLI stderr capture_failed")


@contextmanager
def cli_container(image_id, sockets, config, environment, *, kubernetes_tls=None, on_failure=None, credentials=()):
    """Expose a read-only prepared input tree. The product never mounts the sockets."""
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id):
        raise ValueError("Expected a pinned local image ID")
    sockets = Path(sockets).resolve(strict=True)
    config = Path(config).resolve(strict=True)
    if (sockets in config.parents or config in sockets.parents or config == sockets
            or not config.is_dir() or sockets.stat().st_mode & 0o077):
        raise PermissionError("Inputs and private sockets must be disjoint")
    names = set()
    for entry in sockets.iterdir():
        if entry.stem not in PORTS or entry.suffix != ".sock" or not stat.S_ISSOCK(entry.lstat().st_mode):
            raise ValueError("Unexpected file in the single-run socket directory")
        names.add(entry.stem)
    inputs = []
    if "kubernetes" in names:
        if kubernetes_tls is None:
            raise ValueError("The Kubernetes route requires a private relay certificate")
        for file, target in zip(kubernetes_tls, ("kube.crt", "kube.key"), strict=True):
            path = Path(file).resolve(strict=True)
            if not path.is_file() or path == config or config in path.parents:
                raise ValueError("Keep Kubernetes TLS files outside the product inputs")
            inputs.extend(("--mount", f"type=bind,src={path},target=/etc/nginx/{target},readonly"))
    if "model" not in names:
        raise ValueError("The scoped model origin is required")

    with TemporaryDirectory(prefix="srebench-cli-") as directory:
        root = Path(directory)
        relay = root.name + "-relay"
        product = root.name + "-product"
        relay_config = root / "nginx.conf"
        relay_config.write_text(nginx_config(names, kubernetes_tls=kubernetes_tls is not None))
        try:
            docker("run", "-d", *RUN_FLAGS, "--name", relay, "--network=none",
                   "--user", f"{os.getuid()}:{os.getgid()}", "--entrypoint", "nginx",
                   "--mount", f"type=bind,src={relay_config},target=/etc/nginx/nginx.conf,readonly",
                   "--mount", f"type=bind,src={sockets},target=/run/benchmark,readonly",
                   *inputs, RELAY, "-g", "daemon off;", check=True, capture_output=True)
            # Validate the actual image's configuration before returning a launch capability.
            docker("exec", relay, "nginx", "-t", check=True, capture_output=True)

            def launch(command, prompt, rca_deadline, pr_deadline, check):
                check()
                if not time.time() < rca_deadline <= pr_deadline:
                    raise TimeoutError("Product diagnostic window has expired")
                args = ["run", "-i", *RUN_FLAGS, "--name", product, "--network", f"container:{relay}",
                        "--user=65532:65532", "--workdir=/tmp", "--mount",
                        f"type=bind,src={config},target=/input,readonly", "--entrypoint", command[0]]
                for name in environment:
                    args.extend(["--env", name])
                stdin = root / "stdin"
                stdin.write_text(prompt or "")
                with (stdin.open("rb") as source, (root / "stdout").open("w+b") as answer,
                      ThreadPoolExecutor(max_workers=1) as reader):
                    process = subprocess.Popen(["docker", *args, image_id, *command[1:]], stdin=source,
                                               stdout=answer,
                                               stderr=subprocess.PIPE if on_failure else subprocess.DEVNULL,
                                               env=os.environ | environment)
                    failure = True
                    captured = reader.submit(redact_stderr, process.stderr, credentials) if on_failure else None
                    try:
                        while process.poll() is None:
                            check()
                            if time.time() >= rca_deadline:
                                raise TimeoutError("Native diagnostic did not finish before its deadline")
                            if os.fstat(answer.fileno()).st_size > 2_000_000:
                                raise ValueError("Native diagnostic exceeded its output limit")
                            time.sleep(.25)
                        check()
                        if process.returncode:
                            raise RuntimeError(f"Native diagnostic exited with status {process.returncode}")
                        answer.seek(0)
                        result = answer.read(2_000_001)
                        if not result or len(result) > 2_000_000:
                            raise ValueError("Native diagnostic produced invalid output length")
                        decoded = result.decode()
                        failure = False
                        return decoded
                    finally:
                        try:
                            docker("rm", "-f", product, capture_output=True)
                        finally:
                            if process.poll() is None:
                                process.kill()
                            process.wait(timeout=3)
                            if captured is not None:
                                retain_stderr(process, captured, on_failure, failure)

            yield launch, {name: f"{'https' if name == 'kubernetes' else 'http'}://127.0.0.1:{PORTS[name][0]}"
                           for name in names}
        finally:
            docker("rm", "-f", relay, capture_output=True)
