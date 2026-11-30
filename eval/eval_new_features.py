"""Evaluation of the three features added on 28 Nov: mind map, follow-up questions in Ask, and the AI voice.

Uses the same test lectures and helpers as eval/run_eval.py, and the same backend/.env settings
(LLM on Kaggle, bge-small, TTS_BASE_URL for the voice).

  1. Mind map     valid tree, size, depth, every box has a source page, box summaries supported by the
                  passages, labels that come from the material, cross-links, time
  2. Follow-ups   is the follow-up detected, does the rewritten question name the right subject, does
                  search then find the right page (compared with the same follow-up asked with NO history),
                  are the answers still grounded and cited
  3. Voice        /api/health voice mode, /api/speech returns WAV audio, audio length, time, cache hit

Usage (from the learnwise/ folder):
  python eval/eval_new_features.py             # real system, settings from backend/.env
  python eval/eval_new_features.py --offline   # stand-ins, checks the plumbing only (mind map will fail: no LLM)

Results: eval/results/results_features_<mode>.json and eval/results/report_features_<mode>.md
"""
from __future__ import annotations

import argparse
import importlib.util
import io
import json
import os
import statistics
import sys
import tempfile
import wave
from pathlib import Path

EVAL = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("run_eval", EVAL / "run_eval.py")
E = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(E)

PDF, PPTX = "Lecture3_NeuralNetworks.pdf", "Lecture4_CNNs.pptx"

# (first question, follow-up, file and page that answer the follow-up, word the rewritten question should contain,
#  is it really a follow-up?)
FOLLOW_UPS = [
    ("What does a perceptron compute?", "Why can't it learn XOR?", PDF, 1, "perceptron", True),
    ("What is the purpose of an activation function?", "What about ReLU?", PDF, 2, "relu", True),
    ("How does backpropagation compute gradients?", "Where does it start?", PDF, 3, "backpropagation", True),
    ("What happens when the learning rate is too large?", "And if it is too small?", PDF, 4, "learning rate", True),
    ("How can you tell that a model is overfitting?", "How can we prevent it?", PDF, 5, "overfit", True),
    ("What does a convolutional layer do?", "Why does it need fewer parameters?", PPTX, 1, "convolution", True),
    ("What does max pooling do?", "What about average pooling?", PPTX, 3, "pooling", True),
    ("Why do we use zero padding?", "And stride?", PPTX, 2, "stride", True),
    # topic switch: names its own subject, so it must be searched as asked
    ("What does a perceptron compute?", "Which layers are frozen in transfer learning?", PPTX, 4, "transfer", False),
]

MINDMAP_TOPICS = ["Backpropagation", "Overfitting and regularisation", "Pooling", "Gradient descent"]

SPEECH_TEXTS = [
    ("short answer", "ReLU outputs max(0, x); it is cheap to compute and reduces the vanishing gradient problem [S1]."),
    ("answer with markdown and citations", "**Backpropagation** applies the chain rule [S1], starting at the output layer [S2]. "
                                           "The forward pass stores activations -> the backward pass reuses them [S1]."),
    ("one notes section (~600 chars)", " ".join(["Gradient descent updates each weight by subtracting the learning rate times the gradient."] * 7)),
]


