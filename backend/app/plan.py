"""Dry run: what would summarizing this document cost? Calls NO chat model.

    python -m app.plan path/to/book.pdf              # worst-case requests/tokens, both strategies
    python -m app.plan path/to/book.pdf --evidence   # also run evidence selection (local
                                                     # embeddings only: free with AI_PROVIDER=groq)

Compares the plan with the chat model's usage over the last 24 h (llm_calls)
so you can see whether a real run fits in the remaining daily quota.
"""

import argparse
import sys
import time
from pathlib import Path

from .config import get_settings
from .logging_setup import setup_logging
from .services.ai import AI, TOKENS_PER_WORD
from .services.documents import chunk_pages, extract_document, word_count
from .services.evidence import build_evidence
from .services.summarize import max_payload_words, plan_cost, plan_hybrid_cost


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("file")
    ap.add_argument("--evidence", action="store_true", help="also chunk, embed (locally) and select evidence")
    args = ap.parse_args()
    setup_logging("WARNING")
    s = get_settings()

    pages, converted = extract_document(Path(args.file))
    words = sum(word_count(p) for p in pages)
    print(f"document: {len(pages)} pages, {words:,} words (~{round(words * TOKENS_PER_WORD):,} tokens)"
          f"{', converted from .doc' if converted else ''}")
    print(f"AI_PROVIDER={s.ai_provider}  strategy={s.effective_summary_strategy}  "
          f"prompt budget={s.chat_max_input_tokens} tokens")

    h_req, h_tok, h_sec = plan_hybrid_cost(pages, s.groq_reasoning_tokens)
    f_req, f_tok = plan_cost(pages, s.groq_reasoning_tokens)
    print(f"  hybrid (worst case): {h_req} requests, ~{h_tok:,} tokens reserved, {h_sec} sections")
    print(f"  full   (worst case): {f_req} requests, ~{f_tok:,} tokens reserved")
    print("  (worst case = every completion uses its whole budget and all 4 length fixes are needed;"
          " real usage is typically 50-70% of it)")

    ai = AI()
    limits = getattr(ai.provider, "daily_limits", None)
    if limits:
        n, used = ai.daily_usage()
        rpd, tpd = limits
        print(f"daily quota ({ai.provider.chat_model}): used {n}/{rpd} requests, ~{used:,}/{tpd:,} tokens "
              f"in the last 24 h; ingestion keeps {s.quota_interactive_reserve_requests} requests and "
              f"{s.quota_interactive_reserve_day_tokens:,} tokens for questions")
        free_req = rpd - n - s.quota_interactive_reserve_requests
        free_tok = tpd - used - s.quota_interactive_reserve_day_tokens
        verdict = "fits" if h_req <= free_req and h_tok <= free_tok else "does NOT fit now (job would be deferred)"
        print(f"  hybrid run {verdict}: {free_req} requests / ~{free_tok:,} tokens available to ingestion")

    if args.evidence:
        t = time.perf_counter()
        chunks = chunk_pages(pages, **ai.chunk_params())
        vectors = ai.embed([c.text for c in chunks], purpose="plan_embed")
        t_embed = time.perf_counter() - t
        t = time.perf_counter()
        sections, st = build_evidence(
            pages, chunks, vectors, max_sections=s.summary_max_sections,
            min_section_words=s.summary_min_section_words, evidence_words=s.summary_evidence_words,
            min_section_evidence_words=s.summary_min_section_evidence_words, cap_words=max_payload_words() - 300)
        print(f"evidence: {len(chunks)} chunks embedded in {t_embed:.1f}s, selection in "
              f"{time.perf_counter() - t:.2f}s; sections by {st['section_method']}")
        print(f"  {st['evidence_words']:,} evidence words from {st['evidence_chunks']} chunks "
              f"(1/{st['compression_ratio']} of the book)")
        for sec in sections:
            label = f" ({sec.label})" if sec.label else ""
            print(f"  section {sec.no:>2}: pages {sec.first_page:>3}-{sec.last_page:<3}{label:<28} "
                  f"{sec.words:>6,} words -> {sec.evidence_words:>5,} evidence, {len(sec.excerpts)} excerpts")
    return 0


if __name__ == "__main__":
    sys.exit(main())
