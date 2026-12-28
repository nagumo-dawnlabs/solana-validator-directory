#!/usr/bin/env python3
"""Build the Solana Validator Directory: one JSON file and two logo sprites for the static page.

    python3 build.py             # fetch, join, write site/
    python3 build.py --refresh   # ignore the 6-hour HTTP cache
    python3 build.py --strict    # fail instead of publishing partial data (used in CI)
    python3 build.py --names     # TSV of name / stake / description, for classification work

The validator set comes from StakeMap's live snapshot (the active set of the current epoch).
Everything else is joined to it by vote account:

    StakeMap   stake, stake sources (pools, delegation programs, exchanges, locked stake), fees, client, vote-account age
    Trillium   data center, slot time, APY, DoubleZero / BAM, skip rate (one epoch behind)
    Stakewiz   vote success, uptime, first epoch with stake
    JPool      trailing APY
    Marinade   7d / 30d stake change, delegator count, commission rugs, downtime incidents, VAT eligibility
    Solana Foundation API   SFDP status and stats, required client versions
    Ghost      sandwich rate (official CSV export from sandwiched.me)
    On-chain   governance votes (svmgov program), needs an RPC endpoint

Operator type and the one-line summaries live in labels.json and are maintained by hand.
Standard library only, plus Pillow (logo sprites) and optionally cairosvg (SVG logos on Linux).
"""
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CACHE = ROOT / ".cache"
OUT_DIR = ROOT / "site"          # what GitHub Pages serves: index.html, data.json, icons.webp, pools.webp
PAGE = ROOT / "page.html"        # page body; build wraps it in an HTML skeleton
LABELS = ROOT / "labels.json"
HISTORY = ROOT / "history" / "summary.csv"
SFDP_STATE = ROOT / "history" / "sfdp_state.json"     # last seen SFDP state per mainnet identity
SFDP_EVENTS = ROOT / "history" / "sfdp_events.json"   # every SFDP state change seen since tracking began
STRICT = False                   # --strict: a failing core source aborts the build instead of degrading it
UA = {"User-Agent": "Mozilla/5.0 (compatible; validator-directory/1.0)", "Accept": "*/*"}
TTL = 6 * 3600

SRC = {
    "stakemap": "https://data.stakemap.info/v1/mainnet-beta/live.json",
    "trillium": "https://api.trillium.so/validator_rewards/",
    "stakewiz": "https://api.stakewiz.com/validators",
    "jpool": "https://api.jpool.one/validators",
    "marinade": "https://validators-api.marinade.finance/validators?limit=2000&epochs=1",
    "sfdp": "https://api.solana.org/api/validators/list?offset={o}&limit=100&order_by=name&order=asc",
    "ghost_index": "https://sandwiched.me/downloads",
    "required_versions": "https://api.solana.org/api/community/v1/sfdp_required_versions?cluster=mainnet-beta",
}

# Stake sources that are not external delegation channels (kept out of the logo column)
OWN_GROUPS = {"SELF_STAKE", "ID_STAKE", "BOND_STAKE"}
HIDE_GROUPS = {"OTHER", "MINOR_POOL"}
FOUNDATION_GROUPS = {"SFDP_STAKE", "SF_INCENTIVE"}


def fetch(url: str, refresh: bool = False, binary: bool = False, timeout: int = 180, immutable: bool = False):
    CACHE.mkdir(parents=True, exist_ok=True)
    p = CACHE / hashlib.sha1(url.encode()).hexdigest()
    if p.exists() and (immutable or (not refresh and time.time() - p.stat().st_mtime < TTL)):
        b = p.read_bytes()
    else:
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
                b = r.read()
            p.write_bytes(b)
        except Exception as e:  # fall back to a stale cached copy when there is one
            if p.exists():
                print(f"warn: {url} failed ({e}); using cached copy", file=sys.stderr)
                b = p.read_bytes()
            else:
                raise
    return b if binary else b.decode("utf-8", "replace")


def num(x, nd=None):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return round(v, nd) if nd is not None else v


def sol(lamports):
    v = num(lamports)
    return None if v is None else round(v / 1e9, 1)


# --- Contact details, extracted from the free-text validator-info description ------------
RE_MAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
RE_X = re.compile(r"(?:twitter\.com/|x\.com/)@?([A-Za-z0-9_]{2,15})|(?:twitter|\bx|tw)\s*[:\-]?\s*@([A-Za-z0-9_]{2,15})", re.I)
RE_TG = re.compile(r"(?:t\.me/|telegram\s*[:\-]?\s*@?)([A-Za-z0-9_]{4,32})", re.I)
RE_DC = re.compile(r"(discord\.(?:gg|com/invite)/[A-Za-z0-9-]+)|discord\s*[:\-]\s*@?(?!https?\b)([A-Za-z0-9_.#]{3,32})", re.I)
RE_GH = re.compile(r"github\.com/([A-Za-z0-9-]{1,39})", re.I)
RE_AT = re.compile(r"(?<![A-Za-z0-9._%+-])@([A-Za-z0-9_]{3,15})\b")


def contacts(details: str, website: str, keybase: str) -> dict:
    t = details or ""
    c = {}
    mails = sorted(set(RE_MAIL.findall(t)))
    if mails:
        c["email"] = mails[:2]
    xs = [a or b for a, b in RE_X.findall(t + " " + (website or ""))]
    if not xs:
        stripped = RE_MAIL.sub(" ", t)
        xs = RE_AT.findall(stripped)
    xs = [x for x in xs if x.lower() not in ("gmail", "proton", "protonmail", "home", "share", "intent")]
    if xs:
        c["x"] = xs[0]
    tg = [m for m in RE_TG.findall(t) if m.lower() not in ("me", "group", "channel")]
    if tg:
        c["tg"] = tg[0]
    dc = RE_DC.findall(t)
    if dc:
        c["discord"] = dc[0][0] or dc[0][1]
    gh = RE_GH.findall(t + " " + (website or ""))
    if gh:
        c["github"] = gh[0]
    if keybase:
        c["keybase"] = keybase
    return c


def clean_name(n: str) -> str:
    """APIs return a shortened pubkey as the name of a node with no validator-info. That is not a name."""
    n = n.strip()
    if re.fullmatch(r"\w{4,6}\.\.\.\w{4,6}", n) or re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}", n):
        return ""
    return n


RE_COM = re.compile(r"\bDAO\b|superteam|community[- ](?:based |run |owned )?validator", re.I)
RE_DEV = re.compile(r"open[- ]?sourced?\b|core (?:contributor|developer|engineer|dev)\b", re.I)


# --- Classification ----------------------------------------------------------------------
def load_labels() -> dict:
    if not LABELS.exists():
        return {"entries": [], "operators": {}}
    return json.loads(LABELS.read_text())


