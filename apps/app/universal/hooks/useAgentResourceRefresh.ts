import { useCallback } from 'react';
import { useFocusEffect } from 'expo-router';
import type { ResourceKind } from '../../common/types';
import { currentAgentScope } from '../services/api';
import { useConnection } from '../stores/connection';
import { useEvents } from '../stores/events';

/** Refresh the visible page after authentication and on resource changes.
 * A dropped connection leaves the same-agent snapshot available to the page. */
export function useAgentResourceRefresh(resource: ResourceKind, load: () => Promise<void>): boolean {
  const connected = useConnection((s) => s.isConnected && !s.isReconnecting);
  const scope = currentAgentScope();
  useFocusEffect(useCallback(() => {
    if (!connected) return;
    const refresh = () => {
      if (scope === currentAgentScope()) void load();
    };
    refresh();
    return useEvents.getState().subscribe(resource, refresh);
  }, [connected, load, resource, scope]));
  return connected;
}
