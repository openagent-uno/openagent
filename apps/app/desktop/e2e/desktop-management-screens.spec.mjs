import { once } from 'node:events';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { fileURLToPath } from 'node:url';
import { dirname, join, resolve } from 'node:path';
import { _electron as electron, expect, test as base } from '@playwright/test';
import { DeterministicGateway } from './fixtures.mjs';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const accountId = 'management-e2e';
const revision = 'a'.repeat(40);
const projectTask = {
  id: 'fixture-project-task', project: 'manual', revision, instruction: 'Verify the project setup',
  status: 'completed', result: null, review: false, computer: false, can_retry: false, can_checkpoint: false,
};

class ManagementGateway extends DeterministicGateway {
  skillName = 'Review checklist';
  member = false;
  schedules = ['Nightly review'];
  scheduleDelay = 0;
  notices = [];
  learning = { paused: false, defaults: {}, procedures: [] };
  decisions = [];
  workspace = { inbox: [], methods: [], files: [], reminders: [], plans: [], generated: 100, paused: false };
  changes = [];
  savedSchedules = [];

  async handleHttp(request, response) {
    const { pathname, searchParams, search } = new URL(request.url, 'http://fixture');
    const skill = { name: this.skillName, description: 'Review changes', category: 'Quality', archived: false };
    const skills = [skill, { ...skill, name: 'Retired checklist', archived: true }];
    let data;
    if (pathname === '/api/vault/graph') data = { nodes: [], edges: [] };
    if (pathname === '/api/me/workroom') {
      // Only the opt-in MLX scenario forwards workspace calls to a disposable
      // loopback gateway. The test device and unrelated screens stay local.
      if (this.modelOrigin) {
        const payload = [];
        for await (const chunk of request) payload.push(chunk);
        const result = await fetch(this.modelOrigin + pathname + search, {
          method: request.method, redirect: 'error',
          headers: { 'Content-Type': 'application/json' },
          body: payload.length ? Buffer.concat(payload) : undefined,
        });
        response.writeHead(result.status, { 'Content-Type': 'application/json' }).end(await result.text());
        return;
      }
      data = searchParams.has('inbox') ? { count: this.workspace.inbox.length } : this.workspace;
      if (request.method === 'PATCH') {
        let payload = '';
        for await (const chunk of request) payload += chunk;
        const change = JSON.parse(payload);
        this.changes.push(change);
        if (change.op === 'automation') {
          if (change.revision !== data.automation.revision) {
            response.writeHead(409).end();
            return;
          }
          data.automation = { ...data.automation, enabled: change.enabled, revision: 'next' };
        }
        if (change.op === 'propose') data.methods = [{
          title: change.title, id: 'm', revision: 'v1', state: 'draft', draft: change.steps, active: [], previous: [],
          source: 'manual', health: { uses: 0, helpful: 0, failures: 0, corrections: 0, examples: 0 },
        }];
        if (change.action === 'approve') {
          const m = data.methods[0];
          Object.assign(m, { state: 'active', active: m.draft, draft: [], revision: 'v2' });
        }
        if (change.op === 'plan') data.plans = [{
          id: 'p', revision: 'p1', title: 'Stock check', state: 'ready', spent: 0,
          budget: change.budget, context: change.context, tasks: [],
        }];
        if (change.op === 'advance') {
          const plan = data.plans[0];
          if (plan.revision !== change.revision || change.session !== 'e2e-session') {
            response.writeHead(409).end();
            return;
          }
          if (plan.revision === 'p1') Object.assign(plan, {revision: 'p2', spent: 4});
          else Object.assign(plan, {revision: 'p3', spent: 6, state: 'review'});
        }
        if (change.action === 'accept') {
          const board = change.op === 'team' ? data.teams[0] : data.plans[0];
          board.state = 'accepted';
        }
        if (change.op === 'remind') data.reminders = [{...change, id: 'r', revision: 'r1'}];
        if (change.op === 'complete') data.reminders = [];
        if (change.op === 'save') data.files = [{
          id: 'f', revision: 'f2', name: change.name, watch: false,
          versions: [{id: 'second', time: 12, size: 3}, {id: 'first', time: 10, size: 2}],
        }];
        if (change.op === 'preview') data = {id: change.version, text: change.version === 'first' ? 'Hi' : 'Bye', diff: '-Bye +Hi'};
        if (change.action === 'restore') data.files[0].versions.unshift({id: 'third', time: 13, size: 2, restored: 'first'});
      }
    }
    if (pathname === '/api/me/learning') {
      if (request.method === 'PATCH') {
        let payload = '';
        for await (const chunk of request) payload += chunk;
        const change = JSON.parse(payload);
        this.decisions.push(change);
        if (change.clear_procedures) this.learning.procedures = [];
        if ('paused' in change) this.learning.paused = change.paused;
        if (change.profile) {
          this.learning.procedures = [{ task: 'reports', revision: 'v1', origin: 'profile',
            steps: '1. Collect input\n2. Prepare a table', before: '1. Read input\n2. Summarize', state: 'draft' }];
        }
        if (change.action === 'approve') {
          Object.assign(this.learning.procedures[0], { state: 'active', revision: 'v2', suggest_schedule: true });
        }
        if (change.action === 'dismiss_schedule') this.learning.procedures[0].suggest_schedule = false;
        if (change.action === 'paused') this.learning.procedures[0].state = 'paused';
      }
      data = this.learning;
    }
    if (pathname === '/api/skills') data = { skills };
    if (pathname === '/api/skills/search') {
      const query = searchParams.get('q')?.toLowerCase() ?? '';
      data = { results: skills.filter(item => item.name.toLowerCase().includes(query)) };
    }
    if (pathname === '/api/mcps') {
      data = this.member ? { mcps: [], summaries: [{ id: 'fixture-connector', name: 'Example', enabled: true }] } : { mcps: [] };
    }
    if (pathname === '/api/marketplace/search') data = { servers: [] };
    if (pathname === '/api/marketplace/official') data = { available: true, connectors: [] };
    if (pathname === '/api/connectors') data = { available: true, connections: [] };
    if (pathname === '/api/project-tasks') {
      data = { projects: [{ id: 'manual', title: 'Operations manual', revisions: [{ label: 'Main', commit: revision }] }],
        tasks: [projectTask], next_cursor: null };
    }
    if (pathname === '/api/project-tasks/' + projectTask.id) data = projectTask;
    if (pathname === '/api/scheduled-tasks' && request.method === 'POST') {
      let payload = '';
      for await (const chunk of request) payload += chunk;
      data = JSON.parse(payload);
      this.savedSchedules.push(data);
    } else if (pathname === '/api/scheduled-tasks') {
      await new Promise(resolve => setTimeout(resolve, this.scheduleDelay));
      data = { tasks: this.schedules.map((name, i) => ({ id: i ? `fixture-schedule-${i}` : 'fixture-schedule', name,
        cron_expression: '0 3 * * *', prompt: 'Review the latest changes', enabled: true, run_once: false })) };
    }
    if (pathname === '/api/notices') data = { notices: this.notices };
    if (pathname.startsWith('/api/notices/') && request.method === 'DELETE') {
      this.notices = this.notices.filter(notice => notice.id !== pathname.split('/').pop());
      data = { ok: true };
    }
    if (data) {
      response.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify(data));
      return;
    }
    return super.handleHttp(request, response);
  }
}

