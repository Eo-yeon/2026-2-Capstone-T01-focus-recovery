"""
AI-003 목표 이탈 분류기 정식 학습 (수집 시나리오 라벨).

팀 결정으로 사람 정답 라벨링을 하지 않고, 각 세션의 수집 목표 시나리오(scenarioType)를
그 세션의 모든 3방문 Window 라벨로 쓴다.

    GOAL_MAINTENANCE, JUSTIFIED_DETOUR -> NORMAL
    GRADUAL_DRIFT                      -> TRANSITION
    CLEAR_DRIFT                        -> DRIFT

검수 산출물(review-*.tar.age)은 메모리에서만 복호화한다.
평가는 train.py와 같다: 목표 단위 Leave-One-Group-Out, 안쪽 fold로 γ·모델 선택, 바깥 fold는 Test 보고용.
라벨은 세션 단위 시나리오이므로, 수치는 "수집 시나리오를 얼마나 맞히는가"를 뜻한다.

--use-context를 주면 v2 서비스와 같은 페이지 판정(Qwen3-4B, ai/v2/model.py 프롬프트)을 특징에 추가한다.
3페이지 각각의 DIRECT / JUSTIFIED_DETOUR / UNRELATED 판정을 비율 3개 + 마지막 페이지 UNRELATED 여부로 쓴다.
(v1 Context Model은 5페이지 입력 전용이라 3페이지 Window에 쓸 수 없다.)
같은 Window 집합에서 Context 없는 구성도 함께 평가해 A/B를 비교한다.
판정 라벨만 캐시(.collection/context_cache_scenario.jsonl)에 남기고 원문·rationale은 저장하지 않는다.

실행 (저장소 루트, focus-ai 환경):
    python ai/training/train_scenario.py --review .collection/merge/review-001.tar.age --identity <age 개인키 경로>
    python ai/training/train_scenario.py ... --use-context            # Embedding + Context
    python ai/training/train_scenario.py ... --use-context --limit 20 # 소요 시간 측정용 (학습 안 함)
"""
import argparse
import importlib.util
import json
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

AI_DIR = Path(__file__).resolve().parents[1]
ROOT = AI_DIR.parent
sys.path.insert(0, str(AI_DIR))

from models.classifier import MODEL_TYPES, DriftClassifier  # noqa: E402
from models.context import ContextModelConfig, LocalContextModel  # noqa: E402
from pipeline import FocusRecoveryPipeline, aggregate_behavior  # noqa: E402
from training.train import (  # noqa: E402
    BEHAVIOR_FEATURE_NAMES, SEMANTIC_FEATURE_NAMES, choose_gamma, nested_evaluate, out_of_fold_probs,
)
from v2.contracts import strict_json  # noqa: E402
from v2.model import PROMPT_VERSION, SYSTEM_PROMPT as V2_SYSTEM_PROMPT, user_prompt as v2_user_prompt  # noqa: E402

SCENARIO_LABEL = {
    "GOAL_MAINTENANCE": "NORMAL",
    "JUSTIFIED_DETOUR": "NORMAL",
    "GRADUAL_DRIFT": "TRANSITION",
    "CLEAR_DRIFT": "DRIFT",
}
NOTE = "수집 목표 시나리오(세션 단위)를 라벨로 사용한 정식 학습 모델. 사람 정답 라벨링 없음"
DEFAULT_CONTEXT_CACHE = ROOT / ".collection" / "context_cache_scenario.jsonl"
PAGE_LABELS = ("DIRECT", "JUSTIFIED_DETOUR", "UNRELATED")
CONTEXT_FEATURE_NAMES = ["directRatio", "detourRatio", "unrelatedRatio", "lastPageUnrelated"]
N_SEM = len(SEMANTIC_FEATURE_NAMES)
N_CTX = len(CONTEXT_FEATURE_NAMES)


class PageLabelError(Exception):
    pass


