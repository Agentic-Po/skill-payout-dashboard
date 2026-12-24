#!/usr/bin/env python3
"""What may be published, and proof that nothing else got in.

`git add -A` closed the new-state-file outage class (2026-07-19) by staging
everything — which is also how a new private file gets published the first
time someone forgets a .gitignore line. --stage replaces it with an EXPLICIT
allowlist that still notices new files: anything in the working tree that is
neither ignored nor listed gets a loud warning, so the file is seen instead of
silently published or silently dropped.

  python3 check_publish.py --stage   newline-separated list for `git add`
  python3 check_publish.py --scan    leak tripwire; nonzero = do not publish

The allowlist is derived from `git ls-files` and kept explicit in code on
purpose: a pattern nobody typed is a pattern nobody reviewed. Globs are
anchored: `*.py` matches ROOT-level python only (fnmatch does not treat "/"
specially, so an unanchored `*.py` would silently allowlist
`.creds_probe/keys.py`), and dataset directories are expanded to their
concrete files — stage() never emits a bare directory, because `git add
transfers/` sweeps in every file under the tree whether or not the allowlist
approved it, which is the `add -A` failure mode this file exists to close.

WHAT THE ADDRESS SCAN IS FOR (revised 2026-08-30 after QA).
The earlier rule was "a guard_private address must not appear in a public
artifact". Applied to index.html / full.html / data.json as a whole that
rule is WRONG, and loudly so: `facts.top_recipients` and `infer.creators` rank
counterparties by USD received, which is an on-chain fact anyone can recompute
from the very shards this repo publishes. Redacting a wallet from that ranking
would not hide anything — and 18 of the 411 monitored wallets are in it purely
because they receive a lot of MOCA.

The real secret is not WHICH addresses exist, it is WHICH ADDRESSES WE ARE
WATCHING AND WHAT THE DETECTOR THINKS OF THEM. guard_private.json's per-wallet
`ent`/`acf`/`burst`/`flags`/`status` row IS the calibration oracle; the address
alone is not. So the invariant enforced here is:

  no public artifact may reveal an address's MONITORING STATUS.

Two complementary gates implement it:
  (a) address scan, on CURATED surfaces only — DATASETS.md, README.md,
      catalog.json and data.json's registry block. Those are hand- or
      narrative-generated: an address appearing there implies somebody chose
      to single it out, which is itself curation context. Exemptions come from
      publish_allow_addrs.txt, a hand-maintained reviewed file — NOT from
      data.json:registry, which refresh.py auto-extends with top recipients
      and would therefore let a wallet exempt itself.
  (b) status-adjacency scan, on EVERY public artifact including index.html,
      full.html, the whole of data.json and transfers_export.csv: an address
      appearing near a detector field or a review/flagged status token is a
      leak of monitoring status regardless of which file it lands in.
"""
import fnmatch, json, os, re, subprocess, sys

HERE = os.path.dirname(os.path.abspath(__file__))

