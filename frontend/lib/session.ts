// Per-browser-window session id.
// sessionStorage is scoped to ONE tab/window: a new window starts empty,
// so it gets a fresh id. Reloading the same tab keeps the same id.

export function getSessionId(bookId: string): string {
  const key = `session:${bookId}`;
  let id = sessionStorage.getItem(key);
  if (!id) {
    id = crypto.randomUUID();
    sessionStorage.setItem(key, id);
  }
  return id;
}