def classify(rec: dict, labels: dict) -> None:
    """labels.entries: [{re: regex on name, web: regex on website, key: [pubkeys], cat, sub, org, summary, dev, com, jp}]. First match wins."""
    name = (rec.get("name") or "").strip()
    for e in labels.get("entries", []):
        hit = bool(e.get("key") and (rec["vote"] in e["key"] or rec["identity"] in e["key"])) or \
              bool(e.get("re") and name and re.search(e["re"], name, re.I)) or \
              bool(e.get("web") and rec.get("website") and re.search(e["web"], rec["website"], re.I))
        if hit:
            # dev / com put the validator in the Developer / OSS or Community type
            rec["cat"] = "developer" if e.get("dev") else "community" if e.get("com") else e["cat"]
            for k in ("org", "summary", "sub", "jp"):
                if e.get(k):
                    rec[k] = e[k]
            rec["cat_src"] = "curated"
            return
    if not name:
        rec["cat"], rec["cat_src"] = "private", "rule"
        return
    rec["cat"], rec["cat_src"] = "independent", "default"


# --- Logos (validators and stake sources) ------------------------------------------------
# All logos are packed into one WebP sprite each, served next to the page, so the page makes no third-party image requests.
# Source images differ wildly in padding, aspect ratio and background, so normalize() evens out their visual size first.
ICON_TILE, ICON_COLS = 64, 32   # validator logos (shown as rounded squares)
POOL_TILE, POOL_COLS = 48, 16   # stake source logos (shown as circles)


def load_image(url: str, refresh: bool):
    """URL -> RGBA PIL image, or None. SVG is rasterized with cairosvg when installed, else macOS sips."""
    from PIL import Image
    try:
        b = fetch(url, refresh, binary=True, timeout=12)
    except Exception:
        return None
    try:
        if b.lstrip()[:5].lower() in (b"<?xml", b"<svg ") or url.lower().split("?")[0].endswith(".svg"):
            try:
                import cairosvg
                b = cairosvg.svg2png(bytestring=b, output_width=256)
            except ImportError:
                import subprocess, tempfile
                with tempfile.TemporaryDirectory() as td:
                    src, dst = Path(td) / "a.svg", Path(td) / "a.png"
                    src.write_bytes(b)
                    subprocess.run(["sips", "-s", "format", "png", "-Z", "256", str(src), "--out", str(dst)],
                                   check=True, capture_output=True, timeout=30)
                    b = dst.read_bytes()
        im = Image.open(io.BytesIO(b))
        im.load()
        return im.convert("RGBA")
    except Exception:
        return None


