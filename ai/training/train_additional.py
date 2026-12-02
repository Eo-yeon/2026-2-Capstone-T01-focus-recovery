"""
추가 데이터(공개 Wikipedia 기반 160세션) 적용 전후 성능 비교와 통합 모델 학습.

데이터:
- 기존: review-001.tar.age (사람 탐색 160세션). 라벨은 train_relabeled.py와 같다
  (점진적 이탈·합리적 우회·명확한 이탈은 페이지 판정 + 세션 흐름 규칙, 유지=NORMAL).
- 추가: .collection/additional-160 (자동 탐색 160세션). 패키지의 후보 라벨은 쓰지 않고,
  기존과 같은 방식으로 Claude가 블라인드 페이지 판정을 한 뒤(.collection/labeling-additional/labels*.json)
  같은 세션 흐름 규칙으로 구간 라벨을 만든다. 추가 데이터의 명확한 이탈 세션은 목표 탐색으로 시작하므로
  시나리오 라벨 대신 모든 세션에 페이지 판정을 적용한다.

특징: 추가 데이터는 체류시간·탭 전환이 미측정(null)이라 행동 특징 2개를 뺀
     의미 특징 5개 + 세션 흐름 9개로 비교한다. 결측값을 0이나 추정값으로 채우지 않는다.

평가 (목표 단위, 기존·추가 목표는 서로 겹치지 않음):
- 기존 Test: 기존 목표 20개 Leave-One-Goal-Out. 추가 데이터는 항상 Train에만 들어간다.
- 추가 Test: 추가 목표 20개 Leave-One-Goal-Out (기존 데이터만 학습한 모델은 추가 데이터 전체로 평가).
- γ는 안쪽 fold(Validation)에서 고르며, 기존 데이터 행의 Validation 점수만 쓴다.

실행 (저장소 루트, focus-ai 환경):
    python ai/training/train_additional.py --review .collection/merge/review-001.tar.age --identity <키>
"""
import argparse
import copy
import json
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

AI_DIR = Path(__file__).resolve().parents[1]
ROOT = AI_DIR.parent
sys.path.insert(0, str(AI_DIR))

from models.classifier import MODEL_TYPES, DriftClassifier  # noqa: E402
from training.experiment_scenario import build_rows, relevance_scores  # noqa: E402
from training.train import (  # noqa: E402
    BEHAVIOR_FEATURE_NAMES, SEMANTIC_FEATURE_NAMES, choose_gamma, compute_metrics, out_of_fold_probs, predict_states,
)
from training.train_binary import FLOW_FEATURE_NAMES  # noqa: E402
from training.train_relabeled import (  # noqa: E402
    PAGE_LABELS, RELABELED, RELABELED_WITH_CLEAR, load_page_labels, relabel, session_window_labels,
)  # noqa: E402
from training.train_scenario import load_review  # noqa: E402

ADDITIONAL_DIR = ROOT / ".collection" / "additional-160" / "raw"
ADDITIONAL_LABEL_DIR = ROOT / ".collection" / "labeling-additional"
N_SEMANTIC = len(SEMANTIC_FEATURE_NAMES)


def load_additional():
    read = lambda name: [json.loads(line) for line in open(ADDITIONAL_DIR / name, encoding="utf-8")]
    visits, windows = {}, {}
    for v in read("page_visits.jsonl"):
        visits.setdefault(v["sessionId"], []).append(v)
    for w in read("windows.jsonl"):
        windows.setdefault(w["sessionId"], []).append(w)
    records = []
    for s in read("sessions.jsonl"):
        records.append({
            "goalId": s["goalId"], "goalText": s["goalText"], "scenarioType": s["scenarioType"],
            "sessionId": s["sessionId"],
            "visits": sorted(visits[s["sessionId"]], key=lambda v: v["sequence"]),
            "windows": sorted(windows[s["sessionId"]], key=lambda w: w["windowIndex"]),
        })
    return records


def additional_labels(records):
    pages = {}
    for path in sorted(ADDITIONAL_LABEL_DIR.glob("labels*.json")):
        for item in json.loads(path.read_text(encoding="utf-8")):
            if item["label"] not in PAGE_LABELS:
                raise SystemExit(f"[Additional] 알 수 없는 페이지 라벨: {item}")
            pages[item["visitId"]] = item["label"]
    missing = [v["visitId"] for r in records for v in r["visits"] if v["visitId"] not in pages]
    if missing:
        raise SystemExit(f"[Additional] 판정이 없는 페이지 {len(missing)}개")
    labels = []
    for r in records:
        labels.extend(session_window_labels([[pages[i] for i in w["visitIds"]] for w in r["windows"]]))
    return labels, pages


