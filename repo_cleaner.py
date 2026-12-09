#!/usr/bin/env python3
"""
Repo Cleaner — a local web UI for tidying up your GitHub repositories.

Actions per repo: keep, backup, archive/unarchive, make private, and delete.
Delete saves a backup and requires typing the full owner/repo.

Usage:
  python3 repo_cleaner.py                 # starts the server and opens your browser
  python3 repo_cleaner.py --port 9000     # custom port (falls back to next free one)
  python3 repo_cleaner.py --no-browser    # don't open the browser

Requirements: Python 3.8+, Git, Git LFS, and GitHub CLI (gh).
The server only listens on 127.0.0.1 and every API call needs a per-run token.
"""
import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections import OrderedDict
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import cast

DEFAULT_USERNAME = os.environ.get("GH_USERNAME", "williams-joseph")
DEFAULT_BACKUP_DIR = os.environ.get("BACKUP_DIR", str(Path.home() / "github-backups"))

TOKEN = secrets.token_urlsafe(24)
REOPEN_SESSION = "This Repo Cleaner session is no longer valid. Open the latest launch link from the terminal."
NAME_RE = re.compile(r"(?!\.{1,2}$)[A-Za-z0-9._-]{1,100}")
OWNER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")


def run(cmd, timeout=600, env=None):
    """Run a command (list args, no shell). Returns (ok, combined_output)."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        out = (p.stdout or "") + (p.stderr or "")
        return p.returncode == 0, out.strip()
    except FileNotFoundError:
        return False, f"Command not found: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return False, f"Timed out: {' '.join(cmd)}"


def make_env(token=""):
    env = dict(os.environ)
    env.pop("GH_DEBUG", None)
    env["GH_HOST"] = "github.com"
    env["GH_PROMPT_DISABLED"] = "1"
    if token:
        env["GH_TOKEN"] = token
    return env


def gh_exec():
    """Use a GitHub CLI installed separately by the operator."""
    return shutil.which("gh")


def resolve_token(supplied=""):
    gh = gh_exec()
    if not gh:
        raise ClientError("Install GitHub CLI (gh) on PATH first.")
    token = supplied
    if not token:
        ok, token = run([gh, "auth", "token", "--hostname", "github.com"],
                        timeout=30, env=make_env())
        if not ok:
            raise ClientError("Sign in with gh auth login or enter a GitHub token.")
    if not re.fullmatch(r"[A-Za-z0-9_]{1,1024}", token):
        raise ClientError("Invalid GitHub token format.")
    return token


def check_env():
    try:
        resolve_token()
    except ClientError:
        authed = False
    else:
        authed = True
    return {"gh": gh_exec() is not None, "git": shutil.which("git") is not None,
            "authed": authed}


def valid_name(value, pattern):
    return isinstance(value, str) and bool(pattern.fullmatch(value))


def list_repos(username, token):
    ok, out = run([
        gh_exec(), "repo", "list", username, "--limit", "1000",
        "--json", "id,name,nameWithOwner,visibility,updatedAt,isArchived,description,isFork",
    ], timeout=120, env=make_env(token))
    if not ok:
        raise ClientError("GitHub could not list repositories. Check the owner and credentials.")
    return json.loads(out)


def git_env(token, ceiling=None):
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("GIT_", "GH_", "GITHUB_"))}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    if ceiling is not None:
        env["GIT_CEILING_DIRECTORIES"] = str(ceiling)
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode("ascii")).decode("ascii")
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.https://github.com/.extraHeader",
                   GIT_CONFIG_VALUE_0=f"Authorization: Basic {basic}")
    return env


def verify_mirror(git, source, mirror, token):
    local_env = git_env("")
    prefix = [git, "-C", str(mirror)]
    for args, expected in [
        (["rev-parse", "--is-bare-repository"], "true"),
        (["config", "--local", "--get", "remote.origin.url"], source),
        (["config", "--local", "--get", "remote.origin.fetch"], "+refs/*:refs/*"),
    ]:
        ok, result = run(prefix + args, env=local_env)
        if not ok or result != expected:
            return False
    if not run(prefix + ["fsck", "--full"], env=local_env)[0]:
        return False
    ok, local = run(prefix + ["for-each-ref", "--format=%(objectname)%09%(refname)"], env=local_env)
    if not ok:
        return False
    ok, remote = run([git, "-C", str(mirror.parent), "-c", "http.followRedirects=false",
                      "ls-remote", "--refs", source], env=git_env(token, mirror.parent.parent))
    return ok and set(local.splitlines()) == set(remote.splitlines())


def mirror_source(username, repo):
    return f"https://github.com/{username}/{repo}.git"


def clone_mirror(git, source, mirror, token):
    return run([git, "-C", str(mirror.parent), "-c", "http.followRedirects=false",
                "clone", "--mirror", "--", source, str(mirror)],
               env=git_env(token, mirror.parent.parent))[0]


def fetch_lfs(git, source, mirror, token):
    prefix = [git, "-C", str(mirror)]
    ok, pointers = run(prefix + ["lfs", "ls-files", "--all", "--long"], env=git_env(""))
    if not ok:
        raise ClientError("Could not check for large files. Make sure Git LFS is installed.")
    if not pointers:
        return 0
    # Ignore repo-provided LFS endpoints; use only this mirror's GitHub endpoint.
    endpoint = source + "/info/lfs"
    opts = ["-c", f"lfs.url={endpoint}", "-c", f"remote.origin.lfsurl={endpoint}",
            "-c", "lfs.gitprotocol=https", "-c", "lfs.skipdownloaderrors=false"]
    if not run(prefix + opts + ["lfs", "fetch", "--all", "origin"], timeout=3600, env=git_env(token))[0]:
        raise ClientError("Git LFS download failed. Check access to the repository's large files.")
    lines = [re.match(r"^([0-9a-f]{64}) [*-] ", line) for line in pointers.splitlines()]
    if not all(lines):
        raise ClientError("Could not verify the Git LFS file list.")
    oids = {item[1] for item in lines if item is not None}
    for oid in oids:
        path = mirror / "lfs" / "objects" / oid[:2] / oid[2:4] / oid
        if not path.is_file() or file_sha256(path) != oid:
            raise ClientError("Git LFS verification failed: a large file is missing or damaged.")
    return len(oids)


def write_json(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


def backup(username, repo, backup_dir, token=""):
    git = shutil.which("git")
    if not git:
        return False, "Install git before attempting a backup."
    if not valid_name(username, OWNER_RE) or not valid_name(repo, NAME_RE):
        return False, "Invalid repository name."
    source = mirror_source(username, repo)
    parent = Path(backup_dir).expanduser().resolve() / f"owner-{username}" / f"repo-{repo}"
    try:
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(prefix=".staging-", dir=parent) as staging:
            bundle = Path(staging) / "backup"
            bundle.mkdir(mode=0o700)
            mirror = bundle / "repo.git"
            if not clone_mirror(git, source, mirror, token):
                return False, "Mirror clone failed. Check GitHub access and the backup directory."
            lfs_count = fetch_lfs(git, source, mirror, token)
            full = f"{username}/{repo}"
            exported = export_github(git, full, bundle, token)
            if not verify_mirror(git, source, mirror, token):
                return False, "Mirror verification failed or the remote refs changed. Retry the backup."
            now = datetime.now(timezone.utc)
            write_json(bundle / "manifest.json", {"format": 1, "repository": full,
                       "created_at": now.isoformat(), "lfs_objects": lfs_count, **exported})
            dest = parent / f"{now:%Y%m%d-%H%M%SZ}-{secrets.token_hex(6)}"
            bundle.rename(dest)
        return True, f"Backup saved: {dest}"
    except ClientError as error:
        return False, str(error)
    except (OSError, ValueError):
        return False, "Could not save the backup. Check the backup folder and available disk space."


class ClientError(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def file_sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def github_get(endpoint, token, accept="application/vnd.github+json"):
    request = urllib.request.Request("https://api.github.com" + endpoint, headers={
        "Authorization": f"Bearer {token}", "Accept": accept,
        "User-Agent": "repo-cleaner", "X-GitHub-Api-Version": "2022-11-28",
    })
    return urllib.request.build_opener(NoRedirect()).open(request, timeout=60)


def github_json(endpoint, token, label):
    try:
        with github_get(endpoint, token) as response:
            return json.load(response), response.headers.get("Link", "")
    except urllib.error.HTTPError as error:
        error.close()
        raise ClientError(f"Couldn't export {label} (GitHub {error.code}). Check GitHub access and try again.") from None
    except (OSError, ValueError):
        raise ClientError(f"Couldn't export {label}. Try again.") from None


def github_pages(endpoint, token, label, params=""):
    records = []
    page = 1
    while True:
        query = f"?per_page=100&page={page}" + (f"&{params}" if params else "")
        values, link = github_json(endpoint + query, token, label)
        if not isinstance(values, list) or not all(isinstance(row, dict) for row in values):
            raise ClientError(f"GitHub returned an invalid {label} list.")
        records.extend(values)
        if 'rel="next"' not in link:
            return records
        page += 1


def release_asset(endpoint, token, asset, destination):
    try:
        try:
            response = github_get(endpoint, token, "application/octet-stream")
        except urllib.error.HTTPError as redirect:
            with redirect:
                url = redirect.headers.get("Location", "")
                parts = urllib.parse.urlsplit(url)
                if (redirect.code != 302 or parts.scheme != "https"
                        or parts.netloc not in {"release-assets.githubusercontent.com", "objects.githubusercontent.com"}):
                    raise
            # The signed download URL is sufficient; never forward the GitHub credential.
            response = urllib.request.build_opener(NoRedirect()).open(url, timeout=60)
        with response, destination.open("xb") as stream:
            shutil.copyfileobj(response, stream, length=1024 * 1024)
        if destination.stat().st_size != asset["size"]:
            raise ClientError(f"Release asset {asset['id']} failed its size check.")
        digest = file_sha256(destination)
        if asset.get("digest") and asset["digest"] != f"sha256:{digest}":
            raise ClientError(f"Release asset {asset['id']} failed its checksum check.")
        return digest
    except (OSError, ValueError):
        raise ClientError(f"Couldn't download release asset {asset['id']}.") from None


def export_github(git, full, bundle, token):
    base = f"/repos/{full}"
    meta, _ = github_json(base, token, "repository details")
    if not isinstance(meta, dict) or meta.get("full_name") != full:
        raise ClientError("The repository changed during backup. Reload and try again.")
    wiki = meta.get("has_wiki")
    issues_enabled = meta.get("has_issues")
    if type(wiki) is not bool or type(issues_enabled) is not bool:
        raise ClientError("GitHub did not report the repository's wiki or issue settings.")
    if wiki:
        wiki_source = f"https://github.com/{full}.wiki.git"
        wiki_mirror = bundle / "wiki.git"
        if not clone_mirror(git, wiki_source, wiki_mirror, token):
            raise ClientError("Couldn't back up the enabled wiki. If it's unused, disable it on GitHub and retry.")
        if not verify_mirror(git, wiki_source, wiki_mirror, token):
            raise ClientError("Couldn't verify the wiki backup. Try again.")

    def pages(suffix, label, params=""):
        return github_pages(base + suffix, token, label, params)

    issues = [row for row in pages("/issues", "issues", "state=all") if "pull_request" not in row] if issues_enabled else []
    pulls = pages("/pulls", "pull requests", "state=all")
    comments = pages("/issues/comments", "conversation comments") if issues_enabled or pulls else []
    review_comments = pages("/pulls/comments", "review comments") if pulls else []
    reviews = {str(number): pages(f"/pulls/{number}/reviews", "pull request reviews")
               for number in (int(row["number"]) for row in pulls)}
    releases = pages("/releases", "releases")
    counts = {"issues": len(issues), "pull_requests": len(pulls), "releases": len(releases),
              "conversation_comments": len(comments), "review_comments": len(review_comments), "release_assets": 0}
    for release in releases:
        release_id = int(release["id"])
        assets = pages(f"/releases/{release_id}/assets", "release assets")
        release["assets"] = assets
        for asset in assets:
            asset_id = int(asset["id"])
            relative = Path("release-assets") / str(release_id) / f"{asset_id}.bin"
            destination = bundle / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            asset["backup_sha256"] = release_asset(f"{base}/releases/assets/{asset_id}", token, asset, destination)
            asset["backup_file"] = relative.as_posix()
            counts["release_assets"] += 1
    for name, data in {"repository": meta, "issues": issues, "pull-requests": pulls, "comments": comments,
                       "reviews": reviews, "review-comments": review_comments, "releases": releases}.items():
        write_json(bundle / f"{name}.json", data)
    return {"wiki": wiki, "counts": counts}


def check_delete_access(full, token):
    try:
        with github_get(f"/repos/{full}", token) as response:
            scopes = response.headers.get("X-OAuth-Scopes", "")
            if scopes and "delete_repo" not in {s.strip() for s in scopes.split(",")}:
                return "GitHub token is missing delete_repo. For a gh login, run: gh auth refresh -h github.com -s delete_repo. Then reload the repo list."
            permissions = json.load(response).get("permissions", {})
            if permissions.get("admin") is False:
                return "Your GitHub account does not have admin access to this repository."
    except (OSError, ValueError):
        return "Couldn't check GitHub delete access. Check your credentials and try again."
    return ""


def mutate_repo(full, action, token):
    data = {"archive": {"archived": True}, "unarchive": {"archived": False},
            "private": {"visibility": "private"}}.get(action)
    request = urllib.request.Request(
        f"https://api.github.com/repos/{full}", method="DELETE" if action == "delete" else "PATCH",
        data=json.dumps(data).encode() if data is not None else None,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json", "User-Agent": "repo-cleaner"},
    )
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=30) as response:
            if response.status == (204 if action == "delete" else 200):
                return ""
            return f"GitHub returned unexpected HTTP {response.status}; verify repository status before retrying."
    except urllib.error.HTTPError as error:
        error.close()
        if error.code in (401, 403):
            detail = "Check GitHub credentials, permissions, or organization policy."
        elif error.code == 404:
            detail = "GitHub could not find the repository or your token cannot access it."
        else:
            detail = "Verify repository status before retrying."
        return f"GitHub returned HTTP {error.code}. {detail}"
    except OSError:
        return "GitHub did not respond. Verify repository status before retrying."


def identity_matches(full, repo_id, token):
    ok, out = run([gh_exec(), "repo", "view", f"github.com/{full}", "--json", "id,nameWithOwner"],
                  timeout=30, env=make_env(token))
    if not ok:
        return False
    details = json.loads(out)
    return details.get("id") == repo_id and details.get("nameWithOwner") == full


def do_action(full, repo_id, action, backup_dir, confirm="", token=""):
    if action in ("keep", "skip"):
        return True, f"No change: {full}"
    if action not in ("backup", "archive", "unarchive", "private", "delete"):
        return False, "Unknown action."
    if action == "delete" and (not isinstance(confirm, str) or confirm.strip() != full):
        return False, "Type the full owner/repo before deleting."
    if not identity_matches(full, repo_id, token):
        return False, "The repository no longer matches the loaded record. Reload the list."
    if action == "delete":
        error = check_delete_access(full, token)
        if error:
            return False, error
    mirror = ""
    if action in ("backup", "delete"):
        owner, repo = full.split("/")
        ok, mirror = backup(owner, repo, backup_dir, token)
        if action == "backup":
            return ok, mirror
        if not ok:
            return False, f"Refusing to delete — {mirror}"
        if not identity_matches(full, repo_id, token):
            return False, f"Refusing to delete — repository identity changed. {mirror}"
    error = mutate_repo(full, action, token)
    if error:
        return False, f"{action.capitalize()} not confirmed for {full}: {error} {mirror}".strip()
    result = {"archive": "Archived", "unarchive": "Unarchived", "private": "Made private", "delete": "Deleted"}
    return True, f"{result[action]}: {full}. {mirror}".strip()


class Handler(BaseHTTPRequestHandler):
    timeout = 15

    @property
    def local_server(self):
        return cast('LocalServer', self.server)

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj))

    def _authorized(self):
        value = self.headers.get("X-Token", "")
        return value.isascii() and secrets.compare_digest(value, TOKEN)

    def _valid_host(self):
        return self.headers.get_all("Host") == [f"127.0.0.1:{self.local_server.server_port}"]

    def _gh_token(self):
        return self.headers.get("X-GH-Token", "") or ""

    def do_GET(self):
        if not self._valid_host():
            return self._json(403, {"error": "forbidden"})
        if self.path in ("/", "/index.html"):
            defaults = {"__USERNAME__": DEFAULT_USERNAME, "__BACKUP__": DEFAULT_BACKUP_DIR}
            html = re.sub(r"__(?:USERNAME|BACKUP)__",
                          lambda match: json.dumps(defaults[match[0]]).replace("<", "\\u003c"), PAGE)
            return self._send(200, html, "text/html; charset=utf-8")
        if not self._authorized():
            return self._json(403, {"error": REOPEN_SESSION, "code": "stale_session"})
        if self.path == "/api/status":
            return self._json(200, check_env())
        self._json(404, {"error": "not found"})

    def do_POST(self):
        origin = f"http://127.0.0.1:{self.local_server.server_port}"
        if not self._valid_host() or self.headers.get_all("Origin") != [origin]:
            return self._json(403, {"error": "forbidden"})
        if not self._authorized():
            return self._json(403, {"error": REOPEN_SESSION, "code": "stale_session"})
        try:
            lengths = self.headers.get_all("Content-Length", [])
            if (len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,5}", lengths[0])
                    or self.headers.get("Transfer-Encoding")):
                return self._json(400, {"error": "invalid content length"})
            length = int(lengths[0])
            if length > 16384:
                return self._json(413, {"error": "request too large"})
            if self.headers.get_content_type() != "application/json":
                return self._json(415, {"error": "expected application/json"})
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                return self._json(400, {"error": "expected a JSON object"})
        except (ValueError, OSError):
            return self._json(400, {"error": "bad json"})
        try:
            if self.path == "/api/repos":
                username = body.get("username", DEFAULT_USERNAME)
                if not valid_name(username, OWNER_RE):
                    raise ClientError("Invalid owner name.")
                token = resolve_token(self._gh_token())
                repos = list_repos(username, token)
                targets = {}
                for repo in repos:
                    owner, sep, name = repo["nameWithOwner"].partition("/")
                    if (sep and owner.lower() == username.lower() and valid_name(owner, OWNER_RE)
                            and valid_name(name, NAME_RE)):
                        targets[repo["id"]] = repo["nameWithOwner"]
                context = self.local_server.remember(token, targets)
                return self._json(200, {"context": context,
                                        "repos": [r for r in repos if r["id"] in targets]})
            if self.path == "/api/action":
                context, repo_id, action, directory = (body.get(k) for k in
                    ("context", "repo_id", "action", "backup_dir"))
                if not all(isinstance(x, str) and x for x in (context, repo_id, action, directory)):
                    raise ClientError("Invalid action request.")
                token = resolve_token(self._gh_token())
                full = self.local_server.target(context, repo_id, token)
                if not self.local_server.action_lock.acquire(blocking=False):
                    return self._json(409, {"error": "Another repository action is running."})
                try:
                    ok, msg = do_action(full, repo_id, action, directory,
                                        body.get("confirm", ""), token)
                finally:
                    self.local_server.action_lock.release()
                return self._json(200, {"ok": ok, "message": msg})
        except ClientError as e:
            return self._json(400, {"error": str(e)})
        except (OSError, ValueError, TypeError, KeyError):
            return self._json(500, {"error": "The operation failed. Check your settings and verify GitHub state before retrying."})
        self._json(404, {"error": "not found"})


PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Repo Cleaner</title>
<style>
:root{
  --bg:#0f1115; --panel:#161920; --panel2:#1c2029; --line:#262b36; --text:#e6e8ec;
  --muted:#8b93a4; --accent:#4fb3a9; --accent-ink:#08201e; --warn:#e0a24a; --danger:#e5605b;
  --ok:#5cc28a; --radius:10px; --mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
  --sans:-apple-system,BlinkMacSystemFont,"Segoe UI",Inter,Roboto,sans-serif;
}
*{box-sizing:border-box} html,body{margin:0;height:100%}
body{background:var(--bg);color:var(--text);font:14px/1.5 var(--sans);-webkit-font-smoothing:antialiased}
header{display:flex;align-items:center;gap:12px;padding:14px 22px;border-bottom:1px solid var(--line)}
header h1{font-size:15px;font-weight:650;margin:0;letter-spacing:.2px}
header .sub{color:var(--muted);font-size:13px}
.pills{margin-left:auto;display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.pill{font-size:12px;padding:3px 10px;border-radius:99px;border:1px solid var(--line);color:var(--muted);white-space:nowrap}
.pill.ok{color:var(--ok);border-color:#2d5a41} .pill.bad{color:var(--danger);border-color:#5d2c2a}
main{display:grid;grid-template-columns:minmax(0,1fr) 380px;gap:18px;padding:18px 22px;max-width:1500px;margin:0 auto}
@media (max-width:1000px){main{grid-template-columns:minmax(0,1fr)}}
@media (max-width:600px){header{flex-wrap:wrap;padding:12px 16px}.pills{margin-left:0;width:100%}main{padding:12px}td.name .desc{max-width:160px}}
.card{background:var(--panel);border:1px solid var(--line);border-radius:var(--radius)}
.settings{display:grid;grid-template-columns:160px 1fr 200px auto;gap:10px;padding:14px;align-items:end}
@media (max-width:900px){.settings{grid-template-columns:1fr}}
label{display:block;font-size:12px;color:var(--muted);margin-bottom:4px}
input[type=text],input[type=password],select{width:100%;background:var(--panel2);color:var(--text);border:1px solid var(--line);border-radius:7px;padding:8px 10px;font:13px var(--mono)}
input:focus,select:focus,button:focus-visible{outline:2px solid var(--accent);outline-offset:1px}
button{font:600 13px var(--sans);border-radius:7px;padding:8px 14px;border:1px solid var(--line);background:var(--panel2);color:var(--text);cursor:pointer;white-space:nowrap}
button:hover:not(:disabled){border-color:#3a4150}
button.primary{background:var(--accent);color:var(--accent-ink);border-color:var(--accent)}
button.danger{background:var(--danger);color:#fff;border-color:var(--danger)}
button:disabled{opacity:.45;cursor:not-allowed}
.toolbar{display:flex;gap:10px;align-items:center;padding:12px 14px;border-top:1px solid var(--line);flex-wrap:wrap}
.toolbar .count{color:var(--muted);font-size:13px}

.search{max-width:220px}
.tablewrap{overflow:auto;max-height:calc(100vh - 290px);min-height:240px}
table{width:100%;border-collapse:collapse}
th,td{text-align:left;padding:9px 14px;border-top:1px solid var(--line);vertical-align:middle}
th{position:sticky;top:0;background:var(--panel);font-size:12px;color:var(--muted);font-weight:600;z-index:1;border-top:0;border-bottom:1px solid var(--line)}
tr:hover td{background:#191c24}
td.name{font:13px var(--mono)} td.name a{color:var(--text);text-decoration:none} td.name a:hover{color:var(--accent)}
td.name .desc{display:block;font:12px var(--sans);color:var(--muted);max-width:420px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tag{font-size:11px;padding:1px 8px;border-radius:99px;border:1px solid var(--line);color:var(--muted);margin-right:4px;white-space:nowrap}
.tag.pub{color:#7fb0ff;border-color:#2a3c5e} .tag.arch{color:var(--muted)}
.tag.gone{color:var(--danger);border-color:#5d2c2a}
td.muted{color:var(--muted);font-size:12px;white-space:nowrap}
td.act{display:flex;gap:6px;min-width:250px}
td.act select{font-family:var(--sans);padding:6px 8px}
td.act button{padding:6px 10px}
tr.deleted td{opacity:.4} tr.deleted td.act{pointer-events:none}
.empty{padding:50px 20px;text-align:center;color:var(--muted)}
.log{display:flex;flex-direction:column;height:calc(100vh - 110px);min-height:360px}
@media (max-width:1000px){.log{height:420px}}
.log h2{font-size:13px;margin:0;padding:12px 14px;border-bottom:1px solid var(--line);display:flex;justify-content:space-between;align-items:center}
.log h2 button{padding:3px 10px;font-size:12px}
#log{flex:1;overflow:auto;padding:10px 14px;font:12px/1.6 var(--mono);white-space:pre-wrap;word-break:break-word}
#log .e{color:var(--danger)} #log .s{color:var(--ok)} #log .i{color:var(--muted)} #log .c{color:var(--accent)}
.legend{padding:10px 14px;border-top:1px solid var(--line);font-size:12px;color:var(--muted)}
dialog{background:var(--panel);color:var(--text);border:1px solid var(--line);border-radius:12px;padding:0;width:min(460px,92vw)}
dialog::backdrop{background:rgba(0,0,0,.6)}
.dlg{padding:20px} .dlg h3{margin:0 0 8px;font-size:16px} .dlg p{color:var(--muted);margin:0 0 14px}
.dlg code{font-family:var(--mono);color:var(--text);background:var(--panel2);padding:1px 6px;border-radius:5px}
.dlg .row{display:flex;justify-content:flex-end;gap:8px;margin-top:16px}
.spinner{display:inline-block;width:12px;height:12px;border:2px solid var(--line);border-top-color:var(--accent);border-radius:50%;animation:spin .7s linear infinite;vertical-align:-2px}
@keyframes spin{to{transform:rotate(360deg)}}
input[type=checkbox]{accent-color:var(--accent);width:15px;height:15px}
</style>
</head>
<body>
<header>
  <h1>Repo Cleaner</h1><span class="sub">Tidy up your GitHub repositories</span>
  <div class="pills" id="pills"><span class="pill">Checking environment…</span></div>
</header>
<main>
  <section class="card">
    <div class="settings">
      <div><label for="user">GitHub username</label><input type="text" id="user"></div>

      <div><label for="bdir">Backup directory</label><input type="text" id="bdir"></div>
      <div><label for="token">GitHub token (optional)</label><input type="password" id="token" placeholder="PAT if not logged in" autocomplete="off" title="Classic PAT needs repo + delete_repo scopes. Sent only to this local server, never stored."></div>
      <button class="primary" id="load">Load repos</button>
    </div>
    <div class="toolbar">

      <input type="text" class="search" id="q" placeholder="Search…" aria-label="Search repos">
      <span class="count" id="count"></span>
      <span style="flex:1"></span>
      <select id="bulkAction" style="width:auto" aria-label="Bulk action">
        <option value="backup">Back up</option><option value="archive">Archive</option>
        <option value="private">Make private</option>
      </select>
      <button id="bulkGo" disabled>Apply to selected</button>
    </div>
    <div class="tablewrap">
      <table>
        <thead><tr>
          <th style="width:36px"><input type="checkbox" id="selAll" aria-label="Select all"></th>
          <th>Repository</th><th>Status</th><th>Updated</th><th>Action</th>
        </tr></thead>
        <tbody id="rows"><tr><td colspan="5" class="empty">Click “Load repos” to fetch your repositories.</td></tr></tbody>
      </table>
    </div>
  </section>
  <aside class="card log">
    <h2>Activity log <button id="clear">Clear</button></h2>
    <div id="log"></div>
    <div class="legend">Backs up code, large files, wiki, issues, pull requests, and releases. Delete backs up first.</div>
  </aside>
</main>

<dialog id="dlg"><form method="dialog" class="dlg" id="dlgForm">
  <h3 id="dlgTitle">Delete repository</h3>
  <p id="dlgText"></p>
  <input type="text" id="dlgInput" autocomplete="off" autocapitalize="none" spellcheck="false" aria-label="Type the full owner and repository name" aria-describedby="dlgText">
  <div class="row"><button id="dlgCancel" type="button">Cancel</button>
  <button class="danger" id="dlgOk" value="ok" type="submit" disabled>Confirm deletion</button></div>
</form></dialog>

<script>
let TOKEN=location.hash.slice(1);
if(location.hash) history.replaceState(null,"",location.pathname);
const $=s=>document.querySelector(s);
$("#user").value=__USERNAME__; $("#bdir").value=__BACKUP__;
let repos=[], selected=new Set(), context=null, working=false;
const ACTIONS=[["keep","Keep"],["backup","Back up"],["archive","Archive"],["unarchive","Unarchive"],["private","Make private"],["delete","Delete"],["skip","Skip"]];

async function api(path,body,t=""){
  if(!TOKEN) throw new Error("Open the launch link printed in the terminal to start a session.");
  const h={"X-Token":TOKEN,"Content-Type":"application/json"};
  if(t) h["X-GH-Token"]=t;
  const r=await fetch(path,{method:body?"POST":"GET",headers:h,body:body?JSON.stringify(body):undefined});
  const j=await r.json();
  if(r.status===403&&j.code==="stale_session"){
    TOKEN=""; context=null; repos=[]; selected.clear();
    $("#pills").textContent="Session expired"; render();
  }
  if(!r.ok) throw new Error(j.error||r.statusText);
  return j;
}
function log(msg,cls="i"){
  const d=document.createElement("div"); d.className=cls;
  d.textContent=`[${new Date().toLocaleTimeString()}] ${msg}`; $("#log").appendChild(d); $("#log").scrollTop=1e9;
}

function ago(iso){ const d=(Date.now()-new Date(iso))/864e5;
  if(d<1) return "today"; if(d<30) return Math.floor(d)+"d ago"; if(d<365) return Math.floor(d/30)+"mo ago"; return (d/365).toFixed(1)+"y ago"; }
function esc(s){ return String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c])); }

function visible(){
  const q=$("#q").value.toLowerCase();
  return repos.filter(r=>r.name.toLowerCase().includes(q));
}
function render(){
  for(const field of ["#user","#token","#bdir"]) $(field).disabled=working;
  $("#load").disabled=working||!TOKEN;
  $("#bulkGo").disabled=working||!context||!selected.size;
  $("#bulkGo").textContent=selected.size?`Apply to ${selected.size} selected`:"Apply to selected";
  const list=visible(), tb=$("#rows");
  $("#count").textContent = repos.length? `${list.length} of ${repos.length} repos` : "";
  const available=list.filter(r=>!r._deleted);
  $("#selAll").checked=available.length>0 && available.every(r=>selected.has(r.id));
  $("#selAll").disabled=working||!available.length;
  if(!repos.length){
    $("#selAll").checked=false;
    tb.innerHTML=`<tr><td colspan="5" class="empty">${context?"No repos found.":"Load repos to choose repository actions."}</td></tr>`;
    return;
  }
  if(!list.length){ tb.innerHTML=`<tr><td colspan="5" class="empty">No repos match your search.</td></tr>`; return; }

  tb.innerHTML=list.map(r=>{
    const tags=[
      `<span class="tag ${r.visibility==="PUBLIC"?"pub":""}">${esc(r.visibility.toLowerCase())}</span>`,
      r.isArchived?'<span class="tag arch">archived</span>':'', r.isFork?'<span class="tag">fork</span>':'',
      r._deleted?'<span class="tag gone">deleted</span>':''].join("");
    return `<tr data-id="${esc(r.id)}" class="${r._deleted?"deleted":""}">
      <td><input type="checkbox" class="sel" ${selected.has(r.id)?"checked":""} ${r._deleted||working?"disabled":""} aria-label="Select ${esc(r.name)}"></td>
      <td class="name"><a href="https://github.com/${esc(r.nameWithOwner)}" target="_blank" rel="noopener">${esc(r.nameWithOwner)}</a>
        ${r.description?`<span class="desc" title="${esc(r.description)}">${esc(r.description)}</span>`:""}</td>
      <td>${tags}</td><td class="muted">${ago(r.updatedAt)}</td>
      <td class="act"><select class="a" aria-label="Action for ${esc(r.name)}">${ACTIONS.map(([v,l])=>`<option value="${v}">${l}</option>`).join("")}</select>
        <button class="go" ${working||r._deleted?"disabled":""}>Run</button></td></tr>`;
  }).join("");
}

function confirmDelete(full){
  return new Promise(res=>{
    $("#dlgText").textContent=`A backup is saved first, but it isn't a one-click restore. Type ${full} to delete it on GitHub.`;
    const dialog=$("#dlg"), inp=$("#dlgInput");
    inp.value=""; inp.placeholder=full; $("#dlgOk").disabled=true;
    inp.oninput=()=>{$("#dlgOk").disabled=inp.value.trim()!==full;};
    $("#dlgForm").onsubmit=e=>{
      e.preventDefault();
      if(!dialog.open||inp.value.trim()!==full) return;
      dialog.close(); res(full);
    };
    $("#dlgCancel").onclick=()=>{dialog.close(); res("");};
    dialog.oncancel=()=>res("");
    dialog.showModal(); inp.focus();
  });
}

async function runAction(repo,action,snapshot,confirmation=""){
  const label=ACTIONS.find(a=>a[0]===action)[1];
  log(action==="delete"?`Backing up ${repo.nameWithOwner} before deletion…`:`${label}: ${repo.nameWithOwner}…`,"c");
  try{
    const j=await api("/api/action",{context:snapshot.context,repo_id:repo.id,action,
      backup_dir:snapshot.directory,confirm:confirmation},snapshot.token);
    log(j.message, j.ok?"s":"e");
    if(j.ok){
      if(action==="archive") repo.isArchived=true;
      if(action==="unarchive") repo.isArchived=false;
      if(action==="private") repo.visibility="PRIVATE";
      if(action==="delete"){repo._deleted=true; selected.delete(repo.id);}
    }
    return j.ok;
  }catch(e){ log(`${repo.nameWithOwner}: ${e.message}`,"e"); return false; }
}

function snapshot(){return {context, directory:$("#bdir").value,token:$("#token").value.trim()};}
$("#rows").addEventListener("click",async e=>{
  if(working||!context) return;
  const tr=e.target.closest("tr[data-id]"); if(!tr) return;
  const repo=repos.find(r=>r.id===tr.dataset.id); if(!repo||repo._deleted) return;
  if(e.target.classList.contains("sel")){e.target.checked?selected.add(repo.id):selected.delete(repo.id); render(); return;}
  if(!e.target.closest(".go")) return;
  const action=tr.querySelector(".a").value, settings=snapshot();
  working=true; render();
  try{
    const confirmation=action==="delete"?await confirmDelete(repo.nameWithOwner):"";
    if(action!=="delete"||confirmation) await runAction(repo,action,settings,confirmation);
  }finally{working=false; render();}
});
$("#selAll").onchange=e=>{if(working) return; visible().filter(r=>!r._deleted).forEach(r=>e.target.checked?selected.add(r.id):selected.delete(r.id)); render();};
$("#bulkGo").onclick=async()=>{
  if(working||!context) return;
  const rows=repos.filter(r=>selected.has(r.id)&&!r._deleted), action=$("#bulkAction").value, settings=snapshot();
  if(!["backup","archive","private"].includes(action)) return;
  working=true; render();
  try{for(const r of rows){if(!await runAction(r,action,settings)){log("Bulk action stopped at the first error.","e"); break;}}}
  finally{working=false; render();}
};
$("#q").oninput=render;
$("#clear").onclick=()=>$("#log").innerHTML="";
for(const field of ["#user","#token"]){$(field).oninput=()=>{context=null; repos=[]; selected.clear(); render();};}

$("#load").onclick=async()=>{
  if(working||!TOKEN) return;
  const username=$("#user").value.trim(), token=$("#token").value.trim();
  working=true; context=null; repos=[]; selected.clear(); render();
  log(`Fetching repo list for ${username}…`,"c");
  try{ const j=await api("/api/repos",{username},token);
    context=j.context; repos=j.repos.sort((a,b)=>a.name.localeCompare(b.name));
    log(`Loaded ${repos.length} repos.`,"s");
  }catch(e){ log(e.message,"e"); }
  finally{working=false; render();}
};

render();
(async()=>{
  try{ const s=await api("/api/status");
    const p=(ok,t)=>`<span class="pill ${ok?"ok":"bad"}">${t}</span>`;
    $("#pills").innerHTML=p(s.gh,s.gh?"gh installed":"gh missing")+p(s.git,s.git?"git installed":"git missing")+p(s.authed,s.authed?"Logged in":"Not logged in");
    if(!s.git) log("git is not installed — it is required for mirror backups.","e");
    if(!s.gh) log("Install GitHub CLI (gh) on PATH, then reopen Repo Cleaner.","e");
    else if(!s.authed) log("Not logged in. Run: gh auth login — or paste a personal access token in the token field.","e");
    else { log("Environment OK.","s"); $("#load").click(); }
  }catch(e){ log("Status check failed: "+e.message,"e"); }
})();
</script>
</body>
</html>
"""


