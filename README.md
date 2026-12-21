# Book Summarizer & Query AI Agent

Upload a book (PDF) → get an exactly 100-word summary → ask questions answered from the book with page citations.

- [`frontend/`](frontend) — Next.js UI (login, library, book page with chat)
- [`backend/`](backend) — FastAPI API + background worker, PostgreSQL/pgvector, Azure OpenAI

Setup, architecture, endpoint reference and verification notes: **[backend/README.md](backend/README.md)**.
