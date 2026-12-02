"""
딥러닝 실험: 페이지 판정 신경망(MLP) + 세션 흐름 규칙.

구간 정답은 "페이지 판정(DIRECT / JUSTIFIED_DETOUR / UNRELATED) -> 세션 흐름 규칙"으로 만들었으므로,
페이지 판정을 직접 학습한 뒤 같은 규칙(session_window_labels)으로 구간 상태를 낸다.

입력 (페이지마다, 판단 시점 이전 정보만 사용):
- Qwen3-Embedding-0.6B 목표 임베딩 g, 페이지 임베딩 p (calculate_relevance와 같은 텍스트 형식)
- g*p, |g-p| (각 1024차원), cos(g,p), 직전 두 페이지의 cos, 직전 페이지와의 cos(p, p_prev), 세션 내 위치
임베딩 입력은 앞 512토큰으로 자르고, .collection/embedding_cache_512.npz에 저장해 재사용한다.

평가 (train_additional.py와 같은 목표 단위):
- 기존 Test: 기존 목표 20개 Leave-One-Goal-Out, 추가 데이터는 항상 Train
- 추가 Test: 추가 목표 20개 Leave-One-Goal-Out
- 페이지 판정이 없는 기존 목표 유지 세션의 페이지는 학습에서 빼고, 구간 평가(정답 NORMAL)에는 포함한다.
비교 기준선: 같은 입력의 Logistic Regression.

실행 (저장소 루트, focus-ai 환경):
    python ai/training/experiment_page_mlp.py --review .collection/merge/review-001.tar.age --identity <키>
"""
import argparse
import json
import sys
from pathlib import Path

import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import f1_score
from sklearn.neural_network import MLPClassifier
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

AI_DIR = Path(__file__).resolve().parents[1]
ROOT = AI_DIR.parent
sys.path.insert(0, str(AI_DIR))

from training.train import compute_metrics  # noqa: E402
from training.train_additional import additional_labels, load_additional  # noqa: E402
from training.train_relabeled import (  # noqa: E402
    PAGE_LABELS, RELABELED_WITH_CLEAR, load_page_labels, relabel, session_window_labels,
)
from training.train_scenario import load_review  # noqa: E402
from training.experiment_scenario import build_rows, relevance_scores  # noqa: E402

MAX_TOKENS = 512
CACHE = ROOT / ".collection" / f"embedding_cache_{MAX_TOKENS}.npz"


def page_text(v):
    return f"Title: {v['title']}\nContent: {v['content']}"


