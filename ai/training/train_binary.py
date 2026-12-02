"""
AI-003 목표 이탈 분류기 정식 학습 — 2단계(NORMAL / DRIFT).

experiment_scenario.py 실험으로 정한 구성:
- 라벨: 수집 시나리오. 유지·우회 = NORMAL, 점진적·명확한 이탈 = DRIFT.
  이탈 시나리오도 목표 탐색으로 시작하므로(project-plan.md) 세션 앞 1/3 구간은 NORMAL.
- 특징: 기본 7개(관련성 통계 5 + 행동 2) + 세션 흐름 9개(세션 시작~현재 구간까지만 사용).
  목표 기준점 특징은 처음 보는 목표에 만들 수 없어 쓰지 않는다.
- 모델 타입과 γ는 안쪽 fold(Validation)로만 정한다. 바깥 fold(목표 단위 Leave-One-Goal-Out)는 Test 보고용.

실행 (저장소 루트, focus-ai 환경):
    python ai/training/train_binary.py --review .collection/merge/review-001.tar.age --identity <age 개인키 경로>
"""
import argparse
import json
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

AI_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AI_DIR))

from models.classifier import MODEL_TYPES, DriftClassifier  # noqa: E402
from training.experiment_scenario import (  # noqa: E402
    binary_metrics, build_rows, label_of, relevance_scores, session_eval, to_binary,
)
from training.train import BEHAVIOR_FEATURE_NAMES, SEMANTIC_FEATURE_NAMES, choose_gamma, out_of_fold_probs, predict_states  # noqa: E402
from training.train_scenario import load_review  # noqa: E402

LABEL_RULE = "early_normal"
FLOW_FEATURE_NAMES = [
    "windowIndex", "relevanceDeltaFromSessionStart", "relevanceMeanSoFar", "relevanceMinSoFar",
    "relevanceSlopeSoFar", "newDomainRatio", "windowDomainCount", "sessionDomainCountSoFar", "windowSearchCount",
]
FEATURE_NAMES = SEMANTIC_FEATURE_NAMES + BEHAVIOR_FEATURE_NAMES + FLOW_FEATURE_NAMES
NOTE = ("수집 시나리오 기반 2단계(NORMAL/DRIFT) 정식 모델. 사람 정답 라벨링 없음. "
        "이탈 시나리오 세션의 앞 1/3 구간은 NORMAL. 추론 시 세션 흐름 특징(세션 시작부터의 기록)이 필요")


def validation_f1(probs, y, gamma):
    mask = ~np.isnan(probs[:, 0])
    return binary_metrics(y[mask], predict_states(probs[mask], gamma))["macroF1"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--review", type=Path, required=True)
    parser.add_argument("--identity", required=True)
    parser.add_argument("--out-dir", type=Path, default=AI_DIR / "artifacts")
    parser.add_argument("--models", nargs="+", default=list(MODEL_TYPES), choices=MODEL_TYPES)
    args = parser.parse_args()

    manifest, records = load_review(args.review, args.identity)
    rows = build_rows(records, relevance_scores(records))
    X = np.array([r["base"] + r["flow"] for r in rows], dtype=float)
    y = np.array([to_binary(label_of(r, LABEL_RULE)) for r in rows])
    g = np.array([r["goal"] for r in rows])
    print(f"[Train] 세션 {len(records)}개 / Window {len(y)}개 / 목표 {len(set(g))}개 / 라벨 {dict(Counter(y.tolist()))}")

    candidates = {}
    for model_type in args.models:
        val_probs, _ = out_of_fold_probs(X, y, g, model_type, False, True)
        gamma, _ = choose_gamma(val_probs, y)
        val_f1 = validation_f1(val_probs, y, gamma)
        preds = np.empty(len(y), dtype=object)
        folds = []
        for goal in np.unique(g):
            test, train = g == goal, g != goal
            inner, _ = out_of_fold_probs(X[train], y[train], g[train], model_type, False, True)
            fold_gamma, _ = choose_gamma(inner, y[train])
            clf = DriftClassifier(model_type, threshold_gamma=fold_gamma, use_context=False, use_behavior=True)
            clf.fit(X[train], y[train])
            preds[test] = predict_states(clf.predict_proba(X[test]), fold_gamma)
            folds.append({"heldOut": str(goal), "gamma": fold_gamma,
                          "testMacroF1": binary_metrics(y[test], preds[test].astype(str))["macroF1"]})
        preds = preds.astype(str)
        window, session = binary_metrics(y, preds), session_eval(rows, preds, binary=True)
        candidates[model_type] = {"validation": {"gamma": gamma, "macroF1": val_f1},
                                  "test": {"window": window, "session": session, "folds": folds}}
        print(f"[Train] {model_type:<20} Validation F1={val_f1:.3f} (γ={gamma:.2f}) | "
              f"Test 구간 Acc={window['accuracy']:.3f} F1={window['macroF1']:.3f} | "
              f"세션 Acc={session['accuracy']:.3f} 이탈 재현율={session['driftRecall']:.3f}")

    best = max(candidates, key=lambda k: candidates[k]["validation"]["macroF1"])
    gamma = candidates[best]["validation"]["gamma"]
    final = DriftClassifier(best, threshold_gamma=gamma, use_context=False, use_behavior=True)
    final.fit(X, y)
    final.metadata = {
        "trainedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": args.review.name,
        "sourceDatasetVersion": manifest.get("sourceDatasetVersion"),
        "nSessions": len(records), "nSamples": int(len(y)), "nGoals": len(set(g.tolist())),
        "states": ["NORMAL", "DRIFT"],
        "labelDistribution": dict(Counter(y.tolist())),
        "labelSource": "scenarioType; drift scenarios' first third of windows -> NORMAL; TRANSITION merged into DRIFT",
        "featureNames": FEATURE_NAMES,
        "windowSize": 3, "groupUnit": "goal",
        "selectedBy": "validation macroF1 (leave-one-goal-out)",
        "note": NOTE,
    }
    args.out_dir.mkdir(parents=True, exist_ok=True)
    model_path = args.out_dir / "drift_classifier_binary.joblib"
    report_path = args.out_dir / "training_report_binary.json"
    final.save(model_path)
    report_path.write_text(json.dumps({"metadata": final.metadata, "selectedModel": best, "gamma": gamma,
                                       "candidates": candidates}, ensure_ascii=False, indent=2), encoding="utf-8")
    t = candidates[best]["test"]
    print(f"\n[Train] 선택 모델: {best} (γ={gamma:.2f})")
    print(f"[Train] Test 구간 Accuracy={t['window']['accuracy']:.3f} F1={t['window']['macroF1']:.3f} | "
          f"세션 Accuracy={t['session']['accuracy']:.3f} F1={t['session']['macroF1']:.3f}")
    print(f"[Train] 모델: {model_path}\n[Train] 리포트: {report_path}")


if __name__ == "__main__":
    main()
