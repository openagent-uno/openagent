import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import test from 'node:test';
import { setImmediate as flush } from 'node:timers/promises';
import { SessionDialer } from '../../../dist/network/session-dialer.js';
import { LoopbackProxy } from '../../../dist/network/loopback-proxy.js';

const target = 'b'.repeat(64);

function stream() {
  const receive = Promise.withResolvers();
  return {
    receive,
    send: {
      writes: [], resets: 0, finishes: 0,
      async writeAll(bytes) { this.writes.push(Buffer.from(bytes)); },
      async reset() { this.resets++; },
      async finish() { this.finishes++; },
    },
    recv: {
      stops: 0,
      async stop() { this.stops++; receive.resolve(null); },
      async read() { return receive.promise; },
    },
  };
}

function connection(...streams) {
  return {
    closes: 0,
    async openBi() { assert.ok(streams.length); return streams.shift(); },
    close() { this.closes++; },
  };
}

function fixture(t, ...peers) {
  const endpoint = {
    calls: 0,
    async connect() { this.calls++; assert.ok(peers.length); return peers.shift(); },
  };
  const dialer = new SessionDialer(endpoint, new Uint8Array([99]));
  t.after(() => dialer.close());
  return { dialer, endpoint, proxy: new LoopbackProxy(dialer, target) };
}

// No network access. Exercise the actual TCP pump with controlled stream events.
class Peer extends EventEmitter {
  destroyed = false;
  sent = [];
  paused = false;
  destroy() {
    if (this.destroyed) return;
    this.destroyed = true;
    this.emit('close');
  }
  write(buf) { this.sent.push(buf); return false; }
  end() { this.destroy(); }
  pause() { this.paused = true; }
  resume() { this.paused = false; }
}

for (const stage of ['open', 'prefix']) {
  test('bounds a stalled ' + stage + ' and discards late results before HTTP', async t => {
    t.mock.timers.enable({ apis: ['setTimeout'] });
    const slow = stream(), fresh = stream();
    const gate = Promise.withResolvers();
    const old = connection(stage === 'open' ? gate.promise : slow);
    if (stage === 'prefix') slow.send.writeAll = () => gate.promise;
    const { dialer, endpoint } = fixture(t, old, connection(fresh));
    const pending = dialer.openGatewayStream(target);
    await flush();
    t.mock.timers.tick(12_000);
    const ready = await pending;
    assert.equal(ready.recv, fresh.recv);
    gate.resolve(slow);
    await flush();
    assert.equal(slow.recv.stops, 1);
    assert.equal(slow.send.resets, 1);
    assert.equal(slow.send.writes.length, 0);
    assert.equal(endpoint.calls, 2);
    assert.equal(old.closes, 1);
    ready.release('complete');
  });
}

test('closing a socket during setup cancels just its opening and never redials', async t => {
  const gate = Promise.withResolvers();
  const late = stream(), live = stream();
  const { endpoint, proxy, dialer } = fixture(t, connection(gate.promise, live));
  const local = new Peer();
  const opening = proxy.handleLocalSocket(local).catch(error => error);
  await flush();
  local.destroy();
  assert.equal((await opening).name, 'AbortError');
  gate.resolve(late);
  await flush();
  assert.equal(late.send.writes.length, 0);
  assert.equal(late.recv.stops, 1);
  assert.equal(late.send.resets, 1);
  const next = await dialer.openGatewayStream(target);
  assert.equal(next.recv, live.recv);
  assert.equal(endpoint.calls, 1);
  next.release('complete');
});

for (const stage of ['read', 'drain']) {
  test('TCP close during ' + stage + ' releases the stream and drain listener', async t => {
    const bi = stream(), local = new Peer();
    const { proxy } = fixture(t, connection(bi));
    const pump = proxy.handleLocalSocket(local);
    await flush();
    if (stage === 'drain') {
      bi.receive.resolve(1n);
      await flush();
      assert.equal(local.listenerCount('drain'), 1);
    }
    local.destroy();
    await pump;
    assert.equal(local.listenerCount('drain'), 0);
    assert.equal(bi.send.resets, 1);
    assert.equal(bi.recv.stops, 1);
  });
}

