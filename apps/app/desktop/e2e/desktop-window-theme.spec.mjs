import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { fileURLToPath } from 'node:url';
import { dirname, join, resolve } from 'node:path';
import { _electron as electron, expect, test } from '@playwright/test';
import { DeterministicGateway } from './fixtures.mjs';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const accountId = 'theme-e2e';

/** Start the app on `profile`. Every start serves the page from a new port, so
 *  nothing the page keeps for its origin is available to the next one. */
async function start(profile, use) {
  const gateway = await new DeterministicGateway({ webRoot: resolve(root, '../universal/dist'),
    accountId, networkId: 'fixture-network', deviceId: 'fixture-device', agentNodeId: 'fixture-agent' }).start();
  let app;
  try {
    app = await electron.launch({ cwd: root,
      args: [root, `--user-data-dir=${profile}`, '--use-mock-keychain'],
      env: { ...process.env, NODE_ENV: 'test', OPENAGENT_DESKTOP_E2E: '1',
        HOME: profile, USERPROFILE: profile, XDG_CONFIG_HOME: join(profile, '.config'),
        OPENAGENT_DESKTOP_E2E_RENDERER_URL: gateway.baseUrl,
        OPENAGENT_DESKTOP_E2E_LOOPBACK: JSON.stringify(gateway.loopbackConfig()) },
    });
    const page = await app.firstWindow();
    await page.evaluate(async ({ accountId, port }) => {
      await window.desktop.setItem('openagent:accounts', JSON.stringify([{
        id: accountId, name: 'Theme Fixture', network: 'desktop-e2e', handle: 'e2e-user',
        agentHandle: 'fixture-agent', isLocal: true, createdAt: Date.now(),
      }]));
      await window.desktop.setItem('openagent:activeConnection', JSON.stringify({ accountId, sidecarPort: port }));
    }, { accountId, port: Number(new URL(gateway.baseUrl).port) });
    await page.reload();
    await expect(page.getByRole('button', { name: 'New session', exact: true })).toBeVisible();
    const background = () => app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].getBackgroundColor());
    const created = () => page.evaluate(() => window.desktop.themeMode);
    const drawn = () => page.evaluate(() => document.documentElement.dataset.theme);
    await use({ page, background, created, drawn });
  } finally {
    try { await app?.close(); } finally { await gateway.close(); }
  }
}

test('A light theme is kept across restarts, from the empty window on', async () => {
  const profile = await mkdtemp(join(tmpdir(), 'openagent-theme-'));
  try {
    await start(profile, async ({ page, background, created, drawn }) => {
      expect([await created(), await drawn(), await background()]).toEqual(['dark', 'dark', '#050810']);
      await page.getByRole('button', { name: 'Settings', exact: true }).click();
      await page.getByText('Appearance', { exact: true }).click();
      await page.getByText('Light', { exact: true }).click();
      await expect.poll(drawn).toBe('light');
      await expect.poll(background).toBe('#F3F6FB');
    });
    await start(profile, async ({ background, created, drawn }) => {
      expect([await created(), await drawn(), await background()]).toEqual(['light', 'light', '#F3F6FB']);
    });
  } finally {
    await rm(profile, { recursive: true, force: true });
  }
});
