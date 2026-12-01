# Radar frame

Project a stored radar snapshot into a fixed `0 0 320 320` SVG view box. The projection keeps an activated axis in place when it needs rechecking and lists pending axes separately. An unmatched comparison axis produces `null` so the renderer can leave a gap.

Unzip the module and run `node --test radar-frame.test.mjs` with Node.js 22.18 or later. Node.js runs the tests with its built-in [TypeScript support](https://nodejs.org/api/typescript.html).

```typescript
import { projectRadar } from "./radar-frame.ts";

const frame = projectRadar({
  rubric_version: 2,
  axes: [
    { id: "quality", label: "Quality", score: 80 },
    { id: "reliability", label: "Reliability", score: 72 },
    { id: "delivery", label: "Delivery", score: 90 },
  ],
});

console.log(frame.viewBox, frame.drawn.map(axis => axis.score));
```

The module consumes snapshots supplied by the caller. The application owns scoring and evidence collection.
