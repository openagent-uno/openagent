import * as fs from 'node:fs';
import * as path from 'node:path';
import { app } from 'electron';
import Store from 'electron-store';

/**
 * Open a settings file without letting a damaged one block the application.
 *
 * electron-store throws while constructing a store whose JSON is truncated or
 * otherwise unreadable. Its own `clearInvalidConfig` would overwrite the file;
 * keep the damaged copy next to the new one instead, so nothing is lost
 * silently. `onDamaged` lets a store choose safe values when defaults are not.
 * Any other failure (permissions, full disk) still propagates.
 */
export function openDesktopStore<T extends Record<string, any>>(
  options: Store.Options<T> & { name: string },
  onDamaged?: (store: Store<T>) => void,
): Store<T> {
  try {
    return new Store<T>(options);
  } catch (error) {
    if ((error as Error | null)?.name !== 'SyntaxError') throw error;
    const directory = options.cwd ?? app.getPath('userData');
    const kept = `${options.name}.damaged-${Date.now()}.json`;
    fs.renameSync(path.join(directory, `${options.name}.json`), path.join(directory, kept));
    console.warn(`[openagent] ${options.name}.json was damaged and has been kept as ${kept}`);
    const store = new Store<T>(options);
    onDamaged?.(store);
    return store;
  }
}
