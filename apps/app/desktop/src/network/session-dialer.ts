/**
 * Authenticated dialer: opens cert-prefixed iroh streams to a target NodeId.
 *
 * Mirrors ``openagent/network/client/session.py:SessionDialer``. Each
 * ``openGatewayStream`` call writes ``u32(BE) cert_len || cert_wire``
 * to the new bi-stream's send half; the gateway side reads that prefix
 * before handing the stream to its HTTP/WS server.
 *
 * Connections are pooled per NodeId so multiple concurrent HTTP/WS
 * requests share one iroh connection. The cache stores the Promise,
 * not the resolved connection, so two simultaneous callers don't race
 * to open two connections.
 */
import { GATEWAY_ALPN } from './coordinator-rpc.js';
import { dialWithTimeout, DialTimeoutError } from './dial-helpers.js';
import type {
  IrohConnection,
  IrohBiStream,
  IrohEndpoint,
  IrohNodeAddr,
  IrohSendStream,
  IrohRecvStream,
} from './iroh-types.js';

export interface GatewayStream {
  send: IrohSendStream;
  recv: IrohRecvStream;
  targetNodeId: string;
  /** Half-close the send half — caller still drains recv. */
  closeSend(): Promise<void>;
  /** Called once the local socket or either transport ends. */
  release(reason: 'complete' | 'abandoned' | 'failed'): void;
}

// Match the identity dialer's setup budget. It does not cover HTTP bodies.
const SETUP_TIMEOUT_MS = 12_000;
interface PoolEntry {
  dial: Promise<IrohConnection>;
  users: number;
}

function discard(bi: IrohBiStream): void {
  // Native reads can still be outstanding. Never wait for a reset to finish.
  void bi.recv.stop?.(0n).catch(() => {});
  void bi.send.reset?.(0n).catch(() => {});
}

export class SessionDialer {
  private readonly endpoint: IrohEndpoint;
  private certWire: Uint8Array;
  private readonly connections = new Map<string, PoolEntry>();
  // Includes retired entries until their last live stream releases them.
  private readonly owned = new Set<PoolEntry>();
  private closed = false;
  /** Per-target hint addresses (relay/UDP) seeded from tickets or the
   *  cert store. Lets ``endpoint.connect`` skip discovery for known peers. */
  private readonly addrHints: Map<string, IrohNodeAddr> = new Map();

  constructor(endpoint: IrohEndpoint, certWire: Uint8Array) {
    this.endpoint = endpoint;
    this.certWire = certWire;
  }

  /** Seed an address hint for a target. Subsequent dials to ``nodeId``
   *  use the supplied relay URL + direct addresses instead of relying
   *  on iroh discovery. Idempotent — last write wins. */
  setAddrHint(addr: IrohNodeAddr): void {
    this.addrHints.set(addr.nodeId, addr);
  }

  get cert(): Uint8Array {
    return this.certWire;
  }

  /**
   * Swap in a freshly-refreshed cert. In-flight streams keep using the
   * cert that was current when their connection was established; new
   * streams pick up the new cert immediately.
   */
  updateCert(newCertWire: Uint8Array): void {
    this.certWire = newCertWire;
  }

  /** A retry is safe only while establishing a stream, before any HTTP bytes. */
  async openGatewayStream(targetNodeId: string, signal?: AbortSignal): Promise<GatewayStream> {
    for (let attempt = 0; ; attempt++) {
      signal?.throwIfAborted();
      if (this.closed) throw new Error('Session dialer closed');
      const entry = this.acquire(targetNodeId);
      try {
        const bi = await this.handshake(entry, targetNodeId, signal);
        let released = false;
        return {
          send: bi.send,
          recv: bi.recv,
          targetNodeId,
          closeSend: async () => { await bi.send.finish?.(); },
          release: reason => {
            if (released) return;
            released = true;
            if (reason !== 'complete') discard(bi);
            this.release(targetNodeId, entry, reason === 'failed');
          },
        };
      } catch (error) {
        this.release(targetNodeId, entry, !signal?.aborted);
        if (attempt || signal?.aborted || this.closed) throw error;
      }
    }
  }

  private async handshake(entry: PoolEntry, nodeId: string, signal?: AbortSignal): Promise<IrohBiStream> {
    let bi: IrohBiStream | undefined;
    let abandoned = false;
    const setup = async () => {
      const conn = await entry.dial;
      if (abandoned || this.closed || conn.closeReason?.() != null) {
        throw new Error('Gateway connection closed');
      }
      bi = await conn.openBi();
      // openBi cannot be cancelled. A late stream must never send a prefix.
      if (abandoned) {
        discard(bi);
        throw new Error('Gateway stream abandoned');
      }
      signal?.throwIfAborted();
      if (this.closed) throw new Error('Session dialer closed');
      const cert = this.certWire;
      const prefix = new Uint8Array(4 + cert.length);
      new DataView(prefix.buffer).setUint32(0, cert.length, false);
      prefix.set(cert, 4);
      await bi.send.writeAll(prefix);
      return bi;
    };

    let timer: ReturnType<typeof setTimeout>;
    let abort: () => void;
    const stop = new Promise<never>((_, reject) => {
      timer = setTimeout(() => reject(new DialTimeoutError(nodeId, SETUP_TIMEOUT_MS)), SETUP_TIMEOUT_MS);
      abort = () => reject(signal?.reason);
      signal?.addEventListener('abort', abort, { once: true });
    });
    try {
      const result = await Promise.race([setup(), stop]);
      signal?.throwIfAborted();
      if (this.closed) throw new Error('Session dialer closed');
      return result;
    } catch (error) {
      abandoned = true;
      if (bi) discard(bi);
      throw error;
    } finally {
      clearTimeout(timer!);
      signal?.removeEventListener('abort', abort!);
    }
  }

  private acquire(nodeId: string): PoolEntry {
    let entry = this.connections.get(nodeId);
    if (!entry) {
      const addr = this.addrHints.get(nodeId) ?? { nodeId };
      const dial = dialWithTimeout(this.endpoint, addr, GATEWAY_ALPN, SETUP_TIMEOUT_MS);
      entry = { dial, users: 0 };
      this.connections.set(nodeId, entry);
      this.owned.add(entry);
      // A caller can go away while the shared dial is still pending.
      const current = entry;
      dial.catch(() => {
        if (this.connections.get(nodeId) === current) this.connections.delete(nodeId);
        this.owned.delete(current);
      });
    }
    entry.users++;
    return entry;
  }

  private release(nodeId: string, entry: PoolEntry, failed: boolean): void {
    // A failed stream retires this connection for new sockets only. Other
    // transfers may be healthy and a newer dial may already own the pool.
    if (failed && this.connections.get(nodeId) === entry) this.connections.delete(nodeId);
    entry.users--;
    if (!entry.users && this.connections.get(nodeId) !== entry) void this.dispose(entry);
  }

  private async dispose(entry: PoolEntry): Promise<void> {
    if (!this.owned.delete(entry)) return;
    try {
      (await entry.dial).close(0n, new Uint8Array());
    } catch { /* Dial failed or the peer already closed. */ }
  }

  async close(): Promise<void> {
    this.closed = true;
    this.connections.clear();
    await Promise.all([...this.owned].map(entry => this.dispose(entry)));
  }
}