# Explicit publish allowlist (glob patterns, repo-relative). Everything the
# repo tracked as of 2026-08-30 plus this change's new files. Patterns are
# matched against the whole repo-relative path, so a pattern without a "/"
# only ever matches a ROOT-level file.
PUBLISH_EXTRA = [
    # index.html = one-screen public summary; full.html = the full render,
    # committed + tested but excluded from Pages by _config.yml (2026-09-28)
    "index.html", "full.html", "template.html", "template_public.html", "_config.yml",
    # coupon claim page: built artifact, its template, and the separate data
    # block it embeds (kept out of data.json so the v2 contract is untouched)
    "coupon.html", "template_coupon.html", "coupon_data.json",
    "*.py", "tests/*.py",
    # the render-exec gate's committed DOM shim (Cycle-3 Loop 2, item 1) —
    # listed explicitly or the stage step warns and silently never commits it
    "tests/domshim.js", "tests/render_harness.js",
    # the committed STATE write-order expectation (loop 3) — test input
    "tests/state_write_order.json",
    ".github/workflows/*.yml",
    ".gitignore", "Makefile",
    "README.md", "DATASETS.md",
    "CONSUMERS.md", "HEARTBEAT.md", "RUNBOOK-deadman.md",
    # closed-day digest ledger + its public restatement record (item 3):
    # aggregates only, no rows — MUST commit or the ledger is rebuilt from
    # scratch every run and carries zero tamper evidence
    "day_digests.json", "RESTATEMENTS.md",
    "catalog.json", "data.json", "day_rates.json", "stats_history.json", "price_observations.json",
    "stripe_snapshot.json", "posthog_cache.json",
    "swarm_era.json", "swarm_prices.json",
    "transfers_export.csv", "publish_allow_addrs.txt",
    # per-tx export, one file per UTC month (2026-09-27; the single file was
    # heading for the 50 MB guard) — same columns as transfers_export.csv
    "exports/transfers-*.csv",
    # sanity.py (root *.py) is the monitor-of-the-monitor gate; tools/ holds
    # evidence scripts (detector replay) — code only, they write nothing
    "tools/*.py",
    # Public chain-only staged ranges; included in all leak/label scans.
    "pending_scans/*.json", "pending_scans/*/*.json",
]

# Field names that must never reach a public artifact. Per-wallet detector
# signals are a calibration oracle; the last two are identity leaks. Key
# position is matched with optional quoting: index.html is a rendered
# template, so `{ent:0.42}` and `{'ent':0.42}` are as much a leak as the
# double-quoted JSON form.
def _key(k):
    return r'(?<![A-Za-z0-9_])["\']?' + k + r'["\']?\s*:'


DENIED = [_key("ent"), _key("acf"), _key("burst"), _key("flags"),
          r"retired_ledger", r"@gmail", r"@animoca",
          # schema v2: the CSV label column is gone and must stay gone.
          r"counterparty_label",
          # Creator Rewards v2 (2026-09-15): the system-top-up ledger, the
          # per-wallet repeat rule and every cap-detector artifact are
          # detector state — private file + Telegram only.
          r"system_topup_ledger", r"repeat_wallets", r"cap_table", r"cap_probe",
          r"cap_hits", r"cap_state", r"fanout_hours", r"grid_agreement",
          r"hours_at_90pct", r"max_h60_units", r"max_clock_units",
          # Iteration 2026-09-15 (C4/C5/C1/C7): MONITORING STATUS counts moved
          # private, the cap switch-on instant and every paid-vs-free basis
          # are gone from the public contract — exact key names, so an
          # accidental re-emission is red before commit. Word-level checks on
          # assembled prose live in tests/test_redact.py.
          _key("flagged_n"), _key("monitored_n"), _key("at_risk_usd"),
          _key("cap_on_utc"), _key("cap_usd"), _key("implied_user_spend_24h"),
          _key("funding_split"), _key("swarm_split"), _key("subsidy_ratio"),
          _key("ratio_weeks"), _key("period_subsidy_ratio"),
          _key("period_unbacked_dist_usd"), _key("acct_map"), _key("steward"),
          _key("mindset"), _key("pattern_monitor"), _key("burn24"), _key("burn_prev"), _key("topup_needed"), _key("promised_usd"), _key("fx_drift_pct"), _key("runway_days"),
          # Loop 1 (2026-09-21): the private anomaly pass (sanity.py) — per-
          # wallet grant counts and the daily grant-wallet series are
          # guard_private.json only; the WARN queue rides alert_state.json.
          r"repeat_grants", r"daily_grant_wallets", _key("heaviest_grants"), r"warn_queue",
          # Loop 2 (2026-09-21): the slow-bleed grant measurement
          # (guard_private.json) and the fence / runaway edge state
          # (alert_state.json) — exact keys as emitted.
          r"grant_bleed", _key("crossed_5"), _key("crossed_20"), _key("share_7d_pct"),
          _key("fences"), _key("runaway")]

