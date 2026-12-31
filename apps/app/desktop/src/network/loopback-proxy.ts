/**
 * Tiny TCP↔iroh proxy so the renderer's ``fetch`` / ``WebSocket`` keep
 * working unchanged. Mirrors ``openagent/network/client/session.py:LoopbackProxy``.
 *
 * Listens on ``127.0.0.1:0`` (OS-assigned port), accepts TCP from the
 * renderer, opens a fresh authed iroh stream per accepted socket, then
 * pumps bytes both ways. The renderer talks plain HTTP/WS to localhost;
 * the gateway sees authed iroh streams.
 *
 * The proxy is byte-blind — HTTP keep-alive and WS upgrade are
 * transparent. Each TCP connection maps to one iroh bi-stream for the
 * connection's lifetime.
 */
import { once } from 'node:events';
import * as net from 'node:net';
import type { SessionDialer } from './session-dialer.js';

const READ_CHUNK = 64 * 1024;

export interface LoopbackProxyAddress {
  host: string;
  port: number;
}

export class LoopbackProxy {
  private readonly dialer: SessionDialer;
  private readonly targetNodeId: string;
  private server: net.Server | null = null;
  private addr: LoopbackProxyAddress | null = null;
  private readonly sockets: Set<net.Socket> = new Set();

  constructor(dialer: SessionDialer, targetNodeId: string) {
    this.dialer = dialer;
    this.targetNodeId = targetNodeId;
  }

  get address(): LoopbackProxyAddress {
    if (this.addr == null) throw new Error('LoopbackProxy.start() not awaited');
    return this.addr;
  }

  get baseUrl(): string {
    return `http://${this.address.host}:${this.address.port}`;
  }

  get wsUrl(): string {
    return `ws://${this.address.host}:${this.address.port}/ws`;
  }

  get port(): number {
    return this.address.port;
  }

  async start(): Promise<LoopbackProxyAddress> {
    return await new Promise((resolve, reject) => {
      const server = net.createServer((socket) => {
        this.handleLocalSocket(socket).catch(() => {
          try { socket.destroy(); } catch { /* ignore */ }
        });
      });
      const onError = (err: Error) => {
        server.removeListener('error', onError);
        reject(err);
      };
      server.once('error', onError);
      server.listen(0, '127.0.0.1', () => {
        const a = server.address();
        if (a == null || typeof a === 'string') {
          reject(new Error('LoopbackProxy: unexpected server address'));
          return;
        }
        server.removeListener('error', onError);
        this.server = server;
        this.addr = { host: a.address, port: a.port };
        resolve(this.addr);
      });
    });
  }

  async stop(): Promise<void> {
    const srv = this.server;
    this.server = null;
    this.addr = null;
    if (srv == null) return;
    for (const sock of this.sockets) {
      try { sock.destroy(); } catch { /* ignore */ }
    }
    this.sockets.clear();
    await new Promise<void>((resolve) => srv.close(() => resolve()));
  }

  private async handleLocalSocket(socket: net.Socket): Promise<void> {
    this.sockets.add(socket);
    const local = new AbortController();
    socket.once('close', () => {
      this.sockets.delete(socket);
      local.abort();
    });
    socket.on('error', () => socket.destroy());

    const stream = await this.dialer.openGatewayStream(this.targetNodeId, local.signal);
    if (socket.destroyed || local.signal.aborted) {
      stream.release('abandoned');
      return;
    }
    local.signal.addEventListener('abort', () => stream.release('abandoned'), { once: true });
    const fail = () => {
      // A late send error after remote EOF must not truncate buffered output.
      if (socket.writableEnded) return;
      stream.release(socket.destroyed ? 'abandoned' : 'failed');
      socket.destroy();
    };

    // Never replay HTTP data after a send or receive failure.
    let sent = false;
    let received = false;
    socket.on('data', (chunk: Buffer) => {
      sent = true;
      socket.pause();
      const bytes = new Uint8Array(chunk.buffer, chunk.byteOffset, chunk.byteLength);
      stream.send.writeAll(bytes).then(
        () => { if (!socket.destroyed) socket.resume(); },
        fail,
      );
    });
    let sentFin = false;
    const finish = () => {
      if (sentFin) return;
      sentFin = true;
      stream.closeSend().catch(fail);
    };
    socket.once('end', finish);

    try {
      while (!socket.destroyed) {
        const buf = new Uint8Array(READ_CHUNK);
        const got = await stream.recv.read(buf);
        if (socket.destroyed) return;
        if (got === null || got === 0n) {
          // Even an empty HTTP response includes headers. A remote FIN
          // after a request, without any received bytes, is a lost reply.
          if (sent && !received) return fail();
          finish();
          stream.release('complete');
          socket.end();
          return;
        }
        received = true;
        const out = Buffer.from(buf.buffer, buf.byteOffset, Number(got));
        if (!socket.write(out)) await once(socket, 'drain', { signal: local.signal });
      }
    } catch {
      fail();
    }
  }
}
