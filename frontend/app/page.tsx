"use client";

// Library page = the user's history of uploaded books.

import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { deleteBook, getToken, listBooks, logError, uploadBook } from "@/lib/api";
import { isTestSummary, progressText, type Book } from "@/lib/types";
import { Alert, BookCover, Icon, icons, Spinner, StatusBadge, timeAgo } from "./components/ui";

const ALLOWED = /\.(pdf|doc)$/i; // PDF and legacy Word 97-2003 .doc (not .docx)
const MAX_BYTES = 50 * 1024 * 1024;

function BookCard({ book, onDelete }: { book: Book; onDelete: (b: Book) => void }) {
  return (
    <li className="group relative flex gap-4 rounded-xl border border-stone-200 bg-white p-4 shadow-sm transition hover:-translate-y-0.5 hover:border-stone-300 hover:shadow-md">
      {/* The whole card is clickable via this overlay link; Delete sits above it. */}
      <Link href={`/books/${book.id}`} className="absolute inset-0 rounded-xl" aria-label={`Open ${book.title}`} />
      <BookCover title={book.title} />
      <div className="min-w-0 flex-1">
        <div className="flex items-start justify-between gap-2">
          <h3 className="truncate font-serif text-lg font-semibold leading-snug">{book.title}</h3>
          <button
            onClick={() => onDelete(book)}
            aria-label={`Delete ${book.title}`}
            className="relative z-10 rounded-md p-1 text-stone-400 transition hover:bg-red-50 hover:text-red-600 focus:opacity-100 group-hover:opacity-100 sm:opacity-0"
          >
            <Icon d={icons.trash} className="h-4 w-4" />
          </button>
        </div>
        <div className="mt-1 flex items-center gap-2 text-xs text-stone-500">
          <StatusBadge status={book.status} />
          <span>· {timeAgo(book.created_at)}</span>
        </div>
        {book.status === "ready" && book.summary && (
          <p className="mt-2 line-clamp-2 text-sm text-stone-600">
            {isTestSummary(book) && <span className="mr-1 font-medium text-amber-700">[Offline test summary]</span>}
            {book.summary}
          </p>
        )}
        {book.status === "processing" && (
          <div className="mt-3 space-y-1.5">
            {progressText(book.progress) && <p className="text-xs text-stone-500">{progressText(book.progress)}</p>}
            <div className="h-2 w-full animate-pulse rounded bg-stone-100" />
            <div className="h-2 w-2/3 animate-pulse rounded bg-stone-100" />
          </div>
        )}
        {book.status === "failed" && <p className="mt-2 text-sm text-red-600">{book.error}</p>}
      </div>
    </li>
  );
}

function SkeletonCard() {
  return (
    <li className="flex gap-4 rounded-xl border border-stone-200 bg-white p-4">
      <div className="h-20 w-14 animate-pulse rounded bg-stone-200" />
      <div className="flex-1 space-y-2">
        <div className="h-4 w-1/2 animate-pulse rounded bg-stone-200" />
        <div className="h-3 w-1/4 animate-pulse rounded bg-stone-100" />
        <div className="h-3 w-full animate-pulse rounded bg-stone-100" />
      </div>
    </li>
  );
}

