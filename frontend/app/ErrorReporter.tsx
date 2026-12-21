"use client";

// Catches errors nobody handled (uncaught exceptions + rejected promises)
// anywhere in the app and ships them to the backend's /logs endpoint.

import { useEffect } from "react";
import { logError } from "@/lib/api";

export default function ErrorReporter() {
  useEffect(() => {
    const onError = (e: ErrorEvent) => logError(e.error ?? e.message, "window.onerror");
    const onRejection = (e: PromiseRejectionEvent) => logError(e.reason, "unhandledrejection");
    window.addEventListener("error", onError);
    window.addEventListener("unhandledrejection", onRejection);
    return () => {
      window.removeEventListener("error", onError);
      window.removeEventListener("unhandledrejection", onRejection);
    };
  }, []);
  return null;
}
