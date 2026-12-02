"""
시나리오 라벨 학습 개선 실험 (라벨 조정 / 세션 흐름 특징 / 목표 기준점).

- 관련성 점수는 한 번만 계산해 .collection/relevance_cache.json(visitId -> 점수)에 저장하고 재사용한다.
- 평가는 train.py와 같은 목표 단위 중첩 Leave-One-Goal-Out이다 (안쪽 fold로 γ 선택, 바깥 fold는 Test).
- 라벨 규칙을 바꾸면 Window 정답도 바뀌어 Window 점수끼리는 직접 비교할 수 없다.
  그래서 모든 실험을 같은 기준인 "세션 판정"으로도 비교한다:
  세션 후반부(windowIndex > 전체/2) Window 예측의 다수결(동점이면 더 심한 상태)을 세션 예측으로 보고,
  세션 정답은 시나리오(유지·우회=NORMAL, 점진적 이탈=TRANSITION, 명확한 이탈=DRIFT)로 둔다.

실행 (저장소 루트, focus-ai 환경):
    python ai/training/experiment_scenario.py --review .collection/merge/review-001.tar.age --identity <age 개인키 경로>
"""
import argparse
import json
import sys
from collections import Counter
from pathlib import Path

import numpy as np

AI_DIR = Path(__file__).resolve().parents[1]
ROOT = AI_DIR.parent
sys.path.insert(0, str(AI_DIR))

from models.classifier import LABELS, DriftClassifier  # noqa: E402
from pipeline import FocusRecoveryPipeline, aggregate_behavior  # noqa: E402
from training.train import choose_gamma, compute_metrics, out_of_fold_probs, predict_states  # noqa: E402
from training.train_scenario import SCENARIO_LABEL, load_review  # noqa: E402

CACHE = ROOT / ".collection" / "relevance_cache.json"
SEVERITY = {"NORMAL": 0, "TRANSITION": 1, "DRIFT": 2}
BINARY_LABELS = ["NORMAL", "DRIFT"]


def to_binary(label):
    return "DRIFT" if label in ("TRANSITION", "DRIFT") else "NORMAL"


def binary_metrics(y_true, y_pred):
    """2단계(NORMAL / DRIFT) 평가. compute_metrics는 3클래스 Macro F1이라 TRANSITION 0점이 섞이므로 따로 계산한다."""
    from sklearn.metrics import confusion_matrix, f1_score, precision_score, recall_score
    y_true, y_pred = np.asarray(y_true), np.asarray(y_pred)
    return {
        "n": int(len(y_true)),
        "accuracy": float(np.mean(y_true == y_pred)),
        "macroF1": float(f1_score(y_true, y_pred, labels=BINARY_LABELS, average="macro", zero_division=0)),
        "f1PerClass": dict(zip(BINARY_LABELS, map(float, f1_score(y_true, y_pred, labels=BINARY_LABELS, average=None, zero_division=0)))),
        "driftRecall": float(recall_score(y_true, y_pred, pos_label="DRIFT", zero_division=0)),
        "driftPrecision": float(precision_score(y_true, y_pred, pos_label="DRIFT", zero_division=0)),
        "confusionMatrix": {"labels": BINARY_LABELS, "matrix": confusion_matrix(y_true, y_pred, labels=BINARY_LABELS).tolist()},
    }


def relevance_scores(records):
    cache = json.loads(CACHE.read_text(encoding="utf-8")) if CACHE.is_file() else {}
    missing = [(r, v) for r in records for v in r["visits"] if v["visitId"] not in cache]
    if missing:
        from models.embedding import LocalSemanticEmbeddingModel
        emb = LocalSemanticEmbeddingModel()
        for i, (r, v) in enumerate(missing, 1):
            cache[v["visitId"]] = emb.calculate_relevance(r["goalText"], v["title"], v["content"])
            print(f"\r[Exp] 관련성 계산 {i}/{len(missing)}", end="", flush=True)
        print()
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        CACHE.write_text(json.dumps(cache), encoding="utf-8")
    return cache


def slope(values):
    if len(values) < 2:
        return 0.0
    x = np.arange(len(values), dtype=float)
    return float(np.polyfit(x, np.asarray(values, dtype=float), 1)[0])


def build_rows(records, rel):
    """Window별 기본 특징·흐름 특징·메타 정보를 만든다. 흐름 특징은 세션 시작~현재 Window까지만 쓴다(추론 시 계산 가능)."""
    goal_rel = {}
    for r in records:
        goal_rel.setdefault(r["goalId"], []).extend(rel[v["visitId"]] for v in r["visits"])
    goal_stats = {g: (float(np.mean(v)), float(np.std(v)) or 1.0) for g, v in goal_rel.items()}

    rows = []
    for r in records:
        visits = sorted(r["visits"], key=lambda v: v["sequence"])
        order = {v["visitId"]: i for i, v in enumerate(visits)}
        n_windows = len(r["windows"])
        first = [visits[order[i]] for i in r["windows"][0]["visitIds"]] if r["windows"] else []
        first_mean = float(np.mean([rel[v["visitId"]] for v in first])) if first else 0.0
        first_domains = {v["domain"] for v in first}
        for w in r["windows"]:
            wv = [visits[order[i]] for i in w["visitIds"]]
            rels = [rel[v["visitId"]] for v in wv]
            end = max(order[i] for i in w["visitIds"])
            history = [rel[v["visitId"]] for v in visits[: end + 1]]
            seen = [v["domain"] for v in visits[: end + 1]]
            base = list(FocusRecoveryPipeline._build_semantic_features(rels))
            behavior = aggregate_behavior([v["activeDurationMs"] for v in wv], [v["tabSwitchCount"] for v in wv])
            flow = [
                float(w["windowIndex"]),                                   # 세션 내 위치
                float(np.mean(rels)) - first_mean,                         # 세션 첫 구간 대비 관련성 변화
                float(np.mean(history)),                                   # 지금까지 평균 관련성
                float(np.min(history)),                                    # 지금까지 최저 관련성
                slope(history),                                            # 지금까지 관련성 기울기
                float(np.mean([v["domain"] not in first_domains for v in wv])),  # 첫 구간에 없던 도메인 비율
                float(len({v["domain"] for v in wv})),                     # 구간 내 도메인 수
                float(len(set(seen))),                                     # 지금까지 방문 도메인 수
                float(sum(bool(v["searchQuery"]) for v in wv)),            # 구간 내 검색 횟수
            ]
            mu, sd = goal_stats[r["goalId"]]
            goal_norm = [(base[0] - mu) / sd, (base[1] - mu) / sd, (base[2] - mu) / sd]
            rows.append({
                "base": base + list(behavior), "flow": flow, "goalNorm": goal_norm,
                "goal": r["goalId"], "session": r["sessionId"], "scenario": r["scenarioType"],
                "pos": (w["windowIndex"] - 1) / max(n_windows - 1, 1), "late": w["windowIndex"] > n_windows / 2,
            })
    return rows


