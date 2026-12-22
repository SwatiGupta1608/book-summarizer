# Verification record

This file records how to reproduce the checks and what each day's run showed.

> **Read the provider label first.** Results marked **OFFLINE** used `AI_PROVIDER=fake`, a deterministic stand-in that matches words and copies text. They verify the *pipeline*:
> - parsing and conversion
> - chunking and pgvector storage
> - retrieval of the right pages
> - citation formatting
> - limits, errors and HTTP codes
> - history and sessions
>
> They say **nothing** about the quality of summaries or answers. Results marked **AZURE** come from real Azure OpenAI deployments. `scripts/e2e_check.py` decides the label from `llm_calls.model`, the model the worker actually used, so a run can't be mislabelled.

## Status at a glance

| Area | Offline | Azure |
|---|---|---|
| Auth, ownership, HTTP codes, sessions, history | ✅ verified | n/a (provider-independent) |
| PDF and `.doc` ingestion, 520-page PDF, page coverage, budget guard | ✅ verified | ⏳ pending |
| Retrieval cites the right pages (beginning, middle, end, absent) | ✅ verified | ⏳ pending |
| 1536-dimension embeddings, token and latency recording | ✅ against a mocked Azure HTTP API (`tests/test_azure_errors.py`) | ⏳ pending (`python -m app.azure_check`) |
| Summary quality, exact 100 words from a real model, grounded answers | – (cannot be checked offline) | ⏳ pending |
| Hosted deployment | – | deferred |

**Why Azure is pending:** `AZURE_OPENAI_ENDPOINT` and `AZURE_OPENAI_API_KEY` are not set in `backend/.env`; they are still template placeholders. The deployment names `AZURE_OPENAI_CHAT_DEPLOYMENT` and `AZURE_OPENAI_EMBEDDING_DEPLOYMENT` hold template defaults that haven't been confirmed against a real resource.

## How to reproduce

