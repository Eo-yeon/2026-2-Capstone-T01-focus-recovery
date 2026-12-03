import json
import math
import sys
import threading
from collections import OrderedDict
from copy import deepcopy
from types import SimpleNamespace

import pytest

from conftest import FakeContext, FakeEmbedding, analysis_request, signed
from models.embedding import LocalSemanticEmbeddingModel
from v2.contracts import V2Error
from v2.model import PageAnalysisModel, user_prompt
from test_v2_api import ANALYZE, failure


def valid_output(body):
    return json.loads(FakeContext()._generate(user_prompt(body)))


@pytest.mark.parametrize("mutation", ["label", "missing", "duplicate", "position", "visitId", "extra",
    "blank", "long", "email", "quote", "other-page-quote", "null", "not-json", "v1-state", "duplicate-key"])
def test_model_invalid_output_fails_after_one_retry(client, mutation, capsys):
    http, service = client
    body = analysis_request()
    output = valid_output(body)
    page = output["pageResults"][0]
    if mutation == "label": page["label"] = "FOCUSED"
    if mutation == "missing": output["pageResults"].pop()
    if mutation == "duplicate": output["pageResults"][1] = deepcopy(page)
    if mutation == "position": page["position"] = 3
    if mutation == "visitId": page["visitId"] = body["visits"][1]["visitId"]
    if mutation == "extra": page["private-value"] = "SENSITIVE_MODEL_SECRET"
    if mutation == "blank": page["rationale"] = " "
    if mutation == "long": page["rationale"] = "x" * 501
    if mutation == "email": page["rationale"] = "Contact synthetic-person@example.invalid"
    if mutation == "quote": page["rationale"] = body["visits"][0]["content"]
    if mutation == "other-page-quote": page["rationale"] = body["visits"][2]["content"]
    if mutation == "null": page["rationale"] = None
    if mutation == "v1-state": output = {"contextState": "FOCUSED"}
    raw = json.dumps(output)
    if mutation == "not-json": raw = "SENSITIVE_MODEL_SECRET"
    if mutation == "duplicate-key": raw = '{"pageResults":[],"pageResults":[]}'
    service.model.context.outputs = [raw, raw]
    response = http.post(ANALYZE, json=body)
    failure(response, 500, "AI_ANALYSIS_FAILED")
    assert len(service.model.context.calls) == 2
    logs = capsys.readouterr()
    assert "SENSITIVE_MODEL_SECRET" not in logs.out + logs.err + response.text


def test_invalid_then_valid_is_retried(client):
    http, service = client
    service.model.context.outputs = ['{"error":"INSUFFICIENT_EVIDENCE"}']
    assert http.post(ANALYZE, json=analysis_request()).status_code == 200
    assert len(service.model.context.calls) == 2


def test_inference_exception_private_and_not_cached(client, monkeypatch, capsys):
    http, service = client
    service.model.context.outputs = [RuntimeError("PRIVATE_TITLE PRIVATE_BODY PRIVATE_QUERY")]
    body = analysis_request()
    failure(http.post(ANALYZE, json=body), 500, "AI_ANALYSIS_FAILED")
    logs = capsys.readouterr()
    assert "PRIVATE_" not in logs.out + logs.err
    changed = deepcopy(body)
    changed["goalText"] = "Changed synthetic task"
    failure(http.post(ANALYZE, json=signed(changed)), 409, "ANALYSIS_ID_CONFLICT")
    assert http.post(ANALYZE, json=body).status_code == 200


@pytest.mark.parametrize("score", [float("nan"), float("inf"), -float("inf"), -1.0001, 1.0001, True])
def test_invalid_semantic_score(client, monkeypatch, score):
    http, service = client
    monkeypatch.setattr(service.model.embedding, "calculate_v2_relevance", lambda *a, **kw: score)
    failure(http.post(ANALYZE, json=analysis_request()), 500, "AI_ANALYSIS_FAILED")


def test_embedding_exception_no_labels(client, monkeypatch):
    def fail(*args, **kwargs): raise RuntimeError("secret-query")
    http, service = client
    monkeypatch.setattr(service.model.embedding, "calculate_v2_relevance", fail)
    failure(http.post(ANALYZE, json=analysis_request()), 500, "AI_ANALYSIS_FAILED")
    assert service.model.context.calls == []


