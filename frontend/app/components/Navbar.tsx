"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { getEmail, logout } from "@/lib/api";
import { useBrowserValue } from "@/lib/hooks";
import { Icon, icons } from "./ui";

export default function Navbar() {
  const pathname = usePathname();
  const email = useBrowserValue(getEmail, null);
  if (pathname === "/login") return null; // login page has its own full-screen layout

  return (
    <header className="sticky top-0 z-20 border-b border-stone-200 bg-stone-50/80 backdrop-blur">
      <div className="mx-auto flex h-16 max-w-6xl items-center justify-between px-6">
        <Link href="/" className="flex items-center gap-2.5">
          <span className="grid h-9 w-9 place-items-center rounded-lg bg-stone-900 text-amber-300">
            <Icon d={icons.book} />
          </span>
          <span className="font-serif text-lg font-semibold tracking-tight">Book Summarizer</span>
        </Link>

        {email && (
          <div className="flex items-center gap-3">
            <span className="hidden text-sm text-stone-500 sm:inline">{email}</span>
            <span className="grid h-8 w-8 place-items-center rounded-full bg-amber-100 text-sm font-semibold uppercase text-amber-800">
              {email[0]}
            </span>
            <button
              onClick={logout}
              aria-label="Log out"
              className="flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-sm text-stone-600 hover:bg-stone-200/60 hover:text-stone-900"
            >
              <Icon d={icons.logout} className="h-4 w-4" />
              <span className="hidden sm:inline">Log out</span>
            </button>
          </div>
        )}
      </div>
    </header>
  );
}
