import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { _electron as electron, expect, test } from '@playwright/test';
import { DeterministicGateway } from './fixtures.mjs';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const nodes = Array.from({ length: 12587 }, (_, index) => ({ id: `note-${index}`, label: `Note ${index}`, tags: [] }));
const graph = { nodes, edges: nodes.map((node, index) => ({ source: node.id, target: nodes[(index + 1) % nodes.length].id })) };

class ResourceGateway extends DeterministicGateway {
  scheduleStatus = 503;
  taskName = 'Initial schedule';
  graphReads = 0;

  async handleHttp(request, response) {
    const path = new URL(request.url, 'http://fixture').pathname;
    if (path === '/api/scheduled-tasks') {
      const task = { id: 'fixture-task', name: this.taskName, cron_expression: '0 * * * *',
        prompt: 'A scheduled prompt', enabled: true, run_once: false };
      response.writeHead(this.scheduleStatus, { 'Content-Type': 'application/json' });
      response.end(JSON.stringify(this.scheduleStatus === 200 ? { tasks: [task] } : { error: 'Temporarily unavailable' }));
      return;
    }
    if (path === '/api/vault/graph') {
      this.graphReads++;
      response.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify(graph));
      return;
    }
    return super.handleHttp(request, response);
  }
}

test('a failed schedule read is recoverable and a vault-sized graph keeps navigation responsive', async () => {
  const profile = await mkdtemp(join(tmpdir(), 'openagent-resource-recovery-'));
  const accountId = 'resource-recovery';
  const gateway = await new ResourceGateway({ webRoot: resolve(root, '../universal/dist'),
    accountId, networkId: 'fixture-network', deviceId: 'fixture-device', agentNodeId: 'fixture-agent' }).start();
  let app;
  try {
    const packaged = process.env.OPENAGENT_E2E_PACKAGED_APP;
    app = await electron.launch({ cwd: root,
      executablePath: packaged ? join(packaged, 'Contents', 'MacOS', 'OpenAgent') : undefined,
      args: packaged ? ['--use-mock-keychain', '--local-e2e', `--e2e-user-data-dir=${profile}`]
        : [root, `--user-data-dir=${profile}`, '--use-mock-keychain'],
      env: { ...process.env, NODE_ENV: 'test', OPENAGENT_DESKTOP_E2E: '1',
        HOME: profile, USERPROFILE: profile, XDG_CONFIG_HOME: join(profile, '.config'),
        OPENAGENT_DESKTOP_E2E_RENDERER_URL: `${gateway.baseUrl}/`,
        OPENAGENT_DESKTOP_E2E_LOOPBACK: JSON.stringify(gateway.loopbackConfig()) },
    });
    const page = await app.firstWindow();
    await page.evaluate(async ({ accountId, port }) => {
      await window.desktop.setItem('openagent:accounts', JSON.stringify([{
        id: accountId, name: 'Resource Fixture', network: 'desktop-e2e', handle: 'e2e-user',
        agentHandle: 'fixture-agent', isLocal: true, createdAt: Date.now(),
      }]));
      await window.desktop.setItem('openagent:activeConnection', JSON.stringify({ accountId, sidecarPort: port }));
    }, { accountId, port: Number(new URL(gateway.baseUrl).port) });
    await page.reload();
    const scheduled = page.getByRole('button', { name: 'Scheduled', exact: true });
    await scheduled.click();
    await expect(page.getByText('Temporarily unavailable')).toBeVisible();
    await expect(page.getByText('No scheduled tasks yet')).toHaveCount(0);

    gateway.scheduleStatus = 200;
    await page.getByRole('button', { name: 'Retry', exact: true }).click();
    await expect(page.getByText('Initial schedule', { exact: true })).toBeVisible();

    gateway.taskName = 'Schedule after reconnect';
    for (const socket of gateway.chatServer.clients) socket.terminate();
    await expect(page.getByText('Initial schedule', { exact: true })).toBeVisible();
    await expect(page.getByText('Schedule after reconnect', { exact: true })).toBeVisible();

    await page.getByRole('button', { name: 'Memory', exact: true }).click();
    await expect(page.locator('canvas')).toBeVisible();
    expect(gateway.graphReads).toBe(1);
    await scheduled.click();
    await expect(page.getByText('Schedule after reconnect', { exact: true })).toBeVisible();
  } finally {
    try { await app?.close(); } finally {
      await gateway.close();
      await rm(profile, { recursive: true, force: true });
    }
  }
});
