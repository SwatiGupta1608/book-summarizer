"use client";

import { useState } from "react";
import { useRouter } from "next/navigation";
import { login, signup } from "@/lib/api";
import { Alert, Icon, icons, Spinner } from "../components/ui";

const FEATURES = [
  "Upload entire books as PDF or .doc, even 500+ pages",
  "Get a crisp 100-word summary in minutes",
  "Ask anything, with answers that cite pages",
];

export default function LoginPage() {
  const router = useRouter();
  const [mode, setMode] = useState<"login" | "signup">("login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function onSubmit(e: React.FormEvent) {
    e.preventDefault(); // stop the browser's default full-page form submit
    setError("");
    setBusy(true);
    try {
      await (mode === "login" ? login : signup)(email, password);
      router.push("/");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Something went wrong");
    } finally {
      setBusy(false);
    }
  }

  const tab = (m: typeof mode, label: string) => (
    <button
      type="button"
      onClick={() => { setMode(m); setError(""); }}
      className={`flex-1 rounded-md py-2 text-sm font-medium transition ${
        mode === m ? "bg-white text-stone-900 shadow-sm" : "text-stone-500 hover:text-stone-800"
      }`}
    >
      {label}
    </button>
  );

  return (
    <div className="grid min-h-screen lg:grid-cols-2">
      {/* Left: brand panel (hidden on small screens) */}
      <aside className="relative hidden flex-col justify-between overflow-hidden bg-stone-900 p-12 text-stone-100 lg:flex">
        <div className="flex items-center gap-2.5">
          <span className="grid h-9 w-9 place-items-center rounded-lg bg-amber-300 text-stone-900">
            <Icon d={icons.book} />
          </span>
          <span className="font-serif text-lg font-semibold">Book Summarizer</span>
        </div>
        <div className="relative z-10 max-w-md">
          <h1 className="font-serif text-5xl leading-tight">
            Read less.
            <br />
            <span className="text-amber-300">Understand more.</span>
          </h1>
          <ul className="mt-8 space-y-3">
            {FEATURES.map((f) => (
              <li key={f} className="flex items-start gap-3 text-stone-300">
                <span className="mt-0.5 grid h-5 w-5 shrink-0 place-items-center rounded-full bg-amber-300/15 text-amber-300">
                  <Icon d={icons.check} className="h-3.5 w-3.5" />
                </span>
                {f}
              </li>
            ))}
          </ul>
        </div>
        <p className="text-xs text-stone-500">Powered by retrieval-augmented AI agents.</p>
        {/* decorative glow */}
        <div className="pointer-events-none absolute -right-32 -top-32 h-96 w-96 rounded-full bg-amber-400/10 blur-3xl" />
      </aside>

      {/* Right: form */}
      <main className="flex items-center justify-center p-6">
        <div className="w-full max-w-sm">
          <h2 className="font-serif text-3xl font-semibold tracking-tight">
            {mode === "login" ? "Welcome back" : "Create your account"}
          </h2>
          <p className="mt-1 text-sm text-stone-500">
            {mode === "login" ? "Log in to see your library." : "Start building your library."}
          </p>

          <div className="mt-6 flex rounded-lg bg-stone-200/70 p-1">
            {tab("login", "Log in")}
            {tab("signup", "Sign up")}
          </div>

          <form onSubmit={onSubmit} className="mt-6 space-y-4">
            <label className="block">
              <span className="text-sm font-medium text-stone-700">Email</span>
              <input
                type="email"
                required
                autoComplete="email"
                placeholder="you@example.com"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                className="mt-1 w-full rounded-lg border border-stone-300 bg-white px-3 py-2.5 outline-none transition focus:border-stone-900 focus:ring-2 focus:ring-stone-900/10"
              />
            </label>
            <label className="block">
              <span className="text-sm font-medium text-stone-700">Password</span>
              <input
                type="password"
                required
                minLength={6}
                autoComplete={mode === "login" ? "current-password" : "new-password"}
                placeholder="At least 6 characters"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                className="mt-1 w-full rounded-lg border border-stone-300 bg-white px-3 py-2.5 outline-none transition focus:border-stone-900 focus:ring-2 focus:ring-stone-900/10"
              />
            </label>

            {error && <Alert>{error}</Alert>}

            <button
              disabled={busy}
              className="flex w-full items-center justify-center gap-2 rounded-lg bg-stone-900 py-2.5 font-medium text-white transition hover:bg-stone-800 disabled:opacity-60"
            >
              {busy && <Spinner />}
              {mode === "login" ? "Log in" : "Create account"}
            </button>
          </form>
        </div>
      </main>
    </div>
  );
}
