#!/usr/bin/env python3
"""Refresh the Minds treasury wallet dashboard.

Fetches token transfers (MENTE + MOCA) from Blockscout (Base) for the tracked
wallet, merges them into the transfers/ and transfers_in/ monthly shard
caches (slimmed rows — see shards.py), recomputes the
two-layer dataset (Layer 1: on-chain facts; Layer 2: AI-inferred interpretation),
and renders index.html from template.html. Writes transfers_export.csv (per-tx,
with rate provenance) so every displayed total ties back to transaction hashes.

Historical day rates are persisted in day_rates.json and never recomputed, so
closed days cannot reprice on later runs. Git history of the hourly commits is
the append-only audit trail of every published figure.
"""
import csv, json, math, os, statistics, subprocess, sys, time, urllib.request
import posthog_source
import shards
import freshness
import price_observations
from util import public_summary, treasury_total   # index.html payload (public summary)
import state as _state   # alert_state.json single writer (no import side effects)
from privlog import private_print   # quiet public Actions logs (2026-09-27)
# taxonomy lives in classify.py — the ONE classifier shared with notify/alerts
from classify import (fine_label, band, classify_usd, pin_rate, era_for, BAND_LABEL, BAND_KEYS, STRIPE_FINE,
                      RETIRED, SYSTEM_TOPUP, RESUMED_UTC, PAUSED_UTC,
                      GROUP_KEYS, GROUP_LABEL, GROUP_TO, group_for)
from datetime import datetime, timezone, timedelta
import urllib.error
from collections import Counter, defaultdict

_BUILD_STARTED = time.monotonic()
_T0 = time.time()   # run-duration telemetry (digest-only; see end of file)
HERE = os.path.dirname(os.path.abspath(__file__))

# ---- phase timing (Cycle-3: cron fair-use deprioritization, 2026-08-31) ----
# The run grew from ~4 min to 20-31 min one leg at a time, and nothing in the
# logs said which leg. phase(name) closes the span since the previous call and
# banks it under `name`; the accumulated map is printed as ONE line at the end
# of the run ("PHASE TIMING: ...") so drift is visible in Actions logs without
# re-instrumenting. Named spans only — the unaccounted remainder shows up as
# the gap between the phase sum and the total, which is printed too.
# Public-artifact safety: this is stdout only. It is never written to any
# artifact; the aggregate duration alone continues to go to alert_state.json
# (private, Actions cache) exactly as before.
_PHASES = {}
_ph_last = _T0
def phase(name):
    """Close the span since the last phase() call and bank it under `name`."""
    global _ph_last
    t = time.time()
    # accumulate UNROUNDED — rounding here made the "other" remainder come out
    # slightly negative when many small phases each rounded up.
    _PHASES[name] = _PHASES.get(name, 0.0) + (t - _ph_last)
    _ph_last = t


def _require(cond, msg=""):
    """An invariant that survives `python -O` (which strips assert). Raises
    AssertionError exactly as the assert statements it replaced did."""
    if not cond:
        raise AssertionError(msg)

