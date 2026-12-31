// Substring match, prefix first, not fuzzy: fuzzy offered a long unrelated tag and Enter took it.
// No match shows no list, so Enter is a new line.
export function narrow<T>(items: T[], typed: string, name: (item: T) => string): T[] {
  const key = (s: string) => s.toLowerCase().replace(/\s+/g, "");
  const q = key(typed);
  if (!q) return items;
  const starts: T[] = [], holds: T[] = [];
  for (const item of items) {
    const n = key(name(item));
    if (n.startsWith(q)) starts.push(item);
    else if (n.includes(q)) holds.push(item);
  }
  return [...starts, ...holds];
}