def normalize(im, tile: int, free_scale: float):
    """Fit a logo into a tile x tile square at a consistent visual size.

    1. Trim transparent margins.
    2. Logos with a background (opaque corners): when a flat-colour margin is wide, crop to the content plus
       a small margin, then pad to a square with the background colour so it fills the tile.
    3. Cut-out logos (transparent corners): keep the aspect ratio, fit into tile * free_scale and centre,
       so nothing is clipped when the tile is shown as a circle or rounded square.
    """
    from PIL import Image, ImageChops
    box = im.getchannel("A").point(lambda a: 255 if a > 16 else 0).getbbox()
    if not box:
        return None
    im = im.crop(box)
    w, h = im.size
    corners = [im.getpixel(xy) for xy in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1))]
    if all(c[3] > 240 for c in corners):  # has a background
        bg = corners[0][:3]
        uniform = all(max(abs(c[i] - bg[i]) for i in range(3)) < 14 for c in corners)
        rgb = Image.new("RGB", im.size, bg)
        rgb.paste(im, mask=im.getchannel("A"))
        if uniform:
            diff = ImageChops.difference(rgb, Image.new("RGB", im.size, bg)).convert("L").point(lambda v: 255 if v > 22 else 0)
            cb = diff.getbbox()
            if cb:
                cw, ch = cb[2] - cb[0], cb[3] - cb[1]
                side = int(max(cw, ch) * 1.28)
                if side < min(w, h) * 0.9 or abs(w - h) > 2:  # wide margin or not square: re-crop around the content
                    cx, cy = (cb[0] + cb[2]) / 2, (cb[1] + cb[3]) / 2
                    sq = Image.new("RGB", (side, side), bg)
                    sq.paste(rgb, (int(side / 2 - cx), int(side / 2 - cy)))
                    rgb = sq
        if rgb.width != rgb.height:  # non-flat background: centre-crop to a square
            m = min(rgb.size)
            l, t = (rgb.width - m) // 2, (rgb.height - m) // 2
            rgb = rgb.crop((l, t, l + m, t + m))
        return rgb.resize((tile, tile), Image.LANCZOS).convert("RGBA")
    inner = max(1, int(tile * free_scale))
    k = inner / max(w, h)
    im = im.resize((max(1, round(w * k)), max(1, round(h * k))), Image.LANCZOS)
    out = Image.new("RGBA", (tile, tile), (0, 0, 0, 0))
    out.paste(im, ((tile - im.width) // 2, (tile - im.height) // 2), im)
    return out


def build_sprite(items: list, tile: int, cols: int, free_scale: float, refresh: bool):
    """items: [(target dict, [candidate URLs])]. Sets target["ic"] = tile index for each logo loaded; returns (WebP bytes, rows)."""
    try:
        from PIL import Image
    except ImportError:
        print("warn: Pillow not installed; skipping logos", file=sys.stderr)
        return None
    from concurrent.futures import ThreadPoolExecutor

    def load(item):
        for url in item[1]:
            im = load_image(url, refresh)
            if im is not None:
                try:
                    out = normalize(im, tile, free_scale)
                except Exception:
                    out = None
                if out is not None:
                    return out
        return None

    with ThreadPoolExecutor(16) as ex:
        imgs = list(ex.map(load, items))
    got = [(it[0], im) for it, im in zip(items, imgs) if im is not None]
    if not got:
        return None
    rows = (len(got) + cols - 1) // cols
    sheet = Image.new("RGBA", (cols * tile, rows * tile), (0, 0, 0, 0))
    for i, (target, im) in enumerate(got):
        sheet.paste(im, ((i % cols) * tile, (i // cols) * tile))
        target["ic"] = i
    buf = io.BytesIO()
    sheet.save(buf, "WEBP", quality=84, method=6)
    return buf.getvalue(), rows


def ghost_latest(refresh: bool):
    """Find and read the newest sandwich_analytics CSV listed on the sandwiched.me downloads page."""
    try:
        html = fetch(SRC["ghost_index"], refresh, timeout=60)
        urls = re.findall(r"https://datasets\.tryghost\.xyz/solana/mev_data/sandwich_analytics_(\d+)_(\d+)\.csv", html)
        a, b = max(urls, key=lambda t: int(t[1]))
        url = f"https://datasets.tryghost.xyz/solana/mev_data/sandwich_analytics_{a}_{b}.csv"
        rows = list(csv.DictReader(io.StringIO(fetch(url, refresh))))
        ep = max(int(r["epoch"]) for r in rows)
        return {r["vote_account"]: r for r in rows if int(r["epoch"]) == ep}, ep, url
    except Exception as e:
        print(f"warn: sandwich CSV unavailable: {e}", file=sys.stderr)
        return {}, None, None


CLIENT_LABEL = {
    "AgaveBam": "Jito BAM", "JitoLabs": "Jito-Agave", "HarmonicAgave": "Harmonic (Agave)",
    "HarmonicFiredancer": "Harmonic (Firedancer)", "Firedancer": "Firedancer", "FireBAM": "Firedancer BAM",
    "Agave": "Agave", "Rakurai": "Rakurai", "Raiku": "Raiku",
}


# --- Required versions (the minimums the Foundation publishes for SFDP participants) ------
def vtuple(v: str):
    m = re.match(r"(\d+)\.(\d+)\.(\d+)", v or "")
    return tuple(int(x) for x in m.groups()) if m else None


def version_family(version: str) -> str | None:
    """Client family from the version scheme: 0.8xx.x = Frankendancer, YY.MM.x = Firedancer, otherwise Agave-based."""
    t = vtuple(version)
    if not t:
        return None
    if t[0] == 0:  # 0.8xx.2xxxx is Frankendancer; development builds such as 0.1.1 are left unjudged
        return "frankendancer" if t[1] >= 100 else None
    return "firedancer" if t[0] >= 20 else "agave"


def version_ok(version: str, req: dict | None):
    """req = one epoch of SFDP required versions. Returns True / False / None (cannot tell)."""
    fam, t = version_family(version), vtuple(version)
    if not req or not fam:
        return None
    key = {"agave": "agave_min_version", "firedancer": "firedancer_full_min_version", "frankendancer": "firedancer_min_version"}[fam]
    mn = vtuple(req.get(key) or "")
    if not mn:  # e.g. "client not allowed"
        return False if req.get(key) else None
    return t >= mn


def required_versions(refresh: bool) -> dict:
    try:
        rows = json.loads(fetch(SRC["required_versions"], refresh, timeout=40))["data"]
        return {r["epoch"]: r for r in rows}
    except Exception as e:
        print(f"warn: required versions: {e}", file=sys.stderr)
        return {}


# --- Governance votes (svmgov program; the validator's own Vote accounts only) -------------
SVMGOV_PROGRAM = "govYkyQ3ePtGULAtY6V75qjWE8UH4vCUVQ1W4HdCAZU"
SGP_TITLE_ALIASES = {"Double Disinflation": "SGP-0002"}  # proposals whose on-chain title omits the SGP number
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58(b: bytes) -> str:
    n, out = int.from_bytes(b, "big"), ""
    while n:
        n, r = divmod(n, 58)
        out = B58[r] + out
    return "1" * (len(b) - len(b.lstrip(b"\0"))) + out


def rpc_url() -> str | None:
    """RPC endpoint from the environment, or from a local .env file (never committed)."""
    import os
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            m = re.match(r"\s*(?:export\s+)?([A-Z_][A-Z0-9_]*)=(.*)", line)
            if m and m.group(1) not in os.environ:
                os.environ[m.group(1)] = m.group(2).strip().strip("'\"")
    if os.environ.get("SOLANA_RPC_URL") or os.environ.get("RPC_URL"):
        return os.environ.get("SOLANA_RPC_URL") or os.environ.get("RPC_URL")
    if os.environ.get("HELIUS_API_KEY"):
        return f"https://mainnet.helius-rpc.com/?api-key={os.environ['HELIUS_API_KEY']}"
    return None


def governance():
    """(proposals, {identity: {proposal id: "for" | "against" | "abstain" | "split"}}). ([], {}) without an RPC endpoint.

    Proposal account (Anchor): disc 8 | author 32 | title str | description str | creation_epoch start_epoch end_epoch
    proposer_stake_weight_bp cluster_support_lamports for against abstain (u64 x8) | voting bool | finalized bool | ...
    Vote account (145 bytes): disc 8 | validator identity 32 | proposal 32 | for_bp against_bp abstain_bp
    for_lamports against_lamports abstain_lamports stake override_lamports (u64) | timestamp i64 | bump.
    Delegator overrides (VoteOverride accounts) are not counted; override_lamports is the stake delegators moved away.
    Third value: {identity: {proposal id: [for_bp, against_bp, abstain_bp, stake SOL, overridden SOL, unix time]}}.
    """
    import struct
    url = rpc_url()
    if not url:
        print("warn: no RPC endpoint configured; skipping governance votes", file=sys.stderr)
        return [], {}, {}

    def gpa(account_name: str):
        disc = hashlib.sha256(f"account:{account_name}".encode()).digest()[:8]
        req = {"jsonrpc": "2.0", "id": 1, "method": "getProgramAccounts", "params": [SVMGOV_PROGRAM, {"encoding": "base64", "filters": [
            {"memcmp": {"offset": 0, "bytes": base64.b64encode(disc).decode(), "encoding": "base64"}}]}]}
        with urllib.request.urlopen(urllib.request.Request(url, data=json.dumps(req).encode(),
                                                           headers={"Content-Type": "application/json"}), timeout=120) as r:
            body = json.loads(r.read())
        if "error" in body:
            raise RuntimeError(body["error"])
        return body["result"]

    def string(b: bytes, pos: int):
        n = struct.unpack_from("<I", b, pos)[0]
        return b[pos + 4:pos + 4 + n].decode("utf-8", "replace"), pos + 4 + n

    try:
        props = {}
        for a in gpa("Proposal"):
            try:
                b = base64.b64decode(a["account"]["data"][0])
                title, pos = string(b, 40)
                _, pos = string(b, pos)
                _creation, start, end, _bp, _support, yes, no, abstain = struct.unpack_from("<8Q", b, pos)
                voting, finalized = b[pos + 64] != 0, b[pos + 65] != 0
            except Exception:
                continue  # leftovers from older layouts
            m = re.search(r"SGP[-\s]?(\d{1,4})", title, re.I)
            label = f"SGP-{int(m.group(1)):04d}" if m else next((v for k, v in SGP_TITLE_ALIASES.items() if k.lower() in title.lower()), title[:24])
            props[a["pubkey"]] = {"id": label, "title": re.sub(r"^SGP[-\s]?\d+:\s*", "", title), "start_epoch": start, "end_epoch": end,
                                  "open": voting and not finalized, "for": round(yes / 1e9), "against": round(no / 1e9), "abstain": round(abstain / 1e9)}
        votes, detail = {}, {}
        for a in gpa("Vote"):
            b = base64.b64decode(a["account"]["data"][0])
            if len(b) < 144:
                continue
            pr = props.get(b58(b[40:72]))
            if not pr:
                continue
            f, ag, ab, _fl, _al, _bl, stake, ovr = struct.unpack_from("<8Q", b, 72)
            ts = struct.unpack_from("<q", b, 136)[0]
            ident = b58(b[8:40])
            votes.setdefault(ident, {})[pr["id"]] = "for" if f == 10000 else "against" if ag == 10000 else "abstain" if ab == 10000 else "split"
            detail.setdefault(ident, {})[pr["id"]] = [f, ag, ab, round(stake / 1e9), round(ovr / 1e9), ts]
        return sorted(props.values(), key=lambda x: x["id"]), votes, detail
    except Exception as e:
        if STRICT:
            raise
        print(f"warn: governance votes unavailable ({e})", file=sys.stderr)
        return [], {}, {}


# --- Operator grouping (self-declared public information only) ----------------------------
GENERIC_HOSTS = {"github.com", "gist.github.com", "x.com", "twitter.com", "keybase.io", "t.me", "linktr.ee", "solana.com", "solana.org",
                 "stakewiz.com", "google.com", "solscan.io", "medium.com", "discord.gg", "discord.com", "notion.site", "vercel.app",
                 "netlify.app", "pages.dev", "github.io", "tilda.ws", "fandom.com", "none.com"}


def host_of(url: str) -> str:
    m = re.match(r"https?://([^/?#]+)", (url or "").strip().lower())
    h = m.group(1) if m else ""
    h = re.sub(r"^www\.", "", h)
    return "" if any(h == g or h.endswith("." + g) for g in GENERIC_HOSTS) else h


def norm_name(n: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9. ]+", " ", n.lower())).strip()


def assign_operators(recs: list, labels: dict) -> None:
    """Set rec["op"] (display name) and rec["op_basis"] on validators that declare the same operator.

    The only evidence used is what operators publish themselves in validator-info:
      A. the name states the operator ("Ledger by Figment" -> Figment)
      B. the same leading name (ignoring trailing numbering) AND the same website domain ("Coinbase 02" / "Coinbase 04")
    A group needs at least two validators. Names matching labels.operators.exclude are never grouped.
    Nothing is inferred from keys, funding or hosting. Third-party attribution (Marinade) is kept apart in op_m.
    """
    excl = [re.compile(x, re.I) for x in labels.get("operators", {}).get("exclude", [])]
    named = [r for r in recs if r["name"] and not any(x.search(r["name"]) for x in excl)]
    groups: dict = {}
    def says_by(r):
        return re.search(r"\bby\s+(.{2,40})$", re.sub(r"[^\w\s.&]+", " ", r["name"]).strip(), re.I)

    def common_label(members):
        words = [[re.sub(r"\d+$", "", w) for w in re.sub(r"[^\w\s.&]+", " ", m["name"]).split()] for m in members]
        out = []
        for ws in zip(*words):
            if len({w.lower() for w in ws}) == 1 and ws[0]:
                out.append(ws[0])
            else:
                break
        return " ".join(out) or min((m["name"] for m in members), key=len)

    for r in named:  # B (names that say "by X" are handled by A, not here)
        if says_by(r):
            continue
        nn = norm_name(r["name"])
        first = re.sub(r"\d+$", "", nn.split(" ")[0]) if nn else ""
        host = host_of(r["website"])
        if first and host and len(first) >= 3:
            groups.setdefault((first, host), []).append(r)
    by_first: dict = {}
    for (first, host), members in groups.items():
        if len(members) >= 2:
            label = common_label(members)
            for m in members:
                m["op"], m["op_basis"] = label, "Same name and website in validator-info"
            by_first.setdefault(first, label)
    for r in named:  # A
        m = says_by(r)
        if not m or r.get("op"):
            continue
        target = norm_name(m.group(1))
        peers = [x for x in named if x is not r and (norm_name(x["name"]) == target or norm_name(x["name"]).startswith(target + " ")
                                                     or norm_name(x.get("op", "")) == target)]
        others = [x for x in named if x is not r and re.search(r"\bby\s+" + re.escape(m.group(1).strip()) + r"$", re.sub(r"[^\w\s.&]+", " ", x["name"]).strip(), re.I)]
        if not peers and not others:
            continue
        label = next((x["op"] for x in peers if x.get("op")), None) or (min((x["name"] for x in peers), key=len) if peers else m.group(1).strip())
        label = re.sub(r"\s*\d+$", "", label).strip()
        for x in [r] + peers + others:
            if not x.get("op"):
                x["op"] = label
                x["op_basis"] = "Name states the operator" if x is r or x in others else "Named as operator by another validator"
    count: dict = {}
    for r in recs:
        if r.get("op"):
            count[r["op"]] = count.get(r["op"], 0) + 1
    for r in recs:
        if r.get("op") and count[r["op"]] < 2:
            r.pop("op"); r.pop("op_basis", None)


# --- History: archived StakeMap snapshots (one per epoch, immutable) -----------------------
STAKEMAP_MANIFEST = "https://data.stakemap.info/v1/mainnet-beta/manifest.json"
CHANGE_EPOCHS = 6                 # how many past epochs the change feed covers
GROWTH_OFFSETS = {"d30": 28, "d90": 84}   # epochs back, roughly 30 and 90 days at ~26 h per epoch
FND = ("SFDP_STAKE", "SF_INCENTIVE")


def compact_snapshot(snap: dict) -> dict:
    """{vote: {name, active, groups, commission, mev_bps, version, client, delinquent}} from one StakeMap snapshot."""
    out = {}
    inc_pools = frozenset(p["short_name"] for p in snap["pool_definitions"] if p["group"] == "SF_INCENTIVE")
    for v in snap["validators"]:
        meta = v.get("meta") or {}
        jito = meta.get("jito") or {}
        inc = {a["name"]: a["active_lamports"] / 1e9 for a in v["aggregations"]["by_pool"] if a["name"] in inc_pools}
        g = {a["name"]: a["active_lamports"] / 1e9 for a in v["aggregations"]["by_group"] if a["active_lamports"] >= 1e9}
        out[v["info"]["vote_pubkey"]] = {
            "name": clean_name(v["info"].get("name") or ""), "active": v["totals"]["total_active_lamports"] / 1e9, "groups": g,
            "commission": meta.get("commission"), "mev_bps": jito.get("mev_commission_bps"), "version": meta.get("version"),
            "client": meta.get("client"), "delinquent": meta.get("delinquent"), "has_meta": bool(meta),
            "inc": inc, "inc_pools": inc_pools}
    return out


def incentive_change(p: dict, c: dict):
    """(before, after) of a validator's Foundation Incentive Stake in SOL, or None when no stake moved.

    StakeMap sometimes moves a Foundation wallet from SFDP to Incentive Stake (epoch 1126: 3.6M SOL). That relabels stake that
    was already there, so only wallets that both snapshots count as Incentive Stake are compared. A shift between SFDP and
    Incentive Stake that leaves their sum in place is not a new delegation either."""
    both = p["inc_pools"] & c["inc_pools"]
    a, b = (sum(x for k, x in r["inc"].items() if k in both) for r in (p, c))
    fnd = sum(c["groups"].get(g, 0) - p["groups"].get(g, 0) for g in FND)
    if abs(fnd) < 0.1 * abs(b - a):
        return None
    return a, b


def archived_snapshots(cur_epoch: int, refresh: bool) -> dict:
    """{epoch: compact snapshot} for the epochs the change feed and the growth columns need."""
    try:
        manifest = json.loads(fetch(STAKEMAP_MANIFEST, refresh, timeout=60))
    except Exception as e:
        if STRICT: raise
        print(f"warn: stakemap manifest: {e}", file=sys.stderr)
        return {}
    urls = {}
    for u in manifest.get("historic_data_urls", []):
        m = re.search(r"/mainnet-beta/(\d+)/", u)
        if m:
            urls[int(m.group(1))] = u
    want = set(range(cur_epoch - CHANGE_EPOCHS, cur_epoch)) | {cur_epoch - o for o in GROWTH_OFFSETS.values()}
    out = {}
    for ep in sorted(want):
        if ep not in urls:
            continue
        try:
            out[ep] = compact_snapshot(json.loads(fetch(urls[ep], refresh, timeout=180, immutable=True)))
        except Exception as e:
            print(f"warn: archived snapshot {ep}: {e}", file=sys.stderr)
    return out


def detect_changes(snaps: dict, live: dict, cur_epoch: int, group_names: dict) -> list:
    """Events between consecutive epochs: who joined or left, fee and client changes, delinquency, Foundation delegations."""
    series = [(ep, snaps[ep]) for ep in sorted(snaps) if ep >= cur_epoch - CHANGE_EPOCHS] + [(cur_epoch, live)]
    events = []

    def add(ep, typ, vote, rec, detail, amount=None):
        events.append({"e": ep, "t": typ, "v": vote, "n": rec["name"], "d": detail, "s": round(rec["active"]), **({"a": round(amount)} if amount is not None else {})})

    # StakeMap occasionally omits non-voting (delinquent) validators from a snapshot, so a validator can vanish for one
    # epoch and come back. Joins and departures therefore count only when they hold across the whole window,
    # and delinquent validators are left out of both (their delinquency is reported as its own event).
    seen = [set(snap) for _, snap in series]
    for idx, ((pe, prev), (ep, cur)) in enumerate(zip(series, series[1:])):
        if ep - pe != 1:
            continue
        seen_before = set().union(*seen[:idx + 1])
        seen_after = set().union(*seen[idx + 1:])
        for vote, c in cur.items():
            p = prev.get(vote)
            if p is None:
                if c["active"] >= 1000 and vote not in seen_before and not c["delinquent"]:
                    add(ep, "join", vote, c, f"Entered the active set with {c['active']:,.0f} SOL")
                continue
            if c["has_meta"] and p["has_meta"]:
                if c["commission"] is not None and p["commission"] is not None and c["commission"] != p["commission"]:
                    add(ep, "commission", vote, c, f"Inflation commission {p['commission']:g}% -> {c['commission']:g}%")
                if c["mev_bps"] is not None and p["mev_bps"] is not None and c["mev_bps"] != p["mev_bps"]:
                    add(ep, "mev", vote, c, f"MEV commission {p['mev_bps'] / 100:g}% -> {c['mev_bps'] / 100:g}%")
                if c["client"] and p["client"] and c["client"] != p["client"]:
                    add(ep, "client", vote, c, f"Client {CLIENT_LABEL.get(p['client'], p['client'])} -> {CLIENT_LABEL.get(c['client'], c['client'])}")
                elif vtuple(c["version"] or "") and vtuple(p["version"] or "") and version_family(c["version"]) == version_family(p["version"]) \
                        and vtuple(c["version"]) < vtuple(p["version"]):
                    add(ep, "downgrade", vote, c, f"Version {p['version']} -> {c['version']}")
                if c["delinquent"] and not p["delinquent"]:
                    add(ep, "delinquent", vote, c, "Became delinquent")
            if c["name"] and p["name"] and c["name"] != p["name"]:
                add(ep, "rename", vote, c, f"Renamed from \"{p['name']}\"")
            # SFDP delegations rise and fall with the program's criteria every epoch, so they are not events here;
            # SFDP status changes come from the Foundation API instead (sfdp_status_events). Incentive Stake is discretionary.
            moved = incentive_change(p, c)
            if moved:
                label, (a, b) = "Foundation Incentive Stake", moved
                if a < 1 <= b:
                    add(ep, "fnd_start", vote, c, f"{label} started: {b:,.0f} SOL", b)
                elif b < 1 <= a:
                    add(ep, "fnd_end", vote, c, f"{label} ended: {a:,.0f} SOL removed", -a)
                elif abs(b - a) >= 10_000:
                    add(ep, "fnd_change", vote, c, f"{label} {a:,.0f} -> {b:,.0f} SOL", b - a)
        for vote, p in prev.items():
            if vote not in cur and p["active"] >= 1000 and vote not in seen_after and not p["delinquent"]:
                add(ep, "leave", vote, p, f"Left the active set (had {p['active']:,.0f} SOL)", -p["active"])
    events.sort(key=lambda x: (-x["e"], -abs(x.get("a", 0)), x["t"]))
    return events


# --- Economics: what a validator earns per epoch (Trillium, averaged over recent epochs) ---
ECON_EPOCHS = 5


def revenue_per_epoch(perf_epoch: int, refresh: bool):
    """({vote: [commission on inflation, MEV to validator, block rewards kept, vote cost]} in SOL per epoch, epochs used)."""
    acc, used = {}, []
    for ep in range(perf_epoch - ECON_EPOCHS + 1, perf_epoch + 1):
        try:
            rows = json.loads(fetch(f"https://api.trillium.so/validator_rewards/{ep}", refresh, timeout=180, immutable=True))
        except Exception as e:
            print(f"warn: trillium rewards {ep}: {e}", file=sys.stderr)
            continue
        used.append(ep)
        for r in rows:
            a = acc.setdefault(r["vote_account_pubkey"], [0.0, 0.0, 0.0, 0.0, 0])
            a[0] += num(r.get("validator_inflation_reward")) or 0
            a[1] += num(r.get("mev_to_validator")) or 0
            a[2] += max(0.0, (num(r.get("rewards")) or 0) - (num(r.get("delegator_priority_fees")) or 0))
            a[3] += num(r.get("vote_cost")) or 0
            a[4] += 1
    return {k: [round(x / a[4], 4) for x in a[:4]] for k, a in acc.items() if a[4]}, used


def sol_price() -> float | None:
    for url, pick in (("https://api.coingecko.com/api/v3/simple/price?ids=solana&vs_currencies=usd", lambda d: d["solana"]["usd"]),
                      ("https://lite-api.jup.ag/price/v3?ids=So11111111111111111111111111111111111111112",
                       lambda d: d["So11111111111111111111111111111111111111112"]["usdPrice"])):
        try:
            return round(float(pick(json.loads(fetch(url, True, timeout=30)))), 2)
        except Exception as e:
            print(f"warn: SOL price ({url.split('/')[2]}): {e}", file=sys.stderr)
    return None


def sfdp_status_events(sf: dict, cur_epoch: int, names: dict) -> tuple[dict, list]:
    """Compare the Foundation API's SFDP states with the last build's. Returns (new state map, full event log).

    The API only gives current state, so history starts when tracking began. A partial fetch (fewer than 90% of the
    identities seen last time) is ignored so that it cannot produce false events.
    """
    prev = json.loads(SFDP_STATE.read_text()) if SFDP_STATE.exists() else {}
    log = json.loads(SFDP_EVENTS.read_text()) if SFDP_EVENTS.exists() else []
    cur = {k: (v.get("state") or "") for k, v in sf.items()}
    if not prev:
        return cur, log
    if len(cur) < 0.9 * len(prev):
        print(f"warn: SFDP list looks partial ({len(cur)} vs {len(prev)}); not recording status changes", file=sys.stderr)
        return prev, log
    today = time.strftime("%Y-%m-%d", time.gmtime())
    for ident, state in cur.items():
        before = prev.get(ident)
        if before == state:
            continue
        log.append({"date": today, "epoch": cur_epoch, "identity": ident, "from": before or "", "to": state,
                    "name": names.get(ident) or (sf[ident].get("mnName") or "").strip()})
    for ident in set(prev) - set(cur):
        log.append({"date": today, "epoch": cur_epoch, "identity": ident, "from": prev[ident], "to": "Removed from SFDP list",
                    "name": names.get(ident, "")})
    return cur, log


def build(refresh: bool) -> dict:
    sm = json.loads(fetch(SRC["stakemap"], refresh))
    try:
        tr = {v["vote_account_pubkey"]: v for v in json.loads(fetch(SRC["trillium"], refresh))}
    except Exception as e:
        if STRICT: raise
        print(f"warn: trillium: {e}", file=sys.stderr); tr = {}
    try:
        sw = {v["vote_identity"]: v for v in json.loads(fetch(SRC["stakewiz"], refresh))}
    except Exception as e:
        if STRICT: raise
        print(f"warn: stakewiz: {e}", file=sys.stderr); sw = {}
    try:
        jp = {v["vote_account"]: v for v in json.loads(fetch(SRC["jpool"], refresh))}
    except Exception as e:
        print(f"warn: jpool: {e}", file=sys.stderr); jp = {}
    try:
        mn_raw = json.loads(fetch(SRC["marinade"], refresh))
        mn = {v["vote_account"]: v for v in mn_raw["validators"]}
    except Exception as e:
        if STRICT: raise
        print(f"warn: marinade: {e}", file=sys.stderr); mn, mn_raw = {}, {}
    # The Foundation's SFDP list has about 11,000 entries (mostly Rejected and Retired), sorted by name.
    # Fetch every page, one at a time: parallel requests are rate limited.
    sf, sf_complete = {}, False
    for o in range(0, 100_000, 100):
        d = None
        for attempt in range(5):
            try:
                d = json.loads(fetch(SRC["sfdp"].format(o=o), refresh, timeout=60))["data"]
                break
            except urllib.error.HTTPError as e:
                if e.code != 429:
                    break
                time.sleep(5 * (attempt + 1))
            except Exception:
                break
        if d is None:
            if STRICT: raise RuntimeError(f"SFDP list failed at offset {o}")
            print(f"warn: SFDP list stopped at offset {o}", file=sys.stderr); break
        for x in d:
            if x.get("mainnetBetaPubkey"):
                sf[x["mainnetBetaPubkey"]] = x
        if len(d) < 100:
            sf_complete = True
            break
        time.sleep(0.3)
    gh, gh_epoch, gh_url = ghost_latest(refresh)
    labels = load_labels()
    reqs = required_versions(refresh)
    cur_epoch = sm["metadata"]["epoch"]
    req_now, req_next = reqs.get(cur_epoch), reqs.get(cur_epoch + 1)
    proposals, gov_votes, gov_detail = governance()
    snaps = archived_snapshots(cur_epoch, refresh)
    live = compact_snapshot(sm)
    perf_epoch = next((v.get("epoch") for v in tr.values()), None)
    revenue, econ_epochs = revenue_per_epoch(perf_epoch, refresh) if perf_epoch else ({}, [])
    try:
        epd = json.loads(fetch("https://api.trillium.so/epoch_data/", refresh, timeout=60))
        epochs_per_year = num(epd[0].get("epochs_per_year"), 1)
    except Exception as e:
        print(f"warn: epoch data: {e}", file=sys.stderr); epochs_per_year = None

    def exf_at(vote, key):
        old = snaps.get(cur_epoch - GROWTH_OFFSETS[key], {}).get(vote)
        return None if old is None else round(old["active"] - sum(old["groups"].get(g, 0) for g in FND), 1)

    # registry: group -> display name, category, logo
    groups = {}
    for p in sm["pool_definitions"]:
        g = groups.setdefault(p["group"], {"name": p["long_name"], "cat": p["category"], "url": p.get("url") or "",
                                           "img": p.get("image") or "", "keys": []})
        g["keys"].append(p["public_key"])
    GROUP_NAME = {  # groups spanning several wallets need a name of their own
        "SFDP_STAKE": "Solana Foundation Delegation Program (SFDP)", "SF_INCENTIVE": "Solana Foundation Incentive Stake (non-SFDP)",
        "MARINADE": "Marinade (mSOL + Native)", "BIG_CURRENT_LOCKED": "Large locked stake (currently locked)",
        "BIG_OLD_ONCE_LOCKED": "Large formerly locked stake", "SELF_STAKE": "Self stake", "ID_STAKE": "Stake from identity key",
        "BOND_STAKE": "Marinade bond", "JITO_POOL": "Jito (JitoSOL)", "MAR_SELECT": "Marinade Select",
    }
    for k, n in GROUP_NAME.items():
        if k in groups:
            groups[k]["name"] = n

    total = sum(v["totals"]["total_active_lamports"] for v in sm["validators"]) / 1e9
    recs = []
    used_groups = {}
    for v in sm["validators"]:
        info, meta = v["info"], v.get("meta") or {}
        vote, ident = info["vote_pubkey"], info["identity_pubkey"]
        t, s, j, m = tr.get(vote, {}), sw.get(vote, {}), jp.get(vote, {}), mn.get(vote, {})
        f, g = sf.get(ident, {}), gh.get(vote, {})
        jito = meta.get("jito") or {}
        active = v["totals"]["total_active_lamports"] / 1e9
        src = {}
        for a in v["aggregations"]["by_group"]:
            x = a["active_lamports"] / 1e9
            if x >= 1 and a["name"] not in HIDE_GROUPS:
                src[a["name"]] = round(x, 1)
                used_groups[a["name"]] = used_groups.get(a["name"], 0) + x
        other = next((a["active_lamports"] / 1e9 for a in v["aggregations"]["by_group"] if a["name"] == "OTHER"), 0)
        details = (info.get("details") or t.get("details") or s.get("description") or "").strip()
        website = (info.get("website") or t.get("website") or "").strip()
        keybase = (t.get("keybase_username") or s.get("keybase") or m.get("info_keybase") or "").strip()
        client_raw = meta.get("client") or ""
        rec = {
            "vote": vote, "identity": ident,
            "name": clean_name(info.get("name") or t.get("name") or ""),
            "details": details[:400], "website": website, "contact": contacts(details, website, keybase),
            "_icon": [u for u in (info.get("icon_url"), t.get("icon_url"), s.get("image")) if u and u.startswith("http")],  # originals first: the Stakewiz cache squashes wide logos into squares
            "stake": round(active, 1), "share": round(active / total * 100, 4),
            "activating": sol(v["totals"]["total_activating_lamports"]), "deactivating": sol(v["totals"]["total_deactivating_lamports"]),
            "accounts": v["totals"]["total_stake_accounts"],
            "d7": sol(m.get("stake_delta_7d")), "d30": sol(m.get("stake_delta_30d")), "delegators": m.get("unique_delegators"),
            "src": src, "other": round(other, 1),
            "exf_d30": exf_at(vote, "d30"), "exf_d90": exf_at(vote, "d90"),
            "rev": revenue.get(vote),
            "sfdp_stake": src.get("SFDP_STAKE", 0), "sf_grant": src.get("SF_INCENTIVE", 0),
            "self": round(sum(src.get(k, 0) for k in OWN_GROUPS), 1),
            "sfdp": f.get("state") or t.get("sfdp_state") or "",
            "sfdp_epoch": t.get("sfdp_onboarding_epoch"),
            "sfdp_bonus": num((f.get("mnCalculatedStats") or {}).get("bonus_epochs_percent"), 1),
            "sfdp_self": sol((f.get("mnCalculatedStats") or {}).get("avg_self_stake")),
            "testnet": f.get("testnetPubkey") or t.get("testnet_pubkey") or "",
            "ver_ok": version_ok(meta.get("version") or "", req_now), "ver_next_ok": version_ok(meta.get("version") or "", req_next),
            "vat": m.get("vat_eligible"), "vat_runway": num(m.get("vat_runway_epochs")),
            "vat_reason": m.get("vat_rejection_reason"), "vat_bal": sol(m.get("vote_account_lamports")),
            "vat_next": j.get("vat_eligible_next"), "bls": bool(m.get("bls_pubkey") or j.get("bls_pubkey") or t.get("bls_pubkey")),
            "gov": gov_votes.get(ident, {}), "govd": gov_detail.get(ident, {}),
            "op_m": (m.get("operator") if m.get("operator") and m.get("operator") != "Private operator" else ""),
            "commission": num(meta.get("commission")),
            "mev_bps": jito.get("mev_commission_bps") if jito.get("mev_commission_bps") is not None else num(t.get("mev_commission")),
            "block_bps": meta.get("block_revenue_commission_bps") if meta.get("block_revenue_commission_bps") is not None else jito.get("priority_fee_commission_bps"),
            "client": CLIENT_LABEL.get(client_raw, client_raw or "Unknown"), "version": meta.get("version") or "",
            "jito": bool(jito.get("running_jito")), "bam": bool(jito.get("running_bam")), "dz": bool(t.get("is_dz")),
            "harmonic": t.get("harmonic_strategy") or "",
            "city": t.get("city") or s.get("ip_city") or (j.get("data_center") or {}).get("city") or "",
            "country": t.get("country") or s.get("ip_country") or (j.get("data_center") or {}).get("country") or "",
            "metro": t.get("metro") or t.get("city") or s.get("ip_city") or "",
            "provider": t.get("provider") or s.get("ip_org") or (j.get("data_center") or {}).get("aso") or "",
            "asn": t.get("asn") or (j.get("data_center") or {}).get("asn"),
            "age": meta.get("validator_age"), "first_epoch": s.get("first_epoch_with_stake"),
            "delinquent": bool(meta.get("delinquent")),
            "skip": num(t.get("skip_rate"), 2), "skip_now": num(meta.get("skip_rate"), 2),
            "leader_slots": t.get("leader_slots"),
            "vote_success": num(s.get("vote_success"), 2), "uptime": num(s.get("uptime"), 2),
            "wiz": num(s.get("wiz_score"), 1), "jpool_score": num(j.get("jpool_score"), 1),
            "slot_ms": num(t.get("slot_duration_median"), 0), "slot_mean_ms": num(t.get("slot_duration_mean"), 0),
            "slot_lag": bool(t.get("slot_duration_is_lagging")),
            "votor_ms": num(t.get("votor_finalize_latency_ms"), 0),
            "sand30": num(g.get("sandwich_rate_30d"), 2), "sand60": num(g.get("sandwich_rate_60d"), 2),
            "apy": num(t.get("delegator_compound_total_apy"), 2),
            "apy_trail": num(j.get("trailing_apy") * 100, 2) if isinstance(j.get("trailing_apy"), (int, float)) else None,
            "rug": int(m.get("rugged_commission_occurrences") or 0),
            "incidents": len(m.get("incidents") or []),
            "jito_blacklist": bool(t.get("jito_is_blacklisted")),
        }
        classify(rec, labels)
        # named nodes with no manual label: use the type their own validator-info states (core / open source, DAO / Superteam)
        if rec["cat_src"] == "default":
            if RE_DEV.search(details):
                rec["cat"], rec["cat_src"] = "developer", "rule"
            elif RE_COM.search(rec["name"] + " " + details):
                rec["cat"], rec["cat_src"] = "community", "rule"
        # unnamed validators: when a dedicated single-operator pool supplies most of the stake, show that pool as a hint
        if rec["cat"] == "private" and active > 0:
            k, x = max(((k, x) for k, x in src.items() if k not in OWN_GROUPS), key=lambda kv: kv[1], default=(None, 0))
            gd = groups.get(k) if k else None
            if gd and x / active >= 0.5 and gd["cat"] in ("PRIVATE_STAKEPOOLS", "CEX_POOL", "DEX_POOL"):
                rec["hint"] = gd["name"]
        recs.append(rec)

    assign_operators(recs, labels)
    recs.sort(key=lambda r: -r["stake"])
    cum = 0.0
    for i, r in enumerate(recs, 1):
        r["rank"] = i
        r["superminority"] = cum < total / 3
        cum += r["stake"]

    sprite = build_sprite([(r, r.pop("_icon", [])) for r in recs], ICON_TILE, ICON_COLS, 0.86, refresh)
    gout = {k: {"name": groups[k]["name"], "cat": groups[k]["cat"], "url": groups[k]["url"],
                "total": round(used_groups[k]), "n": sum(1 for r in recs if r["src"].get(k, 0) >= 1)}
            for k in used_groups if k in groups}
    pool_sprite = build_sprite([(gout[k], [groups[k]["img"]] if groups[k]["img"] else []) for k in gout], POOL_TILE, POOL_COLS, 0.74, refresh)
    changes = detect_changes(snaps, live, cur_epoch, {k: g["name"] for k, g in groups.items()})
    sfdp_state, sfdp_log = sfdp_status_events(sf, cur_epoch, {r["identity"]: r["name"] for r in recs}) if sf_complete else ({}, [])
    vote_of = {r["identity"]: r["vote"] for r in recs}
    stake_of = {r["identity"]: r["stake"] for r in recs}
    first_epoch = min(e for e in [*snaps, cur_epoch] if e >= cur_epoch - CHANGE_EPOCHS)
    for ev in sfdp_log:
        if ev["epoch"] >= first_epoch:
            changes.append({"e": ev["epoch"], "t": "sfdp_status", "v": vote_of.get(ev["identity"], ""), "n": ev["name"],
                            "d": f"SFDP status {ev['from'] or 'not listed'} -> {ev['to']}", "s": round(stake_of.get(ev["identity"], 0))})
    changes.sort(key=lambda x: (-x["e"], x["t"] != "sfdp_status", -abs(x.get("a", 0)), x["t"]))
    return {
        "meta": {
            "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "epoch": sm["metadata"]["epoch"], "epoch_pct": round(sm["metadata"]["epoch_completed_percent"], 1),
            "stakemap_ts": sm["metadata"]["timestamp_utc"],
            "perf_epoch": next((v.get("epoch") for v in tr.values()), None),
            "sandwich_epoch": gh_epoch, "sandwich_url": gh_url,
            "total_stake": round(total), "count": len(recs),
            "required": {k: (req_now or {}).get(k) for k in ("agave_min_version", "firedancer_full_min_version", "firedancer_min_version")} if req_now else None,
            "required_next": {k: (req_next or {}).get(k) for k in ("agave_min_version", "firedancer_full_min_version", "firedancer_min_version")} if req_next else None,
            "proposals": proposals,
            "vat_epoch": next((a.get("epoch") for a in mn_raw.get("validators_aggregated", [])), None),
            "vat_min_sol": (lambda d: sol(d[max(d, key=int)]) if d else None)(mn_raw.get("vat_minimum_balances") or {}),
            "epochs_per_year": epochs_per_year, "sol_usd": sol_price(), "econ_epochs": econ_epochs,
            "change_epochs": sorted({e for e in snaps if e >= cur_epoch - CHANGE_EPOCHS} | {cur_epoch}),
            "growth_epochs": {k: cur_epoch - o for k, o in GROWTH_OFFSETS.items() if cur_epoch - o in snaps},
            "icon_cols": ICON_COLS, "icon_rows": sprite[1] if sprite else 0,
            "pool_cols": POOL_COLS, "pool_rows": pool_sprite[1] if pool_sprite else 0,
        },
        "_sprite": sprite[0] if sprite else None, "_pool_sprite": pool_sprite[0] if pool_sprite else None,
        "groups": gout, "changes": changes, "validators": recs,
        "_sfdp_state": sfdp_state, "_sfdp_events": sfdp_log,
    }


def dump(d: dict) -> str:
    """JSON with one validator per line, so diffs stay readable."""
    head = {k: v for k, v in d.items() if k != "validators"}
    rows = ",\n".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in d["validators"])
    return json.dumps(head, ensure_ascii=False, separators=(",", ":"))[:-1] + ',"validators":[\n' + rows + "\n]}\n"


SKELETON = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="description" content="Every Solana mainnet validator: operator type, stake sources, SFDP and Foundation delegations, fees, performance and governance.">
<style>html{color-scheme:dark}body{margin:0}img{max-width:100%}[hidden]{display:none!important}</style>
</head>
<body>
<!--PAGE-->
</body>
</html>
"""


def append_history(d: dict) -> None:
    """One line per build day: a small time series, and a commit that keeps the scheduled workflow alive."""
    m, v = d["meta"], d["validators"]
    row = [m["generated_utc"][:10], m["epoch"], m["count"], m["total_stake"],
           sum(1 for r in v if r["sfdp"] == "Approved"), round(sum(r["sfdp_stake"] for r in v)),
           sum(1 for r in v if r["sf_grant"] > 0), round(sum(r["sf_grant"] for r in v)),
           sum(1 for r in v if r["superminority"]), sum(1 for r in v if r["ver_ok"] is False), sum(1 for r in v if not r["name"])]
    head = "date,epoch,validators,active_stake_sol,sfdp_approved,sfdp_stake_sol,sf_incentive_validators,sf_incentive_stake_sol,superminority,below_required_version,unnamed"
    HISTORY.parent.mkdir(exist_ok=True)
    lines = HISTORY.read_text().splitlines() if HISTORY.exists() else [head]
    lines = [l for l in lines if not l.startswith(row[0] + ",")] + [",".join(str(x) for x in row)]
    HISTORY.write_text("\n".join(lines) + "\n")


def main() -> int:
    global STRICT
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--refresh", action="store_true", help="ignore the HTTP cache")
    ap.add_argument("--strict", action="store_true", help="abort when a core source fails instead of publishing partial data")
    ap.add_argument("--names", action="store_true", help="print a TSV for classification work")
    ap.add_argument("--dry-run", action="store_true", help="build but write nothing")
    a = ap.parse_args()
    STRICT = a.strict
    d = build(a.refresh)
    sprite, pool_sprite = d.pop("_sprite", None), d.pop("_pool_sprite", None)
    sfdp_state, sfdp_log = d.pop("_sfdp_state", None), d.pop("_sfdp_events", None)
    if a.names:
        for r in d["validators"]:
            top = max(r["src"].items(), key=lambda kv: kv[1])[0] if r["src"] else ""
            print("\t".join(str(x) for x in (r["rank"], r["name"] or "-", round(r["stake"]), r["commission"], r["cat"], r["cat_src"],
                                             top, r["website"][:40], r["details"][:90].replace("\n", " "), r["vote"][:8])))
        return 0
    m = d["meta"]
    print(f"epoch {m['epoch']} / {m['count']} validators / {m['total_stake']:,} SOL / sandwich epoch {m['sandwich_epoch']} / proposals {len(m['proposals'])}")
    if STRICT and (m["count"] < 300 or not m["perf_epoch"]):
        print("error: data looks incomplete; not writing", file=sys.stderr)
        return 1
    if a.dry_run:
        return 0
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "data.json").write_text(dump(d))
    (OUT_DIR / "index.html").write_text(SKELETON.replace("<!--PAGE-->", PAGE.read_text()))
    (OUT_DIR / ".nojekyll").write_text("")
    if pool_sprite:
        (OUT_DIR / "pools.webp").write_bytes(pool_sprite)
    if sprite:
        (OUT_DIR / "icons.webp").write_bytes(sprite)
    append_history(d)
    if sfdp_state:
        SFDP_STATE.write_text(json.dumps(sfdp_state, sort_keys=True, indent=0) + "\n")
        SFDP_EVENTS.write_text(json.dumps(sfdp_log, ensure_ascii=False, indent=1) + "\n")
    print(f"logos: {sum(1 for r in d['validators'] if 'ic' in r)} validators, {sum(1 for g in d['groups'].values() if 'ic' in g)} sources")
    print(f"wrote {OUT_DIR.relative_to(ROOT)}/ (data.json {(OUT_DIR / 'data.json').stat().st_size // 1024} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
