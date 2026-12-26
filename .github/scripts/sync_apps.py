#!/usr/bin/env python3
"""Refresh apps/apps.json from each app's build branch.

For every platform entry with a "source" (repo, branch, ext, private), take the newest
build file on that branch, read its version (from the app itself, else the file name)
and the branch's last commit date (America/Chicago), and point the download at it.
Public repos are linked directly; private repos' files are copied into apps/downloads/
because their links only work for signed-in owners. Private repos need the
APPS_READ_TOKEN secret; without it they are skipped.
A source with "release" (a tag, or ":latest" for the newest release) and "asset" (file name) reads that GitHub release asset instead of a branch.
Entries with a "play" source (package name) read the version and update date from the
Google Play listing. A source never moves an entry to an older version than it shows.
"""
import datetime, glob, json, os, plistlib, re, shutil, subprocess, sys, tempfile, zipfile
from zoneinfo import ZoneInfo

SITE = "https://poleman16ft-dev.github.io/apps/downloads/"
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA = os.path.join(ROOT, "apps", "apps.json")
DL = os.path.join(ROOT, "apps", "downloads")
TOKEN = os.environ.get("APPS_READ_TOKEN", "").strip()

def vkey(v):
    return [int(x) for x in re.findall(r"\d+", v or "")] or [0]

def ver_from_name(name):
    m = re.search(r"v?(\d+(?:\.\d+)+)", name)
    return m.group(1) if m else ""

def ver_from_ipa(path):
    with zipfile.ZipFile(path) as z:
        for n in z.namelist():
            if re.fullmatch(r"Payload/[^/]+\.app/Info\.plist", n):
                return plistlib.loads(z.read(n)).get("CFBundleShortVersionString", "")
    return ""

def ver_from_apk(path):
    for tool in sorted(glob.glob(os.path.join(os.environ.get("ANDROID_HOME", "/nonexistent"), "build-tools", "*", "aapt2")), reverse=True):
        r = subprocess.run([tool, "dump", "badging", path], capture_output=True, text=True)
        m = re.search(r"versionName='([^']+)'", r.stdout)
        if m:
            return m.group(1)
    with zipfile.ZipFile(path) as z:
        s = z.read("AndroidManifest.xml").decode("utf-16le", "ignore")
    m = re.findall(r"\d+\.\d+(?:\.\d+)*", s)
    return m[0] if m else ""

def clone(repo, branch, private, dest):
    auth = f"x-access-token:{TOKEN}@" if private else ""
    url = f"https://{auth}github.com/{repo}.git"
    r = subprocess.run(["git", "clone", "-q", "--depth", "1", "-b", branch, url, dest], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(r.stderr.replace(TOKEN, "***") if TOKEN else r.stderr)
    out = subprocess.run(["git", "-C", dest, "log", "-1", "--format=%cI"], capture_output=True, text=True, check=True).stdout.strip()
    return datetime.datetime.fromisoformat(out).astimezone(ZoneInfo("America/Chicago")).date().isoformat()

def fetch_release(src, dest):
    import urllib.request
    hdr = {"Accept": "application/vnd.github+json", "User-Agent": "kl-apps-sync"}
    if TOKEN:
        hdr["Authorization"] = f"Bearer {TOKEN}"
    tag = src["release"]
    api = f"https://api.github.com/repos/{src['repo']}/releases/" + ("latest" if tag == ":latest" else f"tags/{tag}")
    rel = json.load(urllib.request.urlopen(urllib.request.Request(api, headers=hdr), timeout=60))
    asset = next((a for a in rel.get("assets", []) if a["name"] == src["asset"]), None)
    if not asset:
        raise RuntimeError(f"no {src['asset']} on release {src['release']}")
    req = urllib.request.Request(asset["url"], headers=dict(hdr, Accept="application/octet-stream"))
    with urllib.request.urlopen(req, timeout=300) as r, open(os.path.join(dest, asset["name"]), "wb") as f:
        shutil.copyfileobj(r, f)
    when = datetime.datetime.fromisoformat(asset["updated_at"].replace("Z", "+00:00"))
    return when.astimezone(ZoneInfo("America/Chicago")).date().isoformat()

def play_info(pkg):
    import urllib.request
    req = urllib.request.Request(f"https://play.google.com/store/apps/details?id={pkg}&hl=en_US&gl=US",
                                 headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "en-US"})
    h = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "ignore")
    v = re.search(r'"141":\[\[\["([^"]+)"\]\]', h)
    t = re.search(r'"146":\[\["[^"]*",\[(\d+)', h)
    if not v or not t:
        raise RuntimeError("version or date not found on the Play listing")
    date = datetime.datetime.fromtimestamp(int(t.group(1)), ZoneInfo("America/Chicago")).date().isoformat()
    return v.group(1), date

