# Book Summarizer: Frontend

Next.js 16 (App Router) and Tailwind v4. There are three pages:
- `/login`: log in or sign up
- `/` (library): upload books, see their status (polled every 5 s), browse history
- `/books/[id]`: the 100-word summary, Q&A with page-citation chips, and past sessions

```bash
cp .env.local.example .env.local   # NEXT_PUBLIC_API_URL=http://localhost:8000/api
npm install && npm run dev         # http://localhost:3000
npm run lint && npx tsc --noEmit
```

| File | Role |
|---|---|
| `lib/api.ts` | The only fetch wrapper. It adds the Bearer token, logs out on a 401, treats 204 as empty, and reports errors to `POST /api/logs` |
| `lib/session.ts` | One `session_id` per browser window and book, kept in `sessionStorage` |
| `lib/mock.ts` | In-browser fake backend, used when `NEXT_PUBLIC_USE_MOCK=true` (UI work only) |
| `lib/types.ts` | `Book`, `Message` and `AuthResponse`, matching the API |

Backend setup and the full docs start at the [root README](../README.md).
