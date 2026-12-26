import json
import tempfile
import unittest
from pathlib import Path

from cas import transcripts


class ReadEntries(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.t = Path(self._tmp.name) / "t.jsonl"

    def tearDown(self):
        self._tmp.cleanup()

    def write(self, *objs):
        self.t.write_text("".join(json.dumps(o, ensure_ascii=False) + "\n" for o in objs), encoding="utf-8")

    def test_only_a_newline_ends_an_entry(self):
        # JSON leaves these in a string as they are, and Claude Code writes them so
        objs = [{"text": f"a{c}b"} for c in "\u2028\u2029\x85"]
        self.write(*objs)
        self.assertEqual(transcripts.read_entries(self.t), objs)

    def test_a_tail_leaves_out_the_line_it_starts_in(self):
        self.write({"n": 1}, {"n": 2}, {"n": 3})
        size = self.t.stat().st_size
        self.assertEqual(transcripts.read_entries(self.t, size), [{"n": 1}, {"n": 2}, {"n": 3}])
        self.assertEqual(transcripts.read_entries(self.t, size - 1), [{"n": 2}, {"n": 3}])

    def test_what_is_not_an_entry_is_skipped(self):
        self.t.write_text('{"n": 1}\nnot json\n[1]\n\n{"n": 2}\n{"n": ')
        self.assertEqual(transcripts.read_entries(self.t), [{"n": 1}, {"n": 2}])


if __name__ == "__main__":
    unittest.main()
