import { fileURLToPath } from 'node:url';
import { expect, test } from '@playwright/test';
import { DeterministicGateway } from './fixtures.mjs';

// Run after the web export with the project's Playwright Chromium installed.
// OPENAGENT_E2E_WEB_ROOT points to an isolated baseline or candidate export.
const sessionId = 'e2e-session';
const dated = '2026-08-01T12:00:00.000Z';
const intro = 'First I will inspect the sample.';
const aside = 'The first lookup is complete.';
const conclusion = 'The sample is ready.';
const checkpoints = new Map([
  [95, 'A checkpoint in the long list of tool calls.'],
  [145, 'A result farther along in the same turn.'],
]);
const fullAnswer = [intro, aside, conclusion].join('\n\n');
const textPart = text => ({ kind: 'text', text });
const segment = text => ({ text, parts: [textPart(text)] });

// Same cardinality as a reported long conversation, synthesized from scratch.
// The long turn crosses more than two pages without its final assistant row.
const messages = [];
for (const [index, toolCount] of [2, 5, 190, 4, 0, 9, 4, 6, 8].entries()) {
  const runId = `fixture-run-${index}`;
  const add = (role, id, text, extra = {}) => messages.push({
    id, text, role, run_id: runId, session_id: sessionId, ordinal: messages.length + 1,
    status: 'complete', author: { kind: role === 'user' ? 'user' : 'agent' },
    created_at: dated, completeness: 'complete', ...extra,
  });
  add('user', `prompt-${index}`, `Synthetic prompt ${index}`);
  for (let call = 0; call < toolCount; call++) {
    const id = `fixture-tool-${index}-${call}`;
    const text = index === 8 ? [intro, aside][call] : index === 2 ? checkpoints.get(call) : undefined;
    add('tool', id, '', {
      tool_invocation_id: id,
      tool_summary: { id, tool_call_id: id, tool_name: 'inspect_sample', status: 'success' },
      ...(text && { transcript_segment: segment(text) }),
    });
  }
  const text = index === 8 ? fullAnswer : index === 2
    ? [...checkpoints.values(), 'Long turn complete.'].join('\n\n') : `Synthetic answer ${index}`;
  const end = index === 8 ? conclusion : index === 2 ? 'Long turn complete.' : undefined;
  add('assistant', `answer-${index}`, text, {
    parts: [textPart(text)],
    ...(end && { transcript_segment: segment(end) }),
  });
}

class TranscriptGateway extends DeterministicGateway {
  messagePages = [];
  latestRequests = 0;
  probes = 0;
  failBefore = false;
  failLatest = false;
  transcriptRows = messages;
  pausedRequest;
  resume = Promise.withResolvers();

  async handleHttp(request, response) {
    const { pathname, searchParams } = new URL(request.url, 'http://fixture');
    const json = (value, status = 200) => response.writeHead(status, { 'Content-Type': 'application/json' }).end(JSON.stringify(value));
    if (pathname === '/api/capabilities') {
      if (this.pausedRequest === 'discovery') await this.resume.promise;
      return json({
        api_revision: 1, features: { history: { version: 2, kinds: ['chat'], snapshot_pagination: true, max_page_size: 100 } },
        storage: { history_ready: true, history_pending: 0, search_ready: false },
      });
    }
    if (pathname === '/api/history') return json({
      items: [{ id: sessionId, resource_id: sessionId, kind: 'chat', title: 'Synthetic transcript',
        live: false, occurred_at: dated, updated_at: dated }],
      next_cursor: null, has_more: false, revision: '1',
      snapshot: { snapshot_id: 'fixture', revision: '1', expires_at: '2030-01-01T00:00:00Z' },
    });
    if (pathname === '/api/collaboration' && this.sharedDelivery === 'transient' && ++this.probes === 1)
      return json({ error: 'Transient discovery failure' }, 503);
    if (pathname === '/api/collaboration') return this.sharedDelivery ? json({
      version: 1, durable_turn_replay: this.sharedDelivery === 'durable',
    })
      : json({ error: 'Legacy live transport fixture' }, 404);
    if (pathname === `/api/sessions/${sessionId}/turns`) return json({ error: 'No turn index in fixture' }, 404);
    if (pathname !== `/api/sessions/${sessionId}/messages`) return super.handleHttp(request, response);
    const around = searchParams.get('around');
    if (!around) {
      this.latestRequests++;
      if (this.pausedRequest === 'latest page') await this.resume.promise;
    }
    const interleaved = searchParams.get('timeline') === 'interleaved';
    const anchor = this.transcriptRows.findIndex(row => row.id === around);
    const lower = Math.max(0, anchor < 0 ? this.transcriptRows.length - Number(searchParams.get('limit') || 60)
      : anchor - Number(searchParams.get('before')));
    const upper = anchor < 0 ? this.transcriptRows.length
      : Math.min(this.transcriptRows.length, anchor + 1 + Number(searchParams.get('after')));
    const rows = this.transcriptRows.slice(lower, upper);
    const failed = around ? this.failBefore && searchParams.get('after') === '0' : this.failLatest;
    this.messagePages.push({ around, interleaved, rows, failed });
    if (failed) {
      if (!around) this.failLatest = false;
      return json({ error: 'synthetic interrupted history page' }, 503);
    }
    return json({
      session_id: sessionId, revision: '1', messages: interleaved ? rows
        : rows.map(({ transcript_segment, ...row }) => row),
      anchor_found: around ? anchor >= 0 : null, anchor_message_id: around,
      before_cursor: lower > 0 ? String(lower) : null,
      after_cursor: upper < this.transcriptRows.length ? String(upper) : null,
      has_more_before: lower > 0, has_more_after: upper < this.transcriptRows.length,
    });
  }
}

