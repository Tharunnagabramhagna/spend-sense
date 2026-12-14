import base64
import json
import os
from subprocess import CompletedProcess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from creative_approval import CompatibleVisionModel, CreativeApprover, _video_frames


class StubVisionModel:
    name = "test-vision"

    def __init__(self, answer):
        self.answer = answer
        self.calls = []

    def inspect(self, prompt, images):
        self.calls.append((prompt, images))
        return self.answer, {"prompt_tokens": 14}


class CreativeApprovalTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dataset = Path(directory.name) / "dataset"
        self.media = self.dataset / "media"
        self.media.mkdir(parents=True)
        self.trace = Path(directory.name) / "traces" / "vision.jsonl"
        self.request = {"case_id": "fixture", "as_of": "2026-01-02", "question": "Check the artwork."}
        self.note = {"limit_id": "approved-artwork", "effective_on": "2026-01-02", "reported_on": "2026-01-02",
                     "reason": "Signed trafficking handoff. The artwork must show a blue upper."}
        self.row = {"ad_id": "fixture-ad", "scope_id": "fixture-scope", "delivery_id": "fixture-delivery",
                    "media_path": "media/still.jpg", "ad_copy": "A trainer", "cta": "Shop Now",
                    "limits": [self.note]}
        (self.media / "still.jpg").write_bytes(b"fixture image bytes")

    def test_latest_visible_signed_note_and_served_bytes_reach_model(self):
        old = {"limit_id": "old", "effective_on": "2026-01-01", "reported_on": "2026-01-01",
               "reason": "Preliminary slot spec superseded by the signed handoff. Artwork must show a black upper."}
        future = {**self.note, "limit_id": "future", "reported_on": "2026-01-03",
                  "reason": "Signed trafficking handoff. The artwork must show a red upper."}
        self.row["limits"] = [future, old, self.note]
        model = StubVisionModel({"source_id": "served_asset", "decision": "match", "observation": "Blue upper",
                                 "location": [.1, .2, .8, .7]})
        result = CreativeApprover(model, self.trace).review(self.dataset, self.request, self.row)
        self.assertEqual((result["decision"], result["rule_id"], result["source_id"]),
                         ("match", "approved-artwork", "media/still.jpg"))
        self.assertEqual(result["superseded_rule_ids"], ["old"])
        prompt, images = model.calls[0]
        self.assertIn("blue upper", prompt)
        self.assertNotIn("red upper", prompt)
        self.assertNotIn("black upper", prompt)
        self.assertEqual(base64.b64decode(images[0].split(",")[1]), b"fixture image bytes")
        trace = json.loads(self.trace.read_text(encoding="utf-8"))
        self.assertEqual((trace["model"], trace["rule_id"], trace["location"], trace["usage"]),
                         ("test-vision", "approved-artwork", [.1, .2, .8, .7], {"prompt_tokens": 14}))
        self.assertNotIn(images[0], str(trace))

    def test_unverified_reference_and_outside_media_fail_closed(self):
        model = StubVisionModel({"source_id": "served_asset", "decision": "match", "observation": "Blue upper",
                                 "location": [.1, .2, .8, 1.3]})
        approver = CreativeApprover(model)
        result = approver.review(self.dataset, self.request, self.row)
        self.assertEqual(result["decision"], "unknown")
        self.row["media_path"] = "media/../other.jpg"
        result = approver.review(self.dataset, self.request, self.row)
        self.assertEqual(result["decision"], "unknown")
        self.assertEqual(len(model.calls), 1)

    def test_video_locator_must_reference_a_supplied_original_timestamp(self):
        self.row["media_path"] = "media/cut.mp4"
        (self.media / "cut.mp4").write_bytes(b"fixture video bytes")
        model = StubVisionModel({"source_id": "served_asset", "decision": "mismatch", "observation": "Black upper",
                                 "timestamp_ms": 1650})
        approver = CreativeApprover(model)
        with patch("creative_approval._video_frames", return_value=[(0, "frame-1"), (1667, "frame-2")]):
            result = approver.review(self.dataset, self.request, self.row)
            self.assertEqual(result["decision"], "unknown")
            model.answer["timestamp_ms"] = 1667
            result = approver.review(self.dataset, self.request, self.row)
            self.assertEqual((result["decision"], result["timestamp_ms"]), ("mismatch", 1667))

    def test_video_sampling_bounds_size_count_and_recorded_playback_window(self):
        results = [CompletedProcess([], 0, stdout=b"10.0\n", stderr=b"")]
        results += [CompletedProcess([], 0, stdout=b"PNG", stderr=f" pts_time:{stamp} ".encode())
                    for stamp in (1.03, 1.96, 3.13)]
        with patch("creative_approval.shutil.which", side_effect=["ffmpeg", "ffprobe"]), \
                patch("creative_approval.subprocess.run", side_effect=results) as run:
            frames = _video_frames(self.media / "cut.mp4", (1000, 3100))
        self.assertEqual(run.call_count, 4)
        self.assertEqual([stamp for stamp, _ in frames], [1030, 1960])
        for call, offset in zip(run.call_args_list[1:], ("1.000", "1.945", "2.785")):
            command = call.args[0]
            filters = command[command.index("-vf") + 1]
            self.assertIn(f"select=gte(t\\,{offset})", filters)
            self.assertIn("min(336,iw)", filters)
            self.assertIn("min(336,ih)", filters)

    def test_reported_later_scenes_keep_opening_and_use_segment_midpoints(self):
        segments = [
            {"segment_start_ms": 0, "segment_end_ms": 3000, "cta_clicks": 400},
            {"segment_start_ms": 3000, "segment_end_ms": 4000, "cta_clicks": 70},
            {"segment_start_ms": 4000, "segment_end_ms": 7800, "cta_clicks": 244},
            {"segment_start_ms": 7800, "segment_end_ms": 9800, "cta_clicks": 47},
            {"segment_start_ms": 9800, "segment_end_ms": 12000, "cta_clicks": 500},
        ]
        results = [CompletedProcess([], 0, stdout=b"10.0\n", stderr=b"")]
        results.extend(CompletedProcess([], 0, stdout=b"PNG", stderr=f" pts_time:{stamp} ".encode())
                       for stamp in (0, 3.5, 5.9))
        with (patch.dict(os.environ, {"SPENDSENSE_VIDEO_MAX_FRAMES": "3"}),
              patch("creative_approval.shutil.which", side_effect=["ffmpeg", "ffprobe"]),
              patch("creative_approval.subprocess.run", side_effect=results) as run):
            frames = _video_frames(self.media / "cut.mp4", (0, 10000), reported_segments=segments)
        self.assertEqual([stamp for stamp, _ in frames], [0, 3500, 5900])
        for call, offset in zip(run.call_args_list[1:], ("0.000", "3.500", "5.900")):
            command = call.args[0]
            self.assertIn(f"select=gte(t\\,{offset})", command[command.index("-vf") + 1])

    def test_local_video_response_schema_requires_an_observed_timestamp(self):
        model = CompatibleVisionModel("http://127.0.0.1:11434/v1/chat/completions", "vision")
        answer = {"source_id": "served_asset", "decision": "match", "observation": "Blue upper",
                  "timestamp_ms": 1667}
        document = {"choices": [{"message": {"content": json.dumps(answer)}}], "usage": {"prompt_tokens": 20}}
        with patch("creative_approval.build_opener") as opener:
            transport = opener.return_value.open
            transport.return_value.__enter__.return_value.read.return_value = json.dumps(document).encode()
            self.assertEqual(model.inspect("prompt", ["first", "second"], frame_times=[0, 1667]),
                             (answer, {"prompt_tokens": 20}))
        request = json.loads(transport.call_args.args[0].data)
        response_format = request["response_format"]
        self.assertEqual(response_format["type"], "json_schema")
        schema = response_format["json_schema"]["schema"]
        self.assertEqual(schema["properties"]["timestamp_ms"], {"type": "integer", "enum": [0, 1667]})
        self.assertIn("timestamp_ms", schema["required"])

    def test_missing_model_and_conflicting_signed_notes_fail_closed(self):
        with patch.dict(os.environ, {}, clear=True):
            result = CreativeApprover.from_env().review(self.dataset, self.request, self.row)
        self.assertEqual(result["decision"], "unknown")
        self.assertIn("No approved vision model", result["reason"])
        self.row["limits"].append({**self.note, "limit_id": "conflict",
                                   "reason": "Signed trafficking handoff. The artwork must show a white upper."})
        model = StubVisionModel({})
        result = CreativeApprover(model).review(self.dataset, self.request, self.row)
        self.assertEqual(result["decision"], "unknown")
        self.assertIn("conflict", result["reason"])
        self.assertEqual(model.calls, [])

    def test_remote_route_requires_https_and_explicit_approval(self):
        with self.assertRaises(ValueError):
            CompatibleVisionModel("https://vision.example/v1/chat/completions", "vision")
        with self.assertRaises(ValueError):
            CompatibleVisionModel("http://vision.example/v1/chat/completions", "vision", allow_remote=True)
        local = CompatibleVisionModel("http://127.0.0.1:11434/v1/chat/completions", "vision")
        self.assertTrue(local.local)


if __name__ == "__main__":
    unittest.main()
