// Shapes of the JSON the backend returns. Must match the FastAPI response models.

export type BookStatus = "processing" | "ready" | "failed";

export interface Book {
  id: string;
  title: string;
  status: BookStatus;
  summary: string | null; // null until status === "ready"
  error: string | null; // set when status === "failed"
  created_at: string; // ISO timestamp
  progress?: Progress | null; // while processing: current stage
  summary_model?: string | null; // "fake-chat" = offline test summary, not a real one
}

export interface Progress {
  stage: string;
  message: string;
  done: number | null;
  total: number | null;
}

// Human-readable progress line, e.g. "Summarizing sections (3 of 12)".
export function progressText(p: Progress | null | undefined): string | null {
  if (!p) return null;
  return p.total ? `${p.message} (${Math.min((p.done ?? 0) + 1, p.total)} of ${p.total})` : p.message;
}

// Summaries written by the offline fake provider are placeholders, not model output.
export function isTestSummary(b: Book): boolean {
  return !!b.summary_model && b.summary_model.startsWith("fake-");
}

export interface Message {
  id: string;
  session_id: string; // which browser window asked it
  question: string;
  answer: string;
  created_at: string;
}

export interface AuthResponse {
  access_token: string;
  email: string;
}
