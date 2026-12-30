import type { Server } from 'node:http';
import type Store from 'electron-store';
import { openDesktopStore } from './desktop-store';

export type WindowTheme = 'light' | 'dark';

/** The `bg` of each palette in `universal/theme.ts`: what a window shows until
 *  its page paints. */
export const WINDOW_BACKGROUND: Record<WindowTheme, string> = { dark: '#050810', light: '#F3F6FB' };

export function isWindowTheme(value: unknown): value is WindowTheme {
  return value === 'light' || value === 'dark';
}

/** What the main process must know before the page can tell it. */
export class WindowPreferences {
  private readonly store: Store<{ theme?: WindowTheme; rendererPort?: number }>;

  constructor(directory?: string) {
    this.store = openDesktopStore({ name: 'openagent-window', ...(directory ? { cwd: directory } : {}) });
  }

  get theme(): WindowTheme {
    const value: unknown = this.store.get('theme');
    return isWindowTheme(value) ? value : 'dark';
  }

  set theme(value: WindowTheme) {
    if (this.store.get('theme') !== value) this.store.set('theme', value);
  }

  get rendererPort(): number | null {
    const value: unknown = this.store.get('rendererPort');
    return typeof value === 'number' && Number.isInteger(value) && value >= 1024 && value <= 65535 ? value : null;
  }

  set rendererPort(value: number | null) {
    if (value !== null) this.store.set('rendererPort', value);
  }
}

/**
 * Listen on loopback, on `preferred` when it is free and on any port otherwise.
 *
 * The port is part of the page's origin, and the browser keeps `localStorage`
 * per origin: with a new port on every start, the theme, panel widths and voice
 * settings silently returned to their defaults each time.
 */
export async function listenOnLoopback(server: Server, preferred: number | null): Promise<number> {
  const listen = (port: number) => new Promise<number>((resolve, reject) => {
    const failed = (error: Error) => { server.off('listening', ready); reject(error); };
    const ready = () => {
      server.off('error', failed);
      const address = server.address();
      resolve(typeof address === 'object' && address ? address.port : 0);
    };
    server.once('error', failed);
    server.once('listening', ready);
    server.listen(port, '127.0.0.1');
  });
  if (preferred !== null) {
    try {
      return await listen(preferred);
    } catch (error) {
      // Taken by another program, or reserved by the system on Windows.
      const code = (error as NodeJS.ErrnoException).code;
      if (code !== 'EADDRINUSE' && code !== 'EACCES') throw error;
    }
  }
  return listen(0);
}
