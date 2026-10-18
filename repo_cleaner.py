#!/usr/bin/env python3
"""
Repo Cleaner — a local web UI for tidying up your GitHub repositories.

Actions per repo: keep, backup (git clone --mirror), archive/unarchive,
make private, delete (always backs up first and asks you to type the name).

Usage:
  python3 repo_cleaner.py                 # starts the server and opens your browser
  python3 repo_cleaner.py --port 9000     # custom port (falls back to next free one)
  python3 repo_cleaner.py --no-browser    # don't open the browser

Requirements: Python 3.8+ and git. No pip installs.
The GitHub CLI (gh) is NOT required up front — if it is missing the app
downloads it automatically into ~/.repo-cleaner/gh (one click in the UI).
The server only listens on 127.0.0.1 and every API call needs a per-run token.
"""
import argparse
import json
import os
import platform
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import threading
import urllib.request
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DEFAULT_USERNAME = os.environ.get("GH_USERNAME", "williams-joseph")
DEFAULT_BACKUP_DIR = os.environ.get("BACKUP_DIR", str(Path.home() / "github-backups"))
DEFAULT_REGEX = os.environ.get(
    "CANDIDATE_REGEX",
    ".*(learn|practice|test|scratch|playground|demo|experiment|tmp|sandbox).*",
)
TOKEN = secrets.token_urlsafe(24)
NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
GH_DIR = Path(os.environ.get("REPO_CLEANER_GH_DIR", str(Path.home() / ".repo-cleaner" / "gh")))
GH_RELEASE_API = "https://api.github.com/repos/cli/cli/releases/latest"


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
    env["GIT_TERMINAL_PROMPT"] = "0"
    if token:
        env["GH_TOKEN"] = token
    return env


def gh_exec():
    """Locate a usable gh executable: PATH first, then the local install dir."""
    found = shutil.which("gh")
    if found:
        return found
    local = GH_DIR / "bin" / ("gh.exe" if os.name == "nt" else "gh")
    return str(local) if local.exists() else None


def _gh_asset_name(version):
    machine = platform.machine().lower()
    arch = "arm64" if machine in ("arm64", "aarch64") else "amd64"
    if sys.platform == "win32":
        return f"gh_{version}_windows_{arch}.zip"
    if sys.platform == "darwin":
        return f"gh_{version}_macOS_{arch}.zip"
    return f"gh_{version}_linux_{arch}.tar.gz"


