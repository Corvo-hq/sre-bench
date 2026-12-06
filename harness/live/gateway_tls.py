"""Verify the private lane Gateway hostname under the benchmark CA."""
import json
import ssl
from urllib.request import urlopen


def verify_gateway(lane):
    if lane not in {"lane-01", "lane-02"}:
        raise ValueError("Unknown K656 HTTPS hostname")
    ca = ssl.create_default_context(cafile="/ca/ca.pem")
    with urlopen(f"https://{lane}.sre-bench.test/api/products", context=ca, timeout=5) as response:
        products = json.loads(response.read(1_000_000))
        if response.status != 200 or not isinstance(products, list) or not products:
            raise RuntimeError("Private Gateway did not return the product catalog")
