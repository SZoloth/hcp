import json
import os
import unittest

from hcp import tokens

DATA = os.path.join(os.path.dirname(__file__), "data", "token_calibration.json")


def samples():
    with open(DATA, encoding="utf-8") as f:
        return json.load(f)["samples"]


class Calibration(unittest.TestCase):
    def test_corpus_is_present_and_varied(self):
        data = samples()
        self.assertGreaterEqual(len(data), 90)
        self.assertGreaterEqual(len({s["kind"] for s in data}), 8)
        self.assertTrue(any(s["kind"].startswith("envelope") for s in data))

    def test_never_under_counts_any_tokenizer(self):
        for s in samples():
            real = max(s["claude_opus_5_5"], s["o200k_base"], s["cl100k_base"])
            with self.subTest(kind=s["kind"], text=s["text"][:40]):
                self.assertGreaterEqual(tokens.count(s["text"]), real)

    def test_envelope_over_count_against_claude_stays_lean(self):
        ratios = [tokens.count(s["text"]) / s["claude_opus_5_5"] for s in samples() if s["kind"].startswith("envelope")]
        self.assertGreaterEqual(min(ratios), 1.0)
        self.assertLessEqual(sum(ratios) / len(ratios), 1.35)

    def test_whole_corpus_mean_stays_lean(self):
        ratios = [tokens.count(s["text"]) / max(s["claude_opus_5_5"], s["o200k_base"], s["cl100k_base"]) for s in samples()]
        self.assertLessEqual(sum(ratios) / len(ratios), 1.45)


if __name__ == "__main__":
    unittest.main()