test.use({
  headless: true,
  viewport: { width: 1280, height: 900 },
  reducedMotion: 'reduce',
  ...(process.env.OPENAGENT_E2E_CHROMIUM && {
    launchOptions: { executablePath: process.env.OPENAGENT_E2E_CHROMIUM },
  }),
});

async function openTranscript(page, { anchor, live = false, pausedRequest, sharedDelivery = false, rows, map = false } = {}) {
  const webRoot = process.env.OPENAGENT_E2E_WEB_ROOT
    || fileURLToPath(new URL('../../universal/dist', import.meta.url));
  const gateway = await new TranscriptGateway({ webRoot, accountId: 'transcript-fixture',
    networkId: 'transcript-network', deviceId: 'fixture-device', agentNodeId: 'fixture-agent' }).start();
  if (live) gateway.transcriptRows = messages.filter(row => row.run_id !== 'fixture-run-8');
  if (rows) gateway.transcriptRows = rows;
  gateway.sharedDelivery = sharedDelivery;
  if (sharedDelivery) await page.routeWebSocket('**/ws/collaboration', socket => {
    socket.send(JSON.stringify({ type: 'auth_ok', shared: true }));
    socket.onMessage(data => {
      const request = JSON.parse(String(data));
      if (request.type === 'observe') {
        if (request.sessions.includes(sessionId)) gateway.sharedSocket = socket;
        gateway.onObservation?.(request, socket);
      }
    });
  });
  gateway.pausedRequest = pausedRequest;
  const errors = [];
  page.on('pageerror', error => errors.push(String(error)));
  await page.route('**/*', route => {
    const url = new URL(route.request().url());
    if (map && url.origin === 'https://tiles.openfreemap.org') {
      if (process.env.OPENAGENT_LIVE_MAP === '1') return route.continue();
      return route.fulfill({ headers:{'access-control-allow-origin':'*'}, json:{
        version:8, sources:{}, layers:[{ id:'base',type:'background',paint:{'background-color':'#e1e9f0'} }]
      }});
    }
    if (url.origin === gateway.baseUrl) return route.continue();
    return route.abort();
  });
  await page.addInitScript(({ port, accountId, platform }) => {
    const id = sessionStorage.getItem('fixture-account') ?? accountId;
    const account = { id, name: 'Transcript Fixture', network: 'transcript-network',
      handle: 'e2e-user', agentHandle: 'fixture-agent', isLocal: true, createdAt: 1 };
    localStorage.setItem('openagent:accounts', JSON.stringify([account]));
    localStorage.setItem('openagent:activeConnection', JSON.stringify({ accountId: id, sidecarPort: port }));
    // Only the preload boundary is simulated. Browser storage and the
    // application's real fetch, websocket, transcript and pagination run.
    window.desktop = {
      isDesktop: true, platform, clientInstanceId: 'fixture-instance', isMaximized: async () => false,
      getItem: async key => localStorage.getItem(key),
      setItem: async (key, value) => localStorage.setItem(key, value),
      removeItem: async key => localStorage.removeItem(key),
      startLoopback: async () => ({ port }), getLoopbackPort: async () => port,
    };
    // Keep the copy assertion inside the temporary browser profile.
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText: async text => { window.fixtureCopiedText = text; } },
    });
  }, { port: Number(new URL(gateway.baseUrl).port), accountId: gateway.accountId, platform: process.platform });
  const url = new URL(`/chat?session=${sessionId}`, gateway.baseUrl);
  if (anchor) url.searchParams.set('message', anchor);
  await page.goto(url.toString());
  return { gateway, errors };
}

async function expectOrder(...locators) {
  for (const locator of locators) {
    await expect(locator).toHaveCount(1);
    await expect(locator).toBeVisible();
  }
  const handles = await Promise.all(locators.map(locator => locator.elementHandle()));
  try {
    for (let index = 1; index < handles.length; index++) {
      const inOrder = await handles[index - 1].evaluate((a, b) =>
        Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING), handles[index]);
      expect(inOrder, `${locators[index - 1]} should precede ${locators[index]}`).toBe(true);
    }
  } finally {
    await Promise.all(handles.map(handle => handle.dispose()));
  }
}

async function expectDeliveryActionFits(action) {
  await expect(action).toBeVisible();
  await expect.poll(() => action.evaluate(button => {
    const box = button.getBoundingClientRect();
    const range = document.createRange();
    range.selectNodeContents(button);
    const label = range.getBoundingClientRect();
    // A visible label can still extend beyond its hit target into the status or dismiss button.
    const containsLabel = label.width > 0 && label.left >= box.left - 1 && label.right <= box.right + 1
      && label.top >= box.top - 1 && label.bottom <= box.bottom + 1;
    const separate = Array.from(button.parentElement.children).every(sibling => {
      if (sibling === button) return true;
      const rect = sibling.getBoundingClientRect();
      return rect.right <= box.left || rect.left >= box.right || rect.bottom <= box.top || rect.top >= box.bottom;
    });
    return { containsLabel, separate, fitsRow: button.parentElement.scrollWidth <= button.parentElement.clientWidth + 1 };
  })).toEqual({ containsLabel: true, separate: true, fitsRow: true });
}

const latestTurnOrder = page => [
  page.getByText(intro, { exact: true }), page.getByTestId('tool-invocation-fixture-tool-8-0'),
  page.getByText(aside, { exact: true }), page.getByTestId('tool-invocation-fixture-tool-8-1'),
  page.getByText(conclusion, { exact: true }),
];
const countAuthentications = gateway => gateway.chatFrames.filter(frame => frame.type === 'auth').length;
async function reconnect(gateway) {
  const previous = countAuthentications(gateway);
  for (const socket of gateway.chatServer.clients) socket.terminate();
  await expect.poll(() => countAuthentications(gateway)).toBeGreaterThan(previous);
}

