// A fake backend that lives in localStorage. Used when NEXT_PUBLIC_USE_MOCK=true.
// It returns real `Response` objects with the same status codes the FastAPI
// backend will use, so lib/api.ts runs the exact same code path either way.

import type { Book, Message } from "./types";

type MockBook = Book & { owner: string; ready_at: number };
type MockMessage = Message & { book_id: string; owner: string };
interface MockDb {
  users: Record<string, string>; // email -> password (mock only!)
  books: MockBook[];
  messages: MockMessage[];
}

const DB_KEY = "mockdb";
const PROCESSING_MS = 5000;

// Exactly 100 words.
const SUMMARY =
  "This book follows a young protagonist who leaves a quiet village to search for a missing sibling across a divided kingdom. " +
  "Along the journey, they meet unlikely allies, including a disgraced soldier and a clever merchant, whose loyalties are repeatedly tested. " +
  "The story explores themes of courage, trust, and the cost of power as rival factions struggle for control. " +
  "Midway, a betrayal forces the hero to question everything they believed about family and duty. " +
  "In the final chapters, the protagonist confronts the ruler responsible, reunites with the sibling, and chooses mercy over revenge, finally restoring a fragile but lasting peace.";

const load = (): MockDb =>
  JSON.parse(localStorage.getItem(DB_KEY) ?? '{"users":{},"books":[],"messages":[]}');
const save = (db: MockDb) => localStorage.setItem(DB_KEY, JSON.stringify(db));

const json = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const err = (status: number, message: string) => json(status, { detail: message });
const noContent = () => new Response(null, { status: 204 });

// Strip internal fields before "sending" a book to the client.
const publicBook = (b: MockBook): Book => ({
  id: b.id, title: b.title, status: b.status, summary: b.summary, error: b.error, created_at: b.created_at,
});
const publicMsg = (m: MockMessage): Message => ({
  id: m.id, session_id: m.session_id, question: m.question, answer: m.answer, created_at: m.created_at,
});

// A book "finishes processing" once its ready_at time has passed.
function tick(b: MockBook) {
  if (b.status === "processing" && Date.now() >= b.ready_at) {
    if (b.title.toLowerCase().includes("fail")) {
      b.status = "failed";
      b.error = "Could not extract text from this file.";
    } else {
      b.status = "ready";
      b.summary = SUMMARY;
    }
  }
}

export async function mockFetch(path: string, init: RequestInit): Promise<Response> {
  await new Promise((r) => setTimeout(r, 300)); // fake network latency
  const db = load();
  const method = init.method ?? "GET";

  // ---- auth (no token needed) ----
  if (method === "POST" && (path === "/auth/signup" || path === "/auth/login")) {
    const { email, password } = JSON.parse(init.body as string);
    if (path === "/auth/signup") {
      if (db.users[email]) return err(409, "Email already registered");
      db.users[email] = password;
      save(db);
      return json(201, { access_token: `mock:${email}`, email });
    }
    if (db.users[email] !== password) return err(401, "Invalid email or password");
    return json(200, { access_token: `mock:${email}`, email });
  }
  if (method === "POST" && path === "/logs") return noContent();

  // ---- everything below needs a valid token ----
  const auth = new Headers(init.headers).get("Authorization") ?? "";
  const user = auth.startsWith("Bearer mock:") ? auth.slice("Bearer mock:".length) : null;
  if (!user || !(user in db.users)) return err(401, "Not authenticated");

  const myBooks = db.books.filter((b) => b.owner === user);
  myBooks.forEach(tick);
  save(db);

  if (path === "/books" && method === "GET") {
    return myBooks.length ? json(200, myBooks.map(publicBook)) : noContent();
  }

  if (path === "/books" && method === "POST") {
    const file = (init.body as FormData).get("file") as File;
    if (!/\.(pdf|doc)$/i.test(file.name)) return err(415, "Only PDF and Word 97-2003 (.doc) files are supported");
    if (file.size > 50 * 1024 * 1024) return err(413, "File larger than 50 MB");
    const book: MockBook = {
      id: crypto.randomUUID(),
      title: file.name.replace(/\.[^.]+$/, ""),
      status: "processing",
      summary: null,
      error: null,
      created_at: new Date().toISOString(),
      owner: user,
      ready_at: Date.now() + PROCESSING_MS,
    };
    db.books.unshift(book);
    save(db);
    return json(202, publicBook(book));
  }

  // /books/{id}, /books/{id}/ask, /books/{id}/messages
  const m = path.match(/^\/books\/([^/]+)(\/ask|\/messages)?$/);
  if (m) {
    const book = myBooks.find((b) => b.id === m[1]);
    if (!book) return err(404, "Book not found"); // also hides other users' books
    const sub = m[2];

    if (!sub && method === "GET") return json(200, publicBook(book));

    if (!sub && method === "DELETE") {
      db.books = db.books.filter((b) => b.id !== book.id);
      db.messages = db.messages.filter((x) => x.book_id !== book.id);
      save(db);
      return noContent();
    }

    if (sub === "/messages" && method === "GET") {
      const msgs = db.messages.filter((x) => x.book_id === book.id);
      return msgs.length ? json(200, msgs.map(publicMsg)) : noContent();
    }

    if (sub === "/ask" && method === "POST") {
      if (book.status !== "ready") return err(409, "Book is not ready yet");
      const { question, session_id } = JSON.parse(init.body as string);
      const msg: MockMessage = {
        id: crypto.randomUUID(),
        session_id,
        question,
        answer: `(mock) Based on the retrieved passages, the book addresses "${question}" in chapter 4 [p. 42] and again near the climax [p. 317].`,
        created_at: new Date().toISOString(),
        book_id: book.id,
        owner: user,
      };
      db.messages.push(msg);
      save(db);
      return json(200, publicMsg(msg));
    }
  }

  return err(404, "Not found");
}