# Known-leaked person names (Cycle-3 Loop 1). Case-insensitive, assembled
# from parts so this scanner file is never itself a grep hit for the names it
# polices. Specific names only — NO general identity token lists here (a
# vocabulary scan would deadlock CI on legitimate prose).
LEAKED_NAME_RES = [re.compile("ja" + "son" + r"\s+o" + "ng", re.I),
                   re.compile("kat" + "herine" + r"\s+w" + "ebb", re.I)]

# Every public/derived artifact gets the denied-field scan.
DENIED_TARGETS = ["index.html", "full.html", "data.json", "catalog.json", "price_observations.json",
                  "DATASETS.md", "README.md", "stats_history.json",
                  "transfers_export.csv", "day_digests.json", "RESTATEMENTS.md",
                  # the coupon page is a public artifact like any other
                  "coupon.html", "coupon_data.json"]

# Tokens that betray monitoring status when they sit next to an address.
STATUS_TOKENS = [r'["\']?ent["\']?\s*:', r'["\']?acf["\']?\s*:',
                 r'["\']?burst["\']?\s*:', r'["\']?flags["\']?\s*:',
                 r'["\']?status["\']?\s*:\s*["\']?review', r"retired_ledger",
                 r"flagged"]
STATUS_RE = re.compile("|".join(STATUS_TOKENS), re.I)
ADDR_RE = re.compile(r"0x[0-9a-fA-F]{40}")
# One JSON/JS object with no nested braces: the tightest "same record as"
# bracket available without parsing every artifact format.
OBJ_RE = re.compile(r"\{[^{}]{0,4000}\}")
NEAR = 200      # chars, for non-object formats (CSV rows, HTML text)


# ---- structural walk of data.json (added 2026-08-30, council item 5) ----
# The regex gates above read the artifacts as TEXT. This one parses data.json
# and rejects detector-shaped keys by STRUCTURE, so a future refresh.py that
# starts emitting a per-day or per-wallet detector field is caught even if its
# text form dodges the regexes.
#
# EXACT key names, never substrings. The substring form of this rule is a trap:
# "ent" is inside "top_recipients", "tol" is inside "total_mente", "flagged" is
# inside the legitimate public aggregate "flagged_n" — a substring walk would
# fail every clean build on data we deliberately publish.
ORACLE_KEYS = {"ent", "acf", "burst", "tol", "flagged", "flags", "status",
               # Creator Rewards v2 cap detector / system-top-up ledger keys, as EMITTED
               "cap_table", "cap_hits", "cap_probe", "cap_state", "max_h60_units",
               "max_clock_units", "hours_at_90pct", "fanout_hours", "grid_agreement",
               "system_topup_ledger", "repeat_wallets",
               # monitoring-status counts and the cap instant (private since 2026-09-15)
               "flagged_n", "monitored_n", "at_risk_usd", "cap_on_utc", "cap_usd",
               "pattern_monitor", "acct_map", "steward", "mindset",
               # sanity.py's private anomaly pass + the WARN queue (2026-09-21)
               "repeat_grants", "daily_grant_wallets", "heaviest_grants", "warn_queue",
               # loop 2: grant-bleed measurement + fence / runaway edge state
               "grant_bleed", "crossed_5", "crossed_20", "share_7d_pct", "fences", "runaway"}

# Reviewed exact paths where one of the above names is NOT a monitoring
# verdict. Each entry is a deliberate, human-reviewed exemption; a new path
# does not get added here without knowing what it holds.
#   server.diverge_meta.status — narrative status of an OPEN ITEM (the
#     PostHog/Stripe reconciliation blocker), no wallet and no detector value.
ORACLE_KEY_ALLOW = {"server.diverge_meta.status"}


