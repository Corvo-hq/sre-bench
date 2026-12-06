"""Use the production relay with test executables and synthetic build identity."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

root, product, *options = sys.argv[1:]
sys.path.insert(0, root)
from demo_products.isolation_worker import SCRATCH, check_boundary, serve
from demo_products.versions import ARTIFACTS, SOURCES, VERSIONS

identity = {"product": product, "commit": SOURCES[product][1], "versions": VERSIONS[product],
            "sha256": {name: "1" * 64 for name in ARTIFACTS[product]}}
if "wrong-version" in options:
    identity["versions"] = {}
entry = [sys.executable, str(Path(__file__).with_name("demo_product.py")), root,
         "non-read-only" if "non-read-only" in options else product]
if root == "/opt/runner":
    check_boundary()
    Path(SCRATCH).mkdir(mode=0o700)
    serve(entry, identity, SCRATCH, sys.stdin.buffer, sys.stdout.buffer)
else:
    with TemporaryDirectory() as home:
        serve(entry, identity, home, sys.stdin.buffer, sys.stdout.buffer)
