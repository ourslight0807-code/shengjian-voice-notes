"""Exercise ASR coverage with synthetic PCM and a stand-in offline recognizer."""

import array
from contextlib import nullcontext
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "voice-notes"))
from aux import asr  # noqa: E402


def samples(value, seconds=1):
    return array.array("f", [value]) * (seconds * asr.RATE)


class Transcription(unittest.TestCase):
    def transcribe(self, pcm, results, expected_ms=None):
        self.waveforms = []

        def accept(rate, samples):
            self.assertEqual(rate, asr.RATE)
            self.waveforms.append(samples)

        recognizer = Mock()
        recognizer.create_stream.side_effect = [
            SimpleNamespace(accept_waveform=accept, result=SimpleNamespace(text=text, event=event))
            for text, event in results
        ]
        with (
            patch.object(asr, "decode", return_value=pcm),
            patch.object(asr, "recognizer", return_value=nullcontext(recognizer)),
        ):
            return asr.transcribe(Path("synthetic-model"), b"synthetic", expected_ms)

    def test_quiet_first_window_is_still_transcribed(self):
        pcm = samples(0.0001, 16) + samples(0.2, 10)
        result = self.transcribe(pcm, [("轻声", "<|Speech|>"), ("后句", "")], 26000)
        self.assertEqual(len(self.waveforms), 2)
        self.assertTrue(self.waveforms[0] + self.waveforms[1] == pcm)
        self.assertIs(result["ok"], True)
        self.assertEqual(result["text"], "轻声\n后句")
        self.assertEqual(result["segments"], 2)
        self.assertEqual(result["duration_ms"], 26000)
        self.assertEqual(result["warnings"], [])

    def test_a_quiet_last_sample_is_not_skipped_as_silence(self):
        pcm = samples(0.2, 16) + samples(0, 10)
        pcm[-1] = -0.00001
        result = self.transcribe(pcm, [("前句", ""), ("尾音", "")])
        self.assertEqual(result["text"], "前句\n尾音")
        self.assertEqual(self.waveforms[-1][-1], pcm[-1])
        self.assertEqual(result["warnings"], [])

    def test_skipped_silence_is_reported_at_original_position(self):
        pcm = samples(0, 42)
        pcm[0], pcm[-1] = 0.2, -0.2
        result = self.transcribe(pcm, [("前句", ""), ("后句", "")])
        self.assertEqual(result["text"], "前句\n后句")
        self.assertEqual(len(self.waveforms), 2)
        self.assertEqual(len(result["warnings"]), 1)
        self.assertIn("第 16 秒", result["warnings"][0])

    def test_empty_and_non_speech_results_each_have_their_own_time(self):
        result = self.transcribe(
            samples(0.2, 42), [("首句", ""), (" \n", "<|Speech|>"), ("尾句", "<|Music|>")]
        )
        self.assertEqual(result["text"], "首句\n尾句")
        self.assertEqual(result["segments"], 2)
        self.assertEqual(len(result["warnings"]), 2)
        self.assertIn("第 16 秒", result["warnings"][0])
        self.assertIn("第 32 秒", result["warnings"][1])

    def test_no_text_is_never_a_success(self):
        for value, results in [(0, []), (0.2, [(" \t", "")])]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.transcribe(samples(value), results)

    def test_an_invisible_or_invalid_result_leaves_a_warning(self):
        pcm = samples(0.2, 26)
        for text in ("\u200b\ufeff \u2060", "\0", None, "半\ud800句"):
            with self.subTest(text=text):
                result = self.transcribe(pcm, [("前句", ""), (text, "")])
                self.assertEqual(result["text"], "前句")
                self.assertEqual(result["segments"], 1)
                self.assertIn("第 16 秒", result["warnings"][0])

    def test_partial_decode_and_invalid_expected_duration_are_rejected(self):
        pcm = samples(0.2)
        for expected_ms in [0, -1, 1000.0, True, 879, 1121, 1800]:
            with self.subTest(expected_ms=expected_ms), self.assertRaises(ValueError):
                self.transcribe(pcm, [("部分", "")], expected_ms)
        for expected_ms in [880, 1120]:
            with self.subTest(expected_ms=expected_ms):
                result = self.transcribe(pcm, [("原文", "")], expected_ms)
                self.assertEqual(result["duration_ms"], 1000)

    def test_tolerance_does_not_raise_the_duration_limit(self):
        with patch.object(asr, "MAX_SECONDS", 1), self.assertRaises(ValueError):
            self.transcribe(samples(0.2), [("部分", "")], 1001)


