"""A validated phase ends once, survives retry and treats knowledge changes as feedback."""

import json
import unittest
from unittest.mock import patch

from tests.services.communication import test_reasoning as fixture


class PhaseOutputs(unittest.TestCase):
    setUp = fixture.DiscussionReasoning.setUp
    start = fixture.DiscussionReasoning.start
    models = fixture.DiscussionReasoning.models
    active = fixture.DiscussionReasoning.active
    plan = fixture.DiscussionReasoning.plan

    def setup_job(self):
        self.models()
        (self.project/'src').mkdir()
        path=self.project/'src/logic.py'
        path.write_text('old implementation')
        self.peer.proposals=[self.plan(), {'communication':{'kind':'post_comment','intent':'followup','body':'Scope understood.','question_ids':[]}}]
        service=self.start(model_profile='reply')
        service.pause('all')
        store,job=self.active(service)
        return service,store,job,path

    def test_prepared_phases_reuse_without_extra_completion_calls(self):
        service,store,job,path=self.setup_job()
        agent=service.runtime.maintenance.agent
        first=agent.run(job)
        self.assertEqual([r['model'] for r in self.peer.models], ['planner','writer'])
        saved=store.ms.job_get(job['id'])['phase_outputs']
        self.assertEqual(set(saved), {'assessment','reply'})
        self.assertEqual(agent.run(job),first)
        self.assertEqual(len(self.peer.models),2)
        path.write_text('unrelated implementation change')
        self.assertEqual(agent.run(job),first)
        self.assertEqual(len(self.peer.models),2)
        self.assertEqual(self.peer.writes,[])

    def test_waiting_conversation_can_run_between_assessment_and_draft(self):
        from homebrew_harness.services.agent import JobYielded

        service, store, job, _ = self.setup_job()
        agent = service.runtime.maintenance.agent
        other = service.converse("Check progress.")
        with self.assertRaises(JobYielded):
            agent.run(job)
        store.ms.finish(job, yielded_seconds=1)
        health = service.health()["communication"]
        self.assertEqual(health["retrying"]["count"], 0)
        self.assertEqual(health["queued"]["examples"][0]["job_id"], job["id"])
        next_job = store.ms.claim_job()
        self.assertEqual(next_job["id"], other["job_id"])
        store.ms.finish(next_job, {"text": "In progress."})
        resumed = store.ms.claim_job()
        self.assertEqual(resumed["id"], job["id"])
        store.ms.finish(resumed, agent.run(resumed))
        self.assertEqual([r["model"] for r in self.peer.models], ["planner", "writer"])

    def test_yielded_retry_keeps_feedback_without_a_current_error(self):
        from homebrew_harness.services.agent import JobYielded

        service, store, job, _ = self.setup_job()
        agent = service.runtime.maintenance.agent
        store.ms.finish(job, error=ValueError("First attempt failed"))
        service.control_job(job["id"], "resume")
        retry = store.ms.claim_job()
        service.converse("Unrelated question.")
        with self.assertRaises(JobYielded):
            agent.run(retry)
        store.ms.finish(retry, yielded_seconds=1)
        self.assertIn("First attempt failed", str(self.peer.models[0]["messages"]))
        parked = service.job(job["id"])
        self.assertEqual(parked["last_failure"]["error_detail"], "First attempt failed")
        for field in ("error", "error_detail", "error_code", "error_info", "error_stage"):
            self.assertIsNone(parked.get(field))
        health = service.health()["communication"]
        self.assertEqual(health["retrying"]["count"], 0)
        self.assertIsNone(health["queued"]["examples"][0]["message"])
        store.ms.finish(store.ms.claim_job(), {"text": "OK"})
        resumed = store.ms.claim_job()
        finished = store.ms.finish(resumed, agent.run(resumed))
        self.assertEqual(finished["state"], "completed")
        self.assertEqual(finished["last_failure"], parked["last_failure"])

    def test_retry_after_interrupted_draft_shows_changed_overview_to_planner(self):
        self.models()
        readme = self.project / 'README.md'
        readme.write_text('Prior README excerpt')
        service = self.start(model_profile='reply', maintenance={'job_attempts': 1})
        service.pause('all')
        store, job = self.active(service)
        agent = service.runtime.maintenance.agent
        execute = agent._execute

        def interrupt(*args, stage, **kwargs):
            if stage == 'reply':
                raise TimeoutError('draft interrupted')
            return execute(*args, stage=stage, **kwargs)

        self.peer.proposals = [self.plan()]
        with patch.object(agent, '_execute', interrupt), self.assertRaises(TimeoutError) as error:
            agent.run(job)
        store.ms.finish(job, error=error.exception)
        self.assertIn('Prior README excerpt', str(self.peer.models[0]['messages']))
        readme.write_text('Changed README excerpt')
        self.peer.proposals = [self.plan(reply=False)]
        service.retry_job(job['id'], request_id='retry-after-readme-change')
        retry = store.ms.claim_job()
        self.assertEqual(retry['id'], job['id'])
        result = agent.run(retry)
        self.assertEqual(agent.run(retry), result)
        self.assertEqual([req['model'] for req in self.peer.models], ['planner', 'planner'])
        messages = self.peer.models[-1]['messages']
        updates = [json.loads(m['content'])['project_evidence_update'] for m in messages
                   if m['role'] == 'user' and '"project_evidence_update"' in m['content']]
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0]['documents'][0]['excerpt'], 'Changed README excerpt')
        self.assertTrue(any(m.get('name') == 'retry_attempt' for m in messages))
        self.assertEqual(store.ms.finish(retry, result)['state'], 'completed')

    def test_writer_sees_overview_change_during_drafting_without_code_read_instructions(self):
        service, store, job, _ = self.setup_job()
        readme = self.project / 'README.md'
        readme.write_text('Old project description')
        draft = {'communication': None}

        def change_overview(request):
            readme.write_text('New project description')
            return draft

        self.peer.proposals = [self.plan(), change_overview, draft, self.plan()]
        service.runtime.maintenance.agent.run(job)
        writers = [req for req in self.peer.models if req['model'] == 'writer']
        update = self.writer_update(writers[1])
        self.assertEqual(update['changed_files'], [])

    def test_resumed_writer_gets_updated_evidence_without_code_read_instructions(self):
        service, store, job, _ = self.setup_job()
        agent = service.runtime.maintenance.agent
        readme = self.project / 'README.md'
        readme.write_text('Old project description')
        draft = {'communication': None, 'evidence_paths': ['README.md']}
        self.peer.proposals = [self.plan(), draft, self.plan(), draft]
        agent.run(job)
        readme.write_text('New project description')
        agent.run(job)
        self.assertEqual([req['model'] for req in self.peer.models],
                         ['planner', 'writer', 'planner', 'writer'])
        update = self.writer_update(self.peer.models[-1])
        self.assertEqual([f['path'] for f in update['changed_files']], ['README.md'])

    def writer_update(self, writer):
        self.assertNotIn('service_read_code', [t['function']['name'] for t in writer['tools']])
        update = next(json.loads(m['content']) for m in writer['messages']
                      if m['role'] == 'user' and '"project_evidence_update"' in m['content'])
        self.assertEqual(update['project_evidence_update']['documents'][0]['excerpt'],
                         'New project description')
        self.assertNotIn('Re-read', update['instruction'])
        self.assertNotIn('evidence_paths', update['instruction'])
        self.assertIn('Lead assessment', update['instruction'])
        return update

    def test_legacy_checkpoint_without_evidence_restarts_with_current_input_and_call_count(self):
        service, store, job, _ = self.setup_job()
        agent = service.runtime.maintenance.agent
        readme = self.project / 'README.md'
        readme.write_text('Obsolete overview')
        self.peer.proposals = [self.plan(reply=False), self.plan(reply=False)]
        agent.run(job)
        checkpoints = store.ms.job_get(job['id'])['phase_checkpoints']
        checkpoint = checkpoints['assessment']
        checkpoint.pop('overview')
        checkpoint.pop('evidence')
        store.ms.prepare_job(job, phase_checkpoints=checkpoints)
        readme.write_text('Current overview')
        agent.run(job)
        messages = str(self.peer.models[-1]['messages'])
        self.assertNotIn('Obsolete overview', messages)
        self.assertIn('Current overview', messages)
        saved = store.ms.job_get(job['id'])['phase_outputs']['assessment']
        self.assertEqual(saved['calls'], checkpoint['calls'] + 1)

    def test_assessment_and_reply_ledger_records_keep_service_role(self):
        service, store, job, _ = self.setup_job()
        agent = service.runtime.maintenance.agent
        agent.run(job)
        calls = []
        for _, gateway in agent.model_control.contexts.values():
            ledger = gateway._state.ledger
            ledger.flush(2)
            calls.extend((row["role"], row["phase"], row["job_id"])
                         for row in ledger.records if row["event"] == "request_finished"
                         and row.get("job_id") == job["id"] and row["purpose"] == "worker")
        self.assertCountEqual(calls, [("service", phase, job["id"]) for phase in ("assessment", "reply")])

    def test_a_new_agent_can_reuse_prepared_stages(self):
        import threading
        from homebrew_harness.services.agent import ServiceAgent
        service,store,job,path=self.setup_job()
        first=service.runtime.maintenance.agent.run(job)
        before=len(self.peer.models)
        restored=ServiceAgent(service.runtime,store.ms,threading.Event())
        self.addCleanup(restored.close)
        self.assertEqual(restored.run(job),first)
        self.assertEqual(len(self.peer.models),before)

    def test_single_model_combined_phase_reuses_its_complete_candidate(self):
        self.peer.proposals=[{'next_step':'wait','reason':'Scope understood.',
            'alignment':'Fits project goals.','questions':[],
            'communication':{'kind':'post_comment','intent':'followup',
                'body':'Scope understood.','question_ids':[]}}]
        service=self.start()
        service.pause('all')
        store,job=self.active(service)
        agent=service.runtime.maintenance.agent
        result=agent.run(job)
        self.assertEqual(agent.run(job),result)
        self.assertEqual(len(self.peer.models),1)
        self.assertEqual(set(store.ms.job_get(job['id'])['phase_outputs']),{'combined'})

    def test_mixed_batch_cannot_finish_a_phase_before_model_sees_results(self):
        from types import SimpleNamespace
        service,store,job,path=self.setup_job()
        agent=service.runtime.maintenance.agent
        agent.proposal=self.plan()
        messages=[]
        self.assertFalse(agent.complete_phase([SimpleNamespace(name='service_read'),
                                               SimpleNamespace(name='service_propose')],messages))
        self.assertIsNone(agent.proposal)
        self.assertTrue(messages)
        self.assertNotIn('phase_outputs',store.ms.job_get(job['id']))

    def test_read_code_change_is_model_feedback_not_whole_job_failure(self):
        service,store,job,path=self.setup_job()
        agent=service.runtime.maintenance.agent
        self.peer.proposals=[self.plan(),self.plan(),{'communication':{'kind':'post_comment','intent':'followup','body':'Current scope understood.','question_ids':[]}}]
        original=agent.propose
        changed=False
        def propose(*args,**kwargs):
            nonlocal changed
            if agent.stage=='assessment' and not changed:
                agent.read_code('src/logic.py')
                path.write_text('new implementation')
                changed=True
            return original(*args,**kwargs)
        with patch.object(agent,'propose',propose):
            agent.run(job)
        self.assertEqual([r['model'] for r in self.peer.models],['planner','planner','writer'])
        self.assertIn('changed_files',str(self.peer.models[1]['messages']))
        self.assertEqual(self.peer.writes,[])

    def test_model_can_exclude_irrelevant_read_file(self):
        service,store,job,path=self.setup_job()
        agent=service.runtime.maintenance.agent
        self.peer.proposals[0]={**self.plan(),'evidence_paths':[]}
        original=agent.propose
        def propose(*args,**kwargs):
            if agent.stage=='assessment':
                agent.read_code('src/logic.py')
                path.write_text('irrelevant new implementation')
            return original(*args,**kwargs)
        with patch.object(agent,'propose',propose):
            agent.run(job)
        self.assertEqual(len(self.peer.models),2)
        self.assertEqual(store.ms.job_get(job['id'])['phase_outputs']['assessment']['evidence'],{})

    def test_assessment_evidence_changed_during_drafting_is_reassessed(self):
        service,store,job,path=self.setup_job()
        agent=service.runtime.maintenance.agent
        revised={**self.plan(), 'reason':'Current implementation assessed'}
        draft={'communication':{'kind':'post_comment','intent':'followup',
            'body':'Scope understood.','question_ids':[]}}
        self.peer.proposals=[self.plan(),draft,revised,draft]
        original=agent.propose
        changed=False
        def propose(*args,**kwargs):
            nonlocal changed
            if agent.stage=='assessment':
                agent.read_code('src/logic.py')
            elif agent.stage=='reply' and not changed:
                path.write_text('changed while drafting')
                changed=True
            return original(*args,**kwargs)
        with patch.object(agent,'propose',propose):
            result=agent.run(job)
        self.assertEqual([r['model'] for r in self.peer.models],
                         ['planner','writer','planner','writer'])
        self.assertIn('changed_phases',str(self.peer.models[2]['messages']))
        updates = [json.loads(m['content']) for m in self.peer.models[2]['messages']
                   if m['role'] == 'user' and '"changed_files"' in m['content']]
        self.assertEqual([f['path'] for f in updates[-1]['changed_files']], ['src/logic.py'])
        self.assertIn('evidence_paths', updates[-1]['instruction'])
        self.assertEqual(result['reason'],'Current implementation assessed')
        self.assertEqual(self.peer.writes,[])