# ---- --offline: rebuild pages + derived artifacts from on-disk state ----
# (Cycle-3 Loop 3.) No crawling, no RPC, no rate/balance/PostHog fetches:
# rows come from the committed shards, rates/balances/sink/server are reused
# from the previous run's data.json, and THE CLOCK IS PINNED to that run's
# generated_iso so every window/digest computation reproduces the published
# state instead of shifting window boundaries under stale data (a real
# wall-clock "today" over an old cache would try to seal incomplete days
# into the closed-day digest ledger). The one thing measured against the
# REAL clock is data age, which drives the executive summary's degraded
# prefix — the server-side twin of the page's staleness banner.
OFFLINE = "--offline" in sys.argv[1:]
PREV = None
if OFFLINE:
    _prev_path = os.path.join(HERE, "data.json")
    if not os.path.exists(_prev_path):
        raise SystemExit("FATAL: --offline needs an on-disk data.json from a previous run")
    PREV = json.load(open(_prev_path))
    _PINNED_NOW = datetime.strptime(
        PREV["scope"]["generated_iso"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    print(f"OFFLINE rebuild: network disabled; clock pinned to {PREV['scope']['generated_iso']}")

def utcnow():
    """Pipeline clock: pinned to the previous run's generated_iso when
    --offline (see above), wall clock otherwise."""
    return _PINNED_NOW if OFFLINE else globals().get("_FINANCE_NOW", datetime.now(timezone.utc))
WALLET = "0xBD956171F5B50936f0Ad1C4db80c022bd2442519"
BASE = f"https://base.blockscout.com/api/v2/addresses/{WALLET}/token-transfers?filter=from"
TOKENS = {
    "MOCA":  {"addr": "0x2b11834ed1feaed4b4b3a86a6f571315e25a884d", "fallback_rate": 0.00831},
    "MENTE": {"addr": "0x4cd9a847f39106e19a4e41aea8a232e915c82af5", "fallback_rate": 0.01414},
}
ADDR2SYM = {v["addr"]: k for k, v in TOKENS.items()}
# PUBLIC structural labels ONLY (redaction, 2026-08-30). Identity labels —
# owners, teams, custodian products, mind names — live in
# moca-ledger-private:labels/ and, for local builds, in the gitignored
# private_labels.json; they feed ONLY private artifacts (guard_private.json).
# The public build must not need identities: absent file = placeholders.
# The four flow-chart wallets (treasury, collector, rebate, gas funder) are
# deliberately public by owner decision and keep their names.
KNOWN = {"0x9a95d76c41aa34093a0db5f26f97309fe734a07f": "creator wallet",
         "0x5edea73327eaf586164233e288ba2a8775ccd49c": "Treasury reserve — internal; its inflows here are returns of parked treasury funds, not refills",
         "0xd85096faec1ac03075667b4c1a1661f5623bf111": "Cognition Credits collector — also the original SWARM-era treasury+collector hub (pre-Apr 2026)",
         "0xea87169699dabd028a78d4b91544b4298086baf6": "SWARM token contract (original Cognition Credit token, migrated to MENTE ~Apr 2026)",
         "0x8004a169fb4a3325136eb29fa0ceb6d2e539a432": "AgentIdentity registry (historic, ERC-8004 era)",
         "0x7b85e278a7446d8349b066e835d3057d895aecff": "registration-era gas funder (historic)",
         "0xd8506866faadfdcfb9600479ba7dc652a203f111": "known mimic — do not copy",
         "0x1c5ebb794335b72d773df2fd8f80f3d1afbb75dd": "gas funder (sends ETH to mind wallets for cognition spends)"}
# Private identity labels ({addr_lower: {"label":..., "note":...}}).
_plbl_path = os.path.join(HERE, "private_labels.json")
PRIVATE_LABELS = json.load(open(_plbl_path)) if os.path.exists(_plbl_path) else {}
if PRIVATE_LABELS:
    private_print(f"private_labels.json: {len(PRIVATE_LABELS)} private labels loaded (private surfaces only)",
                  src="refresh")
# Optional wallet↔mind map (drop wallet_mind_map.csv beside this script —
# gitignored, from the platform's wallet-mind-map export). Public surfaces get
# the structural "creator wallet" tag only; the mind NAME is an identity and
# goes to PRIVATE_LABELS for the private guard file.
_map_path = os.path.join(HERE, "wallet_mind_map.csv")
if os.path.exists(_map_path):
    with open(_map_path, newline="") as _fh:
        _rd = csv.DictReader(_fh)
        _cols = {c.lower().strip(): c for c in (_rd.fieldnames or [])}
        _wcol = next((_cols[k] for k in ("wallet", "wallet_address", "address") if k in _cols), None)
        _ncol = next((_cols[k] for k in ("mind_name", "name", "mind") if k in _cols), None)
        n_loaded = 0
        if _wcol:
            for _row in _rd:
                _w = (_row.get(_wcol) or "").strip().lower()
                _nm = (_row.get(_ncol) or "").strip() if _ncol else ""
                if _w.startswith("0x") and _nm and _w not in KNOWN:
                    KNOWN[_w] = "creator wallet"
                    PRIVATE_LABELS.setdefault(_w, {}).setdefault("label", _nm + " (mind)")
                    n_loaded += 1
        private_print(f"wallet_mind_map.csv: {n_loaded} mind wallets tagged (names stay private)", src="refresh")

def private_label(addr):
    """Identity label for PRIVATE artifacts only — never a public field."""
    return (PRIVATE_LABELS.get(addr.lower()) or {}).get("label") or KNOWN.get(addr.lower())

RATES_PATH = os.path.join(HERE, "day_rates.json")
STATE = json.load(open(RATES_PATH)) if os.path.exists(RATES_PATH) else {}
STATE.setdefault("day_rates", {s: {} for s in TOKENS})
STATE.setdefault("last_accepted_rate", {})
STATE.setdefault("recon", {})


def write_state(label):
    """Persist STATE to day_rates.json. The ORDER of these writes is load-
    bearing for crash-safety (see the two call sites), so each one is named.
    REFRESH_TRACE_STATE=<path> appends one JSON line per write — the label,
    the phases completed before it and STATE's top-level keys — for
    tests/test_state_order.py and tools/golden.py. Unset: no extra I/O."""
    json.dump(STATE, open(RATES_PATH, "w"), indent=0)
    _trace = os.environ.get("REFRESH_TRACE_STATE")
    if _trace:
        with open(_trace, "a") as _fh:
            _fh.write(json.dumps({"label": label, "phases_before": list(_PHASES),
                                  "keys": sorted(STATE)}) + "\n")

# Blockscout v2 circuit breaker (perf, 2026-08-31). get()'s retry ladder sleeps
# 2+4+6 = 12s before giving up, and v2 outages are platform-wide: when it is
# down it is down for every leg, so a single run paid that ladder six times
# over (~72s of pure sleep) to re-learn the same fact, then used the eth_getLogs
# fallback each time anyway.
# After TWO legs have each exhausted the full ladder, v2 is treated as down for
# the REST OF THIS RUN and further calls fail fast on one attempt. This does not
# skip anything: every leg still tries v2 first, every leg still falls back
# exactly as before, and a single success re-arms the ladder (v2 recovering
# mid-run is handled). The state is per-process — nothing is banked, so the next
# run always starts by giving v2 the full benefit of the doubt.
_V2_FAILS = [0]
V2_TRIP = 2

_NETWORK_DEADLINE = None
_MARKET_DEADLINE = None

def _network_timeout(cap, market=False):
    """One acquisition budget across v2, RPC, quotes and product-source reads."""
    global _NETWORK_DEADLINE, _MARKET_DEADLINE
    from public_scan import BudgetExpired
    if market:
        if _MARKET_DEADLINE is None:
            _MARKET_DEADLINE = time.monotonic() + 60
        remaining = _MARKET_DEADLINE - time.monotonic()
    else:
        if _NETWORK_DEADLINE is None:
            _NETWORK_DEADLINE = globals().get("_BUILD_STARTED",time.monotonic()) + 540
        remaining = _NETWORK_DEADLINE - time.monotonic()
    if remaining <= 0:
        raise BudgetExpired("online acquisition budget exhausted")
    scanner = globals().get("_PUBLIC_SCANNER")
    if not market and scanner and scanner.deadline is not None and getattr(scanner.clock,"depth",1):
        remaining = min(remaining,scanner.remaining() if hasattr(scanner,"remaining") else scanner.deadline-scanner.clock())
        if remaining <= 0:
            raise BudgetExpired("active acquisition budget exhausted")
    return min(cap,remaining)


def _network_sleep(seconds, market=False):
    time.sleep(_network_timeout(seconds,market=market))


def get(url, tries=4, price_observation=None):
    # Scoped to Blockscout v2 ONLY. get() is also the GeckoTerminal and
    # DexScreener client, and those are unrelated services — a v2 outage must
    # not shorten their retries, nor their failures trip v2's breaker.
    v2 = "base.blockscout.com/api/v2/" in url
    market = "api.geckoterminal.com/" in url
    if v2 and _V2_FAILS[0] >= V2_TRIP:
        tries = 1                  # v2 already proven down this run — no waiting
    for a in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "curl/8.4.0", "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=_network_timeout(5 if v2 else 10 if market else 60,market=market)) as r:
                if price_observation is None:
                    out = json.load(r)
                else:
                    body = r.read()
                    price_observation.received(body)
                    out = json.loads(body)  # legacy decode/decisions unchanged
            if v2:
                _V2_FAILS[0] = 0   # v2 answered — re-arm the full ladder
            return out
        except Exception:
            if a == tries - 1:
                if v2:
                    _V2_FAILS[0] += 1
                    if _V2_FAILS[0] == V2_TRIP:
                        print("Blockscout v2 failed twice — fast-failing v2 for the rest "
                              "of this run; every leg still uses its eth_getLogs fallback")
                raise
            _network_sleep(2 * (a + 1),market=market)

def key(i):
    return f"{i['transaction_hash']}:{i['log_index']}"

# --- raw-RPC fallback (Blockscout v2 outage resilience, added 2026-08-20 after
# a >14h platform-wide 500 on every /addresses/* endpoint broke hourly runs).
# eth_getLogs returns the REAL log index, so cache keys stay identical to the
# Blockscout rows and dedup/merge is safe across sources.
# Blockscout's eth-rpc endpoint rate-limits the shared Actions IP after the
# page crawl, so public Base RPCs come first and Blockscout stays last.
RPC_ENDPOINTS = ["https://mainnet.base.org", "https://base.drpc.org", "https://1rpc.io/base",
                 "https://base.blockscout.com/api/eth-rpc"]
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

_RPC_CALLS = [0]        # A6 telemetry: JSON-RPC round-trips this run

class RpcRangeError(RuntimeError):
    """At least one public provider refused the requested block/result range."""


def _rpc_range_error(message):
    message = str(message).lower()
    if any(word in message for word in ("rate limit", "rate-limit", "too many requests", "quota", "per second", "per minute", "per day", "unauthorized", "forbidden")):
        return False
    return ("range" in message or "too many results" in message
            or "response size" in message or "too large" in message
            or ("limit" in message and ("block" in message or "result" in message)))


def rpc(method, params, tries=3, validate_result=None):
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    last_err = RuntimeError("public RPC unavailable")
    limited = False
    preferred = globals().setdefault("_RPC_GOOD_ENDPOINTS", {}).get(method)
    endpoints = ([preferred] if preferred in RPC_ENDPOINTS else []) + [u for u in RPC_ENDPOINTS if u != preferred]
    for url in endpoints:
        for a in range(tries):
            scanner = globals().get("_PUBLIC_SCANNER")
            if scanner and not getattr(scanner.clock,"depth",1):
                scanner = None
            if scanner and scanner.expired():
                from public_scan import BudgetExpired
                raise BudgetExpired("public scan budget exhausted")
            _RPC_CALLS[0] += 1
            try:
                req = urllib.request.Request(url, data=payload,
                    headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0 (skill-payout-dashboard/1.0; polite crawler)"})
                with urllib.request.urlopen(req, timeout=_network_timeout(min(20, max(0.01, scanner.deadline-scanner.clock())) if scanner and scanner.deadline is not None else 20)) as r:
                    res = json.load(r)
                if not isinstance(res,dict):
                    last_err = RuntimeError("public RPC returned invalid envelope")
                    break
                if validate_result is not None and (res.get('jsonrpc')!='2.0'
                        or type(res.get('id')) is not int or res['id']!=1
                        or ('result' in res)==('error' in res)):
                    last_err = RuntimeError("public RPC returned invalid scoped envelope")
                    break
                if res.get("error"):
                    error = res["error"]
                    limited |= _rpc_range_error(error.get("message", "")) if isinstance(error,dict) else False
                    last_err = RuntimeError("public RPC rejected request")
                    break
                if res.get("result") is not None:
                    if method == "eth_getLogs" and (not isinstance(res["result"],list)
                            or any(not isinstance(log,dict) for log in res["result"])):
                        last_err = RuntimeError("public RPC returned invalid logs")
                        break
                    if validate_result is not None and not validate_result((method,params),res["result"]):
                        last_err = RuntimeError("public RPC returned invalid scoped result")
                        break
                    globals().setdefault("_RPC_GOOD_ENDPOINTS", {})[method] = url
                    return res["result"]
                last_err = RuntimeError("public RPC returned empty result")
                break
            except urllib.error.HTTPError as e:
                try:
                    envelope = json.loads(e.read())
                    error = envelope.get("error",{}) if isinstance(envelope,dict) else {}
                    if not isinstance(error,dict):
                        error = {}
                except (ValueError, UnicodeError):
                    error = {}
                limited |= (e.code == 413 or _rpc_range_error(error.get("message", "")))
                last_err = RuntimeError(f"public RPC HTTP {e.code}")
                if 400 <= e.code < 500 and e.code != 429:
                    break
                if a < tries - 1:
                    _network_sleep(min(1, max(0, scanner.deadline-scanner.clock())) if scanner and scanner.deadline is not None else 1)
            except Exception:
                last_err = RuntimeError("public RPC unavailable")
                if a < tries - 1:
                    _network_sleep(min(1, max(0, scanner.deadline-scanner.clock())) if scanner and scanner.deadline is not None else 1)
    if limited:
        raise RpcRangeError("public provider range limit")
    raise last_err

# rpc_batch skip telemetry (loop 3): every endpoint or item a batch gives up
# on is COUNTED (by reason) and the first few are logged with context; the
# totals ride the PHASE TIMING line. Control flow is unchanged — a skip still
# falls through to the next endpoint / the single-call path.
_RPC_BATCH_SKIPS = Counter()
_RPC_BATCH_LOG_MAX = 5


def _rpc_batch_skip(reason, url, what, detail):
    _RPC_BATCH_SKIPS[reason] += 1
    n = sum(_RPC_BATCH_SKIPS.values())
    if n <= _RPC_BATCH_LOG_MAX:
        print(f"rpc_batch skip [{reason}] {url.split('/')[2]} ({what}): {detail}"
              + (" — further skips counted only" if n == _RPC_BATCH_LOG_MAX else ""))


def rpc_batch(calls, validate_result=None):
    """Retain validated partial results; alternatives fetch only missing ids."""
    if not calls:
        return {}
    out = {}
    method_key = tuple(sorted({call[0] for call in calls}))
    dead = globals().setdefault("_RPC_BATCH_DEAD", {}).setdefault(method_key, set())
    transient_dead = globals().setdefault("_RPC_BATCH_TRANSIENT_DEAD", {}).setdefault(method_key, set())
    failed_sources = globals().setdefault("_RPC_BATCH_FAILED_SOURCES", {})
    preference_key = ("batch", method_key)
    stats = globals().setdefault("_RPC_BATCH_WORK", Counter())
    preferred = globals().setdefault("_RPC_GOOD_ENDPOINTS", {}).get(preference_key)
    endpoints = ([preferred] if preferred in RPC_ENDPOINTS else []) + [u for u in RPC_ENDPOINTS if u != preferred]
    for url in endpoints:
        scanner = globals().get("_PUBLIC_SCANNER")
        if scanner and not getattr(scanner.clock,"depth",1):
            scanner = None
        active_sources = [sid for sid,depth in getattr(scanner,"_acquiring",{}).items() if depth]
        active_sid = active_sources[0] if len(active_sources)==1 else None
        attempted_sources = failed_sources.setdefault((method_key,url),set())
        reprobe = url in dead
        if reprobe and (url not in transient_dead or active_sid is None or active_sid in attempted_sources):
            continue
        if scanner and scanner.expired():
            return out
        if reprobe:
            attempted_sources.add(active_sid)
        missing = {i for i in range(len(calls)) if i not in out}
        payload = json.dumps([{"jsonrpc":"2.0","id":i,"method":calls[i][0],"params":calls[i][1]} for i in sorted(missing)]).encode()
        what = f"{len(missing)}x {calls[0][0]}"
        started = time.monotonic()
        try:
            req = urllib.request.Request(url, data=payload,
                headers={"Content-Type":"application/json","User-Agent":"Mozilla/5.0 (skill-payout-dashboard/1.0; polite crawler)"})
            # One extra read only for a transient transport failure; malformed
            # JSON/envelopes and permanent refusals never receive this retry.
            for attempt in range(1 if reprobe else 2):
                try:
                    stats["calls"] += 1
                    with urllib.request.urlopen(req, timeout=_network_timeout(min(5,max(0.01,scanner.deadline-scanner.clock())) if scanner and scanner.deadline is not None else 5)) as r:
                        res = json.load(r)
                    break
                except Exception as failure:
                    from urllib.error import HTTPError, URLError
                    transient = (isinstance(failure, TimeoutError)
                        or isinstance(failure, URLError) and isinstance(failure.reason, TimeoutError)
                        or isinstance(failure, HTTPError) and (failure.code == 429 or 500 <= failure.code <= 599))
                    if reprobe or attempt or not transient:
                        raise
                    _network_sleep(0.2)
            if not isinstance(res,list):
                dead.add(url)
                transient_dead.discard(url)
                if active_sid is not None:attempted_sources.add(active_sid)
                _rpc_batch_skip("not-a-batch",url,what,"batch response refused")
                continue
            # Unknown, duplicate or non-integer ids invalidate this provider's
            # envelope; none can overwrite already validated partial results.
            ids = [item.get("id") for item in res if isinstance(item,dict)]
            if (len(ids)!=len(res) or any(type(i) is not int or i not in missing for i in ids)
                    or len(set(ids))!=len(ids)):
                dead.add(url)
                transient_dead.discard(url)
                if active_sid is not None:attempted_sources.add(active_sid)
                _rpc_batch_skip("invalid-ids",url,what,"invalid batch identity")
                continue
            valid = {}
            for item in res:
                i=item["id"];value=item.get("result")
                if validate_result is not None and (item.get('jsonrpc')!='2.0'
                        or ('result' in item)==('error' in item)):
                    continue
                if item.get("error") is not None or value is None:
                    continue
                if calls[i][0]=="eth_getBlockByNumber":
                    try:
                        if (not isinstance(value,dict) or int(value["number"],16)!=int(calls[i][1][0],16)
                                or int(value["timestamp"],16)<0):
                            continue
                    except (KeyError,TypeError,ValueError):
                        continue
                if validate_result is not None and not validate_result(calls[i],value):
                    continue
                valid[i]=value
            out.update(valid);stats["results"] += len(valid)
            if set(valid)==missing:
                dead.discard(url)
                transient_dead.discard(url)
                globals().setdefault("_RPC_GOOD_ENDPOINTS",{})[preference_key]=url
                return out
            if reprobe:transient_dead.discard(url)
            _rpc_batch_skip("items-dropped",url,what,f"{len(missing)-len(valid)} of {len(missing)} returned no valid result (left for fallback)")
        except Exception as e:
            from public_scan import BudgetExpired
            if isinstance(e, BudgetExpired):
                # A local acquisition allowance says nothing about provider
                # health. Preserve accepted items for the current caller and
                # leave this method available to a later source allowance.
                return out
            from urllib.error import HTTPError, URLError
            transient = (isinstance(e, TimeoutError)
                or isinstance(e, URLError) and isinstance(e.reason, TimeoutError)
                or isinstance(e, HTTPError) and (e.code == 429 or 500 <= e.code <= 599))
            dead.add(url)
            if transient:transient_dead.add(url)
            else:transient_dead.discard(url)
            if active_sid is not None:attempted_sources.add(active_sid)
            _rpc_batch_skip("error",url,what,type(e).__name__)
        finally:
            stats["seconds"] += time.monotonic()-started
    return out

# --offline hard kill-switch: every HTTP/RPC path in this file funnels
# through get()/rpc()/rpc_batch(), so rebinding them guarantees no code path
# (including a future one) can crawl during an offline rebuild — sections that
# would have fetched are also explicitly gated below to reuse prior state
# instead. rpc_batch() opens its own sockets rather than going through rpc(),
# so it is defined ABOVE this switch and rebound here too; a batch helper added
# below this line would silently escape the gate.
if OFFLINE:
    def _no_net(*a, **k):
        raise RuntimeError("--offline: network access is disabled")
    get = rpc = rpc_batch = _no_net

_block_ts_cache = {}
def _fmt_ts(hex_ts):
    return datetime.fromtimestamp(int(hex_ts, 16), tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S.000000Z")

def block_ts_prefetch(bns):
    """Warm _block_ts_cache for many blocks with batched eth_getBlockByNumber.
    This is the hot path: shaping a log costs one block timestamp, and a busy
    24h window carries hundreds of logs — sequentially that was minutes of pure
    round-trip latency (profiled at 464s for the cognition leg alone).
    Best-effort by construction: whatever a batch does not return is simply left
    uncached and block_ts() fetches it singly, so the result is identical either
    way."""
    todo = sorted({b for b in bns if b not in _block_ts_cache})
    # Two headers per batch: this bounded shape succeeds on the existing public
    # provider while larger header bodies have failed. Availability is scoped
    # by method so a header failure cannot disable working log batches.
    for n in range(0, len(todo), 2):
        chunk = todo[n:n + 2]
        got = rpc_batch([("eth_getBlockByNumber", [hex(b), False]) for b in chunk])
        for idx, b in enumerate(chunk):
            blk = got.get(idx)
            if blk and blk.get("timestamp"):
                _block_ts_cache[b] = _fmt_ts(blk["timestamp"])
        if n + 2 < len(todo):
            _network_sleep(0.1)     # unchanged pacing courtesy between groups

def block_ts(bn):
    if bn not in _block_ts_cache:
        b = rpc("eth_getBlockByNumber", [hex(bn), False])
        _block_ts_cache[bn] = _fmt_ts(b["timestamp"])
    return _block_ts_cache[bn]

# --- eth_getLogs cross-check cursors (perf, 2026-08-31) ---
# The trailing cross-check legs used to rescan a fixed 43,200-block (~24h)
# window EVERY run. At 4 runs/hour that re-downloads and re-shapes the same
# logs ~96 times each, and the shaping cost is one eth_getBlockByNumber per
# log (block_ts) — measured as the dominant cost of the whole refresh.
# A block that a PREVIOUS run already scanned with eth_getLogs and merged is
# proven against the independent chain source; rescanning it proves nothing
# new. So each leg banks the highest block it has scanned, in STATE (committed
# in day_rates.json, so it survives runners), and resumes from there minus a
# deliberate overlap.
# The overlap is NOT a reorg allowance in the usual sense (Base reorgs are
# 1-2 blocks); it is slack for an RPC node that was itself lagging when the
# earlier scan ran. 3,600 blocks (~2h) still re-verifies every block ~8 times
# at 4 runs/hour, versus 96 — completeness is unchanged, cost is not.
# A missing/zero cursor falls back to the original full 24h window, so a fresh
# runner or a wiped STATE degrades to the old behaviour, never to less.
XCHECK_WINDOW = 43200            # ~24h of 2s Base blocks — the fallback window
XCHECK_OVERLAP = 3600            # ~2h re-verified every run on top of the cursor
# A6 (2026-09-15): eth_getLogs span per call. mainnet.base.org (first endpoint)
# refuses anything over 2,000 blocks; the old 9,000 start cost every leg three
# refused rounds (9000 → 4500 → 2250) before the first call that could succeed,
# each round walking all three endpoints with retry sleeps — measured as ~30 s
# per cross-check while fetching 0 rows. Start under the cap; a refusal still
# halves and is remembered for the rest of the run (LOGS_CHUNK is mutable).
LOGS_CHUNK = [2000]
XCHECK_WARN_S = 20               # soft warning only — never a hard fail
STATE.setdefault("xcheck", {})

def xcheck_from(name, default_start):
    """Resume block for cross-check leg `name` = the LATER of (a) the banked
    cursor rewound by XCHECK_OVERLAP and (b) default_start, the original fixed
    window. Later, not earlier: everything below the cursor is already proven
    by a prior eth_getLogs scan, so starting there scans strictly less work for
    the same coverage. With no cursor this returns default_start unchanged."""
    cur = STATE["xcheck"].get(name) or 0
    return max(default_start, cur - XCHECK_OVERLAP if cur else 0, 1)

def xcheck_done(name, blk):
    """Bank a completed scan. Monotonic: a leg that scanned less than a
    previous run (e.g. a to_block cap) must not move the cursor backwards."""
    if blk:
        # Only completed fallback calls set this proof; partial scans raise
        # before their callers can bank a head cursor.
        proof = globals().get("_RPC_LAST_THROUGH")
        if proof is not None:
            blk = min(int(blk),proof)
        STATE["xcheck"][name] = max(STATE["xcheck"].get(name) or 0, int(blk))

_PUBLIC_SCANNER = None
_TREASURY_OUT_PROOF = None

_RPC_LAST_THROUGH = None
_LAST_GOOD_SECTION_CLOCKS = {}

def _shape_rpc_transfers(logs):
    block_ts_prefetch(int(lg["blockNumber"], 16) for lg in logs)
    items = []
    for lg in logs:
        bn = int(lg["blockNumber"], 16)
        items.append({"timestamp": block_ts(bn),
                      "transaction_hash": lg["transactionHash"],
                      "log_index": int(lg["logIndex"], 16),
                      "block_number": bn,
                      "from": {"hash": "0x" + lg["topics"][1][-40:]},
                      "to": {"hash": "0x" + lg["topics"][2][-40:]},
                      "token": {"address_hash": lg["address"].lower()},
                      "total": {"value": str(int(lg["data"], 16)), "decimals": None}})
    items.sort(key=lambda i: i["timestamp"], reverse=True)
    return items


def _valid_log_subrange(call, logs):
    """Authenticate each response against its own requested filter and range."""
    import re
    try:
        method,params=call
        if method!='eth_getLogs' or not isinstance(logs,list):return False
        filt=params[0];lo=int(filt['fromBlock'],16);hi=int(filt['toBlock'],16)
        addresses=filt['address'] if isinstance(filt['address'],list) else [filt['address']]
        addresses={a.lower() for a in addresses};topics=filt['topics'];seen=set()
        for log in logs:
            if not isinstance(log,dict):return False
            actual=log.get('topics')
            if (not isinstance(actual,list) or len(actual)!=3
                    or any(not isinstance(t,str) or not re.fullmatch(r'0x[0-9a-fA-F]{64}',t) for t in actual)
                    or not isinstance(log.get('address'),str) or not re.fullmatch(r'0x[0-9a-fA-F]{40}',log['address'])
                    or not isinstance(log.get('transactionHash'),str) or not re.fullmatch(r'0x[0-9a-fA-F]{64}',log['transactionHash'])
                    or any(not isinstance(log.get(k),str) or not re.fullmatch(r'0x[0-9a-fA-F]+',log[k]) for k in ('blockNumber','logIndex','data'))
                    or ('removed' in log and (not isinstance(log['removed'],bool) or log['removed']))
                    or log['address'].lower() not in addresses
                    or not lo<=int(log['blockNumber'],16)<=hi
                    or any(t is not None and actual[index].lower()!=t.lower() for index,t in enumerate(topics))):return False
            identity=(log['transactionHash'].lower(),int(log['logIndex'],16))
            if identity in seen:return False
            seen.add(identity)
        return True
    except (KeyError,TypeError,ValueError,IndexError):
        return False


_PUBLIC_FAST_HEAD = [None]

def _fast_publicnode_logs(method, params):
    """A finalized, scoped direct range; the existing 100-block path is fallback."""
    if OFFLINE:
        raise RuntimeError("network access is disabled in offline mode")
    url = "https://base-rpc.publicnode.com"
    def request(rpc_method, rpc_params):
        _RPC_CALLS[0] += 1
        payload = json.dumps({"jsonrpc":"2.0","id":1,"method":rpc_method,"params":rpc_params}).encode()
        req = urllib.request.Request(url, data=payload,
            headers={"Content-Type":"application/json","User-Agent":"Mozilla/5.0 (skill-payout-dashboard/1.0; polite crawler)"})
        with urllib.request.urlopen(req, timeout=_network_timeout(15)) as response:
            envelope = json.load(response)
        if (not isinstance(envelope,dict) or envelope.get("jsonrpc")!="2.0"
                or type(envelope.get("id")) is not int or envelope["id"]!=1
                or ("result" in envelope)==("error" in envelope)
                or envelope.get("error") or envelope.get("result") is None):
            raise RuntimeError("invalid fast RPC response")
        return envelope["result"]
    hi = int(params[0]["toBlock"],16)
    # Later legs can run minutes after the first one. Requalify this provider's
    # head once when the requested range outgrows the cached finalized head;
    # otherwise a healthy provider is bypassed for every new tail range.
    if _PUBLIC_FAST_HEAD[0] is None or hi > _PUBLIC_FAST_HEAD[0]-30:
        _PUBLIC_FAST_HEAD[0] = int(request("eth_blockNumber", []),16)
    if hi > _PUBLIC_FAST_HEAD[0]-30:
        raise RuntimeError("fast RPC has not finalized requested range")
    return request(method, params)


_PUBLIC_FAST_SCAN = _fast_publicnode_logs


def _bounded_scan_rpc(method, params):
    """Keep the original range atomic; public providers get bounded subranges."""
    if method!='eth_getLogs':return rpc(method,params)
    filt=params[0];lo=int(filt['fromBlock'],16);hi=int(filt['toBlock'],16)
    if not 0<=lo<=hi or hi-lo+1>2000:
        from public_scan import ScanInvalid
        raise ScanInvalid('invalid bounded public log range')
    if hi-lo+1<=100:
        return rpc(method,params,validate_result=_valid_log_subrange)
    fast = globals().get("_PUBLIC_FAST_SCAN")
    if fast is not None:
        try:
            logs = fast(method,params)
            if _valid_log_subrange((method,params),logs):
                return logs
        except Exception as error:
            from public_scan import BudgetExpired
            if isinstance(error,BudgetExpired):
                raise
    calls=[('eth_getLogs',[dict(filt,fromBlock=hex(start),toBlock=hex(min(start+99,hi)))])
           for start in range(lo,hi+1,100)]
    combined=[]
    # Existing public dRPC accepted two scoped calls; larger bodies returned
    # server errors in qualification. Keep this conservative and bounded.
    for offset in range(0,len(calls),2):
        group=calls[offset:offset+2]
        got=rpc_batch(group,validate_result=_valid_log_subrange)
        for index,call in enumerate(group):
            value=got.get(index)
            if value is None:
                value=rpc(*call,validate_result=_valid_log_subrange)
            if not _valid_log_subrange(call,value):
                from public_scan import ScanInvalid
                raise ScanInvalid('invalid scoped public log response')
            combined.extend(value)
    identities=[(row['transactionHash'].lower(),int(row['logIndex'],16)) for row in combined]
    if len(set(identities))!=len(identities):
        from public_scan import ScanInvalid
        raise ScanInvalid('duplicate scoped public log identity')
    return combined


def _public_leg(wallet,direction,token_addrs):
    """Declare a required source before bootstrap; failed head cannot look healthy."""
    global _PUBLIC_SCANNER
    from public_scan import PublicScanner,ActiveScanClock,descriptor,scan_id
    if _PUBLIC_SCANNER is None:
        _PUBLIC_SCANNER = PublicScanner(os.path.join(HERE,"pending_scans"),_bounded_scan_rpc,
                                       _shape_rpc_transfers,RpcRangeError,budget_seconds=360,clock=ActiveScanClock(),leg_budget_seconds=360/7,
                                       ordinary_remaining=lambda: (_NETWORK_DEADLINE if _NETWORK_DEADLINE is not None else _BUILD_STARTED+540)-time.monotonic())
    if _PUBLIC_SCANNER.deadline is None:
        _PUBLIC_SCANNER.deadline = _PUBLIC_SCANNER.clock() + _PUBLIC_SCANNER.budget_seconds
    desc = descriptor(wallet,direction,token_addrs)
    sid = scan_id(desc)
    _PUBLIC_SCANNER.last[sid] = {"descriptor":desc,"complete":False}
    aliases = {globals().get("WALLET"):"treasury",globals().get("COLLECTOR"):"cognition",globals().get("SINK"):"sink",globals().get("COUPON_WALLET"):"coupon"}
    _PUBLIC_SCANNER.declare(sid,aliases.get(wallet,"source") + ("_out" if direction=="from" else "_in"))
    globals()["_PUBLIC_LEG_SID"] = sid


def _scan_rpc(method,params):
    with _PUBLIC_SCANNER.acquisition(globals()["_PUBLIC_LEG_SID"]):
        return rpc(method,params)


def rpc_transfer_fallback(wallet, direction, token_addrs, from_block, to_block=None, skip_keys=None, completed_rows=None):
    """Complete finalized leg only. Pending rows are banked separately."""
    global _PUBLIC_SCANNER, _RPC_LAST_THROUGH
    from public_scan import PublicScanner, descriptor, scan_id, BudgetExpired, ScanIncomplete, ScanInvalid
    _public_leg(wallet,direction,token_addrs)
    sid = scan_id(descriptor(wallet,direction,token_addrs))
    with _PUBLIC_SCANNER.acquisition(sid):
        try:
            head = int(_scan_rpc("eth_blockNumber", []),16)
        except BudgetExpired:
            raise ScanIncomplete("bounded scan incomplete; last saved cache retained") from None
        final_target = min(head-30,to_block) if to_block is not None else head-30
        try:
            items = _PUBLIC_SCANNER.scan(wallet,direction,token_addrs,from_block,final_target+30,
                                         chunk=LOGS_CHUNK[0],
                                         completed_rows=completed_rows)
        except ScanInvalid:
            globals()["_RPC_SCAN_INVALID"] = True
            raise
        sid = scan_id(descriptor(wallet,direction,token_addrs))
        _RPC_LAST_THROUGH = _PUBLIC_SCANNER.last[sid]["through"]
        return [i for i in items if skip_keys is None or key(i) not in skip_keys]

# --- incremental fetch: newest pages until we overlap the cache. If the page
# cap is hit before overlap, the cache is NOT updated (a silent gap would
# become permanent and invisible) — the run renders from the last good cache.
# Caches are monthly shard dirs of slimmed rows (see shards.py) so no file
# can ever approach GitHub's 100 MB limit again.
def refresh_cache(base_url, dir_path, pages=100, wallet=WALLET, token_addrs=None,
                  from_block=0, to_block=None, completed_rows=None):
    """wallet/token_addrs/from_block/to_block parameterise the eth_getLogs legs
    so a SECOND wallet (the coupon distributor) reuses this pacing/retry/dedup
    path instead of forking it. from_block is the floor the log legs resume
    from when the cache has no block to resume from (a first backfill);
    to_block caps them below head. Defaults reproduce the treasury behaviour."""
    capture = {"completed_rows": completed_rows} if completed_rows else {}
    token_addrs = token_addrs or [t["addr"] for t in TOKENS.values()]
    shards.migrate_legacy(dir_path)
    old = shards.load(dir_path)
    seen = {key(i) for i in old}
    newest = old[0]["timestamp"] if old else "2026-04-01"
    items, params, overlapped = [], "", False
    finalized_through = None
    try:
        for _ in range(pages):
            d = get(base_url + params)
            b = d.get("items", [])
            if not b or not d.get("next_page_params") or (old and b[-1]["timestamp"] < newest):
                items += b
                overlapped = True
                break
            items += b
            params = "&" + "&".join(f"{k}={v}" for k, v in d["next_page_params"].items())
            _network_sleep(0.1)
    except Exception as e:
        # Blockscout v2 down — refetch the gap straight from the chain. Real
        # log indexes keep keys compatible, so dedup against the cache is safe.
        print(f"v2 crawl failed for {dir_path} ({e}) — trying eth_getLogs fallback")
        newest_blk = max([i.get("block_number", 0) for i in old] + [from_block])
        if not newest_blk:
            print(f"WARNING: no cached block to resume from for {dir_path} — keeping previous cache")
            return old, 0, False
        try:
            direction = "to" if "filter=to" in base_url else "from"
            items = rpc_transfer_fallback(wallet, direction, token_addrs,
                                          newest_blk, to_block, skip_keys=seen, **capture)
            finalized_through = _RPC_LAST_THROUGH
            overlapped = True
            print(f"fallback fetched {len(items)} logs for {dir_path} from block {newest_blk}")
        except Exception as e2:
            print(f"WARNING: fallback also failed for {dir_path} ({e2}) — keeping previous cache")
            return old, 0, False
    if not overlapped:
        print(f"WARNING: page cap hit before overlap for {dir_path} — keeping previous cache")
        return old, 0, False
    # Belt-and-braces cross-check: right after an outage Blockscout can serve
    # from a still-backfilling index (observed 2026-08-20: one 6,665-MOCA
    # transfer absent from v2's pages during recovery — the overlap check
    # banked the hole permanently). Re-verify the trailing ~24h against raw
    # chain logs every run and merge anything the crawl didn't return.
    try:
        got = {key(i) for i in items}
        # Cached blocks only, NOT from_block: this leg re-verifies the trailing
        # ~24h, so with an empty cache there is nothing to re-verify. A first
        # backfill gets its full-range completeness proof from a dedicated,
        # STATE-banked leg instead (see the coupon section) — one scan, once,
        # recorded, rather than an implicit full-history scan on every caller.
        newest_blk = max([i.get("block_number", 0) for i in old] + [0])
        if not newest_blk and not from_block:
            return old, 0, False
        if newest_blk:
            direction = "to" if "filter=to" in base_url else "from"
            # Cursor-resumed window (see xcheck_from): the old fixed 24h window
            # is the floor, so with no cursor this is byte-for-byte the old scan.
            _xname = os.path.basename(dir_path.rstrip(os.sep))
            _xhead = to_block
            _xstart = xcheck_from(_xname, max(newest_blk - XCHECK_WINDOW, from_block, 1))
            xcheck = rpc_transfer_fallback(wallet, direction, token_addrs,
                                           _xstart, _xhead, skip_keys=got | seen, **capture)
            # skip_keys already dropped these; the filter stays as the invariant
            # (and keeps the leg correct if skip_keys is ever removed).
            extra = [i for i in xcheck if key(i) not in got and key(i) not in seen]
            if extra:
                print(f"cross-check recovered {len(extra)} transfer(s) missing from the crawl for {dir_path}")
            items += extra
            # Bank ONLY after the scan returned and its extras were merged into
            # `items` — an exception above leaves the cursor where it was, so
            # the next run rescans rather than banking an unverified range.
            finalized_through = _RPC_LAST_THROUGH
            xcheck_done(_xname, finalized_through)
    except Exception as e:
        print(f"log cross-check incomplete for {dir_path}: {e}")
        return old, 0, False
    # Promote only records covered by a completed finalized chain proof.
    if finalized_through is not None:
        items = [i for i in items if i.get("block_number", 0) <= finalized_through]
    add, _k = [], set()
    for i in items:
        k = key(i)
        if k not in seen and k not in _k:
            _k.add(k)
            add.append(shards.slim(i))
    full = sorted(add + old, key=lambda i: i["timestamp"], reverse=True)
    if add:
        if dir_path in (os.path.join(HERE,"transfers"),os.path.join(HERE,"transfers_in")):
            _TREASURY_STAGE.append((dir_path,full,{shards.month_of(r) for r in add}))
        elif os.path.basename(dir_path) in ("coupon_out","coupon_in"):
            _COUPON_STAGE.append((dir_path,full,{shards.month_of(r) for r in add}))
        else:
            shards.save(dir_path, full, months={shards.month_of(r) for r in add})
    return full, len(add), True

if OFFLINE:
    # rebuild from the committed shard caches exactly as banked; completeness
    # is whatever the run that banked them reported (a stale-cache rebuild
    # must not fake a clean fetch).
    full = shards.load(os.path.join(HERE, "transfers"))
    full_in = shards.load(os.path.join(HERE, "transfers_in"))
    n_new = n_new_in = 0
    data_complete = bool(PREV["scope"].get("complete", True))
    print(f"OFFLINE: cache {len(full)} out / {len(full_in)} in, complete={data_complete} (carried from prior run)")
else:
    _TREASURY_STAGE = []
    _treasury_old_out = shards.load(os.path.join(HERE,"transfers"))
    _treasury_old_in = shards.load(os.path.join(HERE,"transfers_in"))
    _treasury_old_xcheck = dict(STATE.get("xcheck",{}))
    def remember_outbound(proof, rows):
        global _TREASURY_OUT_PROOF
        _TREASURY_OUT_PROOF = (proof, rows)

    full, n_new, ok_out = refresh_cache(BASE, os.path.join(HERE, "transfers"), completed_rows=remember_outbound)
    full_in, n_new_in, ok_in = refresh_cache(BASE.replace("filter=from", "filter=to"), os.path.join(HERE, "transfers_in"), pages=60)
    data_complete = ok_out and ok_in
    if data_complete:
        for path, staged, months in _TREASURY_STAGE:
            shards.save(path,staged,months=months)
    else:
        # Publication is a coherent last-good finance snapshot until BOTH
        # direction legs complete. Pending rows/cursors remain public facts.
        full,full_in = _treasury_old_out,_treasury_old_in
        n_new=n_new_in=0
        STATE["xcheck"] = _treasury_old_xcheck
    print(f"fetched {n_new} new OUT / {n_new_in} new IN, cache {len(full)} out / {len(full_in)} in, complete={data_complete}")

phase("setup+treasury_crawl")
# --- live rates, decimals + balances per token (validated) ---
# how far a live quote may sit from the latest market close before it is
# treated as stale rather than as a price move (see the blockscout note below)
MARKET_AGREE = 0.06
# first day an implied rate can collide with creator-reward sizes ($0.05 equip)
IMPLIED_NEEDS_MARKET_FROM = "2026-09-14"
try:
    _SEALED = set(json.load(open(os.path.join(HERE, "day_digests.json"))))
except (OSError, ValueError):
    _SEALED = set()
RATE, RATE_SRC, BALANCE, DECIMALS = {}, {}, {}, {}
_RATE_OBSERVED, _BALANCE_OBSERVED = {}, {}
_OBSERVATIONS_STARTED = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
_BALANCE_OBSERVATIONS = None
try:
    with open(os.path.join(HERE,'data.json')) as _price_prior_file:
        _price_prior = json.load(_price_prior_file)
except (OSError,ValueError):
    _price_prior = {}
_PRICE_CAPTURE = price_observations.Capture(TOKENS, _price_prior.get('scope',{}).get('price_observations'))
if OFFLINE:
    # the run that published data.json already validated these — reuse them
    for sym in TOKENS:
        RATE[sym] = PREV["facts"]["rate"][sym]
        RATE_SRC[sym] = PREV["facts"]["rate_src"][sym]
        DECIMALS[sym] = 18          # both tracked tokens are 18-decimals
for sym, t in ([] if OFFLINE else list(TOKENS.items())):
    # band against the last accepted live rate (persisted) so a genuine large
    # price move doesn't permanently pin us to a stale source-code constant.
    anchor = STATE["last_accepted_rate"].get(sym) or t["fallback_rate"]
    RATE[sym], RATE_SRC[sym] = anchor, "last-accepted" if sym in STATE["last_accepted_rate"] else "fallback"
    DECIMALS[sym] = 18
    _bs_price = _PRICE_CAPTURE.begin(sym, 'blockscout')
    try:
        tok = get(f"https://base.blockscout.com/api/v2/tokens/{t['addr']}", price_observation=_bs_price)
        DECIMALS[sym] = int(tok.get("decimals") or 18)
        r = float(tok.get("exchange_rate") or 0)
        # Blockscout's exchange_rate goes STALE and sits on one frozen constant
        # for days (2026-09-01: 0.0077424 for 12+ h while the market traded
        # ~0.00845 — an 8-11% error that moved the published balance ~$3-4K
        # every time the run flipped between this source and DexScreener).
        # A quote is only trusted if it agrees with the most recent market
        # print banked by the previous run (GeckoTerminal daily) within
        # MARKET_AGREE: today's running candle (STATE["market_open"]) when it
        # is today's, else the last CLOSED day — market_rates holds closes
        # only now, and yesterday's close can be 24h+ old.
        _mkt = None
        _mrs = (STATE.get("market_rates") or {}).get(sym) or {}
        _mo = (STATE.get("market_open") or {}).get(sym) or {}
        if _mo.get("d") == utcnow().strftime("%Y-%m-%d") and _mo.get("close"):
            _mkt = _mo["close"]
        elif _mrs:
            _mkt = _mrs[max(_mrs)]
        if _mkt and not (_mkt * (1 - MARKET_AGREE) < r < _mkt * (1 + MARKET_AGREE)):
            _bs_price.finish('rejected', 'market_reference_disagreement')
            print(f"{sym} rate rejected as stale: blockscout {r} vs market close {_mkt}")
            r = 0
        if 0 < r and anchor / 5 < r < anchor * 5:
            RATE[sym], RATE_SRC[sym] = r, "blockscout"
            _bs_price.finish('acquired')
            # re-anchor only after two consecutive in-band quotes, so one bad
            # quote inside the band can't permanently drag the anchor
            pend = STATE.setdefault("pending_rate", {}).get(sym)
            if pend is not None and pend / 2 < r < pend * 2:
                STATE["last_accepted_rate"][sym] = r
            STATE["pending_rate"][sym] = r
        else:
            if _bs_price.row['outcome'] != 'rejected':
                _bs_price.finish('rejected', 'nonpositive_or_anchor_band')
            print(sym, "rate rejected:", r)
            STATE.setdefault("pending_rate", {}).pop(sym, None)
    except Exception as e:
        _bs_price.finish('failed', 'provider_unavailable_or_invalid')
        print(sym, "rate fetch failed, using", RATE_SRC[sym], ":", e)
    if RATE_SRC[sym] not in ("blockscout",):
        # secondary source: DexScreener pair price (same source the internal dashboard uses)
        _dx_price = _PRICE_CAPTURE.begin(sym, 'dexscreener')
        try:
            dx = get(f"https://api.dexscreener.com/latest/dex/tokens/{t['addr']}", price_observation=_dx_price)
            # only pairs where OUR token is the base and the price is sane — DexScreener
            # can list fake/mispriced pools with higher liquidity than the real one
            pairs = [p for p in (dx.get("pairs") or [])
                     if p.get("priceUsd")
                     and (p.get("baseToken", {}).get("address", "").lower() == t["addr"])
                     and anchor / 5 < float(p["priceUsd"]) < anchor * 5]
            if pairs:
                _chosen_pair = sorted(pairs, key=lambda p: -float(p.get("liquidity", {}).get("usd", 0)))[0]
                r2 = float(_chosen_pair["priceUsd"])
                _dx_price.select_pair(next(i for i,p in enumerate(dx.get('pairs') or []) if p is _chosen_pair))
                RATE[sym], RATE_SRC[sym] = r2, "dexscreener"
                _dx_price.finish('acquired')
                STATE["last_accepted_rate"][sym] = r2
            else:
                _dx_price.finish('rejected', 'no_eligible_pair')
        except Exception as e:
            _dx_price.finish('failed', 'provider_unavailable_or_invalid')
            print(sym, "dexscreener fallback failed:", e)
    else:
        _PRICE_CAPTURE.not_queried(sym, 'dexscreener')
    if RATE_SRC[sym] in ("blockscout", "dexscreener"):
        _RATE_OBSERVED[sym] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
phase("rates")
# Capture the actual acquisition selection before a financial last-good
# snapshot may replace RATE below. Evidence is independent of chain coverage.
_PRICE_OBSERVATIONS = (price_observations.offline_envelope(PREV,TOKENS) if OFFLINE
                       else _PRICE_CAPTURE.envelope(RATE,RATE_SRC))
BALANCE = {}
def balance_at(addr, sym, block="latest", holder=WALLET):
    """holder defaults to the treasury; the coupon page passes its own wallet
    so there is ONE balance helper, not a second eth_call path."""
    import re
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [
        {"to": addr, "data": "0x70a08231" + "0" * 24 + holder[2:].lower()}, block]}).encode()
    last_err = None
    for url in RPC_ENDPOINTS:
        try:
            req = urllib.request.Request(url, data=payload,
                headers={"Content-Type": "application/json", "User-Agent": "curl/8.4.0"})
            with urllib.request.urlopen(req, timeout=_network_timeout(30)) as r:
                reply = json.load(r)
            if (isinstance(reply, dict) and reply.get("jsonrpc") == "2.0"
                    and type(reply.get("id")) is int and reply["id"] == 1
                    and "error" not in reply and isinstance(reply.get("result"), str)
                    and re.fullmatch(r"0x[0-9a-fA-F]{64}", reply["result"])):
                return int(reply["result"], 16) / 10 ** DECIMALS[sym]
            last_err = ValueError("invalid token balance response")
        except Exception as e:
            last_err = e
        _network_sleep(1)
    raise last_err

# Reconciliation values the balance AT a pinned block so transfers landing
# after the fetch can't fake a drift signal. The pin is the MINIMUM of the two
# caches' newest blocks — both caches are guaranteed complete up to that block,
# so a transfer landing between the sequential OUT/IN fetches can't skew delta.
_newest_out = max([i.get("block_number", 0) for i in full] + [0])
_newest_in = max([i.get("block_number", 0) for i in full_in] + [0])
RECON_BLOCK = min([b for b in (_newest_out, _newest_in) if b] or [0])
RECON_DEGRADED = set()
BALANCE_RECON = {}
if OFFLINE:
    # balances cannot be re-fetched offline: reuse the previous run's live
    # balance (facts.balance) and its block-pinned reconciliation balance
    # (facts.recon[sym].balance). Both were published, so nothing new enters.
    _prev_recon = PREV["facts"].get("recon") or {}
    for sym in TOKENS:
        BALANCE[sym] = PREV["facts"]["balance"].get(sym)
        _pr = _prev_recon.get(sym)
        BALANCE_RECON[sym] = _pr.get("balance") if _pr else BALANCE[sym]
        if _pr and _pr.get("degraded"):
            RECON_DEGRADED.add(sym)
for sym, t in ([] if OFFLINE else list(TOKENS.items())):
    try:
        BALANCE[sym] = balance_at(t["addr"], sym)
        _BALANCE_OBSERVED[sym] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception as e:
        print(sym, "balance fetch failed:", e)
        BALANCE[sym] = None
    try:
        BALANCE_RECON[sym] = balance_at(t["addr"], sym, hex(RECON_BLOCK)) if RECON_BLOCK else BALANCE[sym]
    except Exception as e:
        print(sym, "recon balance fetch failed, using live:", e)
        BALANCE_RECON[sym] = BALANCE[sym]
        RECON_DEGRADED.add(sym)

# Canonical address casing: fallback rows carry lowercase addresses while
# Blockscout rows are EIP-55 checksummed — aggregation keys on the exact
# string, so map every address to the first mixed-case form seen in cache.
ADDR_CASE = {}
for _i in full + full_in:
    for _h in (_i["from"]["hash"], _i["to"]["hash"]):
        if _h != _h.lower():
            ADDR_CASE.setdefault(_h.lower(), _h)
def canon(addr):
    return ADDR_CASE.get(addr.lower(), addr)

def norm(i, extra_from=False):
    sym = ADDR2SYM.get(i["token"]["address_hash"].lower())
    if not sym:
        return None
    dec = int(i["total"].get("decimals") or DECIMALS[sym])
    r = {"ts": i["timestamp"][:19], "tok": sym, "val": int(i["total"]["value"]) / 10 ** dec,
         "to": canon(i["to"]["hash"]), "tx": i["transaction_hash"], "blk": i.get("block_number", 0),
         "li": i.get("log_index", "")}
    if extra_from:
        r["from"] = canon(i["from"]["hash"])
    return r

rows = sorted(filter(None, (norm(i) for i in full)), key=lambda r: r["ts"], reverse=True)
inflows = sorted(filter(None, (norm(i, True) for i in full_in)), key=lambda r: r["ts"], reverse=True)
excluded_in = len(full_in) - len(inflows)

phase("balances")
# --- market daily closes (era-aware pool OHLCV via GeckoTerminal) ---
# Fetched BEFORE the day-rate oracle because the oracle now uses these closes as
# its second leg: a closed day with no $0.10 invoke cluster is priced by that
# day's market close instead of carrying yesterday's rate forward forever. The
# deviation cross-check that consumes these lives after the oracle (it must only
# score days the oracle priced independently, i.e. day-implied ones).
MARKET_POOLS = {
    "MENTE": [("0xd76d44875716a708dbd55cd8ffc3eb1f94acbce3", "base"),
              ("0x2a5eeea4d91042f779ee6014f4f6fd41f375262d", "quote")],
    "MOCA":  [("0x2a5eeea4d91042f779ee6014f4f6fd41f375262d", "base")],
}
STATE.setdefault("market_rates", {})
STATE.setdefault("market_open", {})
# CLOSED candles only (2026-09-15). Until then mr[day] was written for any
# day absent from market_rates — including today's partial candle at ~00:12
# UTC — and then frozen. Because the refetch trigger was satisfied by that
# partial print for today AND tomorrow, a fetch landed every second day and
# banked D-1 (a true close) + D (a partial): alternating, so a market_rates
# value first committed on its own day D is an open+~12min print (auditors:
# `git log -S` on day_rates.json). Closed days never reprice, so those values
# stand and are stamped below; from MARKET_CLOSED_FROM a day is banked only
# after it closes, and today's running candle lives in STATE["market_open"]
# (overwritten every online run, never banked).
MARKET_CLOSED_FROM = "2026-09-16"
MARKET_OPEN_REFRESH_MIN = 55
STATE["market_rates_note"] = {
    "open12_through": "2026-09-15",
    "note": "values for days through 2026-09-15 were banked by the first fetch after 00:00 UTC of "
            "the day they were first committed; a day first committed on its own date is an "
            "open+~12min print, not a close (alternating days — derive the list with git log -S). "
            f"From {MARKET_CLOSED_FROM} a day is banked only after it closes; today's running candle "
            "is market_open and is never banked."}
try:
    _mkt_today = utcnow().strftime("%Y-%m-%d")
    _mkt_yday = (utcnow() - timedelta(days=1)).strftime("%Y-%m-%d")
    for sym in MARKET_POOLS:
        mr = STATE["market_rates"].setdefault(sym, {})
        # migration (runs offline too): a partial print of TODAY banked by the
        # old code is not a close — move it to market_open (fetched stamp
        # unknown, so the online path refreshes it immediately).
        if _mkt_today in mr:
            _mo_old = STATE["market_open"].get(sym) or {}
            if _mo_old.get("d") != _mkt_today:
                STATE["market_open"][sym] = {"d": _mkt_today, "close": mr[_mkt_today], "fetched": None}
            del mr[_mkt_today]
            print(f"{sym}: market_rates[{_mkt_today}] was today's partial print — moved to market_open")
    # offline: no OHLCV refetch — the oracle's market leg runs on the closes
    # already banked in day_rates.json's market_rates.
    for sym, pools in ([] if OFFLINE else list(MARKET_POOLS.items())):
        mr = STATE["market_rates"][sym]
        mo = STATE["market_open"].get(sym) or {}
        _fetched = mo.get("fetched")
        _open_stale = (mo.get("d") != _mkt_today or not _fetched
                       or (datetime.now(timezone.utc) - datetime.fromisoformat(_fetched.rstrip("Z"))
                           .replace(tzinfo=timezone.utc)).total_seconds() > MARKET_OPEN_REFRESH_MIN * 60)
        # refetch when yesterday's close is not banked yet OR today's running
        # candle is missing/stale. limit=3 is enough for that; 120 only makes
        # sense on a cold market_rates.
        if _mkt_yday not in mr or _open_stale:
            merged = {}
            limit = 120 if len(mr) < 30 else 3
            for pool, side in pools:
                try:
                    dd = get(f"https://api.geckoterminal.com/api/v2/networks/base/pools/{pool}/ohlcv/day?limit={limit}&token={side}")
                    for ts, o, h, l, c, v in dd["data"]["attributes"]["ohlcv_list"]:
                        day = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
                        if day not in merged or v > merged[day][1]:
                            merged[day] = (c, v)
                    _network_sleep(0.5,market=True)
                except Exception as e:
                    print(sym, pool, "ohlcv failed:", e)
            for day, (c, v) in merged.items():
                if not c:
                    continue
                if day < _mkt_today:
                    if day not in mr:
                        mr[day] = round(c, 8)          # closed candle: banked once
                elif day == _mkt_today:
                    STATE["market_open"][sym] = {"d": day, "close": round(c, 8),
                                                 "fetched": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
except Exception as e:
    print("market rate fetch failed:", e)

phase("market_ohlcv")
if not OFFLINE:
    _BALANCE_OBSERVATIONS = {
        "started_iso": _OBSERVATIONS_STARTED,
        "rate": dict(RATE), "rate_src": dict(RATE_SRC), "balance": dict(BALANCE),
        "balance_usd": {s: round(BALANCE[s]*RATE[s],0) if BALANCE.get(s) is not None else None for s in TOKENS},
        "rate_observed_iso": dict(_RATE_OBSERVED), "balance_observed_iso": dict(_BALANCE_OBSERVED)}
    _BALANCE_BASE_COMMIT = subprocess.check_output(["git","rev-parse","HEAD"],cwd=HERE,text=True).strip()
if not OFFLINE and not data_complete:
    with open(os.path.join(HERE,"data.json")) as previous:
        _LAST_GOOD = json.load(previous)
    _FINANCE_NOW = datetime.strptime(_LAST_GOOD["scope"]["generated_iso"],"%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    _BALANCE_OBSERVATIONS["retained_from"] = {"commit": _BALANCE_BASE_COMMIT, "generated_iso": _LAST_GOOD["scope"]["generated_iso"]}
    RATE = dict(_LAST_GOOD["facts"]["rate"])
    RATE_SRC = dict(_LAST_GOOD["facts"]["rate_src"])
    BALANCE = dict(_LAST_GOOD["facts"]["balance"])
    BALANCE_RECON = {sym:r.get("balance") for sym,r in _LAST_GOOD["facts"].get("recon",{}).items()}
# --- day-anchored rate oracle ---
# Persisted day rates are immutable. New (unseen) days are computed walking
# BACKWARD from the most recent day — the live rate is a good anchor at the
# recent end, and each day's $0.10 cluster is searched in raw-token space
# using the nearest already-known later day's implied rate, so history can't
# be mispriced by today's quote and closed days never reprice.
#
# SECOND LEG (added 2026-08-30): invokes stopped on 2026-08-21, so from 08-22 on
# no day had a $0.10 cluster and every later day was priced by carrying 08-21
# forward while MOCA kept moving. A closed day the implied oracle cannot price
# now falls back to that day's MARKET close (STATE["market_rates"], fetched
# above). Provenance is recorded per day in STATE["day_rate_src"] so an auditor
# can tell the two apart; every day already persisted before this change is
# implied by construction and is stamped as such, never rewritten. "Closed days
# never reprice" is unchanged: only days ABSENT from day_rates may be filled.
#
# BAND (revised after QA, 2026-08-30): a market close is no longer banded
# against `ref`, the last rate the backward walk happened to accept — that
# anchor can be 42 days newer than the day being priced (MENTE: 08-25 then
# 07-14), where a flat 5x band admits essentially any print. It is now banded
# against the CALENDAR-NEAREST known day rate, with a tolerance that scales
# with the gap: a 10 %/day compounded drift budget (1.10 ** gap_days), floored
# at one day and capped at the old 5x so the band never gets looser than it
# used to be. 10 %/day is deliberately generous for a liquid pair — it is an
# outlier/broken-print detector, not a volatility model — and it reaches the 5x
# cap at ~17 days. Beyond MARKET_MAX_GAP_DAYS there is no defensible anchor at
# all, so the day is refused outright and stamped "market-unbanded".
# Refusals are RECORDED in day_rate_src ("market-rejected" / "market-unbanded")
# so an auditor can tell a thrown-away close from a day that never had one —
# these stamps sit on days ABSENT from day_rates, and day_rate() only reads src
# for days present in it, so pricing is unaffected.
MARKET_DRIFT_PER_DAY = 0.10      # compounded per calendar day of gap
MARKET_BAND_CAP = 5.0            # never looser than the original flat 5x band
MARKET_MAX_GAP_DAYS = 45         # beyond this, refuse to band at all

def _market_band(day, known):
    """(anchor_day, anchor_rate, gap_days, factor) for the nearest known rate."""
    if not known:
        return None
    dd = datetime.strptime(day, "%Y-%m-%d")
    a = min(known, key=lambda k: (abs((datetime.strptime(k, "%Y-%m-%d") - dd).days), k))
    gap = abs((datetime.strptime(a, "%Y-%m-%d") - dd).days)
    factor = min(MARKET_BAND_CAP, (1 + MARKET_DRIFT_PER_DAY) ** max(gap, 1))
    return a, known[a], gap, factor

MARKET_REFUSED = []              # (sym, day, why, close, anchor_day, anchor_rate, gap)
STATE.setdefault("day_rate_src", {})


def _price_day(d, vals, ref, mkt_close, persisted, today_utc, open_close=None):
    """The one per-day pricing decision, as a pure function so
    tests/test_rate_stale.py can feed it a synthetic 2x cluster.

    -> (kind, rate). kind is one of
       "implied"          history only: d < IMPLIED_NEEDS_MARKET_FROM and a
                          >=5-row $0.10 cluster back-solves a rate
       "market"           the day's close, inside the gap-scaled band
       "market-open"      d == today: today's running candle inside ×1.10 of
                          the calendar-nearest known day
       "market-rejected"  close outside the band (refused, stamped)
       "market-unbanded"  no defensible anchor (refused, stamped)
       "carry-forward"    nothing to price with: pin_rate carries forward
    The implied leg is RETIRED as a pricer from IMPLIED_NEEDS_MARKET_FROM: it
    back-solves from rows the reward engine emits (rows a farmer can shape)
    and cannot tell $0.10@r from $0.05@2r — which is exactly how 2026-09-14
    was priced 2.00x wrong. Market close is the only source for new closed
    days; grid knowledge lives in classify.py as a validator (grid agreement).
    """
    if d == today_utc:
        if open_close:
            mb = _market_band(d, persisted)
            if mb is not None and mb[2] <= MARKET_MAX_GAP_DAYS and \
                    mb[1] / mb[3] < open_close < mb[1] * mb[3]:
                return "market-open", round(open_close, 10)
        return "carry-forward", None
    if d < IMPLIED_NEEDS_MARKET_FROM:
        target = 0.10 / ref
        seed = [v for v in vals if target / 2.5 < v < target * 2.5]
        if len(seed) >= 5:
            return "implied", round(0.10 / statistics.median(seed), 10)
    if not mkt_close:
        return "carry-forward", None
    mb = _market_band(d, persisted)
    if mb is None:
        return "market-unbanded", None
    adj, arate, gap, factor = mb
    if gap > MARKET_MAX_GAP_DAYS:
        return "market-unbanded", None
    if arate / factor < mkt_close < arate * factor:
        return "market", round(mkt_close, 10)
    return "market-rejected", None


for sym in TOKENS:
    persisted = STATE["day_rates"][sym]
    src = STATE["day_rate_src"].setdefault(sym, {})
    for d in persisted:
        src.setdefault(d, "implied")
    by_day = defaultdict(list)
    for r in rows:
        if r["tok"] == sym:
            by_day[r["ts"][:10]].append(r["val"])
    ref = RATE[sym]
    today_utc = utcnow().strftime("%Y-%m-%d")
    mkt = STATE["market_rates"].get(sym) or {}
    # Self-heal: an implied rate on/after IMPLIED_NEEDS_MARKET_FROM that
    # disagrees with its day's market close is the $0.05-equip collision (see
    # below), not a price. While the day is UNSEALED it is dropped and
    # re-derived; sealed days stay final (digests.enforce would hard-fail).
    for d in [k for k, v in persisted.items()
              if k >= IMPLIED_NEEDS_MARKET_FROM and k not in _SEALED
              and src.get(k) == "implied" and mkt.get(k)
              and abs(v / mkt[k] - 1) > MARKET_AGREE]:
        print(f"DATA-QUALITY: {sym} {d} unsealed implied rate {persisted[d]} "
              f"disagrees with market close {mkt[d]} — dropped, re-deriving")
        del persisted[d]
        src.pop(d, None)
    # The open-day rate is RECOMPUTED every run from today's running market
    # candle (STATE["market_open"], §2.3) — never carried from a previous
    # run's implied leg. This subsumes the hotfix's open-day drop: an entry
    # that has no agreeing market print simply is not produced.
    STATE.setdefault("open_day_rate", {}).pop(sym, None)
    _mo = STATE["market_open"].get(sym) or {}
    _open_close = _mo.get("close") if _mo.get("d") == today_utc else None
    # days to decide: every day with rows, plus today (the open-day rule
    # needs no rows to stamp its provenance) — newest first so the implied
    # history leg keeps its backward-walk anchor
    for d in sorted(set(by_day) | {today_utc}, reverse=True):
        if d in persisted:
            ref = persisted[d]
            continue
        m = (STATE["market_rates"].get(sym) or {}).get(d)
        kind, rate = _price_day(d, by_day.get(d, []), ref, m, persisted, today_utc, _open_close)
        if kind == "implied":
            persisted[d] = rate
            src[d] = "implied"
            ref = rate
        elif kind == "market":
            persisted[d] = rate
            src[d] = "market"
            ref = rate
        elif kind == "market-open":
            STATE["open_day_rate"][sym] = {"d": d, "rate": rate}
            src[d] = "market-open"
        elif kind in ("market-rejected", "market-unbanded"):
            mb = _market_band(d, persisted)
            MARKET_REFUSED.append((sym, d, kind, m) + ((mb[0], mb[1], mb[2]) if mb else (None, None, None)))
            src[d] = kind
        else:
            # carry-forward: pin_rate prices the day off the nearest known
            # day. Stamped on the (absent-from-day_rates) day so the count is
            # public — but never OVER a refusal stamp, which is audit info.
            if src.get(d) not in ("market-rejected", "market-unbanded"):
                src[d] = "carry-forward"
            if d != today_utc and d >= IMPLIED_NEEDS_MARKET_FROM:
                print(f"DATA-QUALITY: {sym} {d} has no market close — carry-forward pricing "
                      f"(implied leg retired from {IMPLIED_NEEDS_MARKET_FROM})")

# One greppable line per refusal plus a count — a rejection cascade must not
# scroll past unnoticed (it silently reverts days to carry-forward pricing,
# which is exactly what the market leg exists to eliminate).
for sym, d, why, m, adj, arate, gap in MARKET_REFUSED:
    print(f"DATA-QUALITY: {sym} {d} {why}: close={m} anchor={adj} rate={arate} gap={gap}d")
if MARKET_REFUSED:
    print(f"DATA-QUALITY: {len(MARKET_REFUSED)} market close(s) refused "
          f"({sum(1 for x in MARKET_REFUSED if x[2] == 'market-rejected')} out-of-band, "
          f"{sum(1 for x in MARKET_REFUSED if x[2] == 'market-unbanded')} unbandable) — "
          f"those days fall back to carry-forward pricing")
STATE["market_refused"] = [{"sym": s, "day": d, "why": w, "close": m,
                            "anchor_day": adj, "anchor_rate": arate, "gap_days": g}
                           for s, d, w, m, adj, arate, g in MARKET_REFUSED]

# day_rates and day_rate_src must not drift apart: every priced day carries a
# provenance stamp. (src also holds refusal stamps for days NOT in day_rates,
# so the invariant is one-directional.)
for _s in TOKENS:
    _missing = set(STATE["day_rates"][_s]) - set(STATE["day_rate_src"].get(_s, {}))
    _require(not _missing, f"{_s}: day_rates days without a day_rate_src stamp: {sorted(_missing)[:5]}")

# ---- pricing provenance (public summary) ----
# Surfacing only: per-token COUNTS by source value of STATE["day_rate_src"].
# The per-day map itself is not embedded in data.json — the full ledger is
# persisted in day_rates.json, which is published. The restatement figure is a
# one-time historical note (git d75e9bd, "+$2,587 / +4.98%"), hard-stamped with
# its date, never recomputed. Counts are DYNAMIC: the market-filled count grows
# with every closed day after the 2026-08-21 cutoff, so nothing here is pinned.
PRICING_RESTATEMENT_USD = 2587
PRICING_RESTATEMENT_DATE = "2026-08-30"
pricing_provenance = {"by_token": {}, "implied": 0, "market": 0, "refused": 0,
                      "carry_forward": 0, "market_open": 0,
                      "restatement_usd": PRICING_RESTATEMENT_USD,
                      "restatement_date": PRICING_RESTATEMENT_DATE}
for _s in TOKENS:
    _counts = dict(Counter((STATE["day_rate_src"].get(_s) or {}).values()))
    pricing_provenance["by_token"][_s] = _counts
    pricing_provenance["implied"] += _counts.get("implied", 0)
    pricing_provenance["market"] += _counts.get("market", 0)
    pricing_provenance["refused"] += (_counts.get("market-rejected", 0)
                                      + _counts.get("market-unbanded", 0))
    pricing_provenance["carry_forward"] += _counts.get("carry-forward", 0)
    pricing_provenance["market_open"] += _counts.get("market-open", 0)
# Build-time assertion: the published summary must equal a direct len-by-value
# recount of day_rate_src — a summary that drifts from the stamps it claims to
# summarise is worse than no summary.
for _s in TOKENS:
    _direct = Counter((STATE["day_rate_src"].get(_s) or {}).values())
    _require(pricing_provenance["by_token"][_s] == dict(_direct),
             f"{_s}: pricing_provenance drifted from day_rate_src")
    _require(sum(pricing_provenance["by_token"][_s].values()) == len(STATE["day_rate_src"].get(_s) or {}),
             f"{_s}: pricing_provenance count != number of stamped days")
_require((pricing_provenance["implied"] + pricing_provenance["market"]
        + pricing_provenance["refused"] + pricing_provenance["carry_forward"]
        + pricing_provenance["market_open"]) == sum(
            sum(c.values()) for c in pricing_provenance["by_token"].values()),
         "pricing_provenance totals do not cover every day_rate_src value")

def day_rate(sym, ts):
    """Return (rate, source) for a timestamp."""
    d, dr = ts[:10], STATE["day_rates"][sym]
    if d in dr:
        return dr[d], ("day-market" if (STATE.get("day_rate_src", {}).get(sym) or {}).get(d) == "market"
                       else "day-implied")
    od = STATE.get("open_day_rate", {}).get(sym)
    if od and od["d"] == d: return od["rate"], "day-market (open)"
    prior = [k for k in sorted(dr) if k <= d]
    later = [k for k in sorted(dr) if k > d]
    if prior: return dr[prior[-1]], "carry-forward"
    if later: return dr[later[0]], "carry-back"
    return RATE[sym], "live"

for r in rows:
    r["rate"], r["rsrc"] = day_rate(r["tok"], r["ts"])
    r["usd"] = r["val"] * r["rate"]
    # classify HERE (not in Layer 2) so facts_window's economy/ops split can
    # see r["cat"] — adversary-caught ordering bug in council loop 3
    r["cat"], r["fine"], _ = classify_usd(r["usd"], r["ts"])
    r["grp"] = group_for(r["cat"], r["fine"])
for f in inflows:
    f["rate"], f["rsrc"] = day_rate(f["tok"], f["ts"])
    f["usd"] = f["val"] * f["rate"]

# --- market-price cross-check ---
# Validates the day-IMPLIED payout oracle against external market data. MENTE:
# USDC/MENTE Uniswap pool while it carried the volume, then the MOCA/MENTE
# Aerodrome pool (quote side). MOCA: MOCA/USDC Aerodrome pool. The closes
# themselves were fetched above (the oracle's market leg needs them first).
# Only day-implied days are scored: a market-filled day IS the market close, so
# scoring it would report a fake 0% deviation and inflate the agreement stats.
market_summary = {}
try:
    for sym, pools in MARKET_POOLS.items():
        mr = STATE["market_rates"].get(sym) or {}
        src = STATE["day_rate_src"].get(sym) or {}
        devs = []
        for day, r in STATE["day_rates"][sym].items():
            m = mr.get(day)
            if m and src.get(day, "implied") == "implied":
                devs.append(abs(r - m) / m * 100)
        if devs:
            devs.sort()
            market_summary[sym] = {"n": len(devs), "within15": sum(1 for x in devs if x <= 15),
                                   "median_dev": round(devs[len(devs)//2], 1),
                                   "max_dev": round(max(devs), 1)}
except Exception as e:
    print("market cross-check failed:", e)

phase("rate_oracle")
# --- cognition consumption (collector wallet inbound = minds spending MENTE) ---
COLLECTOR = "0xd85096fAeC1aC03075667B4C1a1661F5623Bf111"
COG_DIR = os.path.join(HERE, "cognition_in")
shards.migrate_legacy(COG_DIR, ts_key="ts", do_slim=False)
cognition = None
if os.path.isdir(COG_DIR):
    cog = shards.load(COG_DIR, ts_key="ts")
    # incremental top-up: newest pages until overlap (same banking pattern)
    # Highest block this leg's eth_getLogs scan reached, banked by the caller
    # only after the rows are saved (a banked cursor over unsaved rows would
    # freeze a hole).
    _cog_scanned = [0]
    if not OFFLINE:
        _public_leg(COLLECTOR,"to",[TOKENS["MENTE"]["addr"]])
    def _cog_fallback(seen_c, newest_c):
        # cog rows carry no block number — estimate the resume block from the
        # newest cached timestamp (Base ≈ 2s blocks) minus a 24h safety margin
        # (also re-verifies the trailing day against a possibly hole-y v2
        # index); dedup by tx:log_index absorbs the overlap.
        # This is by far the heaviest cross-check (~500 MENTE transfers/day into
        # the collector), so it gets the same cursor resume + skip_keys as the
        # transfer legs: the window below is the floor, never the ceiling.
        _public_leg(COLLECTOR,"to",[TOKENS["MENTE"]["addr"]])
        latest_blk = int(_scan_rpc("eth_blockNumber", []), 16)
        age_s = (datetime.now(timezone.utc)
                 - datetime.fromisoformat(newest_c).replace(tzinfo=timezone.utc)).total_seconds()
        from_blk = max(1, latest_blk - int(age_s / 2) - XCHECK_WINDOW)
        from_blk = xcheck_from("cognition_in", from_blk)
        items = rpc_transfer_fallback(COLLECTOR, "to", [TOKENS["MENTE"]["addr"]], from_blk,
                                      skip_keys=seen_c)
        _cog_scanned[0] = latest_blk
        return [{"ts": i["timestamp"][:19], "val": int(i["total"]["value"]) / 10 ** DECIMALS["MENTE"],
                 "from": canon(i["from"]["hash"]), "tx": i["transaction_hash"],
                 "log_index": i["log_index"], "transaction_hash": i["transaction_hash"]}
                for i in items
                if i["transaction_hash"] + ":" + str(i["log_index"]) not in seen_c]
    try:
        seen_c = {i["transaction_hash"] + ":" + str(i["log_index"]) for i in cog}
        newest_c = cog[0]["ts"] if cog else "2026-04-01"
        params, got_c = "", []
        _cog_v2_blocks = {}
        for _ in range(40):
            dd = get(f"https://base.blockscout.com/api/v2/addresses/{COLLECTOR}/token-transfers?filter=to" + params)
            b = dd.get("items", [])
            _cog_v2_blocks.update({(i["transaction_hash"],i.get("log_index",0)):i.get("block_number",0) for i in b})
            stop = not b or not dd.get("next_page_params") or (cog and b[-1]["timestamp"][:19] < newest_c)
            got_c += [{"ts": i["timestamp"][:19], "val": int(i["total"]["value"]) / 10 ** int(i["total"].get("decimals") or DECIMALS["MENTE"]),
                       "from": i["from"]["hash"], "tx": i["transaction_hash"],
                       "log_index": i["log_index"], "transaction_hash": i["transaction_hash"]}
                      for i in b if i["token"].get("address_hash", "").lower() == TOKENS["MENTE"]["addr"]
                      and i["transaction_hash"] + ":" + str(i["log_index"]) not in seen_c]
            if stop: break
            params = "&" + "&".join(f"{k}={v}" for k, v in dd["next_page_params"].items())
            _network_sleep(0.1)
        # cross-check the trailing day against raw chain logs (v2 recovery holes)
        try:
            _seen_now = seen_c | {c["transaction_hash"] + ":" + str(c["log_index"]) for c in got_c}
            _extra = _cog_fallback(_seen_now, newest_c) if cog else []
            got_c = [c for c in got_c if _cog_scanned[0] and _cog_v2_blocks.get((c["transaction_hash"],c["log_index"]),0) <= _RPC_LAST_THROUGH]
            if _extra:
                print(f"cognition cross-check recovered {len(_extra)} row(s) missing from v2")
                got_c += _extra
        except Exception as e:
            print("cognition log cross-check incomplete; retaining saved rows:", e)
            got_c = []
        if got_c:
            cog = sorted(got_c + cog, key=lambda i: i["ts"], reverse=True)
            shards.save(COG_DIR, cog, months={shards.month_of(c, "ts") for c in got_c}, ts_key="ts")
        # rows are on disk (or there were none) — only now is the scanned range
        # safe to bank as proven.
        xcheck_done("cognition_in", _cog_scanned[0])
    except Exception as e:
        print("cognition v2 fetch failed:", e, "— trying eth_getLogs fallback")
        try:
            got_c = _cog_fallback(seen_c, newest_c) if cog else []
            if got_c:
                cog = sorted(got_c + cog, key=lambda i: i["ts"], reverse=True)
                shards.save(COG_DIR, cog, months={shards.month_of(c, "ts") for c in got_c}, ts_key="ts")
            xcheck_done("cognition_in", _cog_scanned[0])
            print(f"cognition fallback added {len(got_c)} rows")
        except Exception as e2:
            print("cognition fallback failed (using cache):", e2)
    # exclude non-mind flows into the collector (e.g. from the treasury itself)
    treasury_l = WALLET.lower()
    _payout_recips = {r["to"].lower() for r in rows}
    spends = [c for c in cog if c["from"].lower() != treasury_l and c["from"].lower() in _payout_recips]
    _now = utcnow()
    _c7 = (_now - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S")
    _c24 = (_now - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S")
    from market_valuation import value_consumption, POLICY_ID as MARKET_DAY_POLICY
    _cog_prices = STATE.get("market_rates", {}).get("MENTE", {})
    # A delayed financial cutoff is not permission to create a new historical
    # estimate. Offline reconstruction alone replays the original report clock.
    _cog_valuation_now = _PINNED_NOW if OFFLINE else datetime.now(timezone.utc)
    _cog_all = value_consumption(spends, _cog_prices, _cog_valuation_now)
    _cog_week = value_consumption([c for c in spends if c["ts"] > _c7], _cog_prices, _cog_valuation_now)
    cog_daily = {}
    for c in spends:
        d0 = c["ts"][:10]
        e = cog_daily.setdefault(d0, {"n": 0, "mente": 0.0, "minds": set()})
        e["n"] += 1; e["mente"] += c["val"]; e["minds"].add(c["from"].lower())
    # (the per-wallet "who pays for cognition" split was removed 2026-09-15 —
    # Po rule 5: no paid-vs-free source-of-cognition reasoning anywhere)
    cognition = {"total_n": len(spends), "total_mente": round(sum(c["val"] for c in spends), 0),
                 "total_usd": _cog_all["usd"],
                 "usd_7d": _cog_week["usd"],
                 "valuation": {"policy_id": MARKET_DAY_POLICY, "purpose": "historical_market_value",
                               "source": "market_rates.MENTE", "history_note": STATE.get("market_rates_note"),
                               "all": _cog_all, "week": _cog_week},
                 "n_24h": sum(1 for c in spends if c["ts"] > _c24),
                 "minds_all": len({c["from"].lower() for c in spends}),
                 "minds_7d": len({c["from"].lower() for c in spends if c["ts"] > _c7}),
                 "range_from": spends[-1]["ts"][:10] if spends else None,
                 "crawl_complete": bool(spends) and spends[-1]["ts"][:10] <= "2026-04-30",
                 "daily": [{"d": d0, "n": v["n"], "mente": round(v["mente"], 1), "minds": len(v["minds"])}
                           for d0, v in sorted(cog_daily.items())[-30:]]}

if not OFFLINE and os.path.isdir(COG_DIR) and (not data_complete or not _cog_scanned[0]):
    with open(os.path.join(HERE,"data.json")) as previous:
        _saved_cognition = json.load(previous)
        cognition = _saved_cognition.get("facts",{}).get("cognition")
        _LAST_GOOD_SECTION_CLOCKS["cognition"] = _saved_cognition["scope"]["generated_iso"]

phase("cognition")
# --- Generation-1 economy: the SWARM era (closed history, computed from
# swarm_era.json + CoinGecko daily prices; both files are static archives) ---
swarm_era = None
_se_path = os.path.join(HERE, "swarm_era.json")
_sp_path = os.path.join(HERE, "swarm_prices.json")
if os.path.exists(_se_path) and os.path.exists(_sp_path):
    _se = json.load(open(_se_path))
    _sp = json.load(open(_sp_path))
    def _susd(rows_):
        return sum(r["val"] * _sp.get(r["ts"][:10], 0.001) for r in rows_)
    _o, _i = _se["out"], _se["in"]
    _md = defaultdict(lambda: {"out": 0.0, "inn": 0.0, "out_usd": 0.0, "in_usd": 0.0})
    for r in _o:
        m = r["ts"][:7]; _md[m]["out"] += r["val"]; _md[m]["out_usd"] += r["val"] * _sp.get(r["ts"][:10], 0.001)
    for r in _i:
        m = r["ts"][:7]; _md[m]["inn"] += r["val"]; _md[m]["in_usd"] += r["val"] * _sp.get(r["ts"][:10], 0.001)
    _spenders = {r["cp"].lower() for r in _i}
    _topped = {r["cp"].lower() for r in _o}
    swarm_era = {"out_swarm": round(sum(r["val"] for r in _o)), "in_swarm": round(sum(r["val"] for r in _i)),
                 "out_usd": round(_susd(_o), 2), "in_usd": round(_susd(_i), 2),
                 "out_tx": len(_o), "in_tx": len(_i),
                 "minds_topped": len(_topped), "minds_spent": len(_spenders),
                 "minds_both": len(_topped & _spenders),
                 "first_spend": min(r["ts"] for r in _i)[:10], "last_spend": max(r["ts"] for r in _i)[:10],
                 "monthly": [{"m": m, "out": round(v["out"]), "inn": round(v["inn"]),
                              "out_usd": round(v["out_usd"], 2), "in_usd": round(v["in_usd"], 2)}
                             for m, v in sorted(_md.items())]}

# ============================ LAYER 1 — FACTS ============================
now = utcnow()
today = now.strftime("%Y-%m-%d")
cut24 = (now - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S")
cut48 = (now - timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%S")
cut7 = (now - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S")
cut30 = (now - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S")


# Treasury-controlled reserve: the treasury moved funds here on 2026-08-25
# and they were returned 2026-09-04/11/18. Its inflows are RETURNS of our
# own money, not external funding — counting them as external overstated
# money-in by ~$40K on the public page (found preparing the 2026-09-18
# budget request).
RESERVE = "0x5edea73327eaf586164233e288ba2a8775ccd49c"
RECYCLE_SRC = "0xd85096faec1ac03075667b4c1a1661f5623bf111"
# Inflows that are NOT new money: collector recycling + reserve returns.
INTERNAL_SRC = {RECYCLE_SRC, RESERVE.lower()}
def facts_window(rs, ins, label):
    out_usd = sum(r["usd"] for r in rs)
    in_usd = sum(f["usd"] for f in ins)
    in_recycled = sum(f["usd"] for f in ins if f["from"].lower() in INTERNAL_SRC)
    # the two INTERNAL legs published separately (2026-09-27): the headline
    # once called all of in_recycled "usage fees recycling back", but over
    # half of it is the reserve RETURNING treasury money — not usage fees
    in_collector = sum(f["usd"] for f in ins if f["from"].lower() == RECYCLE_SRC)
    # economy = classified payouts; ops = the residual (swaps/treasury moves),
    # computed as out - economy so the two ALWAYS sum to the total exactly
    economy_out = sum(r["usd"] for r in rs if r["cat"] != "nonstandard")
    # one grouping layer (classify.group_for): every row lands in exactly one
    # group, so the six sums close on out_usd to the cent (test_parity)
    groups = {g: {"n": 0, "usd": 0.0, "w": set()} for g in GROUP_KEYS}
    for r in rs:
        g = groups[r["grp"]]
        g["n"] += 1; g["usd"] += r["usd"]; g["w"].add(r["to"])
    # Each group rounds its OWN sum — never nudged to force closure. Pushing
    # the residual onto the largest group (tried 2026-09-18) made the published
    # value differ by a cent from an honest recompute, and test_parity rightly
    # failed ~1 run in 3 for two days, each one paging Po with a false alarm.
    # Independent rounding cannot close exactly; test_contract allows the drift.
    return {"label": label,
            "groups": {g: {"n": v["n"], "usd": round(v["usd"], 2), "wallets": len(v["w"])}
                       for g, v in groups.items()},
            "out_usd": round(out_usd, 2), "in_usd": round(in_usd, 2),
            "economy_out_usd": round(economy_out, 2),
            "ops_out_usd": round(out_usd - economy_out, 2),
            "in_recycled_usd": round(in_recycled, 2),
            "in_collector_usd": round(in_collector, 2),
            "in_reserve_usd": round(in_recycled - in_collector, 2),
            "in_external_usd": round(in_usd - in_recycled, 2),
            "net_usd": round(in_usd - out_usd, 2),
            "out_tx": len(rs), "in_tx": len(ins),
            "out_wallets": len({r["to"] for r in rs}),
            "in_sources": len({f["from"] for f in ins}),
            "out_usd_tok": {s: round(sum(r["usd"] for r in rs if r["tok"] == s), 2) for s in TOKENS},
            "out_raw": {s: round(sum(r["val"] for r in rs if r["tok"] == s), 1) for s in TOKENS},
            "in_raw": {s: round(sum(f["val"] for f in ins if f["tok"] == s), 1) for s in TOKENS}}

def win(cut, hi=None):
    rs = [r for r in rows if r["ts"] > cut and (hi is None or r["ts"] <= hi)]
    ins = [f for f in inflows if f["ts"] > cut and (hi is None or f["ts"] <= hi)]
    return rs, ins

windows = [facts_window(*win(c), lab) for c, lab in
           [(cut24, "24h"), (cut7, "7d"), (cut30, "30d"), ("0", "all history")]]
prev24 = facts_window(*win(cut48, cut24), "prev 24h")

range_from = rows[-1]["ts"][:10] if rows else None
months = sorted({r["ts"][:7] for r in rows} | {f["ts"][:7] for f in inflows})
def mlabel(m):
    if m == today[:7]: return m + " (partial)"
    if range_from and m == range_from[:7] and not range_from.endswith("-01"):
        return m + f" (from {range_from})"
    return m
monthly = [facts_window([r for r in rows if r["ts"][:7] == m],
                        [f for f in inflows if f["ts"][:7] == m], mlabel(m)) for m in months]

days = sorted({r["ts"][:10] for r in rows} | {f["ts"][:10] for f in inflows})
daily = []
for d in days:
    rs = [r for r in rows if r["ts"][:10] == d]
    ins = [f for f in inflows if f["ts"][:10] == d]
    bc, bu = Counter(), defaultdict(float)
    bw = defaultdict(set)
    for r in rs:
        b = band(r["usd"], r["ts"]); bc[b] += 1; bu[b] += r["usd"]; bw[b].add(r["to"])
    out_usd = sum(r["usd"] for r in rs)
    in_usd = sum(f["usd"] for f in ins)
    # Provenance marker: day_rate_src is per-TOKEN per-day while a daily row
    # aggregates tokens, so this is a per-token map, never one boolean — a
    # MOCA-market/MENTE-implied day must not render as "the day was market".
    # Omitted entirely when no token was market-filled that day.
    _mkt = {s: True for s in TOKENS
            if (STATE["day_rate_src"].get(s) or {}).get(d) == "market"}
    daily.append({"d": d, "partial": d == today,
                  **({"mkt": _mkt} if _mkt else {}),
                  "out_usd": round(out_usd, 2), "in_usd": round(in_usd, 2),
                  "net_usd": round(in_usd - out_usd, 2),
                  "out_tx": len(rs), "wallets": len({r["to"] for r in rs}),
                  "tok_raw": {s: round(sum(r["val"] for r in rs if r["tok"] == s), 1) for s in TOKENS},
                  "bands": {k: {"n": bc[k], "usd": round(bu[k], 2), "w": len(bw[k])} for k in bc}})

# --- closed-day digest ledger (Cycle-3 Loop 2, item 3) ---
# "Closed days never reprice" becomes mechanical: every closed UTC day's
# outflow aggregates are sealed under a sha256 in day_digests.json; a later
# run recomputing a different value HARD FAILS unless the day is documented
# in RESTATEMENTS.md. Fed the SAME priced rows the page renders from, so the
# ledger cannot diverge from what publishes.
import digests as _digests
# TREASURY rows only. Coupon-distributor days are deliberately NOT sealed
# here: the ledger's shas were computed over this wallet's outflow, so
# feeding a second wallet's days in would restate every sealed day at once.
# The coupon page is a separate read-only surface with its own artifacts.
_dig_records = _digests.records_for_closed_days(rows, today)
# Seal guard (2026-09-15): the implied leg is retired from
# IMPLIED_NEEDS_MARKET_FROM, so an implied-priced day on/after it can only be
# the $0.05-equip collision class. Refuse to seal such a day — this is the
# guarantee that the 09-14 failure can never be frozen into history. Lives
# HERE (not in digests.enforce) so the ledger API stays unchanged.
for _d in sorted(_dig_records):
    if _d >= IMPLIED_NEEDS_MARKET_FROM and _d not in _SEALED:
        for _s in TOKENS:
            if (STATE["day_rate_src"].get(_s) or {}).get(_d) == "implied":
                raise SystemExit(f"FATAL: refusing to seal {_d}: {_s} is implied-priced after "
                                 f"implied retirement ({IMPLIED_NEEDS_MARKET_FROM})")
try:
    _digests.enforce(_dig_records,
                     now_iso=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                     allow_new_seals=_digests.new_seal_permission(OFFLINE, data_complete, PREV))
except _digests.DigestMismatch as e:
    raise SystemExit(f"FATAL: {e}")

wal_days = defaultdict(set)
for r in rows:
    wal_days[r["to"]].add(r["ts"][:10])
repeat_wallets = sum(1 for v in wal_days.values() if len(v) >= 2)

recip = defaultdict(lambda: {"n": 0, "usd": 0.0, "days": set(), "first": "9999", "last": "0"})
for r in rows:
    a = recip[r["to"]]
    a["n"] += 1; a["usd"] += r["usd"]
    a["days"].add(r["ts"][:10])
    a["first"] = min(a["first"], r["ts"]); a["last"] = max(a["last"], r["ts"])
tot_out_usd = sum(r["usd"] for r in rows) or 1
top_recip = sorted(({"addr": k, "label": KNOWN.get(k.lower()), "n": v["n"], "usd": round(v["usd"], 2),
                     "days": len(v["days"]), "first": v["first"][:10], "last": v["last"][:10],
                     "share": round(v["usd"] / tot_out_usd * 100, 1)}
                    for k, v in recip.items()), key=lambda x: -x["usd"])[:25]

# inflow sources (factual, structurally labeled)
# Funding-wallet IDENTITY labels are private (moca-ledger-private:labels/ +
# the gitignored private_labels.json). Publicly, every non-KNOWN inflow source
# gets a stable structural placeholder — "Funding wallet A/B/…" ordered by the
# wallet's FIRST-SEEN inflow (append-only history, so letters never reshuffle).
# Notes never publish: the old note field carried audit narratives.
_fw_order = {}
for _f in sorted(inflows, key=lambda f: (f["ts"], f["from"])):
    _fw_order.setdefault(_f["from"].lower(), len(_fw_order))
def _fw_name(i):
    s, i = "", i + 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return "Funding wallet " + s
def in_label(addr):
    a = addr.lower()
    if a in KNOWN:
        return KNOWN[a], ""
    if a in _fw_order:
        return _fw_name(_fw_order[a]), ""
    return None, ""

src = defaultdict(lambda: {"n": 0, "usd": 0.0, "first": "9999", "last": "0"})
for f in inflows:
    a = src[f["from"]]
    a["n"] += 1; a["usd"] += f["usd"]
    a["first"] = min(a["first"], f["ts"]); a["last"] = max(a["last"], f["ts"])
in_sources = sorted(({"addr": k, "label": in_label(k)[0], "note": in_label(k)[1],
                      "n": v["n"], "usd": round(v["usd"], 2),
                      "first": v["first"][:10], "last": v["last"][:10]}
                     for k, v in src.items()), key=lambda x: -x["usd"])[:10]

# inflow ledger: one row per day × source wallet × token, newest first — the
# auditable record of exactly who funded the wallet, when, and with how much.
_led = defaultdict(lambda: {"n": 0, "val": 0.0, "usd": 0.0})
for f in inflows:
    e = _led[(f["ts"][:10], f["from"], f["tok"])]
    e["n"] += 1; e["val"] += f["val"]; e["usd"] += f["usd"]
in_ledger = [{"day": d, "addr": a, "tok": t, "n": v["n"], "val": round(v["val"], 4),
              "usd": round(v["usd"], 2), "label": in_label(a)[0], "note": in_label(a)[1]}
             for (d, a, t), v in sorted(_led.items(), reverse=True)]

byh = defaultdict(Counter)
byg = defaultdict(Counter)
byw = defaultdict(set)
for r in rows:
    if r["ts"] > cut7:
        byh[r["ts"][:13]][r["tok"]] += 1
        byg[r["ts"][:13]][r["grp"]] += 1          # X4: per-group counts, additive
        if r["grp"] == "skill_rewards":
            byw[r["ts"][:13]].add(r["to"])
h0 = datetime.fromisoformat(cut7[:13] + ":00:00").replace(tzinfo=timezone.utc)
hourly, h = [], h0
while h <= now:
    k = h.strftime("%Y-%m-%dT%H")
    hourly.append({"h": k, **{sym: byh[k][sym] for sym in TOKENS},
                   "g": {g: byg[k][g] for g in GROUP_KEYS if byg[k][g]},
                   "cw": len(byw[k])})
    h += timedelta(hours=1)

# balance reconciliation: cache-lifetime net flow vs live balance, per token.
# The delta should be CONSTANT run-over-run (pre-cache history is fixed) — a
# moving delta means missed transfers, so drift is tracked and flagged.
recon = {}
for sym in TOKENS:
    if BALANCE_RECON.get(sym) is None:
        recon[sym] = None
        continue
    net = (sum(f["val"] for f in inflows if f["tok"] == sym and f["blk"] <= RECON_BLOCK)
           - sum(r["val"] for r in rows if r["tok"] == sym and r["blk"] <= RECON_BLOCK))
    delta = round(BALANCE_RECON[sym] - net, 1)
    prev = STATE["recon"].get(sym)
    clean = data_complete and sym not in RECON_DEGRADED
    drift = round(delta - prev, 1) if prev is not None and clean else None
    if clean:
        STATE["recon"][sym] = delta
    # Interim symmetric per-token fences (council 2026-08-30): the old
    # (>30 / <-150) pair was MENTE-era and asymmetric. MENTE is frozen, so any
    # movement is signal; MOCA's only legitimate drift is a missed-transfer
    # event (the Aug-19 outage showed ±1,094). Recalibrate from the recon
    # series now being persisted into stats_history once ~2 weeks accumulate.
    DRIFT_FENCE = {"MOCA": 100, "MENTE": 50}
    recon[sym] = {"net_cached": round(net, 1), "balance": round(BALANCE_RECON[sym], 1),
                  "delta": delta, "drift": drift, "degraded": sym in RECON_DEGRADED,
                  "warn": bool(drift is not None and abs(drift) > DRIFT_FENCE.get(sym, 50))}

# ================= DAILY BALANCE, RECONSTRUCTED =================
# Walk BACKWARD from the block-pinned on-chain balance, subtracting each day's
# net transfers. Ties to chain at the recent end by construction; the pre-cache
# holdings + the event-less MENTE burn sit as a constant offset at the oldest day
# (recon delta) — never spread across the series. Never forward-sum from zero.
balance_series = None
try:
    _bdays = sorted({r["ts"][:10] for r in rows if r["blk"] <= RECON_BLOCK}
                    | {f["ts"][:10] for f in inflows if f["blk"] <= RECON_BLOCK})
    _bdays = [d for d in _bdays if d >= "2026-04-25"]        # drop the partial genesis day
    _today = now.strftime("%Y-%m-%d")
    series = {}
    for sym in TOKENS:
        if BALANCE_RECON.get(sym) is None:
            continue
        _out = defaultdict(float); _inc = defaultdict(float)
        for r in rows:
            if r["tok"] == sym and r["blk"] <= RECON_BLOCK:
                _out[r["ts"][:10]] += r["val"]
        for f in inflows:
            if f["tok"] == sym and f["blk"] <= RECON_BLOCK:
                _inc[f["ts"][:10]] += f["val"]
        _net = {d: _inc[d] - _out[d] for d in _bdays}
        # backward walk: bal at end of the newest cached day == pinned balance
        _bal = {}; _b = BALANCE_RECON[sym]
        for d in reversed(_bdays):
            _bal[d] = round(_b, 1)
            _b -= _net[d]
        _rec_src = RECYCLE_SRC.lower()
        pts = []
        for d in _bdays:
            _r, _rs = day_rate(sym, d + "T12:00:00")
            row = {"d": d, "qty": _bal[d], "usd": round(_bal[d] * _r, 0), "rsrc": _rs}
            if sym == "MENTE":
                row["out"] = round(_out[d], 1)
                row["in_rec"] = round(sum(f["val"] for f in inflows
                                          if f["tok"] == "MENTE" and f["blk"] <= RECON_BLOCK
                                          and f["ts"][:10] == d and f["from"].lower() == _rec_src), 1)
                row["in_ext"] = round(_inc[d] - row["in_rec"], 1)
                row["delta"] = round(_net[d], 1)
            pts.append(row)
        # today's live row (partial — uses live balance, not end-of-day)
        if BALANCE.get(sym) is not None:
            pts.append({"d": _today, "qty": round(BALANCE[sym], 1),
                        "usd": round(BALANCE[sym] * RATE[sym], 0), "rsrc": RATE_SRC[sym],
                        "partial": True, **({"delta": None} if sym == "MENTE" else {})})
        series[sym] = pts
    # recycle-signal scalars (MENTE). Signed daily change: newest − 7d-ago.
    # negative = draining, ~0 = frozen, positive = growing.
    _mente_in = sorted((f["ts"][:10] for f in inflows if f["tok"] == "MENTE"), reverse=True)
    _mente_rec = sorted((f["ts"][:10] for f in inflows if f["tok"] == "MENTE"
                         and f["from"].lower() == RECYCLE_SRC.lower()), reverse=True)
    _mente_out_days = sorted((r["ts"][:10] for r in rows if r["tok"] == "MENTE"), reverse=True)
    _closed = [p for p in series.get("MENTE", []) if not p.get("partial")]
    _chg = None; _dtz = None; _status = None; _flat = 0
    if len(_closed) >= 8:
        # trailing days with no MENTE movement at all (delta == 0) => frozen
        for p in reversed(_closed):
            if abs(p.get("delta") or 0) < 1:
                _flat += 1
            else:
                break
        _bnow = BALANCE.get("MENTE") or _closed[-1]["qty"]
        # rate of change measured over the ACTIVE window (exclude the flat tail)
        _active = _closed[:len(_closed) - _flat] if _flat else _closed
        if _flat >= 3:
            _status = "frozen"
        elif len(_active) >= 8:
            _chg = round((_active[-1]["qty"] - _active[-8]["qty"]) / 7.0, 1)
            if _chg < 0:
                _status = "declining"; _dtz = int(_bnow / -_chg) if _chg else None
            else:
                _status = "growing"
        else:
            _status = "frozen" if _flat else "declining"
    balance_series = {
        "tokens": [s for s in TOKENS if s in series],
        "series": series,
        "recon_block": RECON_BLOCK,
        "burn_offset": (recon.get("MENTE") or {}).get("delta"),
        "last_mente_in": _mente_in[0] if _mente_in else None,
        "last_mente_recycle": _mente_rec[0] if _mente_rec else None,
        "last_mente_out": _mente_out_days[0] if _mente_out_days else None,
        "mente_change_7d": _chg, "mente_status": _status, "days_to_zero": _dtz,
        "mente_flat_days": _flat,
        "moca_ledger_from": (min((r["ts"][:10] for r in rows if r["tok"] == "MOCA"), default=None)),
        "recon": {s: recon.get(s) for s in TOKENS},
    }
except Exception as _e:
    print("balance_series failed:", _e)

# large single inflows (>= $10k per transfer) — surfaced as a dashboard flag
large_inflows = [{"ts": f["ts"][:16], "tok": f["tok"], "val": round(f["val"], 0),
                  "usd": round(f["usd"], 0), "addr": f["from"], "tx": f["tx"],
                  "label": in_label(f["from"])[0], "note": in_label(f["from"])[1]}
                 for f in inflows if f["usd"] >= 10000]

# Creator Rewards v2 tile row (public, AGGREGATE ONLY). Deliberately carries
# no cap figure, no cap switch-on instant, no headroom, no peak creator-hour
# and no utilisation — a live cap gauge is a farmer's dashboard (detector
# data stays in alert_state.json / guard_private.json). No implied user
# spend either (2026-09-15): the chain cannot see how a user's credit was
# funded, so no figure reasons about it. `grid` is the era's reward sizes,
# read from classify.ERAS (the one table), never typed here.
_v2 = [r for r in rows if r["ts"] >= RESUMED_UTC and r["fine"] in ("equip", "invoke")]
_v2_24 = [r for r in _v2 if r["ts"] > cut24]
rewards_v2 = {"resumed_utc": RESUMED_UTC + "Z",
              "grid": dict(era_for(RESUMED_UTC)["rewards"]),
              "usd_24h": round(sum(r["usd"] for r in _v2_24), 2),
              "usd_since_resume": round(sum(r["usd"] for r in _v2), 2),
              "n_equip_24h": sum(1 for r in _v2_24 if r["fine"] == "equip"),
              "n_invoke_24h": sum(1 for r in _v2_24 if r["fine"] == "invoke"),
              "creator_wallets_24h": len({r["to"] for r in _v2_24}),
              "creator_wallets_since_resume": len({r["to"] for r in _v2})}

# ---- A1: Top creator wallets (public, computed from the SAME classified rows).
# Four windows; all-time spans both reward eras and is labelled so on the
# page (the v1 $1-equip era dominates it — an on-chain fact already public
# in top_recipients). Per wallet: USD, equips, invokes, first-seen DAY (day
# grain only). Aggregates: wallets paid, USD, top-1/5/10 share, median
# (null when n < 10), new wallets (first-ever reward inside the window; 24h
# and 7d only). Nothing here is appended to stats_history.json (public,
# one row per run — a 30-min concentration series would be a farmer's
# feedback loop). No cap, no hourly figure, no account grouping.
_first_reward = {}
for r in sorted((r for r in rows if r["grp"] == "skill_rewards"), key=lambda r: r["ts"]):
    _first_reward.setdefault(r["to"].lower(), r["ts"][:10])
def _cw_window(rs, new_lo=None):
    per = defaultdict(lambda: {"usd": 0.0, "equip": 0, "invoke": 0})
    for r in rs:
        a = per[r["to"].lower()]
        a["usd"] += r["usd"]
        if r["cat"] == "equip":
            a["equip"] += 1
        elif r["cat"] == "invoke":
            a["invoke"] += 1
    ranked = sorted(per.items(), key=lambda kv: (-kv[1]["usd"], kv[0]))
    tot = sum(v["usd"] for _, v in ranked)
    usds = sorted(v["usd"] for _, v in ranked)
    n = len(ranked)
    def share(k):
        return round(sum(v["usd"] for _, v in ranked[:k]) / tot * 100, 1) if tot and n else None
    med = None
    if n >= 10:
        med = round((usds[n // 2] if n % 2 else (usds[n // 2 - 1] + usds[n // 2]) / 2), 4)
    out = {"wallets": n, "usd": round(tot, 2),
           "equips": sum(v["equip"] for _, v in ranked),
           "invokes": sum(v["invoke"] for _, v in ranked),
           "top1_share_pct": share(1), "top5_share_pct": share(5), "top10_share_pct": share(10),
           "median_usd": med,
           "top": [{"addr": a, "usd": round(v["usd"], 2), "equips": v["equip"],
                    "invokes": v["invoke"], "first_seen": _first_reward.get(a)}
                   for a, v in ranked[:10]]}
    if new_lo is not None:
        out["new_wallets"] = sum(1 for a in per if (_first_reward.get(a) or "") >= new_lo)
    return out
_rw = [r for r in rows if r["grp"] == "skill_rewards"]
creator_wallets = {
    "default": "since_resume",
    "resumed_utc": RESUMED_UTC + "Z", "paused_utc": PAUSED_UTC + "Z",
    "windows": {
        "24h": _cw_window([r for r in _rw if r["ts"] > cut24], new_lo=cut24[:10]),
        "7d": _cw_window([r for r in _rw if r["ts"] > cut7], new_lo=cut7[:10]),
        "since_resume": _cw_window([r for r in _rw if r["ts"] >= RESUMED_UTC]),
        "all": _cw_window(_rw),
    }}
# the all-time top-10 must be a strict subset of the public top_recipients
# ranking's universe (recipient wallets), by construction — assert it
for _t in creator_wallets["windows"]["all"]["top"]:
    _require(_t["addr"] in {r["to"].lower() for r in rows}, "")

facts = {"windows": windows, "prev24": prev24, "monthly": monthly, "daily": daily, "hourly": hourly,
         "rewards_v2": rewards_v2, "creator_wallets": creator_wallets,
         "group_labels": GROUP_LABEL, "group_keys": GROUP_KEYS, "group_to": GROUP_TO,
         "large_inflows": large_inflows,
         "balance_series": balance_series,
         "top_recipients": top_recip, "in_sources": in_sources, "in_ledger": in_ledger,
         "wallets_all": len(wal_days), "wallets_repeat": repeat_wallets,
         "balance": {s: (round(BALANCE[s], 0) if BALANCE[s] is not None else None) for s in TOKENS},
         "balance_usd": {s: (round(BALANCE[s] * RATE[s], 0) if BALANCE[s] is not None else None) for s in TOKENS},
         "rate": RATE, "rate_src": RATE_SRC, "recon": recon,
         "pricing_provenance": pricing_provenance,
         "market_check": market_summary, "cognition": cognition, "swarm_era": swarm_era,
         "band_labels": BAND_LABEL, "band_keys": BAND_KEYS,
         "range": {"from": range_from, "to": rows[0]["ts"][:19] if rows else None}}

# ======================= LAYER 2 — INTERPRETATION =======================
# (rows were classified up in Layer 1, right after pricing)

CATS = ["invoke", "equip", "growth", "nonstandard", "micro"]
S = {"tot": {c: {"n": sum(1 for r in rows if r["cat"] == c),
                 "usd": round(sum(r["usd"] for r in rows if r["cat"] == c), 2)}
             for c in CATS},
     "inv24": sum(1 for r in rows if r["cat"] == "invoke" and r["ts"] > cut24),
     "eq24": sum(1 for r in rows if r["cat"] == "equip" and r["ts"] > cut24)}

cr = defaultdict(lambda: {"invoke": 0, "equip": 0, "usd": 0.0})
for r in rows:
    if r["cat"] in ("invoke", "equip"):
        cr[r["to"]][r["cat"]] += 1
        cr[r["to"]]["usd"] += r["usd"]
# per-wallet all-history ranking: PRIVATE input to the pattern monitor only
# (the public per-wallet view is facts.creator_wallets, C6 2026-09-15)
creators = sorted(({"addr": a, "label": KNOWN.get(a.lower()), "invoke": d["invoke"], "equip": d["equip"],
                    "usd": round(d["usd"], 2)} for a, d in cr.items()), key=lambda x: -x["usd"])
S["creators_n"] = len(creators)
ce_total = round(sum(c["usd"] for c in creators), 2) or 1

fine_agg = defaultdict(lambda: {"n": 0, "usd": 0.0})
for r in rows:
    fine_agg[r["fine"]]["n"] += 1
    fine_agg[r["fine"]]["usd"] += r["usd"]
_fine_grp = {}
for r in rows:
    _fine_grp.setdefault(r["fine"], r["grp"])
fine_table = sorted(({"fine": k, "label": fine_label(k), "group": _fine_grp.get(k), "n": v["n"], "usd": round(v["usd"], 2)}
                     for k, v in fine_agg.items()), key=lambda x: -x["usd"])

def gap_entropy(gaps):
    bins = [30, 120, 600, 3600, 21600]
    hist = Counter(next((i for i, e in enumerate(bins) if g < e), len(bins)) for g in gaps)
    n = len(gaps)
    H = -sum((c / n) * math.log(c / n) for c in hist.values())
    return max(H / math.log(len(bins) + 1), 0.0)

def acf1(gaps):
    if len(gaps) < 3: return 0.0
    a, b = gaps[:-1], gaps[1:]
    ma, mb = statistics.mean(a), statistics.mean(b)
    num = sum((x - ma) * (y - mb) for x, y in zip(a, b))
    den = math.sqrt(sum((x - ma) ** 2 for x in a) * sum((y - mb) ** 2 for y in b))
    return num / den if den else 0.0

inc_recip = {r["to"] for r in rows if r["fine"] in ("$3 credit", "referral $5")}
by_addr = defaultdict(list)
for r in rows:
    if r["cat"] == "invoke":
        by_addr[r["to"]].append(datetime.fromisoformat(r["ts"]))
inv_counts = sorted(len(v) for v in by_addr.values())
vol_hi = max(15, inv_counts[int(len(inv_counts) * 0.95)] if len(inv_counts) >= 20 else 10**9)
grows = []
for c in creators:
    ts = sorted(by_addr.get(c["addr"], []))
    n = len(ts)
    if n < 10:
        continue
    gaps = [(b - a).total_seconds() for a, b in zip(ts, ts[1:])]
    ent, ac = gap_entropy(gaps), acf1(gaps)
    burst = max(sum(1 for t2 in ts if 0 <= (t2 - t1).total_seconds() <= 600) for t1 in ts) / n
    span_h = (ts[-1] - ts[0]).total_seconds() / 3600
    flags = []
    if n >= 30 and ent < 0.45: flags.append("uniform cadence")
    if n >= 30 and abs(ac) > max(0.6, 2 / math.sqrt(n - 1)): flags.append("scripted pattern")
    if n >= 15 and burst > 0.7 and span_h > 2: flags.append("burst cluster")
    tags = ["high volume"] if n > vol_hi else []
    if c["addr"] in inc_recip: tags.append("earn+receive")
    # grows lands ONLY in guard_private.json — the one surface where identity
    # labels are allowed, so reviewers keep context the public page lost.
    grows.append({"addr": c["addr"], "label": private_label(c["addr"]), "n": n,
                  "span_h": round(span_h, 1), "ent": round(ent, 2), "acf": round(ac, 2),
                  "burst": round(burst * 100), "usd": c["usd"],
                  "flags": flags, "tags": tags, "status": "review" if flags else "organic"})
credit_recip = {r["to"] for r in rows if r["fine"] == "$3 credit"}
earner_addrs = {c["addr"] for c in creators}
loop_wallets = credit_recip & earner_addrs
loop_usd = round(sum(c["usd"] for c in creators if c["addr"] in loop_wallets), 2)
loop_gt10 = sum(1 for c in creators if c["addr"] in loop_wallets and c["usd"] > 10)
loop_gt50 = sum(1 for c in creators if c["addr"] in loop_wallets and c["usd"] > 50)
grows.sort(key=lambda g: (g["status"] != "review", -g["usd"]))
flagged = [g for g in grows if g["status"] == "review"]
at_risk = round(sum(g["usd"] for g in flagged), 2)

# ---- X2 (2026-09-15): ONE runway, on TOTAL outflow. The old trio (runway7 on
# "unbacked" burn, runway24, runway_total) gave four answers on the page and
# reasoned about paid-vs-free backing (Po rule 5) — gone. facts.float is the
# single source every surface renders (exec summary, hero strip, tile,
# Telegram). Balance at the live rate; outflow at day-pinned USD.
def out_di(cut, hi=None):
    """Total factual outflow (every category incl. nonstandard/micro)."""
    return sum(r["usd"] for r in rows if r["ts"] > cut and (hi is None or r["ts"] <= hi))
# A missing component leaves the wallet subtotal and runway unknown.
bal_usd = treasury_total({s: BALANCE[s] * RATE[s] if BALANCE[s] is not None else None for s in TOKENS})
bal_known = bal_usd is not None
span_days = max(min(7.0, (now - datetime.fromisoformat(rows[-1]["ts"]).replace(tzinfo=timezone.utc)).total_seconds() / 86400), 1.0) if rows else 7.0
out24 = out_di(cut24)
out_prev = out_di(cut48, cut24)
out7avg = out_di(cut7) / span_days
_g24 = windows[0]["groups"]
_drv = max(_g24.items(), key=lambda kv: kv[1]["usd"]) if out24 > 0 else None
float_facts = {
    "basis": "total outflow, day-pinned USD; balance at the live rate",
    "bal_usd": round(bal_usd, 0) if bal_known else None,
    "out_24h_usd": round(out24, 2), "out_prev24_usd": round(out_prev, 2),
    "out_7d_avg_usd": round(out7avg, 2),
    "days_24h_pace": round(bal_usd / out24, 1) if bal_known and out24 > 0 else None,
    "days_7d_pace": round(bal_usd / out7avg, 1) if bal_known and out7avg > 0 else None,
    "driver_24h": ({"group": _drv[0], "label": GROUP_LABEL[_drv[0]], "usd": _drv[1]["usd"],
                    "n": _drv[1]["n"], "share_pct": round(_drv[1]["usd"] / out24 * 100, 1)}
                   if _drv else None),
}
facts["float"] = float_facts
if not OFFLINE and not data_complete:
    # These valuation facts belong to the retained financial clock, not the
    # separately captured current observations. Preserve rounding too.
    for _field in ("balance", "balance_usd", "rate", "rate_src"):
        facts[_field] = _LAST_GOOD["facts"][_field]
runway7 = float_facts["days_7d_pace"]

# C4 (2026-09-15): the pattern monitor's status counts (flagged / monitored /
# at-risk) are MONITORING STATUS and never public again — a farmer watching
# "0 flagged" flip to "3 flagged" is the calibration oracle the invariant
# forbids. They ride alert_state.json (private, Actions cache) for the
# daily/weekly digest; check_publish.py denies the exact key names.
_state.update({"pattern_monitor": {"flagged_n": len(flagged), "monitored_n": len(grows),
                                   "at_risk_usd": at_risk, "ce_total_usd": ce_total,
                                   "ts": now.strftime("%Y-%m-%dT%H:%M")}})
guard = {"loop_n": len(loop_wallets), "loop_usd": loop_usd,
         "loop_gt10": loop_gt10, "loop_gt50": loop_gt50,
         "credit_recip_n": len(credit_recip),
         "ce_total_usd": ce_total, "bal_usd": round(bal_usd, 0) if bal_known else None}
# Per-wallet detector rows (addresses + ent/acf/burst signal values) are a
# calibration oracle — the Q3 flagged-wallets lesson. They now go ONLY to a
# git-ignored private file (rides the Actions cache for reviewer access),
# never into the public DATA/index.html/data.json.
# Auditable retired-straggler ledger, recomputed deterministically from the
# chain every run (council loop 3): the tripwire's alert_state copy rides an
# evictable cache; THIS is the ledger of record, tying every straggler to a
# tx hash. Private file — the member list is band-derived (oracle class).
retired_ledger = {}
for _cat, _rule in RETIRED.items():
    # ROW timestamp against the same instant the classifier uses (PAUSED_UTC),
    # never the run date and never a whole-day cutoff: the 08-21 13:55Z
    # boundary splits a day, and a day-granular ledger would disagree with
    # the classifier about that day's rows.
    _hits = [{"ts": r0["ts"], "to": r0["to"], "tx": r0["tx"], "li": r0.get("li", ""),
              "usd": round(r0["usd"], 2)}
             for r0 in rows if r0["ts"] > _rule["cutoff"]
             and abs(r0["usd"] - _rule["point"]) / _rule["point"] <= _rule["tol"]]
    retired_ledger[_cat] = {"cutoff": _rule["cutoff"], "n": len(_hits),
                            "usd": round(sum(h["usd"] for h in _hits), 2), "entries": _hits}
# System free top-up (≈$1) ledger (private): same tx-hash-level discipline
# plus the per-wallet shape (one per wallet) the alerts leg checks.
system_topup_ledger = {}
for _cat, _rule in SYSTEM_TOPUP.items():
    _hits = [{"ts": r0["ts"], "to": r0["to"], "tx": r0["tx"], "li": r0.get("li", ""),
              "usd": round(r0["usd"], 2)}
             for r0 in rows if r0["ts"] > _rule["since"]
             and abs(r0["usd"] - _rule["point"]) / _rule["point"] <= _rule["tol"]]
    _per = Counter(h["to"].lower() for h in _hits)
    system_topup_ledger[_cat] = {"since": _rule["since"], "fine": _rule["fine"], "n": len(_hits),
                           "usd": round(sum(h["usd"] for h in _hits), 2),
                           "wallets": len(_per),
                           "repeat_wallets": sorted(a for a, c in _per.items() if c > _rule["max_per_wallet"]),
                           "entries": _hits}
# Grid agreement (§2.4): the implied leg's only surviving role. Per token
# per day over the last 30 days, the share of non-dust rows whose fine class
# is a size that is LEGAL in the row's own era (so "invoke (retired)",
# nonstandard and dust do not count as agreement). Under the 2x-rate bug
# 09-14 scores ~0.2; a clean day scores ≥0.95. Private + Telegram only.
_grid = {}
for r0 in rows:
    if r0["ts"] <= cut30:
        continue
    if r0["usd"] < era_for(r0["ts"])["micro_lt"]:
        continue
    _g = _grid.setdefault(r0["tok"], {}).setdefault(r0["ts"][:10], {"n": 0, "ok": 0})
    _g["n"] += 1
    if r0["fine"] not in ("invoke (retired)", "nonstandard (small)", "nonstandard (large)", "test"):
        _g["ok"] += 1
grid_agreement = {s: {d: {"n": g["n"], "agree": round(g["ok"] / g["n"], 3),
                          "rate": (STATE["day_rates"][s].get(d)
                                   or ((STATE.get("open_day_rate") or {}).get(s) or {}).get("rate"))}
                      for d, g in sorted(days_.items())}
                  for s, days_ in _grid.items()}
for _s, _days in grid_agreement.items():
    for _d, _g in _days.items():
        if _g["n"] >= 30 and _g["agree"] < 0.5:
            print(f"DATA-QUALITY: {_s} {_d} grid agreement {_g['agree']} (n={_g['n']}) < 0.5 — "
                  f"day rate {_g['rate']} may be wrong")
json.dump({"generated": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "rows": grows,
           "retired_ledger": retired_ledger, "system_topup_ledger": system_topup_ledger,
           "observed_zero": {sym: _BALANCE_OBSERVED[sym] for sym in TOKENS
                             if sym in _BALANCE_OBSERVED and BALANCE[sym] == 0 and data_complete},
           "grid_agreement": grid_agreement},
          open(os.path.join(HERE, "guard_private.json"), "w"))

# Public aggregate for the retired-payout stragglers, derived from the SAME
# object that just went to the private file — one codepath, so the page and
# the private ledger can never state different counts. AGGREGATE FIELDS ONLY:
# no entries[], no tx hashes, no per-entry addresses, no detection band
# (point/tol) — those are the calibration-oracle class. check_publish.py
# --scan enforces the tx-hash/entries half of this in CI.
retired_public = []
for _cat, _v in retired_ledger.items():
    retired_public.append({
        "cat": _cat, "cutoff": _v["cutoff"], "n": _v["n"], "usd": _v["usd"],
        "last_seen": max((h["ts"][:10] for h in _v["entries"]), default=None)})
for _rp in retired_public:
    _src = retired_ledger[_rp["cat"]]
    _require(_rp["n"] == len(_src["entries"]), f"retired_public {_rp['cat']}: n != len(entries)")
    _require(_rp["usd"] == round(sum(h["usd"] for h in _src["entries"]), 2),
             f"retired_public {_rp['cat']}: usd != sum(entries)")
    _require(set(_rp) == {"cat", "cutoff", "n", "usd", "last_seen"},
             "retired_public carries a field outside the published aggregate contract")
# Public aggregate for the system free top-ups — same shape class, same
# one-codepath rule. NO per-wallet field: the one-per-wallet rule is a
# detector; the daily mix bar's per-day b1 wallet count is the public view.
system_topup_public = []
for _cat, _v in system_topup_ledger.items():
    system_topup_public.append({
        "cat": _v["fine"], "since": min((h["ts"][:10] for h in _v["entries"]), default=None),
        "n": _v["n"], "usd": _v["usd"],
        "last_seen": max((h["ts"][:10] for h in _v["entries"]), default=None)})
for _lp, (_cat, _src) in zip(system_topup_public, system_topup_ledger.items()):
    _require(_lp["n"] == len(_src["entries"]), f"system_topup_public {_cat}: n != len(entries)")
    _require(_lp["usd"] == round(sum(h["usd"] for h in _src["entries"]), 2),
             f"system_topup_public {_cat}: usd != sum(entries)")
    _require(set(_lp) == {"cat", "since", "n", "usd", "last_seen"},
             "system_topup_public carries a field outside the published aggregate contract")

# permanent Stripe snapshot (verified server-side revenue reference)
stripe_snap = None
_snap_path = os.path.join(HERE, "stripe_snapshot.json")
if os.path.exists(_snap_path):
    stripe_snap = json.load(open(_snap_path))
    # C7 (2026-09-15): no period subsidy ratio / unbacked distribution — a
    # paid-vs-free basis (Po rule 5). The snapshot is an archive line now.
    stripe_snap.pop("period_unbacked_dist_usd", None)
    stripe_snap.pop("period_subsidy_ratio", None)

# infer.creators (per-wallet all-history ranking) retired 2026-09-15 (C6):
# facts.creator_wallets is the one public per-wallet view, era-labelled.
infer = {"S": S, "ce_total": ce_total, "fine_table": fine_table, "guard": guard,
         "retired_public": retired_public, "system_topup_public": system_topup_public}

phase("layer1+digests+layer2")
# ================= SERVER-RECORDED TIER (PostHog, optional) =================
# Middle trust tier: platform-recorded events (client-confirmed top-ups, mind
# awakenings, WAU/MAU). Not on-chain truth, but independent of size-inference.
server = None
if OFFLINE:
    # no PostHog query offline — the previous run's published server tier is
    # reused verbatim (it was computed at the same pinned instant).
    _ph = None
    server = PREV.get("server")
else:
    try:
        _ph = posthog_source.fetch(timeout=lambda:_network_timeout(60))
    except Exception as _e:
        print("posthog tier unavailable:", _e)
        _ph = None
if _ph and _ph.get("daily"):
    _closed = sorted(d for d in _ph["daily"] if _ph["daily"][d].get("settled"))[-7:]
    _pd = [_ph["daily"][d] for d in _closed]
    ph_topup_usd = round(sum(x["topup_usd"] for x in _pd), 2)
    ph_topups = sum(x["topups"] for x in _pd)
    ph_awakens = sum(x["awakens"] for x in _pd)
    # divergence control: our stripe-sized outflows over the same closed days
    stripe_out = round(sum(r["usd"] for r in rows if r["ts"][:10] in _closed and r["fine"] in STRIPE_FINE), 2)
    wau = _ph.get("wau")
    # cost per WAU on TOTAL outflow (the one basis, X2) — no subsidy ratio and
    # no unbacked/backed split any more (C7, Po rule 5)
    cost_wau = round(out7avg * 7 / wau, 2) if wau else None
    server = {"days": [_closed[0], _closed[-1]] if _closed else None,
              "topup_usd": ph_topup_usd, "topups": ph_topups,
              "stripe_out_usd": stripe_out,
              "diverge_usd": round(stripe_out - ph_topup_usd, 2),
              "diverge_meta": {"owner": "Po", "opened": "2026-07-18",
                               "status": "open — not yet reconcilable: client-side events are lossy; blocked on the hm_events Stripe-webhook export to PostHog (asked of the data team)"},
              "awakens7": ph_awakens, "wau": wau, "mau": _ph.get("mau"),
              "cost_per_wau": cost_wau,
              "fetched": _ph.get("fetched"), "complete": _ph.get("complete", False),
              "daily": {d: _ph["daily"][d] for d in sorted(_ph["daily"])[-30:]}}

scope = {"wallet": WALLET, "tokens": {s: TOKENS[s]["addr"] for s in TOKENS},
         "generated": now.strftime("%Y-%m-%d %H:%M"),
         "generated_iso": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
         "source": "Blockscout (Base) token-transfer API; balances via eth_call; live prices via Blockscout exchange_rate (validated); historical USD via persisted day-implied payout rates",
         "complete": data_complete, "excluded_in_tx": excluded_in,
         # Mechanism only, deliberately WITHOUT a date claim: the reconcile
         # step in the hourly refresh runs with no MOCA_LEDGER_PATH and skips,
         # so no run-derived date exists that this file could truthfully stamp.
         # The real row-exact cross-check is the weekly reconcile.yml job.
         "cross_check": {"text": "Cross-checked weekly, row-exact, against an independent second crawler",
                         "repo": "https://github.com/Agentic-Po/moca-ledger"},
         "note": "This wallet only. Other Minds treasury wallets are out of scope. "
                 "Coupon credit deliveries flow from a separate distributor wallet and are "
                 "out of scope for this wallet's ledger — that wallet's own ledger is being banked "
                 "privately, so no coupon leg appears in any figure on this page."}

phase("posthog")
# ---- computed guided-view layer: insights, open items, gaps (panel-designed) ----
# out_di already covers every category — the old formula re-added
# nonstandard/micro on top and published an inflated pace (QA, loop 3)
dist_pace = round(out_di(cut7) / span_days, 2)
# the date comes from the inflow rows themselves (the sink block that also
# knows it runs later) — never a hand-typed date that can drift
_rec_last = max((f["ts"][:10] for f in inflows if f["from"].lower() == RECYCLE_SRC), default=None)
_rec_share = round(facts["windows"][3]["in_recycled_usd"] / facts["windows"][3]["in_usd"] * 100) if facts["windows"][3]["in_usd"] else 0
insights = {
    "diagram": "Every token here is a unit of cognition — this diagram is the economy; the rest of the page is its measurements.",
    "flows": f"Outflow is the signal: ~${round(facts['windows'][1]['out_usd']/7):,}/day of distribution IS the ecosystem's activity. Inflow is manual treasury logistics keeping the wallet alive — {_rec_share}% of lifetime inflow was returns (usage fees recycled from the collector{f' until {_rec_last}' if _rec_last else ''}, plus the reserve handing back parked funds); the rest was deliberate refills — all of it our own treasury money.",
    "daily": f"Watch the pulse, not the balance: distribution spikes mark campaigns and growth pushes; the current pace is ~${round(facts['windows'][1]['out_usd']/7):,}/day.",
    # no ratio here (2026-09-27): cognition spend and treasury outflow are two
    # different flows (different tokens, different start dates) — dividing one
    # by the other read as a traced share it is not
    "cognition": "Demand side: MENTE that mind wallets spent on cognition requests. It is a separate flow from the treasury's outflow above — compare the two, but it is not traced token by token.",
    "recipients": "10,000+ wallets hold verifiable on-chain earnings history — the property layer. (This table counts only transfers FROM this treasury wallet.)",
    "sources": "All inflow is deliberate ops — treasury refills, reserve returns of parked treasury funds and (until it stopped) collector recycling. Every source wallet should carry a label; unlabeled = ask treasury ops.",
    "server": "Stripe payments as PostHog records them — PostHog is the source of truth for payments; where it disagrees with the chain is where a data gap lives.",
    "aizone": f"Best-guess triage, never fact: every payout type below is inferred from transfer size on the row's own era grid (±8% v1 · ±12% v2); pattern signals are reviewed privately and never published. Float: ~{float_facts['days_7d_pace'] if float_facts['days_7d_pace'] is not None else '?'} days at the 7-day pace on total outflow.",
}
# All five items open since July were answered by the owner on 2026-09-27
# (council follow-up): no MENTE burn exists (MENTE is collected after use);
# PostHog is the source of truth for Stripe payments (no separate
# reconciliation); the primary MENTE funder is identified (treasury ops —
# never named here); swept MENTE goes Rebate wallet -> treasury reserve and is
# used as reserve; replenishment is a manual budget request by the owner, not
# an automatic rule. New items go here as they open.
open_items = []
open_items = [o for o in open_items if o]
# each gap carries the date it was opened (C11, 2026-09-15) so the page can
# age it — a promise older than 60 days gets a chip, not a "landing next"
gaps = [
    # "SWARM era not yet integrated" retired 2026-09-27: the Generation-1
    # SWARM archive section has shipped (swarm_era.json) — a closed gap left
    # open reads as an unmaintained page
    {"missing": "Per-transfer memo/event from the payout contract", "opened": "2026-07-19", "effect": "classification is size-inference (±8%); amber zone larger than it needs to be", "unlocks": "exact payout types — most of the amber zone becomes fact"},
    {"missing": "Creator figures are per wallet, not per creator", "opened": "2026-09-15", "effect": "the chain shows wallets only: a creator may hold several wallets, so creator-wallet counts on this page are an upper bound on creators and every per-wallet check is a lower bound", "unlocks": "per-creator economics (platform-side grouping) — retires the farming debate with data"},
    {"missing": "Explanation for a small MENTE balance gap", "opened": "2026-07-19", "effect": "the treasury's on-chain MENTE balance differs from its recorded transfers by ~88K MENTE (~1.2% of MENTE-era flow, ~$1,250); it is NOT a burn (owner, 2026-09-27)", "unlocks": "fully reconciled MENTE accounting"},
    {"missing": "Manual-support wallet scope", "opened": "2026-07-19", "effect": "the $50K manual-support wallet (separate custody) is invisible to this dashboard", "unlocks": "whole-treasury view; no separate manual attestation needed"},
]
guard["dist_pace"] = dist_pace

phase("guided_view")
# ================= COLLECTOR OUTFLOW — recycle vs idle sink =================
# Collected MENTE used to recycle back into this treasury daily. On 2026-06-19 that
# leg was redirected to a holding wallet that has never sent anything out. Both legs
# are measured here so the handover (and the fact the loop no longer closes) is visible.
SINK = "0xf0961686bC71B8A1f42E7888bD8160e9B6240f40"
sink = None
_sink_saved_rows = {direction:list(rows_) for direction,rows_ in STATE.get("sink",{}).get("rows",{}).items()}
_sink_saved_xcheck = dict(STATE.get("xcheck",{}))
try:
    if OFFLINE:
        raise RuntimeError("offline — sink/rebate reused from prior data.json below")
    SINK_GENESIS_BLOCK = 47_400_000  # 2026-06-16, safely before the sink's first sweep (Jun 19)
    SINK_XC_BUDGET = 50_000          # per-run cap on the chain cross-check (~25 calls; steady state ~3)
    SINK_XC_LAG = 30                 # never bank the reorg-able tip as scanned
    # The sink leg used to be uncached "because it's small (~1 tx/day)". Small
    # in ROWS, not in work: every run re-walked its whole v2 history, and on any
    # v2 500 the fallback rescanned ~3.3M blocks from genesis with eth_getLogs.
    # Profiled 2026-08-31 at 554.8s — the single largest phase of a 1360s run,
    # and Blockscout v2 500s often enough that this is the normal case, not an
    # outage case.
    # So the sink now banks its rows in STATE (day_rates.json — an EXISTING
    # committed file, so no new artifact and no PUBLISH_EXTRA entry), exactly
    # like every other crawl leg, and resumes instead of restarting.
    # Redaction: the banked row deliberately does NOT carry the counterparty
    # address. The only thing any consumer asks of it is "was this the
    # collector?", so that question is answered at fetch time and stored as a
    # bool. day_rates.json is a PUBLIC artifact; this keeps unknown swap
    # counterparties (DEX routers, DATops wallets) out of it entirely — strictly
    # less exposure than the pre-cache code, which held them in memory only.
    _sink_st = STATE.setdefault("sink", {}).setdefault("rows", {})
    def _sink_row(ts, val, cp, blk, k):
        return {"ts": ts[:19], "val": val, "col": cp.lower() == COLLECTOR.lower(),
                "blk": blk, "k": k}
    def _sweep(direction):
        _public_leg(SINK,direction,[TOKENS["MENTE"]["addr"]])
        cached = _sink_st.get(direction) or []
        seen = {r["k"] for r in cached}
        # cached is stored newest-first; with an EMPTY cache newest is "" and the
        # overlap test below can never fire, so a first/seeding run walks the
        # full page range exactly as the uncached code did.
        newest = cached[0]["ts"] if cached else ""
        acc, params = [], ""
        try:
            for _ in range(20):
                dd = get(f"https://base.blockscout.com/api/v2/addresses/{SINK}/token-transfers?filter={direction}" + params)
                b = dd.get("items", [])
                acc += [_sink_row(i["timestamp"],
                                  int(i["total"]["value"]) / 10 ** int(i["total"].get("decimals") or DECIMALS["MENTE"]),
                                  (i["from"] if direction == "to" else i["to"])["hash"],
                                  i.get("block_number", 0), key(i))
                        for i in b if i["token"].get("address_hash", "").lower() == TOKENS["MENTE"]["addr"]]
                # same overlap rule as every other leg: stop once this page is
                # entirely older than what is already banked.
                if not b or not dd.get("next_page_params") or (cached and b[-1]["timestamp"][:19] < newest):
                    break
                params = "&" + "&".join(f"{k}={v}" for k, v in dd["next_page_params"].items())
                _network_sleep(0.1)
        except Exception as _e:
            # v2 down — go to the chain, but resume from the highest block this
            # leg has already SCANNED, not from genesis. Two candidates, take
            # the later: the newest banked row's block, and the xcheck cursor.
            # The cursor matters because the sink is ~1 tx/day: without it a
            # week-quiet sink resumes from a week-old row and rescans ~300k
            # blocks every run, even though every one of them was already
            # scanned and found empty. "Found nothing" is a result worth
            # banking, and only the cursor records it.
            _xn = "sink_" + direction
            _resume = xcheck_from(_xn, max([r.get("blk", 0) for r in cached]
                                           + [SINK_GENESIS_BLOCK]))
            print(f"sink v2 fetch failed ({_e}) — eth_getLogs fallback from block {_resume}")
            _head = int(_scan_rpc("eth_blockNumber", []), 16)
            acc = [_sink_row(i["timestamp"],
                             int(i["total"]["value"]) / 10 ** DECIMALS["MENTE"],
                             (i["from"] if direction == "to" else i["to"])["hash"],
                             i.get("block_number", 0), key(i))
                   for i in rpc_transfer_fallback(SINK, direction, [TOKENS["MENTE"]["addr"]],
                                                  _resume, _head, skip_keys=seen)]
            xcheck_done(_xn, _head)
        else:
            # Chain cross-check, EVERY run (2026-09-28). Blockscout's index has
            # silently dropped sink sweeps: 26/27 Sep 2026 showed 275 and 18,147
            # MENTE where the chain has 94,911 and 86,726 — enough to overstate
            # the 40% audit's shortfall by ~80K MENTE. eth_getLogs from a banked
            # cursor, skipping keys already held, adds only what the index
            # missed. History from the sink's genesis was seeded once, locally
            # (2026-09-28); each run then scans from the banked cursor — about
            # one run's worth of blocks plus overlap — capped at SINK_XC_BUDGET.
            _xn = "sink_xc_" + direction
            try:
                # no cursor (fresh STATE) -> re-verify the last day only, like
                # every other leg; history was seeded once from the sink's genesis
                _xs = xcheck_from(_xn, max(SINK_GENESIS_BLOCK,
                                           max([r.get("blk", 0) for r in cached] + [0]) - XCHECK_WINDOW))
                _tip = int(_scan_rpc("eth_blockNumber", []), 16) - SINK_XC_LAG
                _xe = min(_tip, _xs + SINK_XC_BUDGET)
                if _xe < _xs:
                    from public_scan import ScanIncomplete
                    raise ScanIncomplete("sink finalized coverage behind saved cursor")
                if _xe >= _xs:
                    _have = seen | {r["k"] for r in acc}
                    _miss = [_sink_row(i["timestamp"],
                                       int(i["total"]["value"]) / 10 ** DECIMALS["MENTE"],
                                       (i["from"] if direction == "to" else i["to"])["hash"],
                                       i.get("block_number", 0), key(i))
                             for i in rpc_transfer_fallback(SINK, direction, [TOKENS["MENTE"]["addr"]],
                                                            _xs, _xe, skip_keys=_have)]
                    if _miss:
                        print(f"sink {direction}: {len(_miss)} transfer(s) the index missed, added from the chain")
                    acc += _miss
                    xcheck_done(_xn, _xe)
            except Exception as _xe_err:
                # never let the cross-check blank the section: the cursor is
                # untouched, so the next run retries the same span
                print(f"sink {direction}: chain cross-check incomplete ({type(_xe_err).__name__})")
                raise
            acc = [r for r in acc if r.get("blk",0) <= _RPC_LAST_THROUGH]
        merged, _mk = list(cached), set(seen)
        for r in acc:
            if r["k"] not in _mk:
                _mk.add(r["k"])
                merged.append(r)
        merged.sort(key=lambda r: r["ts"], reverse=True)
        _sink_st[direction] = merged
        return merged

    _public_leg(SINK,"to",[TOKENS["MENTE"]["addr"]])
    _public_leg(SINK,"from",[TOKENS["MENTE"]["addr"]])
    def _sweep_pair():
        # Bank neutral progress for both directions before the existing pair
        # rollback decides whether either can enter financial figures.
        results, errors = {}, []
        for direction in ("to", "from"):
            try:
                results[direction] = _sweep(direction)
            except Exception as error:
                errors.append(error)
        if errors:
            raise errors[0]
        return results["to"], results["from"]
    _in, _out = _sweep_pair()
    _sd = defaultdict(float)
    for r in _in:
        if r["col"]:
            _sd[r["ts"][:10]] += r["val"]
    _rd = defaultdict(float)                       # the old leg: collector -> treasury
    for f in inflows:
        if f["from"].lower() == COLLECTOR.lower():
            _rd[f["ts"][:10]] += f["val"]
    _ci = defaultdict(float)                       # collector intake, for the sweep rate
    for c in (cog if "cog" in dir() else []):
        _ci[c["ts"][:10]] += c["val"]
    # collector's own MENTE balance — the ~60% that never leaves under either route
    _bal = None
    try:
        for _b in get(f"https://base.blockscout.com/api/v2/addresses/{COLLECTOR}/token-balances"):
            if (_b.get("token") or {}).get("address_hash", "").lower() == TOKENS["MENTE"]["addr"]:
                _bal = int(_b["value"]) / 10 ** int(_b["token"]["decimals"])
    except Exception as _e:
        print("collector balance v2 fetch failed, trying eth_call:", _e)
        try:
            _res = rpc("eth_call", [{"to": TOKENS["MENTE"]["addr"],
                                     "data": "0x70a08231" + "0" * 24 + COLLECTOR[2:].lower()}, "latest"])
            _bal = int(_res, 16) / 10 ** DECIMALS["MENTE"]
        except Exception as _e2:
            print("collector balance fallback failed:", _e2)

    # --- rebate-wallet monitor (Po, 2026-08-20): the sink is the Minds Rebate
    # wallet. DATops is expected to swap its accumulated MENTE to
    # MOCA roughly weekly — track both balances and the last swap (any MENTE
    # outflow), and flag when the swap is overdue so DATops can be reminded.
    def _erc20_bal(token_addr, holder):
        res = rpc("eth_call", [{"to": token_addr,
                                "data": "0x70a08231" + "0" * 24 + holder[2:].lower()}, "latest"])
        return int(res, 16) / 10 ** 18
    rebate = None
    try:
        _rb_mente = _erc20_bal(TOKENS["MENTE"]["addr"], SINK)
        _rb_moca = _erc20_bal(TOKENS["MOCA"]["addr"], SINK)
        _swaps = sorted({r["ts"][:10] for r in _out})
        _last_swap = _swaps[-1] if _swaps else None
        _days_since = ((datetime.now(timezone.utc).replace(tzinfo=None)
                        - datetime.strptime(_last_swap, "%Y-%m-%d")).days
                       if _last_swap else None)
        _mrate0 = RATE.get("MENTE") or TOKENS["MENTE"]["fallback_rate"]
        # overdue = no swap for >8 days (weekly cadence + 1 day slack) while a
        # material MENTE pile (>= $500) sits unswapped
        rebate = {"bal_mente": round(_rb_mente, 1), "bal_moca": round(_rb_moca, 1),
                  "bal_mente_usd": round(_rb_mente * _mrate0, 0),
                  "bal_moca_usd": round(_rb_moca * (RATE.get("MOCA") or TOKENS["MOCA"]["fallback_rate"]), 0),
                  "swap_days": _swaps, "last_swap": _last_swap,
                  "days_since_swap": _days_since,
                  "overdue": bool((_days_since is None or _days_since > 8)
                                  and _rb_mente * _mrate0 >= 500)}
    except Exception as _e:
        print("rebate balance fetch failed:", _e)

    _sdays, _rdays = sorted(_sd), sorted(_rd)
    if _sdays:
        # (sweep-rate ratios moved to the private edition, 2026-09-28)
        _rdaily = [d for d in _rdays if d >= "2026-05-21"]           # old route's daily-cadence phase
        # one continuous series across the boundary: intake vs each route
        _all_days = sorted(set(list(_ci) + _rdays + _sdays))
        _all_days = [d for d in _all_days if _rdays and d >= _rdays[0]]
        _mrate = RATE.get("MENTE") or TOKENS["MENTE"]["fallback_rate"]
        _pre = [v for d, v in _ci.items() if _rdaily and _rdaily[0] <= d <= _rdaily[-1]]
        _post = [v for d, v in _ci.items() if d >= _sdays[0]]
        sink = {"addr": SINK, "rebate": rebate,
                "days": len(_sdays), "first": _sdays[0], "last": _sdays[-1],
                "total": round(sum(_sd.values()), 2),
                "daily": [{"d": d, "val": round(_sd[d], 2)} for d in _sdays],
                "series": [{"d": d, "i": round(_ci.get(d, 0), 1),
                            "r": round(_rd.get(d, 0), 1), "s": round(_sd.get(d, 0), 1)}
                           for d in _all_days],
                "boundary": _sdays[0],
                "out_n": len(_out), "out_total": round(sum(r["val"] for r in _out), 2),
                "recycle_total": round(sum(_rd.values()), 2), "recycle_n": len(_rdays),
                "recycle_first": _rdays[0] if _rdays else None,
                "recycle_last": _rdays[-1] if _rdays else None,
                "recycle_span_days": (datetime.strptime(_rdays[-1], "%Y-%m-%d")
                                      - datetime.strptime(_rdays[0], "%Y-%m-%d")).days + 1 if _rdays else None,
                "collector_bal": round(_bal, 2) if _bal else None,
                "rate": _mrate,
                "intake_pre": round(statistics.mean(_pre)) if _pre else None,
                "intake_post": round(statistics.mean(_post)) if _post else None}
        # How far the sweep legs are proven against the chain (eth_getLogs
        # cursor, both directions). Days after this are Blockscout-only and may
        # be missing transfers; consumers must say so.
        try:
            _xc = min(STATE["xcheck"].get("sink_xc_to") or 0, STATE["xcheck"].get("sink_xc_from") or 0)
            sink["chain_verified_through"] = block_ts(_xc)[:19] if _xc else None
        except Exception:
            sink["chain_verified_through"] = None

except Exception as e:
    print("sink fetch failed:", e)
    if not OFFLINE:
        STATE.setdefault("sink",{})["rows"] = _sink_saved_rows
        STATE["xcheck"] = _sink_saved_xcheck
        with open(os.path.join(HERE,"data.json")) as previous:
            _saved_sink = json.load(previous)
            sink = _saved_sink.get("sink")
            _LAST_GOOD_SECTION_CLOCKS["sink"] = _saved_sink["scope"]["generated_iso"]
if not OFFLINE and not data_complete:
    with open(os.path.join(HERE,"data.json")) as previous:
        _saved_sink = json.load(previous)
        sink = _saved_sink.get("sink")
        _LAST_GOOD_SECTION_CLOCKS["sink"] = _saved_sink["scope"]["generated_iso"]
if OFFLINE:
    # the sink has no local cache (small, ~1 tx/day) — reuse the previous
    # run's published block wholesale, rebate monitor included.
    sink = PREV.get("sink")
# Public/private split (2026-09-28, Po): the sink block publishes the raw daily
# on-chain flows only — intake `i`, one-off inflows `o` (single transfers
# >= SINK_ONE_OFF_MIN MENTE: treasury/ops funding moves, not user spend), the
# old-route recycle `r` and the Rebate sweep `s`. The 40% contractual term,
# expected-vs-delivered and the shortfall are computed only in the private
# edition (treasury-console, behind Cloudflare Access). Applied on both the
# live and the offline path, so a reused PREV block is stripped too.
SINK_ONE_OFF_MIN = 10_000
SINK_PRIVATE_KEYS = ("contract", "share_median", "share_cum", "recycle_share_cum")
if sink:
    for _k in SINK_PRIVATE_KEYS:
        sink.pop(_k, None)
    _oo = defaultdict(float)
    for c in (cog if "cog" in dir() else []):
        if c["val"] >= SINK_ONE_OFF_MIN:
            _oo[c["ts"][:10]] += c["val"]
    for _row in sink.get("series") or []:
        _row["o"] = round(_oo.get(_row["d"], 0), 1)

phase("sink_rebate")
# ================= ADDRESS REGISTRY =================
# Every material participant in the loop, with the FULL address. The rest of the
# page truncates to 0xXXXXXXXX…XXXX, which is unsafe here: the collector has a
# poisoning mimic that is identical under that truncation. Built from the pinned
# constants + KNOWN, then auto-extended with any high-volume counterparty that
# has no label yet, so the panel stays complete as new wallets appear.
def _reg(addr, role, group, warn=False):
    return {"addr": addr, "role": role, "group": group, "warn": warn}

registry = [
    _reg(WALLET, "Treasury Distribution wallet — the subject of this dashboard", "Treasury"),
    _reg(COLLECTOR, "Cognition Credits collector — minds pay MENTE here per request; recycled to treasury until 2026-06-18, now swept to the Rebate wallet below, which returns it to the treasury reserve", "Collector"),
    _reg(TOKENS["MENTE"]["addr"], "MENTE token contract — the current cognition credit", "Token contracts"),
    _reg(TOKENS["MOCA"]["addr"], "MOCA token contract — counted by USD value, auto-swaps to MENTE", "Token contracts"),
    _reg("0xea87169699dabd028a78d4b91544b4298086baf6", "SWARM token contract — generation-1 credit (Ethoswarm), migrated ~Apr 2026", "Token contracts"),
    _reg(MARKET_POOLS["MENTE"][0][0], "MENTE price-oracle pool — base leg", "Liquidity"),
    _reg(MARKET_POOLS["MOCA"][0][0], "MOCA/MENTE pool — LP'd by treasury; price oracle", "Liquidity"),
    _reg("0x1c5ebb794335b72d773df2fd8f80f3d1afbb75dd", "Gas funder — sends ETH slivers so cognition spends are gasless for users", "Infrastructure"),
    _reg("0x7b85e278a7446d8349b066e835d3057d895aecff", "Registration-era gas funder (historic)", "Infrastructure"),
    _reg("0x8004a169fb4a3325136eb29fa0ceb6d2e539a432", "AgentIdentity registry — ERC-8004 era (historic, economically inert)", "Infrastructure"),
    # Funding-source roles are structural placeholders — the identity map is
    # private (moca-ledger-private:labels/). Mimic warnings name no victim.
    _reg("0x4d3021a52b31ffafde3c46450d02c72807c3a178", f"{in_label('0x4d3021a52b31ffafde3c46450d02c72807c3a178')[0] or 'Funding wallet'} — manual MOCA top-ups", "Funding sources"),
    _reg("0xf605dbb5626dfc1448cee33e2e1221103021468f", f"{in_label('0xf605dbb5626dfc1448cee33e2e1221103021468f')[0] or 'Funding wallet'} — primary MENTE funder", "Funding sources"),
    _reg(RESERVE, "Treasury reserve — funds moved out 2026-08-25 and returned 2026-09-04/11/18; inflows from here are returns of parked funds, not refills", "Treasury"),
    _reg(SINK, "Minds Rebate wallet — receives the daily 40% MENTE sweep from the collector since 2026-06-19; DATops swaps its MENTE to MOCA on a weekly cadence", "Collector"),
    _reg("0x63c0c19a282a1B52b07dD5a65b58948A07DAE32B", "EIP-7702 delegator implementation the treasury EOA delegates to", "Infrastructure"),
    _reg("0x45d0cEAd7c0a2E1a0528C4131A2d95DE9a394839", f"{in_label('0x45d0cEAd7c0a2E1a0528C4131A2d95DE9a394839')[0] or 'Funding wallet'} — early MENTE funder (Apr 2026)", "Funding sources"),
    _reg("0xbDCb95A80d4C770fa811B1FAF0bb4Cf204d310b5", f"{in_label('0xbDCb95A80d4C770fa811B1FAF0bb4Cf204d310b5')[0] or 'Funding wallet'} — early MENTE funder (Apr–May 2026)", "Funding sources"),
    _reg("0x0a2854Fbbd9B3Ef66F17d47284E7f899b9509330", "Swap counterparty — took 72k MENTE, returned 112k MOCA; venue unconfirmed", "Liquidity"),
    _reg("0xd8506866faadfdcfb9600479ba7dc652a203f111", "known mimic — do not copy", "Warnings", True),
    _reg("0x9a95a47a4f90c9c14ae8e3a9c37e822ed0e5a07f", "known mimic — do not copy", "Warnings", True),
]
# Curated additions require the same pre-reviewed public exemptions as the
# publication guard. Factual rankings remain complete; private monitoring
# membership never controls whether a candidate enters this registry.
from check_publish import _allow_addrs as _registry_allow_addrs
_registry_reviewed = _registry_allow_addrs()
_have = {r["addr"].lower() for r in registry}
for _c in top_recip[:10]:                      # material outflow counterparties
    if (_c["addr"].lower() in _registry_reviewed
            and _c["addr"].lower() not in _have and not _c["label"]):
        registry.append(_reg(_c["addr"], f"Top recipient — ${_c['usd']:,.0f} over {_c['n']} transfers · unlabeled", "Recipients"))
        _have.add(_c["addr"].lower())
for _c in in_sources[:10]:                     # material funding counterparties
    if (_c["addr"].lower() in _registry_reviewed
            and _c["addr"].lower() not in _have and not _c["label"]):
        registry.append(_reg(_c["addr"], f"Inflow source — ${_c['usd']:,.0f} over {_c['n']} transfers · unlabeled", "Funding sources"))
        _have.add(_c["addr"].lower())
for _a, _l in KNOWN.items():                   # anything labeled but not yet surfaced
    # "creator wallet" is a structural tag, not a curated call-out — putting
    # those wallets in the registry would single them out by name-lessness.
    if _a not in _have and _l != "creator wallet":
        registry.append(_reg(_a, _l, "Other labeled"))
        _have.add(_a)

# Truncation-collision detection. The page shortens addresses two ways: tables
# use 0x + 6 hex …4 (0xd85096…f111), the flow diagram and prose use 0x + 4 hex …4
# (0xd850…f111). The collector and its mimic are distinguishable in the first
# form but IDENTICAL in the second — which is the form a reader is most likely
# to copy. Flag against the shortest form actually rendered.
_all = [r["addr"] for r in registry] + [c["addr"] for c in top_recip] + [c["addr"] for c in in_sources]
_short, _long = defaultdict(set), defaultdict(set)
for _a in _all:
    _short[_a[:6].lower() + _a[-4:].lower()].add(_a.lower())
    _long[_a[:8].lower() + _a[-4:].lower()].add(_a.lower())
for _r in registry:
    _a = _r["addr"]
    if len(_long[_a[:8].lower() + _a[-4:].lower()]) > 1:
        _r["collision"] = "table"      # ambiguous even in the 0xXXXXXX…XXXX table form
    elif len(_short[_a[:6].lower() + _a[-4:].lower()]) > 1:
        _r["collision"] = "short"      # ambiguous in the 0xXXXX…XXXX diagram/prose form

# ---- executive summary (Cycle-3 Loop 3, item 1) ----
# Plain-English block above the hero strip, computed HERE from the SAME
# facts_window values the page renders — the page only injects the text,
# never recomputes it (tests/test_parity.py holds the sentences' $ figures
# to facts_window values to the cent). Degraded-aware: if the page's
# staleness banner would show (data age > 90 min — only possible on an
# --offline rebuild of old state, since a live run stamps generated=now),
# the block leads with a "Data is N hours old" sentence. Deliberately NO
# anomaly/detector content beyond what the pattern panel already publishes
# (verdict 12a) — and none is included at all.
_w7 = facts["windows"][1]
_require(_w7["label"] == "7d", "facts.windows[1] is no longer the 7d window")
_bal_pub = treasury_total(facts["balance_usd"])
_g7 = _w7["groups"]
# X2 (2026-09-15): the sentence names the groups, never a hand-typed figure —
# every $ below is a facts_window group sum (test_parity holds them to the
# cent) and the runway is facts.float on TOTAL outflow. "creator wallets",
# never "creators": the chain sees wallets.
_parts = [f"${_g7['skill_rewards']['usd']:,.2f} skill rewards to {_g7['skill_rewards']['wallets']:,} creator wallets",
          f"${_g7['credit_grants']['usd']:,.2f} credit grants",
          f"${_g7['system_topups']['usd']:,.2f} system free top-ups",
          f"${_g7['topups_delivered']['usd']:,.2f} top-ups delivered",
          f"${_g7['ops']['usd']:,.2f} ops"]
if _g7["micro"]["usd"]:
    _parts.append(f"${_g7['micro']['usd']:,.2f} dust")
_exec_sent = [f"In the last 7 days ${_w7['out_usd']:,.2f} left the treasury across "
              f"{_w7['out_tx']:,} transfers — " + " · ".join(_parts) + "."]
_ff = facts["float"]
if _bal_pub is None:
    _exec_sent.append("The wallet balance is unavailable.")
elif _bal_pub > 0 and _ff["days_7d_pace"]:
    _drv = _ff.get("driver_24h")
    _exec_sent.append(f"The wallet holds ${_bal_pub:,.2f} — about {_ff['days_7d_pace']:,.1f} days at the 7-day pace"
                      + (f" ({_ff['days_24h_pace']:,.1f} at yesterday's)" if _ff.get("days_24h_pace") else "")
                      + (f", driven by {_drv['label'].lower()} ({_drv['share_pct']:g}% of the last 24h)" if _drv else "")
                      + ".")
else:
    _exec_sent.append(f"The wallet holds ${_bal_pub:,.2f}.")
_exec_sent.append("Chain-recorded; size labels are inferred (±8% v1 · ±12% v2).")
_exec_age_h = (datetime.now(timezone.utc) - now).total_seconds() / 3600
_exec_degraded = _exec_age_h > freshness.STALE_MINUTES / 60   # the page banner's threshold (freshness.py)
if _exec_degraded:
    _exec_sent.insert(0, f"Data is {round(_exec_age_h)} hours old — figures may lag.")
exec_summary = {"text": " ".join(_exec_sent), "degraded": _exec_degraded,
                "data_age_hours": round(_exec_age_h, 1)}

# schema_version 2 (2026-08-30): identity labels redacted from all public
# fields; transfers_export.csv dropped counterparty_label. See CONSUMERS.md.
# schema_version 3 (2026-09-15): infer.legacy_public -> system_topup_public
# (fine label "$1 system free top-up"), infer.creators / guard status counts /
# facts.cognition.funding_split / rewards_v2.cap_on_utc + implied_user_spend
# / server.subsidy_ratio removed; facts.float, facts.creator_wallets,
# facts_window.groups, hourly.g added. See CONSUMERS.md §5.
# schema_version 5 (2026-09-28): sink.contract / share_median / share_cum /
# recycle_share_cum removed (the 40% interpretation moved to the private
# edition); sink.series[].o and sink.chain_verified_through added.
data = {"schema_version": 5,
        "scope": scope, "facts": facts, "infer": infer, "server": server, "stripe_snap": stripe_snap,
        "insights": insights, "open_items": open_items, "gaps": gaps, "registry": registry, "sink": sink,
        "exec_summary": exec_summary}
# Reconcile the producer's two outbound inventories and pin raw balances to
# their common chain anchor. An absent observation is never carried forward.
data["facts"]["token_flow_snapshot"] = None
if not OFFLINE and data_complete and _TREASURY_OUT_PROOF:
    import token_flow_snapshot
    # Optional evidence must fit inside both the build's remaining network
    # allowance and a small allowance of its own.
    _prior_network_deadline = _NETWORK_DEADLINE
    _flow_deadline = time.monotonic() + 25
    _NETWORK_DEADLINE = min(_prior_network_deadline or _flow_deadline, _flow_deadline)
    def snapshot_rpc(method, params):
        # Request strict JSON-RPC envelope checking; observe validates the
        # per-method block header, chain identifier or fixed-width balance.
        return rpc(method, params, tries=1, validate_result=lambda call, value: value is not None)

    try:
        data["facts"]["token_flow_snapshot"] = token_flow_snapshot.observe(*_TREASURY_OUT_PROOF, full, snapshot_rpc)
    except Exception as exc:
        print("Block-pinned token flow observation unavailable:", type(exc).__name__)
    finally:
        _NETWORK_DEADLINE = _prior_network_deadline
        _TREASURY_OUT_PROOF = None
data['scope']['price_observations'] = _PRICE_OBSERVATIONS
with open(os.path.join(HERE,'price_observations.json'),'w') as _price_file:
    json.dump(_PRICE_OBSERVATIONS,_price_file,separators=(',',':'),allow_nan=False)

# machine-readable copy of exactly what the page embeds — alerts.py/notify.py
# read this instead of regex-scraping index.html (council item 3, 2026-08-28).
# Strict subset of the public page, so it exposes nothing new.
if globals().get("_RPC_SCAN_INVALID"):
    raise RuntimeError("invalid public scan proof; publication stopped")
if not OFFLINE and _PUBLIC_SCANNER is not None:
    data["scope"]["build_generated_iso"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if not data_complete:
        data["scope"]["balance_observations"] = _BALANCE_OBSERVATIONS
    data["scope"]["source_coverage"] = {"coverage_ok":bool(data_complete and all(leg.get("complete") for leg in _PUBLIC_SCANNER.last.values())),"pending":list(_PUBLIC_SCANNER.last.values()),"last_good_sections":dict(_LAST_GOOD_SECTION_CLOCKS)}
    data["scope"]["source_coverage"]["treasury_complete"] = bool(data_complete)
    data["scope"]["complete"] = data["scope"]["source_coverage"]["coverage_ok"]
json.dump(data, open(os.path.join(HERE, "data.json"), "w"), default=str)

write_state("after_data_json")

phase("registry+data.json")
# --- per-tx export with rate provenance ---
# Full history is published as ONE FILE PER UTC MONTH (exports/transfers-
# YYYY-MM.csv, 2026-09-27). The single all-history file had reached 31 MB,
# +0.6 MB/day, and would have tripped refresh.yml's 50 MB guard ~27 Oct,
# failing every refresh. Rows are sorted by (timestamp, direction, tx_hash,
# log_index) so a closed month is byte-stable run to run — only the open
# month is rewritten. transfers_export.csv keeps its URL as the trailing
# 7 days (the page's download link). Same 13-column header everywhere.
CSV_HEADER = ["timestamp_utc", "direction", "token", "amount", "rate_usd", "rate_source", "usd", "size_band", "counterparty", "tx_hash", "log_index", "class_coarse", "class_fine"]
# class_coarse/class_fine speak classify_usd's canonical vocabulary so an
# auditor can tie every CSV row to the page fine_table and the Telegram
# digest without re-implementing the taxonomy; log_index completes the
# (tx_hash, log_index) primary key for multi-transfer transactions.
# schema v2: no counterparty_label column — identity labels are private.
_csv_rows = [[r["ts"], "OUT", r["tok"], f"{r['val']:.6f}", f"{r['rate']:.8f}", r["rsrc"], f"{r['usd']:.4f}",
              BAND_LABEL[band(r["usd"], r["ts"])], r["to"], r["tx"],
              r.get("li", ""), r.get("cat", ""), r.get("fine", "")] for r in rows]
_csv_rows += [[f["ts"], "IN", f["tok"], f"{f['val']:.6f}", f"{f['rate']:.8f}", f["rsrc"], f"{f['usd']:.4f}",
               "", f["from"], f["tx"], f.get("li", ""), "", ""] for f in inflows]
_csv_rows.sort(key=lambda x: (x[0], x[1], x[9], str(x[10])))
EXPORT_DIR = os.path.join(HERE, "exports")
os.makedirs(EXPORT_DIR, exist_ok=True)
_by_month = {}
for x in _csv_rows:
    _by_month.setdefault(x[0][:7], []).append(x)
def _write_csv(path, rs):
    tmp = path + ".tmp"
    with open(tmp, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(CSV_HEADER)
        w.writerows(rs)
    os.replace(tmp, path)
for _m, _rs in _by_month.items():
    _write_csv(os.path.join(EXPORT_DIR, f"transfers-{_m}.csv"), _rs)
_write_csv(os.path.join(HERE, "transfers_export.csv"), [x for x in _csv_rows if x[0] > cut7])
phase("export_csv")
# --- snapshot history (append-only; git history is the immutable trail) ---
# NOT appended on --offline rebuilds: stats_history's timestamp cadence is
# the weekly digest's refresh-uptime measurement (Cycle-3 Loop 3, item 3),
# and an offline rebuild is not a scheduled refresh — appending would fake
# uptime (and duplicate the pinned timestamp).
hist_path = os.path.join(HERE, "stats_history.json")
hist = json.load(open(hist_path)) if os.path.exists(hist_path) else []
if not OFFLINE:
    hist.append({"ts": now.strftime("%Y-%m-%dT%H:%M"),
                 "recon": {s: {"delta": recon[s]["delta"], "drift": recon[s]["drift"]}
                           for s in TOKENS if recon.get(s)},
                 "invoke": S["tot"]["invoke"]["n"], "equip": S["tot"]["equip"]["n"],
                 "growth": S["tot"]["growth"]["n"],
                 "moca": round(sum(r["val"] for r in rows if r["tok"] == "MOCA"), 1),
                 "creators": S["creators_n"], "rate": RATE["MOCA"],
                 "balance": round(BALANCE["MOCA"], 1) if BALANCE["MOCA"] is not None else None,
                 "mente_balance": round(BALANCE["MENTE"], 1) if BALANCE.get("MENTE") is not None else None,
                 # since 2026-09-15: days of float at the 7-day TOTAL-outflow pace
                 # (facts.float.days_7d_pace) — the one runway (CONSUMERS.md)
                 "runway7": runway7, "runway_adj": runway7})
    json.dump(hist, open(hist_path, "w"))


phase("stats_history")
def _inline_json(obj):
    """JSON for a <script> body: a "</" inside any string (a token name, a
    label) would otherwise close the script tag early. JS reads "<\\/" as "</"."""
    return json.dumps(obj).replace("</", "<\\/")



# The full page renders to full.html: committed and tested like before, but
# NOT served — _config.yml excludes it from GitHub Pages. The private edition
# (Cloudflare Access) renders the same template.html over the public data.json
# with names joined in the viewer's browser. index.html is the one-screen
# public summary (template_public.html). Legacy view retired 2026-09-28.
tpl = open(os.path.join(HERE, "template.html")).read()
# the header CSV link states its size — it is a 30+ MB download (audit F1)
_csv_mb = os.path.getsize(os.path.join(HERE, "transfers_export.csv")) / 1e6
tpl = tpl.replace("__STALE_MIN__", str(freshness.STALE_MINUTES))   # ONE threshold: freshness.py
tpl = tpl.replace("__CSV_MB__", f"{_csv_mb:.0f} MB" if _csv_mb >= 1 else f"{_csv_mb:.1f} MB")
out = os.path.join(HERE, "full.html")
open(out, "w").write("<!doctype html>\n<html lang=\"en\">\n" + tpl.replace("/*__DATA__*/", _inline_json(data)) + "\n</html>")
print("wrote", out, "| rows:", len(rows), "| range:", facts["range"], "| recon:", recon)

# Public summary: a strict subset of data.json, nothing computed here that
# data.json does not already carry (util.public_summary; test_render_exec).
_pub = public_summary(data)
ptpl = open(os.path.join(HERE, "template_public.html")).read().replace("__STALE_MIN__", str(freshness.STALE_MINUTES))
open(os.path.join(HERE, "index.html"), "w").write(
    "<!doctype html>\n<html lang=\"en\">\n" + ptpl.replace("/*__DATA__*/", _inline_json(_pub)) + "\n</html>")
print("wrote index.html (public summary)")

phase("render_pages")
# ================= COUPON DISTRIBUTOR — claim page =================
# A SECOND wallet, funded outside the treasury and never touching it: block
# 48,303,358 is a mint from 0x0…0 (LayerZero bridge mint pattern) straight to
# this wallet, and every outbound row since is a coupon claim. It gets its own
# page, its own shards and its own coupon_data.json — the treasury data.json
# contract is untouched. MOCA only. Claims are NOT payouts, so classify.py's
# taxonomy is deliberately not applied; the only thing shared is pin_rate, so
# USD here and USD on the main page can never come from two pricing paths.
COUPON_WALLET = "0xb15afc65532f8ec4d39db521ad7eb5b9e9ef5acf"
COUPON_FROM_BLOCK = 48_300_000
COUPON_HEAD_LAG = 30          # blocks left uncrawled at the tip (reorg lag)
COUPON_GENESIS = "2026-07-07"
COUPON_BASE = f"https://base.blockscout.com/api/v2/addresses/{COUPON_WALLET}/token-transfers?filter=from"
CP_OUT_DIR = os.path.join(HERE, "coupon_out")
CP_IN_DIR = os.path.join(HERE, "coupon_in")
PREV_COUPON = None
if OFFLINE:
    _cp_prev = os.path.join(HERE, "coupon_data.json")
    if not os.path.exists(_cp_prev):
        raise SystemExit("FATAL: --offline needs an on-disk coupon_data.json from a previous run")
    PREV_COUPON = json.load(open(_cp_prev))

# Incremental cursor, persisted next to the other non-rate crawl state in
# day_rates.json. It records the highest block banked per direction, capped
# COUPON_HEAD_LAG behind head so a reorg-able tip is never recorded as
# crawled. The crawl resumes from max(newest cached block, COUPON_FROM_BLOCK)
# — the same overlap rule the treasury legs use — and the cursor is the
# durable record of that point: a cursor running AHEAD of the cache means
# rows were lost, and the line below says so instead of silently re-crawling.
cp_cursor = STATE.setdefault("coupon", {}).setdefault("next_block", {})
if OFFLINE:
    cp_full = shards.load(CP_OUT_DIR)
    cp_full_in = shards.load(CP_IN_DIR)
    cp_complete = bool((PREV_COUPON.get("scope") or {}).get("complete", True))
    print(f"OFFLINE: coupon cache {len(cp_full)} out / {len(cp_full_in)} in, "
          f"complete={cp_complete} (carried from prior run)")
cp_head = None
phase("coupon_setup")
if not OFFLINE:
    print(f"coupon leg: verified_from={STATE['coupon'].get('verified_from')} "
          f"cursor={cp_cursor} xcheck={{'out': {STATE['xcheck'].get('coupon_out')}, "
          f"'in': {STATE['xcheck'].get('coupon_in')}}} logs_chunk={LOGS_CHUNK[0]}")
    _public_leg(COUPON_WALLET,"from",[TOKENS["MOCA"]["addr"]])
    _public_leg(COUPON_WALLET,"to",[TOKENS["MOCA"]["addr"]])
    try:
        cp_head = int(_scan_rpc("eth_blockNumber", []), 16) - COUPON_HEAD_LAG
    except Exception as e:
        print("DATA-QUALITY: coupon head-block fetch failed, crawling to tip:", e)
    _COUPON_STAGE = []
    _coupon_old_out,_coupon_old_in = shards.load(CP_OUT_DIR),shards.load(CP_IN_DIR)
    _coupon_old_xcheck = dict(STATE.get("xcheck",{}))
    _coupon_old_cursor = dict(cp_cursor)
    _coupon_old_verified = dict(STATE["coupon"].get("verified_from",{}))
    with open(os.path.join(HERE,"coupon_data.json")) as previous:
        _LAST_COUPON = json.load(previous)
    cp_full, cp_new, cp_ok = refresh_cache(
        COUPON_BASE, CP_OUT_DIR, pages=60, wallet=COUPON_WALLET,
        token_addrs=[TOKENS["MOCA"]["addr"]], from_block=COUPON_FROM_BLOCK,
        to_block=cp_head)
    phase("coupon_crawl_out")
    cp_full_in, cp_new_in, cp_ok_in = refresh_cache(
        COUPON_BASE.replace("filter=from", "filter=to"), CP_IN_DIR, pages=60,
        wallet=COUPON_WALLET, token_addrs=[TOKENS["MOCA"]["addr"]],
        from_block=COUPON_FROM_BLOCK, to_block=cp_head)
    phase("coupon_crawl_in")
    cp_complete = cp_ok and cp_ok_in
    for _dir, _rows_, _okk in (("out", cp_full, cp_ok), ("in", cp_full_in, cp_ok_in)):
        _banked = max([i.get("block_number", 0) for i in _rows_] + [COUPON_FROM_BLOCK])
        _prev_cur = cp_cursor.get(_dir)
        if _prev_cur and _prev_cur > _banked + 1:
            print(f"DATA-QUALITY: coupon_{_dir} cursor {_prev_cur} is ahead of the "
                  f"newest banked block {_banked} — cache lost rows, re-crawling from cache")
        if _okk:
            cp_cursor[_dir] = min(_banked + 1, (cp_head + 1) if cp_head else _banked + 1)
    print(f"coupon: fetched {cp_new} new OUT / {cp_new_in} new IN, cache {len(cp_full)} out / "
          f"{len(cp_full_in)} in, complete={cp_complete}, cursor={cp_cursor}")

    # ONE-TIME COMPLETENESS PROOF, banked in STATE so it runs exactly once per
    # direction. A crawler that only reads Blockscout v2 cannot see v2's own
    # holes: the first coupon backfill (2026-08-31, during a v2 500-storm)
    # returned 820 of 822 claims — three transfers, each a high log_index in a
    # busy block (49,282,089 · 50,265,943 · 50,482,602), were simply absent
    # from every page, and only the private-ledger cross-check found them.
    # eth_getLogs is the independent second source (the same helper the outage
    # fallback uses), scanned across the WHOLE range once; after that
    # refresh_cache's trailing-24h cross-check carries the invariant forward.
    # A failure raises rather than banking the flag, so a hole is never frozen
    # into the cache by a leg that silently did not run.
    cp_verified = STATE["coupon"].setdefault("verified_from", {})
    for _dirn, _dirp in (("from", CP_OUT_DIR), ("to", CP_IN_DIR)):
        if cp_verified.get(_dirn) == COUPON_FROM_BLOCK:
            continue
        _cache = cp_full if _dirn == "from" else cp_full_in
        _seen = {key(i) for i in _cache}
        from public_scan import ScanIncomplete
        try:
            _add = [shards.slim(i) for i in
                    rpc_transfer_fallback(COUPON_WALLET, _dirn, [TOKENS["MOCA"]["addr"]],
                                          COUPON_FROM_BLOCK, cp_head, skip_keys=_seen)
                    if key(i) not in _seen]
        except ScanIncomplete:
            cp_complete = False
            continue
        if _add:
            _cache = sorted(_add + _cache, key=lambda i: i["timestamp"], reverse=True)
            _COUPON_STAGE.append((_dirp,_cache,{shards.month_of(r) for r in _add}))
            print(f"DATA-QUALITY: coupon '{_dirn}' full-range verification recovered "
                  f"{len(_add)} transfer(s) the v2 crawl never returned")
        _cache = [row for row in _cache if row.get("block_number",0) <= _RPC_LAST_THROUGH]
        cp_verified[_dirn] = COUPON_FROM_BLOCK
        if _dirn == "from":
            cp_full = _cache
        else:
            cp_full_in = _cache
    # Coupon valuation has its own clock and quote. Copies prevent either
    # coupon branch from mutating the already serialized Treasury facts.
    RATE, RATE_SRC = dict(RATE), dict(RATE_SRC)
    if cp_complete:
        now = datetime.now(timezone.utc)
        cut7 = (now-timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S")
        RATE["MOCA"] = _BALANCE_OBSERVATIONS["rate"]["MOCA"]
        RATE_SRC["MOCA"] = _BALANCE_OBSERVATIONS["rate_src"]["MOCA"]
        for path,staged,months in _COUPON_STAGE:
            shards.save(path,staged,months=months)
    else:
        cp_full,cp_full_in = _coupon_old_out,_coupon_old_in
        STATE["xcheck"] = _coupon_old_xcheck
        cp_cursor.clear(); cp_cursor.update(_coupon_old_cursor)
        cp_verified.clear(); cp_verified.update(_coupon_old_verified)
        now = datetime.strptime(_LAST_COUPON["scope"]["generated_iso"],"%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        cut7 = (now-timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S")
        RATE["MOCA"] = _LAST_COUPON["scope"]["rate"]
        RATE_SRC["MOCA"] = _LAST_COUPON["scope"]["rate_src"]
    # STATE was already written above, before this crawl existed in the run's
    # order; re-persist it so the cursor and the verification stamp survive.
    # Deliberately a SECOND write rather than moving the first one down: a
    # failure anywhere in this section must not cost the run its newly
    # computed closed-day rates.
    write_state("coupon_verify")
    phase("coupon_verify")

# Addresses are lowercased throughout this section (rows.py's reasoning: the
# v2 crawl returns EIP-55, the eth_getLogs legs return lowercase, and every
# aggregate here keys on the address).
def cp_norm(items, side):
    """Slimmed shard rows -> priced claim rows. MOCA only; other tokens sent
    to this wallet are kept raw in the shards and excluded here."""
    outr = []
    for i in items:
        if i["token"]["address_hash"].lower() != TOKENS["MOCA"]["addr"]:
            continue
        dec = int(i["total"].get("decimals") or DECIMALS["MOCA"])
        wei = int(i["total"]["value"])
        ts = i["timestamp"][:19]
        val = wei / 10 ** dec
        outr.append({"ts": ts, "wei": wei, "val": val,
                     "usd": val * pin_rate(STATE["day_rates"]["MOCA"], ts[:10], RATE["MOCA"]),
                     "addr": i[side]["hash"].lower(), "tx": i["transaction_hash"],
                     "li": i.get("log_index", ""), "blk": i.get("block_number", 0)})
    outr.sort(key=lambda r: r["ts"], reverse=True)
    return outr

cp_claims = cp_norm(cp_full, "to")
cp_in = cp_norm(cp_full_in, "from")
cp_excluded_in = len(cp_full_in) - len(cp_in)

# Display-only size buckets. NOT the payout taxonomy — claims are not payouts.
# Denominated in MOCA, not USD, because coupons are minted at fixed MOCA face
# values (three across the whole ledger: 1,170 / 5,550 / 6,195) while MOCA
# itself moved $0.0072–$0.0091 over the same days: a USD boundary would split
# ONE coupon size across two buckets on price drift alone. The two currently
# empty buckets are headroom, so a new face value lands somewhere legible
# instead of in a catch-all.
CP_BUCKETS = [("c1", "< 1,000 MOCA", 0.0), ("c2", "1,000–1,999", 1000.0),
              ("c3", "2,000–4,999", 2000.0), ("c4", "5,000–5,999", 5000.0),
              ("c5", "≥ 6,000", 6000.0)]
CP_BUCKET_KEYS = [b[0] for b in CP_BUCKETS]
CP_BUCKET_LABEL = {b[0]: b[1] for b in CP_BUCKETS}

def cp_bucket(val):
    hit = CP_BUCKETS[0][0]
    for bk, _lab, lo in CP_BUCKETS:
        if val >= lo:
            hit = bk
    return hit

cp_today = now.strftime("%Y-%m-%d")
cp_daily = []
for d in sorted({r["ts"][:10] for r in cp_claims} | {f["ts"][:10] for f in cp_in}):
    ds = [r for r in cp_claims if r["ts"][:10] == d]
    di = [f for f in cp_in if f["ts"][:10] == d]
    bn, bm, bu = Counter(), defaultdict(float), defaultdict(float)
    bw = defaultdict(set)
    for r in ds:
        b = cp_bucket(r["val"])
        bn[b] += 1; bm[b] += r["val"]; bu[b] += r["usd"]; bw[b].add(r["addr"])
    cp_daily.append({"d": d, "partial": d == cp_today,
                     "n": len(ds), "moca": round(sum(r["val"] for r in ds), 4),
                     "usd": round(sum(r["usd"] for r in ds), 2),
                     "claimants": len({r["addr"] for r in ds}),
                     "in_moca": round(sum(f["val"] for f in di), 4),
                     "in_usd": round(sum(f["usd"] for f in di), 2),
                     "buckets": {k: {"n": bn[k], "moca": round(bm[k], 2),
                                     "usd": round(bu[k], 2), "w": len(bw[k])} for k in bn}})

cp_recip = defaultdict(lambda: {"n": 0, "moca": 0.0, "usd": 0.0, "first": "9999", "last": "0"})
for r in cp_claims:
    a = cp_recip[r["addr"]]
    a["n"] += 1; a["moca"] += r["val"]; a["usd"] += r["usd"]
    a["first"] = min(a["first"], r["ts"]); a["last"] = max(a["last"], r["ts"])
cp_moca_out = sum(r["val"] for r in cp_claims)
cp_ranked = sorted(cp_recip.items(), key=lambda kv: -kv[1]["moca"])
# Top-N claimants: address + amount + count only. On-chain facts, publishable
# by the same rule as the main page's top_recipients — and NOTHING else: no
# label field exists on these rows, so none can be filled in later.
cp_top = [{"addr": a, "n": v["n"], "moca": round(v["moca"], 2), "usd": round(v["usd"], 2),
           "first": v["first"][:10], "last": v["last"][:10],
           "share": round(v["moca"] / cp_moca_out * 100, 2) if cp_moca_out else 0}
          for a, v in cp_ranked[:10]]
cp_max_claims_per_addr = max(
    (sum(1 for r in cp_claims if r["addr"] == a) for a in {r["addr"] for r in cp_claims}),
    default=0)
cp_top5_pct = (round(sum(v["moca"] for _a, v in cp_ranked[:5]) / cp_moca_out * 100, 1)
               if cp_moca_out else 0)
cp_top10_pct = (round(sum(v["moca"] for _a, v in cp_ranked[:10]) / cp_moca_out * 100, 1)
                if cp_moca_out else 0)

# inflow ledger: the bridge mint is the row whose sender is the zero address —
# a structural on-chain fact, deliberately NOT an identity label.
ZERO_ADDR = "0x" + "0" * 40
cp_in_agg = defaultdict(lambda: {"n": 0, "moca": 0.0, "usd": 0.0, "first": "9999", "last": "0"})
for f in cp_in:
    a = cp_in_agg[f["addr"]]
    a["n"] += 1; a["moca"] += f["val"]; a["usd"] += f["usd"]
    a["first"] = min(a["first"], f["ts"]); a["last"] = max(a["last"], f["ts"])
cp_inflows = sorted(({"addr": a, "n": v["n"], "moca": round(v["moca"], 2),
                      "usd": round(v["usd"], 2), "first": v["first"][:10],
                      "last": v["last"][:10],
                      "kind": "bridge mint" if a == ZERO_ADDR else "transfer"}
                     for a, v in cp_in_agg.items()), key=lambda x: -x["moca"])

# live balance — same eth_call helper the treasury uses, different holder
CP_BAL = None
if OFFLINE:
    CP_BAL = (PREV_COUPON.get("totals") or {}).get("balance_moca")
else:
    try:
        # as-of cp_head, not "latest": the crawl stops COUPON_HEAD_LAG blocks
        # behind the tip, and a tip-block balance made in-out-balance miss by
        # exactly one uncrawled claim (QA D1, 2026-08-31)
        CP_BAL = balance_at(TOKENS["MOCA"]["addr"], "MOCA",
                            hex(cp_head) if cp_head else "latest",
                            holder=COUPON_WALLET)
    except Exception as e:
        print("coupon balance fetch failed:", e)
if not OFFLINE and not cp_complete:
    CP_BAL = _LAST_COUPON["totals"].get("balance_moca")
phase("coupon_balance")

cp_7d = [r for r in cp_claims if r["ts"] > cut7]
cp_moca_7d = sum(r["val"] for r in cp_7d)
cp_totals = {
    "claims": len(cp_claims), "claimants": len({r["addr"] for r in cp_claims}),
    "moca_out": round(cp_moca_out, 4), "usd_out": round(sum(r["usd"] for r in cp_claims), 2),
    "moca_in": round(sum(f["val"] for f in cp_in), 4),
    "usd_in": round(sum(f["usd"] for f in cp_in), 2),
    "mint_moca": round(sum(f["val"] for f in cp_in if f["addr"] == ZERO_ADDR), 4),
    "balance_moca": round(CP_BAL, 4) if CP_BAL is not None else None,
    "balance_usd": round(CP_BAL * RATE["MOCA"], 2) if CP_BAL is not None else None,
    "claims_7d": len(cp_7d), "moca_7d": round(cp_moca_7d, 4),
    "weeks_left": (round(CP_BAL / cp_moca_7d, 1)
                   if CP_BAL is not None and cp_moca_7d > 0 else None),
    "excluded_in_tx": cp_excluded_in,
}
if not OFFLINE and not cp_complete:
    for _field in ("balance_moca", "balance_usd"):
        cp_totals[_field] = _LAST_COUPON["totals"][_field]
# in - out must equal the as-of balance exactly (MOCA has no event-less burn
# class); a nonzero delta means a lost or phantom shard row and must be LOUD,
# never silently published (house rule 8)
if cp_totals["balance_moca"] is not None:
    cp_totals["recon_delta_moca"] = round(
        cp_totals["moca_in"] - cp_totals["moca_out"] - cp_totals["balance_moca"], 4)
    if abs(cp_totals["recon_delta_moca"]) > 0.0001:
        print(f"DATA-QUALITY: coupon ledger does not close: in-out-balance = "
              f"{cp_totals['recon_delta_moca']} MOCA")
else:
    cp_totals["recon_delta_moca"] = None

# Plain-English strip, computed HERE from the same values the page renders —
# the page injects the text and never recomputes a figure (tests/test_parity.py
# holds every $ / MOCA figure in it to coupon_data to the cent).
_cs = [f"The coupon wallet has distributed {cp_totals['moca_out']:,.0f} MOCA "
       f"(≈${cp_totals['usd_out']:,.2f}) across {cp_totals['claims']:,} claims "
       f"to {cp_totals['claimants']:,} unique wallets since its funding on {COUPON_GENESIS}."]
if cp_totals["balance_moca"] is not None:
    _hold = (f"It holds {cp_totals['balance_moca']:,.0f} MOCA "
             f"(≈${cp_totals['balance_usd']:,.2f})")
    # weeks are denominated by the 7d CLAIM pace; with no claims in 7 days
    # there is no pace to divide by, so the clause is dropped rather than
    # guessed (same rule as the main page's exec summary).
    _cs.append(_hold + (f" — about {cp_totals['weeks_left']:,.1f} week"
                        f"{'' if cp_totals['weeks_left'] == 1 else 's'} of claims at the "
                        f"current pace." if cp_totals["weeks_left"] else "."))
else:
    _cs.append("Its live balance could not be read this run.")
_cp_age_h = (datetime.now(timezone.utc) - now).total_seconds() / 3600
_cp_degraded = _cp_age_h > freshness.STALE_MINUTES / 60   # the main page banner's threshold (freshness.py)
if _cp_degraded:
    _cs.insert(0, f"Data is {round(_cp_age_h)} hours old — figures may lag.")
cp_summary = {"text": " ".join(_cs), "degraded": _cp_degraded,
              "data_age_hours": round(_cp_age_h, 1)}

coupon_data = {
    "schema_version": 1,
    "scope": {"wallet": COUPON_WALLET, "token": {"MOCA": TOKENS["MOCA"]["addr"]},
              "generated": now.strftime("%Y-%m-%d %H:%M"),
              "generated_iso": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
              "genesis_day": COUPON_GENESIS, "complete": cp_complete,
              "excluded_in_tx": cp_excluded_in,
              "rate": RATE["MOCA"], "rate_src": RATE_SRC["MOCA"],
              "source": "Blockscout (Base) token-transfer API for this wallet, both "
                        "directions, with an eth_getLogs fallback; balance via eth_call; "
                        "historical USD via the same persisted day-pinned MOCA rates "
                        "(day_rates.json) the treasury page uses",
              "cadence": "rebuilt on every refresh (~4x/hour), same run as the treasury page",
              "note": "This wallet only. It was funded outside the treasury — the first "
                      "event is a mint from the zero address (bridge mint pattern) — and no "
                      "row here touches the treasury wallet, so nothing on this page is "
                      "double-counted on the treasury dashboard."},
    "summary": cp_summary,
    "totals": cp_totals,
    "buckets": {"keys": CP_BUCKET_KEYS, "labels": CP_BUCKET_LABEL},
    "daily": cp_daily,
    "inflows": cp_inflows,
    "top": cp_top,
    "concentration": {"top5_pct": cp_top5_pct, "top10_pct": cp_top10_pct,
                      "max_claims_per_addr": cp_max_claims_per_addr},
    "range": {"from": cp_claims[-1]["ts"][:10] if cp_claims else None,
              "to": cp_claims[0]["ts"][:19] if cp_claims else None},
}
if globals().get("_RPC_SCAN_INVALID"):
    raise RuntimeError("invalid public scan proof; publication stopped")
if not OFFLINE and _PUBLIC_SCANNER is not None:
    coupon_data["scope"]["build_generated_iso"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if not cp_complete:
        coupon_data["scope"]["valuation_from"] = {"commit": _BALANCE_BASE_COMMIT, "generated_iso": _LAST_COUPON["scope"]["generated_iso"]}
    coupon_data["scope"]["source_coverage"] = {"coverage_ok":bool(cp_complete and all(leg.get("complete") for leg in _PUBLIC_SCANNER.last.values())),"pending":list(_PUBLIC_SCANNER.last.values())}
json.dump(coupon_data, open(os.path.join(HERE, "coupon_data.json"), "w"), default=str)
cp_tpl = open(os.path.join(HERE, "template_coupon.html")).read().replace("__STALE_MIN__", str(freshness.STALE_MINUTES))
open(os.path.join(HERE, "coupon.html"), "w").write(
    "<!doctype html>\n<html lang=\"en\">\n"
    + cp_tpl.replace("/*__DATA__*/", _inline_json(coupon_data)) + "\n</html>")
print(f"wrote coupon.html | {cp_totals['claims']} claims · {cp_totals['moca_out']:,.0f} MOCA "
      f"· {cp_totals['claimants']} claimants · balance {cp_totals['balance_moca']}")

phase("coupon_render")
# A6 soft guard: the coupon leg is a second wallet's crawl + two cross-checks
# and must stay a few seconds when it fetched nothing. Warn, never fail — a
# hard fail here would kill the publish over a slow RPC (adversary 17).
_cp_total = sum(v for k, v in _PHASES.items() if k.startswith("coupon_"))
if _cp_total > XCHECK_WARN_S:
    print(f"WARNING: coupon phases took {_cp_total:.1f}s (soft budget {XCHECK_WARN_S}s) — "
          f"see the eth_getLogs lines above for the slow leg")
# --- data catalog (LAST: it measures files, so every one must be written) ---
# The spec placed this right after data.json; it has to run at the END instead,
# because transfers_export.csv and stats_history.json are written below that
# point and `catalog.py --check` immediately after a refresh would otherwise
# see one more row than the catalog recorded. Imported, not shelled out.
import catalog
# --offline: the peer-catalog fetch in catalog.build() is the one remaining
# HTTP call outside get()/rpc() — skip it too (DATASETS.md's peer section
# degrades to its explicit "not fetched" note; catalog.json is purely local
# either way, so --check stays deterministic).
catalog.build(fetch_peer=not OFFLINE)

phase("catalog")
# --- refresh-run duration (Cycle-3 Loop 3, item 3) ---
# Digest-only ops telemetry: banked in alert_state.json (Actions cache,
# gitignored, PRIVATE — never a field in any public artifact; the weekly
# digest reads it). Offline rebuilds are not scheduled refreshes and are
# not recorded — they would fake the cadence/duration series.
if not OFFLINE:
    _rr_now = datetime.now(timezone.utc).replace(tzinfo=None)
    _rr_cut = (_rr_now - timedelta(days=7)).isoformat(timespec="minutes")
    _rr = [r for r in (_state.load().get("refresh_runs") or [])
           if isinstance(r, dict) and r.get("ts", "") > _rr_cut]
    _rr.append({"ts": _rr_now.isoformat(timespec="minutes"),
                "dur_s": round(time.time() - _T0, 1)})
    _state.update({"refresh_runs": _rr[-800:]})   # 4/h * 24 * 7 = 672 max + slack
    private_print(f"refresh run duration: {_rr[-1]['dur_s']}s ({len(_rr)} run(s) banked, private)", src="refresh")

# ONE timing line, always (offline included — an offline rebuild is the cheap
# baseline to compare a network run against). `other` is the unaccounted
# remainder so the parts always sum to the whole and a new unmarked leg cannot
# hide. Printed last so it is the final thing in the Actions log.
_ph_total = time.time() - _T0
_PHASES["other"] = _ph_total - sum(_PHASES.values())
# WARN tier (severity tiering, 2026-09-21): a slow coupon leg is degraded-
# but-published — queued for the next digest via state.warn (private,
# Actions cache), never its own Telegram message and never a public field.
COUPON_SLOW_S = 120
_coupon_s = sum(v for k, v in _PHASES.items() if k.startswith("coupon"))
if not OFFLINE and _coupon_s > COUPON_SLOW_S:
    _state.warn("refresh:coupon_slow", f"refresh: coupon leg took {_coupon_s:.0f}s this run "
                                       f"(warn floor {COUPON_SLOW_S}s) — check the coupon crawl before it drags the hourly")
print("PHASE TIMING: total=%.1fs | %s | rpc_batch_skips=%d%s" % (
    _ph_total, " ".join("%s=%.1fs" % (k, v) for k, v in
                        sorted(_PHASES.items(), key=lambda kv: -kv[1])),
    sum(_RPC_BATCH_SKIPS.values()),
    "".join(" %s=%d" % kv for kv in sorted(_RPC_BATCH_SKIPS.items()))))

_batch_work = globals().get("_RPC_BATCH_WORK", {})
print("RPC ACQUISITION: single_roundtrips=%d batch_roundtrips=%d batch_seconds=%.1f batch_results=%d" % (_RPC_CALLS[0], _batch_work.get("calls",0), _batch_work.get("seconds",0), _batch_work.get("results",0)))

if not OFFLINE and _PUBLIC_SCANNER is not None:
    print("SCAN ACQUISITION: active_s=%.1f ordinary_elapsed_s=%.1f declared_legs=%d" % (_PUBLIC_SCANNER.clock(),time.monotonic()-_BUILD_STARTED,len(_PUBLIC_SCANNER.work)))
    for _work in sorted(_PUBLIC_SCANNER.work.values(),key=lambda value:value["alias"]):
        _remaining = None if _work["target"] is None or _work["through"] is None else _work.get("remaining_blocks",max(0,_work["target"]-_work["through"]))
        print("SCAN LEG: leg=%s active_s=%.1f verified_blocks=%d through=%s target=%s remaining_blocks=%s" % (_work["alias"],_work["active_s"],_work["verified_blocks"],_work["through"],_work["target"],_remaining))
