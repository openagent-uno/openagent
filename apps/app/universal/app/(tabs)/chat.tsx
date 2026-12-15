import McpAppDraftReview from '../../components/McpAppDraftReview';
/**
 * Chat screen — editorial single-column flow, no left/right bubbles.
 * Inspired by Claude Code / Codex: messages read like a document, with
 * user prompts as left-rule quotes and assistant replies as full-width
 * prose. Tool invocations inline as compact rows.
 *
 * Voice mode: when always-listening is toggled on, the screen shows a
 * compact voice bar (SoundWaves + caption + webcam/screen toggles) above
 * the transcript and streams the mic through the active chat session.
 */

import { useState, useRef, useEffect, useLayoutEffect, useCallback, useMemo } from 'react';
import { useFocusEffect, useLocalSearchParams, useRouter } from 'expo-router';
import Feather from '@expo/vector-icons/Feather';
import {
  View, Text, TouchableOpacity, ScrollView, StyleSheet, Platform, Image,
  type LayoutChangeEvent, type NativeScrollEvent, type NativeSyntheticEvent,
} from 'react-native';

import type { Attachment } from '../../../common/types';
import { accountAtLimit, sessionHandoffDraft } from '../../../common/session-usage';
import { hasUnloadedTail } from '../../../common/transcript-window';
import { runRoutePath, type RunLaunchTarget, type MemoryTarget } from '../../../common/types';
import { mergeOutboundTranscript, unconfirmedMessages } from '../../../common/shared-transcript';
import { useCollaboration } from '../../stores/collaboration';
import { chatSessionIntent, resolveChatAnchor } from '../../../common/search-navigation';
import { resolveChatRouteSession } from '../../../common/chat-route-session';
import { activeAgentName, useConnection } from '../../stores/connection';
import { retryTypedChat, sendTypedChat, useChat } from '../../stores/chat';
import { forgetInterrupted } from '../../stores/interruptedSends';
import { sessionReadGuard } from '../../stores/sessionReadAccess';
import { useEvents } from '../../stores/events';
import { useSearch } from '../../stores/search';
import { fetchChildSessions, fetchSessions } from '../../services/api';
import ChatUsageBar from '../../components/ChatUsageBar';
import { useSessionHandoff } from '../../components/SessionHandoff';
import MessageComposer, { type PendingFile, type SlashCommand } from '../../components/MessageComposer';
import { attachmentDraftKey, newPendingFileId, updateDraftFiles, useDraftFiles } from '../../stores/attachmentDrafts';
import { SessionGoalBar } from '../../components/SessionGoal';
import { transcriptBody } from '../../../common/response-export';
import MessageList, { ResponseDraft } from '../../components/MessageList';
import TurnRail from '../../components/transcript/TurnRail';
import TranscriptLoadingPill from '../../components/transcript/TranscriptLoadingPill';
import { TranscriptController } from '../../components/transcript/TranscriptController';
import { useSharedView } from '../../components/SharedPresence';
import SessionDetailsDrawerShell from '../../components/SessionDetailsDrawer';
import BrandLogo from '../../components/BrandLogo';
import {
  useWorkspaceHeaderInset, WorkspaceHeader,
  HeaderMenuAndBack,
  HeaderMenu,
  HeaderRight,
  HeaderSessionDetails,
} from '../../components/screenHeader';
import PopupMenu from '../../components/PopupMenu';
import Notice from '../../components/Notice';
import { NO_DRAG } from '../../components/DragRegion';
import { goBack } from '../../services/windows';
import { useNavHistory } from '../../stores/navHistory';
import { useAutoScroll } from '../../hooks/useAutoScroll';
import { Skeleton, SkeletonLines } from '../../components/Skeleton';
import { useConfirm } from '../../components/ConfirmDialog';
import { useRenameSession } from '../../components/RenameSessionDialog';
import {
  uploadFile, transcribeAudio, guessMimeType, listDbModels, currentAgentScope,
  getSessionModelPin, pinSessionModel, unpinSessionModel, isAgentUnreachable,
  getGatewayCommands, listServingAccounts, listSessionMessages, getToolInvocationDetail, forkConversation,
  createSessionLoop, deleteScheduledTask, describeLoopCron, getSessionLoops,
} from '../../services/api';
import { chatModelChoices } from '../../../common/chat-model-options';
import type { ModelEntry, GatewayCommandSpec, ProviderAccounts } from '../../../common/types';
import { accountState, formatDuration, quotaWindows } from '../../components/accountQuota';

// Commands that act on the agent, not on one conversation: they must be
// sent without a session_id (see WSClient.sendCommand). Everything else is
// scoped to the chat tab it was typed in.
// Gateway commands whose argument the user types (``/goal <objective>``).
const TEXT_ARGUMENT_COMMANDS = new Set(['goal']);
const AGENT_WIDE_COMMANDS = new Set(['help', 'usage', 'update', 'restart', 'status', 'queue']);

// Resolved once: the packaged app icon, as a URL the notification layer can
// load. ``resolveAssetSource`` is the React-Native-Web way to turn a bundled
// asset into a URI; if anything about that fails we simply omit the icon and
// get the old fallback behaviour rather than a broken notification.
const NOTIFICATION_ICON: string | undefined = (() => {
  try {
    const src = Image.resolveAssetSource(require('../../assets/app-icon.png'));
    return src?.uri;
  } catch {
    return undefined;
  }
})();

const SUGGESTED_PROMPTS: { label: string; prompt: string; icon: string }[] = [
  { label: 'Explain a concept', prompt: 'Explain ', icon: 'book-open' },
  { label: 'Write code', prompt: 'Write a function that ', icon: 'code' },
  { label: 'Plan a task', prompt: 'Help me plan ', icon: 'list' },
  { label: 'Summarize', prompt: 'Summarize the key points of ', icon: 'align-left' },
];
import { useVoiceConfig } from '../../stores/voice';
import {
  startWebcamCapture, startScreenCapture, useStreamingMic, useAudioPlayback,
  type VideoStreamHandle,
} from '../../services/voice';
import SoundWaves, { type SoundWavesState } from '../../components/SoundWaves';
import { colors, font, radius } from '../../theme';

const log = (event: string, data?: Record<string, unknown>) => {
  console.log(`[chat:voice] ${event}`, data ?? {});
};

