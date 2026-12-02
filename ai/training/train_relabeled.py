"""
AI-003 목표 이탈 분류기 정식 학습 — 3단계(NORMAL / TRANSITION / DRIFT), 재라벨링 데이터.

라벨:
- GRADUAL_DRIFT, JUSTIFIED_DETOUR 세션: 페이지 판정(DIRECT / JUSTIFIED_DETOUR / UNRELATED)으로 구간 라벨을 만든다.
    UNRELATED 없음                                  -> NORMAL
    UNRELATED 2개 이상이고 마지막 페이지도 UNRELATED  -> DRIFT  (최근 흐름이 지속적으로 목표와 멀어짐)
    그 외 (UNRELATED 1개, 또는 2개지만 마지막은 복귀)  -> TRANSITION
  (project-plan.md의 NORMAL/TRANSITION/DRIFT 정의를 3페이지 구간에 옮긴 규칙)
  기본(--transition-rule session)은 세션 흐름 규칙(session_window_labels)을 쓴다.
- CLEAR_DRIFT 세션도 목표 탐색으로 시작하므로 기본으로 페이지 판정을 적용한다 (labels_cd*.json).
  --clear-drift-scenario-label을 주면 이전처럼 전 구간 DRIFT.
- GOAL_MAINTENANCE -> NORMAL (시나리오 라벨 유지)

페이지 판정 파일 (git 제외 폴더):
- .collection/labeling/labels*.json : 자동 판정 (confidence low이면 애매)
- .collection/labeling/ambiguous_pages.csv : 애매한 페이지 목록. user_label 칸을 채우면 그 값이 우선한다.
애매한 페이지의 판정에 따라 구간 라벨이 달라지는 구간은, 사람이 정하기 전까지 학습에서 제외한다.

특징: 기본 7개 + 세션 흐름 9개 (experiment_scenario.py). 평가는 목표 단위 중첩 Leave-One-Goal-Out.

실행 (저장소 루트, focus-ai 환경):
    python ai/training/train_relabeled.py --review <review.tar.age> --identity <키> --dry-run   # 라벨 통계·애매 목록만
    python ai/training/train_relabeled.py --review <review.tar.age> --identity <키>             # 학습
"""
import argparse
import csv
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
from training.experiment_scenario import build_rows, relevance_scores, session_eval  # noqa: E402
from training.train import (  # noqa: E402
    BEHAVIOR_FEATURE_NAMES, SEMANTIC_FEATURE_NAMES, choose_gamma, compute_metrics, out_of_fold_probs, predict_states,
)
from training.train_binary import FLOW_FEATURE_NAMES  # noqa: E402
from training.train_scenario import SCENARIO_LABEL, load_review  # noqa: E402

LABEL_DIR = ROOT / ".collection" / "labeling"
AMBIGUOUS_CSV = LABEL_DIR / "ambiguous_pages.csv"
RELABELED = ("GRADUAL_DRIFT", "JUSTIFIED_DETOUR")
# 명확한 이탈 세션도 목표 탐색으로 시작하므로 페이지 판정을 적용한다 (labels_cd*.json).
RELABELED_WITH_CLEAR = RELABELED + ("CLEAR_DRIFT",)
PAGE_LABELS = ("DIRECT", "JUSTIFIED_DETOUR", "UNRELATED")
FEATURE_NAMES = SEMANTIC_FEATURE_NAMES + BEHAVIOR_FEATURE_NAMES + FLOW_FEATURE_NAMES


def window_label(page_labels):
    """구간 규칙 (구간만 보고 판정)."""
    unrelated = [p == "UNRELATED" for p in page_labels]
    if not any(unrelated):
        return "NORMAL"
    if sum(unrelated) >= 2 and unrelated[-1]:
        return "DRIFT"
    return "TRANSITION"


def session_window_labels(windows_pages):
    """세션 흐름 규칙: TRANSITION을 '목표에서 다른 주제로 넘어가는 중'인 구간으로 본다.
        무관 페이지 없음                                   -> NORMAL
        3페이지 모두 무관                                  -> DRIFT (이탈 도달)
        목표·무관이 섞인 구간
          - 이미 이탈에 도달한 뒤이고 마지막 페이지가 무관  -> DRIFT (이탈 유지)
          - 그 외 (이탈 도달 전, 또는 목표로 복귀 중)       -> TRANSITION
    """
    labels, drifted = [], False
    for pages in windows_pages:
        unrelated = [p == "UNRELATED" for p in pages]
        if not any(unrelated):
            label, drifted = "NORMAL", False
        elif all(unrelated):
            label, drifted = "DRIFT", True
        elif drifted and unrelated[-1]:
            label = "DRIFT"
        else:
            label = "TRANSITION"
        labels.append(label)
    return labels