def rows_without_behavior(records, rel):
    """build_rows는 행동 특징도 계산하므로, 미측정(null)을 임시 0으로 넘긴 뒤 행동 특징은 결과에서 버린다."""
    patched = copy.deepcopy(records)
    for r in patched:
        for v in r["visits"]:
            v["activeDurationMs"] = v["activeDurationMs"] or 0
            v["tabSwitchCount"] = v["tabSwitchCount"] or 0
            v["searchQuery"] = v.get("searchQuery")
    return build_rows(patched, rel)


def features(rows, behavior):
    return np.array([(r["base"] if behavior else r["base"][:N_SEMANTIC]) + r["flow"] for r in rows], dtype=float)


def fit_predict(X_tr, y_tr, g_tr, val_mask, X_te, model_type):
    """안쪽 Leave-One-Goal-Out으로 γ를 고르고(기존 데이터 행만 채점) 학습·예측한다."""
    inner, _ = out_of_fold_probs(X_tr, y_tr, g_tr, model_type, False, True)
    gamma, _ = choose_gamma(inner[val_mask], y_tr[val_mask])
    clf = DriftClassifier(model_type, threshold_gamma=gamma, use_context=False, use_behavior=True)
    clf.fit(X_tr, y_tr)
    return predict_states(clf.predict_proba(X_te), gamma).astype(str), gamma


