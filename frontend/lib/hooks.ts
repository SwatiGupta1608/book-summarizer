import { useSyncExternalStore } from "react";

// Read a value that only exists in the browser (localStorage / sessionStorage).
// Returns `onServer` during server rendering, the real value in the browser,
// without the extra render that "useEffect + setState" would cause.
const noSubscribe = () => () => {}; // these values don't change while a page is open
export function useBrowserValue<T>(get: () => T, onServer: T): T {
  return useSyncExternalStore(noSubscribe, get, () => onServer);
}
