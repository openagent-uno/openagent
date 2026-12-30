import type { ReactNode } from 'react';
import { Grid } from '../TileGrid';

export const CONNECTOR_TILE_MIN_WIDTH = 280;
export const CONNECTOR_TILE_MAX_COLS = 6;

/** The shared tile grid with the denser proportions of connector tiles. */
export default function MarketplaceGrid({ cols, children }: { cols: number; children: ReactNode }) {
  return <Grid cols={cols} minWidth={CONNECTOR_TILE_MIN_WIDTH} maxCols={CONNECTOR_TILE_MAX_COLS}>{children}</Grid>;
}
