"""Load only the harness files baked into the product image."""
import sys

sys.path.insert(0, "/opt/runner")
from demo_products.isolation_worker import main

main()
