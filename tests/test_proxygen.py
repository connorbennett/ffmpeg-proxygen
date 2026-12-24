"""Run with: python3 -m unittest discover -s tests

The end-to-end tests need ffmpeg and ffprobe. A stand-in encoder replaces
VideoToolbox, so they also run on machines that aren't Macs.
"""

import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "ffmpeg-proxygen"
sys.dont_write_bytecode = True
_loader = importlib.machinery.SourceFileLoader("proxygen", str(SCRIPT))
_spec = importlib.util.spec_from_loader("proxygen", _loader)
proxygen = importlib.util.module_from_spec(_spec)
sys.modules["proxygen"] = proxygen
_loader.exec_module(proxygen)

FFMPEG = shutil.which("ffmpeg")
HAS_FFMPEG = bool(FFMPEG and shutil.which("ffprobe"))

# Reports VideoToolbox as available, refuses hardware decoding, and encodes with x264.
SHIM = """#!{python}
import os, sys
args = sys.argv[1:]
if "-encoders" in args:
    print("h264_videotoolbox")
    sys.exit()
if "-hwaccel" in args:
    if os.environ.get("SHIM_HARDWARE") != "drop":
        sys.exit("no hardware decoding here")
    # Imitate a hardware decoder that loses frames without reporting an error.
    skip = {{"-hwaccel": 2, "-hwaccel_output_format": 2, "-xerror": 1}}
    kept = []
    while args:
        count = skip.get(args[0], 0)
        kept += [] if count else args[:1]
        args = args[count or 1:]
    args = kept[:-1] + ["-frames:v", "3", kept[-1]]
args = ["libx264" if arg == "h264_videotoolbox" else arg for arg in args]
os.execv({ffmpeg!r}, ["ffmpeg", *args])
"""


class TemporaryFolderTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.source = self.root / "in"
        self.output = self.root / "out"
        self.source.mkdir()

    def names(self, *files, suffix="_proxy"):
        for file in files:
            path = self.source / file
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        jobs = proxygen.discover_jobs(self.source, self.output, suffix)
        return {
            str(job.source.relative_to(self.source)): str(job.destination.relative_to(self.output))
            for job in jobs
        }


class DiscoveryTests(TemporaryFolderTest):
    def test_hidden_files_are_ignored(self):
        self.assertEqual(
            self.names("CARD/A001.mov", "CARD/._A001.mov", "CARD/.hidden.mp4"),
            {"CARD/A001.mov": "CARD/A001_proxy.mov"},
        )

    def test_same_named_clips_keep_their_extension(self):
        self.assertEqual(
            self.names("A001.mov", "A001.MP4", "B001.mov", "CARD/A001.mov"),
            {
                "A001.mov": "A001_mov_proxy.mov",
                "A001.MP4": "A001_mp4_proxy.mov",
                "B001.mov": "B001_proxy.mov",
                "CARD/A001.mov": "CARD/A001_proxy.mov",
            },
        )

    def test_same_named_clips_do_not_reuse_an_ambiguous_legacy_proxy(self):
        self.names("A001.mov", "A001.mp4", "B001.mov")
        jobs = proxygen.discover_jobs(self.source, self.output)
        self.assertEqual(
            [job.legacy_destination for job in jobs], [None, None, self.output / "B001.mov"]
        )

    def test_remaining_name_clash_is_still_reported(self):
        with self.assertRaises(proxygen.ProxygenError):
            self.names("A001.mov", "A001.mp4", "A001_mov.mov")


@unittest.skipUnless(HAS_FFMPEG, "needs ffmpeg and ffprobe")
class BrawColourTests(unittest.TestCase):
    def convert(self, rgb, proxy_height):
        width, height = 1920, 1080
        command = [
            FFMPEG, "-v", "error", "-f", "rawvideo", "-pixel_format", "rgba",
            "-video_size", f"{width}x{height}", "-i", "pipe:0",
            "-vf", proxygen.braw_video_filter(proxy_height),
            "-frames:v", "1", "-f", "rawvideo", "pipe:1",
        ]  # fmt: skip
        frame = bytes([*rgb, 255]) * (width * height)
        output = subprocess.run(command, input=frame, stdout=subprocess.PIPE, check=True).stdout
        luma = len(output) * 2 // 3
        return output[0], output[luma], output[luma + 1]

    def test_rgb_is_converted_with_bt709(self):
        # Reference 8-bit BT.709 video-range values. BT.601 gives red (81, 90, 240).
        expected = {(255, 0, 0): (63, 102, 240), (0, 255, 0): (173, 42, 26), (255, 255, 255): (235, 128, 128)}
        for rgb, reference in expected.items():
            for height in (None, 720):
                with self.subTest(rgb=rgb, height=height):
                    for value, wanted in zip(self.convert(rgb, height), reference):
                        self.assertAlmostEqual(value, wanted, delta=1)