class Decoder(unittest.TestCase):
    def decode(self, output, returncode=0):
        def run(cmd, *, stdout, **kwargs):
            stdout.write(output)
            return SimpleNamespace(returncode=returncode)

        with patch.object(asr.subprocess, "run", side_effect=run):
            return asr.decode(b"OggS-OpusHead")

    def test_incomplete_pcm_is_never_used(self):
        valid = samples(0.2).tobytes()
        self.assertEqual(self.decode(valid), samples(0.2))
        for output, code in [(valid, 1), (valid[:128], 0), (valid + b"\x00", 0)]:
            with self.subTest(length=len(output), code=code), self.assertRaises(ValueError):
                self.decode(output, code)

    def test_non_finite_sample_is_rejected_even_at_end(self):
        for value in (float("nan"), float("inf"), -float("inf")):
            pcm = samples(0.2)
            pcm[-1] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.decode(pcm.tobytes())

    def test_decoder_uses_no_personal_plugin_or_registry_directory(self):
        with patch.object(asr.subprocess, "run", return_value=SimpleNamespace(returncode=1)) as run:
            with self.assertRaises(ValueError):
                asr.decode(b"OggS-OpusHead")
        env = run.call_args.kwargs["env"]
        self.assertIn("HOME", env)
        self.assertNotEqual(env["HOME"], str(Path.home()))
        self.assertNotIn("GST_PLUGIN_PATH", env)
        self.assertIn("GST_REGISTRY", env)

    def test_install_checks_both_decoders_before_downloading(self):
        calls = []

        def simulate(cmd, **kwargs):
            if "opusenc" in cmd:
                header = b"OggS" if "oggmux" in cmd else b"\x1aE\xdf\xa3webm"
                return SimpleNamespace(stdout=header + b"OpusHead")
            calls.append(cmd)
            if "oggdemux" in cmd:
                return SimpleNamespace(returncode=1)
            kwargs["stdout"].write(array.array("f", [0.1, -0.1] * 2000).tobytes())
            return SimpleNamespace(returncode=0)

        installer = asr.install_asr
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(installer, "supported", return_value=True),
            patch.object(installer.subprocess, "run", side_effect=simulate),
            patch.object(installer, "retrieve", side_effect=AssertionError("download attempted")),
            self.assertRaisesRegex(ValueError, "GStreamer"),
        ):
            installer.install(Path(tmp) / installer.MODULE, None)
        self.assertEqual(len(calls), 2)
        self.assertIn("matroskademux", calls[0])
        self.assertIn("oggdemux", calls[1])
        for cmd in calls:
            self.assertTrue({"opusdec", "audioconvert", "audioresample"}.issubset(cmd))


class Component(unittest.TestCase):
    """Exercise a tiny, locally pinned package without importing an installed recognizer."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "root"
        self.root.mkdir(mode=0o700)
        self.base = self.root / asr.install_asr.MODULE
        self.files = {
            "sherpa_onnx/__init__.py": b"from .offline import OfflineRecognizer\n",
            "sherpa_onnx/offline.py": b"""
from pathlib import Path
from types import SimpleNamespace

class OfflineRecognizer:
    @classmethod
    def from_sense_voice(cls, *, model, tokens, **options):
        if Path(model).read_bytes() != b'M' or Path(tokens).read_bytes() != b'T':
            raise AssertionError('used unverified model or tokens')
        return cls()
    def create_stream(self):
        return SimpleNamespace(accept_waveform=lambda *args: None)
    def decode_stream(self, stream):
        stream.result = SimpleNamespace(text='fixture', event='')