def is_wsl():
    try:
        return "microsoft" in Path("/proc/version").read_text().lower()
    except OSError:
        return False


def open_browser(url):
    """Open the UI in the default browser, trying OS-specific fallbacks."""
    candidates = []
    if sys.platform == "darwin":
        candidates.append(["open", url])
    elif os.name == "nt":
        try:
            os.startfile(url)  # type: ignore[attr-defined]
            return True
        except OSError:
            pass
    else:
        if is_wsl():
            candidates += [["wslview", url],
                           ["cmd.exe", "/c", "start", "", url],
                           ["powershell.exe", "-NoProfile", "Start-Process", url]]
        candidates += [["xdg-open", url], ["gio", "open", url],
                       ["sensible-browser", url]]
    for cmd in candidates:
        if shutil.which(cmd[0]):
            try:
                subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
                return True
            except OSError:
                continue
    try:
        return webbrowser.open(url, new=2)
    except Exception:
        return False


class LocalServer(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"
    allow_reuse_port = False

    def __init__(self, port):
        self.contexts = OrderedDict()
        self.context_lock = threading.Lock()
        self.action_lock = threading.Lock()
        super().__init__(("127.0.0.1", port), Handler)

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def remember(self, token, targets):
        context = secrets.token_urlsafe(24)
        with self.context_lock:
            self.contexts[context] = (hashlib.sha256(token.encode()).digest(), targets)
            while len(self.contexts) > 16:
                self.contexts.popitem(last=False)
        return context

    def target(self, context, repo_id, token):
        with self.context_lock:
            saved = self.contexts.get(context)
        if (not saved or not secrets.compare_digest(saved[0], hashlib.sha256(token.encode()).digest())
                or repo_id not in saved[1]):
            raise ClientError("The repository or credential context changed. Reload the list.")
        return saved[1][repo_id]


def make_server(port):
    """Bind to the requested port, or the next free one if it's taken."""
    for p in range(port, port + 20):
        try:
            server = LocalServer(p)
            return server, server.server_port
        except OSError:
            continue
    raise SystemExit(f"No free port found between {port} and {port + 19}.")


def main():
    ap = argparse.ArgumentParser(description="Local web UI for cleaning up GitHub repos")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8765)))
    ap.add_argument("--no-browser", action="store_true",
                    help="don't open the browser automatically")
    args = ap.parse_args()
    if os.environ.get("NO_BROWSER") == "1":
        args.no_browser = True

    srv, port = make_server(args.port)
    url = f"http://127.0.0.1:{port}/#{TOKEN}"
    if args.port and port != args.port:
        print(f"Port {args.port} is busy, using {port} instead.", flush=True)
    print(f"Repo Cleaner running at {url}  (Ctrl+C to stop)", flush=True)

    if not args.no_browser:
        # The server socket is already listening, so the page loads immediately.
        def _open():
            if not open_browser(url):
                print(f"Couldn't open a browser automatically. Open {url} yourself.")
        threading.Thread(target=_open, daemon=True).start()

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
        srv.server_close()
        sys.exit(0)


if __name__ == "__main__":
    main()