def test_soft_inference_and_busy_slot(client, monkeypatch):
    import v2.model as module
    http, service = client
    service.inference_lock.acquire()
    try:  # No waiting queue: a busy slot is refused at once and is not recorded as an analysis outcome.
        failure(http.post(ANALYZE, json=analysis_request()), 503, "AI_NOT_READY")
        assert service.model.context.calls == []
    finally:
        service.inference_lock.release()
    assert http.post(ANALYZE, json=analysis_request()).status_code == 200
    service.model.timeout_seconds = 0.01
    clock = iter([0, 0, 1])
    monkeypatch.setattr(module.time, "monotonic", lambda: next(clock))
    with pytest.raises(V2Error, match="AI_ANALYSIS_FAILED"):
        service.model.analyze(analysis_request(), 0)


def test_generation_sends_v2_prompt_budget_and_full_content(client):
    http, service = client
    body = analysis_request()
    for v in body["visits"]: v["content"] = "문" * 4999 + "😀"
    assert http.post(ANALYZE, json=signed(body)).status_code == 200
    prompt, options = service.model.context.calls[0]
    assert json.loads(prompt)["visits"][0]["content"] == body["visits"][0]["content"]
    assert "JUSTIFIED_DETOUR" in options["system_prompt"]
    assert options["max_new_tokens"] == 1024
    assert 0 < options["max_time"] <= service.model.timeout_seconds


def embedding_without_weights(monkeypatch):
    model = LocalSemanticEmbeddingModel.__new__(LocalSemanticEmbeddingModel)
    model.model_name, model.device = "Qwen/Qwen3-Embedding-0.6B", "cpu"
    model._cache, model._cache_lock, model._cache_generation = OrderedDict(), threading.Lock(), 0
    calls = []
    def encode(texts, **kwargs):
        calls.extend(texts)
        return [[float(len(t)), float(sum(map(ord, t)) % 31 + 1)] for t in texts]
    model.model = SimpleNamespace(encode=encode)
    def cosine(a, b):
        score = sum(x*y for x, y in zip(a, b)) / (math.hypot(*a) * math.hypot(*b))
        return SimpleNamespace(item=lambda: score)
    monkeypatch.setitem(sys.modules, "sentence_transformers", SimpleNamespace(util=SimpleNamespace(cos_sim=cosine)))
    return model, calls


def test_actual_embedding_cache_input_binding_goal_model_and_invalidation(monkeypatch):
    model, calls = embedding_without_weights(monkeypatch)
    def score(goal="goal-A", query="query-A", namespace="session-A", generation=0):
        return model.calculate_v2_relevance(goal, "title-A", "body-A", query,
                                           namespace=namespace, cache_generation=generation)
    first = score()
    assert -1 <= first <= 1
    assert score() == first and len(calls) == 2
    assert json.loads(calls[1]) == {"searchQuery": "query-A", "title": "title-A", "content": "body-A"}
    score(goal="goal-B")
    assert len(calls) == 3  # Goal re-embedded; no visitId-only score cache.
    score(query="query-B")
    assert len(calls) == 4
    score(namespace="session-B")
    assert len(calls) == 6
    model.model_name = "synthetic-changed-version"
    score()
    assert len(calls) == 8
    model.invalidate_cache()
    assert not model._cache
    score(generation=0)  # Late old inference after quarantine: no cache reads/writes.
    assert not model._cache
    score(generation=1)
    assert len(model._cache) == 2


def test_late_encoder_cannot_repopulate_cache(monkeypatch):
    model, _ = embedding_without_weights(monkeypatch)
    original = model.model.encode
    def encode(*a, **kw):
        result = original(*a, **kw)
        model.invalidate_cache()
        return result
    model.model.encode = encode
    model._embed("synthetic private input")
    assert not model._cache


def test_v1_embedding_text_and_cache_unchanged(monkeypatch):
    model, calls = embedding_without_weights(monkeypatch)
    model.calculate_relevance("goal", "title", "body")
    model.calculate_relevance("goal", "title", "body")
    assert calls == ["goal", "Title: title\nContent: body"]


def test_load_failure_keeps_composition_available(client, monkeypatch, capsys):
    from models.context import LocalContextModel
    from models.embedding import LocalSemanticEmbeddingModel
    from v2.service import V2Service
    def fail(*a, **kw): raise RuntimeError("PRIVATE_MODEL_ERROR")
    monkeypatch.setattr(LocalSemanticEmbeddingModel, "__init__", fail)
    service = V2Service()
    service.load(SimpleNamespace(pipeline=None))
    assert service.model is None
    assert capsys.readouterr().out.strip() == "[API v2] AI_NOT_READY"
    assert service.execute("compose", __import__("conftest").composition_request())["windows"]