@unittest.skipUnless(HAS_FFMPEG, "needs ffmpeg and ffprobe")
class EndToEndTests(TemporaryFolderTest):
    def setUp(self):
        super().setUp()
        self.shim = self.root / "ffmpeg-shim"
        self.shim.write_text(SHIM.format(python=sys.executable, ffmpeg=FFMPEG))
        self.shim.chmod(0o755)

    def make_clip(self, name, *extra):
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=25:d=0.4",
                "-f", "lavfi", "-i", "sine=d=0.4", "-pix_fmt", "yuv420p", *extra, str(path),
            ],
            check=True,
        )  # fmt: skip
        return path

    def run_tool(self, *extra):
        return subprocess.run(
            [sys.executable, str(SCRIPT), str(self.source), str(self.output), "--ffmpeg", str(self.shim), *extra],
            capture_output=True,
            text=True,
        )

    def streams(self, path):
        output = subprocess.run(
            ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
            check=True,
            capture_output=True,
        ).stdout
        return json.loads(output)

    def test_card_with_companion_files_and_same_named_clips_succeeds(self):
        self.make_clip("A001.mov")
        self.make_clip("A001.mp4")
        (self.source / "._A001.mov").write_bytes(os.urandom(4096))
        result = self.run_tool()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            sorted(path.name for path in self.output.iterdir()),
            ["A001_mov_proxy.mov", "A001_mp4_proxy.mov"],
        )

    def test_frames_lost_in_hardware_decode_are_recovered(self):
        self.make_clip("A001.mov")
        with unittest.mock.patch.dict(os.environ, {"SHIM_HARDWARE": "drop"}):
            result = self.run_tool()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("RETRY", result.stdout)
        video = self.streams(self.output / "A001_proxy.mov")["streams"][0]
        self.assertEqual(video["nb_frames"], "10")

    def test_rotated_clip_is_turned_upright(self):
        flat = self.make_clip("../flat.mov")
        rotated = self.source / "A001.mov"
        subprocess.run(
            [FFMPEG, "-v", "error", "-display_rotation", "-90", "-i", str(flat), "-c", "copy", str(rotated)],
            check=True,
        )
        probe = proxygen.ffprobe(rotated, "ffprobe")
        command = proxygen.build_ffmpeg_command(
            source=rotated, temporary_destination=self.output, probe=probe, ffmpeg_bin="ffmpeg",
            ffmpeg_threads=0, hardware_decode=True, proxy_height=None,
        )  # fmt: skip
        # Frames kept in VideoToolbox would skip FFmpeg's automatic rotation.
        self.assertNotIn("-hwaccel_output_format", command)
        result = self.run_tool()
        self.assertEqual(result.returncode, 0, result.stderr)
        video = self.streams(self.output / "A001_proxy.mov")["streams"][0]
        self.assertEqual((video["width"], video["height"]), (360, 640))

    def test_full_range_source_becomes_tagged_video_range(self):
        # Full-range mid grey-ish luma 200 is 16 + 200 * 219 / 255 = 188 in video range.
        subprocess.run(
            [
                FFMPEG, "-v", "error", "-f", "lavfi", "-i", "color=black:s=640x360:r=25:d=0.4",
                "-vf",
                "format=yuv420p,geq=lum=200:cb=128:cr=128,"
                "setparams=range=pc:colorspace=bt709:color_primaries=bt709:color_trc=bt709",
                "-color_range", "pc", "-colorspace", "bt709", "-color_primaries", "bt709",
                "-color_trc", "bt709", "-qp", "0", str(self.source / "A001.mov"),
            ],
            check=True,
        )  # fmt: skip
        for extra in ([], ["--720p"]):
            with self.subTest(extra=extra):
                result = self.run_tool("--overwrite", *extra)
                self.assertEqual(result.returncode, 0, result.stderr)
                proxy = self.output / "A001_proxy.mov"
                video = self.streams(proxy)["streams"][0]
                self.assertEqual(video["color_range"], "tv")
                self.assertEqual(
                    {video[key] for key in ("color_space", "color_transfer", "color_primaries")},
                    {"bt709"},
                )
                frame = subprocess.run(
                    [
                        FFMPEG, "-v", "error", "-i", str(proxy), "-frames:v", "1",
                        "-vf", "extractplanes=y", "-f", "rawvideo", "pipe:1",
                    ],
                    check=True,
                    capture_output=True,
                ).stdout  # fmt: skip
                self.assertAlmostEqual(frame[0], 188, delta=2)


if __name__ == "__main__":
    unittest.main()
