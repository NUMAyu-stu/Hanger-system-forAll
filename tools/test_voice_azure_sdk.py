from __future__ import annotations

import contextlib
from datetime import timedelta
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
VOICE_DIR = ROOT / "voice"
for path_entry in (str(VOICE_DIR), str(ROOT)):
    if path_entry not in sys.path:
        sys.path.insert(0, path_entry)

from body.voice_client import Voice
import azure_sdk_worker
import voice


def _build_fake_sdk(stt_results=None, tts_results=None):
    stt_iter = iter(stt_results or [])
    tts_iter = iter(tts_results or [])
    state = {
        "recognizers": 0,
        "synthesizers": 0,
        "rec_connections": [],
        "syn_connections": [],
        "mic_configs": [],
        "speaker_configs": [],
        "phrase_ops": [],
        "last_phrase_list": None,
    }

    class FakeSignal:
        def __init__(self):
            self.handlers = []

        def connect(self, handler):
            self.handlers.append(handler)

        def fire(self, evt=None):
            for handler in self.handlers:
                handler(evt)

    class FakeSpeechConfig:
        def __init__(self, subscription, region):
            self.subscription = subscription
            self.region = region
            self.speech_recognition_language = None
            self.speech_synthesis_voice_name = None
            self.output_format = None
            self.properties = {}

        def set_property(self, prop_id, value):
            self.properties[prop_id] = value

    class FakeAudioConfig:
        def __init__(self, *, use_default_microphone=False, device_name=None):
            state["mic_configs"].append({
                "use_default_microphone": use_default_microphone,
                "device_name": device_name,
            })

    class FakeAudioOutputConfig:
        def __init__(self, *, use_default_speaker=False, device_name=None):
            state["speaker_configs"].append({
                "use_default_speaker": use_default_speaker,
                "device_name": device_name,
            })

    class FakePhraseList:
        def __init__(self):
            self.phrases = []
            self.weight = None

        def clear(self):
            self.phrases.clear()
            state["phrase_ops"].append(("clear",))

        def addPhrase(self, phrase):
            self.phrases.append(phrase)
            state["phrase_ops"].append(("add", phrase))

        def setWeight(self, weight):
            self.weight = weight
            state["phrase_ops"].append(("weight", weight))

        @classmethod
        def from_recognizer(cls, _recognizer):
            if state["last_phrase_list"] is None:
                state["last_phrase_list"] = cls()
            return state["last_phrase_list"]

    class FakeRecognizer:
        def __init__(self, speech_config, audio_config):
            state["recognizers"] += 1
            self.speech_config = speech_config
            self.audio_config = audio_config

        def recognize_once_async(self):
            result = next(stt_iter)
            return SimpleNamespace(get=lambda: result)

    class FakeSynthesizer:
        def __init__(self, speech_config, audio_config):
            state["synthesizers"] += 1
            self.speech_config = speech_config
            self.audio_config = audio_config
            self.synthesis_started = FakeSignal()
            self.synthesis_completed = FakeSignal()
            self.synthesis_canceled = FakeSignal()

        def speak_text_async(self, _text):
            result = next(tts_iter)
            self.synthesis_started.fire(None)
            if result.reason == "synthesized":
                self.synthesis_completed.fire(None)
            elif result.reason == "canceled":
                self.synthesis_canceled.fire(None)
            return SimpleNamespace(get=lambda: result)

    class FakeConnection:
        def __init__(self, target_type):
            self.target_type = target_type

        def open(self, for_continuous):
            if self.target_type == "rec":
                state["rec_connections"].append(for_continuous)
            else:
                state["syn_connections"].append(for_continuous)

        @classmethod
        def from_recognizer(cls, _recognizer):
            return cls("rec")

        @classmethod
        def from_speech_synthesizer(cls, _synthesizer):
            return cls("syn")

    fake_sdk = ModuleType("azure.cognitiveservices.speech")
    fake_sdk.SpeechConfig = FakeSpeechConfig
    fake_sdk.audio = SimpleNamespace(
        AudioConfig=FakeAudioConfig,
        AudioOutputConfig=FakeAudioOutputConfig,
    )
    fake_sdk.SpeechRecognizer = FakeRecognizer
    fake_sdk.SpeechSynthesizer = FakeSynthesizer
    fake_sdk.PhraseListGrammar = FakePhraseList
    fake_sdk.Connection = FakeConnection
    fake_sdk.OutputFormat = SimpleNamespace(Detailed="detailed")
    fake_sdk.ResultReason = SimpleNamespace(
        RecognizedSpeech="recognized",
        NoMatch="no_match",
        Canceled="canceled",
        SynthesizingAudioCompleted="synthesized",
    )
    fake_sdk.PropertyId = SimpleNamespace(
        SpeechServiceResponse_JsonResult="json-result",
        SpeechServiceResponse_SynthesisFirstByteLatencyMs="first-byte-ms",
        SpeechServiceResponse_SynthesisFinishLatencyMs="finish-ms",
        SpeechServiceConnection_InitialSilenceTimeoutMs="initial-silence-ms",
        Speech_SegmentationSilenceTimeoutMs="seg-silence-ms",
        Speech_SegmentationMaximumTimeMs="max-seg-ms",
    )
    return fake_sdk, state


