import { expect, test } from "vitest";
import { lttb } from "../../src/engines/lttb";
import { patienceDiff } from "../../src/engines/patienceDiff";

test("LTTB keeps endpoints and an isolated spike", () => {
  const rows = Array.from({ length: 1000 }, (_, x) => ({ x, y: x === 401 ? 90 : 10 }));
  const reduced = lttb(rows, 64);
  expect(reduced).toHaveLength(64);
  expect([reduced[0], reduced.at(-1)]).toEqual([rows[0], rows.at(-1)]);
  expect(reduced).toContain(rows[401]);
});

test("Patience anchors preserve both versions after a repeated-line edit", () => {
  const before = "header\nrepeat\nalpha\nrepeat\nfooter";
  const after = "header\nrepeat\nalpha\nreplacement\nfooter\nextra";
  const rows = [...patienceDiff(before, after)];
  expect(rows.filter(row => row.kind !== "added").map(row => row.text).join("\n")).toBe(before);
  expect(rows.filter(row => row.kind !== "removed").map(row => row.text).join("\n")).toBe(after);
  expect(rows.filter(row => row.kind === "context").map(row => row.text)).toContain("alpha");
});
