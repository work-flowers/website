#!/usr/bin/env python3
"""Check that work.flowers is actually serving what this repo says it should.

    scripts/verify-live.py             # against origin/main
    scripts/verify-live.py <ref|sha>   # against anything else

Reading the live page tells you a pin is *present*. It cannot tell you the pin
is *right* — a stale or mistyped SHA looks identical in the HTML. So the load
bearing check here is the hash comparison: fetch what jsDelivr actually serves
for each pin and compare it byte for byte against the repo at the expected
commit. Everything else is drift detection around that.

Exits non-zero with a checklist of what is wrong. No third-party imports.
"""

import argparse
import hashlib
import json
import pathlib
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request

REPO = pathlib.Path(subprocess.run(
    ["git", "rev-parse", "--show-toplevel"],
    capture_output=True, text=True, check=True).stdout.strip())

SITE = "https://www.work.flowers"
CDN = "https://cdn.jsdelivr.net/gh/work-flowers/website@{sha}/{path}"
UA = "work.flowers-deploy-verifier"

# Files pinned from Bullet's head, and so served to every visitor.
PINNED = ["charm_style_sheet.css", "bullet_bundle.js"]

# Pages worth fetching, and why. The four after the first two are the ones that
# used to carry their own page-level custom-code paste (see the body-class table
# in bullet_bundle.js); they are here so the verifier notices if one comes back.
PAGES = {
    "/": "page-index",
    "/about-us/": "page-about-us",
    "/legal/msa/": "page-legal-msa",
    "/legal/dpa/": "page-legal-dpa",
    "/privacy/": "page-privacy",
    "/inviting-us-to-zapier/": "page-inviting-us-to-zapier",
    "/blog/": "page-blog",
    "/case-studies/": "page-case-studies",
    "/pricing/": "page-pricing",
}

THEME_BASELINE = REPO / "bullet_theme_baseline.css"

GREEN, RED, YELLOW, DIM, RESET = "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[0m"


class Report:
    def __init__(self):
        self.rows = []

    def add(self, status, name, detail=""):
        self.rows.append((status, name, detail))

    ok = lambda self, n, d="": self.add("ok", n, d)
    fail = lambda self, n, d="": self.add("fail", n, d)
    warn = lambda self, n, d="": self.add("warn", n, d)

    @property
    def failed(self):
        return any(s == "fail" for s, _, _ in self.rows)

    def render(self):
        mark = {"ok": f"{GREEN}✓{RESET}", "fail": f"{RED}✗{RESET}", "warn": f"{YELLOW}!{RESET}"}
        for status, name, detail in self.rows:
            print(f"  {mark[status]} {name}")
            for line in (detail.splitlines() if detail else []):
                print(f"      {DIM}{line}{RESET}")


class Missing(Exception):
    """The URL answered, but not with a 200."""


def fetch(url, binary=False):
    """Fetch a URL, preferring curl.

    A Homebrew or python.org interpreter often has no CA bundle, so urllib
    raises CERTIFICATE_VERIFY_FAILED on every https call while curl — using the
    system trust store — is fine. Since this tool exists to be run without
    ceremony, use curl when it is there and keep urllib as the fallback.
    """
    if shutil.which("curl"):
        r = subprocess.run(
            ["curl", "-sS", "--fail-with-body", "--max-time", "30",
             "-A", UA, "-w", "\n%{http_code}", url],
            capture_output=True)
        body, _, code = r.stdout.rpartition(b"\n")
        if r.returncode != 0 and not code.isdigit():
            raise RuntimeError(r.stderr.decode(errors="replace").strip() or
                               f"curl exit {r.returncode}")
        if code != b"200":
            raise Missing(f"HTTP {code.decode()}")
        return body if binary else body.decode("utf-8", "replace")

    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raise Missing(f"HTTP {e.code}") from None
    return raw if binary else raw.decode("utf-8", "replace")


def redirect_of(url):
    """Where a URL redirects to, or None if it does not answer with a 3xx.

    Asked without following, so a Bullet Settings -> Redirects rule shows up as
    itself rather than as whatever page it lands on.
    """
    if shutil.which("curl"):
        r = subprocess.run(
            ["curl", "-sS", "-o", "/dev/null", "--max-time", "30", "-A", UA,
             "-w", "%{http_code} %{redirect_url}", url],
            capture_output=True, text=True)
        code, _, loc = r.stdout.partition(" ")
        return (loc.strip() or "?") if code.startswith("3") else None

    class NoFollow(urllib.request.HTTPRedirectHandler):
        redirect_request = lambda *a, **k: None
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        urllib.request.build_opener(NoFollow).open(req, timeout=30)
    except urllib.error.HTTPError as e:
        if 300 <= e.code < 400:
            return e.headers.get("Location", "?")
    except Exception:
        pass
    return None