def _oracle_keys(obj, path="", hits=None):
    """Exact-name detector keys anywhere in the parsed payload.

    Per-day rows (facts.daily[]) and per-wallet rows (infer.creators[],
    facts.top_recipients[]) are the contexts that matter, but the walk is
    deliberately whole-document: a detector field is oracle-class wherever it
    lands, and an allowlist of reviewed paths is cheaper to audit than a
    heuristic for what counts as a "row"."""
    if hits is None:
        hits = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = f"{path}.{k}" if path else k
            if k in ORACLE_KEYS and p not in ORACLE_KEY_ALLOW:
                hits.append(f"detector-shaped key {k!r} at data.json:{p}")
            _oracle_keys(v, p, hits)
    elif isinstance(obj, list):
        for v in obj:
            # list index is not part of the path: rows are interchangeable and
            # an index-bearing allowlist would rot on the next refresh
            _oracle_keys(v, path + "[]", hits)
    return hits


# ---- structural label tripwire (Cycle-3 Loop 1, 2026-08-30) ----
# Identity labels moved private in schema v2. From here on, ANY non-empty
# label/role/note/counterparty_label value sharing a record with an
# 0x-address in data.json/catalog.json is a leak, UNLESS it is one of the
# reviewed strings below. Two reviewed classes:
#
#   1. The four flow-chart wallet names Po deliberately publishes (owner
#      decision — treasury, collector, rebate, gas funder). Exact role
#      strings, so a reworded role is a reviewed change here too.
#   2. The structural placeholder vocabulary refresh.py emits — identity-free
#      BY CONSTRUCTION (letters, counters, token/contract descriptions; no
#      owners, teams, employee names or custodian products).
#
# Adding a string here is the ONLY way to publish a new label next to an
# address; that is the point.
FLOWCHART_WALLET_LABELS = {
    "Treasury Distribution wallet — the subject of this dashboard",
    "Cognition Credits collector — minds pay MENTE here per request; recycled to treasury until 2026-06-18, now swept to the Rebate wallet below, which returns it to the treasury reserve",
    "Cognition Credits collector — also the original SWARM-era treasury+collector hub (pre-Apr 2026)",
    "Minds Rebate wallet — receives the daily 40% MENTE sweep from the collector since 2026-06-19; DATops swaps its MENTE to MOCA on a weekly cadence",
    "Gas funder — sends ETH slivers so cognition spends are gasless for users",
    "gas funder (sends ETH to mind wallets for cognition spends)",
}
STRUCTURAL_LABELS = {
    "creator wallet",
    "known mimic — do not copy",
    "MENTE token contract — the current cognition credit",
    "MOCA token contract — counted by USD value, auto-swaps to MENTE",
    "SWARM token contract — generation-1 credit (Ethoswarm), migrated ~Apr 2026",
    "SWARM token contract (original Cognition Credit token, migrated to MENTE ~Apr 2026)",
    "AgentIdentity registry — ERC-8004 era (historic, economically inert)",
    "AgentIdentity registry (historic, ERC-8004 era)",
    "registration-era gas funder (historic)",
    "Registration-era gas funder (historic)",
    "MENTE price-oracle pool — base leg",
    "MOCA/MENTE pool — LP'd by treasury; price oracle",
    "EIP-7702 delegator implementation the treasury EOA delegates to",
    "Swap counterparty — took 72k MENTE, returned 112k MOCA; venue unconfirmed",
    "Treasury reserve — internal; its inflows here are returns of parked treasury funds, not refills",
    "Treasury reserve — funds moved out 2026-08-25 and returned 2026-09-04/11/18; inflows from here are returns of parked funds, not refills",
}
STRUCTURAL_LABEL_RES = [
    re.compile(r"^Funding wallet [A-Z]{1,2}$"),
    re.compile(r"^Funding wallet [A-Z]{1,2} — manual MOCA top-ups$"),
    re.compile(r"^Funding wallet [A-Z]{1,2} — primary MENTE funder$"),
    re.compile(r"^Funding wallet [A-Z]{1,2} — early MENTE funder \(Apr(–May)? 2026\)$"),
    re.compile(r"^(Top recipient|Inflow source) — \$[\d,]+ over [\d,]+ transfers · unlabeled$"),
]
LABEL_KEYS = ("label", "role", "note", "counterparty_label")
# Reviewed path exemptions (same discipline as ORACLE_KEY_ALLOW):
#   scope.note — methodology prose next to scope.wallet; identity-free after
#     the v2 redaction, and still covered by the text scans above. The same
#     path exists in coupon_data.json (same field, same role) and is covered
#     by the same entry — both are scope prose, neither names anybody.
LABEL_KEY_ALLOW = {"scope.note"}