def evaluate(X, y, g, is_old, use_new, model_type):
    """기존 Test(기존 목표 LOGO)와 추가 Test 예측."""
    train_pool = is_old | use_new
    old_pred = np.empty(int(is_old.sum()), dtype=object)
    old_idx = np.where(is_old)[0]
    for goal in np.unique(g[is_old]):
        test = g == goal
        tr = train_pool & ~test
        pred, _ = fit_predict(X[tr], y[tr], g[tr], is_old[tr], X[test], model_type)
        old_pred[np.isin(old_idx, np.where(test)[0])] = pred
    new_idx = np.where(~is_old)[0]
    new_pred = np.empty(len(new_idx), dtype=object)
    if use_new.any():
        for goal in np.unique(g[~is_old]):
            test = g == goal
            tr = train_pool & ~test
            pred, _ = fit_predict(X[tr], y[tr], g[tr], is_old[tr], X[test], model_type)
            new_pred[np.isin(new_idx, np.where(test)[0])] = pred
    else:
        new_pred[:], _ = fit_predict(X[is_old], y[is_old], g[is_old], np.ones(int(is_old.sum()), bool), X[~is_old], model_type)
    return (compute_metrics(y[is_old], old_pred.astype(str)), compute_metrics(y[~is_old], new_pred.astype(str)))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--review", type=Path, required=True)
    parser.add_argument("--identity", required=True)
    parser.add_argument("--out-dir", type=Path, default=AI_DIR / "artifacts")
    parser.add_argument("--models", nargs="+", default=list(MODEL_TYPES), choices=MODEL_TYPES)
    parser.add_argument("--clear-drift-scenario-label", action="store_true",
                        help="기존 명확한 이탈 세션을 시나리오 라벨(전 구간 DRIFT)로 둔다")
    args = parser.parse_args()

    manifest, old = load_review(args.review, args.identity)
    new = load_additional()
    rel = relevance_scores(old + new)
    old_rows, new_rows = build_rows(old, rel), rows_without_behavior(new, rel)
    auto, user = load_page_labels()
    scenarios = RELABELED if args.clear_drift_scenario_label else RELABELED_WITH_CLEAR
    old_labels, _ = relabel(old, old_rows, auto, user, accept_auto=True, rule="session", scenarios=scenarios)
    new_labels, pages = additional_labels(new)
    print(f"[Add] 추가 페이지 판정 {dict(Counter(pages.values()))}")
    for name, recs, rows, labels in (("기존", old, old_rows, old_labels), ("추가", new, new_rows, new_labels)):
        by = {}
        for row, label in zip(rows, labels):
            by.setdefault(row["scenario"], Counter())[label] += 1
        print(f"[Add] {name} 세션 {len(recs)} / 구간 {len(rows)} / 라벨 {dict(Counter(labels))}")
        for scenario, c in by.items():
            print(f"[Add]   {scenario:<18} {dict(c)}")

    rows = old_rows + new_rows
    y = np.array(old_labels + new_labels)
    g = np.array([r["goal"] for r in rows])
    is_old = np.array([True] * len(old_rows) + [False] * len(new_rows))
    setups = {
        "기존만 (행동 특징 포함, 현재 모델 구성)": (features(old_rows, True), is_old[is_old], y[is_old], g[is_old], None),
        "기존만 (행동 특징 제외)": (features(rows, False), is_old, y, g, np.zeros(len(y), bool)),
        "기존+추가 (행동 특징 제외)": (features(rows, False), is_old, y, g, ~is_old),
    }
    results = []
    for setup, (X, old_mask, yy, gg, use_new) in setups.items():
        for model_type in args.models:
            if use_new is None:  # 행동 특징이 있는 구성은 기존 데이터에서만 평가 가능
                pred = np.empty(len(yy), dtype=object)
                for goal in np.unique(gg):
                    test = gg == goal
                    pred[test], _ = fit_predict(X[~test], yy[~test], gg[~test], np.ones(int((~test).sum()), bool),
                                                X[test], model_type)
                old_m, new_m = compute_metrics(yy, pred.astype(str)), None
            else:
                old_m, new_m = evaluate(X, yy, gg, old_mask, use_new, model_type)
            results.append({"setup": setup, "model": model_type, "oldTest": old_m, "additionalTest": new_m})
            f1 = lambda m: " ".join(f"{k[0]}={v:.2f}" for k, v in m["f1PerClass"].items())
            print(f"[Add] {setup:<28} {model_type:<20} | 기존 Test Acc={old_m['accuracy']:.3f} F1={old_m['macroF1']:.3f} ({f1(old_m)})"
                  + (f" | 추가 Test Acc={new_m['accuracy']:.3f} F1={new_m['macroF1']:.3f} ({f1(new_m)})" if new_m else ""))

    # 통합 모델: 기존+추가, 행동 특징 제외. 모델 타입은 Validation(기존 행) Macro F1로 고른다.
    X = features(rows, False)
    best, best_f1, best_gamma = None, -1, 0.5
    for model_type in args.models:
        probs, _ = out_of_fold_probs(X, y, g, model_type, False, True)
        gamma, f1v = choose_gamma(probs[is_old], y[is_old])
        print(f"[Add] 통합 Validation {model_type:<20} F1={f1v:.3f} (γ={gamma:.2f})")
        if f1v > best_f1:
            best, best_f1, best_gamma = model_type, f1v, gamma
    final = DriftClassifier(best, threshold_gamma=best_gamma, use_context=False, use_behavior=False)
    final.fit(X, y)
    final.metadata = {
        "trainedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "sources": [args.review.name, "focus-recovery-additional-dataset-160sessions"],
        "sourceDatasetVersion": manifest.get("sourceDatasetVersion"),
        "nSamples": int(len(y)), "nGoals": len(set(g.tolist())), "labelDistribution": dict(Counter(y.tolist())),
        "labelSource": "page labels (Claude, blind) -> session-flow window rule; old GOAL_MAINTENANCE=NORMAL"
                       + (", CLEAR_DRIFT=DRIFT" if args.clear_drift_scenario_label else ", old CLEAR_DRIFT also page-labeled"),
        "featureNames": SEMANTIC_FEATURE_NAMES + FLOW_FEATURE_NAMES, "excludedFeatures": BEHAVIOR_FEATURE_NAMES,
        "windowSize": 3, "groupUnit": "goal", "selectedBy": "validation macroF1 on original-data rows",
        "note": "추가 데이터는 자동 탐색 Wikipedia 기반. 행동 특징 미사용. 추론 시 세션 흐름 특징 필요",
    }
    args.out_dir.mkdir(parents=True, exist_ok=True)
    suffix = "" if args.clear_drift_scenario_label else "_cd"
    model_path = args.out_dir / f"drift_classifier_combined{suffix}.joblib"
    report_path = args.out_dir / f"training_report_combined{suffix}.json"
    final.save(model_path)
    report_path.write_text(json.dumps({"metadata": final.metadata, "selectedModel": best, "gamma": best_gamma,
                                       "comparison": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[Add] 통합 모델: {best} (γ={best_gamma:.2f}) → {model_path}\n[Add] 리포트: {report_path}")


if __name__ == "__main__":
    main()
