import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from artframe import breaker  # noqa: E402


class TestStateMachine(unittest.TestCase):
    def test_starts_closed_and_opens_at_threshold(self):
        st = breaker.default_state(now=1000.0)
        self.assertEqual(st["state"], "closed")
        self.assertTrue(breaker.should_try_primary(st))
        st = breaker.record_failure(st, 1001.0, fail_threshold=3)
        self.assertEqual((st["state"], st["failures"]), ("closed", 1))
        st = breaker.record_failure(st, 1002.0, 3)
        self.assertEqual((st["state"], st["failures"]), ("closed", 2))
        st = breaker.record_failure(st, 1003.0, 3)
        self.assertEqual(st["state"], "open")
        self.assertEqual(st["opened_at"], 1003.0)
        self.assertFalse(breaker.should_try_primary(st))

    def test_open_expires_to_half_open_on_load(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "breaker.json")
            with open(p, "w") as f:
                json.dump({"state": "open", "failures": 3, "opened_at": 1000.0}, f)
            # ещё не истёк
            st = breaker.load_state(p, now=1899.0, open_seconds=900)
            self.assertEqual(st["state"], "open")
            self.assertFalse(breaker.should_try_primary(st))
            # истёк
            st = breaker.load_state(p, now=1900.0, open_seconds=900)
            self.assertEqual(st["state"], "half_open")
            self.assertTrue(breaker.should_try_primary(st))

    def test_half_open_success_closes(self):
        st = {"state": "half_open", "failures": 3, "opened_at": 1000.0}
        st = breaker.record_success(st, 2000.0)
        self.assertEqual((st["state"], st["failures"]), ("closed", 0))

    def test_half_open_failure_reopens_with_new_time(self):
        st = {"state": "half_open", "failures": 3, "opened_at": 1000.0}
        st = breaker.record_failure(st, 2000.0, fail_threshold=3)
        self.assertEqual(st["state"], "open")
        self.assertEqual(st["opened_at"], 2000.0)

    def test_success_resets_failure_counter(self):
        st = breaker.default_state(0.0)
        st = breaker.record_failure(st, 1.0, 3)
        st = breaker.record_failure(st, 2.0, 3)
        st = breaker.record_success(st, 3.0)
        self.assertEqual(st["failures"], 0)
        st = breaker.record_failure(st, 4.0, 3)
        self.assertEqual(st["state"], "closed")  # счёт заново: 1 < 3


class TestPersistence(unittest.TestCase):
    def test_save_load_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "breaker.json")
            st = breaker.record_failure(breaker.default_state(10.0), 11.0, 3)
            breaker.save_state(p, st)
            loaded = breaker.load_state(p, 12.0, 900)
            self.assertEqual(loaded["state"], "closed")
            self.assertEqual(loaded["failures"], 1)

    def test_missing_file_defaults_to_closed(self):
        with tempfile.TemporaryDirectory() as td:
            st = breaker.load_state(os.path.join(td, "nope.json"), 5.0, 900)
            self.assertEqual(st["state"], "closed")

    def test_valid_json_non_dict_defaults_to_closed(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "breaker.json")
            for bad in ["null", "[]", "42", '"str"']:
                with open(p, "w") as f:
                    f.write(bad)
                st = breaker.load_state(p, 5.0, 900)
                self.assertEqual(st["state"], "closed", f"bad={bad}")

    def test_corrupt_file_defaults_to_closed(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "breaker.json")
            with open(p, "w") as f:
                f.write("{not json")
            st = breaker.load_state(p, 5.0, 900)
            self.assertEqual(st["state"], "closed")

    def test_save_leaves_no_tmp_files(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "breaker.json")
            breaker.save_state(p, breaker.default_state(1.0))
            self.assertEqual(os.listdir(td), ["breaker.json"])


if __name__ == "__main__":
    unittest.main()