const test = base.extend({
  management: async ({}, use) => {
    const profile = await mkdtemp(join(tmpdir(), 'openagent-management-'));
    const gateway = await new ManagementGateway({ webRoot: resolve(root, '../universal/dist'),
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
          id: accountId, name: 'Management Fixture', network: 'desktop-e2e', handle: 'e2e-user',
          agentHandle: 'fixture-agent', isLocal: true, createdAt: Date.now(),
        }]));
        await window.desktop.setItem('openagent:activeConnection', JSON.stringify({ accountId, sidecarPort: port }));
      }, { accountId, port: Number(new URL(gateway.baseUrl).port) });
      await page.reload();
      await expect(page.getByRole('button', { name: 'New session', exact: true })).toBeVisible();
      await use({ page, gateway });
    } finally {
      try {
        // On macOS closing the final window can leave the main process alive.
        // Exercise the product shutdown path and wait for its process to exit.
        if (app) {
          const child = app.process();
          if (child.exitCode == null && child.signalCode == null) {
            const receipt = join(profile, 'electron-quit');
            const exited = once(child, 'exit');
            await app.evaluate(({ app }, file) => {
              const fs = process.getBuiltinModule('node:fs');
              app.once('quit', (_event, code) => fs.writeFileSync(file, String(code)));
              setImmediate(() => app.quit());
            }, receipt);
            // The test runner can retain an Electron process after the
            // application has emitted quit. Reap only this fixture child.
            const cleanup = setTimeout(() => child.kill('SIGKILL'), 20_000);
            try {
              const [code, signal] = await exited;
              if (signal === 'SIGKILL') {
                expect(await readFile(receipt, 'utf8')).toBe('0');
                console.warn('Reaped the disposable Electron process after a clean app quit.');
              } else {
                expect(code).toBe(0);
              }
            } finally {
              clearTimeout(cleanup);
            }
          }
        }
      } finally {
        await gateway.close();
        await rm(profile, { recursive: true, force: true });
      }
    }
  },
});