class P0RealSdkOfflineTests(unittest.TestCase):
    def test_real_azure_sdk_1_53_1_constructs_mic_and_speaker_without_network(self):
        import azure.cognitiveservices.speech as speechsdk

        with patch.dict(
            os.environ,
            {
                "AZURE_SPEECH_KEY": "00000000000000000000000000000000",
                "AZURE_SPEECH_REGION": "japaneast",
            },
        ):
            config = azure_sdk_worker._make_speech_config(speechsdk)
            mic = azure_sdk_worker._audio_input_config(speechsdk)
            spk = azure_sdk_worker._audio_output_config(speechsdk)
            rec = speechsdk.SpeechRecognizer(speech_config=config, audio_config=mic)
            pl = speechsdk.PhraseListGrammar.from_recognizer(rec)
            pl.addPhrase("預けたい")
            pl.setWeight(2.0)
            pl.clear()
            syn = speechsdk.SpeechSynthesizer(speech_config=config, audio_config=spk)
            conn_rec = speechsdk.Connection.from_recognizer(rec)
            conn_syn = speechsdk.Connection.from_speech_synthesizer(syn)

        self.assertEqual(config.speech_recognition_language, "ja-JP")
        self.assertEqual(config.speech_synthesis_voice_name, "ja-JP-NanamiNeural")
        self.assertIsNotNone(conn_rec)
        self.assertIsNotNone(conn_syn)


class P1ReuseAndHalfDuplexTests(unittest.TestCase):
    def test_speech_config_sets_sdk_silence_and_segmentation_properties(self):
        fake_sdk, _ = _build_fake_sdk()
        with patch.dict(
            os.environ,
            {
                "AZURE_SPEECH_KEY": "dummy-key",
                "AZURE_SPEECH_REGION": "japaneast",
            },
            clear=True,
        ):
            cfg_default = azure_sdk_worker._make_speech_config(fake_sdk)
        self.assertEqual(cfg_default.properties["initial-silence-ms"], "5000")
        self.assertEqual(cfg_default.properties["seg-silence-ms"], "800")
        self.assertNotIn("max-seg-ms", cfg_default.properties)

        with patch.dict(
            os.environ,
            {
                "AZURE_SPEECH_KEY": "dummy-key",
                "AZURE_SPEECH_REGION": "japaneast",
                "VOICE_DIAGNOSTIC_MODE": "1",
                "AZURE_SPEECH_SEGMENTATION_SILENCE_MS": "700",
                "AZURE_SPEECH_MAX_SEGMENT_MS": "25000",
            },
            clear=True,
        ):
            cfg_diag = azure_sdk_worker._make_speech_config(fake_sdk)
        self.assertEqual(cfg_diag.properties["initial-silence-ms"], "10000")
        self.assertEqual(cfg_diag.properties["seg-silence-ms"], "700")
        self.assertEqual(cfg_diag.properties["max-seg-ms"], "25000")

        with patch.dict(
            os.environ,
            {
                "AZURE_SPEECH_KEY": "dummy-key",
                "AZURE_SPEECH_REGION": "japaneast",
                "AZURE_SPEECH_MAX_SEGMENT_MS": "8000",
            },
            clear=True,
        ):
            with self.assertRaises(ValueError):
                azure_sdk_worker._make_speech_config(fake_sdk)

    def test_synthesizer_reused_across_five_calls_and_waits_for_playback(self):
        tts_results = [
            SimpleNamespace(
                reason="synthesized",
                audio_duration=timedelta(seconds=1.5 if i == 0 else 0.2),
                properties={"first-byte-ms": "100", "finish-ms": "200"},
            )
            for i in range(5)
        ]
        fake_sdk, state = _build_fake_sdk(tts_results=tts_results)
        with patch.dict(
            os.environ,
            {
                "AZURE_SPEECH_KEY": "dummy-key",
                "AZURE_SPEECH_REGION": "japaneast",
                "VOICE_TTS_POST_PLAYBACK_GUARD_SEC": "0.2",
            },
        ):
            cfg = azure_sdk_worker._make_speech_config(fake_sdk)
            holder = azure_sdk_worker._PersistentSynthesizer()
            sleeps = []
            responses = [
                azure_sdk_worker._synthesize(
                    f"案内{i + 1}",
                    "ja-JP-NanamiNeural",
                    speechsdk=fake_sdk,
                    speech_config=cfg,
                    synthesizer_holder=holder,
                    sleep_fn=sleeps.append,
                )
                for i in range(5)
            ]

        self.assertEqual(state["synthesizers"], 1)
        self.assertEqual(state["syn_connections"], [True])
        self.assertEqual(state["speaker_configs"], [{"use_default_speaker": True, "device_name": None}])
        self.assertEqual([r["call_index"] for r in responses], [1, 2, 3, 4, 5])
        self.assertEqual([r["synthesizer_reused"] for r in responses], [False, True, True, True, True])
        self.assertGreater(sleeps[0], 1.6)
        self.assertEqual(responses[1]["timings"]["synthesizer_init_seconds"], 0.0)
        self.assertEqual(responses[1]["timings"]["connection_open_seconds"], 0.0)

    def test_recognizer_reused_and_clears_phrase_list_every_call(self):
        nbest = json.dumps({"NBest": [{"Display": "Mサイズ", "Confidence": 0.94}]})
        stt_results = [
            SimpleNamespace(
                reason="recognized",
                text="Mサイズ",
                duration=12_000_000,
                properties={"json-result": nbest},
            ),
            SimpleNamespace(
                reason="recognized",
                text="山田",
                duration=9_000_000,
                properties={"json-result": json.dumps({"NBest": [{"Display": "山田", "Confidence": 0.9}]})},
            ),
        ]
        fake_sdk, state = _build_fake_sdk(stt_results=stt_results)
        with patch.dict(
            os.environ,
            {"AZURE_SPEECH_KEY": "dummy-key", "AZURE_SPEECH_REGION": "japaneast"},
        ):
            cfg = azure_sdk_worker._make_speech_config(fake_sdk)
            holder = azure_sdk_worker._PersistentRecognizer()
            first = azure_sdk_worker._recognize_mic(
                ["S", "M", "L"],
                2.0,
                speechsdk=fake_sdk,
                speech_config=cfg,
                recognizer_holder=holder,
            )
            second = azure_sdk_worker._recognize_mic(
                [],
                1.0,
                speechsdk=fake_sdk,
                speech_config=cfg,
                recognizer_holder=holder,
            )

        self.assertEqual(state["recognizers"], 1)
        self.assertEqual(state["rec_connections"], [False])
        self.assertEqual(state["mic_configs"], [{"use_default_microphone": True, "device_name": None}])
        self.assertFalse(first["recognizer_reused"])
        self.assertTrue(second["recognizer_reused"])
        self.assertEqual(state["last_phrase_list"].phrases, [])
        self.assertEqual(
            state["phrase_ops"],
            [("clear",), ("add", "S"), ("add", "M"), ("add", "L"), ("weight", 2.0), ("clear",)],
        )

    def test_listen_runs_tts_before_mic_recognition_and_hides_credentials(self):
        actions = []

        class FakeWorker:
            def __init__(self, _timeout):
                self.process = SimpleNamespace(poll=lambda: None)

            def request(self, payload, _timeout):
                actions.append(payload["action"])
                if payload["action"] == "speak":
                    return {
                        "status": "synthesized",
                        "voice_name": payload["voice_name"],
                        "call_index": 1,
                        "synthesizer_reused": False,
                        "playback_completed": True,
                        "timings": {"total_seconds": 0.3},
                    }
                return {
                    "status": "recognized",
                    "text": "エムサイズでお願いします",
                    "truncated_suspected": False,
                    "call_index": 1,
                    "recognizer_reused": False,
                    "phrase_count": len(payload["phrases"]),
                    "phrase_weight": payload["phrase_weight"],
                    "timings": {"total_seconds": 0.5},
                }

        log = io.StringIO()
        with (
            patch.dict(
                os.environ,
                {
                    "AZURE_SPEECH_KEY": "super-secret-key-xyz",
                    "AZURE_SPEECH_REGION": "japaneast",
                    "AZURE_SPEECH_PHRASE_WEIGHT": "2.0",
                    "VOICE_READY_BEEP": "0",
                },
            ),
            patch.object(voice, "_WORKER", None),
            patch.object(voice, "_AzureSdkWorker", FakeWorker),
            contextlib.redirect_stdout(log),
        ):
            result = voice.listen("服のサイズを言ってください", ["S", "M", "L", "やめる"])

        self.assertEqual(actions, ["speak", "recognize_mic"])
        self.assertEqual(result, {"ok": True, "choice": "M", "text": "エムサイズでお願いします"})
        self.assertNotIn("super-secret-key-xyz", log.getvalue())


