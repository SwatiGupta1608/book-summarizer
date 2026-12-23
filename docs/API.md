# API reference

- **Base URL:** `http://localhost:8080/api` with Docker Compose (through Nginx, same origin as the UI), or `http://localhost:8000/api` when the API runs natively. Interactive docs: `/api/docs`. Schema: `/api/openapi.json`.
- **Auth:** `Authorization: Bearer <access_token>`, using the token from signup or login. Routes marked **Bearer** return `401` when the token is missing, invalid or expired (`{"detail": "Not authenticated" | "Invalid token" | "Session expired, please log in again"}`).
- **Errors:** every error body is `{"detail": "<human-readable message>"}`.
  - Validation errors (422) name the field, e.g. `{"detail": "password: String should have at least 6 characters"}`.
  - Unhandled errors (500) also include `request_id`.
- **Tracing:** every response carries an `X-Request-ID` header. Quote it when reporting a problem; it matches the server's log lines. A caller-supplied `X-Request-ID` is kept only if it is 1–64 characters of `[A-Za-z0-9._-]`; otherwise a new one is generated.
- **Rate limits (Docker/Nginx, per client IP).** Through the Cloudflare tunnel the client IP is the visitor's (`CF-Connecting-IP`, trusted only from the tunnel container); locally it is the Docker gateway, so all local clients share one key:
  - login and signup: 10/min (burst 5)
  - uploads: 6/min (burst 3)
  - questions: 20/min (burst 5)
  - `/logs`: 30/min
  - everything else: 240/min

  Beyond these, Nginx returns `429` with an empty body. The API also enforces **per-user** daily limits (`429` with a JSON `detail` and `Retry-After`).
- **Caching and transport headers:** every `/api/*` response has `Cache-Control: no-store`. Responses served over HTTPS through the tunnel also carry `Strict-Transport-Security: max-age=86400`; plain-HTTP localhost responses never do.
- **Body size:** Nginx accepts up to 52 MB per request (a 50 MB file plus multipart overhead). The API enforces `MAX_UPLOAD_MB` (413).
- **Ownership:** a book that doesn't exist, belongs to another user, or has a malformed id always returns `404 {"detail": "Book not found"}`.

## Shapes

```ts
Book    = { id: uuid, title: string, status: "processing" | "ready" | "failed",
            summary: string | null,   // exactly 100 words once ready
            error: string | null,     // user-facing reason when failed
            created_at: ISO-8601,
            progress: Progress | null,     // while processing: what the worker is doing
            summary_model: string | null } // chat model that wrote the summary; "fake-chat" =
                                           // offline test placeholder; null = not recorded
Progress = { stage: string,   // extracting | embedding | selecting_evidence | summarizing_sections |
                              // combining | final_summary | waiting_for_quota | retrying | saving | queued
             message: string, // short text for the UI, e.g. "Summarizing sections"
             done: int | null, total: int | null }  // e.g. 3 of 12
Message = { id: uuid, session_id: string, question: string, answer: string, created_at: ISO-8601 }
Auth    = { access_token: string, email: string }
```
These match `frontend/lib/types.ts`.

---

### `POST /auth/signup`
**Auth:** none.

**Body (JSON):** `{"email": "a@b.com", "password": "secret1"}`
- `email` must be a valid address. It is stored lower-cased.
- `password` must be 6–72 bytes.

| Status | Body | When |
|---|---|---|
| **201** | `Auth` | Account created; the user is logged in |
| 403 | `Sign-up is closed on this demo. Please log in with the account you were given.` | `ALLOW_SIGNUP=false` (public demo): accounts are created by the operator |
| 409 | `Email already registered` | The email exists, compared case-insensitively |
| 422 | field message | Invalid email, or the password is too short or too long |

### `POST /auth/login`
**Auth:** none.

**Body:** `{"email", "password"}`, the same as signup.

| Status | Body | When |
|---|---|---|
| **200** | `Auth` | Correct credentials. The token is valid for `JWT_EXPIRE_MINUTES` (24 h) |
| 401 | `Invalid email or password` | Wrong email or password. The message doesn't say which |
| 422 | field message | Malformed body |

### `POST /books`: upload
**Auth:** Bearer.

**Body:** `multipart/form-data` with one field, `file`.
- **Accepted:** `.pdf` with selectable text, or `.doc` (Word 97–2003), up to `MAX_UPLOAD_MB` (50 MB).
- **Title:** the file name without its extension.

| Status | Body | When |
|---|---|---|
| **202** | `Book` (status `processing`) | Stored and queued. Poll `GET /books/{id}` |
| 401 | | No or bad token |
| 413 | `File larger than 50 MB` | Checked from `Content-Length` and again while streaming |
| 415 | e.g. `.docx isn't supported yet…`, `Only PDF and Word 97-2003 (.doc) files are supported`, `This file is not a valid PDF.`, `This looks like a .docx file renamed to .doc…`, `…It may be damaged.` | Wrong extension, content that doesn't match the extension (signature check), a renamed `.docx`, or a broken `.doc` container |
| 422 | `file: Field required` | No `file` field |
| 429 | `Daily limit reached: at most N uploads per 24 hours on this demo…` (+ `Retry-After`) | `MAX_UPLOADS_PER_USER_PER_DAY` |