test('retries one rejected shared input with its uploaded file after returning and reconnecting', async ({ page }) => {
  const { gateway } = await openTranscript(page, { sharedDelivery: true });
  const filename = 'retry-original.txt';
  const prompt = 'Return the exact sample';
  const row = page.getByTestId('oa-user-message').filter({ hasText: prompt });
  const retry = row.getByRole('button', { name: 'Retry send' });
  const posts = [];
  let uploads = 0;
  const release = Promise.withResolvers();
  const artifact = { artifact_id: 'art_retry_sample', filename, type: 'file', size_bytes: 5 };
  try {
    await page.evaluate(filename => {
      window.desktop.pickFiles = async () => [{ path: '/fixture/' + filename, filename, kind: 'file', size: 5, maxBytes: 1024 }];
      window.desktop.readFile = async () => new TextEncoder().encode('hello');
    }, filename);
    await page.route('**/api/upload*', route => { uploads++; return route.fulfill({ json: artifact }); });
    await page.route('**/api/collaboration/turns', async route => {
      const body = route.request().postDataJSON();
      posts.push(body);
      if (posts.length === 1) return route.fulfill({ status: 404, json: { error: 'Turn unavailable' } });
      await release.promise;
      gateway.transcriptRows = [...messages, { id: 'received-retry', run_id: body.request_id, session_id: sessionId,
        ordinal: messages.length + 1, role: 'user', text: body.message, attachments: body.attachments,
        author: { kind: 'user' }, status: 'complete', created_at: new Date().toISOString() }];
      return route.fulfill({ json: { session_id: sessionId, request_id: body.request_id, response: 'Received' } });
    });
    await expect(page.getByText(conclusion, { exact: true })).toBeVisible();
    await page.getByLabel('Attach files', { exact: true }).click();
    await page.locator('textarea').last().fill(prompt);
    await page.getByLabel('Send message', { exact: true }).click();
    await expect(row.getByText('Not sent', { exact: true })).toBeVisible();
    await expectDeliveryActionFits(retry);
    await expect(row.getByLabel('Download ' + filename)).toBeVisible();
    await page.getByRole('button', { name: 'New session', exact: true }).first().click();
    await expect(row).toHaveCount(0);
    await page.getByText('Synthetic transcript', { exact: true }).first().click();
    await expect(retry).toBeVisible();
    await page.evaluate(() => sessionStorage.setItem('fixture-account', 'different-test-account'));
    await page.reload();
    await expect(page.getByText(conclusion, { exact: true })).toBeVisible();
    await expect(row).toHaveCount(0);
    await page.evaluate(() => sessionStorage.removeItem('fixture-account'));
    await page.reload();
    await expect(retry).toBeVisible();
    await retry.evaluate(button => { button.click(); button.click(); });
    await expect(row.getByText('Sending…', { exact: true })).toBeVisible();
    await expect.poll(() => posts.length).toBe(2);
    expect(posts[1]).toEqual(posts[0]);
    expect(posts[1].attachments[0].artifact_id).toBe(artifact.artifact_id);
    release.resolve();
    await expect.poll(() => gateway.messagePages.some(page => page.rows.some(row => row.id === 'received-retry'))).toBe(true);
    await expect(row).toHaveCount(1);
    await expect(row.getByText('Sending…')).toHaveCount(0);
    await expect(row.getByLabel('Download ' + filename)).toBeVisible();
    await page.reload();
    await expect(row).toHaveCount(1);
    await expect(retry).toHaveCount(0);
    expect([posts.length, uploads]).toEqual([2, 1]);
  } finally { release.resolve(); await gateway.close(); }
});

test('checks uncertain delivery by exact receipt and forgets dismissed input on reload', async ({ page }) => {
  const { gateway } = await openTranscript(page, { sharedDelivery: true });
  const prompt = 'Check my existing receipt';
  const row = page.getByTestId('oa-user-message').filter({ hasText: prompt });
  const posts = [], reads = [];
  const releaseFirstCheck = Promise.withResolvers();
  let holdFirstCheck = false;
  let matching = false;
  try {
    await page.route('**/api/collaboration/turns', route => {
      posts.push(route.request().postDataJSON());
      return route.fulfill({ status: 504, json: { error: 'Response lost' } });
    });
    await page.route('**/api/runtime/runs/*', async route => {
      const requestId = new URL(route.request().url()).pathname.split('/').at(-1);
      reads.push([route.request().method(), requestId]);
      if (holdFirstCheck) {
        holdFirstCheck = false;
        await releaseFirstCheck.promise;
      }
      return route.fulfill({ json: { run_id: requestId, session_id: matching ? sessionId : 'other-chat',
        status: 'success', output: 'Received' } });
    });
    await expect(page.getByText(conclusion, { exact: true })).toBeVisible();
    await page.locator('textarea').last().fill(prompt);
    await page.getByLabel('Send message', { exact: true }).click();
    await expect(row.getByText('Delivery unconfirmed', { exact: true })).toBeVisible();
    await expect(row.getByLabel('Retry send')).toHaveCount(0);
    const id = posts[0].request_id;
    expect(reads).toEqual([['GET', id]]);
    await page.reload();
    const check = row.getByRole('button', { name: 'Check delivery' });
    await expectDeliveryActionFits(check);
    // A narrow chat pane should wrap the controls without clipping their labels.
    const maxWidth = await row.evaluate(element => {
      const previous = element.style.maxWidth;
      element.style.maxWidth = '260px';
      return previous;
    });
    await expectDeliveryActionFits(check);
    await row.evaluate((element, previous) => { element.style.maxWidth = previous; }, maxWidth);
    holdFirstCheck = true;
    await check.click({ timeout: 15_000 });
    await expect.poll(() => reads).toEqual([['GET', id], ['GET', id]]);
    await expect(row.getByText('Checking delivery…', { exact: true })).toBeVisible();
    releaseFirstCheck.resolve();
    await expect(check).toBeVisible();
    matching = true;
    gateway.transcriptRows = [...messages, { id: 'canonical-uncertain', ordinal: messages.length + 1, session_id: sessionId,
      run_id: id, role: 'user', text: prompt, author: { kind: 'user' }, status: 'complete', created_at: new Date().toISOString() }];
    await check.click();
    await expect(check).toHaveCount(0);
    await expect(row).toHaveCount(1);
    expect(reads).toEqual([['GET', id], ['GET', id], ['GET', id]]);
    expect(posts).toHaveLength(1);

    const second = 'Dismiss this refusal';
    const refused = page.getByTestId('oa-user-message').filter({ hasText: second });
    await page.route('**/api/collaboration/turns', route => route.fulfill({ status: 404, json: { error: 'Refused' } }));
    await page.locator('textarea').last().fill(second);
    await page.getByLabel('Send message', { exact: true }).click();
    await refused.getByLabel('Dismiss delivery notice').click();
    await expect(refused).toHaveCount(0);
    await page.reload();
    await expect(row).toHaveCount(1);
    await expect(refused).toHaveCount(0);
  } finally {
    releaseFirstCheck.resolve();
    await gateway.close();
  }
});

