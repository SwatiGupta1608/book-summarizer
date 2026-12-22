# API reference

- **Base URL:** `http://localhost:8000/api` (local). Interactive docs: `/api/docs`. Schema: `/api/openapi.json`.
- **Auth:** `Authorization: Bearer <access_token>`, using the token from signup or login. Routes marked **Bearer** return `401` when the token is missing, invalid or expired (`{"detail": "Not authenticated" | "Invalid token" | "Session expired, please log in again"}`).
- **Errors:** every error body is `{"detail": "<human-readable message>"}`.
  - Validation errors (422) name the field, e.g. `{"detail": "password: String should have at least 6 characters"}`.
  - Unhandled errors (500) also include `request_id`.
- **Tracing:** every response carries an `X-Request-ID` header. Quote it when reporting a problem; it matches the server's log lines.
- **Ownership:** a book that doesn't exist, belongs to another user, or has a malformed id always returns `404 {"detail": "Book not found"}`.

## Shapes

```ts
Book    = { id: uuid, title: string, status: "processing" | "ready" | "failed",
            summary: string | null,   // exactly 100 words once ready
            error: string | null,     // user-facing reason when failed
            created_at: ISO-8601 }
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

Problems found later by the worker don't produce an HTTP error. The book becomes `status: "failed"` with an `error` message instead. Examples: a scanned PDF, a password-protected file, no extractable text, LibreOffice missing, or AI misconfiguration.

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
| **200** | `Book` | Yours. Poll this until `status` is `ready` or `failed` |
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

What it does: it embeds the question, retrieves the 6 nearest chunks of this book, and asks the chat model to answer only from them. Citations are then validated against the retrieved pages before the answer is saved.

| Status | Body | When |
|---|---|---|
| **200** | `Message` | The answer cites pages: `[p. N]` or `[p. N-M]` for a PDF, `[converted p. N]` for a `.doc`. If the book doesn't cover the question, the answer is exactly `The book doesn't provide enough information to answer that.` |
| 401 / 404 | | |
| 409 | `This book is still being processed…` or `This book failed to process…` | The book isn't `ready` |
| 422 | field message | Blank or too-long question; bad `session_id` |
| 502 | `The AI service failed to respond…`, `…is not configured correctly…`, `…rejected this request…` | An Azure error after the SDK's own retries, Azure misconfiguration, or a content filter |
| 503 | `The AI service is busy. Please try again in a minute.` | Azure rate limit (429) after retries |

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