def embeddings(records):
    cache = dict(np.load(CACHE)) if CACHE.is_file() else {}
    goals = sorted({r["goalText"] for r in records})
    keys = {("goal:" + g): g for g in goals}
    keys.update({("visit:" + v["visitId"]): page_text(v) for r in records for v in r["visits"]})
    missing = [k for k in keys if k not in cache]
    if missing:
        from models.embedding import LocalSemanticEmbeddingModel
        model = LocalSemanticEmbeddingModel()
        # 본문 전체(최대 32k 토큰)를 넣으면 GPU 메모리가 넘쳐 매우 느려지므로 앞부분만 사용한다.
        model.model.max_seq_length = MAX_TOKENS
        for i in range(0, len(missing), 16):
            chunk = missing[i:i + 16]
            vecs = model.model.encode([keys[k] for k in chunk], convert_to_numpy=True, device=model.device,
                                      normalize_embeddings=True)
            cache.update(zip(chunk, vecs.astype(np.float32)))
            if (i // 16) % 20 == 0 or i + 16 >= len(missing):
                print(f"[MLP] 임베딩 {min(i + 16, len(missing))}/{len(missing)}", flush=True)
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        np.savez(CACHE, **cache)
    return cache


def page_table(records, emb, labels):
    """세션 순서대로 페이지 특징·라벨·소속 정보를 만든다."""
    X, y, meta = [], [], []
    for r in records:
        g = emb["goal:" + r["goalText"]]
        visits = sorted(r["visits"], key=lambda v: v["sequence"])
        cos_hist, prev = [], None
        for i, v in enumerate(visits):
            p = emb["visit:" + v["visitId"]]
            cos = float(g @ p)
            ctx = [cos_hist[-1] if cos_hist else cos, cos_hist[-2] if len(cos_hist) > 1 else cos,
                   float(p @ prev) if prev is not None else 1.0, i / max(len(visits) - 1, 1)]
            X.append(np.concatenate([g * p, np.abs(g - p), [cos], ctx]))
            y.append(labels.get(v["visitId"]))
            meta.append((r["sessionId"], v["visitId"]))
            cos_hist.append(cos)
            prev = p
    return np.array(X, dtype=np.float32), np.array(y, dtype=object), meta


MLP_LAYERS = {
    "mlp": ((256, 64), 1e-2),      # 은닉층 2개
    "mlp1_128": ((128,), 1e-2),    # 은닉층 1개
    "mlp1_32": ((32,), 1e-1),      # 은닉층 1개, 작은 폭 + 강한 정규화
}


def make_model(kind):
    if kind in MLP_LAYERS:
        layers, alpha = MLP_LAYERS[kind]
        return make_pipeline(StandardScaler(), MLPClassifier(hidden_layer_sizes=layers, alpha=alpha,
                                                             early_stopping=True, max_iter=300, random_state=42))
    return make_pipeline(StandardScaler(), LogisticRegression(max_iter=2000, C=0.05, class_weight="balanced"))


def windows_from_pages(records, page_pred):
    out = []
    for r in records:
        out.extend(session_window_labels([[page_pred[i] for i in w["visitIds"]] for w in r["windows"]]))
    return out


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--review", type=Path, required=True)
    parser.add_argument("--identity", required=True)
    parser.add_argument("--models", nargs="+", default=["logistic", "mlp"])
    parser.add_argument("--out", type=Path, default=AI_DIR / "artifacts" / "experiment_page_mlp_report.json")
    args = parser.parse_args()

    _, old = load_review(args.review, args.identity)
    new = load_additional()
    for r in new:
        r["visits"] = sorted(r["visits"], key=lambda v: v["sequence"])
    auto, user = load_page_labels()
    old_rows = build_rows(old, relevance_scores(old))
    old_win, _ = relabel(old, old_rows, auto, user, accept_auto=True, rule="session", scenarios=RELABELED_WITH_CLEAR)
    new_win, new_pages = additional_labels(new)
    old_pages = {k: v["label"] for k, v in auto.items()}
    old_pages.update(user)

    emb = embeddings(old + new)
    Xo, yo, mo = page_table(old, emb, old_pages)
    Xn, yn, mn = page_table(new, emb, new_pages)
    go = np.array([r["goalId"] for r in old for _ in r["visits"]])
    gn = np.array([r["goalId"] for r in new for _ in r["visits"]])
    print(f"[MLP] 기존 페이지 {len(yo)} (판정 {sum(l is not None for l in yo)}) / 추가 페이지 {len(yn)} / 특징 {Xo.shape[1]}")

    results = []
    for kind in args.models:
        for name, (Xt, yt, mt, gt, recs, win_true, Xa, ya) in {
            "기존 Test": (Xo, yo, mo, go, old, old_win, Xn, yn),
            "추가 Test": (Xn, yn, mn, gn, new, new_win, Xo, yo),
        }.items():
            pred = np.empty(len(yt), dtype=object)
            for goal in np.unique(gt):
                test = gt == goal
                tr_mask = ~test & np.array([l is not None for l in yt])
                add_mask = np.array([l is not None for l in ya])
                X_tr = np.vstack([Xt[tr_mask], Xa[add_mask]])
                y_tr = np.concatenate([yt[tr_mask], ya[add_mask]]).astype(str)
                # MLPClassifier(early_stopping)는 문자열 라벨에서 isnan 오류가 나므로 정수로 학습한다.
                classes = list(PAGE_LABELS)
                clf = make_model(kind).fit(X_tr, np.array([classes.index(l) for l in y_tr]))
                pred[test] = [classes[i] for i in clf.predict(Xt[test])]
            labeled = np.array([l is not None for l in yt])
            page_f1 = float(f1_score(yt[labeled].astype(str), pred[labeled].astype(str), labels=list(PAGE_LABELS),
                                     average="macro", zero_division=0))
            unrel_acc = float(np.mean((yt[labeled] == "UNRELATED") == (pred[labeled] == "UNRELATED")))
            page_pred = {vid: p for (_, vid), p in zip(mt, pred)}
            wm = compute_metrics(np.array(win_true), np.array(windows_from_pages(recs, page_pred)))
            results.append({"model": kind, "test": name, "pageMacroF1": page_f1, "pageUnrelatedAcc": unrel_acc,
                            "window": wm})
            f1 = " ".join(f"{k[0]}={v:.2f}" for k, v in wm["f1PerClass"].items())
            print(f"[MLP] {kind:<9} {name} | 페이지 F1={page_f1:.3f} 무관판정 Acc={unrel_acc:.3f} | "
                  f"구간 Acc={wm['accuracy']:.3f} F1={wm['macroF1']:.3f} ({f1})")
    args.out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[MLP] 리포트: {args.out}")


if __name__ == "__main__":
    main()
