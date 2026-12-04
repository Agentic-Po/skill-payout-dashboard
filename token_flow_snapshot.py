"""Reconcile raw token flows and balances at one canonical chain block."""
from datetime import datetime, timezone
import re

WALLET = "0xbd956171f5b50936f0ad1c4db80c022bd2442519"
TOKENS = {"MOCA": "0x2b11834ed1feaed4b4b3a86a6f571315e25a884d",
          "MENTE": "0x4cd9a847f39106e19a4e41aea8a232e915c82af5"}
DAY = 86400


def timestamp(value):
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("missing UTC offset")
    return int(dt.timestamp())


def inventory(rows, through, cutoff):
    contracts = set(TOKENS.values())
    events = {}
    first_date = datetime.fromtimestamp(cutoff - 7*DAY, timezone.utc).date().isoformat()
    for r in rows:
        # Both archives include history before the rolling window.
        if r["timestamp"][:10] < first_date:
            continue
        asset = r["token"]["address_hash"].lower()
        if asset not in contracts:
            continue
        block = r["block_number"]
        when = timestamp(r["timestamp"])
        if (block > through) != (when > cutoff):
            # Base can produce multiple blocks within a single second.
            if not (block > through and when == cutoff):
                raise ValueError("transfer block/time mismatch")
        if block > through or when <= cutoff - 7*DAY:
            continue
        if r["from"]["hash"].lower() != WALLET:
            raise ValueError("unexpected transfer sender")
        amount = int(r["total"]["value"])
        key = (r["transaction_hash"].lower(), r["log_index"])
        value = (asset, r["to"]["hash"].lower(), block, when, amount)
        if amount < 0 or key in events and events[key] != value:
            raise ValueError("invalid or conflicting transfer")
        events[key] = value
    return events


def observe(proof, chain_rows, dashboard_rows, rpc):
    desc = proof["descriptor"]
    if (desc["wallet"] != WALLET or desc["direction"] != "from"
            or sorted(desc["tokens"]) != sorted(TOKENS.values()) or desc["finality"] < 30
            or proof["complete"] is not True or proof["through"] != proof["target"]
            or not re.fullmatch(r"0x[0-9a-fA-F]{64}", proof["hash"])):
        raise ValueError("invalid treasury chain coverage")
    cutoff = timestamp(proof["timestamp"])
    start = proof["start"]
    through = proof["through"]
    first = rpc("eth_getBlockByNumber", [hex(start), False])
    if int(first["number"], 16) != start or int(first["timestamp"], 16) > cutoff - 7*DAY:
        raise ValueError("seven-day chain coverage unavailable")
    end = rpc("eth_getBlockByNumber", [hex(through), False])
    if (int(end["number"], 16) != through or end["hash"].lower() != proof["hash"].lower()
            or int(end["timestamp"], 16) != cutoff or int(rpc("eth_chainId", []), 16) != 8453):
        raise ValueError("treasury anchor mismatch")
    events = inventory(chain_rows, through, cutoff)
    if events != inventory(dashboard_rows, through, cutoff):
        raise ValueError("treasury transfer inventories disagree")
    assets = {}
    for symbol, contract in TOKENS.items():
        result = rpc("eth_call", [{"to": contract, "data": "0x70a08231" + WALLET[2:].zfill(64)},
                                  {"blockHash": proof["hash"], "requireCanonical": True}])
        if not isinstance(result, str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", result):
            raise ValueError("invalid balance word")
        outgoing = [(when, amount) for asset, recipient, _, when, amount in events.values()
                    if asset == contract and recipient != WALLET]
        assets[symbol] = {"balance": str(int(result, 16)),
                          "out24": str(sum(amount for when, amount in outgoing if when > cutoff - DAY)),
                          "out7": str(sum(amount for _, amount in outgoing))}
    return {"version": 1, "chain_id": 8453, "wallet": WALLET, "contracts": TOKENS,
            "as_of": proof["timestamp"], "block": through, "hash": proof["hash"],
            "first_block": start, "first_timestamp": int(first["timestamp"], 16), "assets": assets}