def install_gh():
    """Download the latest GitHub CLI into GH_DIR. Idempotent."""
    existing = gh_exec()
    if existing:
        return True, f"gh already available: {existing}"
    req = urllib.request.Request(GH_RELEASE_API, headers={"User-Agent": "repo-cleaner"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        rel = json.load(resp)
    version = (rel.get("tag_name") or "").lstrip("v")
    if not version:
        raise RuntimeError("Could not determine the latest gh version.")
    asset = _gh_asset_name(version)
    url = next((a["browser_download_url"] for a in rel.get("assets", [])
                if a["name"] == asset), None)
    if not url:
        raise RuntimeError(f"No gh release asset for this platform ({asset}).")
    GH_DIR.parent.mkdir(parents=True, exist_ok=True)
    tmp = GH_DIR.parent / f"gh-{version}.download"
    urllib.request.urlretrieve(url, tmp)
    if GH_DIR.exists():
        shutil.rmtree(GH_DIR, ignore_errors=True)
    if asset.endswith(".zip"):
        with zipfile.ZipFile(tmp) as z:
            z.extractall(GH_DIR)
    else:
        with tarfile.open(tmp) as t:
            t.extractall(GH_DIR)
    try:
        os.remove(tmp)
    except OSError:
        pass
    # Archives unpack to gh_<version>_<os>_<arch>/{bin,share,...} — hoist one level.
    inner = [p for p in GH_DIR.iterdir() if p.is_dir()]
    if len(inner) == 1 and (inner[0] / "bin").is_dir():
        for item in inner[0].iterdir():
            shutil.move(str(item), str(GH_DIR / item.name))
        try:
            inner[0].rmdir()
        except OSError:
            pass
    exe = gh_exec()
    if not exe:
        raise RuntimeError("Download finished but the gh binary was not found.")
    if os.name != "nt":
        os.chmod(exe, 0o755)
    ok, out = run([exe, "--version"], timeout=30)
    if not ok:
        raise RuntimeError(f"gh installed but does not run: {out}")
    return True, f"Installed {out.splitlines()[0]} at {exe}"


def check_env(token=""):
    gh = gh_exec()
    git = shutil.which("git") is not None
    authed, auth_msg = (False, "gh not installed")
    if gh:
        authed, auth_msg = run([gh, "auth", "status"], timeout=30, env=make_env(token))
    return {"gh": gh is not None, "gh_path": gh or "", "git": git,
            "authed": authed, "auth_message": auth_msg}


def list_repos(username, token=""):
    gh = gh_exec()
    if not gh:
        raise RuntimeError("gh is not installed yet.")
    ok, out = run([
        gh, "repo", "list", username, "--limit", "1000",
        "--json", "name,visibility,updatedAt,isArchived,description,diskUsage,isFork",
    ], timeout=120, env=make_env(token))
    if not ok:
        raise RuntimeError(out or "gh repo list failed")
    return json.loads(out or "[]")


def backup(username, repo, backup_dir, token=""):
    gh = gh_exec()
    if not gh:
        return False, "gh is not installed yet."
    dest = Path(backup_dir).expanduser() / f"{repo}.git"
    if dest.exists():
        return True, f"Backup already exists: {dest}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    # gh repo clone uses your gh login, so private repos back up too
    ok, out = run([gh, "repo", "clone", f"{username}/{repo}", str(dest), "--", "--mirror"],
                  env=make_env(token))
    return ok, (f"Backup complete: {dest}" if ok else f"Backup failed: {out}")


def do_action(username, repo, action, backup_dir, confirm="", token=""):
    if not NAME_RE.match(repo) or not NAME_RE.match(username):
        return False, "Invalid repo or username."
    full = f"{username}/{repo}"
    if action == "keep":
        return True, f"Keeping: {repo}"
    if action == "skip":
        return True, f"Skipping: {repo}"
    gh = gh_exec()
    if not gh:
        return False, "gh is not installed yet — click “Install gh” first."
    if action == "backup":
        return backup(username, repo, backup_dir, token)
    if action == "archive":
        ok, out = run([gh, "api", "-X", "PATCH", f"repos/{full}", "-F", "archived=true"],
                      env=make_env(token))
        return ok, ("Archived." if ok else f"Archive failed: {out}")
    if action == "unarchive":
        ok, out = run([gh, "api", "-X", "PATCH", f"repos/{full}", "-F", "archived=false"],
                      env=make_env(token))
        return ok, ("Unarchived." if ok else f"Unarchive failed: {out}")
    if action == "private":
        ok, out = run([gh, "repo", "edit", full, "--visibility", "private",
                       "--accept-visibility-change-consequences"], env=make_env(token))
        if not ok and "unknown flag" in out:
            ok, out = run([gh, "repo", "edit", full, "--visibility", "private"],
                          env=make_env(token))
        return ok, ("Made private." if ok else f"Make private failed: {out}")
    if action == "delete":
        if confirm != repo:
            return False, "Deletion canceled: confirmation text did not match the repo name."
        ok, msg = backup(username, repo, backup_dir, token)
        if not ok:
            return False, f"Refusing to delete — {msg}"
        ok, out = run([gh, "repo", "delete", full, "--yes"], env=make_env(token))
        if not ok and "unknown flag" in out:
            ok, out = run([gh, "repo", "delete", full, "--confirm"], env=make_env(token))
        return ok, (f"{msg}\nDeleted: {repo}" if ok else f"{msg}\nDelete failed: {out}")
    return False, f"Unknown action: {action}"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj))

    def _authorized(self):
        return secrets.compare_digest(self.headers.get("X-Token", ""), TOKEN)

    def _gh_token(self):
        return self.headers.get("X-GH-Token", "") or ""

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            html = (PAGE.replace("__TOKEN__", TOKEN)
                        .replace("__USERNAME__", json.dumps(DEFAULT_USERNAME))
                        .replace("__BACKUP__", json.dumps(DEFAULT_BACKUP_DIR))
                        .replace("__REGEX__", json.dumps(DEFAULT_REGEX)))
            return self._send(200, html, "text/html; charset=utf-8")
        if not self._authorized():
            return self._json(403, {"error": "forbidden"})
        if self.path == "/api/status":
            return self._json(200, check_env(self._gh_token()))
        self._json(404, {"error": "not found"})

    def do_POST(self):
        if not self._authorized():
            return self._json(403, {"error": "forbidden"})
        length = int(self.headers.get("Content-Length", 0) or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return self._json(400, {"error": "bad json"})
        try:
            if self.path == "/api/install-gh":
                try:
                    ok, msg = install_gh()
                except Exception as e:
                    return self._json(200, {"ok": False, "message": f"Install failed: {e}"})
                return self._json(200, {"ok": ok, "message": msg})
            if self.path == "/api/repos":
                username = body.get("username", DEFAULT_USERNAME)
                if not NAME_RE.match(username):
                    return self._json(400, {"error": "Invalid username"})
                return self._json(200, {"repos": list_repos(username, self._gh_token())})
            if self.path == "/api/action":
                ok, msg = do_action(
                    body.get("username", DEFAULT_USERNAME), body.get("repo", ""),
                    body.get("action", ""), body.get("backup_dir", DEFAULT_BACKUP_DIR),
                    body.get("confirm", ""), self._gh_token())
                return self._json(200, {"ok": ok, "message": msg})
        except Exception as e:  # surface errors to the UI log
            return self._json(500, {"error": str(e)})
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
.settings{display:grid;grid-template-columns:160px 1fr 1fr 200px auto;gap:10px;padding:14px;align-items:end}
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
.seg{display:inline-flex;border:1px solid var(--line);border-radius:7px;overflow:hidden}
.seg button{border:0;border-radius:0;background:transparent;color:var(--muted);padding:6px 12px}
.seg button.on{background:var(--panel2);color:var(--text)}
.search{max-width:220px}
.tablewrap{overflow:auto;max-height:calc(100vh - 290px);min-height:240px}
table{width:100%;border-collapse:collapse}
th,td{text-align:left;padding:9px 14px;border-top:1px solid var(--line);vertical-align:middle}
th{position:sticky;top:0;background:var(--panel);font-size:12px;color:var(--muted);font-weight:600;z-index:1;border-top:0;border-bottom:1px solid var(--line)}
tr:hover td{background:#191c24}
td.name{font:13px var(--mono)} td.name a{color:var(--text);text-decoration:none} td.name a:hover{color:var(--accent)}
td.name .desc{display:block;font:12px var(--sans);color:var(--muted);max-width:420px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tag{font-size:11px;padding:1px 8px;border-radius:99px;border:1px solid var(--line);color:var(--muted);margin-right:4px;white-space:nowrap}
.tag.cand{color:var(--warn);border-color:#5a4422} .tag.pub{color:#7fb0ff;border-color:#2a3c5e} .tag.arch{color:var(--muted)}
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
      <div><label for="regex">Candidate pattern (regex)</label><input type="text" id="regex"></div>
      <div><label for="bdir">Backup directory</label><input type="text" id="bdir"></div>
      <div><label for="token">GitHub token (optional)</label><input type="password" id="token" placeholder="PAT if not logged in" autocomplete="off" title="Classic PAT needs repo + delete_repo scopes. Sent only to this local server, never stored."></div>
      <button class="primary" id="load">Load repos</button>
    </div>
    <div class="toolbar">
      <div class="seg" role="group" aria-label="Filter">
        <button data-f="cand" class="on">Candidates</button><button data-f="all">All</button>
      </div>
      <input type="text" class="search" id="q" placeholder="Search…" aria-label="Search repos">
      <span class="count" id="count"></span>
      <span style="flex:1"></span>
      <select id="bulkAction" style="width:auto" aria-label="Bulk action">
        <option value="backup">Backup only</option><option value="archive">Archive</option>
        <option value="private">Make private</option><option value="delete">Delete</option>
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
    <div class="legend">Delete always makes a mirror backup first and asks you to type the repo name. Missing gh installs itself into ~/.repo-cleaner/gh; the token field is only needed if you are not logged in via gh.</div>
  </aside>
</main>

<dialog id="dlg"><form method="dialog" class="dlg" id="dlgForm">
  <h3 id="dlgTitle">Delete repository</h3>
  <p id="dlgText"></p>
  <input type="text" id="dlgInput" autocomplete="off" aria-label="Confirmation">
  <div class="row"><button value="cancel" type="submit" formnovalidate>Cancel</button>
  <button class="danger" id="dlgOk" value="ok" type="submit" disabled>Delete</button></div>
</form></dialog>

<script>
const TOKEN="__TOKEN__";
const $=s=>document.querySelector(s);
$("#user").value=__USERNAME__; $("#regex").value=__REGEX__; $("#bdir").value=__BACKUP__;
let repos=[], filter="cand", selected=new Set(), busy=new Set();
const ACTIONS=[["keep","Keep"],["backup","Backup only"],["archive","Archive"],["unarchive","Unarchive"],["private","Make private"],["delete","Delete"],["skip","Skip"]];

async function api(path,body){
  const h={"X-Token":TOKEN,"Content-Type":"application/json"};
  const t=$("#token").value.trim(); if(t) h["X-GH-Token"]=t;
  const r=await fetch(path,{method:body?"POST":"GET",headers:h,body:body?JSON.stringify(body):undefined});
  const j=await r.json(); if(!r.ok) throw new Error(j.error||r.statusText); return j;
}
function log(msg,cls="i"){
  const d=document.createElement("div"); d.className=cls;
  d.textContent=`[${new Date().toLocaleTimeString()}] ${msg}`; $("#log").appendChild(d); $("#log").scrollTop=1e9;
}
function rx(){ try{ return new RegExp("^(?:"+$("#regex").value+")$"); }catch{ return null; } }
function isCand(n){ const r=rx(); return r? r.test(n):false; }
function ago(iso){ const d=(Date.now()-new Date(iso))/864e5;
  if(d<1) return "today"; if(d<30) return Math.floor(d)+"d ago"; if(d<365) return Math.floor(d/30)+"mo ago"; return (d/365).toFixed(1)+"y ago"; }
function esc(s){ return String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c])); }

function visible(){
  const q=$("#q").value.toLowerCase();
  return repos.filter(r=>(filter==="all"||isCand(r.name)) && (!q||r.name.toLowerCase().includes(q)));
}
function render(){
  $("#regex").style.borderColor = rx()? "" : "var(--danger)";
  const list=visible(), tb=$("#rows");
  const nc=repos.filter(r=>isCand(r.name)).length;
  $("#count").textContent = repos.length? `${list.length} shown · ${nc} candidates · ${repos.length} total` : "";
  if(!repos.length){ return; }
  if(!list.length){ tb.innerHTML=`<tr><td colspan="5" class="empty">No repos match. Try “All” or adjust the pattern.</td></tr>`; return; }
  const user=$("#user").value;
  tb.innerHTML=list.map(r=>{
    const tags=[ isCand(r.name)?'<span class="tag cand">candidate</span>':'',
      `<span class="tag ${r.visibility==="PUBLIC"?"pub":""}">${esc(r.visibility.toLowerCase())}</span>`,
      r.isArchived?'<span class="tag arch">archived</span>':'', r.isFork?'<span class="tag">fork</span>':'',
      r._deleted?'<span class="tag gone">deleted</span>':''].join("");
    const b=busy.has(r.name);
    return `<tr data-n="${esc(r.name)}" class="${r._deleted?"deleted":""}">
      <td><input type="checkbox" class="sel" ${selected.has(r.name)?"checked":""} ${r._deleted?"disabled":""} aria-label="Select ${esc(r.name)}"></td>
      <td class="name"><a href="https://github.com/${esc(user)}/${esc(r.name)}" target="_blank" rel="noopener">${esc(r.name)}</a>
        ${r.description?`<span class="desc" title="${esc(r.description)}">${esc(r.description)}</span>`:""}</td>
      <td>${tags}</td><td class="muted">${ago(r.updatedAt)}</td>
      <td class="act"><select class="a" aria-label="Action for ${esc(r.name)}">${ACTIONS.map(([v,l])=>`<option value="${v}">${l}</option>`).join("")}</select>
        <button class="go" ${b?"disabled":""}>${b?'<span class="spinner"></span>':"Run"}</button></td></tr>`;
  }).join("");
  $("#selAll").checked = list.length>0 && list.every(r=>selected.has(r.name));
  $("#bulkGo").disabled = selected.size===0;
  $("#bulkGo").textContent = selected.size? `Apply to ${selected.size} selected` : "Apply to selected";
}

function confirmDelete(names){
  return new Promise(res=>{
    const single=names.length===1, need=single?names[0]:"DELETE";
    $("#dlgTitle").textContent= single? "Delete repository" : `Delete ${names.length} repositories`;
    $("#dlgText").innerHTML = (single? `This permanently deletes <code>${esc(names[0])}</code> on GitHub.`
      : `This permanently deletes: <code>${names.map(esc).join("</code> <code>")}</code>.`)
      + ` A mirror backup is made first. Type <code>${esc(need)}</code> to confirm.`;
    const inp=$("#dlgInput"); inp.value=""; $("#dlgOk").disabled=true;
    inp.oninput=()=>{$("#dlgOk").disabled = inp.value!==need;};
    $("#dlg").onclose=()=>res($("#dlg").returnValue==="ok" && inp.value===need);
    $("#dlg").returnValue=""; $("#dlg").showModal(); inp.focus();
  });
}

async function runAction(name,action,skipConfirm){
  if(action==="delete" && !skipConfirm){ if(!await confirmDelete([name])){ log(`Deletion canceled for ${name}`); return; } }
  const label=ACTIONS.find(a=>a[0]===action)[1];
  busy.add(name); render(); log(`${label}: ${name}…`,"c");
  try{
    const j=await api("/api/action",{username:$("#user").value,repo:name,action,backup_dir:$("#bdir").value,confirm:action==="delete"?name:""});
    log(j.message, j.ok?"s":"e");
    if(j.ok){ const r=repos.find(x=>x.name===name);
      if(action==="archive") r.isArchived=true; if(action==="unarchive") r.isArchived=false;
      if(action==="private") r.visibility="PRIVATE"; if(action==="delete"){ r._deleted=true; selected.delete(name);} }
  }catch(e){ log(`${name}: ${e.message}`,"e"); }
  busy.delete(name); render();
}

$("#rows").addEventListener("click",e=>{
  const tr=e.target.closest("tr[data-n]"); if(!tr) return; const n=tr.dataset.n;
  if(e.target.closest(".go")) runAction(n, tr.querySelector(".a").value);
  if(e.target.classList.contains("sel")){ e.target.checked?selected.add(n):selected.delete(n); render(); }
});
$("#selAll").onchange=e=>{ visible().filter(r=>!r._deleted).forEach(r=>e.target.checked?selected.add(r.name):selected.delete(r.name)); render(); };
$("#bulkGo").onclick=async()=>{
  const names=[...selected], action=$("#bulkAction").value;
  if(action==="delete" && !await confirmDelete(names)){ log("Bulk deletion canceled"); return; }
  for(const n of names) await runAction(n,action,true);
  log(`Bulk ${action} finished (${names.length} repos).`,"c");
};
document.querySelectorAll(".seg button").forEach(b=>b.onclick=()=>{
  filter=b.dataset.f; document.querySelectorAll(".seg button").forEach(x=>x.classList.toggle("on",x===b)); render(); });
$("#q").oninput=render; $("#regex").oninput=render;
$("#clear").onclick=()=>$("#log").innerHTML="";

$("#load").onclick=async()=>{
  const btn=$("#load"); btn.disabled=true; btn.innerHTML='<span class="spinner"></span> Loading';
  log(`Fetching repo list for ${$("#user").value}…`,"c");
  try{ const j=await api("/api/repos",{username:$("#user").value});
    repos=j.repos.sort((a,b)=>a.name.localeCompare(b.name)); selected.clear();
    log(`Loaded ${repos.length} repos, ${repos.filter(r=>isCand(r.name)).length} candidates.`,"s");
    if(!repos.length) $("#rows").innerHTML=`<tr><td colspan="5" class="empty">No repos found for this user.</td></tr>`;
  }catch(e){ log(e.message,"e"); }
  btn.disabled=false; btn.textContent="Reload"; render();
};

(async()=>{
  try{ const s=await api("/api/status");
    const p=(ok,t)=>`<span class="pill ${ok?"ok":"bad"}">${t}</span>`;
    $("#pills").innerHTML=p(s.gh,s.gh?"gh installed":"gh missing")+p(s.git,s.git?"git installed":"git missing")+p(s.authed,s.authed?"Logged in":"Not logged in");
    if(!s.git) log("git is not installed — it is required for mirror backups.","e");
    if(!s.gh){
      log("GitHub CLI (gh) not found. It can be installed automatically — no terminal needed.","e");
      const b=document.createElement("button"); b.className="primary"; b.textContent="Install gh";
      b.onclick=async()=>{ b.disabled=true; b.innerHTML='<span class="spinner"></span> Installing…';
        log("Downloading GitHub CLI (~15 MB, can take a minute)…","c");
        try{ const j=await api("/api/install-gh",{}); log(j.message, j.ok?"s":"e");
          if(j.ok){ setTimeout(()=>location.reload(),600); return; } }
        catch(e){ log(e.message,"e"); }
        b.disabled=false; b.textContent="Install gh"; };
      $("#pills").appendChild(b);
    }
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


def make_server(port):
    """Bind to the requested port, or the next free one if it's taken."""
    for p in range(port, port + 20):
        try:
            return ThreadingHTTPServer(("127.0.0.1", p), Handler), p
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
    url = f"http://127.0.0.1:{port}"
    if port != args.port:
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