import time

import config
import app
import llm_client
from app import save_uploaded_files
import src.rag_pipeline as rag_pipeline
import src.retrieval as retrieval


class FakeUpload:
    def __init__(self, name: str, content: bytes):
        self.name = name
        self._content = content

    def getvalue(self) -> bytes:
        return self._content


def test_upload_with_existing_name_keeps_both_versions(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DOCUMENTS_DIR", tmp_path)

    original, = save_uploaded_files([FakeUpload("policy.txt", b"old policy")], set())
    updated, = save_uploaded_files([FakeUpload("policy.txt", b"new policy")], set())

    assert original[0] != updated[0]
    assert original[0].read_bytes() == b"old policy"
    assert updated[0].read_bytes() == b"new policy"


def test_already_processed_upload_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DOCUMENTS_DIR", tmp_path)
    upload = FakeUpload("policy.txt", b"policy")
    saved, = save_uploaded_files([upload], set())

    assert save_uploaded_files([upload], {saved[1]}) == []
    assert len(save_uploaded_files([upload, upload], set())) == 1


def test_fast_mode_skips_query_expansion(monkeypatch):
    def unexpected_model_call():
        raise AssertionError("Fast mode must not request query expansion.")

    monkeypatch.setattr("src.retrieval.get_chat_model", unexpected_model_call)

    assert retrieval.generate_query_variants(
        "What is the leave policy?",
        enable_multi_query=False,
    ) == ["What is the leave policy?"]


def test_query_expansion_timeout_does_not_wait_for_background_call(monkeypatch):
    class SlowChain:
        def __or__(self, _parser):
            return self

        def invoke(self, _inputs):
            time.sleep(1)
            return "rewritten query"

    class Prompt:
        def __or__(self, _model):
            return SlowChain()

    monkeypatch.setattr(retrieval, "MULTI_QUERY_PROMPT", Prompt())
    monkeypatch.setattr(retrieval, "get_chat_model", lambda: object())
    monkeypatch.setattr(config, "MULTI_QUERY_TIMEOUT_SECS", 0.01)
    start = time.perf_counter()

    queries = retrieval.generate_query_variants(
        "What is the leave policy?",
        enable_multi_query=True,
    )

    assert queries == ["What is the leave policy?"]
    assert time.perf_counter() - start < 0.5


def test_streaming_failure_falls_back_to_visible_answer(monkeypatch):
    shown = []
    monkeypatch.setattr(
        app.st,
        "write_stream",
        lambda _stream: (_ for _ in ()).throw(RuntimeError("stream unavailable")),
    )
    monkeypatch.setattr(app, "stream_answer", lambda *_args: iter(()))
    monkeypatch.setattr(app, "generate_answer", lambda *_args: "Fallback answer")
    monkeypatch.setattr(app.st, "markdown", shown.append)

    answer = app.generate_streaming_answer("question", "context", object())

    assert answer == "Fallback answer"
    assert shown == ["Fallback answer"]


def test_empty_stream_falls_back_to_visible_answer(monkeypatch):
    shown = []
    monkeypatch.setattr(app.st, "write_stream", lambda _stream: "")
    monkeypatch.setattr(app, "stream_answer", lambda *_args: iter(()))
    monkeypatch.setattr(app, "generate_answer", lambda *_args: "Fallback answer")
    monkeypatch.setattr(app.st, "markdown", shown.append)

    answer = app.generate_streaming_answer("question", "context", object())

    assert answer == "Fallback answer"
    assert shown == ["Fallback answer"]


def test_gemini_model_requests_have_a_timeout_and_no_retries(monkeypatch):
    calls = []

    class FakeChatModel:
        def __init__(self, **kwargs):
            calls.append(kwargs)

        def with_fallbacks(self, _fallbacks):
            return self

    monkeypatch.setattr(
        "langchain_google_genai.ChatGoogleGenerativeAI", FakeChatModel
    )
    monkeypatch.setattr(config, "LLM_PROVIDER", "gemini")
    monkeypatch.setattr(config, "GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(config, "LLM_REQUEST_TIMEOUT_SECS", 20)
    monkeypatch.setattr(config, "check_llm_key", lambda: None)
    llm_client.get_chat_model.cache_clear()

    try:
        llm_client.get_chat_model()
    finally:
        llm_client.get_chat_model.cache_clear()

    assert len(calls) == 2
    assert all(call["request_timeout"] == 20 for call in calls)
    assert all(call["retries"] == 0 for call in calls)


def test_answer_generation_reports_quota_failure(monkeypatch):
    def fail_model():
        raise RuntimeError("provider unavailable: 429 RESOURCE_EXHAUSTED")

    monkeypatch.setattr(rag_pipeline, "get_chat_model", fail_model)

    answer = rag_pipeline.generate_answer("question", "context", None)

    assert "GEMINI API" in answer
    assert "quota is exhausted" in answer
    assert "RESOURCE_EXHAUSTED" not in answer


def test_answer_generation_reports_model_setup_failure(monkeypatch):
    def fail_model():
        raise RuntimeError("provider unavailable")

    monkeypatch.setattr(rag_pipeline, "get_chat_model", fail_model)

    answer = rag_pipeline.generate_answer("question", "context", None)

    assert "AI model request failed" in answer
    assert "provider unavailable" in answer
