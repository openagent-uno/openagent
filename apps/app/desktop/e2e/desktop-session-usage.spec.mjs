import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { _electron as electron, expect, test } from '@playwright/test';
import { DeterministicGateway } from './fixtures.mjs';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const nativeConnections = ['first', 'second'].map((name, index) => ({
  provider: name, provider_id: index + 1, enabled: true, reachable: true, metrics: null,
  accounts: [{ id: `${name}-account`, name: `${name} account`, status: index === 0 ? 'rate_limited' : 'ok',
    quota: { primary_window_minutes: 300, primary_used_percent: index === 0 ? 100 : 20,
      primary_reset_after_s: 7200, secondary_window_minutes: index === 0 ? 0 : 10080,
      secondary_used_percent: index === 0 ? 0 : 36 } }],
}));

class UsageGateway extends DeterministicGateway {
  pin = null;
  usageStatus = 200;
  showNewest = false;

  handleChatSocket(socket) {
    socket.on('message', raw => {
      const frame = JSON.parse(raw.toString());
      this.chatFrames.push(frame);
      if (frame.type === 'auth') socket.send(JSON.stringify({ type: 'auth_ok', agent_name: this.accountId, version: 'e2e' }));
    });
  }

  async handleHttp(request, response) {
    const url = new URL(request.url, 'http://fixture');
    const path = url.pathname;
    function json(body, status = 200) {
      response.writeHead(status, { 'Content-Type': 'application/json', 'Access-Control-Allow-Origin': '*' }).end(JSON.stringify(body));
    }
    if (request.method === 'OPTIONS') return super.handleHttp(request, response);
    if (path === '/api/agent/identity') return json({ name: this.accountId, system_prompt: '', revision: '0'.repeat(64), thumbnail: null });
    if (path === '/api/accounts') {
      return this.usageStatus === 200
        ? json({ providers: this.accountId === 'Atlas' ? nativeConnections : [] })
        : json({ error: 'Quota temporarily unavailable' }, this.usageStatus);
    }
    if (path === '/api/models') {
      const models = nativeConnections.map((provider, index) => ({
        id: index + 1, provider_id: provider.provider_id, provider_name: provider.provider,
        framework: 'api-based', kind: 'llm', model: 'text', runtime_id: `${provider.provider}:text`,
        display_name: 'Text model', enabled: true, provider_enabled: true, is_classifier: index === 0,
        metadata: { vendor: index === 0 ? 'anthropic' : 'openai', reasoning_effort: 'low', service_tier: 'default' },
      }));
      models.push({ ...models[1], id: 3, model: 'text-high', runtime_id: 'second:text-high', metadata: { ...models[1].metadata, base_model: 'text', reasoning_effort: 'high' } });
      models.push({ ...models[1], id: 4, model: 'text-priority', runtime_id: 'second:text-priority', metadata: { ...models[1].metadata, base_model: 'text', service_tier: 'priority' } });
      for (const [index, id] of ['claude-opus-4-8', 'claude-opus-5', 'claude-sonnet-5'].entries()) {
        models.push({ ...models[0], id: 8 + index, model: id, runtime_id: `first:${id}`,
          display_name: '', metadata: { vendor: 'anthropic' }, is_classifier: false });
      }
      if (this.showNewest && url.searchParams.get('chat_options') === '1') {
        const efforts = ['low', 'medium', 'high', 'xhigh', 'max', 'ultra'];
        const variants = efforts.flatMap(effort => [null, 'priority', 'ultrafast'].map(speed => ({
          runtime_id: `@model-options/second%3Afixture-2-sol/${effort}/${speed ?? ''}`,
          effort,
          speed,
          speed_label: speed === 'ultrafast' ? 'Ultrafast' : speed === 'priority' ? 'Fast' : null,
        })));
        models.push({ ...models[1], id: -2, model: 'fixture-2-sol',
          runtime_id: '@model-options/second%3Afixture-2-sol//', display_name: 'Fixture Sol 2',
          description: 'Current provider release', chat_options: { effort: 'low', speed: null, variants } });
      }
      return json({ models });
    }
    if (path === '/api/sessions/e2e-session/model') {
      if (request.method === 'PUT') {
        const chunks = [];
        for await (const chunk of request) chunks.push(chunk);
        this.pin = JSON.parse(Buffer.concat(chunks).toString()).runtime_id;
      } else if (request.method === 'DELETE') {
        this.pin = null;
      }
      return json({ session_id: 'e2e-session', runtime_id: this.pin, pinned: this.pin !== null });
    }
    if (path === '/api/sessions/e2e-session/context') {
      return json({ session_id: 'e2e-session', context_window: 10_000, used_tokens: 7_800, used_pct: 78,
        sections: [{ key: 'messages', label: 'Messages', tokens: 7_800, pct: 78 }, { key: 'free', label: 'Free', tokens: 2_200, pct: 22 }] });
    }
    return super.handleHttp(request, response);
  }
}