test('the observer recovers from a transient discovery error without resending input', async ({ page }) => {
  const posts = [];
  page.on('request', request => {
    if (request.url().endsWith('/api/collaboration/turns')) posts.push(request.method());
  });
  const { gateway, errors } = await openTranscript(page, { sharedDelivery: 'transient' });
  try {
    await expect.poll(() => gateway.sharedSocket != null).toBe(true);
    expect(gateway.probes).toBe(2);
    await expect(page.getByText(conclusion, { exact: true })).toBeVisible();
    expect(posts).toEqual([]);
    expect(errors).toEqual([]);
  } finally { await gateway.close(); }
});

test('only an explicit retry queues the original unconfirmed turn on a durable gateway', async ({ page }) => {
  const { gateway } = await openTranscript(page, { sharedDelivery: 'durable' });
  const prompt = 'Check the previous result';
  const row = page.getByTestId('oa-user-message').filter({ hasText: prompt });
  const check = row.getByRole('button', { name: 'Check delivery' });
  const retry = row.getByRole('button', { name: 'Retry send' });
  const posts = [], reads = [];
  try {
    await page.route('**/api/collaboration/turns', route => {
      const body = route.request().postDataJSON();
      posts.push(body);
      if (posts.length === 1) return route.fulfill({ status: 504, json: { error: 'Response lost' } });
      gateway.transcriptRows = [...messages, { id: 'queued-retry', ordinal: messages.length + 1,
        run_id: body.request_id, session_id: sessionId, role: 'user', text: prompt,
        status: 'complete', author: { kind: 'user' }, created_at: new Date().toISOString() }];
      return route.fulfill({ json: { session_id: sessionId, request_id: body.request_id, response: 'Received' } });
    });
    await page.route('**/api/runtime/runs/*', route => {
      reads.push(new URL(route.request().url()).pathname.split('/').at(-1));
      return route.fulfill({ status: 404, json: { error: 'No receipt' } });
    });
    await expect(page.getByText(conclusion, { exact: true })).toBeVisible();
    await page.locator('textarea').last().fill(prompt);
    await page.getByLabel('Send message', { exact: true }).click();
    await expect(check).toBeVisible();
    await expect.poll(() => gateway.sharedSocket != null).toBe(true);
    await check.click();
    await expectDeliveryActionFits(retry);
    gateway.sharedSocket = null;
    await page.reload();
    await expect(check).toBeVisible();
    await expect(retry).toHaveCount(0);
    await expect.poll(() => gateway.sharedSocket != null).toBe(true);
    await check.click();
    await expect(retry).toBeVisible();
    expect(posts).toHaveLength(1);
    await retry.evaluate(button => { button.click(); button.click(); });
    await expect.poll(() => gateway.messagePages.some(page => page.rows.some(row => row.id === 'queued-retry'))).toBe(true);
    await expect(row).toHaveCount(1);
    await expect(row.getByText('Delivery unconfirmed')).toHaveCount(0);
    expect(posts).toHaveLength(2);
    expect(posts[0].delivery).toBe('steer');
    expect(posts[1]).toEqual({ ...posts[0], delivery: 'queue' });
    expect(reads).toEqual(Array(4).fill(posts[0].request_id));
  } finally { await gateway.close(); }
});

