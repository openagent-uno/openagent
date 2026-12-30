import assert from 'node:assert/strict';
import test from 'node:test';
import { tileTracks } from '../tile-tracks.ts';

/** Resolve the generated track list the way a browser does. */
function columns(tracks, width, gap) {
  const [, minimum, reserved, count] = /^repeat\(auto-fill, minmax\(min\(100%, max\((\d+)px, \(100% - (\d+)px\) \/ (\d+) - 0\.1px\)\), 1fr\)\)$/.exec(tracks);
  const track = Math.min(width, Math.max(Number(minimum), (width - reserved) / count - 0.1));
  return Math.max(1, Math.floor((width + gap) / (track + gap)));
}

test('tracks give the same columns as the measured layout, at every width', () => {
  for (const [count, minimum, gap] of [[4, 300, 14], [6, 280, 14], [3, 300, 14], [2, 300, 14]]) {
    const tracks = tileTracks(count, minimum, gap);
    for (let width = 200; width <= 3000; width += 1) {
      const measured = Math.max(1, Math.min(count, Math.floor((width + gap) / (minimum + gap))));
      assert.equal(columns(tracks, width, gap), measured, `${count} columns of ${minimum} in ${width}`);
    }
  }
});