test('shows context and quota, switches the session account, and stages a reviewed agent handoff', async () => {
  const profile = await mkdtemp(join(tmpdir(), 'openagent-session-usage-'));
  const accounts = ['Atlas', 'Nova'];
  const [atlas, nova] = await Promise.all(accounts.map(async accountId => {
    const gateway = await new UsageGateway({ accountId, networkId: accountId, deviceId: 'usage-device',
      agentNodeId: accountId, webRoot: resolve(root, '../universal/dist') }).start();
    gateway.runMessages = [{ role: 'user', text: `Original work on ${accountId}`, timestamp: 1700000000 }];
    return gateway;
  }));
  let app;
  try {
    app = await electron.launch({ cwd: root,
      args: [root, `--user-data-dir=${profile}`, '--use-mock-keychain'],
      env: { ...process.env, NODE_ENV: 'test', OPENAGENT_DESKTOP_E2E: '1',
        HOME: profile, USERPROFILE: profile, XDG_CONFIG_HOME: join(profile, '.config'),
        OPENAGENT_DESKTOP_E2E_RENDERER_URL: atlas.baseUrl,
        OPENAGENT_DESKTOP_E2E_LOOPBACK: JSON.stringify([atlas, nova].map(gateway => gateway.loopbackConfig())) },
    });
    const page = await app.firstWindow();
    page.setDefaultTimeout(10_000);
    await page.setViewportSize({ width: 1280, height: 820 });
    await page.evaluate(async ids => {
      await window.desktop.setItem('openagent:accounts', JSON.stringify(ids.map(id => ({
        id, name: id, network: 'desktop-e2e', handle: 'e2e-user', agentHandle: 'e2e-agent',
        isLocal: true, createdAt: Date.now(),
      }))));
      await window.desktop.setItem('openagent:activeConnection', JSON.stringify({ accountId: ids[0] }));
    }, accounts);
    await page.reload();
    await expect(page.getByText('Original work on Atlas')).toBeVisible();
    const composer = page.getByPlaceholder('Message OpenAgent...');
    await expect.poll(async () => (await composer.boundingBox())?.height).toBeGreaterThanOrEqual(64);
    await page.getByRole('button', { name: 'Context 78%', exact: true }).click();
    await expect(page.getByText('Session context', { exact: true })).toBeVisible();
    await expect(page.getByText('Messages', { exact: true }).last()).toBeVisible();
    await page.getByRole('button', { name: 'Close context details' }).click();
    await expect(page.getByText('Session context', { exact: true })).toHaveCount(0);

    const modelButton = page.getByRole('button', { name: 'Choose model', exact: true });
    const picker = page.getByTestId('chat-model-picker');
    const controls = picker.getByTestId('chat-model-controls');
    const anthropicTab = picker.getByRole('tab', { name: 'Anthropic' });
    const openaiTab = picker.getByRole('tab', { name: 'OpenAI' });
    await modelButton.click();
    await page.getByRole('button', { name: 'Context 78%', exact: true }).click();
    await expect(picker).toHaveCount(0);
    await expect(page.getByText('Session context', { exact: true })).toBeVisible();
    const composerBounds = await composer.boundingBox();
    await composer.click({ position: { x: composerBounds.width - 16, y: 20 } });
    await expect(page.getByText('Session context', { exact: true })).toHaveCount(0);
    await expect(composer).toBeFocused();
    await modelButton.click();
    await composer.click({ position: { x: composerBounds.width - 16, y: 20 } });
    await expect(picker).toHaveCount(0);
    await expect(composer).toBeFocused();
    await modelButton.click();
    await expect(picker.getByRole('textbox', { name: 'Search models' })).toBeFocused();
    await page.keyboard.press('Escape');
    await expect(picker).toHaveCount(0);
    await modelButton.click();
    await expect(controls.getByText('Preview · Claude Opus 5', { exact: true })).toBeVisible();
    await expect(controls.getByText('Effort', { exact: true })).toHaveCount(0);
    await expect(controls.getByText('Speed', { exact: true })).toHaveCount(0);
    await openaiTab.click();
    await expect(controls.getByText('Preview · Text model', { exact: true })).toBeVisible();
    expect(atlas.pin).toBeNull();
    await controls.getByRole('button', { name: 'Effort High' }).click();
    await expect.poll(() => atlas.pin).toBe('second:text-high');
    await expect(controls.getByText('Preview · Text model', { exact: true })).toHaveCount(0);
    await picker.getByRole('button', { name: /Auto \(router\)/ }).click();
    await expect.poll(() => atlas.pin).toBeNull();
    await picker.getByRole('button', { name: 'Close model picker' }).click();

    await page.getByRole('button', { name: /^Usage, Limited/ }).click();
    await expect(page.getByText(/Weekly · 36% used/).last()).toBeVisible();
    await expect(page.getByText(/Second window · 0% used/)).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Use account first account' })).toHaveCount(0);
    await page.getByRole('button', { name: 'Use account second account' }).click();
    await expect.poll(() => atlas.pin).toBe('second:text');
    await expect(page.getByRole('button', { name: 'Usage, 64% left' })).toBeVisible();

    atlas.usageStatus = 503;
    await page.getByRole('button', { name: 'Refresh usage' }).click();
    await expect(page.getByText('Last reported usage. Refresh failed.')).toBeVisible();
    await expect(page.getByText('second account', { exact: true })).toBeVisible();
    atlas.usageStatus = 200;
    await page.getByRole('button', { name: 'Refresh usage' }).click();
    await expect(page.getByText('Last reported usage. Refresh failed.')).toHaveCount(0);

    const usageButton = page.getByRole('button', { name: 'Usage, 64% left', exact: true });
    const usageTitle = page.getByText('Provider usage', { exact: true });
    await composer.click({ position: { x: composerBounds.width - 16, y: 20 } });
    await expect(usageTitle).toHaveCount(0);
    await usageButton.click();
    await expect(usageTitle).toBeVisible();
    await usageButton.click();
    await expect(usageTitle).toHaveCount(0);
    await usageButton.click();
    await expect(usageTitle).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(usageTitle).toHaveCount(0);
    await usageButton.click();
    await page.getByRole('button', { name: 'Close usage details' }).click();
    await expect(usageTitle).toHaveCount(0);
    await modelButton.click();
    await expect(openaiTab).toHaveAttribute('aria-selected', 'true');
    await expect(picker.getByText('64% left', { exact: true })).toBeVisible();
    await anthropicTab.click();
    await expect(anthropicTab).toHaveAttribute('aria-selected', 'true');
    await expect(picker.getByRole('button', { name: 'Text model, first account' })).toBeVisible();
    await expect(picker.getByRole('heading', { name: 'Opus', exact: true })).toBeVisible();
    expect(await picker.getByRole('button', { name: /^Claude Opus/ }).allTextContents()).toEqual(['Claude Opus 5', 'Claude Opus 4.8']);
    await expect(picker.getByRole('button', { name: 'Text model, second account' })).toHaveCount(0);
    await openaiTab.click();
    await picker.getByRole('textbox', { name: 'Search models' }).fill('second account');
    await expect(picker.getByRole('button', { name: 'Text model, second account' })).toBeVisible();
    await picker.getByRole('button', { name: 'Speed Default, menu' }).click();
    await expect(page.getByRole('button', { name: 'Speed Priority', exact: true })).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(page.getByRole('button', { name: 'Speed Priority', exact: true })).toHaveCount(0);
    await expect(picker).toBeVisible();
    await picker.getByRole('button', { name: 'Speed Default, menu' }).click();
    await page.getByLabel('Dismiss menu', { exact: true }).click({ position: { x: 8, y: 8 } });
    await expect(page.getByRole('button', { name: 'Speed Priority', exact: true })).toHaveCount(0);
    await expect(picker).toBeVisible();
    await picker.getByRole('button', { name: 'Speed Default, menu' }).click();
    await page.getByRole('button', { name: 'Speed Priority', exact: true }).click();
    await expect.poll(() => atlas.pin).toBe('second:text-priority');
    await picker.getByRole('button', { name: 'Speed Priority, menu' }).click();
    await page.getByRole('button', { name: 'Speed Default', exact: true }).click();
    await expect.poll(() => atlas.pin).toBe('second:text');
    await picker.getByRole('button', { name: 'Effort High' }).click();
    await expect.poll(() => atlas.pin).toBe('second:text-high');
    await picker.getByRole('button', { name: 'Close model picker' }).click();

    atlas.showNewest = true;
    await modelButton.click();
    await picker.getByRole('button', { name: 'Fixture Sol 2, second account' }).click();
    await expect(picker.getByText('Current provider release', { exact: true })).toBeVisible();
    await expect(controls.getByRole('button', { name: /^Effort (Low|Medium|High|XHigh|Max|Ultra)$/ })).toHaveCount(6);
    await controls.getByRole('button', { name: 'Effort Ultra', exact: true }).click();
    await expect.poll(() => atlas.pin).toBe('@model-options/second%3Afixture-2-sol/ultra/');
    await controls.getByRole('button', { name: 'Choose speed' }).click();
    await expect(page.getByRole('button', { name: 'Speed Default', exact: true })).toHaveCount(0);
    await page.getByRole('button', { name: 'Speed Ultrafast', exact: true }).click();
    await expect.poll(() => atlas.pin).toBe('@model-options/second%3Afixture-2-sol/ultra/ultrafast');
    await controls.getByRole('button', { name: 'Speed Ultrafast, menu', exact: true }).click();
    await page.getByRole('button', { name: 'Clear speed', exact: true }).click();
    await expect.poll(() => atlas.pin).toBe('@model-options/second%3Afixture-2-sol/ultra/');
    await picker.getByRole('button', { name: 'Close model picker' }).click();

    await composer.fill('Draft before moving');
    const handoffButton = page.getByRole('button', { name: 'Continue on another agent' });
    await handoffButton.click();
    const preview = page.getByRole('textbox', { name: 'Handoff draft' });
    await expect(preview).toBeVisible();
    await page.getByRole('button', { name: 'Close handoff', exact: true }).click();
    await expect(preview).toHaveCount(0);
    await expect(composer).toHaveValue('Draft before moving');
    await handoffButton.click();
    await expect(preview).toHaveValue(/Original work on Atlas[\s\S]*Draft before moving/);
    await page.getByRole('radio', { name: 'Nova', exact: true }).click();
    await preview.fill('Reviewed continuation for Nova');
    await page.getByRole('button', { name: 'Open draft' }).click();
    await expect(page.getByTestId('agent-rail-account-Nova').getByTestId('selected-agent-marker')).toBeVisible();
    await expect(composer).toHaveValue('Reviewed continuation for Nova');
    await expect(page.getByRole('button', { name: 'Usage', exact: true })).toBeVisible();
    await expect(page.getByText('Original work on Atlas')).toHaveCount(0);
    expect(nova.chatFrames.some(frame => JSON.stringify(frame).includes('Reviewed continuation for Nova'))).toBe(false);
    expect(nova.pin).toBeNull();

    const hostButton = page.getByRole('button', { name: /^Choose session host/ });
    const hostTitle = page.getByRole('heading', { name: 'Choose session host' });
    await hostButton.click();
    await expect(hostTitle).toBeVisible();
    await page.getByTestId('session-destination-backdrop').click({ position: { x: 8, y: 8 } });
    await expect(hostTitle).toHaveCount(0);
    await hostButton.click();
    await expect(page.getByRole('dialog').getByRole('heading', { name: 'Choose session host' })).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(hostTitle).toHaveCount(0);
    await hostButton.click();
    await page.getByRole('radio', { name: 'Atlas', exact: true }).click();
    await page.getByRole('button', { name: 'New session', exact: true }).last().click();
    await expect(page.getByTestId('agent-rail-account-Atlas').getByTestId('selected-agent-marker')).toBeVisible();
    await expect(composer).toHaveValue('');
    await expect(page.getByText('Original work on Atlas')).toHaveCount(0);
  } finally {
    await app?.close();
    await Promise.all([atlas.close(), nova.close()]);
    await rm(profile, { recursive: true, force: true });
  }
});