def _label_ok(v):
    return (v in FLOWCHART_WALLET_LABELS or v in STRUCTURAL_LABELS
            or any(rx.match(v) for rx in STRUCTURAL_LABEL_RES))


def _label_leaks(obj, src, path="", hits=None):
    """Non-empty label-class value co-resident (same record) with an address."""
    if hits is None:
        hits = []
    if isinstance(obj, dict):
        has_addr = any(isinstance(v, str) and ADDR_RE.search(v) for v in obj.values())
        for k, v in obj.items():
            p = f"{path}.{k}" if path else k
            if (has_addr and k in LABEL_KEYS and isinstance(v, str) and v.strip()
                    and p not in LABEL_KEY_ALLOW and not _label_ok(v)):
                hits.append(f"unreviewed {k!r} next to an address at {src}:{p}: {v[:80]!r}")
            _label_leaks(v, src, p, hits)
    elif isinstance(obj, list):
        for v in obj:
            _label_leaks(v, src, path + "[]", hits)
    return hits


def _retired_leak(texts):
    """Ledger tx hashes / entries[] structure must never publish — for BOTH
    private ledgers (retired stragglers and system free top-ups).

    Scoped per the 2026-08-30 QA finding: NOT a blanket address ban. Ledger
    recipients are ordinary payout recipients that legitimately appear in
    top_recipients and the registry, so banning their bare addresses would
    false-positive on clean builds. What must not leak is the per-entry
    identification — the tx hash, and the entries[] list itself."""
    p = os.path.join(HERE, "guard_private.json")
    if not os.path.exists(p):
        return []
    g = json.load(open(p)) or {}
    hashes = set()
    for ledger in ("retired_ledger", "system_topup_ledger"):
        for v in (g.get(ledger) or {}).values():
            hashes |= {h.get("tx", "").lower() for h in v.get("entries", []) if h.get("tx")}
    hits = []
    for name, text in texts:
        low = text.lower()
        for h in hashes:
            if h and h in low:
                hits.append(f"private-ledger tx {h[:12]}… surfaced in {name}")
        if re.search(r'["\']?entries["\']?\s*:', text):
            hits.append(f"private ledger entries[] structure surfaced in {name}")
    return hits


def _git(*args):
    return subprocess.run(["git", "-C", HERE] + list(args),
                          capture_output=True, text=True, check=True).stdout.splitlines()


def _catalog_paths():
    """Public dataset paths from catalog.json. Private entries carry no path
    by construction, so they cannot be staged through this door."""
    p = os.path.join(HERE, "catalog.json")
    if not os.path.exists(p):
        return []
    return [q for e in json.load(open(p)) if e.get("public") for q in e.get("path", [])]


# A monthly live shard or strict numbered part may appear in a dataset directory.
# Same regex shards.load() uses to decide what to READ, so the publish
# surface and the read surface cannot diverge: a file the pipeline would
# ignore is a file the pipeline must not publish either.
SHARD_RE = re.compile(r"\d{4}-\d{2}(?:-part-\d{4})?\.json")