test('keeps a failed or pending attachment with its original chat draft', async ({ page }) => {
  const { gateway } = await openTranscript(page);
  const resume = Promise.withResolvers();
  const uploads = [];
  const file = 'draft-sample.txt';
  const activeSession = () => new URL(page.url()).searchParams.get('session');
  const composer = page.locator('textarea').last();
  const send = page.getByLabel('Send message', { exact: true });
  const firstChat = page.getByText('Synthetic transcript', { exact: true }).first();
  const newChat = page.getByRole('button', { name: 'New session', exact: true }).first();
  try {
    await page.evaluate(file => {
      window.desktop.pickFiles = async () => [{ path: '/fixture/' + file, filename: file, kind: 'file', size: 5, maxBytes: 1024 }];
      window.desktop.readFile = async () => new TextEncoder().encode('hello');
    }, file);
    await page.route('**/api/upload*', async route => {
      uploads.push(new URL(route.request().url()).searchParams.get('session_id'));
      if (uploads.length === 1) return route.fulfill({ status: 503, json: { error: 'Paused fixture upload' } });
      await resume.promise;
      return route.fulfill({ json: { artifact_id: 'fixture-artifact', filename: file, kind: 'file', size_bytes: 5 } });
    });
    await expect(page.getByText(conclusion, { exact: true })).toBeVisible();
    await composer.fill('First chat draft');
    await page.getByLabel('Attach files', { exact: true }).click();
    const retry = page.getByLabel('Retry upload', { exact: true });
    await expect(retry).toBeVisible();
    await newChat.click();
    await expect.poll(activeSession).not.toBe(sessionId);
    await composer.fill('Independent note');
    await expect(retry).toHaveCount(0);
    await expect(send).toBeEnabled();
    await send.click();
    await expect.poll(() => gateway.chatFrames.some(frame => frame.text === 'Independent note' &&
      frame.session_id === activeSession() && !frame.attachments?.length)).toBe(true);

    await firstChat.click();
    await expect.poll(activeSession).toBe(sessionId);
    await expect(composer).toHaveValue('First chat draft');
    await expect(retry).toBeVisible();
    await retry.click();
    await expect.poll(() => uploads.length).toBe(2);
    await newChat.click();
    await expect.poll(activeSession).not.toBe(sessionId);
    const delivered = page.waitForResponse(response => new URL(response.url()).pathname === '/api/upload' && response.status() === 200);
    resume.resolve();
    await (await delivered).finished();
    await expect(page.getByText(file, { exact: true })).toHaveCount(0);
    await firstChat.click();
    await expect.poll(activeSession).toBe(sessionId);
    await expect(page.getByText(file, { exact: true })).toBeVisible();
    expect(uploads).toEqual([sessionId, sessionId]);
    await newChat.click();
    await expect.poll(activeSession).not.toBe(sessionId);
    await expect(page.getByText(file, { exact: true })).toHaveCount(0);
    await firstChat.click();
    await expect(page.getByText(file, { exact: true })).toBeVisible();
    await page.getByLabel('Remove ' + file, { exact: true }).click();
    await expect(page.getByText(file, { exact: true })).toHaveCount(0);
  } finally {
    resume.resolve();
    await gateway.close();
  }
});

test('a reconnect finds the answer missed offline after a page of completed tools', async ({ page }) => {
  const { gateway, errors } = await openTranscript(page, { rows: messages.slice(0, -1) });
  const order = latestTurnOrder(page);
  try {
    await expect(order[3]).toBeVisible();
    await expect(order[4]).toHaveCount(0);
    const reads = gateway.latestRequests;
    // No new live frames. Only a fresh history request can recover this reply.
    gateway.transcriptRows = messages;
    await reconnect(gateway);
    await expect.poll(() => gateway.latestRequests).toBeGreaterThan(reads);
    await expectOrder(...order);
    expect(errors).toEqual([]);
  } finally {
    await gateway.close();
  }
});

test('completed transcript keeps live text and tools in order after opening and reconnecting', async ({ page }) => {
  const { gateway, errors } = await openTranscript(page);
  const order = latestTurnOrder(page);
  try {
    await expect(order[1]).toBeVisible();
    await expectOrder(...order);
    expect(gateway.messagePages[0].interleaved).toBe(true);
    await page.getByTestId('oa-assistant-message').filter({ hasText: conclusion })
      .getByLabel('Copy message', { exact: true }).click();
    expect(await page.evaluate(() => window.fixtureCopiedText)).toBe(fullAnswer);

    await reconnect(gateway);
    await expectOrder(...order);
    await page.reload();
    await expectOrder(...order);
    expect(errors).toEqual([]);
  } finally {
    await gateway.close();
  }
});

for (const pausedRequest of ['latest page', 'discovery']) {
  test(`a middle result stays in view with delayed ${pausedRequest} and can jump to the latest answer`, async ({ page }) => {
    const anchor = 'fixture-tool-2-95';
    const { gateway, errors } = await openTranscript(page, { anchor, pausedRequest });
    try {
      const result = page.getByTestId(`tool-invocation-${anchor}`);
      const latest = page.getByText(conclusion, { exact: true });
      const jump = page.getByLabel('Jump to bottom', { exact: true });
      await expect(result).toBeInViewport();
      await expect(latest).toHaveCount(0);
      await expect(jump).toBeVisible();
      const rail = page.getByTestId('oa-turn-rail');
      if (pausedRequest === 'latest page') {
        await expect.poll(() => gateway.latestRequests).toBeGreaterThan(0);
        await expect(rail).toHaveCount(0);
      }
      gateway.resume.resolve();
      await expect.poll(() => gateway.messagePages.some(
        page => !page.around && !page.failed && page.rows.at(-1)?.id === 'answer-8',
      )).toBe(true);
      // With no turn index, the rail reads the merged transcript. The anchor
      // page contains only tools, so these prompts prove the tail was applied.
      await expect(rail).toHaveAttribute('aria-label', 'Conversation turns, 6 prompts');
      await expect(result).toBeInViewport();
      await expect(latest).toHaveCount(0);
      await jump.click({ timeout: 15_000 });
      await expect(latest).toBeInViewport();
      await expect(result).toHaveCount(0);
      expect(errors).toEqual([]);
    } finally {
      gateway.resume.resolve();
      await gateway.close();
    }
  });
}

test('Jump to bottom retries a failed latest page from a search result', async ({ page }) => {
  const anchor = 'fixture-tool-2-95';
  const { gateway, errors } = await openTranscript(page, { anchor, pausedRequest: 'latest page' });
  try {
    await expect(page.getByTestId(`tool-invocation-${anchor}`)).toBeInViewport();
    gateway.failLatest = true;
    gateway.resume.resolve();
    await expect.poll(() => gateway.messagePages.some(entry => !entry.around && entry.failed)).toBe(true);
    await page.getByLabel('Jump to bottom', { exact: true }).click();
    await expect(page.getByText(conclusion, { exact: true })).toBeInViewport();
    expect(gateway.messagePages.filter(entry => !entry.around).map(entry => entry.failed)).toEqual([true, false]);
    expect(errors).toEqual([]);
  } finally {
    gateway.resume.resolve();
    await gateway.close();
  }
});

