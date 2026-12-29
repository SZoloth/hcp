import json
import os
import tempfile
import unittest

from hcp import tail


def write(path, data: bytes):
    with open(path, "wb") as f:
        f.write(data)


class ReverseLines(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "t.jsonl")

    def tearDown(self):
        self.tmp.cleanup()

    def lines(self, budget=tail.DEFAULT_BUDGET):
        st = tail.TailStats()
        return list(tail.reverse_lines(self.path, budget, st)), st

    def test_newest_first_across_chunk_boundaries(self):
        rows = [json.dumps({"i": i, "pad": "x" * (i % 300)}).encode() for i in range(5000)]
        write(self.path, b"\n".join(rows) + b"\n")
        got, st = self.lines()
        self.assertEqual(got, rows[::-1])
        self.assertTrue(st.exhausted)

    def test_last_line_without_newline_is_yielded(self):
        write(self.path, b'{"a":1}\n{"b":2}')
        got, _ = self.lines()
        self.assertEqual(got, [b'{"b":2}', b'{"a":1}'])

    def test_overlong_lines_are_skipped_without_losing_neighbours(self):
        big = b'{"attachment":"' + b"z" * (tail.MAX_LINE + 10) + b'"}'
        write(self.path, b'{"first":1}\n' + big + b'\n{"mid":1}\n' + big + b'\n{"last":1}\n')
        got, st = self.lines(budget=3 * tail.MAX_LINE)
        self.assertEqual(got, [b'{"last":1}', b'{"mid":1}', b'{"first":1}'])
        self.assertEqual(st.skipped_long, 2)
        self.assertTrue(st.exhausted and st.unread(False) and st.unread(True))

    def test_a_line_with_a_pasted_image_is_read(self):
        big = json.dumps({"image": "QUJD" * (3 << 18), "text": "what is wrong here?"}).encode()
        write(self.path, b'{"first":1}\n' + big + b"\n" + big + b'\n{"last":1}\n')
        got, st = self.lines()
        self.assertEqual(got, [b'{"last":1}', big, big, b'{"first":1}'])
        self.assertFalse(st.unread(False))

    def test_overlong_first_line_is_not_yielded(self):
        write(self.path, b"y" * (tail.MAX_LINE + 5) + b'\n{"ok":1}\n')
        got, st = self.lines()
        self.assertEqual(got, [b'{"ok":1}'])
        self.assertEqual(st.skipped_long, 1)

    def test_budget_bounds_the_read(self):
        write(self.path, b"\n".join(b'{"n":%d}' % i for i in range(200000)) + b"\n")
        got, st = self.lines(budget=tail.CHUNK)
        self.assertLessEqual(st.bytes_read, tail.CHUNK)
        self.assertTrue(st.truncated)
        self.assertEqual(json.loads(got[0]), {"n": 199999})

    def test_stopping_early_reads_one_chunk(self):
        write(self.path, b"\n".join(b'{"n":%d}' % i for i in range(200000)) + b"\n")
        st = tail.TailStats()
        it = tail.reverse_lines(self.path, tail.DEFAULT_BUDGET, st)
        next(it)
        it.close()
        self.assertEqual(st.bytes_read, tail.CHUNK)

    def test_empty_file(self):
        write(self.path, b"")
        got, st = self.lines()
        self.assertEqual(got, [])
        self.assertTrue(st.exhausted)


class Parse(unittest.TestCase):
    def test_bad_lines_count_and_return_none(self):
        st = tail.TailStats()
        self.assertIsNone(tail.parse(b"{not json", st))
        self.assertIsNone(tail.parse(b"[1,2]", st))
        self.assertEqual(st.bad_json, 1)

    def test_invalid_utf8_is_replaced(self):
        obj = tail.parse(b'{"t":"caf\xff\xfe"}')
        self.assertEqual(obj["t"], "caf\ufffd\ufffd")

    def test_line_nested_past_the_recursion_limit_is_bad_json_not_a_crash(self):
        st = tail.TailStats()
        deep = b'{"x":' + b"[" * 200000 + b"]" * 200000 + b"}"
        self.assertLess(len(deep), tail.MAX_LINE)
        self.assertIsNone(tail.parse(deep, st))
        self.assertEqual(st.bad_json, 1)


if __name__ == "__main__":
    unittest.main()
