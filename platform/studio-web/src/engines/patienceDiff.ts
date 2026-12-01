export type DiffRow = { kind: "context" | "removed" | "added"; text: string };
type Pair = [number, number];

function unique(lines: string[], from: number, to: number) {
  const index = new Map<string, number>();
  for (let i = from; i < to; i++) index.set(lines[i], index.has(lines[i]) ? -1 : i);
  return index;
}

function anchors(before: string[], after: string[], a: number, b: number, c: number, d: number): Pair[] {
  const old = unique(before, a, b);
  const fresh = unique(after, c, d);
  const pairs: Pair[] = [];
  for (const [line, left] of old) {
    const right = fresh.get(line) ?? -1;
    if (left >= 0 && right >= 0) pairs.push([left, right]);
  }
  const tails: number[] = [];
  const prev: number[] = [];
  for (let i = 0; i < pairs.length; i++) {
    let low = 0, high = tails.length;
    while (low < high) {
      const mid = (low + high) >>> 1;
      if (pairs[tails[mid]][1] < pairs[i][1]) low = mid + 1;
      else high = mid;
    }
    prev[i] = low ? tails[low - 1] : -1;
    tails[low] = i;
  }
  const result: Pair[] = [];
  for (let i = tails.at(-1) ?? -1; i >= 0; i = prev[i]) result.push(pairs[i]);
  return result.reverse();
}

export function* patienceDiff(oldText: string, newText: string): Generator<DiffRow> {
  const before = oldText.split("\n");
  const after = newText.split("\n");
  function* compare(a: number, b: number, c: number, d: number, depth: number): Generator<DiffRow> {
    while (a < b && c < d && before[a] === after[c]) {
      yield { kind: "context", text: before[a++] };
      c++;
    }
    const end = b;
    while (a < b && c < d && before[b - 1] === after[d - 1]) { b--; d--; }
    const shared = a < b && c < d && depth < 32 ? anchors(before, after, a, b, c, d) : [];
    if (shared.length) {
      for (const [left, right] of shared) {
        yield* compare(a, left, c, right, depth + 1);
        yield { kind: "context", text: before[left] };
        a = left + 1;
        c = right + 1;
      }
      yield* compare(a, b, c, d, depth + 1);
    } else {
      for (; a < b; a++) yield { kind: "removed", text: before[a] };
      for (; c < d; c++) yield { kind: "added", text: after[c] };
    }
    for (; b < end; b++) yield { kind: "context", text: before[b] };
  }
  yield* compare(0, before.length, 0, after.length, 0);
}