test('intermediate tool-only pages preserve their text and retry a failed fetch', async ({ page }) => {
  const anchor = 'fixture-tool-2-95';
  const { gateway, errors } = await openTranscript(page, { anchor });
  try {
    for (const [index, text] of checkpoints) {
      const target = `fixture-tool-2-${index}`;
      if (target !== anchor) await page.goto(`${gateway.baseUrl}/chat?session=${sessionId}&message=${target}`);
      await expectOrder(page.getByText(text, { exact: true }), page.getByTestId(`tool-invocation-${target}`));
      const anchored = gateway.messagePages.find(entry => entry.around === target);
      expect(anchored.interleaved).toBe(true);
      expect(new Set(anchored.rows.map(row => row.role))).toEqual(new Set(['tool']));
    }

    await page.goto(`${gateway.baseUrl}/chat?session=${sessionId}`);
    await expect(page.getByText(conclusion, { exact: true })).toBeVisible();
    const earlier = page.getByLabel('Load earlier messages', { exact: true });
    // Scrolling the control into view can trigger the automatic page read
    // before the click. Keep the outage active until the explicit retry.
    gateway.failBefore = true;
    await earlier.click();
    const retry = page.getByLabel('Retry loading earlier messages', { exact: true });
    await expect(retry).toBeVisible();
    const failed = gateway.messagePages.find(entry => entry.failed);
    expect(new Set(failed.rows.map(row => row.role))).toEqual(new Set(['tool']));
    gateway.failBefore = false;
    await retry.click();
    await expect.poll(() => gateway.messagePages.filter(entry =>
      entry.around === failed.around && !entry.failed && entry.interleaved).length).toBe(1);
    await expect(retry).toHaveCount(0);
    // Follow stable message anchors to cover the whole transcript. Automatic
    // scroll pagination can load extra pages before the explicit control acts.
    for (const index of [30, 91, 152, 0]) {
      const target = messages[index].id;
      await page.goto(`${gateway.baseUrl}/chat?session=${sessionId}&message=${target}`);
      await expect.poll(() => gateway.messagePages.some(entry => entry.around === target && !entry.failed)).toBe(true);
      await expect(page.locator(`[id="message-anchor-${target}"]`)).toBeVisible();
    }
    await expect(page.getByText('Synthetic prompt 0', { exact: true })).toBeVisible();
    const delivered = gateway.messagePages.filter(page => page.interleaved && !page.failed);
    expect(new Set(delivered.flatMap(page => page.rows.map(row => row.id))).size).toBe(246);
    expect(errors).toEqual([]);
  } finally {
    await gateway.close();
  }
});

test('replays an active turn after disconnect and renders the completed answer once', async ({ page }) => {
  const { gateway, errors } = await openTranscript(page, { live: true });
  const order = latestTurnOrder(page);
  const send = frame => gateway.sendChatFrame({ session_id: sessionId, ...frame });
  const latest = messages.filter(row => row.run_id === 'fixture-run-8');
  const [prompt, ...tools] = latest.slice(0, -1);
  const frames = [{ type: 'text_final', text: prompt.text }];
  for (const tool of tools) {
    if (tool.transcript_segment) frames.push({ type: 'delta', text: tool.transcript_segment.text + '\n\n' });
    frames.push({ type: 'status', text: JSON.stringify({ tool_name: tool.tool_summary.tool_name,
      tool_call_id: tool.id, tool_invocation_id: tool.id, result: 'Completed' }) });
  }
  frames.push({ type: 'delta', text: conclusion });
  try {
    await expect(page.getByText('Synthetic answer 7', { exact: true })).toBeVisible();
    frames.slice(0, 3).forEach(send);
    await expectOrder(...order.slice(0, 2));
    await reconnect(gateway);
    send({ type: 'live_state', active: true, frames });
    await expectOrder(...order);
    send({ type: 'response', text: fullAnswer, parts: [textPart(fullAnswer)] });
    await expect(page.getByTestId('oa-assistant-message').filter({ hasText: conclusion })
      .getByLabel('Copy message', { exact: true })).toBeVisible();
    await expectOrder(...order);

    const previousPages = gateway.messagePages.length;
    gateway.transcriptRows = messages;
    send({ type: 'turn_complete', reason: 'completed' });
    await expect.poll(() => gateway.messagePages.length).toBeGreaterThan(previousPages);
    await expectOrder(...order);
    await expect(page.getByText(prompt.text, { exact: true })).toHaveCount(1);
    expect(errors).toEqual([]);
  } finally {
    await gateway.close();
  }
});

test('a late answer replaces a partial behind a failed correction without a second error', async ({ page }) => {
  const first = { ...messages[0], text: 'First request' };
  const second = { ...first, ordinal: 2, id: 'follow-up', run_id: 'follow-up-run', text: 'Correction',
    created_at: '2026-08-01T12:11:00.000Z', parts: [textPart(first.text)] };
  const { gateway, errors } = await openTranscript(page, { rows: [first, second], sharedDelivery: true });
  const started = Date.parse(dated) / 1000;
  const failure = 'The sample run failed.';
  const turn = (input, startedAt, reply) => ({
    id: input.id, runId: input.run_id, providerRunId: input.run_id, active: false, startedAt,
    finishedAt: startedAt + 2, messages: [
      { id: input.id, role: 'user', text: input.text, timestamp: startedAt },
      { id: input.id + '-reply', role: 'assistant', text: reply, timestamp: startedAt + 1 },
    ],
  });
  try {
    await expect.poll(() => !!gateway.sharedSocket).toBe(true);
    await expect(page.getByTestId('oa-user-message')).toHaveCount(2);
    const pages = gateway.latestRequests;
    gateway.sharedSocket.send(JSON.stringify({
      type: 'shared_state', session_id: sessionId, revision: 1, turns: [
        turn(first, started, 'Draft response'),
        { ...turn(second, started + 660, `Error: ${failure}`), error: failure },
      ],
    }));
    await expect.poll(() => gateway.latestRequests).toBeGreaterThan(pages);
    await expect(page.getByText('Draft response', { exact: true })).toBeVisible();
    const failures = page.getByTestId('oa-assistant-message').filter({ hasText: failure });
    await expect(failures).toHaveCount(1);
    gateway.transcriptRows = [first, { ...second, parts: [] }, {
      ...first, ordinal: 3, role: 'assistant', author: { kind: 'agent' }, id: 'late-answer',
      text: 'Final response', created_at: '2026-08-01T12:18:00.000Z',
    }];
    gateway.sharedSocket.send(JSON.stringify({
      type: 'resource_event', resource: 'session', action: 'updated', id: sessionId,
    }));
    await expectOrder(page.getByText(first.text, { exact: true }), page.getByText(second.text, { exact: true }),
      failures, page.getByText('Final response', { exact: true }));
    await expect(page.getByText('Draft response', { exact: true })).toHaveCount(0);
    expect(errors).toEqual([]);
  } finally { await gateway.close(); }
});

