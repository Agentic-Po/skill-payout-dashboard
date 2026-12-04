import copy
from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import token_flow_snapshot as d


class TokenFlowSnapshot(unittest.TestCase):
    def setUp(self):
        self.end = 1800000000
        self.stamp = self.iso(self.end)
        self.hash = "0x" + "a"*64
        self.proof = dict(descriptor=dict(wallet=d.WALLET, direction="from", tokens=list(d.TOKENS.values()),
                                          finality=30), start=10, through=100, target=100,
                          complete=True, hash=self.hash, timestamp=self.stamp)
        self.rows = [self.row(1, 0, 1), self.row(2, d.DAY, 2), self.row(3, 7*d.DAY, 3)]
        self.start_time = self.end - 7*d.DAY

    def iso(self, t):
        return datetime.fromtimestamp(t, timezone.utc).isoformat()

    def row(self, index, age, amount):
        return dict(block_number=100-index, timestamp=self.iso(self.end-age), transaction_hash="0x"+str(index)*64,
                    log_index=index, token={"address_hash":d.TOKENS["MOCA"]}, total={"value":str(amount)},
                    **{"from":{"hash":d.WALLET}, "to":{"hash":"0x"+"0"*40}})

    def rpc(self, method, params):
        if method == "eth_chainId":
            return hex(8453)
        if method == "eth_call":
            self.assertEqual(params[1], {"blockHash":self.hash,"requireCanonical":True})
            self.assertIn(params[0]["to"], d.TOKENS.values())
            return "0x"+format(3, "064x")
        number = int(params[0],16)
        return dict(number=params[0], timestamp=hex(self.start_time if number==10 else self.end), hash=self.hash)

    def observe(self):
        return d.observe(self.proof, self.rows, list(reversed(self.rows)), self.rpc)

    def test_window_scope_and_balances(self):
        ignored = self.row(4,5,800)
        ignored["token"]["address_hash"]="0x"+"f"*40
        self.rows.append(ignored)
        self_transfer = self.row(5,5,900)
        self_transfer["to"]["hash"]=d.WALLET.upper()
        self.rows += [self_transfer,copy.deepcopy(self.rows[0])]
        out=self.observe()
        self.assertEqual(out["assets"]["MOCA"],dict(balance="3",out24="1",out7="3"))
        self.assertEqual(out["assets"]["MENTE"],dict(balance="3",out24="0",out7="0"))

    def test_incomplete_window(self):
        self.start_time+=1
        with self.assertRaises(ValueError):
            self.observe()

    def test_missing_event(self):
        with self.assertRaises(ValueError):
            d.observe(self.proof,self.rows,self.rows[1:],self.rpc)

    def test_wrong_anchor(self):
        self.proof["hash"]="0x"+"c"*64
        with self.assertRaises(ValueError):
            self.observe()


if __name__ == '__main__':
    unittest.main()