def test_existing_context_settings_and_v1_validation_unchanged():
    from models.context import ContextModelConfig, LocalContextModel, PageVisit, SYSTEM_PROMPT
    assert ContextModelConfig.resolve().model_name == "Qwen/Qwen3-4B"
    assert ContextModelConfig.resolve().max_new_tokens == 128
    assert '"FOCUSED"' in SYSTEM_PROMPT
    result = LocalContextModel._parse_and_validate(
        '{"goalRelevance":0.7,"detourJustification":0.2,"driftDegree":0.1,"contextState":"FOCUSED"}')
    assert result.context_state == "FOCUSED"
    LocalContextModel.validate_input("legacy goal", [PageVisit("title", "content")] * 5)
    with pytest.raises(ValueError):
        LocalContextModel.validate_input("legacy goal", [PageVisit("title", "content")] * 3)


def test_actual_transformer_generation_adapter_preserves_v1_and_accepts_v2(monkeypatch):
    from contextlib import nullcontext
    from models.context import LocalContextModel, SYSTEM_PROMPT as V1_PROMPT
    from v2.model import SYSTEM_PROMPT as V2_PROMPT
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(no_grad=nullcontext))
    messages, generations, texts = [], [], []
    class Batch(dict):
        def to(self, device): return self
    class Tokenizer:
        def apply_chat_template(self, value, **options):
            messages.append(value)
            assert options["enable_thinking"] is False
            return "synthetic tokenized prompt"
        def __call__(self, text, **options):
            texts.append(text[0])
            return Batch(input_ids=SimpleNamespace(shape=(1, 4)))
        def decode(self, tokens, **options):
            assert tokens == [10, 11]
            return '{"synthetic":"model output"}'
    def generate(**options):
        generations.append(options)
        return [[0, 1, 2, 3, 10, 11]]
    context = LocalContextModel.__new__(LocalContextModel)
    context.tokenizer = Tokenizer()
    context.max_new_tokens = 128
    context.model = SimpleNamespace(device="cpu", config=SimpleNamespace(max_position_embeddings=2048), generate=generate)
    context._generate("v1")
    assert messages[-1][0]["content"] == V1_PROMPT
    assert generations[-1]["max_new_tokens"] == 128 and "max_time" not in generations[-1]
    context._generate("v2", max_new_tokens=1024, system_prompt=V2_PROMPT, max_time=1)
    assert messages[-1][0]["content"] == V2_PROMPT
    assert generations[-1]["max_new_tokens"] == 1024 and generations[-1]["max_time"] == 1
    assert context._generate("v2", system_prompt=V2_PROMPT, max_time=1,
                             assistant_prefix='{"pre":') == '{"pre":{"synthetic":"model output"}'
    assert texts[-1] == 'synthetic tokenized prompt{"pre":'  # pre-fill continues the assistant turn
    assert context._generate("v1") == '{"synthetic":"model output"}' and texts[-1] == "synthetic tokenized prompt"
    context.model.config.max_position_embeddings = 100
    with pytest.raises(ValueError, match="context capacity"):
        context._generate("too long", max_new_tokens=1024, system_prompt=V2_PROMPT, max_time=1)


def test_user_prompt_truncates_long_content(monkeypatch):
    body = analysis_request()
    body["visits"][0]["content"] = "a" * 5000
    monkeypatch.setenv("AI_V2_MAX_CONTENT_CHARS", "200")
    sent = json.loads(user_prompt(body))
    assert len(sent["visits"][0]["content"]) == 200
    assert sent["visits"][1]["content"] == body["visits"][1]["content"]
    assert body["visits"][0]["content"] == "a" * 5000  # request body itself is not mutated
    monkeypatch.delenv("AI_V2_MAX_CONTENT_CHARS")
    assert len(json.loads(user_prompt(body))["visits"][0]["content"]) == 5000  # default: full content


@pytest.mark.parametrize("value", ["0", "99", "20001", "x"])
def test_invalid_content_limit_fails_at_startup(monkeypatch, value):
    monkeypatch.setenv("AI_V2_MAX_CONTENT_CHARS", value)
    with pytest.raises(ValueError):
        PageAnalysisModel(FakeEmbedding(), FakeContext())


