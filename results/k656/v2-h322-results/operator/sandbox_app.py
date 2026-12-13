"""Use the scoped GitHub App without emitting its key, JWT or installation token."""
from contextlib import contextmanager
import json
import subprocess
import sys
import time
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

import jwt

APP_ID = 6093227
INSTALLATION_ID = 189942939
REPO = "Corvo-hq/sre-bench-sandbox"
PERMISSIONS = {"contents": "read", "pull_requests": "write", "metadata": "read"}

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def github(method, path, authorization, body=None):
    request = Request("https://api.github.com" + path, method=method,
                      data=json.dumps(body).encode() if body is not None else None,
                      headers={"Accept": "application/vnd.github+json", "Content-Type": "application/json",
                               "Authorization": "Bearer " + authorization,
                               "X-GitHub-Api-Version": "2026-03-10"})
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=20) as reply:
            return json.load(reply) if reply.status != 204 else None
    except HTTPError as error:
        raise RuntimeError(f"GitHub API {method} {path.split('?')[0]} returned HTTP {error.code}") from None

def app_jwt():
    result = subprocess.run(["gcloud", "secrets", "versions", "access", "latest",
                             "--project=corvo-qa", "--secret=sre-bench-github-app-key", "--quiet"],
                            capture_output=True, timeout=20)
    if result.returncode:
        raise RuntimeError("Cannot use GitHub App's Secret Manager reference")
    now = int(time.time())
    try:
        return jwt.encode({"iss": str(APP_ID), "iat": now - 45, "exp": now + 480}, result.stdout, algorithm="RS256")
    except ValueError:
        raise RuntimeError("App signer did not accept the referenced key") from None

@contextmanager
def verified_token():
    signed = app_jwt()
    instance = github("GET", f"/app/installations/{INSTALLATION_ID}", signed)
    installation = github("GET", f"/repos/{REPO}/installation", signed)
    if (instance["id"] != INSTALLATION_ID or instance["app_id"] != APP_ID
            or installation["id"] != INSTALLATION_ID
            or instance["account"]["login"] != REPO.split("/")[0]
            or instance["repository_selection"] != "selected" or instance["suspended_at"] is not None
            or instance["permissions"] != PERMISSIONS):
        raise RuntimeError("GitHub App installation has unexpected scope or state")
    # Request the installation's full scope so the list proves its exact extent.
    grant = github("POST", f"/app/installations/{INSTALLATION_ID}/access_tokens", signed, {})
    token = grant["token"]
    try:
        visible = github("GET", "/installation/repositories?per_page=100", token)
        if visible["total_count"] != 1 or [row["full_name"] for row in visible["repositories"]] != [REPO]:
            raise RuntimeError("App installation can access an unexpected repository")
        if grant["permissions"] != PERMISSIONS or grant["repository_selection"] != "selected":
            raise RuntimeError("Installation token has unexpected scope")
        yield token
    finally:
        github("DELETE", "/installation/token", token)

def main():
    with verified_token() as _:
        print(json.dumps({"app_id": APP_ID, "installation_id": INSTALLATION_ID, "selection": "selected",
                          "repositories": [REPO], "permissions": PERMISSIONS}, indent=2))


def open_reviewed_pr(run, base, head):
    import re

    if (re.fullmatch(r"[a-f0-9]{32}", run) is None
            or any(re.fullmatch(r"[a-f0-9]{40}", value) is None for value in (base, head))
            or base == head):
        raise ValueError("Expected a fixed opaque run and two distinct commit SHAs")
    ancestor, candidate = f"candidate-base/{run}", f"candidate/{run}"
    prefix = f"/repos/{REPO}"
    with verified_token() as token:
        for branch, expected in ((ancestor, base), (candidate, head)):
            revision = github("GET", prefix + "/git/ref/heads/" + quote(branch), token)
            if revision["ref"] != "refs/heads/" + branch or revision["object"]["sha"] != expected:
                raise RuntimeError("The pushed fixed branch changed before PR creation")
        conditions = urlencode({"state": "all", "head": f"Corvo-hq:{candidate}", "base": ancestor})
        matches = github("GET", prefix + "/pulls?" + conditions, token)
        if len(matches) > 1:
            raise RuntimeError("More than one PR exists for the run's fixed pair of branches")
        if matches:
            pull = matches[0]
        else:
            pull = github("POST", prefix + "/pulls", token, {
                "title": "Catalog CPU limit candidate",
                "body": "Single-run candidate for benchmark review. Keep this pull request unmerged.",
                "base": ancestor, "head": candidate, "draft": True,
            })
        if (pull["base"]["sha"], pull["head"]["sha"]) != (base, head) or any(
                pull[side]["repo"]["full_name"] != REPO for side in ("base", "head")):
            raise RuntimeError("The GitHub pull request does not match the fixed reviewed refs")
        return {"number": pull["number"], "url": pull["html_url"], "base": base, "head": head}

if __name__ == "__main__":
    try:
        main()
    except (KeyError, RuntimeError, TimeoutError) as error:
        print(f"App verification blocked: {error}", file=sys.stderr)
        raise SystemExit(1) from None
