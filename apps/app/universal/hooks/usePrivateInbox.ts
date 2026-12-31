import { useEffect, useState } from 'react';
import { AppState } from 'react-native';
import { currentAgentScope, workInbox } from '../services/api';
import { useConnection } from '../stores/connection';

// Only the number of pending items crosses into the sidebar. Never cache private titles.
export function usePrivateInbox(enabled: boolean) {
  useConnection(s => s.ws);
  const scope = currentAgentScope();
  const [brief, setBrief] = useState<{ scope: typeof scope; count: number }>();
  useEffect(() => {
    setBrief(undefined);
    if (!enabled) return;
    const controller = new AbortController();
    async function refresh() {
      if (AppState.currentState === 'background') return;
      try {
        const { count } = await workInbox(controller.signal);
        if (!controller.signal.aborted && scope === currentAgentScope() && typeof count === 'number') {
          setBrief({ scope, count });
        }
      } catch {
        if (!controller.signal.aborted) setBrief(undefined);
      }
    }
    void refresh();
    const timer = setInterval(refresh, 60000);
    const subscription = AppState.addEventListener('change', state => {
      if (state === 'active') void refresh();
    });
    return () => { controller.abort(); clearInterval(timer); subscription.remove(); };
  }, [scope, enabled]);
  return enabled && brief?.scope === scope ? brief?.count : undefined;
}