export default function ChatScreen() {
  const headerInset = useWorkspaceHeaderInset();
  const ws = useConnection((s) => s.ws);
  const connected = useConnection((state) => state.isConnected && !state.isReconnecting);
  const hasOtherAgents = useConnection(state => state.accounts.some(account => account.id !== state.activeAccountId));
  const openHandoff = useSessionHandoff();
  const executionHost = useConnection(activeAgentName);
  const currentUserHandle = useConnection((s) => s.config?.handle);
  const router = useRouter();
  const routeParams = useLocalSearchParams<{
    session?: string;
    message?: string;
    toolInvocation?: string;
  }>();
  // Fine-grained selectors instead of the whole-store `useChat()`. The
  // no-arg form returns a freshly-merged state object on EVERY mutation,
  // so this ~1600-line screen used to re-render on every store change —
  // including unrelated fields. State selectors below subscribe only to
  // the slices this screen reads; action selectors return stable refs and
  // never trigger a re-render on their own.
  const sessions = useChat((s) => s.sessions);
  const activeSessionId = useChat((s) => s.activeSessionId);
  const draftAccountId = useConnection((state) => state.activeAccountId);
  useSharedView('session', activeSessionId || undefined);
  const sessionsHydrated = useChat((s) => s.sessionsHydrated);
  const transcriptLoading = useChat((s) => !!s.activeSessionId && !!s.transcriptLoading[s.activeSessionId]);
  const transcriptLoadError = useChat((s) => (s.activeSessionId ? s.transcriptLoadError[s.activeSessionId] : undefined));
  const loadInitialTranscript = useChat((s) => s.loadInitialTranscript);
  const createSession = useChat((s) => s.createSession);
  const setActiveSession = useChat((s) => s.setActiveSession);
  const removeSession = useChat((s) => s.removeSession);
  const confirm = useConfirm();
  const renameSession = useRenameSession();
  const addUserMessage = useChat((s) => s.addUserMessage);
  const setDraftInput = useChat((s) => s.setDraftInput);
  const setLlmPin = useChat((s) => s.setLlmPin);
  const setSystemPrompt = useChat((s) => s.setSystemPrompt);
  const hydrateFromServer = useChat((s) => s.hydrateFromServer);
  const mergeMessageWindow = useChat((s) => s.mergeMessageWindow);
  const loadTranscriptPage = useChat((s) => s.loadTranscriptPage);
  const chatSearchDestination = useSearch((s) => s.chatDestination);
  const clearChatSearchDestination = useSearch((s) => s.clearChatDestination);
  // Delete a chat session behind a confirmation dialog (vision §16: sessions
  // are durable — removal is an explicit, confirmed action). The server
  // cascades the delete to every sub-agent session this chat spawned, so the
  // copy warns about it up front. Only manual chats reach this path (the
  // affordances are gated to ``origin === 'chat'``).
  const confirmAndRemove = useCallback(
    async (ses: { id: string; title?: string }) => {
      const ok = await confirm({
        title: 'Delete chat',
        message:
          `Delete "${ses.title || 'this chat'}"? This permanently removes the ` +
          'conversation and any sub-agent sessions it spawned. This cannot be undone.',
        confirmLabel: 'Delete',
        cancelLabel: 'Cancel',
        confirmVariant: 'danger',
      });
      if (ok && useConnection.getState().activeAccountId === draftAccountId) removeSession(ses.id, draftAccountId);
    },
    [confirm, draftAccountId, removeSession],
  );
  const [input, setInput] = useState('');
  const insertResponseDraft = useCallback((message: string) => {
    setInput(current => {
      if (current === message || current.endsWith('\n\n' + message)) return current;
      return current ? current + '\n\n' + message : message;
    });
  }, []);
  const draftKey = attachmentDraftKey(draftAccountId, activeSessionId);
  const pendingFiles = useDraftFiles(draftKey);
  const setPendingFiles = useCallback((update: (prev: PendingFile[]) => PendingFile[]) => {
    updateDraftFiles(draftKey, update);
  }, [draftKey]);
  const [dragActive, setDragActive] = useState(false);
  const [llmModels, setLlmModels] = useState<ModelEntry[]>([]);
  const modelCatalogRead = useRef(0);
  const modelCatalogScope = useRef<number | undefined>(undefined);
  const modelPinMutation = useRef(0);
  const writingModel = useRef(false);
  const [modelSwitchPending, setModelSwitchPending] = useState(false);
  // Set when the server refuses a model pin, so the composer can say why
  // the chip snapped back instead of leaving the rejection invisible.
  const [modelPinError, setModelPinError] = useState<string | null>(null);
  const [anchorError, setAnchorError] = useState<string | null>(null);
  const canFork = useCollaboration(state => state.client?.sessionFork === true);
  const [forkError, setForkError] = useState<string | null>(null);
  // The gateway's command registry. `null` until it loads (or if it fails),
  // in which case the composer falls back to the local handlers alone.
  const [gatewayCommands, setGatewayCommands] = useState<GatewayCommandSpec[] | null>(null);
  // Keep the last snapshot for this account on reconnect. A failed quota probe
  // never holds up chat, and a response from an old agent cannot update the bar.
  const [usageSnapshot, setUsageSnapshot] = useState<{ accountId: string; providers: ProviderAccounts[] } | null>(null);
  const [usageFailed, setUsageFailed] = useState<string | null>(null);
  const [usageRefresh, setUsageRefresh] = useState(0);
  const accounts = usageSnapshot?.accountId === draftAccountId ? usageSnapshot.providers : null;
  const refreshUsage = useCallback(() => setUsageRefresh(generation => generation + 1), []);
  useFocusEffect(useCallback(() => {
    if (!ws || !connected || !draftAccountId) return;
    const scope = currentAgentScope();
    let focused = true;
    let checking = false;
    const current = () => focused && scope === currentAgentScope() && useConnection.getState().ws === ws;
    const load = async () => {
      if (!current() || checking) return;
      checking = true;
      try {
        const providers = await listServingAccounts();
        if (current()) {
          setUsageSnapshot({ accountId: draftAccountId, providers });
          setUsageFailed(null);
        }
      } catch {
        if (current()) setUsageFailed(draftAccountId);
      } finally {
        checking = false;
      }
    };
    void load();
    const timer = setInterval(() => { void load(); }, 60_000);
    return () => { focused = false; clearInterval(timer); };
  }, [ws, connected, draftAccountId, usageRefresh]));
  useEffect(() => {
    if (!ws) return;
    let cancelled = false;
    (async () => {
      try {
        const specs = await getGatewayCommands();
        if (!cancelled) setGatewayCommands(specs);
      } catch (e) {
        // An older gateway has no /api/commands. Not an error worth showing:
        // the local list still drives the menu.
        console.debug('[chat] gateway command registry unavailable:', e);
      }
    })();
    return () => { cancelled = true; };
  }, [ws]);
  // Lazy-load the LLM catalogue once the WS is up — the picker shows
  // models opted into ``enabled`` so disabled rows don't pollute it.
  //
  // Re-read it on focus as well. Loading once on connect meant a model added
  // or enabled in Settings was invisible in the picker until the whole app
  // was restarted, which reads as "the model didn't save".
  const loadLlmModels = useCallback(async () => {
    const scope = currentAgentScope();
    const read = ++modelCatalogRead.current;
    const current = () => read === modelCatalogRead.current && scope === currentAgentScope();
    try {
      if (modelCatalogScope.current !== scope) {
        const models = await listDbModels({ enabledOnly: true, kind: 'llm' });
        if (!current()) return;
        modelCatalogScope.current = scope;
        setLlmModels(models);
      }
      const withOptions = await listDbModels({ enabledOnly: true, kind: 'llm', chatOptions: true });
      if (current()) setLlmModels(withOptions);
    } catch (e) {
      console.error('[chat] failed to load LLM catalogue:', e);
    }
  }, []);
  useEffect(() => {
    if (!ws) return;
    void loadLlmModels();
  }, [ws, loadLlmModels]);
  useFocusEffect(useCallback(() => {
    if (ws) void loadLlmModels();
  }, [ws, loadLlmModels]));
  const isDesktop = typeof window !== 'undefined' && !!window.desktop?.isDesktop;
  const [recording, setRecording] = useState(false);
  const [transcribing, setTranscribing] = useState(false);
  const voiceLanguage = useVoiceConfig((s) => s.config.language);
  const voiceConfig = useVoiceConfig((s) => s.config);
  const setVoiceConfig = useVoiceConfig((s) => s.setConfig);
  const mediaRecorderRef = useRef<any>(null);
  const chunksRef = useRef<Blob[]>([]);
  // The composer's underlying text field, so a stray printable keystroke
  // anywhere on the chat screen can be routed into it (type-to-focus).
  const composerInputRef = useRef<any>(null);
  const activeSession = sessions.find((s) => s.id === activeSessionId);
  // A server-known conversation can lose its rows without a reload (for
  // example when the agent restarts and the client reconnects): load it again
  // instead of showing the "new conversation" placeholder for it.
  const activeMessageCount = activeSession?.messages.length ?? 0;
  const transcriptChecked = useChat((s) => (s.activeSessionId ? !!s.transcriptChecked[s.activeSessionId] : false));
  useEffect(() => {
    useChat.getState().ensureActiveTranscript();
  }, [activeSessionId, activeMessageCount, transcriptLoading, transcriptLoadError, transcriptChecked, sessionsHydrated]);
  const pending = useMemo(() => unconfirmedMessages(
    activeSession?.outbound, activeSession?.messages ?? [],
  ), [activeSession?.messages, activeSession?.outbound]);
  const displayMessages = useMemo(() => mergeOutboundTranscript(
    activeSession?.messages ?? [], pending,
  ), [activeSession?.messages, pending]);
  const dismissFailedSend = useCallback((id: string) => {
    if (!activeSessionId || activeSessionId !== useChat.getState().activeSessionId ||
        draftAccountId !== useConnection.getState().activeAccountId) return;
    forgetInterrupted(activeSessionId, id);
    useChat.setState(state => ({
      sessions: state.sessions.map(session => session.id === state.activeSessionId
        ? { ...session, outbound: session.outbound?.filter(message =>
            message.id !== id || !['failed', 'unconfirmed'].includes(message.delivery ?? '')) }
        : session),
    }));
  }, [activeSessionId, draftAccountId]);
  const retryFailedSend = useCallback((id: string) => {
    const connection = useConnection.getState();
    if (ws && ws === connection.ws && draftAccountId === connection.activeAccountId && activeSessionId) {
      retryTypedChat(ws, activeSessionId, id);
    }
  }, [activeSessionId, draftAccountId, ws]);
  const awaitingReply = pending?.some(message => message.delivery === 'pending');

  // Voice mode state
  const [hasTts, setHasTts] = useState<boolean | null>(null);
  const [webcamOn, setWebcamOn] = useState(false);
  const [screenOn, setScreenOn] = useState(false);
  const webcamHandleRef = useRef<VideoStreamHandle | null>(null);
  const screenHandleRef = useRef<VideoStreamHandle | null>(null);
  const activeSessionIdRef = useRef<string | null>(activeSessionId ?? null);
  activeSessionIdRef.current = activeSessionId ?? null;

  // Latest-value refs mirrored on every render. The callbacks handed to the
  // memoized <MessageList/> (onEditUser/onRegenerate/onOpenChild/…) MUST keep
  // a stable identity, otherwise MessageList's React.memo is defeated and the
  // whole transcript re-renders — markdown re-parse, syntax highlight, the
  // full 60-node window — on *every keystroke* in the composer. The natural
  // useCallback deps here are unstable: ``activeSession`` is a fresh
  // sessions.find() object each render, ``router`` is a new object each render
  // (useRouter), and ``ws`` flips on reconnect. Reading them through refs lets
  // those callbacks be created once with empty/stable deps.
  const activeSessionRef = useRef(activeSession);
  activeSessionRef.current = activeSession;
  const wsRef = useRef(ws);
  wsRef.current = ws;
  const routerRef = useRef(router);
  routerRef.current = router;
  const handleLoadPage = useCallback(async (messageId: string, direction: 'before' | 'after' | 'around') => {
    const sessionId = activeSessionIdRef.current;
    if (sessionId) await loadTranscriptPage(sessionId, messageId, direction);
  }, [loadTranscriptPage]);
  // Mirrors the live composer text so the session-switch handler can flush the
  // outgoing draft synchronously (the persist write itself is debounced).
  const inputValueRef = useRef('');
  inputValueRef.current = input;

  const browserAvailable =
    Platform.OS === 'web' &&
    typeof navigator !== 'undefined' &&
    !!navigator.mediaDevices?.getUserMedia &&
    typeof MediaRecorder !== 'undefined';

  const voiceOn = voiceConfig.chatAlwaysListen && browserAvailable;
  const langHint = voiceConfig.language && voiceConfig.language !== 'auto'
    ? voiceConfig.language : undefined;

  const toggleAlwaysListen = useCallback(() => {
    setVoiceConfig({ chatAlwaysListen: !voiceConfig.chatAlwaysListen });
  }, [setVoiceConfig, voiceConfig.chatAlwaysListen]);

  const handleStreamTranscript = useCallback((text: string) => {
    if (activeSessionId) {
      log('stt.committed', { chars: text.length });
      addUserMessage(activeSessionId, text);
    }
  }, [activeSessionId, addUserMessage]);

  const { vadState, audioState, energy, micError } = useStreamingMic({
    ws,
    sessionId: activeSessionId ?? null,
    enabled: voiceConfig.chatAlwaysListen,
    voiceConfig,
    sessionOpen: { profile: 'realtime', clientKind: 'webapp', language: langHint },
    onTranscript: handleStreamTranscript,
    onLog: log,
  });

  useAudioPlayback({
    ws,
    sessionId: activeSessionId ?? null,
    enabled: !voiceConfig.chatAlwaysListen,
  });

  // TTS-availability check on focus
  useFocusEffect(
    useCallback(() => {
      if (!ws || !activeSessionId) return;
      void (async () => {
        try {
          const all = await listDbModels({ enabledOnly: true });
          setHasTts(all.some((m) => m.kind === 'tts'));
        } catch (e) {
          log('tts.check_error', { error: String(e) });
          setHasTts(true);
        }
      })();
      return () => {
        if (webcamHandleRef.current) {
          webcamHandleRef.current.stop();
          webcamHandleRef.current = null;
        }
        if (screenHandleRef.current) {
          screenHandleRef.current.stop();
          screenHandleRef.current = null;
        }
        setWebcamOn(false);
        setScreenOn(false);
      };
    }, [ws, activeSessionId]),
  );

  // Hydrate composer from the active session's persisted draft. Runs
  // only on session-switch (id change) so we don't clobber whatever
  // the user is currently typing.
  const hydratedSessionRef = useRef<{ accountId: string | null; id: string } | null>(null);
  useEffect(() => {
    if (!activeSessionId) return;
    const previous = hydratedSessionRef.current;
    if (previous?.id === activeSessionId && previous.accountId === draftAccountId) return;
    // Flush the OUTGOING session's draft synchronously before swapping, so
    // switching sessions within the persist debounce window never drops the
    // text still sitting in the composer.
    if (previous?.accountId === draftAccountId) setDraftInput(previous.id, inputValueRef.current);
    hydratedSessionRef.current = { accountId: draftAccountId, id: activeSessionId };
    const draft = activeSession?.draftInput ?? '';
    setInput(draft);
  }, [activeSessionId, activeSession?.draftInput, draftAccountId, setDraftInput]);

  // Persist composer text back into the active session, DEBOUNCED. Writing on
  // every keystroke rebuilt the whole ``sessions`` array in the store, which
  // re-ran the sidebar's filter+sort (and, while searching, a full-text scan
  // over every message of every session) and re-rendered this screen a second
  // time per character. The draft is an in-memory convenience — it survives a
  // session switch, not a reload — so collapsing writes to one ~400ms after
  // typing pauses is invisible to the user and keeps the keystroke path off
  // the store entirely. The trailing timer is cleared on switch/unmount.
  useEffect(() => {
    if (!activeSessionId) return;
    const sid = activeSessionId;
    const t = setTimeout(() => setDraftInput(sid, input), 400);
    return () => clearTimeout(t);
  }, [input, activeSessionId, draftAccountId, setDraftInput]);

  // Deep-link: a ``?session=<id>`` param (set when a delegation card is
  // pressed, or by linking into a run's child session) drives the active
  // session. Guard with a ref so this one-way application never ping-pongs
  // with the store's own ``setActiveSession`` → URL update.
  const appliedParamRef = useRef<string | null>(null);
  const startNewSession = useCallback(() => {
    const id = createSession();
    // Commit both sources of navigation truth together. The store keeps the
    // live transcript while Chat is unmounted; the route makes that exact
    // transcript reachable again when returning from Settings or another tab.
    appliedParamRef.current = id;
    useChat.getState().requestChatDestination(id);
    routerRef.current.push(chatSessionIntent(id) as any);
    return id;
  }, [createSession]);
  // An in-app selection wins over a route that may still carry the previous
  // ``?session=`` (Expo Router can keep old params when a Drawer replaces the
  // focused Chat route); see common/chat-route-session.ts.
  const chatDestination = useChat((s) => s.chatDestination);
  useEffect(() => {
    const state = useChat.getState();
    const decision = resolveChatRouteSession({
      routeSession: typeof routeParams.session === 'string' ? routeParams.session : undefined,
      appliedRouteSession: appliedParamRef.current,
      destination: chatDestination,
      staleRouteSession: state.staleRouteSession,
      activeSessionId: activeSessionId ?? null,
    });
    appliedParamRef.current = decision.appliedRouteSession;
    if (decision.consumeDestination) state.consumeChatDestination(decision.staleRouteSession);
    if (decision.activate) setActiveSession(decision.activate);
  }, [routeParams.session, chatDestination, activeSessionId, setActiveSession]);

  // Expo Router v5 can drop changed query parameters when a Drawer replaces
  // its already-focused Chat route. Search therefore carries the exact
  // in-app message/tool destination in account-scoped memory as well. Clear a
  // stale anchor as soon as the user intentionally switches to another chat.
  useEffect(() => {
    if (!chatSearchDestination || chatSearchDestination.sessionId === activeSessionId) return;
    clearChatSearchDestination();
  }, [activeSessionId, chatSearchDestination, clearChatSearchDestination]);

  const routeAnchorSession = typeof routeParams.session === 'string'
    ? routeParams.session : undefined;
  const routeAnchorMessage = typeof routeParams.message === 'string'
    ? routeParams.message : undefined;
  const routeAnchorTool = typeof routeParams.toolInvocation === 'string'
    ? routeParams.toolInvocation : undefined;
  // A fresh in-app destination wins over possibly stale route params. Root
  // chat destinations are explicit too, so opening a conversation clears an
  // earlier message/tool highlight even if the Drawer drops the new params.
  const resolvedAnchor = resolveChatAnchor({
    sessionId: routeAnchorSession,
    messageId: routeAnchorMessage,
    toolInvocationId: routeAnchorTool,
  }, chatSearchDestination, activeSessionId);
  const anchorSession = resolvedAnchor.sessionId;
  const anchorMessage = resolvedAnchor.messageId;
  const anchorToolInvocation = resolvedAnchor.toolInvocationId;
  const anchorGeneration = resolvedAnchor.generation;

  // Exact operational-search anchor. The search overlay only navigates; Chat
  // owns the authorized messages-around/tool-detail fetch and range merge.
  useEffect(() => {
    if (!anchorSession || !anchorMessage) return;
    const controller = new AbortController();
    const current = sessionReadGuard(anchorSession);
    if (!current()) return;
    const originalWindow = useChat.getState().sessions.find(session => session.id === anchorSession)?.messageWindow ?? null;
    setAnchorError(null);
    void (async () => {
      try {
        const [page, tool] = await Promise.all([
          listSessionMessages(
            anchorSession,
            { around: anchorMessage, before: 30, after: 30 },
            controller.signal,
          ),
          anchorToolInvocation
            ? getToolInvocationDetail(anchorToolInvocation, controller.signal)
            : Promise.resolve(undefined),
        ]);
        if (controller.signal.aborted || !current()) return;
        if (page.session_id !== anchorSession || page.anchor_found === false) {
          setAnchorError('This result is no longer available.');
          return;
        }
        mergeMessageWindow(page, tool, originalWindow);
        if (!useChat.getState().sessions.find(session => session.id === anchorSession)?.messages.some(message => message.id === anchorMessage)) {
          setAnchorError('This result is no longer available.');
        }
      } catch (error) {
        if (controller.signal.aborted || !current()) return;
        setAnchorError(
          error instanceof Error && /404|not found/i.test(error.message)
            ? 'This result is no longer available.'
            : 'Could not load this message. Try opening the result again.',
        );
      }
    })();
    return () => controller.abort();
  }, [
    anchorGeneration,
    anchorMessage,
    anchorSession,
    anchorToolInvocation,
    mergeMessageWindow,
  ]);

  // Navigate into a child session (delegation card / run node) by swapping
  // the active session and reflecting it in the URL so it's deep-linkable.
  // Record it as the applied param too: setActiveSession commits synchronously
  // (so the effect above never sees want≠active to record it itself), and
  // without this a later sidebar switch-away would re-apply the now-stale
  // ``?session=<child>`` and yank the user back into the child.
  const openChildSession = useCallback((childSessionId: string) => {
    appliedParamRef.current = childSessionId;
    setActiveSession(childSessionId);
    // Replace by the canonical path so the URL stays a clean, round-trippable
    // ``/chat?session=…`` while staying on the same screen (no push/remount).
    routerRef.current.replace({ pathname: '/(tabs)/chat', params: { session: childSessionId } });
  }, [setActiveSession]);

  const handleFork = useCallback(async (messageId: string) => {
    const sid = activeSessionIdRef.current;
    if (!sid) return;
    const current = sessionReadGuard(sid);
    setForkError(null);
    try {
      const fork = await forkConversation(sid, messageId);
      if (current() && activeSessionIdRef.current === sid) openChildSession(fork.session_id);
    } catch {
      if (current() && activeSessionIdRef.current === sid) {
        setForkError('Could not fork from this message. Your conversation is unchanged.');
      }
    }
  }, [openChildSession]);

  // A chat turn that ran a scheduled task / workflow shows a RunLaunchCard;
  // pressing it opens that firing's execution screen (``/runs/{id}``) — the
  // same single-run destination the sidebar's Recent feed uses.
  const openRun = useCallback((target: RunLaunchTarget) => {
    const path = runRoutePath(target);
    if (path) routerRef.current.push(`/${path}` as any);
  }, []);

  // A memory-vault tool chip deep-links into the Memory tab: a single-note op
  // opens that note's markdown screen (the same destination as clicking its
  // graph node — see (tabs)/memory/index.tsx ``openNote``); a search / list /
  // maintenance op opens the memory graph.
  const openMemory = useCallback((target: MemoryTarget) => {
    if (target.kind === 'note') {
      routerRef.current.push({
        pathname: '/(tabs)/memory/[...path]',
        params: { path: target.path.split('/') },
      });
    } else {
      routerRef.current.push('/(tabs)/memory');
    }
  }, []);

  // Child sessions keep their back control while the header stays inside
  // the workspace, alongside the right inspector.
  const parentSession = activeSession?.parentSessionId
    ? sessions.find((s) => s.id === activeSession.parentSessionId)
    : undefined;
  const isChildSession = !!activeSession
    && (!!activeSession.parentSessionId
      || (!!activeSession.origin && activeSession.origin !== 'chat'));
  const headerLeft = isChildSession ? (
    <HeaderMenuAndBack
      onPress={() => {
        const trail = useNavHistory.getState().trail;
        const prev = trail[trail.length - 2];
        if (prev && !prev.startsWith('/chat')) goBack(router);
        else if (parentSession) openChildSession(parentSession.id);
        else goBack(router);
      }}
    />
  ) : <HeaderMenu />;

  const headerRight = activeSession || (connected && hasOtherAgents) ? (
    <HeaderRight>
      {connected && hasOtherAgents && draftAccountId && openHandoff && (
        <TouchableOpacity style={[styles.hostButton, NO_DRAG]}
          accessibilityRole="button" accessibilityLabel={`Choose session host. Current host ${executionHost}`}
          onPress={() => openHandoff({ accountId: draftAccountId })}>
          <Feather name="server" size={13} color={colors.textSecondary} />
          <Text style={styles.hostLabel} numberOfLines={1}>{executionHost || 'Host'}</Text>
          <Feather name="chevron-down" size={12} color={colors.textMuted} />
        </TouchableOpacity>
      )}
      {activeSession && !isChildSession ? (
        <PopupMenu
          triggerIcon="more-vertical"
          triggerSize={18}
          triggerColor={colors.textSecondary}
          triggerStyle={[styles.headerMenuBtn, NO_DRAG]}
          accessibilityLabel="Chat options"
          items={[
            { label: 'Rename', icon: 'edit-2', onPress: () => renameSession(activeSession) },
            {
              label: 'Delete chat', icon: 'trash-2', destructive: true,
              onPress: () => confirmAndRemove(activeSession),
            },
          ]}
        />
      ) : null}
      {activeSession && <HeaderSessionDetails />}
    </HeaderRight>
  ) : null;

  // A freshly-spawned child session fires a resource_event. V2 normally gets
  // its exact summary from history_changed; gateways without that realtime
  // feature fetch only this open parent's children. The unbounded flat list
  // remains a legacy-only fallback.
  useEffect(() => {
    const off = useEvents.getState().subscribe('session', () => {
      const search = useSearch.getState();
      const chat = useChat.getState();
      if (chat.sessionHistoryMode === 'v2') {
        if (search.capabilities?.features.history?.realtime_event === 'history_changed') return;
        const parentId = chat.activeSessionId;
        if (parentId) fetchChildSessions(parentId).then(hydrateFromServer).catch(() => {});
        return;
      }
      if (chat.sessionHistoryMode === 'legacy') {
        fetchSessions().then(hydrateFromServer).catch(() => {});
      }
    });
    return off;
  }, [hydrateFromServer]);

  // Infinite scroll: the transcript slides its rendered window and pages
  // canonical history from these scroll metrics; the turn rail jumps through
  // the same controller.
  const transcript = useMemo(() => new TranscriptController(), []);
  // Auto-scroll: stick to the bottom while the agent streams live updates.
  // When the user scrolls away from the bottom, auto-scroll pauses and a
  // jump-to-bottom pill appears. Scrolling back to the very bottom
  // re-engages auto-scroll — the same pattern as Claude Code, VS Code,
  // Slack, and every chat application.
  const {
    scrollRef,
    onScroll,
    scrollInteraction,
    onContentSizeChange,
    onLayout: onTranscriptLayout,
    isPinned,
    scrollToBottom,
    pauseFollowing,
  } = useAutoScroll({
    canPin: () => transcript.followsTail,
    trackDeps: [
      activeSessionId,
      displayMessages.length,
      activeSession?.statusText,
      displayMessages.at(-1)?.text.length,
    ],
  });

  useLayoutEffect(() => {
    if (anchorMessage || anchorToolInvocation) pauseFollowing();
    else scrollToBottom(false);
  }, [activeSessionId, anchorMessage, anchorToolInvocation, pauseFollowing, scrollToBottom]);

  transcript.topInset = headerInset;
  transcript.pinned = isPinned;
  transcript.onDetach = pauseFollowing;
  const handleTranscriptScroll = useCallback((event: NativeSyntheticEvent<NativeScrollEvent>) => {
    onScroll(event);
    const { contentOffset, layoutMeasurement, contentSize } = event.nativeEvent;
    transcript.update({
      offset: Math.max(0, contentOffset.y),
      viewport: layoutMeasurement.height,
      content: contentSize.height,
    }, 'scroll');
  }, [onScroll, transcript]);
  const handleTranscriptContentSize = useCallback((_width: number, height: number) => {
    onContentSizeChange();
    transcript.update({ content: height }, 'content');
  }, [onContentSizeChange, transcript]);
  const handleTranscriptLayout = useCallback((event: LayoutChangeEvent) => {
    onTranscriptLayout();
    transcript.update({ viewport: event.nativeEvent.layout.height }, 'layout');
  }, [onTranscriptLayout, transcript]);
  const jumpToLatest = useCallback(() => {
    const chat = useChat.getState();
    const id = chat.activeSessionId;
    if (id && hasUnloadedTail(chat.sessions.find(session => session.id === id)?.loadedRanges)) {
      void chat.loadInitialTranscript(id);
    }
    transcript.resetToTail();
    scrollToBottom(true);
  }, [scrollToBottom, transcript]);

  // Shared upload pipeline used by every file-source surface (native
  // file dialog on desktop, hidden ``<input type=file>`` on plain web,
  // and the drop-zone overlay below). Centralising it keeps the
  // ``setPendingFiles`` accumulation logic + error handling in one
  // spot.
  // Run a single browser File through the upload pipeline + drive the
  // chip state. Reused by the initial upload AND by the retry handler.
  const uploadDraft = useCallback(() => ({
    accountId: useConnection.getState().activeAccountId,
    sessionId: useChat.getState().activeSessionId ?? startNewSession(),
  }), [startNewSession]);

  const runUpload = useCallback((
    id: string,
    filename: string,
    kind: 'image' | 'file',
    read: () => Promise<File>,
    draft: ReturnType<typeof uploadDraft>,
    previewUrl?: string,
    scope = currentAgentScope(),
  ) => {
    const controller = new AbortController();
    const key = attachmentDraftKey(draft.accountId, draft.sessionId);
    const retry = () => runUpload(id, filename, kind, read, draft, previewUrl);
    const current = () => scope === currentAgentScope() && draft.accountId === useConnection.getState().activeAccountId;
    updateDraftFiles(key, (prev) => prev.map((p) => p.id === id
      ? { id, filename, kind, uploading: true, previewUrl, abort: () => controller.abort(), retry }
      : p));
    (async () => {
      try {
        if (!current()) throw new Error('Agent selection changed');
        const file = await read();
        if (controller.signal.aborted) return;
        if (!current()) throw new Error('Agent selection changed');
        const result = await uploadFile(file, undefined, {
          kind,
          sessionId: draft.sessionId,
          signal: controller.signal,
        });
        updateDraftFiles(key, (prev) => prev.map((p) => p.id === id
          ? { id, filename: result.filename, attachment: result, kind, previewUrl }
          : p));
      } catch (e: any) {
        if (e?.name === 'AbortError' || controller.signal.aborted) return;
        const msg = e instanceof Error ? e.message : String(e);
        console.error('Upload failed:', msg);
        updateDraftFiles(key, (prev) => prev.map((p) => p.id === id
          ? { id, filename, kind, error: msg, previewUrl, retry }
          : p));
      }
    })();
  }, []);

  const uploadBrowserFiles = useCallback(async (files: File[], origin?: ReturnType<typeof uploadDraft>) => {
    if (!files.length) return;
    const draft = origin ?? uploadDraft();
    if (draft.accountId !== useConnection.getState().activeAccountId) return;
    const key = attachmentDraftKey(draft.accountId, draft.sessionId);
    // Spawn an in-flight placeholder chip per file *before* awaiting the
    // upload so the user gets immediate visual feedback.
    for (const file of files) {
      const id = newPendingFileId();
      const kind = file.type?.startsWith('image/') ? 'image' as const : 'file' as const;
      const previewUrl = kind === 'image' && typeof URL !== 'undefined'
        ? URL.createObjectURL(file) : undefined;
      // Push the placeholder first so the chip appears immediately;
      // runUpload then transitions it through uploading → ok/error.
      updateDraftFiles(key, (prev) => [
        ...prev,
        { id, filename: file.name, kind, uploading: true, previewUrl },
      ]);
      runUpload(id, file.name, kind, async () => file, draft, previewUrl);
    }
  }, [runUpload, uploadDraft]);

  // Drag-and-drop attachments. Web + Electron only — RN mobile has no
  // OS drag source. We listen on ``window`` (not the composer) so the
  // whole chat surface is a drop target: dropping anywhere lights up
  // the same overlay and routes to the upload pipeline. Browsers fire
  // ``dragenter``/``dragleave`` per child element, so we maintain a
  // counter to know when the cursor has actually left the window.
  useEffect(() => {
    if (Platform.OS !== 'web') return;
    if (typeof window === 'undefined') return;

    let depth = 0;

    const hasFiles = (e: DragEvent): boolean => {
      const types = e.dataTransfer?.types;
      if (!types) return false;
      for (let i = 0; i < types.length; i++) {
        if (types[i] === 'Files') return true;
      }
      return false;
    };

    const onDragEnter = (e: DragEvent) => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      depth += 1;
      setDragActive(true);
    };
    const onDragOver = (e: DragEvent) => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy';
    };
    const onDragLeave = (e: DragEvent) => {
      if (!hasFiles(e)) return;
      depth -= 1;
      if (depth <= 0) {
        depth = 0;
        setDragActive(false);
      }
    };
    const onDrop = (e: DragEvent) => {
      e.preventDefault();
      depth = 0;
      setDragActive(false);
      const files = Array.from(e.dataTransfer?.files || []);
      if (!files.length) return;
      // Fire-and-forget — uploads are async and we don't block here.
      uploadBrowserFiles(files);
    };

    window.addEventListener('dragenter', onDragEnter);
    window.addEventListener('dragover', onDragOver);
    window.addEventListener('dragleave', onDragLeave);
    window.addEventListener('drop', onDrop);
    return () => {
      window.removeEventListener('dragenter', onDragEnter);
      window.removeEventListener('dragover', onDragOver);
      window.removeEventListener('dragleave', onDragLeave);
      window.removeEventListener('drop', onDrop);
    };
  }, [uploadBrowserFiles]);

  // Browser notification when an assistant turn finishes while the
  // window is unfocused — modern desktop apps surface "your reply is
  // ready" without making the user babysit the tab. Requires the user
  // to have granted Notification permission at least once.
  const wasProcessingRef = useRef(false);
  useEffect(() => {
    if (Platform.OS !== 'web') return;
    if (typeof document === 'undefined' || typeof Notification === 'undefined') return;
    const isProcessing = !!activeSession?.isProcessing;
    const fellEdge = wasProcessingRef.current && !isProcessing;
    wasProcessingRef.current = isProcessing;
    if (!fellEdge) return;
    if (document.hasFocus()) return;
    const askPermission = async () => {
      try {
        if (Notification.permission === 'default') {
          await Notification.requestPermission();
        }
        if (Notification.permission !== 'granted') return;
        const title = activeSession?.title || 'OpenAgent';
        const last = activeSession?.messages[activeSession.messages.length - 1];
        const body = last?.role === 'assistant'
          ? (last.text || '').slice(0, 140)
          : 'Reply ready';
        // Say WHICH icon. A Web Notification with no ``icon`` falls back to
        // the page favicon, which on this build was still the previous
        // artwork — the badge with the rounded frame and margins — so the
        // banner showed one icon while the Dock showed another. Naming the
        // app icon here means the notification no longer depends on which
        // asset happens to be stale.
        const notif = new Notification(title, { body, icon: NOTIFICATION_ICON, silent: false });
        notif.onclick = () => { window.focus(); notif.close(); };
        setTimeout(() => notif.close(), 8000);
      } catch (e) { /* ignore */ }
    };
    askPermission();
  }, [activeSession?.isProcessing, activeSession?.title, activeSession?.messages]);

  // Cmd/Ctrl+V on the composer textarea → if the clipboard carries
  // image bytes (a screenshot, copied screenshot from a chat app),
  // attach it instead of pasting nothing. We listen on the document
  // ``paste`` event so the textarea's default text-paste keeps working
  // when the clipboard only carries text.
  useEffect(() => {
    if (Platform.OS !== 'web') return;
    if (typeof document === 'undefined') return;
    const onPaste = (e: ClipboardEvent) => {
      const items = e.clipboardData?.items;
      if (!items?.length) return;
      const files: File[] = [];
      for (let i = 0; i < items.length; i += 1) {
        const it = items[i];
        if (it.kind !== 'file') continue;
        const f = it.getAsFile();
        if (f) files.push(f);
      }
      if (!files.length) return;
      e.preventDefault();
      uploadBrowserFiles(files);
    };
    document.addEventListener('paste', onPaste);
    return () => document.removeEventListener('paste', onPaste);
  }, [uploadBrowserFiles]);

  // Global keyboard shortcuts (web + Electron). Kept narrow and
  // non-invasive — we only listen on ``window`` and bail out if the
  // event was already prevented by something else (a modal, IME, etc).
  useEffect(() => {
    if (Platform.OS !== 'web') return;
    if (typeof window === 'undefined') return;

    const onKey = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.isComposing || document.querySelector('[role="dialog"][aria-modal="true"]')) return;
      const mod = e.metaKey || e.ctrlKey;

      // Cmd/Ctrl+K — new chat session.
      if (mod && !e.shiftKey && !e.altKey && (e.key === 'k' || e.key === 'K')) {
        e.preventDefault();
        startNewSession();
        return;
      }

      // Cmd/Ctrl+Backspace — clear composer text + abort any in-flight
      // upload chips. Only when the focus is on the composer textarea
      // so the user doesn't lose chat sidebar context unexpectedly.
      if (mod && e.key === 'Backspace') {
        const active = document.activeElement as HTMLElement | null;
        const isTextarea = active?.tagName === 'TEXTAREA';
        if (!isTextarea) return;
        e.preventDefault();
        setInput('');
        setPendingFiles(() => []);
        return;
      }

      // Esc — dismiss any failed upload chips (keep good + uploading).
      if (!mod && e.key === 'Escape') {
        setPendingFiles((prev) => prev.filter((p) => !p.error));
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [startNewSession, setPendingFiles]);

  // Switch the LLM pin for the active session. We must close the WS
  // session so the next sendMessage re-opens it with the new pin —
  // without this, the cached ``openedSessions`` entry on the WS keeps
  // the previous llmPin in force.
  //
  // The pin is also written through to ``/api/sessions/{id}/model``. It
  // belongs to the session, not to this device: a conversation resumed
  // from the CLI, another client, or a channel has to answer with the
  // model chosen here. Local state moves first so the chip responds
  // instantly, and rolls back if the server refuses (unregistered or
  // disabled model) so the chip never claims a model that is not in use.
  const handleSelectModel = useCallback((modelId: string | undefined) => {
    if (!ws || !connected || writingModel.current || activeSessionRef.current?.isProcessing) return;
    const sessionId = activeSessionId ?? startNewSession();
    const previous = useChat.getState().sessions.find(session => session.id === sessionId)?.llmPin;
    if (previous === modelId) return;
    const scope = currentAgentScope();
    const current = () => scope === currentAgentScope() && useConnection.getState().ws === ws;
    modelPinMutation.current += 1;
    writingModel.current = true;
    setModelSwitchPending(true);
    setLlmPin(sessionId, modelId);
    setModelPinError(null);
    if (!ws.collaboration) ws.sendSessionClose(sessionId);
    void (async () => {
      try {
        if (ws.collaboration) await ws.sendSharedCommand(sessionId, '/model ' + (modelId || 'auto'));
        else if (modelId) await pinSessionModel(sessionId, modelId);
        else await unpinSessionModel(sessionId);
      } catch (e) {
        if (!current()) return;
        const message = isAgentUnreachable(e)
          ? 'your agent is offline. Reconnect, then pick the model again.'
          : e instanceof Error ? e.message : String(e);
        setLlmPin(sessionId, previous);
        if (useChat.getState().activeSessionId === sessionId) setModelPinError(message);
        if (!ws.collaboration) ws.sendSessionClose(sessionId);
      } finally {
        writingModel.current = false;
        setModelSwitchPending(false);
      }
    })();
  }, [ws, connected, activeSessionId, setLlmPin, startNewSession]);

  // Reconcile the chip with the server's pin whenever a session becomes
  // active: it may have been pinned from another client, or by a `/model`
  // command in a channel, and the chip must show what will actually run.
  useEffect(() => {
    if (!activeSessionId || !connected || writingModel.current) return;
    const sessionId = activeSessionId;
    const mutation = modelPinMutation.current;
    let cancelled = false;
    (async () => {
      try {
        const pin = await getSessionModelPin(sessionId);
        if (cancelled || mutation !== modelPinMutation.current) return;
        setLlmPin(sessionId, pin.runtime_id ?? undefined);
      } catch (e) {
        // A session the server has never seen 404s here — that is not an
        // error, it just has no pin yet. Leave local state alone.
        console.debug('[chat] no server-side model pin for', sessionId, e);
      }
    })();
    return () => { cancelled = true; };
  }, [activeSessionId, connected, setLlmPin]);

  // Serialize a session's transcript to a Markdown document and
  // trigger a browser download. Skips tool rows (they're noisy and
  // tend to be JSON dumps), keeps user + assistant turns + the model
  // attribution line.
  const exportSessionAsMarkdown = useCallback((sessionId: string) => {
    if (Platform.OS !== 'web') return;
    if (typeof document === 'undefined') return;
    const ses = sessions.find((s) => s.id === sessionId);
    if (!ses) return;
    const lines: string[] = [`# ${ses.title}`, ''];
    for (const m of ses.messages) {
      if (m.role === 'tool') continue;
      if (m.role === 'user') {
        lines.push('## You', '', transcriptBody(m), '');
      } else if (m.role === 'assistant') {
        const tag = m.model ? `## OpenAgent (${m.model})` : '## OpenAgent';
        lines.push(tag, '', transcriptBody(m), '');
      }
    }
    const blob = new Blob([lines.join('\n')], { type: 'text/markdown;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `${ses.title.replace(/[^a-z0-9-_.\s]/gi, '_')}.md`;
    a.style.display = 'none';
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(() => URL.revokeObjectURL(url), 200);
  }, [sessions]);

  // Edit a previous user message and re-fire the turn from that
  // point. The store truncates everything after the edited message so
  // the new assistant reply lands on a clean tail (ChatGPT convention).
  const handleEditUser = useCallback((messageId: string, newText: string) => {
    const conn = wsRef.current;
    const sid = activeSessionIdRef.current;
    const ses = activeSessionRef.current;
    if (!conn || !sid) return;
    const original = ses?.messages.find((message) => message.id === messageId);
    const attachments = original?.attachments;
    // Shared history belongs to every participant; a correction is a new turn.
    sendTypedChat(conn, sid, newText, {
      legacyEditMessageId: messageId,
      llmPin: ses?.llmPin,
      systemPrompt: ses?.systemPrompt,
      attachments,
    });
  }, []);

  // Cancel an in-flight assistant turn for the active session. Turns run
  // inside a server-side StreamSession whose cancel verb is the
  // ``interrupt`` frame (barge-in) — NOT the legacy ``command:stop``,
  // which targets a separate, unused queue and silently does nothing.
  // sendInterrupt routes to _cancel_active_turn so streaming + tool
  // execution actually halt and the server emits a terminal turn so the
  // composer un-sticks. ``reason: 'manual'`` = an explicit user stop.
  const handleStop = useCallback(() => {
    if (!ws || !activeSessionId) return;
    ws.sendInterrupt(activeSessionId, 'manual');
  }, [ws, activeSessionId]);

  // Resend the most recent user message verbatim (with its original
  // attachments). Used by the Regenerate button on the last assistant
  // bubble. Walks back from the tail to find the most recent
  // ``role: 'user'``; everything after it stays in the transcript so
  // the user can compare old vs new — ChatGPT-style.
  const handleRegenerate = useCallback(() => {
    const conn = wsRef.current;
    const sid = activeSessionIdRef.current;
    const ses = activeSessionRef.current;
    if (!conn || !sid || !ses) return;
    const lastUser = [...ses.messages].reverse().find((m) => m.role === 'user');
    if (!lastUser) return;
    sendTypedChat(conn, sid, lastUser.text, {
      llmPin: ses.llmPin,
      systemPrompt: ses.systemPrompt,
      attachments: lastUser.attachments,
    });
  }, []);

  // Up/Down recall — walk the user-message history when composer is
  // empty (or caret at boundary). Index = position from the tail.
  const recallIdxRef = useRef<number | null>(null);
  const userMessages = useMemo(
    () => (activeSession ? activeSession.messages.filter((m) => m.role === 'user') : []),
    [activeSession?.messages],
  );
  const recallPrev = useCallback(() => {
    if (!userMessages.length) return;
    const cur = recallIdxRef.current;
    const next = cur === null ? userMessages.length - 1 : Math.max(0, cur - 1);
    recallIdxRef.current = next;
    setInput(userMessages[next].text);
  }, [userMessages]);
  const recallNext = useCallback(() => {
    const cur = recallIdxRef.current;
    if (cur === null) return;
    const next = cur + 1;
    if (next >= userMessages.length) {
      recallIdxRef.current = null;
      setInput('');
      return;
    }
    recallIdxRef.current = next;
    setInput(userMessages[next].text);
  }, [userMessages]);

  // Type-to-focus: a printable keystroke anywhere on the focused chat
  // screen jumps into the composer and starts typing it — like Slack /
  // Discord / Telegram. Web/desktop only; native has no global key stream.
  useFocusEffect(
    useCallback(() => {
      if (Platform.OS !== 'web' || typeof window === 'undefined') return;
      const onKey = (e: KeyboardEvent) => {
        // Leave shortcuts, IME composition and non-printing keys alone.
        if (e.metaKey || e.ctrlKey || e.altKey || e.isComposing) return;
        // Only single printable characters; keep Space free to scroll.
        if (e.key.length !== 1 || e.key === ' ') return;
        // Don't hijack a keystroke already destined for a field.
        const el = document.activeElement as HTMLElement | null;
        const tag = el?.tagName?.toLowerCase();
        if (tag === 'input' || tag === 'textarea' || tag === 'select' || el?.isContentEditable) return;
        const ta = composerInputRef.current as HTMLTextAreaElement | null;
        // Bail when the composer isn't on screen (no session / hidden tab).
        if (!ta || ta.offsetParent === null) return;
        e.preventDefault();
        ta.focus();
        recallIdxRef.current = null;
        setInput((prev) => prev + e.key);
      };
      window.addEventListener('keydown', onKey);
      return () => window.removeEventListener('keydown', onKey);
    }, []),
  );

  const swState: SoundWavesState =
    audioState === 'playing' ? 'speaking'
    : activeSession?.isProcessing ? 'processing'
    : vadState === 'listening' ? 'listening'
    : 'idle';

  const caption = micError ? `Mic ${micError}`
    : swState === 'speaking' ? 'Speaking…'
    : swState === 'processing' ? (activeSession?.isReasoning ? 'Reasoning…' : 'Thinking…')
    : swState === 'listening' ? 'Listening…'
    : 'Speak any time';

  const runLoopCommand = async (sessionId: string, arg: string | undefined) => {
    const notice = (text: string) =>
      useChat.getState().handleServerMessage({ type: 'command_result', text, session_id: sessionId } as any);
    try {
      const value = (arg ?? '').trim();
      if (!value || value === 'list' || value === 'status') {
        const loops = await getSessionLoops(sessionId);
        notice(loops.length
          ? ['Loops in this conversation:', ...loops.map((t) =>
              `• ${describeLoopCron(t.cron_expression)}${t.enabled ? '' : ' (paused)'}: ${t.prompt.slice(0, 120)}`)].join('\n')
          : 'No loops in this conversation. Usage: /loop 30m <prompt> | /loop stop');
        return;
      }
      if (value === 'stop') {
        const loops = await getSessionLoops(sessionId);
        await Promise.all(loops.map((t) => deleteScheduledTask(t.id)));
        notice(loops.length ? `Stopped ${loops.length} loop${loops.length === 1 ? '' : 's'}.` : 'No loops to stop.');
        return;
      }
      const [interval, ...rest] = value.split(/\s+/);
      const task = await createSessionLoop(sessionId, interval, rest.join(' '));
      notice(`Loop added: ${describeLoopCron(task.cron_expression)} in this conversation — ${task.prompt.slice(0, 120)}\n`
        + 'Manage it in the session panel or with /loop stop.');
    } catch (error: any) {
      notice(`/loop failed: ${error?.message ?? error}`);
    }
  };

  const handleSend = () => {
    recallIdxRef.current = null;
    if (!ws || !activeSessionId || writingModel.current) return;
    if (pendingFiles.some(file => file.error || file.uploading || (!file.attachment && !file.remotePath))) return;
    const text = input.trim();
    const sendableFiles = pendingFiles;
    if (!text && sendableFiles.length === 0) return;

    // Intercept gateway slash-commands typed with an argument (e.g.
    // "/model claude-opus", "/compact"). Commands whose ``action`` is
    // defined in slashCommands fire immediately on autocomplete selection
    // and never reach here; commands without ``action`` (model, help) get
    // their "/name " template inserted and the user types the rest — that
    // fully-formed "/name arg" arrives here. Route as a COMMAND frame so
    // the server's _handle_command branch runs instead of the agent.
    if (text.startsWith('/') && sendableFiles.length === 0) {
      const spaceIdx = text.indexOf(' ');
      const cmdName = (spaceIdx === -1 ? text.slice(1) : text.slice(1, spaceIdx)).toLowerCase();
      const cmdArg = spaceIdx === -1 ? undefined : text.slice(spaceIdx + 1).trim() || undefined;
      // Only intercept known gateway commands — unknown "/foo" text still
      // goes to the agent as a normal message.
      const GATEWAY_COMMANDS = new Set([
        'compact', 'model', 'new', 'clear', 'reset', 'stop',
        'status', 'queue', 'usage', 'context', 'update', 'restart', 'help', 'goal',
      ]);
      if (GATEWAY_COMMANDS.has(cmdName)) {
        ws.sendCommand(cmdName as any, activeSessionId, cmdArg);
        setInput('');
        return;
      }
      // /loop <interval> <prompt> | /loop stop — a scheduled task that runs
      // inside this conversation (POST /api/scheduled-tasks with session_id).
      if (cmdName === 'loop' && activeSessionId) {
        setInput('');
        void runLoopCommand(activeSessionId, cmdArg);
        return;
      }
    }

    const attachments: Attachment[] = sendableFiles.flatMap((f) => {
      if (f.attachment) return [f.attachment];
      return f.remotePath ? [{ type: f.kind, path: f.remotePath, filename: f.filename }] : [];
    });

    if (!sendTypedChat(ws, activeSessionId, text, {
      llmPin: activeSession?.llmPin,
      systemPrompt: activeSession?.systemPrompt,
      attachments,
    })) return;
    // Sending always returns to the live tail, even from deep history.
    transcript.resetToTail();
    scrollToBottom(false);
    setInput('');
    setPendingFiles((prev) => prev.filter(file => !sendableFiles.some(sent => sent.id === file.id)));
  };

  const handleFilePick = async () => {
    const draft = uploadDraft();
    const key = attachmentDraftKey(draft.accountId, draft.sessionId);
    if (isDesktop && window.desktop?.pickFiles && window.desktop?.readFile) {
      const scope = currentAgentScope();
      type Picked = Awaited<ReturnType<NonNullable<typeof window.desktop.pickFiles>>>[number];
      let picked: Picked[] = [];
      try {
        picked = await window.desktop.pickFiles();
      } catch (e: any) {
        console.error('Native picker failed:', e);
        return;
      }
      if (!picked.length || scope !== currentAgentScope() || draft.accountId !== useConnection.getState().activeAccountId) return;

      // Reject oversized files before we spawn an in-flight chip — the
      // ``dialog:readFile`` IPC would otherwise refuse them with a
      // generic "readFile: too big" string and surface as a useless
      // error chip. Doing it here puts the actual size + the limit in
      // front of the user.
      const oversized = picked.filter((p) => p.size > 0 && p.size > p.maxBytes);
      const okPicked = picked.filter((p) => !(p.size > 0 && p.size > p.maxBytes));
      if (oversized.length) {
        updateDraftFiles(key, (prev) => [
          ...prev,
          ...oversized.map((p) => ({
            id: newPendingFileId(),
            filename: p.filename,
            kind: p.kind,
            error: `File too large (${(p.size / 1024 / 1024).toFixed(1)} MB; limit ${Math.round(p.maxBytes / 1024 / 1024)} MB)`,
          })),
        ]);
      }
      if (!okPicked.length) return;

      const readFile = window.desktop.readFile;
      for (const meta of okPicked) {
        const id = newPendingFileId();
        updateDraftFiles(key, prev => [...prev, { id, filename: meta.filename, kind: meta.kind, uploading: true }]);
        runUpload(id, meta.filename, meta.kind, async () => {
          const bytes = await readFile(meta.path);
          return new File([bytes as BlobPart], meta.filename, {
            type: guessMimeType(meta.filename, meta.kind),
          });
        }, draft, undefined, scope);
      }
      return;
    }

    if (isDesktop && window.desktop?.pickFiles) {
      try {
        const picked = await window.desktop.pickFiles();
        if (picked.length && draft.accountId === useConnection.getState().activeAccountId) {
          updateDraftFiles(key, (prev) => [
            ...prev,
            ...picked.map((f) => ({
              id: newPendingFileId(),
              filename: f.filename,
              remotePath: f.path,
              kind: f.kind,
            })),
          ]);
        }
      } catch (e: any) {
        console.error('Native picker failed:', e);
      }
      return;
    }

    if (Platform.OS !== 'web') return;

    const fileInput = document.createElement('input');
    fileInput.type = 'file';
    fileInput.multiple = true;
    fileInput.accept = 'image/*,.pdf,.txt,.md,.csv,.json,.py,.js,.ts,.yaml,.yml,.log';
    fileInput.style.display = 'none';
    document.body.appendChild(fileInput);
    fileInput.onchange = async () => {
      const files = Array.from(fileInput.files || []);
      document.body.removeChild(fileInput);
      await uploadBrowserFiles(files, draft);
    };
    fileInput.click();
  };

  const startRecording = async () => {
    if (Platform.OS !== 'web') return;
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      const recorder = new MediaRecorder(stream, { mimeType: 'audio/webm' });
      chunksRef.current = [];
      recorder.ondataavailable = (e) => {
        if (e.data.size > 0) chunksRef.current.push(e.data);
      };
      recorder.onstop = async () => {
        stream.getTracks().forEach((t) => t.stop());
        const blob = new Blob(chunksRef.current, { type: 'audio/webm' });
        if (!blob.size) return;
        // Dictation: the clip becomes text in the composer, which the user
        // reviews and sends like typed text. No audio file is attached and
        // nothing is sent on its own.
        setTranscribing(true);
        try {
          const language = voiceLanguage && voiceLanguage !== 'auto' ? voiceLanguage : undefined;
          const text = await transcribeAudio(blob, { language });
          if (text) {
            setInput((prev) => (prev.trim() ? `${prev.replace(/\s+$/, '')} ${text}` : text));
            composerInputRef.current?.focus?.();
          }
        } catch (e: any) {
          console.error('Dictation failed:', e);
        } finally {
          setTranscribing(false);
        }
      };
      mediaRecorderRef.current = recorder;
      recorder.start();
      setRecording(true);
    } catch (e) {
      console.error('Mic access denied:', e);
    }
  };

  const stopRecording = () => {
    if (mediaRecorderRef.current && recording) {
      mediaRecorderRef.current.stop();
      mediaRecorderRef.current = null;
      setRecording(false);
    }
  };

  const toggleWebcam = useCallback(async () => {
    if (!ws) return;
    if (webcamHandleRef.current) {
      webcamHandleRef.current.stop();
      webcamHandleRef.current = null;
      setWebcamOn(false);
      log('webcam.stop');
      return;
    }
    if (!activeSessionIdRef.current) return;
    try {
      const handle = await startWebcamCapture(
        (b64, w, h) => {
          const sid = activeSessionIdRef.current;
          if (!sid) return;
          ws.sendVideoFrame(sid, 'webcam', b64, { width: w, height: h });
        },
        { fps: 1 },
      );
      webcamHandleRef.current = handle;
      setWebcamOn(true);
      log('webcam.start');
    } catch (e) {
      log('webcam.error', { error: String(e) });
    }
  }, [ws]);

  const toggleScreen = useCallback(async () => {
    if (!ws) return;
    if (screenHandleRef.current) {
      screenHandleRef.current.stop();
      screenHandleRef.current = null;
      setScreenOn(false);
      log('screen.stop');
      return;
    }
    if (!activeSessionIdRef.current) return;
    try {
      const handle = await startScreenCapture(
        (b64, w, h) => {
          const sid = activeSessionIdRef.current;
          if (!sid) return;
          ws.sendVideoFrame(sid, 'screen', b64, { width: w, height: h });
        },
        { fps: 1 },
      );
      screenHandleRef.current = handle;
      setScreenOn(true);
      log('screen.start');
    } catch (e) {
      log('screen.error', { error: String(e) });
    }
  }, [ws]);

  const videoSupported = browserAvailable
    && typeof navigator !== 'undefined'
    && !!navigator.mediaDevices?.getUserMedia;
  const screenSupported = videoSupported
    && typeof navigator.mediaDevices?.getDisplayMedia === 'function';

  // Local handlers for the commands this client services itself. These are
  // NOT the catalogue — the catalogue comes from the gateway's registry
  // (`/api/commands`), which exists so a rich client does not hardcode the
  // list and drift from it. A command the server grows appears here on its
  // own; these entries only say "when it fires, run this locally instead of
  // sending it down the socket".
  //
  // `export` and `system` have no server counterpart: they act purely on
  // client state, so they are appended to whatever the registry returns.
  const localCommands: SlashCommand[] = [
    {
      name: 'new',
      description: 'Start a new chat',
      action: startNewSession,
    },
    {
      name: 'clear',
      description: 'Clear the active session transcript',
      action: () => {
        if (activeSessionId) ws?.sendCommand('clear', activeSessionId);
      },
    },
    {
      name: 'stop',
      description: 'Stop the current generation',
      action: handleStop,
    },
    {
      name: 'help',
      description: 'Ask the agent what it can do',
    },
    {
      name: 'compact',
      description: 'Compress conversation history to free up context',
      action: () => {
        if (activeSessionId) ws?.sendCommand('compact', activeSessionId);
      },
    },
    {
      name: 'context',
      description: 'Show this conversation’s context-window usage',
      // The panel is always visible; this forces an immediate refresh (the
      // command_result carries the fresh breakdown, applied in _layout.tsx).
      action: () => {
        if (activeSessionId) ws?.sendCommand('context', activeSessionId);
      },
    },
    {
      name: 'model',
      description: 'Switch the model for this conversation',
      // Opens the composer's model picker instead of inserting "/model "
      // for the user to type a runtime id by hand.
      argSource: 'models',
    },
    {
      // No action: the composer inserts "/loop " so the interval and prompt
      // can be typed; handleSend creates the loop.
      name: 'loop',
      description: 'Run a prompt in this conversation on a schedule: /loop 30m <prompt> | /loop stop',
    },
    {
      name: 'export',
      description: 'Export this conversation as Markdown',
      action: () => { if (activeSessionId) exportSessionAsMarkdown(activeSessionId); },
    },
    {
      name: 'system',
      description: 'Set a system prompt for this session',
      action: () => {
        if (!activeSessionId) return;
        if (Platform.OS !== 'web' || typeof window === 'undefined') return;
        const current = activeSession?.systemPrompt ?? '';
        const next = window.prompt(
          'System prompt for this session (leave empty to clear):',
          current,
        );
        if (next === null) return;
        setSystemPrompt(activeSessionId, next.trim());
        if (ws) ws.sendSessionClose(activeSessionId);
      },
    },
  ];

  // The gateway's registry, merged with the local handlers above.
  // Falls back to the local list alone if the fetch fails, so losing the
  // gateway degrades the menu instead of emptying it.
  const slashCommands: SlashCommand[] = useMemo(() => {
    const localByName = new Map(localCommands.map((c) => [c.name, c]));
    if (!gatewayCommands) return localCommands;
    const merged: SlashCommand[] = [];
    for (const spec of gatewayCommands) {
      // `menu_visible: false` marks an alias the menu should not repeat
      // (`reset` duplicates `clear`, `queue` duplicates `status`).
      if (!spec.menu_visible) continue;
      const local = localByName.get(spec.name);
      merged.push({
        name: spec.name,
        // The server's description is the canonical wording; a local entry
        // only overrides it when it describes a different, client-side act.
        description: local?.description ?? spec.description,
        // No local handler → send it down the socket. Scope matters: the
        // agent-wide commands must go WITHOUT a session_id, while the
        // conversation-scoped ones must carry it so other chat tabs stay
        // intact. The registry doesn't express scope, so the client decides
        // — and defaults an unknown new command to session-scoped, which is
        // the safer wrong answer of the two.
        // A command that takes free text (``/goal <objective>``) has no
        // immediate action: the composer inserts "/name " and the typed
        // argument reaches handleSend, which routes it as a command.
        action: local?.action ?? (TEXT_ARGUMENT_COMMANDS.has(spec.name) ? undefined : () => {
          if (AGENT_WIDE_COMMANDS.has(spec.name)) ws?.sendCommand(spec.name);
          else if (activeSessionId) ws?.sendCommand(spec.name, activeSessionId);
        }),
        argSource: (spec.arg_source === 'models' ? 'models' : undefined),
      });
      localByName.delete(spec.name);
    }
    // Whatever the registry did not claim is client-only — keep it.
    for (const leftover of localByName.values()) merged.push(leftover);
    return merged;
  }, [gatewayCommands, localCommands, activeSessionId, ws]);

  // Composer model-picker rows. Memoized on the raw catalogue so a keystroke
  // (which re-renders this screen) doesn't rebuild a fresh array each time and
  // hand the composer a new ``modelOptions`` reference.
  // Per provider, the headroom of the account that would serve the NEXT
  // request: the least-used account that is not rate-limited. That is the
  // number that decides whether a model is usable right now — an average
  // across accounts would hide one exhausted account behind a fresh one.
  const providerHints = useMemo(() => {
    const out = new Map<string, { hint: string; tone: 'ok' | 'warn' | 'bad' | undefined }>();
    for (const p of accounts ?? []) {
      if (!p.accounts.length) continue;
      const usable = p.accounts.filter(account => account.enabled !== false && accountState(account) === 'ok' && !accountAtLimit(account));
      if (usable.length === 0) {
        // Everything is cooling down: say when the earliest one returns.
        const soonest = p.accounts
          .map((a) => a.cooldown_remaining_s
            ?? (a.limited_until_ms ? (a.limited_until_ms - Date.now()) / 1000 : null))
          .filter((v): v is number => typeof v === 'number' && v > 0)
          .sort((a, b) => a - b)[0];
        out.set(p.provider, {
          hint: soonest ? `limited · ${formatDuration(soonest)}` : 'limited',
          tone: 'bad',
        });
        continue;
      }
      const withQuota = usable.map(quotaWindows).filter(windows => windows.length > 0)
        .map(windows => Math.max(...windows.map(window => window.usedPercent)));
      if (withQuota.length === 0) {
        // No upstream quota to report — say "available", never a fake 100%.
        out.set(p.provider, { hint: 'available', tone: 'ok' });
        continue;
      }
      const left = 100 - Math.min(...withQuota);
      out.set(p.provider, {
        hint: `${Math.round(left)}% left`,
        tone: left <= 10 ? 'bad' : left <= 30 ? 'warn' : 'ok',
      });
    }
    return out;
  }, [accounts]);

  const modelOptions = useMemo(() => llmModels.flatMap(model => {
    const provider = accounts?.find(row => row.provider_id === model.provider_id || row.provider === model.provider_name);
    const hint = providerHints.get(model.provider_name);
    return chatModelChoices(model, llmModels, provider?.accounts).map(choice => ({
      ...choice, accountHint: hint?.hint, accountTone: hint?.tone,
    }));
  }), [accounts, llmModels, providerHints]);

  const hasUnconfirmedTurn = pending?.some(message =>
    message.delivery === 'pending' || message.delivery === 'checking' || message.delivery === 'unconfirmed');
  const canHandoff = openHandoff && draftAccountId && activeSession && hasOtherAgents && connected
    && !activeSession.isProcessing && !activeSession.accessRevoked && !hasUnconfirmedTurn && !modelSwitchPending
    && (displayMessages.some(message => (message.role === 'user' || message.role === 'assistant') && !!message.text) || !!input.trim());
  const handleHandoff = useCallback(() => {
    const session = activeSessionRef.current;
    if (!session || !draftAccountId || !openHandoff || !sessionReadGuard(session.id)()) return;
    const unresolved = unconfirmedMessages(session.outbound, session.messages);
    const text = sessionHandoffDraft(mergeOutboundTranscript(session.messages, unresolved), inputValueRef.current);
    if (text) openHandoff({ accountId: draftAccountId, sessionId: session.id, text });
  }, [draftAccountId, openHandoff]);

  return (
    <SessionDetailsDrawerShell header={<WorkspaceHeader title="Chat" left={headerLeft} right={headerRight} />}>
      <View style={[styles.chatArea, { paddingTop: headerInset }]}>
        {dragActive && (
          <View style={styles.dropOverlay} pointerEvents="none">
            <View style={styles.dropPanel}>
              <Feather name="upload-cloud" size={32} color={colors.primary} />
              <Text style={styles.dropTitle}>Drop to attach</Text>
              <Text style={styles.dropSub}>
                Files will be uploaded and added to the next message.
              </Text>
            </View>
          </View>
        )}
        {activeSession ? (
          <>
            {/* TTS banner */}
            {voiceOn && hasTts === false && (
              <View style={styles.banner} accessibilityRole="alert">
                <Feather name="volume-x" size={13} color={colors.error} />
                <Text style={styles.bannerText}>
                  No TTS model configured — replies will be text-only. Add a{' '}
                  <Text style={styles.bannerStrong}>kind=tts</Text> row in Models to hear spoken replies.
                </Text>
              </View>
            )}

            {/* Voice bar */}
            {voiceOn && (
              <View style={styles.voiceBar}>
                <View style={styles.voiceBarLeft}>
                  <SoundWaves level={energy} state={swState} bars={5} maxHeight={28} />
                  <Text style={styles.voiceCaption}>{caption}</Text>
                </View>
                <View style={styles.voiceBarRight}>
                  {videoSupported && (
                    <TouchableOpacity
                      style={[styles.voiceIconBtn, webcamOn && styles.voiceIconBtnActive]}
                      onPress={toggleWebcam}
                      accessibilityLabel={webcamOn ? 'Stop webcam' : 'Share webcam'}
                    >
                      <Feather
                        name={webcamOn ? 'video' : 'video-off'}
                        size={12}
                        color={webcamOn ? colors.text : colors.textSecondary}
                      />
                    </TouchableOpacity>
                  )}
                  {screenSupported && (
                    <TouchableOpacity
                      style={[styles.voiceIconBtn, screenOn && styles.voiceIconBtnActive]}
                      onPress={toggleScreen}
                      accessibilityLabel={screenOn ? 'Stop screen share' : 'Share screen'}
                    >
                      <Feather
                        name={screenOn ? 'monitor' : 'cast'}
                        size={12}
                        color={screenOn ? colors.text : colors.textSecondary}
                      />
                    </TouchableOpacity>
                  )}
                </View>
              </View>
            )}

            {(webcamOn || screenOn) && voiceOn && (
              <Text style={styles.shareBadge}>
                Sharing: {[webcamOn && 'webcam', screenOn && 'screen'].filter(Boolean).join(' + ')}
              </Text>
            )}

            <View style={styles.transcriptArea}>
            <ScrollView
              testID="chat-transcript"
              ref={scrollRef}
              // Pull up behind the transparent header (its empty top padding
              // is transparent, so any banners above still show through) and
              // pad the content so the first message clears the header.
              style={[styles.messages, { marginTop: -headerInset }]}
              contentContainerStyle={[styles.messagesContent, { paddingTop: headerInset + 12 }]}
              onScroll={handleTranscriptScroll}
              {...scrollInteraction}
              onContentSizeChange={handleTranscriptContentSize}
              onLayout={handleTranscriptLayout}
              scrollEventThrottle={16}
              // Always show the scrollbar so the user sees there's
              // scrollable content even when the transcript is short.
              // @ts-ignore — RN Web prop, no-op on native
              persistentScrollbar
            >
              <View style={styles.messagesInner}>
                {(activeSession.parentSessionId || (activeSession.origin && activeSession.origin !== 'chat')) ? (
                  (() => {
                    const parent = sessions.find((s) => s.id === activeSession.parentSessionId);
                    const originName = activeSession.origin && activeSession.origin !== 'chat'
                      ? activeSession.origin : 'parent';
                    const label = parent
                      ? `${originName} · ${parent.title}`
                      : `${originName}${activeSession.originLabel ? ` · ${activeSession.originLabel}` : ''}`;
                    return (
                      <TouchableOpacity
                        disabled={!parent}
                        onPress={() => parent && openChildSession(parent.id)}
                        style={{
                          flexDirection: 'row', alignItems: 'center', gap: 6,
                          paddingVertical: 6, paddingHorizontal: 8, marginBottom: 4,
                          alignSelf: 'flex-start', borderRadius: 6,
                        }}
                        accessibilityRole="button"
                        accessibilityLabel="Back to parent session"
                      >
                        <Feather name="corner-up-left" size={12} color={colors.textMuted} />
                        <Text style={{
                          color: colors.textMuted, fontSize: 11,
                          textTransform: 'uppercase', letterSpacing: 0.5,
                        }} numberOfLines={1}>{label}</Text>
                      </TouchableOpacity>
                    );
                  })()
                ) : null}
                {displayMessages.length === 0 && transcriptLoading && (
                  // An existing conversation is still loading: never present
                  // it as a new, empty one.
                  <View style={styles.skeletonInner} accessibilityLabel="Loading conversation">
                    <View style={styles.skeletonTurn}>
                      <Skeleton width={64} height={11} />
                      <SkeletonLines lines={2} lastWidth="70%" />
                    </View>
                    <View style={styles.skeletonTurn}>
                      <Skeleton width={88} height={11} />
                      <SkeletonLines lines={3} lastWidth="45%" />
                    </View>
                  </View>
                )}
                {displayMessages.length === 0 && !transcriptLoading && transcriptLoadError && (
                  <View style={styles.heroEmpty}>
                    <Text style={styles.heroTitle}>Couldn't load this conversation</Text>
                    <Text style={styles.heroSub}>{transcriptLoadError}</Text>
                    <TouchableOpacity
                      style={styles.suggestedChip}
                      onPress={() => { void loadInitialTranscript(activeSession.id); }}
                      accessibilityRole="button"
                    >
                      <Feather name="refresh-cw" size={11} color={colors.primary} />
                      <Text style={styles.suggestedLabel}>Retry</Text>
                    </TouchableOpacity>
                  </View>
                )}
                {displayMessages.length === 0 && !transcriptLoading && !transcriptLoadError && (
                  <View style={styles.heroEmpty}>
                    <BrandLogo size={84} />
                    <Text style={styles.heroTitle}>At your service</Text>
                    <Text style={styles.heroSub}>
                      Ask a question, request a task, or attach a file.
                    </Text>
                    <View style={styles.suggestedRow}>
                      {SUGGESTED_PROMPTS.map((p) => (
                        <TouchableOpacity
                          key={p.label}
                          style={styles.suggestedChip}
                          onPress={() => setInput(p.prompt)}
                          // @ts-ignore
                          {...(Platform.OS === 'web' ? { className: 'oa-hover-lift' } : {})}
                        >
                          <Feather name={p.icon as any} size={11} color={colors.primary} />
                          <Text style={styles.suggestedLabel}>{p.label}</Text>
                        </TouchableOpacity>
                      ))}
                    </View>
                  </View>
                )}
                <ResponseDraft.Provider value={insertResponseDraft}>
                <MessageList
                  sessionId={activeSession.id}
                  messages={displayMessages}
                  isProcessing={activeSession.isProcessing || awaitingReply}
                  isReasoning={activeSession.isReasoning}
                  onRegenerate={handleRegenerate}
                  onEditUser={handleEditUser}
                  onDismissFailedSend={dismissFailedSend}
                  onRetryFailedSend={retryFailedSend}
                  onFork={canFork ? handleFork : undefined}
                  onOpenChild={openChildSession}
                  onOpenRun={openRun}
                  onOpenMemory={openMemory}
                  currentUserHandle={currentUserHandle}
                  anchorMessageId={anchorMessage}
                  anchorToolInvocationId={anchorToolInvocation}
                  onAnchorLayout={(y) => scrollRef.current?.scrollTo({ y: Math.max(0, y - 96), animated: true })}
                  controller={transcript}
                  scrollRef={scrollRef}
                  loadedRanges={activeSession.loadedRanges}
                  hasMoreBefore={activeSession.messageWindow?.hasMoreBefore}
                  loadPage={handleLoadPage}
                />
                </ResponseDraft.Provider>
              </View>
            </ScrollView>
            {!activeSession.accessRevoked ? (
              <TurnRail
                sessionId={activeSession.id}
                messages={displayMessages}
                controller={transcript}
                currentUserHandle={currentUserHandle}
              />
            ) : null}
            <TranscriptLoadingPill controller={transcript} />
            </View>

            {activeSession.systemPrompt ? (
              <View style={styles.systemHint}>
                <Feather name="settings" size={10} color={colors.textMuted} />
                <Text style={styles.systemHintText} numberOfLines={1}>
                  System: {activeSession.systemPrompt}
                </Text>
                <TouchableOpacity
                  onPress={() => {
                    if (!activeSessionId) return;
                    setSystemPrompt(activeSessionId, '');
                    if (ws) ws.sendSessionClose(activeSessionId);
                  }}
                  accessibilityLabel="Clear system prompt"
                >
                  <Feather name="x" size={10} color={colors.textMuted} />
                </TouchableOpacity>
              </View>
            ) : null}
            {(!isPinned || hasUnloadedTail(activeSession.loadedRanges)) && (
              <TouchableOpacity
                style={styles.jumpToBottom}
                onPress={jumpToLatest}
                accessibilityLabel="Jump to bottom"
                // @ts-ignore
                {...(Platform.OS === 'web' ? { className: 'oa-hover-lift oa-fade-in' } : {})}
              >
                <Feather name="chevron-down" size={14} color={colors.text} />
              </TouchableOpacity>
            )}

            {modelPinError && (
              <Notice style={styles.pinErrorBar} onDismiss={() => setModelPinError(null)}>
                {`Could not switch model — ${modelPinError}`}
              </Notice>
            )}
            {forkError && (
              <Notice style={styles.pinErrorBar} onDismiss={() => setForkError(null)}>{forkError}</Notice>
            )}
            {anchorError && (
              <Notice style={styles.pinErrorBar} onDismiss={() => setAnchorError(null)}>
                {anchorError}
              </Notice>
            )}

            <McpAppDraftReview scope={{accountId:draftAccountId??undefined,sessionId:activeSessionId??undefined}} scopeKey={`${draftAccountId}:${activeSessionId}`} onInsert={text=>setInput(current=>`${current}${current?'\n\n':''}${text}`)} />
            <MessageComposer
              inputRef={composerInputRef}
              inputMinHeight={isDesktop ? 68 : undefined}
              inputMaxHeight={isDesktop ? 192 : undefined}
              disabled={modelSwitchPending}
              topAccessory={activeSession && !activeSession.localDraft
                ? <SessionGoalBar key={activeSession.id} sessionId={activeSession.id} isProcessing={activeSession.isProcessing} />
                : undefined}
              input={input}
              onInputChange={(v) => {
                // Any manual edit invalidates the history-recall index.
                if (recallIdxRef.current !== null) recallIdxRef.current = null;
                setInput(v);
              }}
              processing={activeSession.isProcessing}
              onStop={handleStop}
              onRecallPrev={recallPrev}
              onRecallNext={recallNext}
              slashCommands={slashCommands}
              modelOptions={modelOptions}
              activeModelId={activeSession?.llmPin}
              onSelectModel={handleSelectModel}
              onOpenModelPicker={loadLlmModels}
              pendingFiles={pendingFiles}
              onRetryFile={(idx) => {
                const target = pendingFiles[idx];
                if (target?.retry) target.retry();
              }}
              onRemoveFile={(idx) => setPendingFiles(prev => prev.filter((_, i) => i !== idx))}
              onPickFile={(Platform.OS === 'web' || isDesktop) ? handleFilePick : undefined}
              onSend={handleSend}
              // Composer stays interactive while the agent is processing so
              // the user can send a steer / send-while-busy message mid-turn
              // (vision §2 — "fast bursts coalesced into a single turn"); the
              // server coalesces it into the in-flight turn. Stopping is still
              // one tap away via the Stop button (rendered while processing)
              // and the command palette.
              recording={Platform.OS === 'web' ? recording : undefined}
              placeholder={transcribing ? 'Transcribing…' : undefined}
              onStartRecord={startRecording}
              onStopRecord={stopRecording}
              alwaysListening={
                Platform.OS === 'web' ? voiceConfig.chatAlwaysListen : undefined
              }
              onToggleAlwaysListen={toggleAlwaysListen}
            />
            <ChatUsageBar
              key={`${draftAccountId}:${activeSession.id}`}
              context={activeSession.contextUsage}
              providers={accounts}
              models={llmModels}
              pin={activeSession.llmPin}
              canSwitch={connected && !activeSession.isProcessing && !modelSwitchPending && !hasUnconfirmedTurn}
              usageError={usageFailed === draftAccountId || !connected}
              onRefresh={refreshUsage}
              onSelectModel={handleSelectModel}
              onHandoff={canHandoff ? handleHandoff : undefined}
            />
          </>
        ) : !sessionsHydrated ? (
          // Sessions are still loading from the server — render the
          // transcript shell with shimmering placeholders so we land on
          // the page immediately instead of flashing "Standing by".
          <View style={styles.messages}>
            <View style={[styles.messagesInner, styles.skeletonInner]}>
              <View style={styles.skeletonTurn}>
                <Skeleton width={64} height={11} />
                <SkeletonLines lines={2} lastWidth="70%" />
              </View>
              <View style={styles.skeletonTurn}>
                <Skeleton width={88} height={11} />
                <SkeletonLines lines={3} lastWidth="45%" />
              </View>
              <View style={styles.skeletonTurn}>
                <Skeleton width={64} height={11} />
                <SkeletonLines lines={2} lastWidth="80%" />
              </View>
            </View>
          </View>
        ) : (
          <View style={styles.emptyState}>
            <BrandLogo size={96} />
            <Text style={styles.emptyTitle}>Standing by</Text>
            <Text style={styles.emptySub}>Select a session from the sidebar, or open a new one.</Text>
            <TouchableOpacity style={styles.emptyBtn} onPress={createSession}>
              <Feather name="plus" size={13} color={colors.text} />
              <Text style={styles.emptyBtnText}>New chat</Text>
            </TouchableOpacity>
          </View>
        )}
      </View>
    </SessionDetailsDrawerShell>
  );
}

const styles = StyleSheet.create({
  hostButton: { flexDirection: 'row', alignItems: 'center', gap: 5, maxWidth: 150, minHeight: 28, paddingHorizontal: 7 },
  hostLabel: { color: colors.textSecondary, flexShrink: 1, fontSize: 11 },
  headerMenuBtn: {
    width: 34, height: 34,
    alignItems: 'center', justifyContent: 'center',
    borderRadius: radius.md,
  },

  // Chat area
  chatArea: { flex: 1, flexDirection: 'column' },

  // TTS banner
  banner: {
    flexDirection: 'row', alignItems: 'center', gap: 8,
    paddingHorizontal: 16, paddingVertical: 9,
    backgroundColor: colors.errorSoft,
    borderBottomWidth: 1, borderBottomColor: colors.errorBorder,
  },
  bannerText: {
    flex: 1, fontSize: 12, color: colors.error, lineHeight: 17,
  },
  bannerStrong: { fontFamily: font.mono, fontWeight: '600' },

  // Voice bar
  voiceBar: {
    flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between',
    paddingHorizontal: 20, paddingVertical: 8,
    borderBottomWidth: 1, borderBottomColor: colors.borderLight,
    minHeight: 44,
  },
  voiceBarLeft: {
    flexDirection: 'row', alignItems: 'center', gap: 12,
  },
  voiceBarRight: {
    flexDirection: 'row', alignItems: 'center', gap: 4,
  },
  voiceCaption: {
    fontSize: 11, color: colors.textMuted,
    fontFamily: font.mono, letterSpacing: 0.6, textTransform: 'uppercase',
  },
  voiceIconBtn: {
    width: 24, height: 24, alignItems: 'center', justifyContent: 'center',
    borderRadius: radius.sm,
    borderWidth: 1, borderColor: colors.border,
    backgroundColor: colors.surface,
  },
  voiceIconBtnActive: {
    borderColor: colors.text,
    backgroundColor: colors.borderLight,
  },
  shareBadge: {
    fontSize: 10, color: colors.textSecondary,
    fontFamily: font.mono, letterSpacing: 0.4,
    textAlign: 'center', paddingVertical: 4,
    borderBottomWidth: 1, borderBottomColor: colors.borderLight,
  },

  transcriptArea: { flex: 1, minHeight: 0 },
  messages: { flex: 1 },
  messagesContent: { paddingVertical: 12, paddingBottom: 22 },
  messagesInner: { maxWidth: 760, width: '100%', alignSelf: 'center', paddingHorizontal: 20 },

  // Loading placeholder while sessions hydrate from the server.
  skeletonInner: { paddingTop: 28, gap: 28 },
  skeletonTurn: { gap: 10 },

  // Hero empty state
  heroEmpty: {
    alignItems: 'center', paddingVertical: 60, paddingHorizontal: 16,
  },
  heroGlyph: {
    fontSize: 26, color: colors.primary, marginBottom: 12,
    fontFamily: font.display,
  },
  heroLogo: {
    width: 56, height: 56, marginBottom: 14,
  },
  heroTitle: {
    fontSize: 20, fontWeight: '500', color: colors.text,
    letterSpacing: -0.4, marginBottom: 4,
    fontFamily: font.display,
  },
  heroSub: {
    fontSize: 13, color: colors.textMuted, textAlign: 'center',
    marginBottom: 22,
  },
  suggestedRow: {
    flexDirection: 'row', flexWrap: 'wrap', gap: 8,
    justifyContent: 'center', maxWidth: 520,
  },
  suggestedChip: {
    flexDirection: 'row', alignItems: 'center', gap: 6,
    paddingHorizontal: 12, paddingVertical: 7,
    borderRadius: radius.md,
    borderWidth: 1, borderColor: colors.border,
    backgroundColor: colors.surface,
  },
  suggestedLabel: {
    fontSize: 12, fontWeight: '500', color: colors.text,
  },
  systemHint: {
    flexDirection: 'row', alignItems: 'center', gap: 6,
    paddingHorizontal: 12, paddingVertical: 5,
    marginHorizontal: 20, marginBottom: 4,
    borderRadius: radius.sm,
    backgroundColor: colors.codeBg,
    borderWidth: 1, borderColor: colors.borderLight,
    maxWidth: 760, alignSelf: 'center', width: '100%',
  },
  systemHintText: {
    flex: 1, fontSize: 11, color: colors.textSecondary,
    fontFamily: font.mono,
  },
  jumpToBottom: {
    position: 'absolute',
    bottom: 88,
    alignSelf: 'center',
    width: 30, height: 30, borderRadius: 15,
    alignItems: 'center', justifyContent: 'center',
    backgroundColor: colors.surface,
    borderWidth: 1, borderColor: colors.border,
    zIndex: 5,
    shadowColor: colors.shadowColor,
    shadowOffset: { width: 0, height: 2 },
    shadowOpacity: 0.6,
    shadowRadius: 6,
    elevation: 3,
  },

  // Empty
  emptyState: {
    flex: 1, justifyContent: 'center', alignItems: 'center',
    paddingHorizontal: 32,
  },
  emptyTitle: {
    fontSize: 18, fontWeight: '500', color: colors.text,
    letterSpacing: -0.3, marginBottom: 4,
    fontFamily: font.display,
  },
  emptySub: {
    fontSize: 13, color: colors.textMuted, textAlign: 'center', marginBottom: 16,
  },
  emptyBtn: {
    flexDirection: 'row', alignItems: 'center', gap: 6,
    paddingHorizontal: 12, paddingVertical: 7,
    borderRadius: radius.md,
    borderWidth: 1, borderColor: colors.border,
    backgroundColor: colors.surface,
  },
  emptyBtnText: { fontSize: 12, fontWeight: '500', color: colors.text },

  // Drag-and-drop overlay (web/desktop only — see useEffect above).
  dropOverlay: {
    position: 'absolute',
    top: 0, left: 0, right: 0, bottom: 0,
    zIndex: 1000,
    backgroundColor: 'rgba(0,0,0,0.35)',
    alignItems: 'center', justifyContent: 'center',
    padding: 24,
  },
  dropPanel: {
    backgroundColor: colors.surface,
    borderRadius: radius.lg,
    borderWidth: 2, borderColor: colors.primary,
    paddingHorizontal: 32, paddingVertical: 28,
    alignItems: 'center', gap: 10,
    maxWidth: 420,
    // @ts-ignore — web-only dashed border
    ...(Platform.OS === 'web' ? { borderStyle: 'dashed' as any } : {}),
  },
  dropTitle: {
    fontSize: 16, fontWeight: '600', color: colors.text,
    fontFamily: font.display, letterSpacing: -0.3,
  },
  dropSub: {
    fontSize: 12, color: colors.textMuted, textAlign: 'center',
  },
  // Inline notice for a rejected model pin. Sits directly above the
  // composer so it reads as an answer to the chip the user just clicked.
  pinErrorBar: { marginHorizontal: 12, marginBottom: 6 },
});
