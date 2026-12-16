"use strict";
// Normalized page geometry shared by mouse/touch movement and resizing.
const RegionGeometry = (() => {
  const minSize = .005;
  const clamp = (v, low, high) => Math.max(low, Math.min(high, v));
  const rounded = box => box.map(v => Math.round(v * 1e6) / 1e6);
  function move(box, dx, dy) {
    dx = clamp(dx, -box[0], 1 - box[2]);
    dy = clamp(dy, -box[1], 1 - box[3]);
    return rounded([box[0]+dx, box[1]+dy, box[2]+dx, box[3]+dy]);
  }
  function resize(box, dx, dy, edge) {
    const next = [...box];
    if (edge.includes("w")) next[0] = clamp(box[0]+dx, 0, box[2]-minSize);
    if (edge.includes("e")) next[2] = clamp(box[2]+dx, box[0]+minSize, 1);
    if (edge.includes("n")) next[1] = clamp(box[1]+dy, 0, box[3]-minSize);
    if (edge.includes("s")) next[3] = clamp(box[3]+dy, box[1]+minSize, 1);
    return rounded(next);
  }
  function draw(start, end) {
    return rounded([Math.min(start[0],end[0]),Math.min(start[1],end[1]),
      Math.max(start[0],end[0]),Math.max(start[1],end[1])].map(v => clamp(v,0,1)));
  }
  return {move, resize, draw, minSize};
})();
if (typeof module !== "undefined") module.exports = RegionGeometry;
