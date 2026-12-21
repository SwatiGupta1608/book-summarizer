// Shapes of the JSON the backend returns. Must match the FastAPI response models.

export type BookStatus = "processing" | "ready" | "failed";

export interface Book {
  id: string;
  title: string;
  status: BookStatus;
  summary: string | null; // null until status === "ready"
  error: string | null; // set when status === "failed"
  created_at: string; // ISO timestamp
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
