/**
 * CSS grid tracks for a tile dashboard: as many equal columns of at least
 * `minimum` pixels as fit, never more than `count`.
 *
 * A browser resolves this before its first frame. Counting columns from a
 * measured width instead draws one wide column first and the real ones after.
 * The tenth of a pixel keeps a rounded `count`-column width from losing one.
 */
export function tileTracks(count: number, minimum: number, gap: number): string {
  const widest = `(100% - ${gap * (count - 1)}px) / ${count} - 0.1px`;
  return `repeat(auto-fill, minmax(min(100%, max(${minimum}px, ${widest})), 1fr))`;
}
