/** Operating-system notifications for a person who is not looking at the app. */

import { Image, Platform } from 'react-native';

// Resolved once: the packaged app icon, as a URL the notification layer can
// load. A Web Notification with no ``icon`` falls back to the page favicon,
// which can be older artwork than the Dock's. If resolving fails, that
// fallback is still better than a broken notification.
const ICON: string | undefined = (() => {
  try {
    return Image.resolveAssetSource(require('../assets/app-icon.png'))?.uri;
  } catch {
    return undefined;
  }
})();

/** Show a notification unless the window has focus. Best effort, web only. */
export async function notifyWhenAway(title: string, body: string, onOpen?: () => void): Promise<void> {
  if (Platform.OS !== 'web' || typeof document === 'undefined' || typeof Notification === 'undefined') return;
  if (document.hasFocus()) return;
  try {
    if (Notification.permission === 'default') await Notification.requestPermission();
    if (Notification.permission !== 'granted') return;
    const shown = new Notification(title, { body, icon: ICON, silent: false });
    shown.onclick = () => { window.focus(); shown.close(); onOpen?.(); };
    setTimeout(() => shown.close(), 8000);
  } catch { /* the app still shows what it has to say */ }
}