def load_page_labels():
    auto = {}
    for path in sorted(LABEL_DIR.glob("labels*.json")):
        for item in json.loads(path.read_text(encoding="utf-8")):
            if item["label"] not in PAGE_LABELS:
                raise SystemExit(f"[Relabel] 알 수 없는 페이지 라벨: {item}")
            auto[item["visitId"]] = item
    user = {}
    if AMBIGUOUS_CSV.is_file():
        with open(AMBIGUOUS_CSV, encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                value = (row.get("user_label") or "").strip().upper()
                if value:
                    if value not in PAGE_LABELS:
                        raise SystemExit(f"[Relabel] user_label은 {PAGE_LABELS} 중 하나여야 합니다: {row['visitId']}={value}")
                    user[row["visitId"]] = value
    return auto, user


def page_options(visit_id, auto, user, accept_auto=False):
    """페이지가 가질 수 있는 판정 목록. 사람이 정했거나 확신이 높으면 1개, 애매하면 [판정, 대안]."""
    if visit_id in user:
        return [user[visit_id]]
    item = auto[visit_id]
    if not accept_auto and item["confidence"] == "low" and item.get("alt") in PAGE_LABELS and item["alt"] != item["label"]:
        return [item["label"], item["alt"]]
    return [item["label"]]


def relabel(records, rows, auto, user, accept_auto=False, rule="window", scenarios=RELABELED):
    """rows 순서(세션·구간 순)와 같은 순서로 (라벨 또는 None=애매) 목록과 애매한 페이지 집합을 돌려준다."""
    missing = [v["visitId"] for r in records if r["scenarioType"] in scenarios for v in r["visits"] if v["visitId"] not in auto]
    if missing:
        raise SystemExit(f"[Relabel] 판정이 없는 페이지 {len(missing)}개")
    labels, ambiguous_pages = [], set()
    for r in records:
        if rule == "session" and r["scenarioType"] in scenarios:
            options = [[page_options(i, auto, user, accept_auto) for i in w["visitIds"]] for w in r["windows"]]
            if any(len(o) > 1 for opts in options for o in opts):
                raise SystemExit("[Relabel] 세션 흐름 규칙은 애매한 페이지가 모두 정해져야 합니다 (--accept-claude-labels 또는 user_label)")
            labels.extend(session_window_labels([[o[0] for o in opts] for opts in options]))
            continue
        for w in r["windows"]:
            if r["scenarioType"] not in scenarios:
                labels.append(SCENARIO_LABEL[r["scenarioType"]])
                continue
            options = [page_options(i, auto, user, accept_auto) for i in w["visitIds"]]
            candidates = {window_label(combo) for combo in _product(options)}
            if len(candidates) == 1:
                labels.append(candidates.pop())
            else:
                labels.append(None)
                ambiguous_pages.update(i for i, o in zip(w["visitIds"], options) if len(o) > 1)
    assert len(labels) == len(rows)
    return labels, ambiguous_pages


def _product(options):
    combos = [[]]
    for opts in options:
        combos = [c + [o] for c in combos for o in opts]
    return combos


def write_ambiguous_csv(records, auto, user, pages):
    """애매한 페이지를 사람이 판정할 수 있게 CSV로 쓴다. 이미 적은 user_label은 보존한다."""
    LABEL_DIR.mkdir(parents=True, exist_ok=True)
    rows = []
    for r in records:
        for n, v in enumerate(sorted(r["visits"], key=lambda v: v["sequence"]), 1):
            if v["visitId"] in pages or v["visitId"] in user:
                a = auto[v["visitId"]]
                rows.append({"sessionId": r["sessionId"], "goal": r["goalText"], "n": n, "visitId": v["visitId"],
                             "domain": v["domain"], "title": v["title"][:150], "searchQuery": v["searchQuery"] or "",
                             "claude_label": a["label"], "claude_alt": a.get("alt") or "", "reason": a.get("reason", ""),
                             "user_label": user.get(v["visitId"], "")})
    with open(AMBIGUOUS_CSV, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]) if rows else ["visitId", "user_label"])
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--review", type=Path, required=True)
    parser.add_argument("--identity", required=True)
    parser.add_argument("--out-dir", type=Path, default=AI_DIR / "artifacts")
    parser.add_argument("--models", nargs="+", default=list(MODEL_TYPES), choices=MODEL_TYPES)
    parser.add_argument("--accept-claude-labels", action="store_true",
                        help="사람이 애매한 페이지 목록을 검토하고 Claude 판정을 그대로 쓰기로 한 경우: 확신 낮은 판정도 적용")
    parser.add_argument("--transition-rule", choices=["window", "session"], default="session",
                        help="window: 구간 안 무관 페이지 수로만 판정 / session: 세션 흐름(이탈 도달 전후)까지 반영")
    parser.add_argument("--clear-drift-scenario-label", action="store_true",
                        help="명확한 이탈 세션을 이전처럼 시나리오 라벨(전 구간 DRIFT)로 둔다")
    parser.add_argument("--dry-run", action="store_true", help="라벨 통계와 애매한 페이지 목록만 만들고 학습하지 않음")
    args = parser.parse_args()

    manifest, records = load_review(args.review, args.identity)
    scenarios = RELABELED if args.clear_drift_scenario_label else RELABELED_WITH_CLEAR
    auto, user = load_page_labels()
    rows = build_rows(records, relevance_scores(records))
    labels, ambiguous_pages = relabel(records, rows, auto, user, args.accept_claude_labels,
                                     args.transition_rule, scenarios)

    relabeled_pages = [auto[v["visitId"]] for r in records if r["scenarioType"] in scenarios for v in r["visits"]]
    print(f"[Relabel] 재라벨링 페이지 {len(relabeled_pages)}개: {dict(Counter(p['label'] for p in relabeled_pages))} "
          f"/ 확신 낮음 {sum(p['confidence'] == 'low' for p in relabeled_pages)}개 / 사람 판정 {len(user)}개")
    by_scenario = {}
    for row, label in zip(rows, labels):
        by_scenario.setdefault(row["scenario"], Counter())[label or "AMBIGUOUS"] += 1
    for scenario, counts in by_scenario.items():
        print(f"[Relabel] {scenario:<18} 구간 라벨 {dict(counts)}")
    n_csv = 0 if args.accept_claude_labels else write_ambiguous_csv(records, auto, user, ambiguous_pages)
    n_amb = sum(l is None for l in labels)
    print(f"[Relabel] 애매한 구간 {n_amb}개 / 전체 {len(labels)}개 ({n_amb / len(labels):.1%}) "
          f"→ 판정이 필요한 페이지 {len(ambiguous_pages)}개 ({AMBIGUOUS_CSV})  CSV 행 {n_csv}개")
    if args.dry_run:
        return

    keep = [i for i, l in enumerate(labels) if l is not None]
    rows = [rows[i] for i in keep]
    X = np.array([r["base"] + r["flow"] for r in rows], dtype=float)
    y = np.array([labels[i] for i in keep])
    g = np.array([r["goal"] for r in rows])
    print(f"[Train] 학습 구간 {len(y)}개 (애매한 구간 {n_amb}개 제외) / 라벨 {dict(Counter(y.tolist()))}")

    candidates = {}
    for model_type in args.models:
        val_probs, _ = out_of_fold_probs(X, y, g, model_type, False, True)
        gamma, val_f1 = choose_gamma(val_probs, y)
        preds = np.empty(len(y), dtype=object)
        folds = []
        for goal in np.unique(g):
            test, train = g == goal, g != goal
            inner, _ = out_of_fold_probs(X[train], y[train], g[train], model_type, False, True)
            fold_gamma, _ = choose_gamma(inner, y[train])
            clf = DriftClassifier(model_type, threshold_gamma=fold_gamma, use_context=False, use_behavior=True)
            clf.fit(X[train], y[train])
            preds[test] = predict_states(clf.predict_proba(X[test]), fold_gamma)
            folds.append({"heldOut": str(goal), "gamma": fold_gamma})
        preds = preds.astype(str)
        window, session = compute_metrics(y, preds), session_eval(rows, preds)
        candidates[model_type] = {"validation": {"gamma": gamma, "macroF1": val_f1},
                                  "test": {"window": window, "session": session, "folds": folds}}
        print(f"[Train] {model_type:<20} Validation F1={val_f1:.3f} (γ={gamma:.2f}) | Test 구간 "
              f"Acc={window['accuracy']:.3f} F1={window['macroF1']:.3f} DRIFT Recall={window['driftRecall']:.3f} | "
              f"세션 Acc={session['accuracy']:.3f} F1={session['macroF1']:.3f}")

    best = max(candidates, key=lambda k: candidates[k]["validation"]["macroF1"] or -1)
    gamma = candidates[best]["validation"]["gamma"]
    final = DriftClassifier(best, threshold_gamma=gamma, use_context=False, use_behavior=True)
    final.fit(X, y)
    final.metadata = {
        "trainedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": args.review.name, "sourceDatasetVersion": manifest.get("sourceDatasetVersion"),
        "nSessions": len(records), "nSamples": int(len(y)), "nGoals": len(set(g.tolist())),
        "excludedAmbiguousWindows": n_amb, "transitionRule": args.transition_rule, "userLabeledPages": len(user),
        "lowConfidencePagesAcceptedAfterHumanReview": bool(args.accept_claude_labels),
        "labelDistribution": dict(Counter(y.tolist())),
        "labelSource": "GRADUAL_DRIFT/JUSTIFIED_DETOUR: page labels (Claude, low-confidence pages by human) -> window rule; "
                       "GOAL_MAINTENANCE=NORMAL, CLEAR_DRIFT=DRIFT",
        "featureNames": FEATURE_NAMES, "windowSize": 3, "groupUnit": "goal",
        "selectedBy": "validation macroF1 (leave-one-goal-out)",
        "note": "추론 시 세션 흐름 특징(세션 시작부터의 기록)이 필요",
    }
    args.out_dir.mkdir(parents=True, exist_ok=True)
    suffix = ("" if args.transition_rule == "window" else "_session") + ("" if args.clear_drift_scenario_label else "_cd")
    model_path = args.out_dir / f"drift_classifier_relabeled{suffix}.joblib"
    report_path = args.out_dir / f"training_report_relabeled{suffix}.json"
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
