/**
 * To measure the other colour mode, flip the body class, read and flip back synchronously, so
 * nothing paints in between. A nested `.theme-dark` wrapper doesn't work.
 */

/** Runs `read` with the body in its other colour mode, then puts the class back. Undefined without a mode class. */
export function inOtherMode<T>(body: { classList: DOMTokenList }, read: () => T): T | undefined {
  const list = body.classList;
  const from = list.contains("theme-dark") ? "theme-dark" : list.contains("theme-light") ? "theme-light" : "";
  if (!from) return undefined;
  const to = from === "theme-dark" ? "theme-light" : "theme-dark";
  // replace() keeps the class's place, so the body's class attribute reads exactly as before once it is back.
  list.replace(from, to);
  try {
    return read();
  } finally {
    list.replace(to, from);
  }
}

/** What the body-change observer compares: a flip that ends where it began is not a change worth a sync. */
export function bodySignature(body: { className: string; getAttribute(name: string): string | null }): string {
  return `${body.className}\n${body.getAttribute("style") ?? ""}`;
}
