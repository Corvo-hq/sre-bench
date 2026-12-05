#!/usr/bin/env python3
"""Build a static site from the two reviewed files in the public repository."""
import argparse
import hashlib
import html
import json
from pathlib import Path
from urllib.request import urlopen

PUBLIC_REF = "4a6b54f87bd631c85baa819af04b8fbfb066177f"
PUBLIC_RAW = f"https://raw.githubusercontent.com/Corvo-hq/sre-bench/{PUBLIC_REF}"
FILES = {
    "catalog/mechanisms.json": "99d42ea7891d6822734cdf1d1ca74669178e9aaf8dbf87481db8de26bd3f0a98",
    "docs/pilot-report.md": "1f501654009914ad42bc381a606f7e2745d1cd922a340974cfdd4130c173916e",
}


def page(title, body):
    return f"""<!doctype html>
<html lang="zh-Hant">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>body {{ max-width: 75rem; margin: 2rem auto; padding: 0 1rem; }}
pre {{ white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.5; }}</style>
<h1>{title}</h1>
{body}
</html>
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    fetched = {}
    for path, expected in FILES.items():
        with urlopen(f"{PUBLIC_RAW}/{path}", timeout=30) as response:
            data = response.read(256 * 1024)
        if hashlib.sha256(data).hexdigest() != expected:
            parser.exit(1, f"Unexpected public source checksum for {path}\n")
        if "holdout" in data.decode().casefold():
            parser.exit(1, f"Unexpected content in public source {path}\n")
        fetched[path] = data

    mechanisms = fetched["catalog/mechanisms.json"]
    if not json.loads(mechanisms).get("mechanisms"):
        parser.exit(1, "No mechanisms in the public catalogue\n")
    report = html.escape(fetched["docs/pilot-report.md"].decode())
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "mechanisms.json").write_bytes(mechanisms)
    (args.output / "pilot-report.html").write_text(
        page("SRE Bench 試跑報告", f'<p><a href="/">回目錄</a></p>\n<pre>{report}</pre>'),
        encoding="utf-8",
    )
    (args.output / "index.html").write_text(
        page(
            "SRE Bench 公開材料",
            '<ul><li><a href="/mechanisms.json">機制目錄（JSON）</a></li>'
            '<li><a href="/pilot-report.html">試跑報告</a></li></ul>',
        ),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