def _expand(paths):
    """Directory dataset entries -> their concrete shard files. Never returns
    a directory: `git add <dir>` would outrun this allowlist, staging whatever
    else has appeared under the tree."""
    out = []
    for p in paths:
        if not p.endswith("/"):
            out.append(p)
            continue
        d = os.path.join(HERE, p)
        if not os.path.isdir(d):
            continue
        out += sorted(p + f for f in os.listdir(d)
                      if os.path.isfile(os.path.join(d, f)) and SHARD_RE.fullmatch(f))
    return out


def _match(rel, pat):
    """fnmatch with "/" made significant: fnmatch's "*" happily crosses
    directory separators, which is how `*.py` allowlisted `.creds_probe/
    keys.py`. A pattern matches only at its own depth, segment by segment."""
    r, p = rel.split("/"), pat.split("/")
    return len(r) == len(p) and all(fnmatch.fnmatch(a, b) for a, b in zip(r, p))


def _allowed(rel, extra_files):
    """extra_files is the EXPANDED catalog file list — exact matches only, so
    a new non-dataset file dropped into transfers/ is not auto-allowed."""
    if rel in extra_files:
        return True
    return any(_match(rel, pat) for pat in PUBLISH_EXTRA)


def stage():
    tracked = _git("ls-files")
    untracked = _git("ls-files", "--others", "--exclude-standard")
    extra = _expand(_catalog_paths())
    extra_files = set(extra)
    files, unlisted = dict.fromkeys(tracked), []
    for rel in untracked:
        if _allowed(rel, extra_files):
            files[rel] = None
        else:
            unlisted.append(rel)
    # New monthly shards are picked up because the catalog's directory entries
    # are expanded to real filenames above — as FILES, one per line.
    for p in extra:
        if p not in files and os.path.exists(os.path.join(HERE, p)):
            files[p] = None
    for rel in sorted(unlisted):
        print(f"WARNING: {rel} is neither ignored nor in the publish allowlist "
              f"— not staged. Add it to PUBLISH_EXTRA or .gitignore.", file=sys.stderr)
    print("\n".join(files))
    return 0


def _allow_addrs():
    """Hand-maintained reviewed exemptions. Deliberately NOT data.json:
    refresh.py auto-appends top recipients to the registry, so using it would
    let an address exempt itself from the artifact being scanned."""
    p = os.path.join(HERE, "publish_allow_addrs.txt")
    if not os.path.exists(p):
        return set()
    out = set()
    for line in open(p):
        line = line.split("#", 1)[0].strip().lower()
        if line.startswith("0x"):
            out.add(line)
    return out


def _registry_text():
    d = json.load(open(os.path.join(HERE, "data.json")))
    return json.dumps(d.get("registry", []))


def _guard_addrs():
    p = os.path.join(HERE, "guard_private.json")
    if not os.path.exists(p):
        return set()
    g = json.load(open(p))
    return {r["addr"].lower() for r in g.get("rows", []) if r.get("addr", "").startswith("0x")}


def _status_adjacent(rel, text):
    """Any address sharing a record — or 200 chars — with a status token."""
    hits = []
    seen = set()
    for m in OBJ_RE.finditer(text):
        seg = m.group(0)
        if STATUS_RE.search(seg):
            for a in ADDR_RE.findall(seg):
                if a.lower() not in seen:
                    seen.add(a.lower())
                    hits.append(f"monitoring status adjacent to {a} in {rel} (same record)")
    for m in STATUS_RE.finditer(text):
        window = text[max(0, m.start() - NEAR): m.end() + NEAR]
        for a in ADDR_RE.findall(window):
            if a.lower() not in seen:
                seen.add(a.lower())
                hits.append(f"monitoring status adjacent to {a} in {rel} (within {NEAR} chars)")
    return hits