def test_malformed_reply_is_regenerated_page_by_page_with_code_written_skeleton(client):
    from v2.model import RETRY_NOTE
    http, service = client
    body = analysis_request()
    merged = '{"pageResults":[{"position":1,"position":2}]}'
    service.model.context.outputs = [merged]
    response = http.post(ANALYZE, json=body)
    assert response.status_code == 200
    calls = service.model.context.calls
    assert len(calls) == 4 and "assistant_prefix" not in calls[0][1]
    ids = [v["visitId"] for v in body["visits"]]
    for k, (_, options) in enumerate(calls[1:], 1):
        assert options["system_prompt"].endswith(RETRY_NOTE) and merged not in options["system_prompt"]
        assert options["assistant_prefix"].endswith('{"position":%d,"visitId":"%s","label":"' % (k, ids[k - 1]))
        assert options["stop_strings"]
    assert [p["label"] for p in response.json()["pageResults"]] == ["DIRECT", "JUSTIFIED_DETOUR", "UNRELATED"]


@pytest.mark.parametrize("continuation", ['FOCUSED","rationale":"x"}', 'DIRECT"}', 'DIRECT","rationale":"unterminated'])
def test_guided_page_with_invalid_continuation_fails_without_repair(client, continuation):
    http, service = client
    body = analysis_request()
    prefix = '{"pageResults":[{"position":1,"visitId":"%s","label":"' % body["visits"][0]["visitId"]
    service.model.context.outputs = ["not-json", prefix + continuation]
    failure(http.post(ANALYZE, json=body), 500, "AI_ANALYSIS_FAILED")
    assert len(service.model.context.calls) == 2  # stops at the first bad page


def test_insufficient_evidence_retry_keeps_refusal_possible(client):
    http, service = client
    service.model.context.outputs = ['{"error":"INSUFFICIENT_EVIDENCE"}']
    assert http.post(ANALYZE, json=analysis_request()).status_code == 200
    (_, first), (_, second) = service.model.context.calls
    assert "assistant_prefix" not in second and second["system_prompt"] == first["system_prompt"]


def test_gpu_cache_released_after_every_generation(client, monkeypatch):
    import v2.model as v2_model
    http, service = client
    released = []
    monkeypatch.setattr(v2_model, "release_gpu_memory", lambda: released.append(1))
    service.model.context.outputs = ["not-json", RuntimeError("synthetic failure")]
    failure(http.post(ANALYZE, json=analysis_request()), 500, "AI_ANALYSIS_FAILED")
    assert len(released) == 2  # also after a generation that raised


def other_analysis(n):
    body = analysis_request()
    body["analysisId"] = f"00000000-0000-4000-8000-{n:012d}"
    return signed(body)


def test_slow_inference_keeps_slot_after_client_gives_up(client):
    """Slow fake model: the HTTP caller abandons request A (as BE does at its timeout), but A's inference keeps
    the single slot until it really ends. Same id -> IN_PROGRESS, other ids -> immediate 503, never a queue."""
    import time
    from concurrent.futures import ThreadPoolExecutor
    http, service = client
    context = service.model.context
    started, release = threading.Event(), threading.Event()
    fast, inferences = context._generate, []
    def slow(prompt, **kwargs):
        inferences.append(prompt)
        started.set()
        assert release.wait(10)
        return fast(prompt, **kwargs)
    context._generate = slow
    first, other = analysis_request(), other_analysis(2)
    with ThreadPoolExecutor() as pool:
        abandoned = pool.submit(http.post, ANALYZE, json=first)
        try:
            assert started.wait(5)
            failure(http.post(ANALYZE, json=first), 409, "ANALYSIS_IN_PROGRESS")
            for _ in range(3):  # consecutive different requests are refused without waiting for the slot
                begun = time.monotonic()
                failure(http.post(ANALYZE, json=other), 503, "AI_NOT_READY")
                assert time.monotonic() - begun < 2
            assert len(inferences) == 1
            assert service.inference_lock.locked()
        finally:
            release.set()
        assert abandoned.result(timeout=10).status_code == 200
    context._generate = fast
    replay = http.post(ANALYZE, json=first)  # BE's retry of the same id gets the stored result
    assert replay.status_code == 200 and replay.json() == abandoned.result().json()
    assert len(context.calls) == 1
    assert http.post(ANALYZE, json=other).status_code == 200
    assert len(context.calls) == 2 and not service.inference_lock.locked()


def test_failed_inference_releases_slot_for_next_analysis(client):
    http, service = client
    service.model.context.outputs = [RuntimeError("synthetic failure")]
    failure(http.post(ANALYZE, json=other_analysis(3)), 500, "AI_ANALYSIS_FAILED")
    assert not service.inference_lock.locked()
    assert http.post(ANALYZE, json=other_analysis(4)).status_code == 200