def wav_seconds(data: bytes):
    try:
        with wave.open(io.BytesIO(data)) as w:
            return round(w.getnframes() / w.getframerate(), 2)
    except Exception:
        return None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--top-k", type=int, default=5)
    ap.add_argument("--out", default=str(EVAL / "results"))
    args = ap.parse_args()
    mode = "offline" if args.offline else "full"

    work = Path(tempfile.mkdtemp(prefix="learnwise-feat-eval-"))
    os.chdir(E.BACKEND)
    os.environ.update(USE_MOCKS="false", MOCK_RETRIEVAL="false", DATA_DIR=str(work / "data"))
    sys.path.insert(0, str(E.BACKEND))

    from fastapi.testclient import TestClient

    from app.config import get_settings
    from app.main import app
    from app.services import followup, pipeline
    from app.services.llm import get_llm

    s = get_settings()
    if args.offline:
        pipeline.set_embedder(E.HashEmbedder())
        app.dependency_overrides[get_llm] = lambda: E.ExtractiveLLM()
        s.min_score = 0.15
    c = TestClient(app)
    T = E.Timer()
    R: dict = {"mode": mode, "settings": {"llm_model": "extractive stand-in" if args.offline else s.llm_model,
               "embedding_model": "hash stand-in" if args.offline else s.embedding_model,
               "tts": bool(s.tts_base_url.strip()), "tts_voice": s.tts_voice, "ask_history_turns": s.ask_history_turns}}
    print(f"LearnWise new-feature evaluation, mode={mode}")

    doc_ids = {}
    for p in E.build_lectures(work):
        r = c.post("/api/documents", files={"file": (p.name, p.read_bytes())})
        if r.status_code != 201:
            sys.exit(f"Upload of {p.name} failed: {r.text}")
        doc_ids[p.name] = r.json()["document_id"]
        print(f"  ingested {p.name}: topics={r.json()['topics']}")

    # ------------------------------------------------------------ 1. mind map
    cases = [("whole PDF", None, [doc_ids[PDF]]), ("whole PPTX", None, [doc_ids[PPTX]]), ("both documents", None, None)]
    cases += [(f"topic: {t}", t, None) for t in MINDMAP_TOPICS]
    maps = []
    for name, topic, ids in cases:
        r = T.run("mindmap", c.post, "/api/mindmap", json={"topic": topic, "max_nodes": 18, "document_ids": ids})
        row = {"case": name, "status": r.status_code, "seconds": round(T.t["mindmap"][-1], 2)}
        if r.status_code == 200:
            m = r.json()
            nodes, links, srcs = m["nodes"], m["links"], m["sources"]
            ids_set = {n["node_id"] for n in nodes}
            roots = [n for n in nodes if n["parent_id"] is None]
            pool = [x["snippet"] for x in srcs]
            valid_pages = {(x["filename"], x["page"]) for x in srcs}
            row.update({
                "title": m["title"], "nodes": len(nodes), "links": len(links),
                "main_topics": sum(n["level"] == 1 for n in nodes),
                "max_level": max(n["level"] for n in nodes),
                "valid_tree": len(roots) == 1 and roots[0]["node_id"] == m["root_id"]
                              and all(n["parent_id"] in ids_set for n in nodes if n["parent_id"]),
                "unique_labels": len({n["label"].lower() for n in nodes}) == len(nodes),
                "with_source": sum(bool(n["source"]) for n in nodes),
                "source_page_valid": sum(bool(n["source"]) and (n["source"]["filename"], n["source"]["page"]) in valid_pages for n in nodes),
                "summaries_supported": sum(E.supported(n["summary"], pool) for n in nodes if n["summary"]),
                "with_summary": sum(bool(n["summary"]) for n in nodes),
                "labels_from_material": sum(E.supported(n["label"], pool) for n in nodes),
                "labels": [f"{'  ' * n['level']}{n['label']}" for n in nodes],
                "link_list": [f"{next(x['label'] for x in nodes if x['node_id'] == l['from_id'])} --{l['label']}--> "
                              f"{next(x['label'] for x in nodes if x['node_id'] == l['to_id'])}" for l in links],
            })
        else:
            row["error"] = r.text[:300]
        maps.append(row)
        print(f"  mindmap {name}: {row['status']} {row.get('nodes', '')} nodes, {row['seconds']}s")
    ok = [m for m in maps if m["status"] == 200]
    tot = lambda k: sum(m.get(k, 0) for m in ok)
    R["mindmap"] = {
        "maps_requested": len(maps), "maps_returned": len(ok), "valid_trees": sum(m["valid_tree"] for m in ok),
        "mean_nodes": round(statistics.mean(m["nodes"] for m in ok), 1) if ok else None,
        "mean_links": round(statistics.mean(m["links"] for m in ok), 1) if ok else None,
        "nodes_with_source_pct": E.pct(tot("with_source"), tot("nodes")),
        "source_page_valid_pct": E.pct(tot("source_page_valid"), tot("nodes")),
        "summaries_supported_pct": E.pct(tot("summaries_supported"), tot("with_summary")),
        "labels_from_material_pct": E.pct(tot("labels_from_material"), tot("nodes")),
        "maps_with_unique_labels": sum(m["unique_labels"] for m in ok),
        "per_map": maps,
    }

    # ------------------------------------------------------------ 2. follow-up questions
    rows = []
    for first, follow, file, page, word, is_fu in FOLLOW_UPS:
        r1 = c.post("/api/ask", json={"question": first, "top_k": args.top_k})
        a1 = r1.json()["answer"] if r1.status_code == 200 else ""
        history = [{"question": first, "answer": a1}]
        detected = followup.is_follow_up(follow, followup.trim_history(
            [followup.AskTurn(**h) for h in history], s.ask_history_turns, s.ask_history_chars))
        r2 = T.run("ask_followup", c.post, "/api/ask", json={"question": follow, "top_k": args.top_k, "history": history})
        b2 = r2.json() if r2.status_code == 200 else {"answer": "", "sources": [], "grounded": False, "search_query": None}
        r3 = T.run("ask_no_history", c.post, "/api/ask", json={"question": follow, "top_k": args.top_k})
        b3 = r3.json() if r3.status_code == 200 else {"answer": "", "sources": [], "grounded": False}

        def found(body):
            return any(x["filename"] == file and x["page"] == page for x in body["sources"])

        def top1(body):
            return bool(body["sources"]) and body["sources"][0]["filename"] == file and body["sources"][0]["page"] == page

        ans = b2["answer"]
        labels = [int(n) for n in E.re.findall(r"\[S(\d+)\]", ans)]
        cited = [b2["sources"][n - 1] for n in labels if 1 <= n <= len(b2["sources"])]
        sents = E._sentences(ans)
        searched = b2.get("search_query") or follow
        rows.append({
            "first": first, "follow_up": follow, "expected": f"{file} p.{page}", "really_follow_up": is_fu,
            "detected": detected, "search_query": b2.get("search_query"),
            "rewrite_names_subject": word in searched.lower(),
            "right_page_retrieved": found(b2), "right_page_top1": top1(b2),
            "right_page_retrieved_without_history": found(b3), "right_page_top1_without_history": top1(b3),
            "grounded": b2["grounded"], "cites_right_page": any(x["filename"] == file and x["page"] == page for x in cited),
            "valid_citation": bool(labels) and all(1 <= n <= len(b2["sources"]) for n in labels),
            "sentences": len(sents), "supported_sentences": sum(E.supported(x, [y["snippet"] for y in b2["sources"]]) for x in sents),
            "answer": ans, "answer_without_history": b3["answer"],
        })
        print(f"  follow-up {follow!r}: searched {searched!r}, right page {found(b2)} (no history: {found(b3)})")
    fu = [r for r in rows if r["really_follow_up"]]
    n = len(rows)
    R["followup"] = {
        "cases": n, "real_follow_ups": len(fu),
        "follow_ups_detected_pct": E.pct(sum(r["detected"] for r in fu), len(fu)),
        "standalone_left_alone": all(not r["detected"] for r in rows if not r["really_follow_up"]),
        "rewrite_names_subject_pct": E.pct(sum(r["rewrite_names_subject"] for r in fu), len(fu)),
        "right_page_retrieved_pct": E.pct(sum(r["right_page_retrieved"] for r in rows), n),
        "right_page_top1_pct": E.pct(sum(r["right_page_top1"] for r in rows), n),
        "right_page_retrieved_without_history_pct": E.pct(sum(r["right_page_retrieved_without_history"] for r in rows), n),
        "right_page_top1_without_history_pct": E.pct(sum(r["right_page_top1_without_history"] for r in rows), n),
        "grounded_pct": E.pct(sum(r["grounded"] for r in rows), n),
        "valid_citation_pct": E.pct(sum(r["valid_citation"] for r in rows), n),
        "cites_right_page_pct": E.pct(sum(r["cites_right_page"] for r in rows), n),
        "sentences_supported_pct": E.pct(sum(r["supported_sentences"] for r in rows), sum(r["sentences"] for r in rows)),
        "per_case": rows,
    }

    # ------------------------------------------------------------ 3. voice
    health = c.get("/api/health").json()
    sp = []
    for name, text in SPEECH_TEXTS:
        for attempt in ("first", "repeat (cache)"):
            r = T.run("speech" if attempt == "first" else "speech_cached", c.post, "/api/speech", json={"text": text})
            ctype = r.headers.get("content-type", "")
            sp.append({"text": name, "attempt": attempt, "status": r.status_code, "content_type": ctype,
                       "audio_seconds": wav_seconds(r.content) if ctype.startswith("audio/") else None,
                       "seconds": round(T.t["speech" if attempt == "first" else "speech_cached"][-1], 2),
                       "error": None if r.status_code == 200 else r.text[:200]})
            print(f"  speech {name} ({attempt}): {r.status_code} {sp[-1]['audio_seconds']}s audio in {sp[-1]['seconds']}s")
    firsts = [x for x in sp if x["attempt"] == "first"]
    R["voice"] = {"health_tts_mode": health.get("tts_mode"), "requests": len(firsts),
                  "wav_returned": sum(x["status"] == 200 and x["content_type"].startswith("audio/wav") for x in firsts),
                  "per_request": sp}

    R["timing"] = {k: E.stats(v) for k, v in T.t.items()}
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / f"results_features_{mode}.json").write_text(json.dumps(R, indent=2, ensure_ascii=False), encoding="utf-8")
    (out / f"report_features_{mode}.md").write_text(report(R), encoding="utf-8")
    print(f"Wrote {out / f'report_features_{mode}.md'}")