class P2SafetyProtocolAndTimeoutTests(unittest.TestCase):
    def test_voice_module_loads_via_body_protocol_loader_and_roundtrips_json(self):
        voice_path = VOICE_DIR / "voice.py"
        voice_client = Voice(voice_path)
        self.assertIsNone(voice_client.load_error)

        spec = importlib.util.spec_from_file_location("hanger_voice_poc", voice_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertTrue(callable(module.listen))
        self.assertTrue(callable(module.listen_text))
        self.assertTrue(callable(module.speak))

        with patch.object(module, "_speak"), patch.object(
            module, "_get_worker"
        ), patch.object(
            module,
            "_recognize_mic",
            return_value=("動かしてください", False),
        ):
            with patch.dict(
                os.environ,
                {
                    "AZURE_SPEECH_KEY": "k",
                    "AZURE_SPEECH_REGION": "japaneast",
                    "VOICE_READY_BEEP": "0",
                },
            ):
                reply = module.listen("確認", ["動かして", "やめる"])
        cloned = json.loads(json.dumps(reply, ensure_ascii=False))
        self.assertEqual(cloned, {"ok": True, "choice": "動かして", "text": "動かしてください"})

    def test_strict_choice_matching_and_rejection_of_unsafe_utterances(self):
        accepted = (
            ("S", ["S", "M", "L", "やめる"], "S"),
            ("エス", ["S", "M", "L", "やめる"], "S"),
            ("Sサイズ", ["S", "M", "L", "やめる"], "S"),
            ("えむでお願いします", ["S", "M", "L", "やめる"], "M"),
            ("エルサイズ", ["S", "M", "L", "やめる"], "L"),
            ("動かして", ["動かして", "やめる"], "動かして"),
            ("動かしてください", ["動かして", "やめる"], "動かして"),
            ("やめてください", ["S", "M", "L", "やめる"], "やめる"),
            ("キャンセル", ["S", "M", "L", "やめる"], "やめる"),
            ("中止", ["はい", "いいえ", "キャンセル"], "キャンセル"),
            ("かけたいです", ["掛ける", "終わり"], "掛ける"),
            ("終了します", ["掛ける", "終わり"], "終わり"),
            ("はいはい", ["はい", "いいえ", "キャンセル"], "はい"),
            ("いいえ、いいえ", ["はい", "いいえ", "キャンセル"], "いいえ"),
        )
        for text, choices, expected in accepted:
            with self.subTest(accepted=text):
                self.assertEqual(voice._match_choice(text, choices), expected)

        rejected = (
            ("Sじゃない", ["S", "M", "L", "やめる"]),
            ("Mではない", ["S", "M", "L", "やめる"]),
            ("動かさない", ["動かして", "やめる"]),
            ("動かさないでください", ["動かして", "やめる"]),
            ("たぶんM", ["S", "M", "L", "やめる"]),
            ("Sかな", ["S", "M", "L", "やめる"]),
            ("動かしていいかな", ["動かして", "やめる"]),
            ("SかM", ["S", "M", "L", "やめる"]),
            ("SS", ["S", "M", "L", "やめる"]),
            ("LL", ["S", "M", "L", "やめる"]),
            ("やめて、動かして", ["動かして", "やめる"]),
            ("はい、いいえ", ["はい", "いいえ", "キャンセル"]),
            ("はい、キャンセル", ["はい", "いいえ", "キャンセル"]),
            ("Mやめる", ["S", "M", "L", "やめる"]),
            ("掛けない", ["掛ける", "終わり"]),
        )
        for text, choices in rejected:
            with self.subTest(rejected=text):
                self.assertIsNone(voice._match_choice(text, choices))

    def test_real_subprocess_timeout_kills_hung_worker_and_recovers(self):
        script = (
            "import json, sys, time\n"
            "sys.stdout.write(json.dumps({'status': 'ready'}) + '\\n')\n"
            "sys.stdout.flush()\n"
            "for line in sys.stdin:\n"
            "    req = json.loads(line)\n"
            "    if req.get('action') == 'speak':\n"
            "        time.sleep(30)\n"
            "    else:\n"
            "        sys.stdout.write(json.dumps({'status': 'ok'}) + '\\n')\n"
            "        sys.stdout.flush()\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            hung_worker_path = Path(tmp) / "hung_worker.py"
            hung_worker_path.write_text(script, encoding="utf-8")

            worker = voice._AzureSdkWorker(timeout=5.0, worker_path=hung_worker_path)
            with self.assertRaises(voice.VoiceProcessTimeout):
                worker.request({"action": "speak", "text": "test", "voice_name": "ja-JP-NanamiNeural"}, timeout=0.25)
            self.assertIsNotNone(worker.process.poll())

        # Verify listen() handles VoiceProcessTimeout safely and recovers on next call
        workers_created = []

        class HungOnSpeakWorker:
            def __init__(self, _timeout):
                self.rc = None
                self.process = SimpleNamespace(poll=lambda: self.rc)
                workers_created.append("hung")

            def request(self, _payload, _timeout):
                self.close()
                raise voice.VoiceProcessTimeout("Azure Speech timed out during TTS synthesis/playback")

            def close(self):
                self.rc = -9

        class GoodWorker:
            def __init__(self, _timeout):
                self.rc = None
                self.process = SimpleNamespace(poll=lambda: self.rc)
                workers_created.append("good")

            def request(self, payload, _timeout):
                if payload["action"] == "speak":
                    return {
                        "status": "synthesized",
                        "voice_name": payload["voice_name"],
                        "call_index": 1,
                        "synthesizer_reused": False,
                        "playback_completed": True,
                        "timings": {"total_seconds": 0.1},
                    }
                return {
                    "status": "recognized",
                    "text": "預けたい",
                    "truncated_suspected": False,
                    "call_index": 1,
                    "recognizer_reused": False,
                    "phrase_count": 2,
                    "phrase_weight": 1.0,
                    "timings": {"total_seconds": 0.1},
                }

        seq = iter([HungOnSpeakWorker, GoodWorker])
        with (
            patch.dict(
                os.environ,
                {
                    "AZURE_SPEECH_KEY": "secret-key",
                    "AZURE_SPEECH_REGION": "japaneast",
                    "VOICE_READY_BEEP": "0",
                },
            ),
            patch.object(voice, "_WORKER", None),
            patch.object(voice, "_AzureSdkWorker", side_effect=lambda t: next(seq)(t)),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            first = voice.listen("選んでください", ["預けたい", "キャンセル"])
            second = voice.listen("選んでください", ["預けたい", "キャンセル"])

        self.assertEqual(workers_created, ["hung", "good"])
        self.assertFalse(first["ok"])
        self.assertEqual(second, {"ok": True, "choice": "預けたい", "text": "預けたい"})

    def test_truncated_no_match_and_communication_errors_never_succeed(self):
        # 1. Truncated speech triggers retry then safe failure
        with (
            patch.dict(
                os.environ,
                {
                    "AZURE_SPEECH_KEY": "k",
                    "AZURE_SPEECH_REGION": "japaneast",
                    "VOICE_READY_BEEP": "0",
                },
            ),
            patch.object(voice, "_get_worker"),
            patch.object(voice, "_speak") as speak_mock,
            patch.object(
                voice,
                "_recognize_mic",
                side_effect=[("預けたい", True), ("預けたい", True)],
            ),
        ):
            res = voice.listen("選んでください", ["預けたい", "キャンセル"])
        self.assertFalse(res["ok"])
        self.assertEqual(speak_mock.call_count, 2)

        # 2. Canceled / NoMatch / Communication failure reset worker objects
        canceled_stt = SimpleNamespace(
            reason="canceled",
            cancellation_details=SimpleNamespace(
                reason=SimpleNamespace(name="Error"),
                error_code=SimpleNamespace(name="ConnectionFailure"),
            ),
        )
        no_match_stt = SimpleNamespace(
            reason="no_match",
            no_match_details=SimpleNamespace(reason=SimpleNamespace(name="InitialSilenceTimeout")),
        )
        ok_stt = SimpleNamespace(
            reason="recognized",
            text="はい",
            duration=5_000_000,
            properties={},
        )
        fake_sdk, state = _build_fake_sdk(stt_results=[canceled_stt, no_match_stt, ok_stt])
        with patch.dict(
            os.environ,
            {"AZURE_SPEECH_KEY": "k", "AZURE_SPEECH_REGION": "japaneast"},
        ):
            cfg = azure_sdk_worker._make_speech_config(fake_sdk)
            holder = azure_sdk_worker._PersistentRecognizer()
            r1 = azure_sdk_worker._recognize_mic(["はい"], 1.0, speechsdk=fake_sdk, speech_config=cfg, recognizer_holder=holder)
            r2 = azure_sdk_worker._recognize_mic(["はい"], 1.0, speechsdk=fake_sdk, speech_config=cfg, recognizer_holder=holder)
            r3 = azure_sdk_worker._recognize_mic(["はい"], 1.0, speechsdk=fake_sdk, speech_config=cfg, recognizer_holder=holder)

        self.assertEqual(r1["status"], "communication_error")
        self.assertEqual(r2["status"], "no_match")
        self.assertEqual(r2["no_match_reason"], "InitialSilenceTimeout")
        self.assertEqual(r3["status"], "recognized")
        self.assertEqual(state["recognizers"], 2)

        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(voice.VoiceProcessError, "communication failed"):
                voice._parse_stt_response(r1)

    def test_cancellation_error_details_are_reported_without_leaking_key(self):
        bad_request = SimpleNamespace(
            reason="canceled",
            cancellation_details=SimpleNamespace(
                reason=SimpleNamespace(name="Error"),
                error_code=SimpleNamespace(name="BadRequest"),
                error_details="WebSocket upgrade failed: 400 BadRequest key=super-secret-123 Ocp-Apim-Subscription-Key=super-secret-123",
            ),
        )
        fake_sdk, _ = _build_fake_sdk(stt_results=[bad_request])
        with patch.dict(
            os.environ,
            {"AZURE_SPEECH_KEY": "super-secret-123", "AZURE_SPEECH_REGION": "japaneast"},
        ):
            cfg = azure_sdk_worker._make_speech_config(fake_sdk)
            holder = azure_sdk_worker._PersistentRecognizer()
            res = azure_sdk_worker._recognize_mic(
                ["はい"],
                1.0,
                speechsdk=fake_sdk,
                speech_config=cfg,
                recognizer_holder=holder,
            )

        self.assertEqual(res["status"], "canceled")
        self.assertEqual(res["error_code"], "BadRequest")
        self.assertIn("[REDACTED]", res["error_details"])
        self.assertNotIn("super-secret-123", res["error_details"])

        log = io.StringIO()
        with (
            patch.dict(os.environ, {"AZURE_SPEECH_KEY": "super-secret-123"}),
            contextlib.redirect_stdout(log),
        ):
            with self.assertRaises(voice.VoiceProcessError) as ctx:
                voice._parse_stt_response(res)
        self.assertIn("BadRequest", str(ctx.exception))
        self.assertNotIn("super-secret-123", str(ctx.exception))
        self.assertNotIn("super-secret-123", log.getvalue())

    def test_listen_plays_beep_after_tts_and_before_mic(self):
        order = []
        fake_winsound = SimpleNamespace(
            Beep=lambda freq, dur: order.append(("beep", freq, dur))
        )
        with (
            patch.dict(
                os.environ,
                {
                    "AZURE_SPEECH_KEY": "k",
                    "AZURE_SPEECH_REGION": "japaneast",
                    "VOICE_READY_BEEP": "1",
                },
            ),
            patch.dict(sys.modules, {"winsound": fake_winsound}),
            patch.object(voice, "_get_worker"),
            patch.object(
                voice,
                "_speak",
                side_effect=lambda _t: order.append(("speak",)),
            ),
            patch.object(
                voice,
                "_recognize_mic",
                side_effect=lambda _d, phrases=None: (order.append(("mic",)), ("はい", False))[1],
            ),
        ):
            res = voice.listen("確認", ["はい", "いいえ"])

        self.assertTrue(res["ok"])
        self.assertEqual(order, [("speak",), ("beep", 880, 120), ("mic",)])

    def test_listen_enforces_strict_deadline_and_recovers_with_new_worker(self):
        import time as _time

        script = (
            "import json, sys, time\n"
            "sys.stdout.write(json.dumps({'status': 'ready'}) + '\\n')\n"
            "sys.stdout.flush()\n"
            "for line in sys.stdin:\n"
            "    req = json.loads(line)\n"
            "    action = req.get('action')\n"
            "    if action == 'speak':\n"
            "        sys.stdout.write(json.dumps({'status': 'synthesized', 'voice_name': req['voice_name'], 'call_index': 1, 'synthesizer_reused': False, 'playback_completed': True, 'timings': {'total_seconds': 0.05}}) + '\\n')\n"
            "        sys.stdout.flush()\n"
            "    elif action == 'recognize_mic':\n"
            "        if req.get('phrases') == ['HUNG']:\n"
            "            time.sleep(30)\n"
            "        else:\n"
            "            sys.stdout.write(json.dumps({'status': 'recognized', 'text': 'はい', 'truncated_suspected': False, 'call_index': 1, 'recognizer_reused': False, 'phrase_count': 1, 'phrase_weight': 1.0, 'timings': {'total_seconds': 0.05}}) + '\\n')\n"
            "            sys.stdout.flush()\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            worker_path = Path(tmp) / "test_worker.py"
            worker_path.write_text(script, encoding="utf-8")
            real_worker_cls = voice._AzureSdkWorker

            def _spawn(timeout):
                return real_worker_cls(timeout, worker_path=worker_path)

            with (
                patch.dict(
                    os.environ,
                    {
                        "AZURE_SPEECH_KEY": "secret-key",
                        "AZURE_SPEECH_REGION": "japaneast",
                        "VOICE_TIMEOUT_SEC": "2.5",
                        "VOICE_READY_BEEP": "0",
                    },
                ),
                patch.object(voice, "_WORKER", None),
                patch.object(voice, "_AzureSdkWorker", side_effect=_spawn),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                t0 = _time.monotonic()
                res1 = voice.listen("確認", ["HUNG"])
                elapsed1 = _time.monotonic() - t0
                res2 = voice.listen("復帰確認", ["はい", "いいえ"])
                voice.close()

        self.assertFalse(res1["ok"])
        self.assertLess(elapsed1, 2.5)
        self.assertEqual(res2, {"ok": True, "choice": "はい", "text": "はい"})

    def test_listen_skips_retry_prompt_when_remaining_time_is_too_short(self):
        speak_calls = []
        clock = {"now": 100.0}

        def fake_speak(text):
            speak_calls.append(text)

        def fake_rec(_deadline, phrases=None):
            clock["now"] = 113.0  # Leave < _MIN_RETRY_REMAINING_SEC (3.5s) before 114.65s deadline
            return "", False

        with (
            patch.dict(
                os.environ,
                {
                    "AZURE_SPEECH_KEY": "k",
                    "AZURE_SPEECH_REGION": "japaneast",
                    "VOICE_TIMEOUT_SEC": "15",
                    "VOICE_READY_BEEP": "0",
                },
            ),
            patch.object(voice, "_get_worker"),
            patch.object(voice, "_speak", side_effect=fake_speak),
            patch.object(voice, "_recognize_mic", side_effect=fake_rec),
            patch.object(voice.time, "monotonic", side_effect=lambda: clock["now"]),
        ):
            res = voice.listen("選んでください", ["はい", "いいえ"])

        self.assertFalse(res["ok"])
        self.assertEqual(speak_calls, ["選んでください"])

    def test_detailed_metrics_extracts_snr_and_confidence_and_enables_request_snr(self):
        fake_sdk, _ = _build_fake_sdk()
        fake_sdk.PropertyId.SpeechServiceResponse_RequestSnr = "request-snr"
        with patch.dict(
            os.environ,
            {"AZURE_SPEECH_KEY": "k", "AZURE_SPEECH_REGION": "japaneast"},
        ):
            cfg = azure_sdk_worker._make_speech_config(fake_sdk)
        self.assertEqual(cfg.properties["request-snr"], "true")

        detailed = json.dumps({
            "SNR": 14.5,
            "NBest": [
                {"Display": "はい", "Confidence": 0.92},
                {"Display": "はいはい", "Confidence": 0.41},
            ],
        })
        result = SimpleNamespace(properties={"json-result": detailed})
        candidates, status, snr, conf = azure_sdk_worker._detailed_metrics(result, fake_sdk)
        self.assertEqual(status, "available")
        self.assertEqual(snr, 14.5)
        self.assertEqual(conf, 0.92)
        self.assertEqual(len(candidates), 2)

    def test_noise_guard_rejects_low_confidence_and_low_snr_when_enabled(self):
        low_conf_res = {
            "status": "recognized",
            "text": "動かして",
            "truncated_suspected": False,
            "confidence": 0.40,
            "snr": 12.0,
        }
        low_snr_res = {
            "status": "recognized",
            "text": "はい",
            "truncated_suspected": False,
            "confidence": 0.90,
            "snr": 2.5,
        }
        with patch.dict(os.environ, {"VOICE_NOISE_GUARD": "1", "VOICE_MIN_CONFIDENCE": "0.60", "VOICE_MIN_SNR": "6.0"}), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(voice._parse_stt_response(low_conf_res), ("", False))
            self.assertEqual(voice._parse_stt_response(low_snr_res), ("", False))

        with patch.dict(os.environ, {"VOICE_NOISE_GUARD": "0"}), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(voice._parse_stt_response(low_conf_res), ("動かして", False))
            self.assertEqual(voice._parse_stt_response(low_snr_res), ("はい", False))

    def test_match_choice_caps_repetition_to_prevent_hallucination_runaway(self):
        self.assertEqual(voice._match_choice("はいはい", ["はい", "いいえ"]), "はい")
        self.assertIsNone(voice._match_choice("いいえ" * 5, ["はい", "いいえ"]))

    def test_ready_beep_is_disabled_by_default(self):
        beeps = []
        fake_winsound = SimpleNamespace(Beep=lambda freq, dur: beeps.append((freq, dur)))
        env = {
            "AZURE_SPEECH_KEY": "k",
            "AZURE_SPEECH_REGION": "japaneast",
        }
        with (
            patch.dict(os.environ, env, clear=True),
            patch.dict(sys.modules, {"winsound": fake_winsound}),
            patch.object(voice, "_get_worker"),
            patch.object(voice, "_speak"),
            patch.object(voice, "_recognize_mic", return_value=("はい", False)),
        ):
            res = voice.listen("確認", ["はい", "いいえ"])
        self.assertTrue(res["ok"])
        self.assertEqual(beeps, [])

    def test_retry_skips_when_under_five_seconds_and_runs_when_sufficient(self):
        def run_with_elapsed(elapsed_after_first: float) -> list[str]:
            speak_calls = []
            clock = {"now": 100.0}

            def fake_speak(text):
                speak_calls.append(text)

            def fake_rec(_deadline, phrases=None):
                clock["now"] = 100.0 + elapsed_after_first
                return "", False

            with (
                patch.dict(
                    os.environ,
                    {
                        "AZURE_SPEECH_KEY": "k",
                        "AZURE_SPEECH_REGION": "japaneast",
                        "VOICE_TIMEOUT_SEC": "15",
                        "VOICE_READY_BEEP": "0",
                    },
                ),
                patch.object(voice, "_get_worker"),
                patch.object(voice, "_speak", side_effect=fake_speak),
                patch.object(voice, "_recognize_mic", side_effect=fake_rec),
                patch.object(voice.time, "monotonic", side_effect=lambda: clock["now"]),
            ):
                res = voice.listen("選んでください", ["はい", "いいえ"])
            self.assertFalse(res["ok"])
            return speak_calls

        # Deadline = 114.65s; 10.65s elapsed leaves 4.0s (< 5.0s) -> skip retry
        self.assertEqual(run_with_elapsed(10.65), ["選んでください"])
        # 8.65s elapsed leaves 6.0s (>= 5.0s) -> run retry prompt
        self.assertEqual(run_with_elapsed(8.65), ["選んでください", voice._RETRY_PROMPT])

    def test_prompt_and_retry_playback_do_not_consume_answer_deadline(self):
        # Pi実測（2026-12-21）: 問いかけTTS約6〜8秒＋棄却後の再案内TTS約3秒が
        # 読み上げ込み15秒を圧迫し、2回目STTに1.86秒しか残らず時間切れになった。
        # 読み上げは答える時間（既定25秒）に数えないことを固定する。
        clock = {"now": 100.0}
        deadlines = []
        attempts = {"count": 0}

        def fake_speak(text):
            # 問いかけ7秒、再案内3秒の読み上げを再現する
            clock["now"] += 7.0 if text != voice._RETRY_PROMPT else 3.0

        def fake_rec(deadline, phrases=None, free_text=False):
            deadlines.append(deadline)
            attempts["count"] += 1
            if attempts["count"] == 1:
                clock["now"] += 4.0  # 1回目STT（棄却相当）
                return "", False
            return "はい", False

        env = {
            "AZURE_SPEECH_KEY": "k",
            "AZURE_SPEECH_REGION": "japaneast",
            "VOICE_READY_BEEP": "0",
        }
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(voice, "_get_worker"),
            patch.object(voice, "_speak", side_effect=fake_speak),
            patch.object(voice, "_recognize_mic", side_effect=fake_rec),
            patch.object(voice.time, "monotonic", side_effect=lambda: clock["now"]),
        ):
            res = voice.listen("選んでください", ["はい", "いいえ"])

        self.assertTrue(res["ok"])
        # 期限は問いかけ完了（107.0）から既定25秒-予備0.35秒
        self.assertAlmostEqual(deadlines[0], 107.0 + 25.0 - 0.35)
        # 再案内の3秒ぶん期限が後ろへずれる（答える時間は減らない）
        self.assertAlmostEqual(deadlines[1], deadlines[0] + 3.0)

    def test_stt_recognition_started_progress_waits_for_session_started_event(self):
        events = []

        class EventFakeSdk:
            class PhraseListGrammar:
                @staticmethod
                def from_recognizer(_rec):
                    return SimpleNamespace(
                        clear=lambda: None,
                        addPhrase=lambda _p: None,
                        setWeight=lambda _w: None,
                    )

            class ResultReason:
                RecognizedSpeech = "recognized"
                NoMatch = "no_match"
                Canceled = "canceled"

            class PropertyId:
                SpeechServiceResponse_JsonResult = "json-result"

            class SpeechRecognizer:
                def __init__(self, speech_config, audio_config):
                    self.handlers = []
                    self.session_started = SimpleNamespace(connect=self.handlers.append)

                def recognize_once_async(self):
                    events.append("recognize_called")
                    for handler in self.handlers:
                        handler(None)
                        handler(None)  # duplicate fire must emit progress only once
                    return SimpleNamespace(
                        get=lambda: SimpleNamespace(
                            reason="recognized",
                            text="掛ける",
                            duration=5_000_000,
                            properties={},
                        )
                    )

            audio = SimpleNamespace(
                AudioConfig=lambda **kwargs: SimpleNamespace(**kwargs),
            )

        def progress(stage, _seconds):
            events.append(stage)

        with patch.dict(
            os.environ,
            {"AZURE_SPEECH_KEY": "k", "AZURE_SPEECH_REGION": "japaneast"},
        ):
            holder = azure_sdk_worker._PersistentRecognizer()
            res = azure_sdk_worker._recognize_mic(
                ["掛ける"],
                1.0,
                speechsdk=EventFakeSdk,
                speech_config=SimpleNamespace(),
                recognizer_holder=holder,
                progress=progress,
            )

        self.assertEqual(res["status"], "recognized")
        self.assertEqual(
            events,
            ["stt_recognizer_init", "recognize_called", "stt_recognition_started", "stt_recognition_completed"],
        )

    def test_cloak_and_home_width_aliases_accept_natural_phrases_and_reject_negations(self):
        accepted = (
            ("お預けしたい", ["預けたい", "返して", "キャンセル"], "預けたい"),
            ("返してください", ["預けたい", "返して", "キャンセル"], "返して"),
            ("顔でお願いします", ["顔", "名前", "キャンセル"], "顔"),
            ("名前で", ["顔", "名前", "キャンセル"], "名前"),
            ("サイズでお願いします", ["サイズ", "センチ", "登録した人", "カメラ", "やめる"], "サイズ"),
            ("カメラで", ["サイズ", "センチ", "登録した人", "カメラ", "やめる"], "カメラ"),
        )
        for text, choices, expected in accepted:
            with self.subTest(accepted=text):
                self.assertEqual(voice._match_choice(text, choices), expected)

        rejected = (
            ("預けない", ["預けたい", "返して", "キャンセル"]),
            ("返さない", ["預けたい", "返して", "キャンセル"]),
            ("顔か名前", ["顔", "名前", "キャンセル"]),
            ("サイズじゃない", ["サイズ", "センチ", "登録した人", "カメラ", "やめる"]),
        )
        for text, choices in rejected:
            with self.subTest(rejected=text):
                self.assertIsNone(voice._match_choice(text, choices))

    def test_free_text_uses_lower_confidence_threshold_while_choices_stay_strict(self):
        mid_conf_res = {
            "status": "recognized",
            "text": "テスト名",
            "truncated_suspected": False,
            "confidence": 0.49,
            "snr": 0.0,
        }
        very_low_conf_res = {
            "status": "recognized",
            "text": "テスト名",
            "truncated_suspected": False,
            "confidence": 0.35,
            "snr": 0.0,
        }
        with (
            patch.dict(
                os.environ,
                {
                    "VOICE_NOISE_GUARD": "1",
                    "VOICE_MIN_CONFIDENCE": "0.60",
                    "VOICE_TEXT_MIN_CONFIDENCE": "0.40",
                },
            ),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(voice._parse_stt_response(mid_conf_res, free_text=False), ("", False))
            self.assertEqual(voice._parse_stt_response(mid_conf_res, free_text=True), ("テスト名", False))
            self.assertEqual(voice._parse_stt_response(very_low_conf_res, free_text=True), ("", False))

    def test_name_normalization_strips_polite_wrappers_and_punctuation(self):
        from tools import mock_cloak_voice_bridge, voice_live_test

        cases = (
            ("佐藤です。", "佐藤"),
            ("鈴木。", "鈴木"),
            ("私は田中と申します。", "田中"),
            ("名前は、高橋さんです。", "高橋"),
            ("山田様です。", "山田"),
            ("です。", ""),
            ("佐藤", "佐藤"),
        )
        for name, fn in (
            ("voice_live_test", voice_live_test._normalize_name),
            ("mock_cloak_voice_bridge", mock_cloak_voice_bridge._normalize_name),
        ):
            for raw, expected in cases:
                with self.subTest(module=name, raw=raw):
                    self.assertEqual(fn(raw), expected)


if __name__ == "__main__":
    unittest.main()