def unlaunched(path):
    """The redirect target if `path` is parked behind a Bullet redirect.

    A page can be ticked for publish in Pages List but held behind a redirect
    until it is approved, as `/pricing -> /` was. Bullet matches the slashless
    path, so `/pricing/` 404s and `/pricing` answers 302. Only a redirect somewhere
    other than the page's own trailing-slash form counts; Bullet's normal
    308 from `/x` to `/x/` is a live page, not a parked one.
    """
    bare = path.rstrip("/")
    for url in (SITE + path, SITE + bare):
        loc = redirect_of(url)
        if loc and loc.rstrip("/") not in (bare, SITE + bare):
            return loc
    return None


def git_show(sha, path):
    r = subprocess.run(["git", "show", f"{sha}:{path}"],
                       capture_output=True, cwd=REPO)
    return r.stdout if r.returncode == 0 else None


def sha256(b):
    return hashlib.sha256(b).hexdigest()[:16]


def head_pins(html):
    """Every jsDelivr pin on the page, as (sha, filename)."""
    return re.findall(r"cdn\.jsdelivr\.net/gh/work-flowers/website@([0-9a-f]+)/([^\"'?]+)", html)


def tag_set(markup):
    """Normalise <link>/<script> tags to a comparable set.

    Bullet stamps data-bullet-head-type="global" onto everything it injects
    from the head paste, and is free to reorder attributes, so compare on
    (tag name, sorted attributes) with that marker removed.
    """
    out = set()
    for m in re.finditer(r"<(link|script)\b([^>]*)>", markup, re.I):
        name, attrs = m.group(1).lower(), m.group(2)
        attrs = re.sub(r'\s*data-bullet-head-type="[^"]*"', "", attrs)
        pairs = re.findall(r'([\w:-]+)(?:=(?:"([^"]*)"|\'([^\']*)\'|([^\s>]+)))?', attrs)
        norm = tuple(sorted(f"{k}={(a or b or c or '')}" for k, a, b, c in pairs if k))
        # The ld+json script carries content, not attributes; handled separately.
        if name == "script" and any(p.startswith("type=application/ld+json") for p in norm):
            continue
        out.add((name, norm))
    return out


def ld_json_blocks(html):
    return re.findall(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
                      html, re.S | re.I)


def footer_embed(html):
    m = re.search(r"<div class=footer-embed>(.*?)(?=<div id=\"bullet-custom-global-body\")",
                  html, re.S)
    return m.group(1) if m else None


