#!/usr/bin/env python3
"""Runs every command on the sample data, no internet needed.

  python3 tests/test_offline.py        (from the nano-gas-desk folder)
"""
import gzip
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
S = os.path.join(ROOT, "scripts")
F = os.path.join(HERE, "fixtures")
sys.path.insert(0, S)
import icc  # noqa: E402


class Desk(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="gasdesk_")
        cls.env = dict(os.environ, NANO_GAS_DESK=cls.tmp)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def sh(self, script, *args, ok=True):
        p = subprocess.run([sys.executable, os.path.join(S, script)] + list(args), env=self.env,
                           capture_output=True, text=True, timeout=120)
        if ok:
            self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        return p.stdout + p.stderr

    def load(self, name):
        with open(os.path.join(self.tmp, name)) as f:
            return json.load(f)

    def test_1_data_desks_and_brief(self):
        self.sh("weather.py", "normals", "--offline", os.path.join(F, "archive"))
        out = self.sh("brief.py", "--refresh", "--offline", os.path.join(F, "run1"), "--now", "2026-12-09T06:00:00")
        self.assertIn("NO CLEAR EDGE", out)
        out = self.sh("brief.py", "--refresh", "--offline", os.path.join(F, "run2"), "--now", "2026-12-09T13:00:00")
        self.assertIn("LONG SETUPS ONLY", out)
        w = self.load("weather.json")["latest"]
        self.assertGreater(w["delta"], 5)                       # run 2 was colder
        self.assertIn("anomaly", w)
        s = self.load("storage.json")["latest"]
        self.assertEqual(s["week_ending"], "2026-12-04")
        self.assertAlmostEqual(s["vs_5yr_bcf"], -10.0)
        self.assertEqual(self.load("bias.json")["bias"], "long")
        sys.path.insert(0, HERE)
        import make_fixtures
        with open(os.path.join(F, "run1", "cot.json")) as f:
            rows = json.load(f)
        zpath = os.path.join(self.tmp, "cot_yearly.zip")      # the CFTC yearly-file shape
        make_fixtures.cot_zip(rows, zpath)
        out = self.sh("cot.py", "run", "--offline", zpath)
        self.assertIn("POSITIONING DESK", out)

    def test_2_backtest(self):
        out = self.sh("icc.py", "backtest", "--offline", os.path.join(F, "yahoo_ng_5m.json.gz"))
        self.assertIn("Both sides", out)
        bt = self.load("backtest.json")
        self.assertGreater(bt["results"]["Both sides"]["trades"], 10)

    def test_3_signal_to_paper_trade(self):
        src = os.path.join(F, "yahoo_ng_5m.json.gz")
        bars, _ = icc.fetch_bars(offline=src, now=icc.from_ts(2000000000))
        sigs, _, _, _ = icc.run_icc(bars, icc.Params())
        s = [x for x in sigs if x["side"] == "long"][-1]
        t_cut = bars[s["bar"]][0]
        with gzip.open(src, "rt") as f:
            doc = json.load(f)
        r = doc["chart"]["result"][0]
        n = r["timestamp"].index(t_cut) + 1
        r["timestamp"] = r["timestamp"][:n]
        for k in ("open", "high", "low", "close", "volume"):
            r["indicators"]["quote"][0][k] = r["indicators"]["quote"][0][k][:n]
        cut = os.path.join(self.tmp, "cut.json")
        with open(cut, "w") as f:
            json.dump(doc, f)
        now = icc.iso(icc.from_ts(t_cut + 360))
        later = icc.iso(icc.from_ts(t_cut + 600))
        bias_path = os.path.join(self.tmp, "bias.json")
        with open(bias_path, "w") as f:
            json.dump({"generated_utc": now, "bias": "long", "score": 3}, f)
        out = self.sh("icc.py", "check", "--offline", cut, "--now", now)
        self.assertIn("LONG CONTINUATION fired", out)
        out = self.sh("icc.py", "replay", "--offline", cut, "--now", now, "--replays", "3000")
        self.assertIn("target first", out)
        self.assertIn("replay", self.load("plan.json"))
        self.sh("risk.py", "init")
        cfg = self.load("config.json")
        cfg["max_loss_usd"] = 500
        with open(os.path.join(self.tmp, "config.json"), "w") as f:
            json.dump(cfg, f)
        out = self.sh("risk.py", "check", "--now", later)
        if "PASS" in out:
            self.sh("risk.py", "journal", "add", "--now", later)
            self.sh("risk.py", "journal", "close", "1", "--exit", str(s["target"]), "--now", later)
            out = self.sh("risk.py", "journal", "stats")
            self.assertIn("PAPER RESULTS: 1 trades, 1 wins", out)
        else:
            self.assertIn("x ", out)          # blocked for a stated reason (e.g. market closed)

    def test_5_warroom(self):
        out = self.sh("warroom.py", "--no-open")
        self.assertIn("War room:", out)
        with open(os.path.join(self.tmp, "warroom.html")) as f:
            page = f.read()
        self.assertNotIn("__DESK_DATA__", page)
        data = page.split('id="desk-data">', 1)[1].split("</script>", 1)[0]
        self.assertIn("bias", json.loads(data))

    def test_6_worker_end_to_end(self):
        """The whole worker on a pretend internet: every desk, the robot, the scan and the page."""
        import datetime as dt
        import importlib
        sys.path.insert(0, HERE)
        desk = os.path.join(self.tmp, "worker_desk")
        old = os.environ.get("NANO_GAS_DESK")
        os.environ["NANO_GAS_DESK"] = desk
        try:
            import fake_net
            mods = [importlib.import_module(m) for m in
                    ("weather", "storage", "cot", "icc", "news", "storage_forecast", "scan", "worker", "warroom",
                     "markets", "brains", "paper_bot")]
            fake_net.install(mods)
            mods[9].time.sleep = lambda s: None
            scan = mods[6]
            scan.FUTURES, scan.FOREX, scan.BIG_STOCKS = scan.FUTURES[:3], scan.FOREX[:2], ["AAPL", "MSFT"]
            scan.time.sleep = lambda s: None
            worker = mods[7]
            now = dt.datetime(2026, 12, 9, 16, 0)
            pages = os.path.join(desk, "docs")
            st = worker.desk(force=True, now=now, pages_dir=pages)
            self.assertEqual(st.get("errors"), {}, st.get("errors"))
            worker.scan(now)
            st = worker.desk(now=now + dt.timedelta(hours=1), pages_dir=pages)
            self.assertEqual(st.get("errors"), {}, st.get("errors"))
            for name in ("bias.json", "bias_history.json", "paper_bot.json", "storage_forecast.json", "news.json",
                         "scan.json", "icc_state.json", "backtest.json", "warroom.html"):
                self.assertTrue(os.path.exists(os.path.join(desk, name)), name)
            self.assertTrue(os.path.exists(os.path.join(pages, "index.html")))
            fc = self.load_from(desk, "storage_forecast.json")
            self.assertAlmostEqual(fc["model"]["b"], -1.45, delta=0.1)     # recovers the true weather effect
            sc = self.load_from(desk, "scan.json")
            self.assertEqual(sc["tested"], 7)
            # every market brain loaded every clue and made a call
            br = self.load_from(desk, "brains.json")["markets"]
            import markets
            self.assertEqual(sorted(br), sorted(c for c in markets.MARKETS if c != "NG"))
            self.assertEqual(len(br), 49)
            for code, r in br.items():
                bad = [d["name"] + ": " + d["text"] for d in r["drivers"] if d.get("error")]
                self.assertEqual(bad, [], code)
                self.assertIn(r["bias"], ("long", "short", "none"))
                self.assertTrue(os.path.exists(os.path.join(desk, "bias_history_%s.json" % code)), code)
                self.assertTrue(os.path.exists(os.path.join(desk, "paper_bot_%s.json" % code)), code)
            self.assertTrue(any(d["name"] == "Weather" for d in br["ZC"]["drivers"]))
            self.assertGreater(br["USDJPY"]["usd_per_point"], 0)
            self.assertAlmostEqual(br["EURUSD"]["usd_per_point"], 1000.0)
            self.assertIn("Rate gap", [d["name"] for d in br["USDCAD"]["drivers"]])
            import warroom
            ms = warroom.collect(now=now)["markets"]
            self.assertEqual(len(ms), 50)
            self.assertEqual(ms[0]["code"], "NG")
            self.assertTrue(all(m["setup"] for m in ms), [m["code"] for m in ms if not m["setup"]])
            csv_text = warroom.calls_csv(ms)
            rows = [ln.split(",") for ln in csv_text.splitlines() if ln and not ln.startswith("#")]
            self.assertEqual(rows[0], ["code", "bias", "score", "updated_utc"])
            self.assertEqual(len(rows), 51)
            self.assertTrue(all(r[1] in ("long", "short", "none") and r[3].endswith("Z") for r in rows[1:]))
        finally:
            if old is None:
                os.environ.pop("NANO_GAS_DESK", None)
            else:
                os.environ["NANO_GAS_DESK"] = old

    def load_from(self, folder, name):
        with open(os.path.join(folder, name)) as f:
            return json.load(f)

    def test_4_errors_are_one_line(self):
        out = self.sh("icc.py", "check", "--offline", "/no/such/file.json", ok=False)
        self.assertTrue(out.startswith("icc:"), out)
        self.assertNotIn("Traceback", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