""",
            "models/model.int8.onnx": b"M",
            "models/tokens.txt": b"T",
        }
        for name, data in self.files.items():
            path = self.base / name
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(0o600)
        self.base.chmod(0o700)
        records = {k: hashlib.sha256(v).hexdigest() for k, v in self.files.items()}
        digest = hashlib.sha256(json.dumps(records, sort_keys=True, separators=(",", ":")).encode())
        installer = asr.install_asr
        for override in (
            patch.dict(installer.LOCK, digests={installer.TAG: digest.hexdigest()}),
            patch.object(installer, "supported", return_value=True),
            patch.object(asr, "decode", return_value=samples(0.2)),
            patch.object(sys, "path", sys.path.copy()),
            patch.dict(sys.modules),
        ):
            override.start()
            self.addCleanup(override.stop)
        for name in tuple(sys.modules):
            if name == "sherpa_onnx" or name.startswith("sherpa_onnx."):
                del sys.modules[name]

    def transcribe(self):
        with asr.install_asr.locked(self.root) as base:
            return asr.transcribe(base, b"fixture", 1000)

    def test_verified_package_is_scoped_to_each_call(self):
        before = sys.path.copy()
        for _ in range(2):
            self.assertEqual(self.transcribe()["text"], "fixture")
            self.assertEqual(sys.path, before)
            self.assertNotIn("sherpa_onnx", sys.modules)
            self.assertNotIn("sherpa_onnx.offline", sys.modules)

    def test_unrelated_loaded_dependency_is_not_used(self):
        foreign = Mock()
        sys.modules["sherpa_onnx.offline"] = foreign
        with self.assertRaises(ValueError):
            self.transcribe()
        foreign.OfflineRecognizer.from_sense_voice.assert_not_called()
        self.assertIs(sys.modules["sherpa_onnx.offline"], foreign)

    def test_dependency_swapped_after_digest_is_rejected_before_loading(self):
        installer = asr.install_asr
        verify = installer.verify

        def replace(*args, **kwargs):
            result = verify(*args, **kwargs)
            incoming = self.root / "incoming"
            incoming.write_bytes(b"raise AssertionError('loaded replacement')\n")
            incoming.replace(self.base / name)
            return result

        for name, original in self.files.items():
            with self.subTest(name=name), patch.object(installer, "verify", side_effect=replace):
                with self.assertRaises(ValueError):
                    self.transcribe()
                self.assertNotIn("sherpa_onnx", sys.modules)
            (self.base / name).write_bytes(original)

    def test_permission_error_is_not_a_missing_component(self):
        with (
            patch.object(sys, "argv", ["asr", "--root", str(self.root)]),
            patch.object(os, "lstat", side_effect=PermissionError),
            patch.object(Path, "lstat", side_effect=PermissionError),
            self.assertRaises(PermissionError),
        ):
            asr.main()

    def test_replaced_root_is_not_opened_during_decode_or_uninstall(self):
        installer = asr.install_asr
        verify = installer.verify
        moved = self.root.with_name("old")

        def switch(*args, **kwargs):
            self.root.rename(moved)
            shutil.copytree(moved, self.root)
            return verify(*args, **kwargs)

        for action in ("transcribe", "uninstall"):
            with (
                self.subTest(action=action),
                patch.object(installer, "verify", side_effect=switch),
                patch.object(installer, "_sha", side_effect=AssertionError("unlocked read")),
                patch.object(sys, "argv", ["asr", "--root", str(self.root)]),
                patch.object(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b"fixture"))),
                self.assertRaises(ValueError),
            ):
                if action == "transcribe":
                    asr.main()
                else:
                    installer.run(SimpleNamespace(root=self.root, command=action))
            for name, data in self.files.items():
                self.assertEqual((self.base / name).read_bytes(), data)
            moved.rename(self.root.with_name(action))

    def test_uninstall_respects_lock_and_checks_writability_up_front(self):
        installer = asr.install_asr
        args = SimpleNamespace(root=self.root, command="uninstall")
        with installer.locked(self.root), self.assertRaises(ValueError):
            installer.run(args)
        with patch.object(os, "access", return_value=False), self.assertRaises(ValueError):
            installer.run(args)
        for name, data in self.files.items():
            self.assertEqual((self.base / name).read_bytes(), data)
        self.assertFalse(installer.run(args)["installed"])
        self.assertFalse(self.base.exists())
        self.assertFalse(installer.run(args)["installed"])


if __name__ == "__main__":
    unittest.main()
