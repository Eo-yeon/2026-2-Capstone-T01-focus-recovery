"""
xgboost 구간 분류기 개선 실험 (기존+추가 데이터, 행동 특징 제외, train_additional.py와 같은 평가).

1번 - 페이지 판정 확률 특징:
  experiment_page_mlp.py의 페이지 판정 신경망(MLP 256-64)이 낸 페이지별 확률(DIRECT / JUSTIFIED_DETOUR / UNRELATED)을
  구간 특징으로 요약해 추가한다. 페이지 확률은 목표 단위 Leave-One-Goal-Out(기존·추가 40개 목표)으로 만든다.
  즉 어떤 페이지의 확률도 그 페이지의 목표를 학습하지 않은 모델이 낸 값이다.
  (한계: 구간 분류기의 Train 행 특징은 Test 목표를 본 페이지 모델이 만든 값이라 2차 누수가 약간 있다. Test 행은 깨끗하다.)
2번 - 재순위(Reranker) 관련도:
  Qwen/Qwen3-Reranker-0.6B가 목표와 페이지(제목 + 본문 앞 512토큰)를 함께 읽고 낸 "관련 있음" 확률을
  코사인 관련도 대신(또는 함께) 의미·흐름 특징에 쓴다. 점수는 .collection/rerank_cache.json에 저장해 재사용한다.

실행 (저장소 루트, focus-ai 환경):
    python ai/training/experiment_stacking.py --review .collection/merge/review-001.tar.age --identity <키>
    python ai/training/experiment_stacking.py ... --stage rerank   # 재순위 점수만 계산
"""
import argparse
import json
import sys
from pathlib import Path

import numpy as np

AI_DIR = Path(__file__).resolve().parents[1]
ROOT = AI_DIR.parent
sys.path.insert(0, str(AI_DIR))

from training.experiment_page_mlp import embeddings, make_model, page_table  # noqa: E402
from training.experiment_scenario import build_rows, relevance_scores  # noqa: E402
from training.train_additional import (  # noqa: E402
    additional_labels, evaluate, features, load_additional, rows_without_behavior,
)
from training.train_relabeled import (  # noqa: E402
    PAGE_LABELS, RELABELED_WITH_CLEAR, load_page_labels, relabel,
)
from training.train_scenario import load_review  # noqa: E402

RERANK_MODEL = "Qwen/Qwen3-Reranker-0.6B"
RERANK_CACHE = ROOT / ".collection" / "rerank_cache.json"
PAGE_PROB_CACHE = ROOT / ".collection" / "page_prob_cache.json"
MAX_DOC_TOKENS = 512
INSTRUCTION = "Given a user's study or work goal, judge whether this web page directly helps accomplish the goal"


