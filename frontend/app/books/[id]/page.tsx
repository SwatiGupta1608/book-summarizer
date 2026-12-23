"use client";

// Book page: 100-word summary (left) + Q&A chat and past sessions (right).

import { use, useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { ApiError, ask, getBook, getMessages, getToken, logError } from "@/lib/api";
import { useBrowserValue } from "@/lib/hooks";
import { getSessionId } from "@/lib/session";
import { isTestSummary, progressText, type Book, type Message } from "@/lib/types";
import { Alert, BookCover, Icon, icons, StatusBadge, timeAgo } from "../../components/ui";

const SUGGESTIONS = ["Who is the main character?", "What are the central themes?", "How does the story end?"];

// Answers are plain text with a little Markdown: line breaks, "- " bullet lines and **bold**.
// Citations "[p. 42]", "[p. 3-4]", "[converted p. 7]", and a group "[p. 4, p. 9]", render as small
// chips. Text is rendered as React text nodes only (never as HTML), so nothing in it can inject markup.
const CITATION = /(\[(?:converted )?p\.\s?\d+(?:\s?[-–‑]\s?\d+)?(?:,\s?(?:(?:converted )?p\.\s?)?\d+(?:\s?[-–‑]\s?\d+)?)*\])/g;
const BOLD = /(\*\*[^*\n]+\*\*)/g;

function Inline({ text }: { text: string }) {
  return (
    <>
      {text.split(CITATION).map((part, i) =>
        i % 2 === 1 ? ( // split() with a capture group puts the matches at odd indexes
          part
            .slice(1, -1)
            .split(/,\s?/)
            .map((p, j) => (
              <span key={`${i}-${j}`} className="mx-0.5 inline-block rounded bg-amber-100 px-1.5 py-px text-xs font-medium text-amber-800">
                {/^\d/.test(p) ? `p. ${p}` : p}
              </span>
            ))
        ) : (
          part.split(BOLD).map((t, j) =>
            j % 2 === 1 ? <strong key={`${i}-${j}`} className="font-semibold">{t.slice(2, -2)}</strong> : t,
          )
        ),
      )}
    </>
  );
}

function AnswerText({ text }: { text: string }) {
  // Group consecutive "- " / "* " lines into one list; other lines become paragraphs.
  const blocks: { list: boolean; lines: string[] }[] = [];
  for (const raw of text.split("\n")) {
    const line = raw.trim();
    if (!line) continue;
    const bullet = /^[-*•]\s+/.test(line);
    const content = bullet ? line.replace(/^[-*•]\s+/, "") : line;
    const last = blocks[blocks.length - 1];
    if (last && last.list === bullet && bullet) last.lines.push(content);
    else blocks.push({ list: bullet, lines: [content] });
  }
  return (
    <div className="space-y-2">
      {blocks.map((b, i) =>
        b.list ? (
          <ul key={i} className="list-disc space-y-1 pl-5">
            {b.lines.map((l, j) => (
              <li key={j}>
                <Inline text={l} />
              </li>
            ))}
          </ul>
        ) : (
          <p key={i}>
            <Inline text={b.lines[0]} />
          </p>
        ),
      )}
    </div>
  );
}

function Bubbles({ question, answer }: { question: string; answer?: string }) {
  return (
    <div className="space-y-3">
      <div className="flex justify-end">
        <p className="max-w-[85%] rounded-2xl rounded-br-sm bg-stone-900 px-4 py-2.5 text-sm text-white">{question}</p>
      </div>
      <div className="flex justify-start">
        <div className="max-w-[85%] rounded-2xl rounded-bl-sm border border-stone-200 bg-stone-50 px-4 py-2.5 text-sm leading-relaxed text-stone-800">
          {answer === undefined ? (
            <span className="flex gap-1 py-1" aria-label="Thinking">
              <span className="dot h-2 w-2 rounded-full bg-stone-400" />
              <span className="dot h-2 w-2 rounded-full bg-stone-400" />
              <span className="dot h-2 w-2 rounded-full bg-stone-400" />
            </span>
          ) : (
            <AnswerText text={answer} />
          )}
        </div>
      </div>
    </div>
  );
}

export default function BookPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = use(params); // Next.js 16: route params arrive as a Promise
  const router = useRouter();

  const [book, setBook] = useState<Book | null>(null);
  const [messages, setMessages] = useState<Message[]>([]);
  const sessionId = useBrowserValue(() => getSessionId(id), ""); // per browser window
  const [question, setQuestion] = useState("");
  const [pending, setPending] = useState<string | null>(null); // question waiting for its answer
  const [error, setError] = useState("");
  const [copied, setCopied] = useState(false);
  const chatEnd = useRef<HTMLDivElement>(null);

  // Fetch book + Q&A history in parallel. setState only runs in the callbacks.
  const load = useCallback(() => {
    Promise.all([getBook(id), getMessages(id)])
      .then(([b, msgs]) => {
        setBook(b);
        setMessages(msgs);
      })
      .catch((err) => {
        logError(err, "loadBook");
        if (err instanceof ApiError && err.status === 404) setError("Book not found.");
        else setError(err instanceof Error ? err.message : "Failed to load book");
      });
  }, [id]);

  useEffect(() => {
    if (!getToken()) {
      router.replace("/login");
      return;
    }
    load();
  }, [id, router, load]);

  // Poll while the book is still being processed.
  useEffect(() => {
    if (book?.status !== "processing") return;
    const t = setTimeout(load, 5000);
    return () => clearTimeout(t);
  }, [book, load]);

  // Split history: this window's session vs. all earlier sessions (grouped).
  const current = messages.filter((m) => m.session_id === sessionId);
  const past = new Map<string, Message[]>();
  for (const m of messages) {
    if (m.session_id === sessionId) continue;
    past.set(m.session_id, [...(past.get(m.session_id) ?? []), m]);
  }

  // Keep the newest message in view.
  useEffect(() => {
    chatEnd.current?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }, [current.length, pending]);

  async function submit(q: string) {
    q = q.trim();
    if (!q || pending) return;
    setError("");
    setPending(q); // show the question immediately + typing dots
    setQuestion("");
    try {
      const msg = await ask(id, q, sessionId);
      setMessages((prev) => [...prev, msg]);
    } catch (err) {
      logError(err, "ask");
      setError(err instanceof Error ? err.message : "Failed to get an answer");
      setQuestion(q); // give the question back so it can be retried
    } finally {
      setPending(null);
    }
  }

  async function copySummary() {
    if (!book?.summary) return;
    await navigator.clipboard.writeText(book.summary);
    setCopied(true);
    setTimeout(() => setCopied(false), 1500);
  }

  const ready = book?.status === "ready";
  const wordCount = book?.summary?.trim().split(/\s+/).length ?? 0;

  return (
    <main className="mx-auto max-w-6xl px-6 py-8">
      <Link href="/" className="inline-flex items-center gap-1.5 text-sm text-stone-500 hover:text-stone-900">
        <Icon d={icons.back} className="h-4 w-4" /> Library
      </Link>

      {error && !book && <div className="mt-6"><Alert>{error}</Alert></div>}

      {!book ? (
        !error && (
          <div className="mt-6 grid grid-cols-1 gap-8 lg:grid-cols-5">
            <div className="h-96 animate-pulse rounded-2xl bg-stone-200/70 lg:col-span-2" />
            <div className="h-[32rem] animate-pulse rounded-2xl bg-stone-200/50 lg:col-span-3" />
          </div>
        )
      ) : (
        <div className="mt-6 grid grid-cols-1 items-start gap-8 lg:grid-cols-5">
          {/* ---------- Left: book + summary ---------- */}
          <section className="rounded-2xl border border-stone-200 bg-white p-6 shadow-sm lg:sticky lg:top-24 lg:col-span-2">
            <div className="flex gap-5">
              <BookCover title={book.title} size="lg" />
              <div className="min-w-0">
                <h1 className="font-serif text-2xl font-semibold leading-tight tracking-tight">{book.title}</h1>
                <div className="mt-3 flex flex-wrap items-center gap-2 text-xs text-stone-500">
                  <StatusBadge status={book.status} />
                  <span>Uploaded {timeAgo(book.created_at)}</span>
                </div>
              </div>
            </div>

            <div className="mt-6 border-t border-stone-100 pt-5">
              <div className="mb-3 flex items-center justify-between">
                <h2 className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-widest text-amber-700">
                  <Icon d={icons.sparkles} className="h-4 w-4" /> 100-word summary
                </h2>
                {book.summary && (
                  <button onClick={copySummary} className="flex items-center gap-1 text-xs text-stone-500 hover:text-stone-900">
                    <Icon d={copied ? icons.check : icons.copy} className="h-4 w-4" />
                    {copied ? "Copied" : "Copy"}
                  </button>
                )}
              </div>

              {book.status === "processing" && (
                <div>
                  <p className="text-sm text-stone-500">Reading the book, building the index and writing the summary. This can take a few minutes…</p>
                  {progressText(book.progress) && (
                    <p className="mt-2 text-sm font-medium text-stone-700">{progressText(book.progress)}</p>
                  )}
                  <div className="mt-4 space-y-2">
                    {["w-full", "w-11/12", "w-full", "w-4/5", "w-2/3"].map((w, i) => (
                      <div key={i} className={`h-3 ${w} animate-pulse rounded bg-stone-100`} />
                    ))}
                  </div>
                </div>
              )}
              {book.status === "failed" && <Alert>{book.error ?? "Processing failed."}</Alert>}
              {book.summary && (
                <>
                  {isTestSummary(book) && (
                    <p className="mb-2 text-xs font-medium text-amber-700">
                      Offline test summary (made without an AI model). It needs to be regenerated.
                    </p>
                  )}
                  <p className="font-serif text-[17px] leading-relaxed text-stone-800">{book.summary}</p>
                  <p className="mt-3 text-xs text-stone-400">{wordCount} words</p>
                </>
              )}
            </div>
          </section>

          {/* ---------- Right: chat + past sessions ---------- */}
          <div className="space-y-6 lg:col-span-3">
            <section className="flex h-[36rem] flex-col rounded-2xl border border-stone-200 bg-white shadow-sm">
              <header className="flex items-center justify-between border-b border-stone-100 px-5 py-4">
                <h2 className="flex items-center gap-2 font-semibold">
                  <Icon d={icons.chat} className="h-5 w-5 text-amber-700" /> Ask the book
                </h2>
                <span className="rounded-full bg-stone-100 px-2.5 py-0.5 font-mono text-[11px] text-stone-500" title={sessionId}>
                  Session: {sessionId.slice(0, 8)}
                </span>
              </header>

              <div className="flex-1 space-y-5 overflow-y-auto px-5 py-5">
                {current.length === 0 && !pending ? (
                  <div className="flex h-full flex-col items-center justify-center text-center">
                    <p className="font-serif text-lg">{ready ? "What would you like to know?" : "Chat opens once the book is ready"}</p>
                    <p className="mt-1 text-sm text-stone-500">Answers come from the book itself, with page references.</p>
                    {ready && (
                      <div className="mt-5 flex flex-wrap justify-center gap-2">
                        {SUGGESTIONS.map((s) => (
                          <button
                            key={s}
                            onClick={() => submit(s)}
                            className="rounded-full border border-stone-200 px-3 py-1.5 text-sm text-stone-600 transition hover:border-amber-300 hover:bg-amber-50 hover:text-amber-900"
                          >
                            {s}
                          </button>
                        ))}
                      </div>
                    )}
                  </div>
                ) : (
                  <>
                    {current.map((m) => <Bubbles key={m.id} question={m.question} answer={m.answer} />)}
                    {pending && <Bubbles question={pending} />}
                  </>
                )}
                <div ref={chatEnd} />
              </div>

              {error && book && <div className="px-5 pb-2"><Alert onClose={() => setError("")}>{error}</Alert></div>}

              <form
                onSubmit={(e) => { e.preventDefault(); submit(question); }}
                className="flex items-center gap-2 border-t border-stone-100 p-3"
              >
                <input
                  value={question}
                  onChange={(e) => setQuestion(e.target.value)}
                  disabled={!ready}
                  placeholder={ready ? "Ask a question about this book…" : "Available once the book is ready"}
                  className="flex-1 rounded-xl border border-stone-200 bg-stone-50 px-4 py-2.5 text-sm outline-none transition focus:border-stone-900 focus:bg-white focus:ring-2 focus:ring-stone-900/10 disabled:cursor-not-allowed"
                />
                <button
                  disabled={!ready || !!pending || !question.trim()}
                  aria-label="Send"
                  className="grid h-10 w-10 place-items-center rounded-xl bg-stone-900 text-white transition hover:bg-stone-800 disabled:opacity-40"
                >
                  <Icon d={icons.send} className="h-5 w-5" />
                </button>
              </form>
            </section>

            {/* Earlier sessions (other windows / earlier visits) */}
            {past.size > 0 && (
              <section>
                <h2 className="mb-3 flex items-center gap-2 text-sm font-semibold text-stone-700">
                  <Icon d={icons.clock} className="h-4 w-4" /> Past sessions
                </h2>
                <div className="space-y-2">
                  {[...past.entries()].map(([sid, msgs]) => (
                    <details key={sid} className="group rounded-xl border border-stone-200 bg-white">
                      <summary className="flex cursor-pointer list-none items-center justify-between px-4 py-3 text-sm">
                        <span className="truncate pr-4 text-stone-700">{msgs[0].question}</span>
                        <span className="shrink-0 text-xs text-stone-400">
                          {msgs.length} Q · {timeAgo(msgs[0].created_at)}
                          <span className="ml-2 inline-block transition group-open:rotate-90">›</span>
                        </span>
                      </summary>
                      <div className="space-y-5 border-t border-stone-100 px-4 py-4">
                        {msgs.map((m) => <Bubbles key={m.id} question={m.question} answer={m.answer} />)}
                      </div>
                    </details>
                  ))}
                </div>
              </section>
            )}
          </div>
        </div>
      )}
    </main>
  );
}
