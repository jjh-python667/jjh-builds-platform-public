export type Sample = { x: number; y: number };

export function lttb<T extends Sample>(points: readonly T[], threshold: number): readonly T[] {
  threshold = Math.max(3, Math.floor(threshold));
  if (threshold >= points.length) return points;
  const result = [points[0]];
  const width = (points.length - 2) / (threshold - 2);
  let previous = points[0];
  for (let bucket = 0; bucket < threshold - 2; bucket++) {
    const start = Math.floor(bucket * width) + 1;
    const end = Math.floor((bucket + 1) * width) + 1;
    const nextEnd = Math.min(points.length, Math.floor((bucket + 2) * width) + 1);
    let meanX = 0;
    let meanY = 0;
    for (let i = end; i < nextEnd; i++) {
      meanX += points[i].x;
      meanY += points[i].y;
    }
    meanX /= nextEnd - end;
    meanY /= nextEnd - end;
    let candidate = points[start];
    let area = -1;
    for (let i = start; i < end; i++) {
      const p = points[i];
      const triangle = Math.abs((previous.x - meanX) * (p.y - previous.y) -
        (previous.x - p.x) * (meanY - previous.y));
      if (triangle > area) {
        area = triangle;
        candidate = p;
      }
    }
    result.push(candidate);
    previous = candidate;
  }
  result.push(points[points.length - 1]);
  return result;
}