for (const stage of ['send', 'receive', 'empty EOF']) {
  test(stage + ' failure retires the pool without replaying payload or killing peers', async t => {
    const first = stream(), second = stream(), third = stream(), fourth = stream();
    const old = connection(first, second), fresh = connection(third, fourth);
    const { proxy, dialer, endpoint } = fixture(t, old, fresh);
    const sibling = await dialer.openGatewayStream(target);
    const local = new Peer();
    const pump = proxy.handleLocalSocket(local);
    await flush();
    if (stage === 'send') {
      second.send.writeAll = async bytes => {
        second.send.writes.push(Buffer.from(bytes));
        throw new Error('partial write');
      };
    }
    const body = Buffer.from('POST /api/collaboration/turns HTTP/1.1\r\n\r\n');
    local.emit('data', body);
    if (stage === 'receive') second.receive.reject(new Error('path lost'));
    if (stage === 'empty EOF') second.receive.resolve(null);
    await pump;
    assert.equal(local.destroyed, true);
    assert.equal(endpoint.calls, 1);
    assert.deepEqual(second.send.writes.slice(1), [body]);
    assert.equal(old.closes, 0);
    const next = await dialer.openGatewayStream(target);
    assert.equal(endpoint.calls, 2);
    assert.equal(third.send.writes.length, 1, 'only a certificate on the new stream');
    sibling.release('failed');
    await flush();
    assert.equal(old.closes, 1);
    const last = await dialer.openGatewayStream(target);
    assert.equal(last.recv, fourth.recv);
    assert.equal(endpoint.calls, 2);
    next.release('complete');
    last.release('complete');
  });
}

test('shutdown includes retired connections still serving sibling streams', async t => {
  const old = connection(stream(), stream());
  const { dialer } = fixture(t, old);
  const one = await dialer.openGatewayStream(target);
  const two = await dialer.openGatewayStream(target);
  one.release('failed');
  assert.equal(old.closes, 0);
  await dialer.close();
  assert.equal(old.closes, 1);
  two.release('complete');
  assert.equal(old.closes, 1);
  await assert.rejects(dialer.openGatewayStream(target), /closed/);
});

test('long waits after forwarding have no setup deadline or replay', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const bi = stream(), local = new Peer();
  const { proxy, endpoint } = fixture(t, connection(bi));
  const pump = proxy.handleLocalSocket(local);
  await flush();
  local.emit('data', Buffer.from('POST'));
  await flush();
  t.mock.timers.tick(300_000);
  assert.equal(local.destroyed, false);
  assert.equal(bi.send.writes.length, 2);
  assert.equal(endpoint.calls, 1);
  bi.recv.read = async () => null;
  bi.receive.resolve(1n);
  await flush();
  local.emit('drain');
  await pump;
  assert.equal(bi.send.finishes, 1);
  assert.equal(bi.send.resets, 0);
  assert.equal(bi.recv.stops, 0);
});

test('a known closed connection cannot receive a new prefix', async t => {
  const stale = stream(), healthy = stream();
  const old = connection(stale);
  old.closeReason = () => 'lost';
  const { dialer } = fixture(t, old, connection(healthy));
  const result = await dialer.openGatewayStream(target);
  assert.equal(stale.send.writes.length, 0);
  assert.equal(result.recv, healthy.recv);
  result.release('complete');
});

test('a timed-out replacement ends the second attempt; later sockets can recover', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const first = Promise.withResolvers(), second = Promise.withResolvers();
  const { dialer, endpoint } = fixture(t, connection(first.promise), connection(second.promise), connection(stream()));
  const pending = dialer.openGatewayStream(target);
  await flush();
  t.mock.timers.tick(12_000);
  await flush();
  t.mock.timers.tick(12_000);
  await assert.rejects(pending, /timed out/);
  assert.equal(endpoint.calls, 2);
  first.resolve(stream());
  second.resolve(stream());
  const recovered = await dialer.openGatewayStream(target);
  assert.equal(endpoint.calls, 3);
  recovered.release('complete');
});
