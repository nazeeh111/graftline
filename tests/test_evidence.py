"""Small byte examples exercise both public CLI paths without native libraries."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
UTF = ROOT / "features/utf8proc"
ZSTD = ROOT / "features/zstd"
A = {
    "label": "mapped",
    "sourceHex": "41",
    "expectedHex": "61",
    "parameters": {"options": 1070},
    "nativeReturn": 1,
}
EMPTY = {**A, "label": "empty", "sourceHex": "", "expectedHex": "", "nativeReturn": 0}


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cases = self.root / "cases.json"
        self.reference = self.root / "reference.txt"
        self.receipt = self.root / "receipt.json"

    def call(self, *args):
        return subprocess.run(
            [sys.executable, "-I", "-S", str(ROOT / "run.py"), *map(str, args)],
            cwd=self.root,
            text=True,
            capture_output=True,
        )

    def test_whole_file_and_first_difference_are_read_only(self):
        original = (ROOT / "docs/presentation/unicode-output.txt").read_bytes()
        for target, index in [
            (original, None),
            (b"X" + original[1:], 0),
            (original[:10], 10),
            (original + b"!", 18),
            (b"", 0),
        ]:
            with self.subTest(index=index):
                self.reference.write_bytes(target)
                observed = self.call(
                    "check", UTF, UTF / "example.txt", self.reference, "--param", "options=1070"
                )
                self.assertEqual(observed.returncode, int(index is not None), observed.stderr)
                report = json.loads(observed.stdout)
                self.assertIs(report["matched"], index is None)
                self.assertEqual(report["outputBytes"], 18)
                self.assertEqual(report["referenceBytes"], len(target))
                self.assertEqual(report["firstDifferentByte"], index)
                self.assertEqual(
                    report["outputSha256"],
                    "89a5f24cedcd8cfdb1583926896bd36c22c0329839a524211fcba9332078a335",
                )
                self.assertNotIn("strasse", observed.stdout)
                self.assertEqual(self.reference.read_bytes(), target)
                self.assertEqual(list(self.root.iterdir()), [self.reference])

    def test_no_truncation(self):
        self.reference.write_bytes(b"x" * (2 * 1024 * 1024 + 1))
        proc = self.call("check", UTF, UTF / "example.txt", self.reference, "--param", "options=1070")
        self.assertEqual(proc.returncode, 1)
        self.assertFalse(proc.stdout)
        self.assertIn("Reference byte bound", proc.stderr)

    def test_measurement_categories_and_receipt_stability(self):
        corpus = json.loads((UTF / "cases.json").read_bytes())
        error = next(r for r in corpus if r["expectedHex"] is None)
        self.cases.write_text(json.dumps([A, EMPTY, error]))
        first = self.call("verify", UTF, self.cases, "--details", "--receipt", self.receipt)
        self.assertEqual(first.returncode, 0, first.stderr)
        rows = list(map(json.loads, first.stdout.splitlines()))
        self.assertEqual(rows[1]["comparison"], "return and bytes")
        self.assertEqual(rows[2]["comparison"], "return only")
        self.assertEqual(
            rows[-1],
            {
                "matched": 3,
                "completed": 3,
                "refused": 0,
                "byteMatches": 2,
                "returnOnlyMatches": 1,
                "verifiedBytes": 1,
            },
        )
        second = self.call("verify", UTF, self.cases, "--check-receipt", self.receipt)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(
            json.loads(second.stdout.splitlines()[-1]), {"matched": 3, "completed": 3, "refused": 0}
        )
        self.receipt.write_text('{"validation":false,' + self.receipt.read_text()[1:])
        bad = self.call("verify", UTF, self.cases, "--check-receipt", self.receipt)
        self.assertEqual(bad.returncode, 1)
        self.assertIn("Duplicate JSON field validation", bad.stderr)

    def test_malformed_corpus_fails_before_output(self):
        missing = {k: v for k, v in A.items() if k != "expectedHex"}
        for doc in [
            [],
            {},
            [A, None],
            [missing],
            [{**A, "expectedHex": None}],
            [{**EMPTY, "expectedHex": None}],
            [{**A, "nativeReturn": True}],
            [{**A, "nativeReturn": 1.0}],
            [A, A],
            [{**A, "sourceHex": "xyz"}],
            [{**A, "parameters": []}],
            [{**A, "expectedHex": "0"}],
        ]:
            with self.subTest(document=doc):
                self.cases.write_text(json.dumps(doc))
                result = self.call("verify", UTF, self.cases, "--receipt", self.receipt)
                self.assertEqual(result.returncode, 1)
                self.assertNotIn("Traceback", result.stderr)
                self.assertFalse(result.stdout)
                self.assertFalse(self.receipt.exists())

    def test_hex_case_and_wrong_byte(self):
        self.cases.write_text(
            json.dumps(
                [
                    {**A, "sourceHex": "5A", "expectedHex": "7A"},
                    {**A, "label": "mismatch", "expectedHex": "62"},
                ]
            )
        )
        result = self.call("verify", UTF, self.cases, "--details")
        self.assertEqual(result.returncode, 1)
        good, bad, summary = map(json.loads, result.stdout.splitlines())
        self.assertIsNone(good["firstDifferentByte"])
        self.assertEqual(bad["firstDifferentByte"], 0)
        self.assertEqual(summary["byteMatches"], 1)
        self.assertEqual(summary["verifiedBytes"], 1)


if __name__ == "__main__":
    unittest.main()