Start PostgreSQL, the API, the worker and the frontend as described in the [root README](../README.md#run-it-locally). Then, from `backend/`:

```bash
# Unit and regression tests (LibreOffice-dependent tests are skipped if it is missing)
.venv/bin/python -m pytest -q

# Frontend static checks
(cd ../frontend && npm run lint && npx tsc --noEmit)

# Azure smoke test: one embedding call and one chat call. Prints names and counts, never secrets.
.venv/bin/python -m app.azure_check          # exit 0 ok, 2 settings missing, 1 call failed

# End-to-end, against the RUNNING API and worker, with whatever provider the worker uses.
.venv/bin/python scripts/e2e_check.py              # short PDF + .doc + 520-page PDF + Q&A + history
.venv/bin/python scripts/e2e_check.py --skip-long  # skip the 520-page book
#   options: --api http://host:8000/api  --long-pages 520  --timeout-min 60
```

**What `e2e_check.py` does:**
1. Signs up a fresh user.
2. Uploads a generated 6-page PDF, the `tests/fixtures/harbor-almanac.doc` fixture, and a generated 520-page PDF (`scripts/make_long_pdf.py`, seed 1742, so the output is reproducible).
3. Waits for each book, then checks:
   - the word count is 100
   - `page_count` is right and chunks cover every page
   - the number of attempts
4. Asks the questions below and checks every cited page range against the page where the fact really is.
5. Checks history (one session holds all messages) and that a second account gets 404.
6. Prints `llm_calls` totals per purpose.

**Two kinds of check:**
- **Strict checks** (retrieval, citations, limits) must pass for any provider.
- **Quality checks** (does the answer *say* "Glass Spring"?) are strict on Azure. Offline they are printed as `INFO` and not counted.

**Planted facts in the long PDF:**

| Question | Fact | Page |
|---|---|---|
| Who founded Varnholt, and what was the spring called? (compound) | Queen Ilsabet Marrow founded it at the Glass Spring | 4 |
| Who founded Varnholt? / What was the spring called? (focused) | the same | 4 |
| What did the engineer Doran Pell build in the Crane Hills? | the Ninefold Lock | 260 |
| Which treaty was signed on the island of Osk? | the Treaty of Lanternfall | 515 |
| Who invented the telescope? | **absent**: the answer must be "doesn't provide enough information" | – |

To complete Azure verification:
1. Fill in the four `AZURE_OPENAI_*` values in `backend/.env`.
2. Run `.venv/bin/python -m app.azure_check`.
3. Set `AI_PROVIDER=azure`.
4. Restart the API and the worker.
5. Run `.venv/bin/python scripts/e2e_check.py`.
6. Record the results in the Day 3 section below.

---

## Day 3 (2026-12-22): Azure hardening, end-to-end tooling, docs

### Azure verification: ⏳ pending (blocked)
```
$ .venv/bin/python -m app.azure_check
MISSING (empty or still a placeholder in backend/.env): AZURE_OPENAI_ENDPOINT, AZURE_OPENAI_API_KEY
exit 2
```
No real Azure call has been made yet. The Azure code path was exercised against the **real `openai` SDK with a mocked HTTP transport** instead (below).

### Issues found and fixed
| Issue | Fix | Regression test |
|---|---|---|
| Template placeholders such as `<your-key>` counted as "set", so the app would start and then fail on every call | `is_unset()` treats an empty value, or one containing `<` or `>`, as missing. Settings refuse to start with `AI_PROVIDER=azure`, naming the variables but never their values | `test_qa_and_config.py` |
| A wrong key or deployment name (401/403/404) and content-filter rejections (400) were retried 3 times, with backoff, before failing | `AIServiceError.retryable` is false for these. The book fails at once with an actionable message, and an `ERROR` log line names the configuration problem | `test_azure_errors.py` |
| A 429 burst during a 500-page ingestion could fail the job quickly | SDK retries are configurable, with a default of 6 that honours `Retry-After`. The request timeout is `AZURE_OPENAI_TIMEOUT_SECONDS` (120). 429 maps to 503 in Q&A | `test_azure_errors.py` |
| Model citations were trusted as written. A real model can cite pages it never saw, or write `(p. 5)` or `[pages 4-5]` | `check_citations()` removes citations outside the retrieved pages and normalizes the rest to `[p. N]`, or always `[converted p. N]` for a `.doc`. A warning is logged when a citation is removed or an answer has none | `test_qa_and_config.py` |
| Error logs could include raw SDK messages | `_describe()` logs only the class, HTTP status and Azure error code | – (code review) |
| The offline stand-in missed facts split across two sentences | It scores two-sentence windows | `test_qa_and_config.py` |

New tools:
- `app/azure_check.py`: the Azure smoke test.
- `scripts/e2e_check.py`: the reproducible end-to-end run for any provider.

### Results: OFFLINE (`AI_PROVIDER=fake`), Postgres 17 + pgvector, LibreOffice 26.8.3

**Tests and static checks**
- `pytest`: **45 passed** (25 existing and 20 new).
- `npm run lint`: clean. `npx tsc --noEmit`: clean.

**`scripts/e2e_check.py`: 20 of 20 strict checks passed**

| Document | Result |
|---|---|
| Short PDF (6 pages) | `ready` in 3 s; 100 words; the founder question cites page 4 ✓ |
| `.doc` fixture (3 converted pages) | `ready` in 6 s, including LibreOffice; 100 words; the answer cites `[converted p. 1-3]`, which contains the fact on converted page 2 ✓ |
| 520-page PDF | `ready` in 1.7 s on the server, 1 attempt; `page_count` 520; **490 chunks covering pages 1–520, none missing**; 100 words |

| Question (520-page PDF) | Cited | Fact on |
|---|---|---|
| Compound founder and spring | `[p. 3-4]` | 4 ✓ |
| Focused: founder | `[p. 3-4]` | 4 ✓ |
| Focused: spring | `[p. 3-4]` | 4 ✓ |
| Ninefold Lock | `[p. 259-261]` | 260 ✓ |
| Treaty of Lanternfall | `[p. 514-515]` | 515 ✓ |
| Telescope (absent) | "The book doesn't provide enough information to answer that." | – ✓ |

- **History:** 6 messages, all under the one `session_id`.
- **Second account:** gets 404 on the book.
- **Quality (INFO, not counted offline):** the compound and spring answers quote the founding sentence but not the "Glass Spring" sentence.
  - The stand-in picks the first of two equally scored sentence windows.
  - This was deliberately **not** tuned away, because the stand-in isn't a quality model.
  - The same checks are strict on Azure.

**Model calls for the 520-page book (offline: word counts stand in for tokens)**

| Purpose | Calls | Prompt | Completion | Largest prompt |
|---|---|---|---|---|
| embed_chunks | 8 | 244,566 | – | – |
| section_summary | 27 | 216,198 | 3,240 | 8,309 words (about 11.6k estimated tokens, under the 12k budget) |
| stage_summary | 3 | 3,381 | 360 | |
| book_summary | 1 | 413 | 100 | |

That is 39 calls for ingestion, plus 2 calls per question.

**Browser, headless Chrome, mock off, against the live API**
- Day 1 UI suite: **13 of 13**. Covers upload → Ready via polling, failed reason, 100 words, page chip, refresh keeps the session, a second window gets a new session and sees Past sessions, and a second account sees "Book not found".
- `.doc` UI suite: **5 of 5**. Covers `.docx` rejected with guidance, `.doc` → Ready, 100 words, a `converted p. 1-3` chip, and no page errors.

### Pending (needs Azure)
- `app.azure_check`: the 1536-dimension embedding, chat latency and tokens recorded in `llm_calls`
- `e2e_check.py` with `AI_PROVIDER=azure`:
  - real 100-word summaries within the 4 fix prompts
  - grounded answers that name "Glass Spring"
  - correct `[converted p. N]` citations from a real model
  - real token totals and processing time for 520 pages
- Hosted deployment (deferred)

---

## What was verified (Day 1)

Run locally on 2026-12-21 against Postgres 17 with pgvector (Docker), the API, the worker and the Next.js dev server, **with `AI_PROVIDER=fake`**. No Azure credentials were available.

**API script: 38 of 38 checks passed.**
- signup (201), duplicate email regardless of case (409), short password (422 with a readable message), wrong password (401), login (200)
- no token or a bad token (401), empty library (204)
- `.txt` upload (415), a text file renamed to `.pdf` (415)
- upload (202, `processing`), with a response shape that matches the frontend types and an `X-Request-ID` header
- asking while the book is processing (409), the book becoming `ready`, a summary of **exactly 100 words**, chunks stored in pgvector
- a second account trying to read, query, list messages for or delete the first account's book (404 each time), and seeing an empty library (204); a malformed book ID (404)
- an answer with a page citation; an unrelated question getting "doesn't provide enough information"; a blank question (422); messages saved with their window's `session_id`
- `llm_calls` rows for every purpose
- re-running a finished job leaves the chunk count unchanged and the book `ready`
- an image-only PDF fails with the "scanned or image-only" message, and asking about it returns 409
- deleting a book while it's processing (204), leaving no chunks or jobs behind; the deleted book then returns 404
- `/logs` (204), `/health` (200)

**Browser script (headless Chrome, mock mode off): 13 of 13 checks passed.**
- sign up, then upload; the book goes `processing` to `Ready` through polling
- an image-only PDF shows `Failed` with the reason
- the book page shows "100 words" and an answer with a page chip
- after a refresh, the Q&A is still there and the session is the same
- a second window gets a different session and sees the first window's Q&A under Past sessions
- a second account opening the first account's book URL sees "Book not found"
- no uncaught page errors, and every call went to the live API

**Also checked:**
- 7 unit tests pass: chunking, the word-count rule, the exact-100 retry loop and its limit, the section cap
- logs carry `request_id` and `job_id`
- `AI_PROVIDER=azure` without credentials refuses to start and names the missing variables
- with placeholder credentials, the Azure client is created

**Not verified yet, because Azure credentials are needed:**
- real Azure OpenAI embeddings and chat
- whether a real model reaches exactly 100 words within the retry limit
- the quality and grounding of real answers
- token counts from Azure
- a hosted deployment

To run these checks, set `AI_PROVIDER=azure` and the `AZURE_OPENAI_*` values, restart the API and the worker, and upload a short PDF.

## Day 2: reproduction notes

```bash
cd backend
# Test documents (generated, not committed, except the small .doc fixture)
.venv/bin/python scripts/make_long_pdf.py --pages 520 --out "/tmp/The Varnholt Chronicle.pdf"
scripts/make_test_doc.sh /tmp            # needs LibreOffice; writes /tmp/harbor-almanac.doc
.venv/bin/python -m app.services.doc_convert --check

.venv/bin/python -m pytest -q            # unit + regression tests (LibreOffice tests are skipped if it is missing)
cd ../frontend && npm run lint
```

Then start Postgres, the API, the worker and the frontend (see the [root README](../README.md#run-it-locally)), set `NEXT_PUBLIC_USE_MOCK=false`, sign up, and upload the files through the library page.

**The planted facts in the long PDF:**
- **Page 4:** Queen Ilsabet Marrow founded Varnholt at the Glass Spring.
- **Page 260:** the engineer Doran Pell built the Ninefold Lock in the Crane Hills.
- **Page 515:** the Treaty of Lanternfall was signed on the island of Osk.
- **Absent:** nothing about who invented the telescope.

**Useful queries for checking a run:**
```sql
SELECT count(*), min(page_start), max(page_end) FROM chunks WHERE book_id = '<id>';
SELECT purpose, count(*), sum(prompt_tokens), sum(completion_tokens), max(prompt_tokens)
  FROM llm_calls WHERE book_id = '<id>' GROUP BY purpose;
```

## What was verified (Day 2)

Run locally on 2026-12-21 against Postgres 17 with pgvector (Docker), the API, the worker, Next.js (dev, mock off) and LibreOffice 26.8.3, **with `AI_PROVIDER=fake`**. No Azure credentials were available, so these results verify the **pipeline** (parsing, conversion, chunking, storage, retrieval, page citations, limits, errors), not the quality of summaries or answers.

### 520-page PDF (uploaded through the UI)
| Item | Result |
|---|---|
| Source | `scripts/make_long_pdf.py --pages 520` (synthetic, seeded, so it can be regenerated identically) |
| Page count | **520** (pypdf), 215,226 words |
| File size | 559,820 bytes, stored byte-for-byte in `UPLOAD_DIR` |
| Chunks | **490**, covering pages **1–520** with no page left out |
| Processing time | **2.1 s** from upload to `ready` on the server, 1 attempt. The UI showed Ready after about 5.5 s, because it polls every 5 s. With the fake provider, model calls take about 0 ms, so real Azure runs will be much slower. |
| Summary | **100 words** (counted on the server and in the UI) |
| Summarization calls | **27** section summaries, then **3** intermediate merges (27 summaries were too many for one call), then **1** final summary. No word-count fixes were needed. |
| Largest model input | a section prompt of **8,309 words**, about 11,600 estimated tokens, under the **12,000** budget. Every call passed the budget check. |
| All model calls for this book | 47 calls: 8 `embed_chunks`, 27 `section_summary`, 3 `stage_summary`, 1 `book_summary`, 4 `embed_query`, 4 `answer`. The fake provider reports **word counts in place of tokens**: 244,566 for embeddings, 216,198 for section summaries, 12,161 for answers. Real token totals still need an Azure run. |
| After a refresh | The book, its summary and all 4 Q&A are still shown, and the library still lists it as Ready |

**Q&A, checked against the source PDF:**

| Question | Cited | Where the fact really is |
|---|---|---|
| Who founded Varnholt and what was the spring called? (beginning) | `[p. 3-4]`, quoting the founding sentence | page **4** ✓ |
| What did the engineer Doran Pell build in the Crane Hills? (middle) | `[p. 259-261]`, quoting the Ninefold Lock sentence | page **260** ✓ |
| Which treaty was signed on the island of Osk? (end) | `[p. 514-515]`, quoting the Treaty of Lanternfall sentence | page **515** ✓ |
| Who invented the telescope? (absent) | "The book doesn't provide enough information to answer that." | not in the book ✓ |

### Legacy `.doc`
The test file is `tests/fixtures/harbor-almanac.doc`: a genuine Word 97 binary written by LibreOffice's "MS Word 97" filter. It has an OLE2 container, a `WordDocument` stream, `wIdent` 0xA5EC and nFib 0x101, and 3 pages. A second, independently written file from macOS `textutil` (nFib 0xC1) was also checked and converted.

**API script: 21 of 21 checks passed.**
- **Genuine `.doc`:**
  - upload returns 202, and the book is `ready` in about 4.3 s, including the LibreOffice conversion
  - the summary is 100 words, and the chunks span converted pages 1–3, matching `page_count` = 3
  - the answer cites `[converted p. …]`, and an absent question gets "not enough information"
  - no temporary conversion files are left, and only the original `.doc` is stored
- **Rejected at upload, with no book row created** (each returns 415):
  - a truncated `.doc`
  - a spreadsheet renamed to `.doc`
  - a `.docx` renamed to `.doc`
  - a real `.docx`
  - a `.doc` renamed to `.pdf`
- **Failed after 1 attempt, never retried:**
  - a `.doc` with the password flag set: "password-protected" (a synthetic test: the real fixture with Word's encryption bit set)
  - an image-only `.doc`: "No readable text … Word document"
- **PDF regression:**
  - a new short PDF still becomes `ready` with 100 words and plain `[p. N]` citations
  - a PDF **stored on Day 1** was re-processed with the Day 2 code: `ready`, same chunk count, no duplicates
  - a re-processing run that used up its attempts leaves the `ready` book and its summary intact
- **LibreOffice missing** (`SOFFICE_PATH` pointing nowhere): the worker logs `doc_converter: MISSING` and an `ERROR`, and the book fails after 1 attempt with "…document converter (LibreOffice) isn't installed. Please upload a PDF…".

**Browser script: 5 of 5 checks passed.**
- a `.docx` is rejected in the browser with guidance
- a `.doc` uploaded through the page reaches Ready and shows 100 words
- its citation renders as a `converted p. 1-3` chip

### Regression suites and tests
- The Day 1 API suite: 38 of 38. The Day 1 browser suite: 13 of 13.
  - Accounts, ownership 404s, 401/409/204, and separate sessions per window all still pass.
  - One test question was made more specific, because the stricter fake answers "not enough information" when fewer than two of the question's words match the book.
- **25 unit and regression tests pass**, including:
  - `.doc` signatures, the container check, encryption detection, rejecting a spreadsheet as `.doc`, conversion page numbers, the missing-converter error, and timeout cleanup
  - long input: 520- and 2,000-page books stay within the budget, every page reaches a section, staged merging kicks in, a giant page gets split, and fix prompts don't grow
- `npm run lint` and `tsc` are clean.

### Bugs found and fixed during Day 2
- **The section size grew with the book** (`total / 20`, with no limit). It is now capped by `SUMMARY_MAX_INPUT_TOKENS`, and merging happens in stages.
- **The 100-word fix loop resent the whole conversation every time.** Each fix is now a small prompt containing only the draft.
- **A re-processing run that used up its attempts flipped a `ready` book to `failed`.** Now only books still `processing` can be marked `failed`.

### Still pending (needs Azure credentials)
- whether a real summary reflects the whole 520-page book
- whether a real model reaches exactly 100 words within the 4 fixes
- whether real answers stay grounded and cite correct page numbers (including `[converted p. N]`)
- real token totals and processing time
- the real token count of the largest prompt. The estimate is 1.4 tokens per word, which is on the cautious side for English; gpt-4o-mini's context window is far larger than the 12k budget.

### Known limitations
- **`.doc` page numbers** are those of LibreOffice's PDF conversion. They can differ from what Word shows, which is why they're labelled "converted".
- **Ligature glyphs.** When pypdf reads the converted PDF, a ligature glyph in some fonts can come out with the wrong letters. In the `textutil` test file, "The" was read as "Thee". The LibreOffice fixture is not affected.
- **No `.docx` and no OCR.** Scanned documents fail with a clear message.
- **Next.js dev server stall.** The dev server once took 8.3 minutes inside Next.js to compile a route after long use, while the app's own code ran in 254 ms. Restarting `npm run dev` fixes it. The production build is not affected.