def check_token(repos):
    """Print what GitHub thinks of APPS_READ_TOKEN, without printing the token."""
    import urllib.request, urllib.error
    if not TOKEN:
        print("token: APPS_READ_TOKEN is not set")
        return
    kind = ("fine-grained (github_pat_)" if TOKEN.startswith("github_pat_") else
            "classic (ghp_)" if TOKEN.startswith("ghp_") else "unrecognized format")
    print(f"token: {len(TOKEN)} characters, {kind}")
    def status(url):
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {TOKEN}", "User-Agent": "kl-apps-sync"})
        try:
            return urllib.request.urlopen(req, timeout=30).status
        except urllib.error.HTTPError as ex:
            return ex.code
    s = status("https://api.github.com/rate_limit")
    print("token: GitHub accepts it" if s == 200 else f"token: GitHub rejects it (HTTP {s}): expired, revoked or pasted wrong")
    if s == 200:
        for r in sorted(repos):
            c = status(f"https://api.github.com/repos/{r}")
            print(f"token: {r}: " + ("can read" if c == 200 else f"cannot read (HTTP {c}); add this repo to the token"))

def main():
    data = json.load(open(DATA))
    check_token({(e.get("source") or {}).get("repo") for a in data["apps"] for e in (a.get("android") or {}, a.get("ios") or {})
                 if (e.get("source") or {}).get("private")})
    changed = []
    for app in data["apps"]:
        for plat in ("android", "ios"):
            e = app.get(plat) or {}
            src = e.get("source")
            if not src:
                continue
            label = f'{app["name"]} {plat}'
            if src.get("play"):
                try:
                    ver, date = play_info(src["play"])
                    if e.get("version") == ver and e.get("updated") == date:
                        print(f"ok   {label}: {ver} ({date}) Google Play")
                    else:
                        e.update(version=ver, updated=date)
                        changed.append(f"{label} {ver}")
                        print(f"NEW  {label}: {ver} ({date}) Google Play")
                except Exception as ex:
                    print(f"FAIL {label}: {ex}", file=sys.stderr)
                continue
            if src.get("private") and not TOKEN:
                print(f"skip {label}: private repo and no APPS_READ_TOKEN")
                continue
            tmp = tempfile.mkdtemp()
            try:
                if src.get("release"):
                    date = fetch_release(src, tmp)
                else:
                    date = clone(src["repo"], src["branch"], src.get("private"), tmp)
                files = [f for f in os.listdir(tmp) if f.lower().endswith(src["ext"])]
                if not files:
                    print(f"skip {label}: no {src['ext']} on {src.get('branch') or src.get('release')}")
                    continue
                path = {f: os.path.join(tmp, f) for f in files}
                vers = {f: (ver_from_ipa(path[f]) if f.endswith(".ipa") else ver_from_apk(path[f])) or ver_from_name(f) for f in files}
                best = max(sorted(files), key=lambda f: (vkey(vers[f]), bool(vers[f]) and vers[f] in f))
                ver = vers[best]
                if ver and e.get("version") and vkey(e["version"]) > vkey(ver):
                    print(f"keep {label}: page has {e['version']}, newer than {ver} on {src.get('branch') or src.get('release')}")
                    continue
                if src.get("private"):
                    stem, ext = os.path.splitext(best)
                    if ver and ver not in stem:
                        stem = f"{stem}_v{ver}"
                    name = re.sub(r"[^A-Za-z0-9._-]", "_", stem) + ext
                    url = SITE + name
                else:
                    name = None
                    url = f"https://raw.githubusercontent.com/{src['repo']}/{src['branch']}/{best}"
                if e.get("url") == url and e.get("version") == ver and e.get("updated") == date:
                    print(f"ok   {label}: {ver} ({date})")
                    continue
                old = e.get("url", "")
                if name:
                    shutil.copyfile(path[best], os.path.join(DL, name))
                if old.startswith(SITE) and old != url:
                    oldf = os.path.join(DL, old[len(SITE):])
                    if os.path.isfile(oldf):
                        os.remove(oldf)
                e.update(url=url, version=ver, updated=date)
                changed.append(f"{label} {ver}")
                print(f"NEW  {label}: {ver} ({date}) {url}")
            except Exception as ex:
                print(f"FAIL {label}: {ex}", file=sys.stderr)
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
    if changed:
        with open(DATA, "w") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
    with open(os.environ.get("GITHUB_OUTPUT", os.devnull), "a") as f:
        f.write("changed=" + "; ".join(changed) + "\n")

if __name__ == "__main__":
    main()