const leadingIconGap = (input) => input.evaluate(node => {
  const icon = node.previousElementSibling;
  return icon ? Math.round(node.getBoundingClientRect().left - icon.getBoundingClientRect().right) : null;
});

test('Scheduled tiles keep independent controls and filter through the shared search field', async ({ management }) => {
  const { page } = management;
  await page.getByRole('button', { name: 'Scheduled', exact: true }).click();
  const open = page.getByRole('button', { name: 'Open task Nightly review' });
  await expect(open).toBeVisible();
  await expect(page.getByRole('switch', { name: 'Enable Nightly review' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Run history for Nightly review' })).toBeVisible();
  await expect(page.locator('button button')).toHaveCount(0);
  await expect(open.locator('button, [role="button"], [role="switch"]')).toHaveCount(0);

  const search = page.getByRole('textbox', { name: 'Search scheduled tasks' });
  expect(await leadingIconGap(search)).toBe(8);
  await search.fill('missing');
  await expect(page.getByText('No scheduled tasks match your search.')).toBeVisible();
  await expect(open).toHaveCount(0);
  await page.getByRole('button', { name: 'Clear search' }).click();
  await expect(open).toBeVisible();

  const title = await page.getByText('Nightly review', { exact: true }).boundingBox();
  await page.mouse.click(title.x + title.width / 2, title.y + title.height / 2);
  await expect(page).toHaveURL(/\/tasks\/fixture-schedule$/);
});

test('Skills uses the navigator action and refreshes after a failed WebSocket handshake', async ({ management }) => {
  const { page, gateway } = management;
  const reported = [];
  page.on('console', event => {
    if (event.type() === 'error' && event.text().startsWith('[WS] error:')) reported.push(event.text());
  });
  await page.getByRole('button', { name: 'Skills', exact: true }).click();
  await expect(page.getByText('Review checklist', { exact: true })).toBeVisible();
  const search = page.getByRole('textbox', { name: 'Search skills' });
  const add = page.getByRole('button', { name: 'New skill' });
  expect(await leadingIconGap(search)).toBe(8);
  await expect(page.getByRole('switch', { name: 'Show archived skills' })).toHaveCount(0);
  await expect(page.getByText('1 skill', { exact: true })).toHaveCount(0);
  await expect(page.getByText('Retired checklist', { exact: true })).toHaveCount(0);
  expect((await add.boundingBox()).y).toBeLessThan((await search.boundingBox()).y);
  await add.click();
  await expect(page.getByRole('textbox', { name: 'Name', exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Cancel', exact: true }).click();
  await search.fill('retired');
  await expect(page.getByText('No skill matches that')).toBeVisible();
  expect(await leadingIconGap(search)).toBe(8);
  await page.getByRole('button', { name: 'Clear search' }).click();

  gateway.skillName = 'Reconnected checklist';
  let handshakes = 0;
  gateway.chatServer.shouldHandle = () => handshakes++ > 0;
  for (const socket of gateway.chatServer.clients) socket.terminate();
  await expect(page.getByText('Connection interrupted. Skills will refresh when the agent reconnects.')).toBeVisible();
  await expect(page.getByText('Reconnected checklist', { exact: true })).toBeVisible();
  expect(handshakes).toBeGreaterThanOrEqual(2);
  expect(reported).toEqual([]);
});

test('Connectors keeps tab labels free of counts for owners and members', async ({ management }) => {
  const { page, gateway } = management;
  const connectors = page.getByRole('button', { name: 'Connectors', exact: true });
  await connectors.click();
  const builtin = page.getByRole('tab', { name: 'Builtin', exact: true });
  await expect(builtin).toBeVisible();
  await expect(page.getByRole('tab', { name: 'Custom', exact: true })).toBeVisible();
  await builtin.click();
  expect(await leadingIconGap(page.getByRole('textbox', { name: 'Filter bundled MCPs' }))).toBe(8);

  gateway.member = true;
  await page.getByRole('button', { name: 'Skills', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Skills', exact: true })).toBeVisible();
  await connectors.click();
  await expect(page.getByRole('tab', { name: 'Installed', exact: true })).toBeVisible();
});

test('Projects and its task detail start below their translucent headers', async ({ management }) => {
  const { page } = management;
  await page.getByRole('button', { name: 'Projects', exact: true }).click();
  const headerBottom = async (title) => {
    const bounds = await page.getByRole('heading', { name: title, exact: true }).boundingBox();
    return bounds.y + bounds.height;
  };
  const projectLabel = page.getByText('Project', { exact: true });
  await expect(projectLabel).toBeVisible();
  expect((await projectLabel.boundingBox()).y).toBeGreaterThan((await headerBottom('Projects')) + 16);

  await page.getByRole('button', { name: 'Open task · ' + revision.slice(0, 8), exact: true }).click();
  await expect(page).toHaveURL(/\/projects\/fixture-project-task$/);
  const instruction = page.getByText(projectTask.instruction, { exact: true }).filter({ visible: true });
  await expect(instruction).toBeVisible();
  expect((await instruction.boundingBox()).y).toBeGreaterThan((await headerBottom('Project task')) + 16);
});

test('Tile grids have their final columns from the first frame, and follow the window', async ({ management }) => {
  const { page, gateway } = management;
  gateway.schedules = ['Nightly review', 'Weekly review', 'Monthly review', 'Yearly review'];
  gateway.scheduleDelay = 400;
  await page.setViewportSize({ width: 1280, height: 800 });
  await page.evaluate(() => {
    const frames = window.gridFrames = [];
    const columns = () => {
      const tiles = [...document.querySelectorAll('[data-testid="tile-grid"] > *')].filter(tile => tile.checkVisibility());
      if (tiles.length) frames.push(new Set(tiles.map(tile => Math.round(tile.getBoundingClientRect().left))).size);
    };
    // A message posted from an animation frame is handled right after its paint.
    const painted = new MessageChannel();
    painted.port1.onmessage = columns;
    const next = () => { painted.port2.postMessage(null); requestAnimationFrame(next); };
    requestAnimationFrame(next);
  });
  await page.getByRole('button', { name: 'Scheduled', exact: true }).click();
  const tiles = page.getByRole('button', { name: /^Open task / });
  await expect(tiles).toHaveCount(4);
  const drawn = await page.evaluate(() => [...new Set(window.gridFrames)]);
  expect(drawn).toHaveLength(1);
  expect(drawn[0]).toBeGreaterThan(1);

  await page.setViewportSize({ width: 620, height: 800 });
  const lefts = async () => new Set(await tiles.evaluateAll(all => all.map(tile => Math.round(tile.getBoundingClientRect().left)))).size;
  await expect.poll(lefts).toBe(1);
});

test('A failed schedule is told once, over any screen, and opens its run', async ({ management }) => {
  const { page, gateway } = management;
  const notice = (id, name) => ({ id, title: `“${name}” did not complete`, body: 'The agent run failed. Please retry.',
    kind: 'scheduled_task', definition_id: 'fixture-schedule', run_id: `run-${id}`, created_at: 1 });
  const raise = () => { for (const socket of gateway.chatServer.clients) {
    socket.send(JSON.stringify({ type: 'resource_event', resource: 'notice', action: 'created' })); } };
  const alerts = page.getByRole('alert').filter({ hasText: 'did not complete' });

  gateway.notices = [notice('one', 'Nightly review'), notice('two', 'Weekly review')];
  raise();
  await expect(alerts).toHaveCount(2);
  await page.getByRole('button', { name: 'Skills', exact: true }).click();
  await expect(alerts).toHaveCount(2);

  await alerts.filter({ hasText: 'Weekly review' }).getByLabel('Dismiss').click();
  await expect(alerts).toHaveCount(1);
  await expect.poll(() => gateway.notices.map(item => item.id)).toEqual(['one']);

  // Raised while the app was closed: it is there when the app opens.
  await page.reload();
  await expect(alerts).toHaveCount(1);
  if (process.env.OPENAGENT_E2E_SCREENSHOT) await page.screenshot({ path: process.env.OPENAGENT_E2E_SCREENSHOT });
  await alerts.getByRole('button', { name: 'Open run' }).click();
  await expect(page).toHaveURL(/\/runs\/run-one\?kind=task&parentId=fixture-schedule$/);
  await expect(alerts).toHaveCount(0);
  await expect.poll(() => gateway.notices).toEqual([]);
});

test('Private learning previews a method, fences decisions and creates no live schedule', async ({ management }) => {
  const { page, gateway } = management;
  const click = name => page.getByRole('button', { name, exact: true }).click();
  await click('Memory');
  await click('Personal learning');
  await click('Pause learning');
  await click('Resume learning');
  await page.getByLabel('Procedure profile').fill(JSON.stringify({version: 1, task: 'reports', steps: ['collect', 'table']}));
  await click('Preview import');
  await expect(page.getByText(/Prepare a table/)).toBeVisible();
  await expect(page.getByText('Before 1. Read input 2. Summarize', {exact: true})).toBeVisible();
  expect(gateway.savedSchedules).toHaveLength(0);
  await click('Approve');
  await click('Review schedule');
  expect(gateway.savedSchedules).toHaveLength(0);
  await click('Save disabled');
  await expect(page.getByText(/Saved disabled/)).toBeVisible();
  await click('Pause');
  await expect(page.getByRole('button', { name: 'Resume', exact: true })).toBeVisible();
  expect(gateway.decisions.slice(-3)).toEqual([
    {task: 'reports', revision: 'v1', action: 'approve'},
    {task: 'reports', revision: 'v2', action: 'dismiss_schedule'},
    {task: 'reports', revision: 'v2', action: 'paused'},
  ]);
  expect(gateway.savedSchedules).toHaveLength(1);
  expect(gateway.savedSchedules[0]).toMatchObject({enabled: false, timezone: 'UTC', cron_expression: '0 9 * * 1'});
  await click('Forget all procedures');
  expect(gateway.decisions.at(-1)).not.toHaveProperty('clear_procedures');
  await click('Forget all');
  await expect(page.getByText('All procedures and drafts removed.')).toBeVisible();
  expect(gateway.learning.procedures).toEqual([]);
  expect(gateway.savedSchedules).toHaveLength(1);
});

test('Private workspace previews a method, stages a plan, completes a reminder and restores a copy', async ({ management }) => {
  const { page, gateway } = management;
  const click = name => page.getByRole('button', { name, exact: true }).click({ timeout: 10000 });
  await page.goto(new URL('/chat?session=e2e-session', gateway.baseUrl).href);
  await click('Memory');
  await click('Private workspace');
  await page.getByLabel('Reminder', {exact: true}).fill('Review quantities');
  await click('Daily');
  await click('Add reminder');
  await expect(page.getByText('Review quantities')).toBeVisible();
  expect(gateway.changes.at(-1)).toMatchObject({op: 'remind', repeat: 86400});
  await click('Done');
  await click('Methods');
  await page.getByLabel('Method name').fill('Stock check');
  await page.getByLabel('Steps or example').fill('Count boxes | Count bags\nCheck totals');
  await click('Save draft');
  await click('Approve');
  expect(gateway.changes.at(-1)).toEqual({op: 'method', action: 'approve', key: 'm', revision: 'v1'});
  await click('Plan');
  await page.getByLabel('Plan input').fill('3 boxes and 2 bags');
  await click('Create plan');
  await expect(page.getByText('Stock check · ready')).toBeVisible();
  expect(gateway.changes.at(-1)).toMatchObject({op: 'plan', key: 'm', revision: 'v2', budget: 12});
  await click('Run all stages');
  await click('Run plan');
  await expect(page.getByText('Stock check · review')).toBeVisible();
  expect(gateway.changes.filter(x => x.op === 'advance').map(x => x.revision)).toEqual(['p1', 'p2']);
  await click('Accept result');
  await expect(page.getByText('Stock check · accepted')).toBeVisible();
  await page.evaluate(() => {
    window.syntheticLocalFile = 'Bye';
    window.showOpenFilePicker = async () => [{
      name: 'notes.md',
      getFile: async () => new File([window.syntheticLocalFile], 'notes.md'),
      createWritable: async () => {
        let next;
        return { write: async value => { next = value; }, close: async () => { window.syntheticLocalFile = next; }, abort: async () => {} };
      },
    }];
  });
  await click('Files');
  await page.getByLabel('File name').fill('notes.md');
  await page.getByLabel('File contents').fill('Bye');
  await click('Save copy');
  await click('Preview version 1');
  await expect(page.getByText('-Bye +Hi')).toBeVisible();
  await click('Restore local file');
  expect(await page.evaluate(() => window.syntheticLocalFile)).toBe('Bye');
  await click('Replace file');
  await expect(page.getByText(/Local file restored/)).toBeVisible();
  expect(await page.evaluate(() => window.syntheticLocalFile)).toBe('Hi');
  await click('Restore version');
  expect(gateway.changes.at(-1).op).toBe('preview');
  await click('Continue');
  await expect(page.getByText(/bytes · restored/)).toBeVisible();
  expect(gateway.changes.at(-1)).toEqual({op: 'file', action: 'restore', key: 'f', revision: 'f2', version: 'first'});
});

if (process.env.OPENAGENT_WORKROOM_MLX_ORIGIN) {
  test('Private analysis through MLX and signed workspace gateway', async ({ management }) => {
    test.setTimeout(240_000);
    const { page, gateway } = management;
    const origin = process.env.OPENAGENT_WORKROOM_MLX_ORIGIN;
    expect(origin).toMatch(/^http:\/\/127\.0\.0\.1:\d+$/);
    gateway.modelOrigin = origin;
    const click = name => page.getByRole('button', { name, exact: true }).click({ timeout: 15_000 });
    await page.goto(new URL('/chat?session=e2e-session', gateway.baseUrl).href);
    await click('Memory');
    await click('Private workspace');
    await click('Methods');
    await page.getByLabel('Method name').fill('Crate audit');
    await page.getByLabel('Steps or example').fill(
      'Read the crate count | Read the pallet count\nAdd both counts and return just the number');
    await click('Save draft');
    await click('Approve');
    await click('Plan');
    await page.getByLabel('Plan input').fill('There are 6 crates and 4 pallets.');
    await click('Create plan');
    await click('Run all stages');
    await click('Run plan');
    await expect(page.getByText('Crate audit · review')).toBeVisible({ timeout: 195_000 });
    await expect(page.getByText('10', { exact: true })).toBeVisible();
    await expect(page.getByText('6 of 12 calls reserved')).toBeVisible();
    await click('Accept result');
    await expect(page.getByText('Crate audit · accepted')).toBeVisible();
  });
}

if (process.env.OPENAGENT_WORKROOM_MLX_ORIGIN) {
  test('Automatic agent team through signed gateway', async ({ management }) => {
    test.setTimeout(240_000);
    const { page, gateway } = management;
    const origin = process.env.OPENAGENT_WORKROOM_MLX_ORIGIN;
    expect(origin).toMatch(/^http:\/\/127\.0\.0\.1:\d+$/);
    gateway.modelOrigin = origin;
    const click = name => page.getByRole('button', { name, exact: true }).click({ timeout: 15_000 });
    await page.goto(new URL('/chat?session=e2e-session', gateway.baseUrl).href);
    await click('Memory');
    await click('Private workspace');
    await click('Teams');
    await page.getByLabel('Team goal').fill('Calculate the total items across both groups. Return just the number.');
    await page.getByLabel('Team input').fill('First group has 8 items. Second group has 5 items.');
    await click('Start team');
    await click('Continue');
    await expect(page.getByText(/calls reserved/)).toBeVisible();
    await click('Files');
    await expect(page.getByLabel('File name')).toBeVisible();
    await click('Teams');
    await expect(page.getByText(/^(REVIEW|EXHAUSTED|BLOCKED|PAUSED)\s+·/)).toBeVisible({ timeout: 195_000 });
    await expect(page.getByText(/^REVIEW\s+·/)).toBeVisible();
    await expect(page.getByText('13', { exact: true })).toBeVisible();
    await click('Show details');
    expect(await page.getByText(/^Agent .+ · reviewer /).count()).toBeGreaterThanOrEqual(3);
    await click('Accept team result');
    await expect(page.getByText(/^ACCEPTED\s+·/)).toBeVisible();
  });
}


test('Team review exposes different independent answers before acceptance', async ({ management }) => {
  const { page, gateway } = management;
  const click = name => page.getByRole('button', { name, exact: true }).click({ timeout: 15000 });
  gateway.workspace.teams = [{
    id: 'group', title: 'Choose a venue', context: 'Only Oak has a ramp.', revision: 'v3',
    strategy: 'independent', state: 'review', budget: 17, spent: 7,
    tasks: ['Ash', 'Oak', 'Oak'].map((answer, index) => ({
      index, answer, role: index === 2 ? 'synthesizer' : 'analyst',
      instruction: 'Find the accessible venue', needs: index === 2 ? [0, 1] : [],
      state: 'checked', attempts: [], feedback: '',
    })),
  }];
  await page.goto(new URL('/chat?session=e2e-session', gateway.baseUrl).href);
  await click('Memory');
  await click('Private workspace');
  await click('Teams');
  await expect(page.getByText(/Independent answers differ .*Ash .*Oak/)).toBeVisible();
  await expect(page.getByText('Only Oak has a ramp.')).toBeVisible();
  await click('Accept team result');
  await expect(page.getByText(/The agents gave different answers/)).toBeVisible();
  expect(gateway.changes).toHaveLength(0);
  await click('Continue');
  await expect(page.getByText(/^ACCEPTED\s+·/)).toBeVisible();
  expect(gateway.changes.at(-1)).toEqual({ op: 'team', key: 'group', revision: 'v3', action: 'accept' });
});

test('Automatic analysis shows source names and changes only future routing', async ({ management }) => {
  const { page, gateway } = management;
  const click = name => page.getByRole('button', { name, exact: true }).click({ timeout: 15000 });
  gateway.workspace.automation = { enabled: true, available: true, budget: 13, revision: '' };
  gateway.workspace.teams = [{
    id: 'group', title: 'Compare two reports', context: '', revision: 't',
    strategy: 'sources', automatic: true, sources: ['east.csv', 'west.csv'],
    state: 'review', budget: 13, spent: 6, tasks: [],
  }];
  await page.goto(new URL('/chat?session=e2e-session', gateway.baseUrl).href);
  await click('Memory');
  await click('Private workspace');
  await click('Teams');
  await expect(page.getByText('Started automatically from private chat')).toBeVisible();
  await expect(page.getByText('Sources · east.csv · west.csv')).toBeVisible();
  await expect(page.getByText(/up to 13 model calls/)).toBeVisible();
  await click('Turn off automatic analysis');
  await expect(page.getByText('Off for new private requests.')).toBeVisible();
  await click('Turn on automatic analysis');
  await expect(page.getByText('On for new private requests.')).toBeVisible();
  expect(gateway.changes).toEqual([
    { op: 'automation', enabled: false, revision: '' },
    { op: 'automation', enabled: true, revision: 'next' },
  ]);
});

if (process.env.OPENAGENT_WORKROOM_MLX_ORIGIN) {
  test('Automatic file analysis through private chat', async ({ management }) => {
    const { page, gateway } = management;
    const origin = process.env.OPENAGENT_WORKROOM_MLX_ORIGIN;
    expect(origin).toMatch(/^http:\/\/127\.0\.0\.1:\d+$/);
    gateway.modelOrigin = origin;
    const click = name => page.getByRole('button', { name, exact: true }).click({ timeout: 15_000 });
    await page.goto(new URL('/chat?session=e2e-session', gateway.baseUrl).href);
    await click('Memory');
    await click('Private workspace · 1 to review');
    await click('Teams');
    await expect(page.getByText('Started automatically from private chat')).toBeVisible();
    await expect(page.getByText('Sources · current.csv · pending.csv')).toBeVisible();
    await expect(page.getByText('13', { exact: true })).toBeVisible();
    await click('Show details');
    expect(await page.getByText(/^Agent .+ · reviewer /).count()).toBeGreaterThanOrEqual(3);
    await click('Accept team result');
    await expect(page.getByText(/^ACCEPTED\s+·/)).toBeVisible();
  });
}
