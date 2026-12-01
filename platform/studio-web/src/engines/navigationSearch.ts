type SearchEntry = { id: string; label: string; terms: string };
type Use = { count: number; last: number };

function fuzzy(source: string, term: string) {
  let index = 0;
  let score = 0;
  let streak = 0;
  for (let i = 0; i < source.length && index < term.length; i++) {
    if (source[i] !== term[index]) {
      streak = 0;
      continue;
    }
    score += 8 + 4 * streak++ + (i === 0 || /\s/.test(source[i - 1]) ? 12 : 0);
    index++;
  }
  return index === term.length ? score - (source.length - term.length) * 0.05 : -Infinity;
}

function recent(): Record<string, Use> {
  try { return JSON.parse(localStorage.getItem("apex-navigation-use") || "{}") ?? {}; }
  catch { return {}; }
}

export function recordNavigation(id: string) {
  const entries = recent();
  entries[id] = { count: (entries[id]?.count ?? 0) + 1, last: Date.now() };
  localStorage.setItem("apex-navigation-use", JSON.stringify(entries));
}

export function rankNavigation<T extends SearchEntry>(entries: readonly T[], query: string) {
  const terms = query.toLowerCase().trim().split(/\s+/).filter(Boolean);
  const used = recent();
  return entries.map(entry => {
    const keys = [entry.label, ...entry.terms.split(" ")].map(key => key.toLowerCase());
    const match = terms.reduce((sum, term) => sum + Math.max(...keys.map(key => fuzzy(key, term))), 0);
    const use = used[entry.id];
    const frecency = use ? 4 * Math.log1p(use.count) / (1 + Math.max(0, Date.now() - use.last) / 604800000) : 0;
    return { entry, score: match + Math.min(frecency, 8) };
  }).filter(row => Number.isFinite(row.score)).sort((a, b) => b.score - a.score).map(row => row.entry);
}