def page_body_paste(html):
    m = re.search(r'<div id="bullet-custom-page-body">(.*?)</div>\s*<script', html, re.S)
    return m.group(1).strip() if m else ""


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("ref", nargs="?", default="origin/main",
                    help="commit the live site is expected to be pinned to")
    args = ap.parse_args()

    # Refresh the remote ref before resolving it. A stale origin/main would make
    # this tool agree with a stale bullet-head.sh and call a one-commit-behind
    # site green -- a silent mismatch, which is the one thing it exists to catch.
    if args.ref.startswith("origin/"):
        if subprocess.run(["git", "fetch", "--quiet", "origin"],
                          cwd=REPO, capture_output=True).returncode != 0:
            print(f"  {YELLOW}!{RESET} could not reach origin — "
                  f"{args.ref} may be stale\n")

    r = subprocess.run(["git", "rev-parse", "--verify", f"{args.ref}^{{commit}}"],
                       capture_output=True, text=True, cwd=REPO)
    if r.returncode != 0:
        sys.exit(f"error  '{args.ref}' is not a commit.")
    sha = r.stdout.strip()

    print(f"\nverifying {SITE} against {sha[:8]} ({args.ref})\n")
    rep = Report()

    # ---- fetch ------------------------------------------------------------
    pages, parked = {}, {}
    for path in PAGES:
        try:
            pages[path] = fetch(SITE + path)
        except Missing as e:
            if (loc := unlaunched(path)):
                parked[path] = loc
            else:
                rep.fail(f"fetch {path}", str(e))
        except Exception as e:
            rep.fail(f"fetch {path}", str(e))
    if not pages:
        rep.render()
        sys.exit(1)

    # ---- 1. what the live site pins --------------------------------------
    # Two separate questions, kept separate because a stale pin used to fail
    # every SHA-bearing check at once and report one cause as seven problems:
    #   (a) is the pin on the commit we expect?
    #   (b) if not, does the difference actually change what visitors get?
    live_shas, missing, extra = set(), [], []
    for path, html in pages.items():
        pins = head_pins(html)
        if not pins:
            missing.append(f"{path}: no jsDelivr pin at all")
            continue
        for pin_sha, pin_file in pins:
            live_shas.add(pin_sha)
            if pin_file not in PINNED:
                extra.append(f"{path}: unexpected pin {pin_file}@{pin_sha[:8]}")

    if extra:
        rep.fail("no leftover pins", "\n".join(extra) +
                 "\nfiled_index.js rides bullet_bundle.js now — clear the /about-us/ page paste.")

    live_sha = None
    if missing:
        rep.fail("every page carries the jsDelivr pins", "\n".join(missing))
    elif len(live_shas) > 1:
        rep.fail("the whole site is on one commit",
                 "pages disagree: " + ", ".join(sorted(x[:8] for x in live_shas)) +
                 "\na half-applied paste, or a page that left the publish walk.")
    else:
        live_sha = live_shas.pop()

    if live_sha == sha:
        rep.ok("jsDelivr pins are on the expected commit", f"{sha[:8]} on all {len(pages)} pages")
    elif live_sha:
        # Behind origin/main is not automatically wrong. A commit that touched
        # only docs or tooling leaves the deployed bytes identical, and there is
        # nothing to re-paste. Decide by content, not by SHA.
        carried = PINNED + ["head.html"]
        if any(git_show(live_sha, f) is None for f in carried):
            rep.fail("jsDelivr pins are on the expected commit",
                     f"pinned to {live_sha[:8]}, expected {sha[:8]}\n"
                     f"{live_sha[:8]} is not in this repo — force-pushed away, or never fetched.")
        else:
            drifted = [f for f in carried if git_show(live_sha, f) != git_show(sha, f)]
            if drifted:
                rep.fail("jsDelivr pins are on the expected commit",
                         f"pinned to {live_sha[:8]}, expected {sha[:8]}\n"
                         "changed since the pinned commit: " + ", ".join(drifted) +
                         "\nre-paste: scripts/bullet-head.sh, then publish.")
            else:
                rep.warn("jsDelivr pins are on the expected commit",
                         f"pinned to {live_sha[:8]}, expected {sha[:8]} — behind, but harmless.\n"
                         "every file a deploy carries is byte-identical at both commits,\n"
                         "so visitors already have what origin/main says they should.\n"
                         "re-paste only to make this line green.")

    # ---- 2. the bytes visitors actually load ------------------------------
    # Follow the pin the PAGE carries, not the commit we hoped for. Fetching
    # the expected SHA would compare the repo against itself and pass while the
    # site served something else entirely — which is the failure this check
    # exists to catch.
    audit_sha = live_sha or sha
    for f in PINNED:
        want = git_show(audit_sha, f)
        if want is None:
            rep.fail(f"{f} exists at {audit_sha[:8]}", "not in the commit the site pins")
            continue
        url = CDN.format(sha=audit_sha, path=f)
        try:
            got = fetch(url, binary=True)
        except Missing as e:
            rep.fail(f"{f} is served", f"{url}\n{e} — is the commit pushed to GitHub?")
            continue
        except Exception as e:
            rep.fail(f"{f} is served", f"{url}\n{e}")
            continue
        note = "" if audit_sha == sha else f"  (at the pinned {audit_sha[:8]})"
        if got == want:
            rep.ok(f"{f} served bytes match the repo",
                   f"sha256:{sha256(want)}  {len(want):,} bytes{note}")
        else:
            rep.fail(f"{f} served bytes match the repo",
                     f"repo sha256:{sha256(want)} ({len(want):,} B)\n"
                     f"cdn  sha256:{sha256(got)} ({len(got):,} B){note}")

    # ---- 3. served CSS carries no @import --------------------------------
    css = git_show(audit_sha, "charm_style_sheet.css")
    if css and re.search(rb"^\s*@import", css, re.M):
        rep.fail("no @import in the stylesheet",
                 "an @import cannot start until the stylesheet has downloaded (audit M-01)")
    elif css:
        rep.ok("no @import in the stylesheet")

    # ---- 4. the head paste matches what the generator produces -----------
    gen = subprocess.run([str(REPO / "scripts" / "bullet-head.sh"), audit_sha],
                         capture_output=True, text=True, cwd=REPO)
    if gen.returncode != 0:
        rep.fail("head paste matches scripts/bullet-head.sh",
                 re.sub(r"\033\[[0-9;]*m", "", gen.stderr).strip())
    else:
        want_tags = tag_set(gen.stdout)
        for path, html in pages.items():
            head = html.split("</head>")[0]
            missing = want_tags - tag_set(head)
            if missing:
                rep.fail(f"head paste is complete on {path}",
                         "\n".join("missing: " + " ".join(a for a in t[1] if a.split("=")[0]
                                                          in ("href", "src", "rel"))
                                   for t in sorted(missing)))
            else:
                rep.ok(f"head paste is complete on {path}")

        # The Organization JSON-LD is literal markup in the paste; compare parsed.
        want_ld = None
        for blk in ld_json_blocks(gen.stdout):
            want_ld = json.loads(blk)
        for path, html in pages.items():
            found = False
            for blk in ld_json_blocks(html.split("</head>")[0]):
                try:
                    if json.loads(blk) == want_ld:
                        found = True
                except json.JSONDecodeError:
                    pass
            (rep.ok if found else rep.fail)(f"Organization JSON-LD server-rendered on {path}")

    # ---- 5. every JSON-LD block on every page parses ---------------------
    broken = []
    for path, html in pages.items():
        for blk in ld_json_blocks(html):
            try:
                json.loads(blk)
            except json.JSONDecodeError as e:
                broken.append(f"{path}: {e}")
    (rep.fail if broken else rep.ok)("all JSON-LD parses", "\n".join(broken))

    # ---- 6. cutover: the pastes the bundle replaced are empty ------------
    dirty = []
    for path, html in pages.items():
        fe = footer_embed(html)
        if fe and "<script" in fe:
            n = len(re.findall(r"<script", fe))
            dirty.append(f"{path}: Bullet's global footer still holds {n} script block(s)")
    if dirty:
        rep.fail("Bullet global footer is empty",
                 "\n".join(dirty) +
                 "\nthese ride bullet_bundle.js now; running both means duplicate GA4 and JSON-LD."
                 "\nclear Settings -> Custom Code -> Footer.")
    else:
        rep.ok("Bullet global footer is empty")

    stale = [f"{path}: {page_body_paste(html)[:70]}"
             for path, html in pages.items() if page_body_paste(html)]
    if stale:
        rep.fail("page-level pastes are empty", "\n".join(stale) +
                 "\nthe body-class shim in bullet_bundle.js covers these.")
    else:
        rep.ok("page-level pastes are empty")

    # The agent-embed chat widget was removed from the head paste. Bullet
    # keeps whatever was last pasted, so a page still loading it means the
    # new head block has not been pasted and published yet.
    chat = [path for path, html in pages.items() if "agent-embed.work.flowers" in html]
    if chat:
        rep.fail("chat widget is gone", "\n".join(f"{p}: still loads agent-embed.work.flowers"
                                                  for p in chat) +
                 "\nre-paste the head block from scripts/bullet-head.sh and publish.")
    else:
        rep.ok("chat widget is gone")

    # ---- 7. the body ids the class shim keys off still exist -------------
    wrong = [f"{path}: expected id={want!r}, got {re.search(r'<body[^>]*>', html).group(0)!r}"
             for path, html in pages.items()
             if (want := PAGES[path]) and f"id='{want}'" not in html and f'id="{want}"' not in html]
    if wrong:
        rep.fail("body ids match the class shim", "\n".join(wrong) +
                 "\nBODY_CLASS in bullet_bundle.js keys off these; a renamed slug silently"
                 "\ndrops that page's styling.")
    else:
        rep.ok("body ids match the class shim", f"{len(pages)} pages")
    for path, loc in parked.items():
        rep.warn(f"body id for {path} unchecked",
                 f"{path.rstrip('/')} redirects to {loc}, so there is no page to read yet.\n"
                 f"expected while it is parked behind a Bullet redirect before launch;\n"
                 f"once the redirect is removed this must find id={PAGES[path]!r}.")

    # ---- 8. the jtbd widget still matches the repo copy ------------------
    widget = (REPO / "jtbd_widget.html").read_text(encoding="utf-8")
    prompts = re.findall(r'^\s*"(.+?)",?\s*$', widget.split("];")[0], re.M)
    home = pages.get("/", "")
    absent = [p for p in prompts if p.replace("'", "&#39;") not in home and p not in home]
    if not prompts:
        rep.warn("jtbd widget matches the repo", "could not read prompts out of jtbd_widget.html")
    elif absent:
        rep.fail("jtbd widget matches the repo",
                 f"{len(absent)}/{len(prompts)} prompts missing from the live homepage\n"
                 f"first: {absent[0][:70]}\n"
                 "this block is pasted into Notion, not deployed from here — re-paste it.")
    else:
        rep.ok("jtbd widget matches the repo", f"all {len(prompts)} prompts present")

    # ---- 9. Bullet theme settings have not drifted -----------------------
    live_theme = None
    m = re.search(r'<style id="bullet-theme">(.*?)</style>', pages.get("/", ""), re.S)
    if m:
        live_theme = m.group(1).strip()
    if live_theme is None:
        rep.warn("Bullet theme settings unchanged", "no #bullet-theme block on /")
    elif not THEME_BASELINE.exists():
        THEME_BASELINE.write_text(live_theme + "\n", encoding="utf-8")
        rep.warn("Bullet theme settings unchanged",
                 f"no baseline yet — wrote {THEME_BASELINE.name}, commit it")
    elif THEME_BASELINE.read_text(encoding="utf-8").strip() == live_theme:
        rep.ok("Bullet theme settings unchanged")
    else:
        rep.fail("Bullet theme settings unchanged",
                 "the theme is a Bullet setting, not code — someone changed it in the dashboard.\n"
                 f"if the change was intended: curl -s {SITE}/ | "
                 "perl -0777 -ne 'print $1 if /<style id=\"bullet-theme\">(.*?)<\\/style>/s' "
                 f"> {THEME_BASELINE.name}")

    # ---- 10. every price on /pricing/ has AUD and USD amounts ------------
    # The currency switcher hides itself when it meets an S$ price it has no
    # row for, so an edit in Notion would quietly drop AUD and USD.
    bundle = (git_show(audit_sha, "bullet_bundle.js") or b"").decode("utf-8", "replace")
    table = re.search(r"var PRICES = \{(.*?)\n  \};", bundle, re.S)
    if "/pricing/" in pages and table:
        priced = set(re.findall(r"^\s*'([\d,]+)':", table.group(1), re.M))
        body = pages["/pricing/"].split("</head>")[-1]
        body = re.sub(r"<(script|style)\b.*?</\1>", "", body, flags=re.S)
        shown = set(re.findall(r"(?<![A-Za-z])S\$(\d[\d,]*\d|\d)", body))
        if shown - priced:
            rep.fail("every /pricing/ price has AUD and USD amounts",
                     "no row in PRICES (bullet_bundle.js) for: " +
                     ", ".join("S$" + x for x in sorted(shown - priced)) +
                     "\nthe currency switcher is hidden until each one has a row.")
        elif not shown:
            rep.fail("every /pricing/ price has AUD and USD amounts",
                     "found no S$ prices on the page — has the price format changed?")
        else:
            rep.ok("every /pricing/ price has AUD and USD amounts", f"{len(shown)} amounts")

    rep.render()
    n_fail = sum(1 for s, _, _ in rep.rows if s == "fail")
    n_warn = sum(1 for s, _, _ in rep.rows if s == "warn")
    print()
    if rep.failed:
        print(f"{RED}{n_fail} check(s) failed{RESET} — the live site does not match {sha[:8]}.\n")
        sys.exit(1)
    # A warning is a thing worth knowing that is not worth blocking on, so it
    # does not change the exit code — scripts and habits can trust green.
    tail = f" ({n_warn} warning{'s' if n_warn != 1 else ''})" if n_warn else ""
    served = live_sha[:8] if live_sha else sha[:8]
    print(f"{GREEN}all checks passed{RESET}{tail} — live site is serving {served}.\n")


if __name__ == "__main__":
    main()