test('ordered rich reply keeps the attachment and drafts a follow-up only on click', async ({page}, testInfo) => {
  const block = {
    version: 1, type: 'carousel', title: 'Saved notes', fallback: 'Two notes',
    checkedAt: '2026-08-01T09:30:00Z', refreshAsk: 'Check the latest notes',
    items: [
      {title: 'Design review', subtitle: 'Monday', detail: 'Compare the two layouts.', badge: '1', label: 'Review', ask: 'Review the design notes'},
      {title: 'Roadmap', subtitle: 'Thursday', badge: '2', label: 'Read', ask: 'Read the roadmap'},
    ],
  };
  const attachment = { type: 'file', filename: 'notes.txt', artifact_id: 'art_notes', size_bytes: 5 };
  const rows = [{ ...messages[0], text: 'What did we discuss this week?' }, {
    ...messages[0], id: 'rich', ordinal: 2, author: {kind:'agent'}, role:'assistant',
    text: 'This weekTwo notes', parts: [textPart('This week'), {kind:'ui_block', block}, {kind:'attachment', attachment}],
  }];
  const { gateway, errors } = await openTranscript(page, { rows });
  try {
    const title = page.getByText('Saved notes', { exact: true });
    await expect(title).toBeVisible();
    await page.getByRole('button', {name: 'Next', exact:true}).click();
    await expect(page.locator('section.active h4')).toHaveText('Roadmap');
    await page.getByRole('button', {name:'Read the roadmap'}).click();
    await expect(page.locator('textarea').last()).toHaveValue('Read the roadmap');
    await page.route('**/api/artifacts/art_notes/content',route=>route.fulfill({contentType:'text/plain',body:'notes'}));
    const downloading = page.waitForEvent('download',{timeout:5000});
    await page.getByLabel('Download notes.txt').click();
    const downloaded = await downloading;
    const { readFile } = await import('node:fs/promises');
    expect(await readFile(await downloaded.path(),'utf8')).toBe('notes');
    await reconnect(gateway);
    await page.reload();
    await expect(title).toHaveCount(1);
    await expect(page.getByLabel('Download notes.txt')).toHaveCount(1);
    await expect(page.locator('time[datetime="2026-08-01T09:30:00Z"]')).toHaveCount(1);
    const draft = page.locator('textarea').last();
    await expect(draft).not.toHaveValue('Check the latest notes');
    await draft.fill('');
    await page.getByRole('button',{name:'Refresh',exact:true}).click();
    await expect(draft).toHaveValue('Check the latest notes');
    await page.screenshot({path:testInfo.outputPath('rich.png')});
    expect(errors).toEqual([]);
  } finally {
    await gateway.close();
  }
});

test('map pins follow the same selection as the place carousel', async ({page}, testInfo) => {
  const block = {version:1,type:'places',title:'Due tappe a Milano',fallback:'Duomo e Castello',
    items:[{title:'Duomo',lat:45.4642,lon:9.19,subtitle:'Piazza del Duomo'},
      {title:'Castello Sforzesco',lat:45.47,lon:9.179,subtitle:'Piazza Castello'}]};
  const rows = [{ ...messages[0], text:'Mostrami due tappe a Milano' }, {
    ...messages[0], id:'places', ordinal:2, author:{kind:'agent'}, role:'assistant',
    text:block.fallback, parts:[{kind:'ui_block',block}],
  }];
  const workerErrors = [];
  let tiles = 0;
  page.on('response', res => {
    const url = new URL(res.url());
    if (url.origin === 'https://tiles.openfreemap.org' && url.pathname.endsWith('.pbf') && res.ok()) tiles++;
  });
  page.on('console', msg => {
    if (msg.type() === 'error' && /worker|is not defined|content security policy/i.test(msg.text())) workerErrors.push(msg.text().slice(0,220));
  });
  const { gateway, errors } = await openTranscript(page,{rows,map:true});
  try {
    await expect(page.locator('button.pin')).toHaveCount(2);
    await expect(page.locator('canvas.maplibregl-canvas')).toBeVisible();
    await page.locator('button.pin').nth(1).click();
    await expect(page.locator('section.active h4')).toHaveText('Castello Sforzesco');
    await page.getByRole('button',{name:'Previous'}).click();
    await expect(page.locator('button.pin').first()).toHaveAttribute('aria-pressed','true');
    if (process.env.OPENAGENT_LIVE_MAP === '1') {
      await expect.poll(() => tiles, {timeout:15000}).toBeGreaterThan(0);
      await page.waitForTimeout(1200);
    }
    await page.screenshot({path:testInfo.outputPath('map.png')});
    expect([...errors, ...workerErrors]).toEqual([]);
  } finally { await gateway.close(); }
});

