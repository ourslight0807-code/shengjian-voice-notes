"""Synthetic text pairs only. No audio, model or saved transcripts."""

from io import BytesIO
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from maintenance.compare import MAX_BYTES, MAX_CHARS, compare, read_pair  # noqa: E402


class ReadingComparison(unittest.TestCase):
    def test_formatting_is_distinct_from_literal_identity(self):
        spoken = "“请用 Ｃｏｄｅｘ，”\n\t版本Ｖ１．２。别‘改’名称！！"
        heard = "请用codex版本v1.2别改名称"
        score = compare(spoken, heard)
        self.assertFalse(score["identical"])
        self.assertEqual(score["reference_chars"], len(heard))
        self.assertEqual(score["cer"], 0)
        self.assertTrue(compare(heard, heard)["identical"])
        self.assertEqual(compare("好！Codex 吗？YES", "好codex吗yes")["edits"], 0)

    def test_subtle_errors_are_measured(self):
        for intended, heard in [
            ("不要修改", "要修改"),
            ("别删", "删"),
            ("不不，停", "不停"),
            ("１２３", "１２４"),
            ("-0.5", "0.5"),
            ("1.02", "102"),
            ("1,000", "1000"),
            ("12:30", "1230"),
            ("build-4_ID", "build-4ID"),
            ("a/b", "ab"),
            (".env", "env"),
            ("x!=y", "x=y"),
            ("!enabled", "enabled"),
            ("C++", "C+"),
            ("3%", "3"),
        ]:
            with self.subTest(example=intended):
                self.assertEqual(compare(intended, heard)["edits"], 1)
        self.assertGreater(compare("二十", "20")["edits"], 0)

    def test_number_separators_survive_spacing_and_ellipses_do_not(self):
        for raw, compact in [
            ("0. 05", "0.05"),
            ("1 . 2", "1.2"),
            ("１　．\t２", "1.2"),
            ("٠ . ٥", "٠.٥"),
            ("1 ,\u200b000", "1,000"),
            ("12 : 30", "12:30"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(compare(raw, compact)["edits"], 0)
                digits = "".join(ch for ch in compact if ch.isdecimal())
                self.assertEqual(compare(raw, digits)["deletions"], 1)
        for pause in ("……", "…", "...", "．．．"):
            self.assertEqual(compare("好" + pause + "OK", "好OK")["edits"], 0)

    def test_numeric_enumeration_does_not_merge_digits(self):
        for raw in ("请选１、２号", "请选１ 、 ２号"):
            with self.subTest(raw=raw):
                self.assertEqual(compare(raw, "请选1、2号")["edits"], 0)
                score = compare(raw, "请选12号")
                self.assertEqual(score["reference_chars"], 6)
                self.assertEqual(score["deletions"], 1)
                self.assertEqual(score["cer"], 1 / 6)
        self.assertEqual(compare("甲、乙", "甲乙")["edits"], 0)

    def test_unknown_span_in_either_input_prevents_scoring(self):
        for text in ("〔听不清〕", "去〔听不清〕市", "地址〔 听不清 〕"):
            with self.assertRaisesRegex(ValueError, "听不清"):
                compare("去杭州", text)
            with self.assertRaisesRegex(ValueError, "听不清"):
                compare(text, "去杭州")
        self.assertEqual(compare("我听不清", "我听不清")["cer"], 0)

    def test_code_points_and_contractions(self):
        self.assertEqual(compare("Café", "CAFE\u0301")["cer"], 0)
        self.assertEqual(compare("don’t", "don't")["cer"], 0)
        self.assertEqual(compare("𠀀语音", "语音")["cer"], 1 / 3)
        self.assertEqual(compare("👩\u200d💻", "👩💻")["edits"], 1)
        self.assertEqual(compare("声\ufeff\u200b笺", "声笺")["cer"], 0)

    def test_edit_counts_and_deterministic_ties(self):
        for ref, heard, expected in [
            ("kitten", "sitting", (2, 0, 1)),
            ("abc", "bca", (0, 1, 1)),
            ("ab", "ba", (2, 0, 0)),
            ("老王到了", "王到啦", (1, 1, 0)),
            ("测试", "……", (0, 2, 0)),
            ("好", "好的好的", (0, 0, 3)),
        ]:
            with self.subTest(pair=(ref, heard)):
                s = compare(ref, heard)
                self.assertTrue(s["ok"])
                self.assertEqual((s["substitutions"], s["deletions"], s["insertions"]), expected)
                self.assertEqual(s["edits"], sum(expected))
                self.assertEqual(s["cer"], sum(expected) / len(ref))
                self.assertEqual(
                    s["reference_chars"] - s["deletions"] + s["insertions"], s["hypothesis_chars"]
                )

    def test_bounds_and_undefined_reference(self):
        for ref in ("", " \t。 ", "\ud800", "A\0B", "a" * (MAX_CHARS + 1), " " * 4096 + "a", None):
            with self.assertRaises(ValueError):
                compare(ref, "a")
        with self.assertRaises(ValueError):
            compare("a", "ﬃ" * MAX_CHARS)  # expands under NFKC
        self.assertEqual(compare("a" * MAX_CHARS, "")["deletions"], MAX_CHARS)

    def test_stdin_is_strict_and_scores_do_not_expose_text(self):
        data = {"reference": "示例编号1234", "hypothesis": "示例编号1235"}
        encoded = json.dumps(data, ensure_ascii=False).encode()
        score = compare(**read_pair(BytesIO(encoded)))
        self.assertEqual(score["substitutions"], 1)
        self.assertTrue(all(type(v) in (int, float, bool) for v in score.values()))
        for raw in [
            b'{"reference":"secret","hypothesis":"ok","reference":"x"}',
            b'{"reference":"secret","hypothesis":true}',
            b'{"reference":"secret","hypothesis":"x","foo":1}',
            b'{"reference":"secret"}',
            b'["secret"]',
            b"secret\xff",
            b"[" * 5000 + b"secret",
            b"secret" + bytes(MAX_BYTES),
        ]:
            with self.assertRaises(ValueError) as error:
                read_pair(BytesIO(raw))
            self.assertNotIn("secret", str(error.exception))


if __name__ == "__main__":
    unittest.main()