class CachedPageLabeler:
    """v2 페이지 판정을 Window 단위로 실행하고 판정 라벨만 파일에 캐시한다."""

    def __init__(self, cache_path: Path, max_chars=1000, max_new_tokens=1024, max_time=120.0):
        self.cache_path, self.max_new_tokens, self.max_time = cache_path, max_new_tokens, max_time
        self.max_chars = max_chars  # 실제 본문은 최대 5000자라 그대로 넣으면 16GB GPU에서 Window당 10분 이상 걸린다
        self.config = ContextModelConfig.resolve()
        self._model = None
        self._cache = {}
        if cache_path.is_file():
            for line in cache_path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    e = json.loads(line)
                    self._cache[e["key"]] = e["labels"]
        self.hits = self.misses = 0

    def labels(self, goal_text, visits):
        import hashlib
        body = {"goalText": goal_text, "visits": [
            {"position": i, "visitId": v["visitId"], "sequence": v["sequence"], "title": v["title"],
             "content": v["content"][:self.max_chars], "searchQuery": v["searchQuery"], "isSearchResultPage": v["isSearchResultPage"]}
            for i, v in enumerate(visits, start=1)]}
        prompt = v2_user_prompt(body)
        key = hashlib.sha256(json.dumps([self.config.version, PROMPT_VERSION, prompt], ensure_ascii=False)
                             .encode("utf-8")).hexdigest()
        if key in self._cache:
            self.hits += 1
            return self._cache[key]
        if self._model is None:
            self._model = LocalContextModel(self.config.model_name, use_4bit=self.config.use_4bit)
        for _ in range(2):  # 서비스와 같이 구조화 출력 실패 시 1회 재생성
            raw = self._model._generate(prompt, max_new_tokens=self.max_new_tokens,
                                        system_prompt=V2_SYSTEM_PROMPT, max_time=self.max_time)
            try:
                data = strict_json(raw)
                pages = data["pageResults"]
                if len(pages) != 3:
                    raise ValueError("count")
                labels = []
                for page, item in zip(pages, body["visits"]):
                    if page["position"] != item["position"] or page["visitId"] != item["visitId"]:
                        raise ValueError("pairing")
                    if page["label"] not in PAGE_LABELS:
                        raise ValueError("label")
                    labels.append(page["label"])
            except (ValueError, KeyError, TypeError):
                continue
            self.misses += 1
            self._cache[key] = labels
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.cache_path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"key": key, "labels": labels}) + "\n")
            return labels
        raise PageLabelError("구조화 출력 검증 실패")


def page_label_features(labels):
    return [labels.count(l) / 3 for l in PAGE_LABELS] + [1.0 if labels[-1] == "UNRELATED" else 0.0]


def load_review(path: Path, identity: str):
    spec = importlib.util.spec_from_file_location("dataset_tool", ROOT / "tools" / "individual-local" / "dataset.py")
    ds = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ds)
    manifest, result = ds.verify_artifact(path, identity)
    if result.get("result") != "PASS":
        raise SystemExit(f"[Train] 검수 산출물 검증 실패: {result}")
    payloads = ds.read_payloads(path, identity)
    records = [json.loads(line) for line in payloads["review.jsonl"].splitlines() if line.strip()]
    return manifest, records


def build_windows(records, context_model, limit=None, stride=1):
    """
    Window별 특징 행을 만든다. 순서는 추론과 같다: semantic(5) [+ context(3)] + behavior(2).
    Context 분석에 실패한 Window는 임의 값으로 채우지 않고 제외해 실패 목록에 남긴다.
    """
    from models.embedding import LocalSemanticEmbeddingModel
    embedding = LocalSemanticEmbeddingModel()

    rows, labels, groups, scenarios, failures = [], [], [], [], []
    relevance = {}
    started = time.time()
    total = sum(1 for r in records for w in r["windows"] if (w["windowIndex"] - 1) % stride == 0)
    total = total if limit is None else min(limit, total)
    done = 0
    for r in records:
        label = SCENARIO_LABEL[r["scenarioType"]]
        visits = {v["visitId"]: v for v in r["visits"]}
        for w in r["windows"]:
            if (w["windowIndex"] - 1) % stride:  # stride=3이면 페이지가 겹치지 않는 구간만
                continue
            if limit is not None and done >= limit:
                break
            done += 1
            wv = [visits[i] for i in w["visitIds"]]
            for v in wv:
                if v["visitId"] not in relevance:
                    relevance[v["visitId"]] = embedding.calculate_relevance(r["goalText"], v["title"], v["content"])
            rels = [relevance[v["visitId"]] for v in wv]
            semantic = FocusRecoveryPipeline._build_semantic_features(rels)
            behavior = aggregate_behavior([v["activeDurationMs"] for v in wv], [v["tabSwitchCount"] for v in wv])
            if behavior is None:
                raise SystemExit("[Train] 행동 측정값이 없는 Window가 있습니다.")
            context = []
            if context_model is not None:
                try:
                    context = page_label_features(context_model.labels(r["goalText"], wv))
                except PageLabelError as e:
                    failures.append({"sessionId": r["sessionId"], "windowIndex": w["windowIndex"], "error": str(e)})
                    continue
            rows.append(list(semantic) + context + list(behavior))
            labels.append(label)
            groups.append(r["goalId"])
            scenarios.append(r["scenarioType"])
            elapsed = time.time() - started
            eta = elapsed / done * (total - done)
            print(f"\r[Train] 특징 추출 {done}/{total} ({elapsed:.0f}s, 남은 시간 약 {eta / 60:.0f}분)", end="", flush=True)
    print()
    return np.array(rows, dtype=float), np.array(labels), np.array(groups), scenarios, embedding.model_name, failures