test('anchored cards and interrupted replies stay in order after reconnect and reload', async ({ page }) => {
  const [prompt, tool] = messages;
  const followup = { ...prompt, ordinal: 3, run_id: 'next-run', id: 'followup', text: 'Follow up' };
  const projection = (anchor, id, role, status, extra) => ({
    id, role, status, text: '', session_id: sessionId, created_at: dated,
    run_id: anchor.run_id, ordinal: anchor.ordinal, author: { kind: 'agent' }, ...extra,
  });
  const rows = [
    { ...prompt, transcript_after: [
      projection(prompt, 'lead', 'assistant', 'complete', { completeness: 'partial', text: 'I will inspect it.' }),
      projection(prompt, 'lookup', 'tool', 'complete', { tool_summary: {
        id: 'lookup', tool_call_id: 'lookup-call', tool_name: 'read_file', status: 'success',
      } }),
      projection(prompt, 'between', 'assistant', 'complete', { completeness: 'partial', text: 'Checking with a helper.' }),
      projection(prompt, 'delegation', 'tool', 'failed', { tool_summary: {
        id: 'delegation', tool_call_id: 'delegate-call', tool_name: 'delegate_task', status: 'failed',
        child_session_id: sessionId + '::sub::one',
      } }),
    ] },
    { ...tool, transcript_after: [
      projection(tool, 'partial', 'assistant', 'interrupted', { text: 'Only a draft' }),
    ] },
    { ...followup, transcript_after: [
      projection(followup, 'before-last', 'assistant', 'complete', { completeness: 'partial', text: 'One more step.' }),
      projection(followup, 'last', 'tool', 'failed', { tool_summary: {
        id: 'last', tool_call_id: 'last-call', tool_name: 'write_file', status: 'failed',
      } }),
      projection(followup, 'outcome', 'assistant', 'failed'),
    ] },
  ];
  const { gateway, errors } = await openTranscript(page, { rows });
  const child = page.getByLabel('Open sub-agent session Sub-agent', { exact: true });
  const text = value => page.getByText(value, { exact: true });
  const check = async () => {
    await expectOrder(text(prompt.text), text('I will inspect it.'), text('Reading file'), text('Checking with a helper.'),
      child, page.getByTestId('tool-invocation-' + tool.id), text('Interrupted · Partial response'), text('Only a draft'),
      text(followup.text), text('One more step.'), text('Editing file'), text('Failed'));
    await expect(child).toBeEnabled();
    await expect(child).toContainText('failed');
    await expect(page.getByTestId('tool-invocation-lookup')).toHaveCount(0);
    await expect(page.getByLabel('Show tool details: Reading file')).toHaveCount(0);
    await expect(page.getByTestId('oa-assistant-message').getByRole('button')).toHaveCount(0);
    await expect(page.getByLabel('Load earlier messages')).toHaveCount(0);
  };
  try {
    await check();
    await reconnect(gateway);
    await check();
    await page.reload();
    await check();
    expect(gateway.messagePages.every(entry => entry.interleaved && entry.rows.length === 3)).toBe(true);
    expect(errors).toEqual([]);
  } finally {
    await gateway.close();
  }
});

for (const reload of [false, true]) test('a new chat waits for creation before observing and still honors revocation' + (reload ? ' after reloading the draft' : ''), async ({ page }) => {
  const { gateway, errors } = await openTranscript(page, { sharedDelivery: true });
  const release = Promise.withResolvers();
  let created = false;
  let draftId;
  let reader;
  const early = [];
  const posts = [];
  const prompt = 'First request in the new chat';
  try {
    gateway.onObservation = (request, socket) => {
      const ids = new Set([...request.sessions, request.focus?.id]);
      for (const id of ids) {
        if (!id?.startsWith('session-')) continue;
        if (!created) {
          early.push(id);
          socket.send(JSON.stringify({ type: 'shared_revoked', session_id: id }));
        } else if (id === draftId) reader = socket;
      }
    };
    await page.route(/\/api\/sessions\/session-\d+$/, async route => {
      if (route.request().method() === 'GET') return route.fulfill({ status: 404, json: {} });
      if (route.request().method() !== 'PATCH') return route.abort();
      draftId = new URL(route.request().url()).pathname.split('/').at(-1);
      await release.promise;
      created = true;
      return route.fulfill({ json: { session_id: draftId } });
    });
    await page.route('**/api/collaboration/turns', route => {
      const body = route.request().postDataJSON();
      posts.push(body);
      return route.fulfill({ json: { session_id: body.session_id, request_id: body.request_id, pending: true } });
    });
    await expect(page.getByText(conclusion, { exact: true })).toBeVisible();
    await page.getByRole('button', { name: 'New session', exact: true }).first().click();
    if (reload) {
      await expect(page).toHaveURL(/session=session-\d+/);
      await page.reload();
      await expect(page.locator('textarea').last()).toBeVisible();
      expect(early).toEqual([]);
    }
    await page.locator('textarea').last().fill(prompt);
    await page.getByLabel('Send message', { exact: true }).click();
    await expect.poll(() => early.length ? 'revoked' : !!draftId).toBe(true);
    const row = page.getByTestId('oa-user-message').filter({ hasText: prompt });
    await expect(row).toBeVisible();
    expect(early).toEqual([]);
    expect(posts).toHaveLength(0);
    release.resolve();
    await expect.poll(() => !!reader && posts.length).toBe(1);
    expect(early).toEqual([]);
    expect(posts[0]).toMatchObject({ session_id: draftId, message: prompt });
    reader.send(JSON.stringify({ type: 'shared_revoked', session_id: draftId }));
    await expect(row).toHaveCount(0);
    expect(errors).toEqual([]);
  } finally {
    release.resolve();
    await gateway.close();
  }
});
