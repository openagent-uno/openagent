import { useLayoutEffect, useRef, type RefObject } from 'react';
import { Platform, type View } from 'react-native';

export function usePopoverDismiss(open: boolean, close: () => void, trigger?: RefObject<View | null>) {
  const anchor = useRef<View>(null);

  useLayoutEffect(() => {
    if (!open || Platform.OS !== 'web' || typeof document === 'undefined') return;

    const modal = '[role="dialog"][aria-modal="true"]';
    const onPointerDown = (event: PointerEvent) => {
      const root = anchor.current as unknown as HTMLElement | null;
      const activeTrigger = trigger?.current as unknown as HTMLElement | null;
      if (!root || !(event.target instanceof Element) || root.contains(event.target)) return;
      // React Native Web portals child menus out of the anchor into a Modal.
      if (activeTrigger?.contains(event.target) || event.target.closest(modal)) return;
      close();
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented || event.isComposing || document.querySelector(modal)) return;
      event.preventDefault();
      close();
    };
    document.addEventListener('pointerdown', onPointerDown, true);
    // TextInput stops keydown from bubbling out of the model search field.
    document.addEventListener('keydown', onKeyDown, true);
    return () => {
      document.removeEventListener('pointerdown', onPointerDown, true);
      document.removeEventListener('keydown', onKeyDown, true);
    };
  }, [open, close, trigger]);

  return anchor;
}