def evaluate(X, y, g, models, use_context, tag):
    candidates = {}
    for model_type in models:
        val_probs, skipped = out_of_fold_probs(X, y, g, model_type, use_context, True)
        gamma, val_f1 = choose_gamma(val_probs, y)
        nested = nested_evaluate(X, y, g, model_type, use_context, True)
        candidates[model_type] = {"validation": {"gamma": gamma, "macroF1": val_f1, "skippedGroups": skipped},
                                  "nested": nested}
        t = nested.get("test", {})
        print(f"[Train][{tag}] {model_type:<20} Validation MacroF1={val_f1:.3f} (γ={gamma:.2f}) | Test "
              f"Accuracy={t.get('accuracy', float('nan')):.3f} MacroF1={t.get('macroF1', float('nan')):.3f} "
              f"DRIFT Recall={t.get('driftRecall', float('nan')):.3f}")
    best = max(candidates, key=lambda k: candidates[k]["validation"]["macroF1"] or -1)
    return best, candidates


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--review", type=Path, required=True)
    parser.add_argument("--identity", required=True)
    parser.add_argument("--out-dir", type=Path, default=AI_DIR / "artifacts")
    parser.add_argument("--models", nargs="+", default=list(MODEL_TYPES), choices=MODEL_TYPES)
    parser.add_argument("--use-context", action="store_true")
    parser.add_argument("--context-cache", type=Path, default=DEFAULT_CONTEXT_CACHE)
    parser.add_argument("--context-max-chars", type=int, default=1000, help="페이지 판정 프롬프트에 넣을 본문 최대 길이")
    parser.add_argument("--window-stride", type=int, default=1, help="N개 구간마다 1개만 사용 (3이면 페이지가 겹치지 않음)")
    parser.add_argument("--limit", type=int, help="앞에서부터 N개 Window만 특징 추출 (소요 시간 측정용, 학습 안 함)")
    args = parser.parse_args()

    manifest, records = load_review(args.review, args.identity)
    print(f"[Train] 세션 {len(records)}개 로드 (datasetVersion={manifest.get('sourceDatasetVersion')})")
    context_model = CachedPageLabeler(args.context_cache, args.context_max_chars) if args.use_context else None
    X, y, g, scenarios, embedding_name, failures = build_windows(records, context_model, args.limit, args.window_stride)
    if context_model is not None:
        print(f"[Train] Context 캐시: 재사용 {context_model.hits}개 / 새로 분석 {context_model.misses}개 / 실패 {len(failures)}개")
    if args.limit is not None:
        print("[Train] --limit 측정 모드: 학습하지 않고 종료합니다.")
        return
    print(f"[Train] Window {len(y)}개 / 목표 {len(set(g))}개 / 라벨 분포 {dict(Counter(y.tolist()))}")

    comparison = None
    if args.use_context:
        base_cols = list(range(N_SEM)) + list(range(N_SEM + N_CTX, X.shape[1]))
        base_best, base_candidates = evaluate(X[:, base_cols], y, g, args.models, False, "Embedding")
        comparison = {"embeddingOnly": {"selectedModel": base_best, "candidates": base_candidates}}
    # 페이지 판정 특징은 v1 Context 특징(3개)과 다르므로 DriftClassifier에는 일반 특징 열로 넘긴다.
    best, candidates = evaluate(X, y, g, args.models, False, "Context" if args.use_context else "Embedding")

    gamma = candidates[best]["validation"]["gamma"]
    final = DriftClassifier(best, threshold_gamma=gamma, use_context=False, use_behavior=True)
    final.fit(X, y)
    final.metadata = {
        "trainedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": args.review.name,
        "sourceDatasetVersion": manifest.get("sourceDatasetVersion"),
        "nSessions": len(records),
        "nSamples": int(len(y)),
        "nGoals": len(set(g.tolist())),
        "labelDistribution": dict(Counter(y.tolist())),
        "labelSource": "scenarioType (session-level)",
        "scenarioLabelMap": SCENARIO_LABEL,
        "featureNames": SEMANTIC_FEATURE_NAMES + (CONTEXT_FEATURE_NAMES if args.use_context else []) + BEHAVIOR_FEATURE_NAMES,
        "windowSize": 3,
        "windowStride": args.window_stride,
        "groupUnit": "goal",
        "embeddingModel": embedding_name,
        "contextModel": (ContextModelConfig.resolve().version + " / " + PROMPT_VERSION) if args.use_context else None,
        "excludedWindows": failures,
        "selectedBy": "validation macroF1 (leave-one-goal-out)",
        "note": NOTE,
    }
    suffix = "scenario_context" if args.use_context else "scenario"
    args.out_dir.mkdir(parents=True, exist_ok=True)
    model_path = args.out_dir / f"drift_classifier_{suffix}.joblib"
    report_path = args.out_dir / f"training_report_{suffix}.json"
    final.save(model_path)
    report = {
        "metadata": final.metadata, "selectedModel": best, "gamma": gamma, "candidates": candidates,
        "comparison": comparison,
        "relevanceByScenario": {s: {"mean": float(np.mean([X[i, 1] for i in range(len(y)) if scenarios[i] == s])),
                                    "windows": scenarios.count(s)} for s in SCENARIO_LABEL},
    }
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    t = candidates[best]["nested"]["test"]
    print(f"\n[Train] 선택 모델: {best} (γ={gamma:.2f})")
    print(f"[Train] Test Accuracy={t['accuracy']:.3f} MacroF1={t['macroF1']:.3f} DRIFT Recall={t['driftRecall']:.3f}")
    print(f"[Train] 모델: {model_path}\n[Train] 리포트: {report_path}")


if __name__ == "__main__":
    main()
