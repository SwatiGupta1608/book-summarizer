// The ONLY place the frontend talks to the backend.
// Every page calls these functions; none of them calls fetch() directly.

import { mockFetch } from "./mock";
import type { AuthResponse, Book, Message } from "./types";

const BASE = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000/api";
const USE_MOCK = process.env.NEXT_PUBLIC_USE_MOCK === "true";

// An error that remembers the HTTP status, so pages can react to e.g. 409.
export class ApiError extends Error {
  constructor(public status: number, message: string, public requestId: string | null = null) {
    super(message);
  }
}

// ---------- token storage ----------
export const getToken = () => localStorage.getItem("token");
export const getEmail = () => localStorage.getItem("email");

export function logout() {
  localStorage.removeItem("token");
  localStorage.removeItem("email");
  // Full page load on purpose: wipes all in-memory state of the old user.
  // eslint-disable-next-line @next/next/no-location-assign-relative-destination
  window.location.href = "/login";
}

// ---------- core request helper ----------
async function request<T>(method: string, path: string, body?: unknown): Promise<T | null> {
  const token = getToken();
  const headers: Record<string, string> = {};
  if (token) headers.Authorization = `Bearer ${token}`;

  let payload: BodyInit | undefined;
  if (body instanceof FormData) {
    payload = body; // browser sets the multipart Content-Type + boundary itself
  } else if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    payload = JSON.stringify(body);
  }

  const init: RequestInit = { method, headers, body: payload };
  const res = USE_MOCK ? await mockFetch(path, init) : await fetch(BASE + path, init);

  // Token expired/invalid -> back to login. (A 401 on the login form itself
  // has no token yet, so it falls through and is shown as an error message.)
  if (res.status === 401 && token) {
    logout();
    throw new ApiError(401, "Session expired, please log in again");
  }

  if (res.status === 204) return null; // No Content

  const data = await res.json().catch(() => null);
  if (!res.ok) {
    // FastAPI errors look like {"detail": "..."}
    const message = typeof data?.detail === "string" ? data.detail : `Request failed (${res.status})`;
    // X-Request-ID lets you find this exact request in the backend logs.
    throw new ApiError(res.status, message, res.headers.get("X-Request-ID"));
  }
  return data as T;
}

// ---------- frontend observability ----------
// Fire-and-forget: send an error to the backend log. Never throws.
export function logError(error: unknown, context: string) {
  console.error(`[${context}]`, error);
  let message = error instanceof Error ? error.message : String(error);
  if (error instanceof ApiError && error.requestId) message += ` (request ${error.requestId})`;
  request("POST", "/logs", { context, message, url: window.location.pathname }).catch(() => {});
}

// ---------- auth ----------
async function storeAuth(p: Promise<AuthResponse | null>) {
  const auth = (await p)!;
  localStorage.setItem("token", auth.access_token);
  localStorage.setItem("email", auth.email);
}
export const signup = (email: string, password: string) =>
  storeAuth(request<AuthResponse>("POST", "/auth/signup", { email, password }));
export const login = (email: string, password: string) =>
  storeAuth(request<AuthResponse>("POST", "/auth/login", { email, password }));

// ---------- books ----------
export const listBooks = async () => (await request<Book[]>("GET", "/books")) ?? [];
export const getBook = async (id: string) => (await request<Book>("GET", `/books/${id}`))!;
export const deleteBook = (id: string) => request<null>("DELETE", `/books/${id}`);

export async function uploadBook(file: File) {
  const form = new FormData();
  form.append("file", file);
  return (await request<Book>("POST", "/books", form))!;
}

// ---------- Q&A ----------
export const ask = async (bookId: string, question: string, sessionId: string) =>
  (await request<Message>("POST", `/books/${bookId}/ask`, { question, session_id: sessionId }))!;
export const getMessages = async (bookId: string) =>
  (await request<Message[]>("GET", `/books/${bookId}/messages`)) ?? [];