def label_of(row, rule):
    s, p = row["scenario"], row["pos"]
    label = SCENARIO_LABEL[s]
    if rule == "session":
        return label
    if s in ("GRADUAL_DRIFT", "CLEAR_DRIFT") and p < 1 / 3:
        return "NORMAL"  # 이탈 시나리오도 목표 탐색으로 시작한다 (project-plan.md 시나리오 정의)
    if rule == "early_normal_gradual_end" and s == "GRADUAL_DRIFT" and p >= 2 / 3:
        return "DRIFT"   # 점진적 이탈의 끝은 다른 주제로 이동을 마친 상태
    return label


def nested_preds(X, y, g, model_type):
    preds = np.empty(len(y), dtype=object)
    for goal in np.unique(g):
        test, train = g == goal, g != goal
        inner, _ = out_of_fold_probs(X[train], y[train], g[train], model_type, False, True)
        gamma, _ = choose_gamma(inner, y[train])
        clf = DriftClassifier(model_type, threshold_gamma=gamma, use_context=False, use_behavior=True)
        clf.fit(X[train], y[train])
        preds[test] = predict_states(clf.predict_proba(X[test]), gamma)
    return preds.astype(str)


def session_eval(rows, preds, binary=False):
    by_session = {}
    for row, pred in zip(rows, preds):
        if row["late"]:
            by_session.setdefault(row["session"], (row["scenario"], []))[1].append(pred)
    y_true, y_pred = [], []
    for scenario, ps in by_session.values():
        counts = Counter(ps)
        top = max(counts.values())
        y_pred.append(max((p for p, c in counts.items() if c == top), key=SEVERITY.get))
        y_true.append(to_binary(SCENARIO_LABEL[scenario]) if binary else SCENARIO_LABEL[scenario])
    y_true, y_pred = np.array(y_true), np.array(y_pred)
    return binary_metrics(y_true, y_pred) if binary else compute_metrics(y_true, y_pred)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--review", type=Path, required=True)
    parser.add_argument("--identity", required=True)
    parser.add_argument("--models", nargs="+", default=["logistic_regression", "xgboost"])
    parser.add_argument("--binary", action="store_true", help="TRANSITION을 DRIFT로 합쳐 2단계(정상/이탈)로 평가")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    args.out = args.out or AI_DIR / "artifacts" / ("experiment_scenario_binary_report.json" if args.binary
                                                   else "experiment_scenario_report.json")

    _, records = load_review(args.review, args.identity)
    rel = relevance_scores(records)
    rows = build_rows(records, rel)
    g = np.array([r["goal"] for r in rows])
    print(f"[Exp] 세션 {len(records)}개 / Window {len(rows)}개 / 목표 {len(set(g))}개")

    feature_sets = {
        "base": lambda r: r["base"],
        "base+flow": lambda r: r["base"] + r["flow"],
        "base+goalNorm": lambda r: r["base"] + r["goalNorm"],
        "base+flow+goalNorm": lambda r: r["base"] + r["flow"] + r["goalNorm"],
    }
    # 2단계에서는 점진적 이탈 끝을 DRIFT로 바꾸는 규칙이 early_normal과 같아지므로 뺀다.
    rules = ["session", "early_normal"] if args.binary else ["session", "early_normal", "early_normal_gradual_end"]
    results = []
    for rule in rules:
        y = np.array([to_binary(label_of(r, rule)) if args.binary else label_of(r, rule) for r in rows])
        for fname, f in feature_sets.items():
            X = np.array([f(r) for r in rows], dtype=float)
            for model_type in args.models:
                preds = nested_preds(X, y, g, model_type)
                window = binary_metrics(y, preds) if args.binary else compute_metrics(y, preds)
                session = session_eval(rows, preds, args.binary)
                results.append({"labelRule": rule, "features": fname, "model": model_type,
                                "labelDistribution": dict(Counter(y.tolist())), "window": window, "session": session})
                print(f"[Exp] {rule:<25} {fname:<20} {model_type:<20} | Window Acc={window['accuracy']:.3f} "
                      f"F1={window['macroF1']:.3f} | Session Acc={session['accuracy']:.3f} F1={session['macroF1']:.3f} DRIFT Recall={session['driftRecall']:.3f}")
    args.out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[Exp] 리포트: {args.out}")


if __name__ == "__main__":
    main()