Problems found later by the worker don't produce an HTTP error. The book becomes `status: "failed"` with an `error` message instead. Examples: a scanned PDF, a password-protected file, no extractable text, LibreOffice missing, AI misconfiguration, or, with Groq, a book that needs more than a whole day's free quota ("This book needs up to N AI requests…").

**Out of quota is not a failure:** if the daily quota is short right now, the book stays `processing` with `progress.stage = "waiting_for_quota"` and a message like "Waiting for the AI service's daily quota (resumes about 14:30 UTC). Progress so far is saved." It resumes on its own.

**Ask latency with Groq's free tier:** the API and worker share a limit of 8,000 tokens per minute through one Postgres-backed rate limiter. Book processing always leaves 3,500 tokens per minute (about one answer) free for questions. A question asked right after another can still wait up to 30 s before it is sent. That wait is deliberate pacing. Beyond 30 s the answer is 503 "The AI service is busy".

```bash
curl -H "Authorization: Bearer $T" -F "file=@book.pdf" localhost:8000/api/books
```

### `GET /books`: library and history
**Auth:** Bearer.

| Status | Body | When |
|---|---|---|
| **200** | `Book[]`, newest first | The user has books |
| **204** | (empty) | No books yet |
| 401 | | |

### `GET /books/{book_id}`
**Auth:** Bearer.

**Path:** `book_id` (uuid).

| Status | Body | When |
|---|---|---|
| **200** | `Book` | Yours. Poll this until `status` is `ready` or `failed`; `progress` tells you the current stage meanwhile |
| 401 / 404 | | |

### `DELETE /books/{book_id}`
**Auth:** Bearer. Deletes the book, its chunks, job and Q&A, and the stored file. This works while the book is still processing; the worker notices and stops.

| Status | When |
|---|---|
| **204** | Deleted |
| 401 / 404 | |

### `POST /books/{book_id}/ask`
**Auth:** Bearer.

**Body (JSON):** `{"question": "Who founded Varnholt?", "session_id": "3f2b…"}`
- `question`: 1–2000 characters, not blank. Surrounding whitespace is trimmed.
- `session_id`: 1–64 characters of `[A-Za-z0-9_-]`. The UI sends one `crypto.randomUUID()` per browser window.

What it does:
1. Checks that the book was indexed with the active embedding model.
2. Embeds the question and retrieves 6 chunks of this book by hybrid search (vector similarity fused with full-text matching).
3. Asks the chat model (Azure OpenAI or Groq, per `AI_PROVIDER`) to answer only from those chunks.
4. Validates the citations against the retrieved pages, then saves the answer.

| Status | Body | When |
|---|---|---|
| **200** | `Message` | The answer cites pages: `[p. N]` or `[p. N-M]` for a PDF, `[converted p. N]` for a `.doc`. If the book doesn't cover the question, the answer is exactly `The book doesn't provide enough information to answer that.` |
| 401 / 404 | | |
| 409 | `This book is still being processed…`, `This book failed to process…`, or `This book was indexed with a different AI configuration and must be re-indexed…` | The book isn't `ready`, or its chunks were embedded by another embedding model (fixed by `python -m app.reindex`) |
| 422 | field message | Blank or too-long question; bad `session_id` |
| 429 | `Daily limit reached: at most N questions per 24 hours on this demo…` (+ `Retry-After`) | `MAX_QUESTIONS_PER_USER_PER_DAY` |
| 502 | `The AI service failed to respond…`, `…is not configured correctly…`, `…rejected this request…`, `…returned an empty answer…` | A provider error after the SDK's own retries, a wrong key or model name, a rejected request, or an empty reasoning-model reply |
| 503 | `The AI service is busy. Please try again in a minute.` (after waiting at most 20 s for quota in Docker),  `The AI service's daily free quota is used up…`, or `The embedding model could not be loaded…` | Per-minute rate limit (429) after retries; Groq daily quota exhausted; local embedding model unavailable |

### `GET /books/{book_id}/messages`
**Auth:** Bearer. Returns all of this user's Q&A for the book, from every session, oldest first. The UI groups them by `session_id`: the current window's session, plus "Past sessions".

| Status | Body | When |
|---|---|---|
| **200** | `Message[]` | |
| **204** | (empty) | No questions asked yet |
| 401 / 404 | | |

### `POST /logs`: frontend error reports
**Auth:** none, because errors can happen before login.

**Body:** `{"context": "...", "message": "...", "url": "..."}`. All fields are optional, with limits of 200, 2000 and 500 characters.

| Status | When |
|---|---|
| **204** | Logged as a warning under the `frontend` logger |
| 422 | A field is too long |

### `GET /health`
**Auth:** none.

| Status | Body | When |
|---|---|---|
| **200** | `{"status": "ok", "database": "ok"}` | The API is up and `SELECT 1` succeeds |
| 503 | `{"status": "error", "database": "unreachable"}` | The database is down |