def scan():
    bad = []
    monthly = sorted(os.path.join("exports", f) for f in os.listdir(os.path.join(HERE, "exports"))
                     if f.endswith(".csv")) if os.path.isdir(os.path.join(HERE, "exports")) else []
    pending = []
    pending_root = os.path.join(HERE,"pending_scans")
    if os.path.isdir(pending_root):
        try:
            from public_scan import validate_store
            validate_store(pending_root)
        except Exception:
            bad.append("pending public scan failed schema/integrity validation")
        for base,dirs,files in os.walk(pending_root):
            for filename in files:
                if filename.endswith(".json"):
                    pending.append(os.path.relpath(os.path.join(base,filename),HERE))
    pending_paths = set(pending)
    for rel in DENIED_TARGETS + monthly + pending:
        p = os.path.join(HERE, rel)
        if not os.path.exists(p):
            continue
        text = open(p, errors="replace").read()
        for pat in DENIED:
            if re.search(pat, text):
                bad.append(f"denied field {pat!r} found in {rel}")
        for rx in LEAKED_NAME_RES:
            if rx.search(text):
                bad.append(f"known-leaked person name (pattern {rx.pattern!r}) found in {rel}")
        # (b) status adjacency — on EVERY public artifact, including the raw
        # export and the rendered pages, where a plain address is fine but a
        # detector verdict next to one is not.
        bad += _status_adjacent(rel, text)
        if rel in pending_paths:
            try:
                parsed = json.loads(text)
                bad += _oracle_keys(parsed)
                bad += _label_leaks(parsed,rel)
            except json.JSONDecodeError as e:
                bad.append(f"{rel} did not parse: {e}")
    # (a) Address scan: CURATED surfaces only. See the module docstring — an
    # address in a ranked aggregate is an on-chain fact, an address in a
    # hand-written doc or in the catalog is somebody singling it out.
    targets = [("data.json:registry", _registry_text())]
    for rel in ("DATASETS.md", "README.md", "catalog.json", "CONSUMERS.md"):
        p = os.path.join(HERE, rel)
        if os.path.exists(p):
            targets.append((rel, open(p, errors="replace").read()))
    for a in _guard_addrs() - _allow_addrs():
        for name, text in targets:
            if a in text.lower():
                bad.append(f"guard_private address {a} surfaced in {name}")
    # (c) structural walks — exact detector key names, and the label tripwire
    # (any unreviewed label/role/note/counterparty_label next to an address),
    # by parse. data.json and catalog.json are the two parseable public
    # surfaces; full.html embeds a strict superset of data.json, index.html a subset.
    _dj = os.path.join(HERE, "data.json")
    if os.path.exists(_dj):
        try:
            _parsed = json.load(open(_dj))
            bad += _oracle_keys(_parsed)
            bad += _label_leaks(_parsed, "data.json")
        except json.JSONDecodeError as e:
            bad.append(f"data.json did not parse for the structural scan: {e}")
    for _rel in ("catalog.json", "coupon_data.json", "price_observations.json"):
        _cj = os.path.join(HERE, _rel)
        if os.path.exists(_cj):
            try:
                _p2 = json.load(open(_cj))
                bad += _label_leaks(_p2, _rel)
                if _rel in ("coupon_data.json", "price_observations.json"):
                    bad += [h.replace("data.json:", _rel+":")
                            for h in _oracle_keys(_p2)]
            except json.JSONDecodeError as e:
                bad.append(f"{_rel} did not parse for the structural scan: {e}")
    # (d) retired-straggler per-entry detail — tx hashes and entries[] only.
    _rt = []
    for rel in ("data.json", "index.html", "full.html"):
        p = os.path.join(HERE, rel)
        if os.path.exists(p):
            _rt.append((rel, open(p, errors="replace").read()))
    bad += _retired_leak(_rt)
    for b in bad:
        print(f"::error::{b}")
    print("check_publish --scan:", "FAIL" if bad else "ok")
    return 1 if bad else 0


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode == "--stage":
        raise SystemExit(stage())
    if mode == "--scan":
        raise SystemExit(scan())
    raise SystemExit("usage: check_publish.py --stage|--scan")
