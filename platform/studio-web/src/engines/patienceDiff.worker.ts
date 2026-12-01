import { patienceDiff } from "./patienceDiff";
import type { DiffRow } from "./patienceDiff";

self.onmessage = (event: MessageEvent<[before: string, after: string]>) => {
  const stream = patienceDiff(...event.data);
  function slice() {
    const rows: DiffRow[] = [];
    const start = performance.now();
    while (rows.length < 256 && performance.now() - start < 16) {
      const next = stream.next();
      if (next.done) {
        self.postMessage({ rows, done: true });
        return;
      }
      rows.push(next.value);
    }
    self.postMessage({ rows, done: false });
    setTimeout(slice, 0);
  }
  slice();
};