export default function LibraryPage() {
  const router = useRouter();
  const [books, setBooks] = useState<Book[] | null>(null); // null = still loading
  const [uploading, setUploading] = useState(false);
  const [dragging, setDragging] = useState(false);
  const [error, setError] = useState("");

  // Fetch the library. setState only runs in the .then/.catch callbacks,
  // i.e. after the network call finishes (never synchronously).
  const refresh = useCallback(() => {
    listBooks()
      .then(setBooks)
      .catch((err) => {
        logError(err, "listBooks");
        setError(err instanceof Error ? err.message : "Failed to load books");
      });
  }, []);

  // On first render: no token -> go to login, otherwise load the library.
  useEffect(() => {
    if (!getToken()) {
      router.replace("/login");
      return;
    }
    refresh();
  }, [router, refresh]);

  // While any book is still processing, re-fetch every 5 s.
  useEffect(() => {
    if (!books?.some((b) => b.status === "processing")) return;
    const t = setTimeout(refresh, 5000);
    return () => clearTimeout(t); // cancel if books change or page unmounts
  }, [books, refresh]);

  // Shared by the file picker and drag-and-drop.
  async function handleFile(file: File) {
    setError("");
    // Quick checks in the browser; the backend checks again (415 / 413).
    if (/\.docx$/i.test(file.name))
      return setError(".docx isn't supported yet. Please save it as PDF or Word 97-2003 (.doc).");
    if (!ALLOWED.test(file.name)) return setError("Only PDF and Word 97-2003 (.doc) files are supported.");
    if (file.size > MAX_BYTES) return setError("File is larger than 50 MB.");

    setUploading(true);
    try {
      const book = await uploadBook(file);
      setBooks((prev) => [book, ...(prev ?? [])]);
    } catch (err) {
      logError(err, "uploadBook");
      setError(err instanceof Error ? err.message : "Upload failed");
    } finally {
      setUploading(false);
    }
  }

  function onPick(e: React.ChangeEvent<HTMLInputElement>) {
    const file = e.target.files?.[0];
    e.target.value = ""; // allow picking the same file again
    if (file) handleFile(file);
  }

  function onDrop(e: React.DragEvent) {
    e.preventDefault(); // otherwise the browser opens the file in the tab
    setDragging(false);
    const file = e.dataTransfer.files[0];
    if (file && !uploading) handleFile(file);
  }

  async function onDelete(book: Book) {
    if (!confirm(`Delete "${book.title}"? This also removes its Q&A history.`)) return;
    try {
      await deleteBook(book.id);
      setBooks((prev) => prev!.filter((b) => b.id !== book.id));
    } catch (err) {
      logError(err, "deleteBook");
      setError(err instanceof Error ? err.message : "Delete failed");
    }
  }

  const readyCount = books?.filter((b) => b.status === "ready").length ?? 0;

  return (
    <main className="mx-auto max-w-6xl space-y-8 px-6 py-10">
      <div>
        <p className="text-xs font-semibold uppercase tracking-widest text-amber-700">Your library</p>
        <h1 className="mt-1 font-serif text-4xl font-semibold tracking-tight">Books you&apos;ve summarized</h1>
        {books && books.length > 0 && (
          <p className="mt-2 text-sm text-stone-500">
            {books.length} book{books.length === 1 ? "" : "s"} · {readyCount} ready to explore
          </p>
        )}
      </div>

      {/* Upload drop zone */}
      <label
        onDragOver={(e) => { e.preventDefault(); setDragging(true); }}
        onDragLeave={() => setDragging(false)}
        onDrop={onDrop}
        className={`flex cursor-pointer flex-col items-center justify-center gap-3 rounded-2xl border-2 border-dashed px-6 py-10 text-center transition ${
          dragging ? "border-amber-500 bg-amber-50" : "border-stone-300 bg-white hover:border-stone-400 hover:bg-stone-50"
        } ${uploading ? "pointer-events-none opacity-70" : ""}`}
      >
        <input type="file" accept=".pdf,.doc,application/pdf,application/msword" onChange={onPick} disabled={uploading} className="hidden" />
        <span className="grid h-12 w-12 place-items-center rounded-full bg-stone-900 text-amber-300">
          {uploading ? <Spinner className="h-5 w-5" /> : <Icon d={icons.upload} className="h-6 w-6" />}
        </span>
        <div>
          <p className="font-medium">
            {uploading ? "Uploading…" : dragging ? "Drop it here" : (
              <>Drop a book here, or <span className="text-amber-700 underline underline-offset-2">browse</span></>
            )}
          </p>
          <p className="mt-1 text-sm text-stone-500">PDF or Word 97–2003 (.doc) with selectable text · up to 50 MB</p>
        </div>
      </label>

      {error && <Alert onClose={() => setError("")}>{error}</Alert>}

      {books === null ? (
        <ul className="grid gap-4 sm:grid-cols-2">
          {[0, 1, 2, 3].map((i) => <SkeletonCard key={i} />)}
        </ul>
      ) : books.length === 0 ? (
        <div className="rounded-2xl border border-stone-200 bg-white px-6 py-16 text-center">
          <span className="mx-auto grid h-14 w-14 place-items-center rounded-full bg-amber-50 text-amber-700">
            <Icon d={icons.book} className="h-7 w-7" />
          </span>
          <h2 className="mt-4 font-serif text-xl font-semibold">No books yet</h2>
          <p className="mt-1 text-sm text-stone-500">Upload your first book above to get a 100-word summary.</p>
        </div>
      ) : (
        <ul className="grid gap-4 sm:grid-cols-2">
          {books.map((b) => <BookCard key={b.id} book={b} onDelete={onDelete} />)}
        </ul>
      )}
    </main>
  );
}
