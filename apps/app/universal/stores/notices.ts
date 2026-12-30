/**
 * The person's own notices, such as a scheduled task that stopped working.
 *
 * The server keeps a notice until it is dismissed, so it is read when the
 * connection opens (it may have been raised while the app was closed) and
 * again on every ``notice`` event, which carries no content of its own.
 */

import { create } from 'zustand';
import type { ServerMessage } from '../../common/types';
import * as api from '../services/api';

interface NoticesState {
  notices: api.PersonalNotice[];
  load: () => Promise<void>;
  dismiss: (id: string) => Promise<void>;
  clear: () => void;
}

let request = 0;

export const useNotices = create<NoticesState>((set, get) => ({
  notices: [],

  load: async () => {
    const scope = api.currentAgentScope();
    const current = ++request;
    try {
      const notices = await api.getNotices();
      if (current === request && scope === api.currentAgentScope()) set({ notices });
    } catch {
      // An older server has no notices, and an interrupted read is repeated on
      // the next connection. Neither is worth an error of its own.
    }
  },

  dismiss: async (id) => {
    const scope = api.currentAgentScope();
    set({ notices: get().notices.filter((notice) => notice.id !== id) });
    try {
      await api.dismissNotice(id);
    } catch {
      // Already dismissed on another device, or not dismissed at all.
      if (scope === api.currentAgentScope()) await get().load();
    }
  },

  clear: () => { request += 1; set({ notices: [] }); },
}));

type Socket = { onMessage: (handler: (msg: ServerMessage) => void) => () => void };

/** Follow one agent connection. ``announce`` gets each notice once. */
export function watchNotices(ws: Socket, announce: (notice: api.PersonalNotice) => void): () => void {
  const announced = new Set<string>();
  useNotices.getState().clear();
  const unsubscribe = useNotices.subscribe(({ notices }) => {
    for (const notice of notices) {
      if (announced.has(notice.id)) continue;
      announced.add(notice.id);
      announce(notice);
    }
  });
  const off = ws.onMessage((msg) => {
    if (msg.type === 'auth_ok' || (msg.type === 'resource_event' && msg.resource === 'notice')) {
      void useNotices.getState().load();
    }
  });
  void useNotices.getState().load();
  return () => { off(); unsubscribe(); useNotices.getState().clear(); };
}

/** The screen of the run a notice is about. */
export function noticeRoute(notice: api.PersonalNotice): string {
  const params = new URLSearchParams({
    kind: notice.kind === 'workflow' ? 'workflow' : 'task', parentId: notice.definition_id,
  });
  return `/runs/${encodeURIComponent(notice.run_id)}?${params}`;
}