def report(R) -> str:
    M, F, V = R["mindmap"], R["followup"], R["voice"]
    L = [f"# LearnWise new features: evaluation ({R['mode']} mode)", "",
         f"LLM: `{R['settings']['llm_model']}` · embeddings: `{R['settings']['embedding_model']}` · "
         f"voice: {'Kokoro (' + R['settings']['tts_voice'] + ')' if R['settings']['tts'] else 'off (browser voice)'}", "",
         "## Mind map", "", "| Metric | Value |", "|---|---|",
         f"| Maps returned | {M['maps_returned']}/{M['maps_requested']} |",
         f"| Valid trees (one root, every parent exists) | {M['valid_trees']}/{M['maps_returned']} |",
         f"| Maps with no duplicate labels | {M['maps_with_unique_labels']}/{M['maps_returned']} |",
         f"| Mean boxes / cross-links per map | {M['mean_nodes']} / {M['mean_links']} |",
         f"| Boxes with a source page | {M['nodes_with_source_pct']}% |",
         f"| Box source page is one of the retrieved passages | {M['source_page_valid_pct']}% |",
         f"| Box summaries supported by the passages | {M['summaries_supported_pct']}% |",
         f"| Box labels whose words appear in the passages | {M['labels_from_material_pct']}% |", "",
         "| Map | Status | Boxes | Main topics | Deepest level | Links | Time (s) |", "|---|---|---|---|---|---|---|"]
    for m in M["per_map"]:
        L.append(f"| {m['case']} | {m['status']} | {m.get('nodes', '-')} | {m.get('main_topics', '-')} | {m.get('max_level', '-')} | {m.get('links', '-')} | {m['seconds']} |")
    L += ["", "## Follow-up questions in Ask", "", "| Metric | With history | Same follow-up, no history |", "|---|---|---|",
          f"| Follow-ups detected | {F['follow_ups_detected_pct']}% of {F['real_follow_ups']} | - |",
          f"| Standalone question left as asked | {'yes' if F['standalone_left_alone'] else 'NO'} | - |",
          f"| Rewritten question names the right subject | {F['rewrite_names_subject_pct']}% | - |",
          f"| Right page retrieved (top-k) | {F['right_page_retrieved_pct']}% | {F['right_page_retrieved_without_history_pct']}% |",
          f"| Right page ranked first | {F['right_page_top1_pct']}% | {F['right_page_top1_without_history_pct']}% |",
          f"| Answers grounded (passed the citation check) | {F['grounded_pct']}% | - |",
          f"| Answers with a valid [S#] citation | {F['valid_citation_pct']}% | - |",
          f"| Answers citing the right page | {F['cites_right_page_pct']}% | - |",
          f"| Answer sentences supported by passages | {F['sentences_supported_pct']}% | - |", "",
          "| Follow-up | Searched for | Right page? | Without history? |", "|---|---|---|---|"]
    for r in F["per_case"]:
        L.append(f"| {r['follow_up']} | {r['search_query'] or '(as asked)'} | {'yes' if r['right_page_retrieved'] else 'no'} | {'yes' if r['right_page_retrieved_without_history'] else 'no'} |")
    L += ["", "## Voice (text to speech)", "", f"`/api/health` voice mode: **{V['health_tts_mode']}** · WAV returned for {V['wav_returned']}/{V['requests']} texts", "",
          "| Text | Attempt | Status | Audio (s) | Time (s) |", "|---|---|---|---|---|"]
    for x in V["per_request"]:
        L.append(f"| {x['text']} | {x['attempt']} | {x['status']} | {x['audio_seconds'] or '-'} | {x['seconds']} |")
    L += ["", "## Response time", "", "| Step | n | Mean (s) | p95 (s) | Max (s) |", "|---|---|---|---|---|"]
    for k, v in R["timing"].items():
        if v.get("n"):
            L.append(f"| {k} | {v['n']} | {v['mean_s']} | {v['p95_s']} | {v['max_s']} |")
    L += ["", "## How the metrics are computed", "",
          "* **Mind map:** 4 topic maps and 3 whole-document maps on the two test lectures. *Supported* uses the same word-overlap check as `run_eval.py` (half of the content words appear in the passages the map was built from).",
          "* **Follow-ups:** each case first asks a normal question, then sends the follow-up with that exchange as history. The same follow-up is also asked with no history, to show what the memory adds. The last case is a topic switch that must not be rewritten.",
          "* **Voice:** three texts are sent to `/api/speech` twice; the second request should come from the cache. Audio length is read from the WAV header."]
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    main()
