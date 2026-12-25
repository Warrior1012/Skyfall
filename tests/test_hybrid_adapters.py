from types import SimpleNamespace
from types import SimpleNamespace as NS
import pytest
from safety import PrivacyMode, SafetyError, SafetyGate
from orchestrator.adapters import *


def test_local_asr_tts_vision_adapters():
    asr=LocalWhisperASRAdapter(lambda **kwargs:SimpleNamespace(text="notepad kholo",confidence=.9,language="hi"))
    assert asr.transcribe_once().text == "notepad kholo"
    spoken=[]
    class Speaker:
        def speak(self,text,wait=True,interrupt=False): spoken.append(text); return True
        def stop(self): spoken.append("STOP")
    tts=LocalSapiTTSAdapter(Speaker()); assert tts.speak("Done"); tts.stop()
    assert spoken == ["Done","STOP"]
    vision=LocalOCRVisionAdapter(ocr_fn=lambda f,origin:{"text_count":1},detect_fn=lambda f,origin:{"candidate_count":0})
    assert vision.extract_text("frame")["text_count"] == 1
    assert vision.detect_candidates("frame")["candidate_count"] == 0


def test_cloud_is_blocked_in_private_and_requires_opt_in():
    calls=[]
    class Provider:
        def generate(self,prompt): calls.append(prompt); return "cloud"
    private=OptInCloudPlannerAdapter(Provider(), safety_gate=SafetyGate(None,"PRIVATE"),
        user_consented=True,payload_cropped=True,contains_sensitive=False)
    with pytest.raises(AdapterError, match="E_PRIV_01"): private.generate("secret")
    assert calls == []
    no_consent=OptInCloudPlannerAdapter(Provider(), safety_gate=SafetyGate(None,"FREE_CLOUD_OPT_IN"),
        user_consented=False,payload_cropped=True,contains_sensitive=False)
    with pytest.raises(AdapterError): no_consent.generate("hello")
    assert calls == []
    consented=OptInCloudPlannerAdapter(Provider(), safety_gate=SafetyGate(None,"FREE_CLOUD_OPT_IN"),
        user_consented=True,payload_cropped=True,contains_sensitive=False)
    assert consented.generate("hello") == "cloud"


def test_private_inference_hierarchy_skips_cloud_and_does_not_call_it():
    called=[]
    hierarchy=InferenceHierarchy(privacy_mode=PrivacyMode.PRIVATE,cloud_authorized=True)
    result=hierarchy.resolve({InferenceTier.LOCAL_OLLAMA:lambda:"local",
        InferenceTier.AUTHORIZED_CLOUD:lambda:called.append(1)})
    assert result.value == "local" and called == []


def test_ollama_adapter_does_not_retry_runtime_typeerror():
    calls=[]
    def generate(prompt):
        calls.append(prompt); raise TypeError("inside provider")
    adapter=OllamaPlannerAdapter(generate)
    with pytest.raises(AdapterError): adapter.generate("hello")
    assert calls == ["hello"]


def test_factory_binds_only_local_existing_skyfall_adapters():
    from orchestrator.adapters import build_local_adapters
    class Speaker:
        def speak(self, text, wait=True, interrupt=False): return True
        def stop(self): pass
    config = NS(privacy_mode="PRIVATE", request_timeout_seconds=10, ollama_base_url="http://localhost:11434", ollama_model="qwen2.5:3b")
    session = NS(config=config, database=object())
    bundle = build_local_adapters(
        session, speaker=Speaker(),
        listen_fn=lambda **kw: NS(text="notepad kholo", confidence=.9, language="hi"),
        ollama_generate=lambda prompt, **kw: "local plan",
        ocr_fn=lambda frame, origin: {"text_count": 1},
        detect_fn=lambda frame, origin: {"candidate_count": 0},
    )
    assert bundle.asr.transcribe_once().text == "notepad kholo"
    assert bundle.planner.generate("task") == "local plan"
    assert bundle.inference.privacy_mode.value == "PRIVATE"
    assert bundle.vision.extract_text("frame")["text_count"] == 1


def test_free_cloud_adapter_detects_sensitive_prompt_even_when_flag_is_false():
    calls=[]
    class Provider:
        def generate(self, prompt): calls.append(prompt); return "cloud"
    adapter=OptInCloudPlannerAdapter(
        Provider(), safety_gate=SafetyGate(None,"FREE_CLOUD_OPT_IN"),
        user_consented=True, payload_cropped=True, contains_sensitive=False,
    )
    with pytest.raises(AdapterError): adapter.generate("my password is abc123")
    assert calls == []
