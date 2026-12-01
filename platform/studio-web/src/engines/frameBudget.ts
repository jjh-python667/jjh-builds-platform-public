type Work = () => void;

/** Run cooperative tasks in the remaining part of each animation frame. */
export function frameBudget(milliseconds = 16) {
  const pending = new Map<string, Work>();
  let frame = 0;
  const drain = () => {
    frame = 0;
    const start = performance.now();
    for (const [key, work] of pending) {
      pending.delete(key);
      work();
      if (performance.now() - start >= milliseconds) break;
    }
    if (pending.size && !frame) frame = requestAnimationFrame(drain);
  };
  return {
    schedule(key: string, work: Work) {
      pending.set(key, work);
      if (!frame) frame = requestAnimationFrame(drain);
    },
    cancel(key: string) {
      pending.delete(key);
      if (!pending.size && frame) {
        cancelAnimationFrame(frame);
        frame = 0;
      }
    },
  };
}
