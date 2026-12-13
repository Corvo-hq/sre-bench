from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPSConnection
import json
from pathlib import Path
import sys
from time import monotonic, sleep
from urllib.parse import urlsplit

config = json.loads(Path(sys.argv[1]).read_text())
services = json.loads(Path("infra/demo/services.json").read_text())
existing = config.get("hostnames", dict.fromkeys(["bench-shop-1.corvoai.io", "bench-shop-2.corvoai.io", "bench-signoz.corvoai.io", "bench-prometheus.corvoai.io", "bench-cases.corvoai.io"]))
hosts = sorted(set(existing) | {f"bench-{key}.corvoai.io" for key in ["demo", *services]})
paths = [(host, "/") for host in hosts] + [
    ("bench-demo.corvoai.io", "/api/catalogue"), ("bench-signoz.corvoai.io", "/signup"),
    ("bench-cases.corvoai.io", "/formal-cases.json"), ("bench-demo.corvoai.io", "/api/run/state?lane=lane-02"),
]
team = config["access_team"] + ".cloudflareaccess.com"

def check(item):
    host, path = item
    connection = HTTPSConnection(host, timeout=5)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        location = response.getheader("Location", "")
        if response.status != 302 or urlsplit(location).hostname != team:
            return f"{host}{path} gave {response.status}"
    except (OSError, ValueError) as error:
        return f"{host}{path} gave {type(error).__name__}"
    finally:
        connection.close()
    return None

deadline = monotonic() + 210
while True:
    with ThreadPoolExecutor(12) as pool:
        failures = [result for result in pool.map(check, paths) if result]
    if not failures:
        print(f"{len(paths)} anonymous routes across {len(hosts)} hosts redirect to the existing Access team")
        break
    if monotonic() >= deadline:
        raise SystemExit("\n".join(failures))
    sleep(5)
