"""Offline checks. No real user settings, model calls or live wake messages."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location('wake', Path(__file__).with_name('wake.py'))
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)
CID = '12345678-aaaa-bbbb-cccc-123456789012'
OTHER = '87654321-aaaa-bbbb-cccc-123456789012'
NOW = 1800000000
RESET = NOW+300
MODEL = 'gemini-model-medium'


def group(hour=0, week=.62):
    return {'5h': dict(left=hour, reset=RESET), 'weekly': dict(left=week, reset=RESET+86400)}


def snapshot(cid=CID, count=9, age=60):
    return dict(status=w.IDLE, latestExecutorTerminationReason=w.ERROR, stepCount=count,
                trajectoryType='CORTEX_TRAJECTORY_TYPE_CASCADE', lastModifiedTime=w.when(NOW-age),
                trajectoryMetadata=dict(rootConversationId=cid, interactionMode='INTERACTION_MODE_INTERACTIVE'))


def step(cid=CID, idx=8, age=60):
    return dict(type=w.TYPE+'ERROR_MESSAGE', status='CORTEX_STEP_STATUS_DONE',
                metadata=dict(createdAt=w.when(NOW-age), source='CORTEX_STEP_SOURCE_SYSTEM',
                              sourceTrajectoryStepInfo=dict(stepIndex=idx, cascadeId=cid)),
                errorMessage=dict(effect='ERROR_EFFECT_TERMINAL', error=dict(
                    errorId='example-verified-error', errorCode='429', modelErrorMessage='RESOURCE_EXHAUSTED',
                    rpcErrorDetails=[json.dumps({'@type':'type.googleapis.com/google.rpc.ErrorInfo',
                                                 'reason':'INSUFFICIENT_G1_CREDITS_BALANCE'})])))


def planner(cid=CID):
    return dict(type=w.TYPE+'PLANNER_RESPONSE', status='CORTEX_STEP_STATUS_DONE',
                metadata=dict(generatorModel='chosen', sourceTrajectoryStepInfo=dict(cascadeId=cid)))


def live(cid=CID):
    h = Mock(key='instance')
    h.summaries.return_value = {cid:snapshot(cid)}
    h.models.return_value = {'chosen':dict(modelId=MODEL, quotaInfo=dict(resetTime=w.when(RESET)))}
    h.steps.return_value = [planner(cid), step(cid)]
    h.confirm.return_value = True
    h.queue_clear.return_value = True
    h.send.return_value = 0
    return h


class Wake(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='wake case ')
        self.addCleanup(temp.cleanup)
        self.root = root = Path(temp.name).resolve()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.multiple(w, ROOT=root, APP=root/'app', HOOKS=root/'config/hooks.json',
                                                SCRIPT=root/'wake.py', GEMINI=root/'app-parent'))
        w.put(root/'options.json', dict(wake=True, pace=True))
        self.h = live()
        self.state = dict(pending={}, attempts=[])
        self.saved = self.stack.enter_context(patch.object(w, 'saved_stop', return_value=True))
        self.config = {'gemini': group(), 'third-party':group(1, 1)}
        self.allowed = {'gemini': group(1)}
        self.allowed['gemini']['5h']['reset'] = RESET+18000

    def arm(self):
        w.arm([self.h], self.config, self.state, NOW)
        return self.state['pending'][CID]

    def test_quota_windows_and_zero_turn_report(self):
        raw = dict(status='SUCCESS', num_turns=0, command={'data':{'groups':[
            dict(name='Gemini Models', buckets=[dict(window='5h', remaining_fraction=0, reset_time=w.when(RESET)),
                dict(window='weekly', remaining_fraction=.6, reset_time=w.when(RESET+300))]),
            dict(name='Claude and GPT models', buckets=[dict(window='weekly',remaining_fraction=1),
                                                        dict(window='5h',remaining_fraction=1)])]}})
        parsed = w.parse_usage(raw)
        self.assertEqual(w.exhausted(parsed['gemini'], NOW), RESET)
        self.assertEqual(w.exhausted(group(0,0), NOW), RESET+86400)
        self.assertEqual(w.exhausted(group(1,0), NOW), RESET+86400)
        self.assertFalse(w.returned(group(1,0)))
        self.assertTrue(w.returned(parsed['third-party']))
        raw['num_turns'] = 1
        with self.assertRaises(ValueError):
            w.parse_usage(raw)

    def test_small_refund_still_requires_terminal_quota_evidence_and_rollover(self):
        self.config['gemini'] = group(.0044)
        self.h.models.return_value['chosen']['quotaInfo']['remainingFraction'] = .0044
        self.h.steps.return_value[-1]['type'] = w.TYPE+'SYSTEM_MESSAGE'
        w.arm([self.h], self.config, self.state, NOW)
        self.assertFalse(self.state['pending'])
        self.h.steps.return_value[-1] = step()
        job = self.arm()
        self.assertEqual(job['reset'], RESET)
        copies = [(self.h,snapshot())]
        self.assertEqual(w.due_job(CID, job, copies, self.config, RESET+20)[0], 'wait')
        self.assertEqual(w.due_job(CID, job, copies, self.allowed, RESET+20)[0], 'ready')
        self.assertEqual(w.blocked_until(group(.0044), {'resetTime':w.when(RESET+1)}, NOW, NOW-10), 0)
        for fraction in (0, .0044, .01, .02, .03, .1):
            refund = {'resetTime':w.when(RESET), 'remainingFraction':fraction}
            self.assertEqual(w.blocked_until(group(fraction), refund, NOW, NOW-10), RESET)
            self.assertEqual(w.blocked_until(group(fraction), refund, NOW, NOW-18000), 0)
        self.assertEqual(w.blocked_until(group(0,0), refund, NOW, NOW-10), RESET+86400)

    def test_switched_opus_uses_exhausted_pool_despite_full_editor_badge(self):
        self.h.models.return_value['opus'] = dict(modelId='claude-opus-medium',
            quotaInfo=dict(remainingFraction=1,resetTime=w.when(RESET+16000)))
        self.h.steps.return_value = [planner(),dict(planner(),type=w.TYPE+'USER_INPUT',
            userInput=dict(userConfig=dict(plannerConfig=dict(planModel='opus')))),step()]
        self.config = {'gemini':group(.67), 'third-party':group(0, .5)}
        job = self.arm()
        self.assertEqual((job['model'],job['group'],job['reset']),('claude-opus-medium','third-party',RESET))
        w.dispatch([self.h], self.state, self.config, RESET+10)
        self.h.send.assert_not_called()
        w.dispatch([self.h], self.state, {'gemini':group(0),'third-party':self.allowed['gemini']}, RESET+30)
        self.h.send.assert_called_once_with(CID,job)

    def test_repeated_timer_errors_recover_model_without_crossing_input(self):
        self.h.summaries.return_value[CID].update(stepCount=33,lastUserInputStepIndex=10)
        user = dict(planner(),type=w.TYPE+'USER_INPUT',
                    userInput=dict(userConfig=dict(plannerConfig=dict(planModel='chosen'))))
        tail = [dict(type=w.TYPE+'SYSTEM_MESSAGE'),step(idx=32)]*8
        self.h.steps.side_effect = [tail,[user,*tail]]
        self.assertEqual(self.arm()['model'],MODEL)
        self.assertEqual(self.h.steps.call_args.args[1],10)

    def test_never_search_text_or_wake_transient_errors(self):
        row = snapshot()
        for name, change in [('system message', dict(type=w.TYPE+'SYSTEM_MESSAGE')),
                             ('human', dict(type=w.TYPE+'USER_INPUT')), ('tool result', dict(type=w.TYPE+'RUN_COMMAND'))]:
            with self.subTest(name=name):
                self.assertFalse(w.quota_error(CID,row,dict(step(), **change)))
        for reason in ('CAPACITY', 'RATE_LIMIT_EXCEEDED', 'SERVICE_UNAVAILABLE', ''):
            s = step()
            s['errorMessage']['error']['rpcErrorDetails'] = [dict(reason=reason)]
            self.assertFalse(w.quota_error(CID, row, s))
        self.assertFalse(w.quota_error(CID, row, step(OTHER)))
        self.assertFalse(w.quota_error(CID, row, step(idx=2)))
        self.assertFalse(w.quota_error(CID, row, step(age=359)))
        self.assertTrue(w.quota_error(CID, row, step()))

    def test_inspection_timeout_retries_before_next_idle_sample(self):
        self.h.confirm.side_effect = [TimeoutError(), True]
        with patch.object(w,'usage',return_value=self.config):
            w.cycle([self.h],self.state,dict(wake=True),NOW)
            self.assertFalse(self.state['pending'])
            w.cycle([self.h],self.state,dict(wake=True),NOW+60)
            self.assertEqual(self.state['pending'][CID]['reset'],RESET)
            self.assertNotIn('retryInspect',self.state)
            self.h.send.assert_not_called()

    def test_pool_deadline_ignores_stale_or_unrelated_windows(self):
        badge = dict(remainingFraction=1,resetTime=w.when(RESET+16000))
        self.assertEqual(w.blocked_until(group(0),badge,NOW,NOW-18000),0)
        self.assertEqual(w.blocked_until(group(.5),badge,NOW,NOW-60),0)
        self.assertEqual(w.blocked_until(group(0,0),badge,NOW,NOW-60),RESET+86400)
        self.assertEqual(w.blocked_until(group(.8,0),badge,NOW,NOW-60),RESET+86400)
        self.assertEqual(w.blocked_until(group(0),badge,RESET+1,NOW-60),0)

    def test_idle_gates(self):
        row = snapshot()
        for change in [dict(status='RUNNING'), dict(waitingSteps=[1]), dict(queuedMessages=[1]),
                       dict(latestExecutorTerminationReason='USER_CANCELED'), dict(killed=True),
                       dict(trajectoryMetadata=dict(row['trajectoryMetadata'], parentConversationId=OTHER)),
                       dict(trajectoryMetadata=dict(row['trajectoryMetadata'], rootConversationId=OTHER))]:
            self.assertFalse(w.stopped(CID, dict(row, **change)))
        self.assertTrue(w.stopped(CID, dict(row, notFullyIdle=True, backgroundTaskCount=2)))

    def test_two_windows_choose_saved_latest_only(self):
        old = live()
        old.key = 'stale'
        old.summaries.return_value[CID] = snapshot(count=15, age=100)
        w.arm([old, self.h], self.config, self.state, NOW)
        self.assertEqual(self.state['pending'][CID]['owner'], self.h.key)
        w.dispatch([old, self.h], self.state, self.allowed, RESET+30)
        self.h.send.assert_called_once()
        old.send.assert_not_called()
        self.assertIsNone(w.latest([(self.h, snapshot()), (old, snapshot())]))
        self.assertIsNone(w.latest([(self.h,snapshot()), (old,dict(snapshot(age=90),lastUserInputTime='different'))]))

    def test_real_sqlite_identity_checks(self):
        self.saved.return_value = False
        self.stack.close()
        with patch.object(w, 'APP', self.root):
            (self.root/'conversations').mkdir()
            with contextlib.closing(sqlite3.connect(self.root/'conversation_summaries.db')) as db:
                db.execute('create table conversation_summaries(conversation_id, step_count,last_modified_time,'
                           'status,killed,has_waiting_steps,parent_conversation_id,non_top_level)')
                db.execute('insert into conversation_summaries values(?,?,?,?,0,0,"",0)',
                           (CID,9,snapshot()['lastModifiedTime'],w.IDLE))
                db.commit()
            with contextlib.closing(sqlite3.connect(self.root/'conversations'/(CID+'.db'))) as db:
                db.execute('create table trajectory_meta(cascade_id)')
                db.execute('insert into trajectory_meta values(?)',(CID,))
                db.execute('create table steps(idx,step_type,step_payload)')
                db.execute('insert into steps values(8,17,?)',(b'example-verified-error',))
                db.execute('insert into steps values(14,17,?)',(b'stale',))
                db.commit()
            self.assertTrue(w.saved_stop(CID,snapshot(),step()))
            wrong = step()
            wrong['errorMessage']['error']['errorId']='different-error-id'
            self.assertFalse(w.saved_stop(CID,snapshot(),wrong))
            self.assertFalse(w.saved_stop(CID,snapshot(count=15),step()))
            # Keep both WAL writers open so the latest data is not checkpointed.
            with contextlib.ExitStack() as resources:
                index = resources.enter_context(contextlib.closing(sqlite3.connect(self.root/'conversation_summaries.db')))
                chat = resources.enter_context(contextlib.closing(sqlite3.connect(self.root/'conversations'/(CID+'.db'))))
                for db in (index, chat):
                    db.execute('PRAGMA journal_mode=WAL')
                    db.execute('PRAGMA wal_autocheckpoint=0')
                index.execute('UPDATE conversation_summaries SET step_count=10')
                index.commit()
                self.assertFalse(w.saved_stop(CID,snapshot(),step()))
                self.assertFalse(w.saved_stop(CID,snapshot(count=10),step(idx=9)))
                chat.execute('INSERT INTO steps VALUES (9,17,?)',(b'example-verified-error',))
                chat.commit()
                self.assertTrue(w.saved_stop(CID,snapshot(count=10),step(idx=9)))

    def test_require_both_owner_and_quota(self):
        for group_data in (dict(), {'5h':dict(left=0, reset=RESET-1)}, {'weekly':dict(left=.1, reset=0)}):
            w.arm([self.h], {'gemini':group_data}, self.state, NOW)
            self.assertFalse(self.state['pending'])
        self.h.confirm.return_value = False
        w.arm([self.h], self.config, self.state, NOW)
        self.assertFalse(self.state['pending'])
        self.h.confirm.return_value = True
        self.saved.return_value = False
        w.arm([self.h], self.config, self.state, NOW)
        self.assertFalse(self.state['pending'])

    def test_cancel_resume_and_expiry(self):
        job = self.arm()
        for changes in (dict(stepCount=10), dict(waitingSteps=[1])):
            self.assertEqual(w.due_job(CID,job,[(self.h,dict(snapshot(),**changes))],self.allowed,RESET+30)[0],'changed')
        self.assertEqual(w.due_job(CID,job,[(self.h,dict(snapshot(),status='RUNNING'))],
                                   self.allowed,RESET+30)[0],'unavailable')
        copies = [(self.h,snapshot())]
        self.assertEqual(w.due_job(CID,job,copies,self.allowed,RESET+1)[0],'wait')
        self.assertEqual(w.due_job(CID,job,copies,self.allowed,RESET+w.GRACE+1)[0],'expired')
        self.assertEqual(w.due_job(CID,job,[],self.allowed,RESET+10)[0],'unavailable')
        w.put(w.activity(CID), dict(canceled=NOW))
        w.dispatch([self.h], self.state, self.allowed, RESET+30)
        self.h.send.assert_not_called()

    def test_once_even_on_timeout(self):
        self.arm()
        self.h.send.side_effect = TimeoutError
        w.dispatch([self.h], self.state, self.allowed, RESET+60)
        saved = w.read(self.root/'state.json')
        self.assertEqual(len(saved['attempts']), 1)
        w.arm([self.h], self.config, saved, NOW)
        w.dispatch([self.h], saved, self.allowed, RESET+61)
        self.h.send.assert_called_once()
        self.assertEqual(self.h.send.call_args.args[0], CID)

    def test_two_independent_conversations_same_reset(self):
        second = live(OTHER)
        w.arm([self.h, second], self.config, self.state, NOW)
        for quota in ({},self.config,{'gemini':group(1,0)}):
            w.dispatch([self.h,second], self.state, quota, RESET+15)
        self.h.send.assert_not_called()
        w.dispatch([self.h,second], self.state, self.allowed, RESET+40)
        self.assertEqual(self.h.send.call_args.args[0],CID)
        self.assertEqual(second.send.call_args.args[0],OTHER)
        self.assertEqual(len(self.state['attempts']),2)

    def test_only_matching_response_proves_wake(self):
        job = self.arm()
        row = snapshot(count=11)
        user = dict(planner(), type=w.TYPE+'USER_INPUT', userInput=dict(items=[dict(text=w.message(job))]))
        self.h.steps.return_value = [user]
        self.assertEqual(w.verify(self.h,CID,job,row),'accepted')
        self.h.steps.return_value.append(planner(OTHER))
        self.assertEqual(w.verify(self.h,CID,job,row),'unconfirmed')
        self.h.steps.return_value = [user,planner()]
        self.assertEqual(w.verify(self.h,CID,job,row),'verified')
        self.h.steps.return_value = [dict(user,userInput={'items':[dict(text='other')]}),planner()]
        self.assertEqual(w.verify(self.h,CID,job,row),'other-input')

    def test_advisory_split_only_working_same_pool(self):
        w.put(self.root/'state.json', dict(sample=NOW,quota={'gemini':group(.4)}))
        w.put(self.root/'pulse.json',dict(at=NOW))
        def event(cid,kind='PreInvocation',model='Gemini Neon'):
            return dict(conversationId=cid,modelName=model,hookEventName=kind,
                        transcriptPath=str(w.APP/'brain'/cid/'.system_generated/logs/transcript.jsonl'))
        self.assertIn('40.00 percentage',str(w.hook(event(CID), NOW)))
        self.assertIn('20.00 percentage',str(w.hook(event(OTHER), NOW)))
        self.assertEqual(w.hook(event(CID), NOW+10),{})
        w.hook(event(OTHER,'Stop'),NOW+20)
        self.assertEqual(w.active_sessions(NOW+21),{CID:'gemini'})
        self.assertEqual(w.active_sessions(NOW+300),{})
        self.assertEqual(w.hook(dict(event(OTHER),rootConversationId=CID),NOW),{})
        self.assertEqual(w.hook(dict(event(OTHER),transcriptPath='other'),NOW),{})

    def test_install_disable_preserve_other_hooks(self):
        w.put(w.HOOKS, {'unrelated':{'enabled':False}})
        with patch.object(w, 'executable'),patch.object(w,'start'):
            w.install()
            w.install()
            data = w.read(w.HOOKS)
            self.assertEqual(len(data[w.NAME]['PreInvocation']),1)
            self.assertEqual(data[w.NAME]['SessionStart'],data[w.NAME]['PreInvocation'])
            self.assertEqual(data[w.NAME]['Stop'][0]['timeout'],8)
            w.install(remove=True)
            self.assertEqual(w.read(w.HOOKS), {'unrelated':{'enabled':False}})
            self.assertFalse((self.root/'options.json').exists())

    def test_session_start_repairs_stale_heartbeat_without_injecting_a_message(self):
        event = dict(conversationId=CID,rootConversationId='',hookEventName='SessionStart',
                     transcriptPath=str(w.APP/'brain'/CID/'.system_generated/logs/transcript.jsonl'))
        with patch.object(w,'start') as start:
            w.put(self.root/'pulse.json',dict(at=NOW-200))
            self.assertFalse(w.fresh_pulse(NOW))
            self.assertEqual(w.hook(event,NOW),{})
            w.put(self.root/'pulse.json',dict(at=NOW))
            self.assertTrue(w.fresh_pulse(NOW))
            self.assertEqual(w.hook(event,NOW),{})
            start.assert_called_once()
        self.assertFalse(w.activity(CID).exists())

    def test_chat_toggle_instructions_survive_disable_and_respect_edits(self):
        with patch.object(w,'executable'),patch.object(w,'start'):
            w.install()
            rule = w.HOOKS.parent/'rules'/'antigravity-wake.md'
            content = rule.read_text(encoding='utf-8')
            self.assertTrue(content.startswith('---\ntrigger: always_on\n'))
            for action in ('status','install','disable','install --no-wake','install --no-pacing'):
                self.assertIn(action,content)
            self.assertIn('python.exe' if w.WIN else 'python3',content)
            w.install(remove=True)
            self.assertEqual(rule.read_text(encoding='utf-8'),content)
            rule.write_text('my global rule',encoding='utf-8')
            w.install(allow_wake=False)
            self.assertEqual(rule.read_text(encoding='utf-8'),'my global rule')
            self.assertEqual(w.read(w.ROOT/'options.json'),dict(wake=False,pace=True))

    def test_direct_watch_and_no_restart_after_exit(self):
        with patch.object(w.sys,'argv',['wake.py','watch']),patch.object(w,'start') as launch, \
                patch.object(w,'watch') as watch:
            w.main()
            watch.assert_called_once()
            launch.assert_not_called()
        with w.exclusive() as own:
            self.assertTrue(own)
            with w.exclusive() as second:
                self.assertFalse(second)

    def test_platform_launch_uses_independent_parent_or_session(self):
        with patch.object(w.sp,'run') as cim,patch.object(w.sp,'Popen') as local:
            w.start()
            if w.WIN:
                env = cim.call_args.kwargs['env']
                self.assertIn('Win32_Process',cim.call_args.args[0][-1])
                self.assertEqual(env['WAKE_COMMAND'],w.sp.list2cmdline(w.watch_command()))
                self.assertTrue(env['WAKE_COMMAND'].endswith(' watch'))
                self.assertEqual(env['WAKE_ROOT'],str(self.root))
                local.assert_not_called()
            else:
                self.assertTrue(local.call_args.kwargs['start_new_session'])
                self.assertEqual(local.call_args.args[0][-1],'watch')
                cim.assert_not_called()

    def test_sender_pins_id_and_model(self):
        h = w.Hub(dict(pid=1,httpPort=1,csrfToken='placeholder'),10)
        job = self.arm()
        h.key = job['owner']
        with patch.object(h,'models',self.h.models), patch.object(h,'summaries',self.h.summaries), \
                patch.object(h,'_request') as request:
            self.assertEqual(h.send(CID,job),0)
            action, body = request.call_args.args
            self.assertEqual(action, 'SendUserCascadeMessage')
            self.assertEqual(body['cascadeId'], CID)
            self.assertEqual(body['items'], [dict(text=w.message(job))])
            self.assertEqual(body['deliveryStrategy'], 'MESSAGE_DELIVERY_STRATEGY_NEXT_INVOCATION')
            self.assertNotIn('continueAfterInjection', body)
            self.assertEqual(body['cascadeConfig']['plannerConfig']['requestedModel'], {'model':'chosen'})
            self.assertTrue(w.UUID.fullmatch(body['clientMessageId']))
            self.assertNotEqual(h.send(OTHER,job),0)
            self.h.summaries.return_value[CID]['stepCount'] += 1
            self.assertNotEqual(h.send(CID,job),0)
            request.assert_called_once()

    def test_first_state_frame_checks_pending_input_even_when_summary_omits_it(self):
        h = w.Hub(dict(pid=1,httpPort=1,csrfToken='placeholder'),10)
        def frame(update):
            raw = json.dumps(dict(update=update)).encode()
            stream = io.BytesIO(w.struct.pack('>BI',0,len(raw))+raw)
            stream.status = 200
            return stream
        update = dict(conversationId=CID,status=w.IDLE,mainTrajectoryUpdate={})
        with patch.object(w.http.client,'HTTPConnection') as connection:
            conn = connection.return_value
            conn.getresponse.side_effect = [frame(update),
                frame(dict(update,pendingAgentMessagesUpdate={'totalLength':1})),
                frame(dict(update,status='CASCADE_RUN_STATUS_RUNNING')),
                frame(dict(update,conversationId=OTHER))]
            self.assertTrue(h.queue_clear(CID))
            self.assertFalse(h.queue_clear(CID))
            self.assertFalse(h.queue_clear(CID))
            with self.assertRaises(ValueError):
                h.queue_clear(CID)
            self.assertEqual(conn.close.call_count,4)

    def test_background_tasks_do_not_block_wake_but_pending_user_input_does(self):
        self.h.summaries.return_value[CID].update(notFullyIdle=True,backgroundTaskCount=7,hasRunningSubagents=True)
        job = self.arm()
        self.h.queue_clear.return_value = False
        w.dispatch([self.h],self.state,self.allowed,RESET+16)
        self.h.send.assert_not_called()
        self.h.queue_clear.return_value = True
        w.dispatch([self.h],self.state,self.allowed,RESET+32)
        self.h.send.assert_called_once_with(CID,job)

    def test_first_request_quota_error_uses_new_turn_model_only(self):
        user = dict(planner(),type=w.TYPE+'USER_INPUT',userInput=dict(userConfig=dict(
            plannerConfig=dict(planModel='chosen'))))
        self.h.steps.return_value = [user,step()]
        self.assertEqual(self.arm()['model'], MODEL)
        user['userInput'] = {}
        self.assertIsNone(w.selection(CID,snapshot(),[planner(),user,step()],self.h.models()))

    def test_latest_input_and_latest_change_must_agree(self):
        old = dict(snapshot(age=300),lastUserInputTime=w.when(NOW-400))
        new = dict(snapshot(),lastUserInputTime=w.when(NOW-70))
        copies = [(live(),old),(self.h,new)]
        self.assertEqual(w.latest(copies),(self.h,new))
        old['lastUserInputTime'] = w.when(NOW-65)
        self.assertIsNone(w.latest(copies))

    def test_retry_just_before_reset_rechecks_new_error_after_rollover(self):
        prior = self.arm()
        self.h.summaries.return_value[CID] = dict(snapshot(count=10),status='RUNNING')
        with patch.object(w,'usage',return_value=self.allowed),patch.object(w,'discover',return_value=[self.h]):
            w.cycle([self.h],self.state,dict(wake=True),RESET-6)
            self.assertFalse(self.state['pending'])
            self.h.summaries.return_value[CID] = snapshot(count=11,age=NOW-RESET+2)
            self.h.steps.return_value[-1] = step(idx=10,age=NOW-RESET+2)
            self.h.models.return_value['chosen']['quotaInfo'] = dict(
                resetTime=w.when(RESET+18000),remainingFraction=1)
            w.cycle([self.h],self.state,dict(wake=True),RESET+10)
            job = self.state['pending'][CID]
            self.assertNotEqual(job['tag'],prior['tag'])
            self.assertEqual(job['reset'],RESET)
            w.cycle([self.h],self.state,dict(wake=True),RESET+20)
            self.h.send.assert_called_once_with(CID,job)

    def test_full_cycle_restart_pause_rollover_and_receipt(self):
        policy = {'pace':True, 'wake':True}
        with patch.object(w, 'discover', return_value=[self.h]), patch.object(w, 'usage') as usage:
            usage.return_value = self.config
            w.cycle([self.h], self.state, policy, NOW)
            from_disk = w.read(self.root/'state.json')
            job = from_disk['pending'][CID]
            w.cycle([self.h], from_disk, policy, RESET+10)
            self.h.send.assert_not_called()
            usage.return_value = self.allowed
            w.cycle([self.h], from_disk, policy, RESET+25)
            self.h.send.assert_called_once()
            state = w.read(self.root/'state.json')
            self.assertFalse(state['pending'])
            self.assertEqual(state['attempts'][0]['result'], 'submitted')
            row = snapshot(count=11)
            row['latestExecutorTerminationReason'] = 'NO_TOOL_CALL'
            self.h.summaries.return_value[CID] = row
            marker = dict(planner(), type=w.TYPE+'USER_INPUT', userInput=dict(items=[dict(text=w.message(job))]))
            self.h.steps.return_value = [marker, planner()]
            with patch.object(w.time, 'time', return_value=RESET+40):
                state['attempts'][0]['at'] = RESET+26
                w.cycle([self.h], state, policy, RESET+40)
            self.assertEqual(w.read(self.root/'state.json')['attempts'][0]['result'], 'verified')
            self.h.send.assert_called_once()

    def test_disabling_before_dispatch_and_manual_progress_withdraw_tickets(self):
        job = self.arm()
        (self.root/'options.json').unlink()
        w.dispatch([self.h], self.state, self.allowed, RESET+20)
        self.h.send.assert_not_called()
        self.state['pending'][CID] = job
        self.h.summaries.return_value[CID]['stepCount'] += 1
        with patch.object(w,'usage', return_value=self.allowed):
            w.cycle([self.h], self.state, dict(wake=True), RESET+20)
        self.assertEqual(self.state['pending'], {})
        self.h.send.assert_not_called()

    @unittest.skipIf(w.WIN, 'Linux /proc layout')
    def test_linux_process_and_socket_owner(self):
        proc = self.root/'proc'
        (proc/'net').mkdir(parents=True)
        (proc/'net/tcp').write_text('header\n0: 0100007F:1234 0 0A 0 0 0 0 0 77\n')
        (proc/'11/fd').mkdir(parents=True)
        (proc/'11/fd/2').symlink_to('socket:[77]')
        (proc/'11/exe').symlink_to(self.root/'agy')
        (proc/'11/cmdline').write_bytes(b'agy\0--hub-port=89\0--app_data_dir=antigravity\0')
        (proc/'11/status').write_text('PPid: 12')
        (proc/'11/stat').write_text('11 (agy) ' + '1 '*25)
        (proc/'12').mkdir()
        (proc/'12/exe').symlink_to(self.root/'code')
        record = {89:dict(pid=11,httpPort=0x1234)}
        with patch.object(w,'executable',return_value=self.root/'agy'):
            self.assertEqual(len(list(w.linux_owners(record,proc))),1)
            record[89]['httpPort'] += 1
            self.assertEqual(list(w.linux_owners(record,proc)),[])


if __name__ == '__main__':
    unittest.main()