def rerank_scores(records):
    cache = json.loads(RERANK_CACHE.read_text(encoding="utf-8")) if RERANK_CACHE.is_file() else {}
    missing = [(r["goalText"], v) for r in records for v in r["visits"] if v["visitId"] not in cache]
    if not missing:
        return cache
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer
    tok = AutoTokenizer.from_pretrained(RERANK_MODEL, padding_side="left")
    model = AutoModelForCausalLM.from_pretrained(RERANK_MODEL, torch_dtype=torch.float16).cuda().eval()
    yes, no = tok.convert_tokens_to_ids("yes"), tok.convert_tokens_to_ids("no")
    prefix = ("<|im_start|>system\nJudge whether the Document meets the requirements based on the Query and the "
              "Instruct provided. Note that the answer can only be \"yes\" or \"no\".<|im_end|>\n<|im_start|>user\n")
    suffix = "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"

    def prompt(goal, v):
        doc_ids = tok(f"Title: {v['title']}\nContent: {v['content']}", add_special_tokens=False)["input_ids"]
        doc = tok.decode(doc_ids[:MAX_DOC_TOKENS])
        return f"{prefix}<Instruct>: {INSTRUCTION}\n<Query>: {goal}\n<Document>: {doc}{suffix}"

    batch = 8
    for i in range(0, len(missing), batch):
        chunk = missing[i:i + batch]
        enc = tok([prompt(g, v) for g, v in chunk], padding=True, return_tensors="pt").to("cuda")
        with torch.no_grad():
            logits = model(**enc).logits[:, -1, :]
        score = torch.softmax(torch.stack([logits[:, no], logits[:, yes]], dim=1).float(), dim=1)[:, 1]
        cache.update({v["visitId"]: float(s) for (_, v), s in zip(chunk, score.tolist())})
        if (i // batch) % 50 == 0 or i + batch >= len(missing):
            print(f"[Stack] 재순위 {min(i + batch, len(missing))}/{len(missing)}", flush=True)
    RERANK_CACHE.write_text(json.dumps(cache), encoding="utf-8")
    return cache


def page_probs(old, new, old_pages, new_pages):
    """목표 단위 LOGO로 만든 페이지 판정 확률 (visitId -> [DIRECT, DETOUR, UNRELATED])."""
    if PAGE_PROB_CACHE.is_file():
        return json.loads(PAGE_PROB_CACHE.read_text(encoding="utf-8"))
    emb = embeddings(old + new)
    Xo, yo, mo = page_table(old, emb, old_pages)
    Xn, yn, mn = page_table(new, emb, new_pages)
    X, y, meta = np.vstack([Xo, Xn]), np.concatenate([yo, yn]), mo + mn
    g = np.array([r["goalId"] for r in old + new for _ in r["visits"]])
    labeled = np.array([l is not None for l in y])
    classes = list(PAGE_LABELS)
    out = {}
    for k, goal in enumerate(np.unique(g), 1):
        test, train = g == goal, (g != goal) & labeled
        clf = make_model("mlp").fit(X[train], np.array([classes.index(l) for l in y[train]]))
        proba = np.zeros((int(test.sum()), len(classes)))
        proba[:, clf.classes_] = clf.predict_proba(X[test])
        out.update({meta[i][1]: p.tolist() for i, p in zip(np.where(test)[0], proba)})
        print(f"[Stack] 페이지 확률 목표 {k}/{len(np.unique(g))}", flush=True)
    PAGE_PROB_CACHE.write_text(json.dumps(out), encoding="utf-8")
    return out


def page_prob_features(records, probs):
    """구간별 페이지 확률 요약 + 세션 흐름(지금까지) 요약. 판단 시점 이전 정보만 쓴다."""
    rows = []
    unrel = PAGE_LABELS.index("UNRELATED")
    for r in records:
        visits = sorted(r["visits"], key=lambda v: v["sequence"])
        order = {v["visitId"]: i for i, v in enumerate(visits)}
        drifted = 0.0
        for w in r["windows"]:
            p = np.array([probs[i] for i in w["visitIds"]])
            end = max(order[i] for i in w["visitIds"])
            hist = np.array([probs[v["visitId"]] for v in visits[: end + 1]])
            all_unrel = float(np.min(p[:, unrel]))  # 세 페이지가 모두 무관일 확률의 근사
            feats = list(p.mean(axis=0)) + [p[:, unrel].max(), p[-1, unrel], all_unrel, drifted,
                                            hist[:, unrel].mean(), float((hist.argmax(axis=1) == unrel).sum())]
            rows.append(feats)
            drifted = max(drifted, all_unrel)
    return np.array(rows, dtype=float)


PAGE_FEATURE_NAMES = [
    "pageProbDirectMean", "pageProbDetourMean", "pageProbUnrelatedMean", "pageProbUnrelatedMax",
    "pageProbUnrelatedLast", "pageProbAllUnrelated", "pageProbDriftedSoFar", "pageProbUnrelatedHistoryMean",
    "pageUnrelatedCountSoFar",
]


def save_final(args, X, y, g, is_old, old, new, old_pages, new_pages):
    """1+2번 구성(코사인 + 재순위 + 페이지 확률)으로 최종 xgboost와 페이지 판정 신경망을 학습·저장한다.
    서비스 기본 모델(drift_classifier.joblib)은 건드리지 않는다."""
    import joblib
    from collections import Counter
    from datetime import datetime, timezone
    from models.classifier import DriftClassifier
    from training.train import SEMANTIC_FEATURE_NAMES, choose_gamma, out_of_fold_probs
    from training.train_binary import FLOW_FEATURE_NAMES

    probs, _ = out_of_fold_probs(X, y, g, args.model, False, True)
    gamma, val_f1 = choose_gamma(probs[is_old], y[is_old])
    clf = DriftClassifier(args.model, threshold_gamma=gamma, use_context=False, use_behavior=False).fit(X, y)
    base = SEMANTIC_FEATURE_NAMES + FLOW_FEATURE_NAMES
    test = json.loads(args.out.read_text(encoding="utf-8")) if args.out.is_file() else []
    clf.metadata = {
        "trainedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "sources": [args.review.name, "focus-recovery-additional-dataset-160sessions"],
        "nSamples": int(len(y)), "nGoals": len(set(g.tolist())), "labelDistribution": dict(Counter(y.tolist())),
        "labelSource": "page labels (Claude, blind) -> session-flow window rule; old GOAL_MAINTENANCE=NORMAL, "
                       "old CLEAR_DRIFT also page-labeled",
        "featureNames": [f"cos.{n}" for n in base] + [f"rerank.{n}" for n in base] + PAGE_FEATURE_NAMES,
        "relevanceModels": {"cos": "Qwen/Qwen3-Embedding-0.6B (full text, calculate_relevance)",
                            "rerank": f"{RERANK_MODEL} (title + content first {MAX_DOC_TOKENS} tokens)",
                            "rerankInstruction": INSTRUCTION},
        "pageModel": "drift_classifier_stacked_page_mlp.joblib (MLP 256-64 on Qwen3-Embedding 512-token embeddings)",
        "trainingPageProbs": "goal-level out-of-fold page probabilities",
        "gamma": gamma, "validationMacroF1OldRows": val_f1,
        "testResults": [{k: t[k] for k in ("setup", "oldTest", "additionalTest")} for t in test
                        if t["setup"].startswith("1+2")],
        "note": "실험 모델. 추론 시 코사인 관련도, 재순위 점수, 페이지 판정 확률, 세션 흐름 특징이 모두 필요하다.",
    }
    out_dir = AI_DIR / "artifacts"
    model_path = out_dir / "drift_classifier_stacked.joblib"
    clf.save(model_path)

    emb = embeddings(old + new)
    Xo, yo, _ = page_table(old, emb, old_pages)
    Xn, yn, _ = page_table(new, emb, new_pages)
    Xp, yp = np.vstack([Xo, Xn]), np.concatenate([yo, yn])
    keep = np.array([l is not None for l in yp])
    classes = list(PAGE_LABELS)
    page_clf = make_model("mlp").fit(Xp[keep], np.array([classes.index(l) for l in yp[keep]]))
    page_path = out_dir / "drift_classifier_stacked_page_mlp.joblib"
    joblib.dump({"model": page_clf, "classes": classes, "embeddingMaxTokens": 512,
                 "features": "g*p, |g-p|, cos, prev cos x2, cos(p, p_prev), position"}, page_path)
    report_path = out_dir / "training_report_stacked.json"
    report_path.write_text(json.dumps(clf.metadata, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[Stack] 최종 {args.model} γ={gamma:.2f} Validation F1(기존 행)={val_f1:.3f} 특징 {X.shape[1]}개")
    print(f"[Stack] 모델: {model_path}\n[Stack] 페이지 모델: {page_path}\n[Stack] 리포트: {report_path}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--review", type=Path, required=True)
    parser.add_argument("--identity", required=True)
    parser.add_argument("--stage", choices=["all", "rerank", "pageprob", "final"], default="all")
    parser.add_argument("--model", default="xgboost")
    parser.add_argument("--out", type=Path, default=AI_DIR / "artifacts" / "experiment_stacking_report.json")
    args = parser.parse_args()

    _, old = load_review(args.review, args.identity)
    new = load_additional()
    for r in new:
        r["visits"] = sorted(r["visits"], key=lambda v: v["sequence"])
    if args.stage == "rerank":
        rerank_scores(old + new)
        return

    auto, user = load_page_labels()
    cos = relevance_scores(old + new)
    old_rows_cos = build_rows(old, cos)
    old_labels, _ = relabel(old, old_rows_cos, auto, user, accept_auto=True, rule="session",
                            scenarios=RELABELED_WITH_CLEAR)
    new_labels, new_pages = additional_labels(new)
    old_pages = {k: v["label"] for k, v in auto.items()}
    old_pages.update(user)
    probs = page_probs(old, new, old_pages, new_pages)
    if args.stage == "pageprob":
        return
    rer = rerank_scores(old + new)

    y = np.array(old_labels + new_labels)
    rows_cos = old_rows_cos + rows_without_behavior(new, cos)
    rows_rer = build_rows(old, rer) + rows_without_behavior(new, rer)
    g = np.array([r["goal"] for r in rows_cos])
    is_old = np.array([True] * len(old_labels) + [False] * len(new_labels))
    F_cos, F_rer = features(rows_cos, False), features(rows_rer, False)
    F_page = np.vstack([page_prob_features(old, probs), page_prob_features(new, probs)])

    if args.stage == "final":
        save_final(args, np.hstack([F_cos, F_rer, F_page]), y, g, is_old, old, new, old_pages, new_pages)
        return

    setups = {
        "기준 (코사인 관련도)": F_cos,
        "1번: + 페이지 판정 확률": np.hstack([F_cos, F_page]),
        "2번: 재순위 관련도로 교체": F_rer,
        "2번: 코사인 + 재순위 관련도": np.hstack([F_cos, F_rer]),
        "1+2번: 코사인 + 재순위 + 페이지 확률": np.hstack([F_cos, F_rer, F_page]),
    }
    results = []
    for name, X in setups.items():
        old_m, new_m = evaluate(X, y, g, is_old, ~is_old, args.model)
        results.append({"setup": name, "model": args.model, "nFeatures": X.shape[1], "oldTest": old_m, "additionalTest": new_m})
        f1 = lambda m: " ".join(f"{k[0]}={v:.2f}" for k, v in m["f1PerClass"].items())
        print(f"[Stack] {name:<26} | 기존 Test Acc={old_m['accuracy']:.3f} F1={old_m['macroF1']:.3f} ({f1(old_m)})"
              f" | 추가 Test Acc={new_m['accuracy']:.3f} F1={new_m['macroF1']:.3f} ({f1(new_m)})", flush=True)
    args.out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[Stack] 리포트: {args.out}")


if __name__ == "__main__":
    main()
