import asyncio
from pathlib import Path
from types import SimpleNamespace
import tempfile
import time
import unittest
from openagent_core import Runtime, RuntimeServices, RuntimeSettings
from openagent_core.contracts import ExecutionContext, PrincipalRef
from openagent_core.engine import MemoryDB
from openagent_storage_sqlite import SqliteRuntimeStore
from openagent_server.automation_authority import NativeAutomationAuthority
from openagent_server.automation_management import (
    AutomationRevisionChanged,
    NativeAutomationManagement,
)
from openagent_server.automation_execution import NativeAutomationExecution
from openagent_server.automation_execution import _runtime_deadline_seconds


class Policy:
    deny_capture=False
    async def authorize(self,context,action,resource,*,audience=()):
        if context.deferred and action.startswith('automation.'):
            return False
        return not (self.deny_capture and action=='automation.manage' and '/' in resource.resource_id)


class Executor:
    async def execute(self,request,context,runtime):
        return 'agent response'


class AutomationManagementTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory=tempfile.TemporaryDirectory()
        path=Path(self.directory.name)/'state.sqlite3'
        self.db=MemoryDB(db_path=str(path))
        await self.db.connect()
        self.policy=Policy()
        async def active(principal): return True
        self.service=SimpleNamespace(agent=SimpleNamespace(memory_db=self.db,name='agent',config={}),
            authorizer=self.policy,gateway=SimpleNamespace(runtime_principal_active=active))
        self.authority=NativeAutomationAuthority(self.service)
        self.service.automations=self.authority
        await self.authority.start()
        self.runtime=Runtime(RuntimeSettings('agent',path.parent),RuntimeServices(
            SqliteRuntimeStore(path),Executor(),self.policy,delegations=self.authority))
        self.service.runtime=self.runtime
        self.management=NativeAutomationManagement(self.service)
        self.execution=NativeAutomationExecution(self.service)
        self.service.automation_management=self.management
        self.service.automation_execution=self.execution
        await self.runtime.start()
        p=PrincipalRef('openagent','network','alice')
        self.context=ExecutionContext(p,p,p,'session','agent',(p,),ingress_id='trusted')

    async def asyncTearDown(self):
        await self.runtime.close()
        await self.db.close()
        self.directory.cleanup()

    async def test_tool_definition_and_grant_commit_together(self):
        row=await self.management.call('scheduled_task','create_scheduled_task',
            {'name':'Morning','cron_expression':'0 9 * * *','prompt':'Remember','timezone':'Europe/Rome'},self.context)
        definition=await self.authority.definition('task',row['id'])
        context=await self.authority.resolve('task',definition,'occurrence','child')
        self.assertTrue(await self.authority.validate(context))
        self.policy.deny_capture=True
        with self.assertRaises(PermissionError):
            await self.management.call('scheduled_task','update_scheduled_task',
                {'task_id':row['id'],'prompt':'Unauthorized edit'},self.context)
        self.assertEqual((await self.db.get_task(row['id']))['prompt'],'Remember')
        self.assertTrue(await self.authority.validate(context))

    async def test_rest_fields_and_disable_are_captured_in_same_transaction(self):
        async def create(store):
            return await store.add_event(name='Webhook',slug='hook',action_kind='prompt',
                prompt_template='hello',secret_enc='encrypted-placeholder',rate_limit_per_min=17,max_payload_bytes=54321)
        identifier=await self.management.mutate('event',create,self.context)
        definition=await self.authority.definition('event',identifier)
        self.assertEqual(definition['rate_limit_per_min'],17)
        self.assertEqual(definition['max_payload_bytes'],54321)
        context=await self.authority.resolve('event',definition,'delivery','child')
        await self.management.mutate('event',lambda store:store.update_event(identifier,enabled=False),self.context)
        self.assertFalse(await self.authority.validate(context))

    async def test_same_delivery_runs_deterministic_operation_once(self):
        row=await self.management.call('scheduled_task','create_scheduled_task',
            {'name':'Run','cron_expression':'0 9 * * *','prompt':'Remember'},self.context)
        calls=[]
        scheduler=SimpleNamespace(db=self.db)
        async def perform(task,**kwargs):
            calls.append(task['_runtime_run_id'])
            await self.db.add_task_run(task_id=task['id'],trigger=kwargs['trigger'],run_id=task['_runtime_run_id'])
            await self.db.update_task_run(task['_runtime_run_id'],status='success')
        for _ in range(2):
            await self.execution.run_task(scheduler,row,trigger='manual',request_id='same-request',payload=None,execute=perform)
        self.assertEqual(len(calls),1)

    async def test_successful_replacement_hook_finalizes_before_runtime_publish(self):
        from openagent_core.core.scheduler import Scheduler
        calls=[]
        async def hook(task,next_call):
            calls.append(task['id'])
        self.execution.register_task_hook('replacement',hook)
        for trigger in ('schedule','manual'):
            with self.subTest(trigger=trigger):
                row=await self.management.call('scheduled_task','create_scheduled_task',
                    {'name':'Replacement '+trigger,'cron_expression':'* * * * *',
                     'prompt':'Hook-owned operation'},self.context)
                scheduler=Scheduler(self.db,self.service.agent,execution_service=self.execution)
                async def forbidden_base(*args,**kwargs):
                    self.fail('A replacement hook must not call the standard executor')
                scheduler._execute_task=forbidden_base
                if trigger=='schedule':
                    await self.db.update_task(row['id'],next_run=1)
                    await scheduler._check_and_run()
                    await asyncio.gather(*tuple(scheduler._workflow_tasks))
                else:
                    for _ in range(2):
                        await scheduler.run_task(row,trigger='manual',request_id='replacement-manual')
                runs=await self.db.list_task_runs(row['id'])
                self.assertEqual(len(runs),1)
                self.assertEqual(runs[0]['status'],'success')
                self.assertIsNotNone(runs[0]['finished_at'])
                self.assertEqual(calls.count(row['id']),1)
                records=await (await self.db._conn.execute(
                    'SELECT status FROM session_runs WHERE session_id LIKE ?',
                    ('automation:task:'+row['id']+':%',))).fetchall()
                self.assertEqual([r[0] for r in records],['success'])

    async def test_replacement_hook_exception_stays_failed(self):
        from openagent_core.core.scheduler import Scheduler
        row=await self.management.call('scheduled_task','create_scheduled_task',
            {'name':'Broken hook','cron_expression':'* * * * *','prompt':'Work'},self.context)
        async def hook(task,next_call):
            raise RuntimeError('Hook failed before completion')
        self.execution.register_task_hook('replacement',hook)
        scheduler=Scheduler(self.db,self.service.agent,execution_service=self.execution)
        await self.db.update_task(row['id'],next_run=1)
        await scheduler._check_and_run()
        await asyncio.gather(*tuple(scheduler._workflow_tasks))
        runs=await self.db.list_task_runs(row['id'])
        self.assertEqual(len(runs),1)
        self.assertEqual(runs[0]['status'],'failed')

    async def test_auto_update_check_error_reaches_the_runtime(self):
        from unittest.mock import patch
        from openagent_server.server import _do_auto_update
        with patch('openagent_server.server.run_upgrade',
                   side_effect=RuntimeError('Check unavailable')):
            with self.assertRaisesRegex(RuntimeError,'Check unavailable'):
                await _do_auto_update(self.service.agent,'auto')

    async def test_delegated_executor_missing_finalize_is_not_hook_success(self):
        from openagent_core.core.scheduler import Scheduler
        row=await self.management.call('scheduled_task','create_scheduled_task',
            {'name':'Missing finalize','cron_expression':'* * * * *','prompt':'Work'},self.context)
        async def hook(task,next_call):
            return await next_call(task)
        self.execution.register_task_hook('delegating',hook)
        scheduler=Scheduler(self.db,self.service.agent,execution_service=self.execution)
        async def unfinished(task,**kwargs):
            pass
        scheduler._execute_task=unfinished
        await self.db.update_task(row['id'],next_run=1)
        await scheduler._check_and_run()
        await asyncio.gather(*tuple(scheduler._workflow_tasks))
        runs=await self.db.list_task_runs(row['id'])
        self.assertEqual(runs[0]['status'],'failed')

    async def test_task_policy_timeout_outlives_inner_execution_budget(self):
        self.service.agent.config={'automation': {'deadline_seconds': 960}}
        row=await self.management.call('scheduled_task','create_scheduled_task',
            {'name':'Long pipeline','cron_expression':'0 9 * * *','prompt':'Publish',
             'execution_policy': {'timeout_seconds': 3600}},self.context)
        requests=[]
        execute_operation=self.runtime.execute_operation

        async def capture(request,context,operation):
            requests.append(request)
            return await execute_operation(request,context,operation)

        self.runtime.execute_operation=capture
        scheduler=SimpleNamespace(db=self.db)

        async def perform(task,**kwargs):
            await self.db.add_task_run(task_id=task['id'],trigger=kwargs['trigger'],run_id=task['_runtime_run_id'])
            await self.db.update_task_run(task['_runtime_run_id'],status='success')

        await self.execution.run_task(
            scheduler,row,trigger='manual',request_id='long-request',payload=None,
            execute=perform,
        )

        self.assertEqual(len(requests),1)
        self.assertEqual(requests[0].deadline_seconds,3630)

    def test_event_policy_timeout_uses_the_same_outer_deadline_rule(self):
        self.assertEqual(
            _runtime_deadline_seconds(
                {},'event',{'execution_policy': {'timeout_seconds': 1800}},
            ),
            1830,
        )
        for kind in ('task','event','workflow'):
            self.assertIsNone(_runtime_deadline_seconds({},kind,{}))
            self.assertEqual(_runtime_deadline_seconds(
                {'automation': {'deadline_seconds': 120}},kind,{}),120)

    async def test_unbounded_task_has_no_implicit_runtime_deadline(self):
        row=await self.management.call('scheduled_task','create_scheduled_task',
            {'name':'Unbounded','cron_expression':'0 9 * * *','prompt':'Work'},self.context)
        requests=[]
        execute_operation=self.runtime.execute_operation
        async def capture(request,context,operation):
            requests.append(request)
            return await execute_operation(request,context,operation)
        self.runtime.execute_operation=capture
        async def perform(task,**kwargs):
            await self.db.add_task_run(task_id=task['id'],trigger=kwargs['trigger'],run_id=task['_runtime_run_id'])
            await asyncio.sleep(0.06)
            await self.db.update_task_run(task['_runtime_run_id'],status='success')
        await self.execution.run_task(SimpleNamespace(db=self.db),row,
            trigger='manual',request_id='unbounded',payload=None,execute=perform)
        self.assertIsNone(requests[0].deadline_seconds)

    async def _cancelled_projection(self, *, deadline):
        self.service.agent.config={'automation': {'deadline_seconds': deadline}}
        row=await self.management.call('scheduled_task','create_scheduled_task',
            {'name':'Cancellation','cron_expression':'0 9 * * *','prompt':'Work'},self.context)
        # Match scheduler admission: the occurrence is committed before the
        # Runtime deadline starts, not during a cancellable shared-DB write.
        projection_id='preclaimed-cancellation'
        row={**row,'_preclaimed_run_id':projection_id}
        await self.db.add_task_run(task_id=row['id'],trigger='manual',run_id=projection_id)
        started=asyncio.Event()
        captured=[]
        execute_operation=self.runtime.execute_operation
        async def capture(request,context,operation):
            captured.append((request,context))
            return await execute_operation(request,context,operation)
        self.runtime.execute_operation=capture
        projection_ids=[]
        async def perform(task,**kwargs):
            identifier=task['_runtime_run_id']
            projection_ids.append(identifier)
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await self.db.update_task_run(identifier,status='cancelled',error='Stopped by user')
                raise
        future=asyncio.create_task(self.execution.run_task(SimpleNamespace(db=self.db),row,
            trigger='manual',request_id='cancel-case',payload=None,execute=perform))
        await asyncio.wait_for(started.wait(),15)
        if deadline is None:
            request,context=captured[0]
            await self.runtime.cancel(request.run_id,context)
        with self.assertRaisesRegex(RuntimeError,'timed_out' if deadline else 'cancelled'):
            await asyncio.wait_for(future,30)
        request,context=captured[0]
        canonical=await self.runtime.get_run(request.run_id,context)
        return canonical,await self.db.get_task_run(projection_ids[0])

    async def test_runtime_timeout_projection_is_not_a_user_stop(self):
        canonical,projection=await self._cancelled_projection(deadline=5)
        self.assertEqual(canonical.status,'timed_out')
        self.assertEqual(projection['status'],'timed_out')
        self.assertEqual(projection['error'],'Automation runtime deadline exceeded')
        self.assertIsNotNone(projection['finished_at'])

    async def test_actual_user_stop_remains_cancelled(self):
        canonical,projection=await self._cancelled_projection(deadline=None)
        self.assertEqual(canonical.status,'cancelled')
        self.assertEqual(projection['status'],'cancelled')
        self.assertEqual(projection['error'],'Stopped by user')

    async def test_workflow_runtime_timeout_projection_is_not_a_user_stop(self):
        self.service.agent.config={'automation': {'deadline_seconds': 5}}
        row=await self.management.call('workflow','create_workflow',
            {'name':'Bounded workflow'},self.context)
        identifier='deadline-workflow'
        await self.db.add_workflow_run(workflow_id=row['id'],trigger='manual',run_id=identifier)
        started=asyncio.Event()
        async def perform(workflow,**kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await self.db.update_workflow_run(identifier,status='cancelled',error='Stopped by user')
                raise
        with self.assertRaisesRegex(RuntimeError,'timed_out'):
            await asyncio.wait_for(self.execution.run_workflow(
                SimpleNamespace(db=self.db),row,trigger='manual',inputs={},
                request_id=None,entry_node_id=None,run_id=identifier,execute=perform),30)
        self.assertTrue(started.is_set())
        projection=await self.db.get_workflow_run(identifier)
        self.assertEqual(projection['status'],'timed_out')
        self.assertEqual(projection['error'],'Automation runtime deadline exceeded')

    async def test_unapproved_manual_request_fails_before_enqueue(self):
        identifier=await self.db.add_task('Pending','* * * * *','hello',next_run=1)
        with self.assertRaisesRegex(PermissionError,'no active durable authorization'):
            await self.management.call('scheduled_task','run_scheduled_task_now',
                {'task_id':identifier,'wait':False},self.context)
        count=await (await self.db._conn.execute('SELECT COUNT(*) FROM task_run_requests')).fetchone()
        self.assertEqual(count[0],0)

    async def test_http_manual_runs_claim_once_and_preserve_projection(self):
        from contextlib import AsyncExitStack
        from uuid import NAMESPACE_URL, uuid5

        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        from openagent_core.automation_runtime import AutomationRuntime
        from openagent_server.gateway.api import scheduled_tasks, workflow_tasks

        entered = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def scheduled_handler(**arguments):
            calls.append(arguments["task"]["id"])
            entered.set()
            await release.wait()
            return {"fixture": "done"}

        async def noop(*_args):
            pass

        agent = self.service.agent
        agent.extensions = SimpleNamespace(scheduled_handler=scheduled_handler)
        agent.refresh_registries = noop
        agent.forget_session = noop
        automation = self.service.automation_runtime = AutomationRuntime(
            self.db, agent, self.execution, enabled_domains=("scheduler", "workflows"),
        )
        task = await self.management.call(
            "scheduled_task", "create_scheduled_task",
            {"name": "Manual task", "cron_expression": "0 9 * * *", "prompt": "Fixture"},
            self.context,
        )
        workflow = await self.management.call(
            "workflow", "create_workflow",
            {"name": "Manual workflow", "nodes": [
                {"id": "wait", "type": "wait", "config": {"mode": "duration", "seconds": 0.01}},
            ]}, self.context,
        )
        unapproved = await self.db.add_task("Unapproved", "0 9 * * *", "Fixture")
        @web.middleware
        async def trusted_ingress(request, handler):
            request["auth_kind"] = "device_cert"
            request["device_cert"] = SimpleNamespace(
                network_id="network", handle="alice", device_pubkey_hex="fixture-device",
            )
            return await handler(request)

        async def context(_request, _session_id):
            return self.context

        self.service.context = context
        app = web.Application(middlewares=[trusted_ingress])
        gateway = SimpleNamespace(
            _scheduler=automation.scheduler, runtime_service=self.service, broadcast_resource=noop,
        )
        app["gateway"] = gateway
        app.router.add_post("/api/scheduled-tasks/{id}/run", scheduled_tasks.handle_run)
        app.router.add_post("/api/workflows/{id}/run", workflow_tasks.handle_run)

        async with AsyncExitStack() as stack:
            await automation.start(self.runtime)
            stack.push_async_callback(automation.close)
            client = await stack.enter_async_context(TestClient(TestServer(app)))
            async def run(path, **payload):
                async with asyncio.timeout(10), client.post(path, json=payload) as response:
                    return response.status, await response.json()

            async def assert_first_run(response, request_id, run_id, trigger, get_run):
                status, row = response
                if status == 202:
                    # The scheduler can claim the same occurrence before the HTTP caller.
                    self.assertEqual(row, {"run_id": run_id, "request_id": request_id, "status": "running"})
                    async with asyncio.timeout(10):
                        while True:
                            row = await get_run(run_id)
                            if row and row["finished_at"] is not None:
                                break
                            await asyncio.sleep(0.01)
                else:
                    self.assertEqual(status, 200, row)
                self.assertEqual((row["id"], row["status"], row["trigger"]), (run_id, "success", trigger))

            task_path = f"/api/scheduled-tasks/{task['id']}/run"
            task_id = str(uuid5(NAMESPACE_URL, f"task:{task['id']}:task-key"))
            first = asyncio.create_task(run(task_path, request_id="task-key"))
            try:
                await asyncio.wait_for(entered.wait(), 10)
                pending, duplicate = await run(task_path, request_id="task-key")
                self.assertEqual(pending, 202)
                self.assertEqual(duplicate, {"run_id": task_id, "request_id": "task-key", "status": "running"})
            finally:
                release.set()
                first_response = await first
            await assert_first_run(first_response, "task-key", task_id, "manual", self.db.get_task_run)
            self.assertEqual(calls, [task["id"]])
            status, result = await run(task_path, request_id="task-key")
            self.assertEqual(status, 200, result)
            self.assertEqual((result["id"], result["status"], result["trigger"]), (task_id, "success", "manual"))
            self.assertEqual(calls, [task["id"]])
            self.assertEqual([row["id"] for row in await self.db.list_task_runs(task["id"])], [task_id])
            denied, _ = await run(f"/api/scheduled-tasks/{unapproved}/run", request_id="denied")
            self.assertEqual(denied, 403)
            self.assertEqual(await self.db.list_task_runs(unapproved), [])

            workflow_path = f"/api/workflows/{workflow['id']}/run"
            workflow_id = str(uuid5(NAMESPACE_URL, f"workflow:{workflow['id']}:workflow-key"))
            first_response = await run(workflow_path, request_id="workflow-key", inputs={"value": 1})
            await assert_first_run(first_response, "workflow-key", workflow_id, "api", self.db.get_workflow_run)
            status, result = await run(workflow_path, request_id="workflow-key", inputs={"value": 1})
            self.assertEqual(status, 200, result)
            self.assertEqual((result["id"], result["status"], result["trigger"]), (workflow_id, "success", "api"))
            status, conflict = await run(workflow_path, request_id="workflow-key", inputs={"value": 2})
            self.assertEqual((status, conflict["error"]), (409, "idempotency_conflict"))
            self.assertEqual([row["id"] for row in await self.db.list_workflow_runs(workflow['id'])], [workflow_id])

    async def test_delegated_task_can_run_separately_authorized_workflow(self):
        workflow=await self.management.call('workflow','create_workflow',
            {'name':'Approved gate'},self.context)
        task=await self.management.call('scheduled_task','create_scheduled_task',
            {'name':'Pipeline','cron_expression':'0 9 * * *','prompt':'Run gate'},self.context)
        delegated=await self.authority.resolve(
            'task',await self.authority.definition('task',task['id']),
            'task-occurrence','automation:task:occurrence',
        )
        async def claim():
            async with asyncio.timeout(5):
                while True:
                    rows = await self.db.claim_pending_workflow_requests(
                        definition_ids=(workflow["id"],), reserve_runs=True,
                    )
                    if rows:
                        return rows[0]
                    await asyncio.sleep(0.02)

        result, queued = await asyncio.gather(
            self.management.call(
                "workflow", "run_workflow",
                {"id_or_name": workflow["id"], "inputs": {}, "wait": False, "timeout_s": 5}, delegated,
            ),
            claim(),
        )
        self.assertEqual((queued["id"], queued["run_id"], queued["trigger"]),
                         (result["run_id"], result["run_id"], "ai"))
        owner = await (await self.db._conn.execute(
            "SELECT owner_principal_id FROM operational_resource_owners WHERE resource_id=?",
            (result["run_id"],),
        )).fetchone()
        self.assertEqual(owner[0], "user:alice")

    async def test_delegated_task_cannot_run_another_principals_workflow(self):
        workflow=await self.management.call('workflow','create_workflow',
            {'name':'Alice gate'},self.context)
        bob=PrincipalRef('openagent','network','bob')
        bob_context=ExecutionContext(
            bob,bob,bob,'bob-session','agent',(bob,),ingress_id='trusted-bob',
        )
        task=await self.management.call('scheduled_task','create_scheduled_task',
            {'name':'Bob pipeline','cron_expression':'0 9 * * *','prompt':'Run gate'},bob_context)
        delegated=await self.authority.resolve(
            'task',await self.authority.definition('task',task['id']),
            'task-occurrence','automation:task:occurrence',
        )
        with self.assertRaisesRegex(PermissionError,'another principal boundary'):
            await self.management.call('workflow','run_workflow',
                {'id_or_name':workflow['id'],'inputs':{},'wait':False,'timeout_s':300},delegated)

    async def test_unknown_definition_remains_due_and_unexecuted(self):
        from openagent_core.core.scheduler import Scheduler
        identifier=await self.db.add_task('Pending','* * * * *','hello',next_run=1)
        task=await self.db.get_task(identifier)
        self.assertFalse(await self.execution.definition_authorized('task',task))
        scheduler=Scheduler(self.db,self.service.agent,execution_service=self.execution)
        await scheduler._recalculate_next_runs()
        await scheduler._check_and_run()
        self.assertEqual((await self.db.get_task(identifier))['next_run'],1)
        self.assertEqual(await self.db.list_task_runs(identifier),[])

    async def test_unauthorized_disabled_definition_logs_no_warning(self):
        from unittest.mock import patch
        disabled_id=await self.db.add_task('Off','0 4 * * *','check',next_run=None)
        await self.db.update_task(disabled_id,enabled=False)
        enabled_id=await self.db.add_task('On','* * * * *','hello',next_run=1)
        events=[]
        with patch('openagent_server.automation_execution.elog',
                   lambda name,**fields: events.append((name,fields))):
            self.assertFalse(await self.execution.definition_authorized(
                'task',await self.db.get_task(disabled_id)))
            self.assertFalse(await self.execution.definition_authorized(
                'task',await self.db.get_task(enabled_id)))
        warned=[f['definition_id'] for n,f in events if n=='automation.authorization_required']
        self.assertEqual(warned,[enabled_id])

    async def test_historical_task_requires_exact_review_and_resumes_in_future(self):
        identifier=await self.db.add_task('Pending','* * * * *','hello',next_run=1)

        review=await self.management.review_authorization(
            'scheduled_task',identifier,self.context,
        )
        self.assertFalse(review['authorized'])
        self.assertEqual(review['definition']['id'],identifier)
        with self.assertRaises(AutomationRevisionChanged):
            await self.management.approve_authorization(
                'scheduled_task',identifier,'0'*64,self.context,
            )

        before=time.time()
        result=await self.management.approve_authorization(
            'scheduled_task',identifier,review['digest'],self.context,
        )
        self.assertTrue(result['authorized'])
        self.assertEqual(result['schedules_reconciled'],1)
        self.assertGreater((await self.db.get_task(identifier))['next_run'],before)
        approved=await self.management.review_authorization(
            'scheduled_task',identifier,self.context,
        )
        self.assertTrue(approved['authorized'])

    async def test_review_reports_sources_added_after_approval(self):
        from unittest.mock import patch
        identifier=await self.db.add_task('Daily','* * * * *','hello',next_run=1)
        tools=[SimpleNamespace(source_id='vault')]
        async def discover(context): return tuple(tools)
        with patch.object(self.runtime.capabilities,'discover',discover):
            review=await self.management.review_authorization(
                'scheduled_task',identifier,self.context,
            )
            self.assertEqual(review['capabilities']['granted'],[])
            self.assertEqual(review['capabilities']['missing'],[])
            await self.management.approve_authorization(
                'scheduled_task',identifier,review['digest'],self.context,
            )
            # A durable source configured after approval is not reachable by
            # scheduled runs until the owner approves again.
            tools.append(SimpleNamespace(source_id='shell'))
            stale=await self.management.review_authorization(
                'scheduled_task',identifier,self.context,
            )
            self.assertTrue(stale['authorized'])
            self.assertEqual(stale['capabilities']['granted'],['vault'])
            self.assertEqual(stale['capabilities']['missing'],['shell'])
            definition=await self.authority.definition('task',identifier)
            delegated=await self.authority.resolve('task',definition,'occurrence','child')
            self.assertNotIn('capability:shell',delegated.scopes)

            await self.management.approve_authorization(
                'scheduled_task',identifier,stale['digest'],self.context,
            )
            fresh=await self.management.review_authorization(
                'scheduled_task',identifier,self.context,
            )
            self.assertEqual(fresh['capabilities']['granted'],['shell','vault'])
            self.assertEqual(fresh['capabilities']['missing'],[])
            definition=await self.authority.definition('task',identifier)
            delegated=await self.authority.resolve('task',definition,'occurrence','child')
            self.assertIn('capability:shell',delegated.scopes)

    async def test_historical_workflow_and_event_can_be_reviewed_and_approved(self):
        workflow_id=await self.db.add_workflow(name='Historical workflow')
        event_id=await self.db.add_event(
            name='Historical event',slug='historical-event',action_kind='prompt',
            prompt_template='hello',secret_enc='encrypted-placeholder',
        )

        for kind,identifier in (
            ('workflow',workflow_id),
            ('event',event_id),
        ):
            review=await self.management.review_authorization(
                kind,identifier,self.context,
            )
            self.assertFalse(review['authorized'])
            self.assertNotIn('secret_enc',review['definition'])
            result=await self.management.approve_authorization(
                kind,identifier,review['digest'],self.context,
            )
            self.assertTrue(result['authorized'])
            self.assertTrue((await self.management.review_authorization(
                kind,identifier,self.context,
            ))['authorized'])

    async def test_explicit_config_action_captures_and_revokes_builtin_revision(self):
        identifier=await self.db.add_task('dream-mode','* * * * *','dream',next_run=1)

        captured=await self.management.capture_current_authorizations(
            'scheduled_task',[identifier],self.context,
        )
        self.assertTrue(captured[0]['authorized'])
        self.assertEqual(captured[0]['schedules_reconciled'],1)
        definition=await self.authority.definition('task',identifier)
        delegated=await self.authority.resolve(
            'task',definition,'occurrence','child',
        )
        self.assertTrue(await self.authority.validate(delegated))

        await self.db.update_task(identifier,enabled=0,next_run=None)
        revoked=await self.management.capture_current_authorizations(
            'scheduled_task',[identifier],self.context,
        )
        self.assertFalse(revoked[0]['authorized'])
        self.assertFalse(await self.authority.validate(delegated))

    async def test_approved_one_shot_executes_end_to_end_exactly_once(self):
        from openagent_core.core.scheduler import Scheduler

        identifier=await self.db.add_task(
            'One shot','@once:1','hello',next_run=1,
        )
        review=await self.management.review_authorization(
            'scheduled_task',identifier,self.context,
        )
        approved=await self.management.approve_authorization(
            'scheduled_task',identifier,review['digest'],self.context,
        )
        self.assertEqual(approved['schedules_reconciled'],0)

        calls=[]
        scheduler=Scheduler(
            self.db,self.service.agent,execution_service=self.execution,
        )

        async def perform(task,**_kwargs):
            calls.append(task['_runtime_run_id'])
            await self.db.update_task_run(
                task['_runtime_run_id'],status='success',output='done',
                finished_at=time.time(),
            )

        scheduler._execute_task=perform
        await scheduler._check_and_run()
        if scheduler._workflow_tasks:
            await asyncio.gather(*tuple(scheduler._workflow_tasks))
        await scheduler._check_and_run()

        task=await self.db.get_task(identifier)
        runs=await self.db.list_task_runs(identifier)
        self.assertFalse(task['enabled'])
        self.assertIsNone(task['next_run'])
        self.assertEqual(len(calls),1)
        self.assertEqual(len(runs),1)
        self.assertEqual(runs[0]['status'],'success')
        self.assertFalse(
            await self.execution.definition_authorized('task',task),
        )

    async def test_approved_one_shot_real_child_keeps_delegation_until_publish(self):
        """The durable child run is part of the already-admitted occurrence.

        A one-shot is disabled atomically when its task_runs row is claimed.
        Its child session therefore has to prove ancestry back to that claimed
        occurrence instead of relying on the now-disabled definition.  The
        simpler test above replaces the child executor and cannot cover this
        second Runtime admission boundary.
        """
        from openagent_core.core.scheduler import Scheduler

        identifier=await self.db.add_task(
            'One shot with child','@once:1','hello',next_run=1,
        )
        review=await self.management.review_authorization(
            'scheduled_task',identifier,self.context,
        )
        await self.management.approve_authorization(
            'scheduled_task',identifier,review['digest'],self.context,
        )

        scheduler=Scheduler(
            self.db,self.service.agent,execution_service=self.execution,
        )
        await scheduler._check_and_run()
        if scheduler._workflow_tasks:
            await asyncio.gather(
                *tuple(scheduler._workflow_tasks), return_exceptions=True,
            )

        task=await self.db.get_task(identifier)
        runs=await self.db.list_task_runs(identifier)
        self.assertFalse(task['enabled'])
        self.assertEqual(len(runs),1)
        self.assertEqual(runs[0]['status'],'success',runs[0].get('error'))
        self.assertFalse(
            await self.execution.definition_authorized('task',task),
        )
