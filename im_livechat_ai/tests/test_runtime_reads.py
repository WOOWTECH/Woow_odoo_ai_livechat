# -*- coding: utf-8 -*-
"""What the runtime reads in 18.0.2.0.0: the channel's AI assistant and its AI
connection; the n8n body; the bot set; the blocked gate; the concurrency
re-raise; call logs and monthly usage. All HTTP is mocked; no real key."""

import json
import logging
import threading
import time
from datetime import timedelta
from unittest.mock import MagicMock, patch

import psycopg2.errors
import requests

from odoo import fields
from odoo.tests.common import TransactionCase, new_test_user
from odoo.tools import config, mute_logger

from odoo.addons.im_livechat_ai.models import im_livechat_channel as ch
from odoo.addons.im_livechat_ai.models import livechat_ai_job as jobs

from .common import (TEST_BACKEND, TEST_N8N_BACKEND, make_ai_channel, make_assistant, make_connection, run_ai_job,
                     set_ai, split_time_line)

POST = 'odoo.addons.im_livechat_ai.models.im_livechat_channel.requests.post'
SLEEP = 'odoo.addons.im_livechat_ai.models.im_livechat_channel.time.sleep'
CHANNEL_LOGGER = 'odoo.addons.im_livechat_ai.models.im_livechat_channel'
JOB_LOGGER = 'odoo.addons.im_livechat_ai.models.livechat_ai_job'


def _json(data, status=200):
    response = MagicMock()
    response.status_code = status
    response.json.return_value = data
    return response


def _ok(text='好的', usage=None):
    return _json({'choices': [{'message': {'content': text}}],
                  'usage': usage or {'prompt_tokens': 7, 'completion_tokens': 3, 'total_tokens': 10}})


class RuntimeCase(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env['ir.config_parameter'].sudo().set_param('database.uuid', '0edfec80-1111-2222-3333-444455556666')
        cls.operator = new_test_user(cls.env, login='rt_operator', name='客服',
                                     groups='base.group_user,im_livechat.im_livechat_group_user')
        cls.channel = make_ai_channel(cls.env, {**TEST_BACKEND, 'name': '官網客服', 'ai_enabled': True,
                                                'ai_system_prompt': '助理提示', 'ai_max_retries': 0,
                                                'ai_bot_name': '官網助理'})
        cls.n8n = make_ai_channel(cls.env, {**TEST_N8N_BACKEND, 'name': 'n8n 客服', 'ai_enabled': True,
                                            'ai_max_retries': 0, 'ai_bot_name': 'n8n 助理'})

    def session(self, channel=None, text='請問營業時間？'):
        channel = channel or self.channel
        guest = self.env['mail.guest'].create({'name': '訪客'})
        session = self.env['discuss.channel'].create({
            'name': 'Runtime Session', 'channel_type': 'livechat',
            'livechat_operator_id': self.operator.partner_id.id,
            'livechat_channel_id': channel.id,
            'channel_member_ids': [(0, 0, {'partner_id': self.operator.partner_id.id})],
        })
        self.env['discuss.channel.member'].create({'channel_id': session.id, 'guest_id': guest.id})
        message = self.env['mail.message'].create({
            'body': text, 'model': 'discuss.channel', 'res_id': session.id, 'message_type': 'comment',
            'author_id': False, 'author_guest_id': guest.id}) if text else None
        return session, guest, message

    def guest_post(self, session, guest, text):
        """A message posted by the guest visitor, as the live chat route does."""
        public = self.env.ref('base.public_user')
        return session.with_user(public).with_context(guest=guest).sudo().message_post(
            body=text, message_type='comment', subtype_xmlid='mail.mt_comment')


class TestRuntimeReads(RuntimeCase):

    @patch(POST)
    def test_request_comes_from_the_connection_and_the_assistant(self, mock_post):
        mock_post.return_value = _ok()
        set_ai(self.channel, {'ai_endpoint_url': 'https://gateway.example/v1/', 'ai_api_token': 'dummy-gw',
                              'ai_model': 'pool/model-x', 'ai_system_prompt': '新的提示', 'ai_max_history': 1})
        session, guest, _m = self.session()
        self.env['mail.message'].create({'body': '第二句', 'model': 'discuss.channel', 'res_id': session.id,
                                         'message_type': 'comment', 'author_id': False,
                                         'author_guest_id': guest.id})
        run_ai_job(self.env, session)
        args, kwargs = mock_post.call_args
        self.assertEqual(args[0], 'https://gateway.example/v1/chat/completions')
        self.assertEqual(kwargs['headers']['Authorization'], 'Bearer dummy-gw')
        payload = json.loads(kwargs['data'])
        self.assertEqual(payload['model'], 'pool/model-x')
        self.assertEqual(split_time_line(payload['messages'][0]['content'])[0], '新的提示')
        self.assertEqual(payload['messages'][1:], [{'role': 'user', 'content': '第二句'}])

    @patch(POST)
    def test_n8n_body_contract_keys(self, mock_post):
        mock_post.return_value = _json({'reply': '好'})
        session, _guest, message = self.session(self.n8n)
        run_ai_job(self.env, session)
        body = json.loads(mock_post.call_args.kwargs['data'])
        assistant = self.n8n.sudo().ai_assistant_id
        self.assertEqual(body['assistant'], {'id': assistant.id, 'name': 'n8n 助理'})
        self.assertEqual(body['contact'], {'id': self.n8n.id, 'name': 'n8n 客服'})
        self.assertEqual(body['surface'], {'type': 'livechat', 'livechat_channel_id': self.n8n.id})
        self.assertNotIn('connection', body)
        for key in ('event', 'session_id', 'sessionId', 'action', 'chatInput', 'user', 'channel', 'system_prompt',
                    'message', 'history', 'events'):
            self.assertIn(key, body)
        self.assertEqual(body['events'], [])
        self.assertEqual(body['chatInput'], body['message']['text'])
        self.assertEqual(body['session_id'], 'woow-ai-0edfec80-%s' % session.id)

    @patch(POST)
    def test_logs_carry_the_connection_and_the_assistant(self, mock_post):
        mock_post.return_value = _ok()
        session, _guest, _message = self.session()
        job = run_ai_job(self.env, session)
        log = self.env['llm.api.log'].search([('discuss_channel_id', '=', session.id)])
        self.assertEqual(len(log), 1)
        self.assertEqual(log.assistant_id, self.channel.sudo().ai_assistant_id)
        self.assertEqual(log.connection_id, self.channel.sudo().ai_assistant_id.connection_id)
        self.assertEqual(log.job_id, job)
        self.assertEqual((log.status, log.prompt_tokens, log.total_tokens), ('ok', 7, 10))
        self.assertFalse(log.request_payload, 'content only while the connection logs it')

    @patch(POST)
    def test_former_bot_partner_is_a_bot_turn(self, mock_post):
        """A message of a former 18.0.1.x channel bot (tagged, no user) is never a visitor."""
        mock_post.return_value = _ok()
        category = self.env.ref('im_livechat_ai.partner_category_ai_bot')
        former = self.env['res.partner'].create({'name': '舊機器人', 'active': False,
                                                 'category_id': [(4, category.id)]})
        session, guest, _m = self.session()
        message = self.env['mail.message'].create({'body': '我是舊機器人', 'model': 'discuss.channel',
                                                   'res_id': session.id, 'message_type': 'comment',
                                                   'author_id': former.id})
        self.assertFalse(session._is_visitor_message(message))
        conversation = session._ai_conversation(self.channel)
        self.assertEqual([e['kind'] for e in conversation['history']], ['visitor', 'bot'])
        # every assistant's partner is a bot too, also an archived assistant's
        other = make_assistant(self.env, make_connection(self.env, name='other'), name='別的')
        other.active = False
        self.assertIn(other.partner_id.id, session._ai_bot_ids())

    def test_bot_set_is_computed_once_per_conversation(self):
        session, guest, _m = self.session()
        for i in range(5):
            self.env['mail.message'].create({'body': 'm%s' % i, 'model': 'discuss.channel', 'res_id': session.id,
                                             'message_type': 'comment', 'author_id': False,
                                             'author_guest_id': guest.id})
        with patch.object(type(self.env['im_livechat.channel']), '_ai_bot_partner_ids',
                          autospec=True, side_effect=lambda *a, **k: set()) as bot_ids:
            session._ai_conversation(self.channel)
        self.assertEqual(bot_ids.call_count, 1)

    @patch(POST)
    def test_usage_month(self, mock_post):
        mock_post.return_value = _ok(usage={'prompt_tokens': 11, 'completion_tokens': 4})
        session, _g, _m = self.session()
        run_ai_job(self.env, session)
        session2, _g, _m = self.session()
        run_ai_job(self.env, session2)
        mock_post.return_value = _json({}, status=500)
        session3, _g, _m = self.session()
        with mute_logger(CHANNEL_LOGGER, JOB_LOGGER):
            run_ai_job(self.env, session3)
        usage = self.env['im_livechat.ai.usage.month'].search(
            [('assistant_id', '=', self.channel.sudo().ai_assistant_id.id)])
        self.assertEqual(len(usage), 1, 'one row per assistant, connection, surface, channel and month')
        self.assertEqual((usage.replies_ok, usage.replies_failed), (2, 1))
        self.assertEqual((usage.prompt_tokens, usage.completion_tokens, usage.total_tokens), (22, 8, 30))
        self.assertEqual(usage.surface_type, 'livechat')
        self.assertEqual(usage.livechat_channel_id, self.channel)
        self.assertEqual(usage.scope_res_id, self.channel.id)
        self.assertEqual(usage.month.day, 1)


class TestInternalNotes(RuntimeCase):
    """Internal notes of colleagues never reach the backend; they still pause the AI."""

    def test_internal_note_not_in_history_and_pauses(self):
        session, guest, _m = self.session(text=None)
        self.guest_post(session, guest, '請問營業時間？')
        session.with_user(self.operator).message_post(body='內部：這位是 VIP', message_type='comment',
                                                      subtype_xmlid='mail.mt_note')
        self.assertTrue(session._ai_is_paused(), 'an operator note pauses the AI like a comment')
        self.env['mail.message'].create({'body': '標記為內部', 'model': 'discuss.channel', 'res_id': session.id,
                                         'message_type': 'comment', 'is_internal': True,
                                         'author_id': self.operator.partner_id.id})
        texts = ' '.join(entry['text'] for entry in session._ai_conversation(self.channel)['history'])
        self.assertIn('請問營業時間', texts)
        self.assertNotIn('VIP', texts)
        self.assertNotIn('標記為內部', texts)


class TestRateLimitAlerts(RuntimeCase):
    """After an HTTP 429 failure the operators are alerted at most once per channel
    per 10 minutes; the visitor gets the error message every time."""

    @patch(POST)
    def test_one_alert_per_flood(self, mock_post):
        mock_post.return_value = _json({}, status=429)
        set_ai(self.channel, {'ai_error_message': '忙線中，請稍後再試'})
        ResPartner = type(self.env['res.partner'])
        bot = self.channel._get_bot_partner()
        with patch.object(ResPartner, '_bus_send', autospec=True) as bus_send, \
                mute_logger(CHANNEL_LOGGER, JOB_LOGGER):
            sessions = []
            for i in range(10):
                session, _g, _m = self.session(text='第 %s 位訪客' % i)
                sessions.append(session)
                job = run_ai_job(self.env, session)
                self.assertEqual(job.state, 'failed')
                self.assertTrue(job.error.startswith('HTTP 429'))
        alerts = [c for c in bus_send.call_args_list if c.args[1] == 'simple_notification']
        self.assertEqual(len(alerts), 1)
        for session in sessions:
            replies = session.message_ids.filtered(lambda m: m.author_id == bot)
            self.assertIn('忙線中', replies.body)
        # another kind of failure still alerts
        mock_post.return_value = _json({}, status=500)
        with patch.object(ResPartner, '_bus_send', autospec=True) as bus_send, \
                mute_logger(CHANNEL_LOGGER, JOB_LOGGER):
            session, _g, _m = self.session(text='500')
            run_ai_job(self.env, session)
        self.assertEqual(len([c for c in bus_send.call_args_list if c.args[1] == 'simple_notification']), 1)


class TestBlockedGate(RuntimeCase):
    """Contract §3.5 step 2: an AI-enabled channel that cannot answer queues no
    job; the conversation gets one notice per blocked period (a notification,
    never read as history) and the operators one alert per blocked period."""

    def _block(self):
        self.env.flush_all()
        self.env.cr.execute("UPDATE im_livechat_ai_connection SET api_key_secret = NULL WHERE id = %s",
                            (self.channel.sudo().ai_assistant_id.connection_id.id,))
        self.env.invalidate_all()

    @patch(POST)
    def test_blocked_channel(self, mock_post):
        self._block()
        session, guest, _m = self.session(text=None)
        ch._BLOCKED_WARNED.pop(self.channel.id, None)
        ResPartner = type(self.env['res.partner'])
        with patch.object(ResPartner, '_bus_send', autospec=True) as bus_send, \
                self.assertLogs(CHANNEL_LOGGER, level='WARNING') as logs:
            for text in ('第一句', '第二句'):
                self.guest_post(session, guest, text)
        mock_post.assert_not_called()
        self.assertFalse(self.env['im_livechat.ai.job'].search([('discuss_channel_id', '=', session.id)]))
        notices = session.message_ids.filtered(lambda m: m.message_type == 'notification'
                                               and 'cannot answer right now' in (m.body or ''))
        self.assertEqual(len(notices), 1, 'one notice per blocked period')
        self.assertTrue(session.ai_blocked_notice_sent)
        self.assertEqual(len([line for line in logs.output if 'cannot answer' in line]), 1)
        alerts = [c for c in bus_send.call_args_list if c.args[1] == 'simple_notification']
        self.assertEqual(len(alerts), 1, 'one operator alert per blocked period')
        self.assertIn('官網客服', alerts[0].args[2]['message'])
        # the notice is never part of what the backend gets
        texts = [entry['text'] for entry in session._ai_conversation(self.channel)['history']]
        self.assertNotIn('cannot answer right now', ' '.join(texts))
        # answering again ends the period: the next blocked period gets its notice and alert
        set_ai(self.channel, {'ai_api_token': 'dummy-again'})
        self.guest_post(session, guest, '第三句')
        self.assertFalse(session.ai_blocked_notice_sent)
        self.assertFalse(self.channel.sudo().ai_blocked_alert_sent)

    def test_server_warning_is_rate_limited(self):
        self._block()
        session, _g, message = self.session()
        ch._BLOCKED_WARNED.pop(self.channel.id, None)
        with self.assertLogs(CHANNEL_LOGGER, level='WARNING') as logs:
            for _i in range(3):
                self.channel._trigger_ai_response(session, message)
        self.assertEqual(len([line for line in logs.output if 'cannot answer' in line]), 1)

    def test_handoff_keyword_still_works_while_blocked(self):
        self._block()
        session, guest, _m = self.session(text=None)
        self.guest_post(session, guest, '我要找真人客服')
        job = self.env['im_livechat.ai.job'].search([('discuss_channel_id', '=', session.id)])
        self.assertEqual(job.kind, 'handoff')


class TestConcurrencyReRaise(RuntimeCase):
    """Contract §3.5 step 1 (L-12): a PostgreSQL concurrency error in the trigger
    is re-raised so Odoo retries the whole request; any other error is logged
    and never undoes the visitor's message."""

    def test_concurrency_errors_are_re_raised(self):
        session, guest, _m = self.session(text=None)
        Session = type(self.env['discuss.channel'])
        for error in (psycopg2.errors.SerializationFailure, psycopg2.errors.LockNotAvailable,
                      psycopg2.errors.DeadlockDetected):
            with self.subTest(error=error.__name__), \
                    patch.object(Session, '_ai_handle_new_message', side_effect=error('test')), \
                    self.assertRaises(error):
                self.guest_post(session, guest, 'hi')

    def test_other_errors_are_swallowed(self):
        session, guest, _m = self.session(text=None)
        Session = type(self.env['discuss.channel'])
        with patch.object(Session, '_ai_handle_new_message', side_effect=RuntimeError('boom')), \
                mute_logger('odoo.addons.im_livechat_ai.models.discuss_channel'):
            message = self.guest_post(session, guest, 'hi')
        self.assertTrue(message.exists())


class TestRetryAndDeadline(RuntimeCase):

    @patch(SLEEP)
    @patch(POST)
    def test_litellm_retries_only_not_sent_429_503(self, mock_post, mock_sleep):
        set_ai(self.channel, {'ai_max_retries': 2})
        status_503 = _json({}, status=503)
        mock_post.side_effect = [requests.ConnectTimeout('x'), status_503, _ok('第三次')]
        session, _g, _m = self.session()
        job = run_ai_job(self.env, session)
        self.assertEqual(job.state, 'done')
        self.assertEqual(mock_post.call_count, 3)
        for outcome in (requests.ReadTimeout('x'), _json({}, status=401)):
            with self.subTest(outcome=outcome):
                mock_post.reset_mock(side_effect=True, return_value=True)
                mock_post.side_effect = [outcome, _ok('不會')]
                session, _g, _m = self.session()
                with mute_logger(CHANNEL_LOGGER, JOB_LOGGER):
                    job = run_ai_job(self.env, session)
                self.assertEqual(job.state, 'failed')
                self.assertEqual(mock_post.call_count, 1)


class TestFailureAlertKinds(RuntimeCase):
    """One operator alert per kind of failure and channel in 10 minutes (review #7): a LiteLLM outage
    or an exhausted budget no longer sends one alert per visitor message."""

    def alerts(self, bus_send):
        return [c for c in bus_send.call_args_list if c.args[1] == 'simple_notification']

    @patch(POST)
    def test_one_alert_per_kind_of_failure(self, mock_post):
        ResPartner = type(self.env['res.partner'])
        mock_post.return_value = _json({}, status=500)
        with patch.object(ResPartner, '_bus_send', autospec=True) as bus_send, \
                mute_logger(CHANNEL_LOGGER, JOB_LOGGER):
            for i in range(3):
                session, _g, _m = self.session(text='第 %s 位' % i)
                self.assertEqual(run_ai_job(self.env, session).state, 'failed')
        self.assertEqual(len(self.alerts(bus_send)), 1, 'one alert for three HTTP 500 failures')
        self.assertIn('not announced again', self.alerts(bus_send)[0].args[2]['message'])
        mock_post.side_effect = requests.ReadTimeout('read timeout')
        with patch.object(ResPartner, '_bus_send', autospec=True) as bus_send, \
                mute_logger(CHANNEL_LOGGER, JOB_LOGGER):
            for _i in range(2):
                session, _g, _m = self.session(text='逾時')
                run_ai_job(self.env, session)
        self.assertEqual(len(self.alerts(bus_send)), 1, 'another kind of failure alerts once')

    def test_failure_kinds(self):
        Job = self.env['im_livechat.ai.job']
        self.assertEqual(Job._failure_kind('HTTP 500: the AI backend is failing (HTTPError)'), 'HTTP 500')
        self.assertEqual(Job._failure_kind('the backend did not answer in time (ReadTimeout)'),
                         'the backend did not answer in time (ReadTimeout)')
        self.assertEqual(Job._failure_kind('not processed within 30 minutes: given up'),
                         'not processed within 30 minutes')

    def test_aged_out_jobs_alert_once(self):
        ResPartner = type(self.env['res.partner'])
        jobs = self.env['im_livechat.ai.job']
        for i in range(3):
            session, _g, message = self.session(text='舊訊息 %s' % i)
            jobs |= self.env['im_livechat.ai.job']._create_for_message(session, message)
        self.env.flush_all()
        self.env.cr.execute("UPDATE im_livechat_ai_job SET create_date = now() at time zone 'UTC' - interval '2 hours' "
                            "WHERE id IN %s", (tuple(jobs.ids),))
        self.env.invalidate_all()
        with patch.object(ResPartner, '_bus_send', autospec=True) as bus_send, mute_logger(JOB_LOGGER):
            for job in jobs.sorted('id'):
                job._run_job(commit=False)
        self.assertEqual(set(jobs.mapped('state')), {'failed'})
        self.assertEqual(len(self.alerts(bus_send)), 1, 'one alert for the backlog the cron gives up')


class TestReplyCaps(RuntimeCase):
    """A message the cap of unfinished replies refuses gets the notice and one operator alert per period
    (review #8); the cap also holds for the whole database (review #15)."""

    def test_channel_cap_tells_the_visitor_and_the_operators(self):
        self.env['ir.config_parameter'].sudo().set_param('im_livechat_ai.max_active_jobs', '1')
        ResPartner = type(self.env['res.partner'])
        ch._FULL_WARNED.pop(self.channel.id, None)
        first, guest1, _m = self.session(text=None)
        second, guest2, _m = self.session(text=None)
        third, guest3, _m = self.session(text=None)
        with patch.object(ResPartner, '_bus_send', autospec=True) as bus_send, \
                self.assertLogs(CHANNEL_LOGGER, level='WARNING') as logs:
            self.guest_post(first, guest1, '第一位')
            self.guest_post(second, guest2, '第二位')
            self.guest_post(second, guest2, '第二位再問')
            self.guest_post(third, guest3, '第三位')
        Job = self.env['im_livechat.ai.job']
        self.assertEqual(Job.search_count([('discuss_channel_id', '=', first.id)]), 1)
        self.assertFalse(Job.search_count([('discuss_channel_id', 'in', (second | third).ids)]))
        for session in (second, third):
            notices = session.message_ids.filtered(lambda m: m.message_type == 'notification'
                                                   and 'cannot answer right now' in (m.body or ''))
            self.assertEqual(len(notices), 1, 'one notice per session and period')
        alerts = [c for c in bus_send.call_args_list if c.args[1] == 'simple_notification']
        self.assertEqual(len(alerts), 1, 'one operator alert per period of the channel')
        self.assertIn('too many unfinished replies', alerts[0].args[2]['message'])
        self.assertEqual(len([line for line in logs.output if 'too many unfinished' in line]), 1,
                         'the warning is rate-limited')

    @patch(POST)
    def test_full_alert_holds_when_slots_free(self, mock_post):
        """Review r2 #1: a cap that refills at every freed slot ends a period with each queued reply; the
        10-minute window still holds the operators to one alert."""
        mock_post.return_value = _ok('好的')
        self.env['ir.config_parameter'].sudo().set_param('im_livechat_ai.max_active_jobs', '1')
        ResPartner = type(self.env['res.partner'])
        ch._FULL_WARNED.pop(self.channel.id, None)
        first, guest1, _m = self.session(text=None)
        second, guest2, _m = self.session(text=None)
        Job = self.env['im_livechat.ai.job']

        def alerts(bus_send):
            return [c for c in bus_send.call_args_list if c.args[1] == 'simple_notification']

        with patch.object(ResPartner, '_bus_send', autospec=True) as bus_send, mute_logger(CHANNEL_LOGGER):
            self.guest_post(first, guest1, '第一位')  # queued
            self.guest_post(second, guest2, '第二位')  # refused: the alert
            Job.search([('discuss_channel_id', '=', first.id)])._run_job(commit=False)  # the slot frees
            self.guest_post(first, guest1, '第一位再問')  # queued: the period ends
            self.assertFalse(self.channel.sudo().ai_full_alert_sent)
            self.guest_post(second, guest2, '第二位再問')  # refused again
        self.assertEqual(len(alerts(bus_send)), 1, 'one alert in the window')
        # past the window the next refusal alerts again
        self.env.flush_all()
        self.env.cr.execute("UPDATE im_livechat_channel SET ai_full_alert_sent = FALSE, "
                            "ai_full_alert_at = ai_full_alert_at - interval '11 minutes' WHERE id = %s",
                            (self.channel.id,))
        self.env.invalidate_all()
        with patch.object(ResPartner, '_bus_send', autospec=True) as bus_send, mute_logger(CHANNEL_LOGGER):
            self.guest_post(second, guest2, '第二位第三次')
        self.assertEqual(len(alerts(bus_send)), 1)

    def test_database_cap_is_an_abuse_bound(self):
        """Review r3 #3-#5: the database cap stays 60 whatever db_maxconn, the pool of ONE process (the
        connections of each process are bounded by its job slots, TestJobSlots)."""
        Job = self.env['im_livechat.ai.job']
        Job.sudo().search([('state', 'in', ('pending', 'running'))]).write({'state': 'skipped'})
        self.assertEqual(jobs.MAX_ACTIVE_JOBS_TOTAL, 60)
        for pool in (6, 8, 64, 200):
            with patch.dict(config.options, {'db_maxconn': pool}):
                self.assertEqual(Job._active_job_slots(self.channel), jobs.MAX_ACTIVE_JOBS_PER_CHANNEL, pool)
                self.env['ir.config_parameter'].sudo().set_param('im_livechat_ai.max_active_jobs', '0')
                self.assertEqual(Job._active_job_slots(self.channel), 60, pool)
                self.env['ir.config_parameter'].sudo().set_param('im_livechat_ai.max_active_jobs', '')

    def test_one_channel_cannot_take_the_database(self):
        """The abuse case: one channel holds at most its own 30; the other channels keep the rest of the 60."""
        Job = self.env['im_livechat.ai.job'].sudo()
        Job.search([('state', 'in', ('pending', 'running'))]).write({'state': 'skipped'})
        session, _g, message = self.session()
        Job.create([{'discuss_channel_id': session.id, 'livechat_channel_id': self.channel.id,
                     'message_id': message.id, 'kind': 'reply', 'state': 'pending'} for _i in range(30)])
        self.assertEqual(Job._active_job_slots(self.channel), 0, 'the channel is at its own cap')
        self.assertEqual(Job._active_job_slots(self.n8n), 30, 'another channel keeps its own 30')
        self.env['ir.config_parameter'].sudo().set_param('im_livechat_ai.max_active_jobs_total', '31')
        self.assertEqual(Job._active_job_slots(self.n8n), 1, 'and the database cap still holds')

    def test_database_cap(self):
        ICP = self.env['ir.config_parameter'].sudo()
        ICP.set_param('im_livechat_ai.max_active_jobs', '0')
        ICP.set_param('im_livechat_ai.max_active_jobs_total', '2')
        Job = self.env['im_livechat.ai.job']
        Job.search([('state', 'in', ('pending', 'running'))]).write({'state': 'skipped'})
        for channel in (self.channel, self.n8n):
            session, _g, message = self.session(channel=channel)
            self.assertTrue(Job._create_for_message(session, message))
        session, _g, message = self.session()
        with mute_logger(CHANNEL_LOGGER):
            self.assertFalse(Job._create_for_message(session, message), 'the third live reply is refused')
        ICP.set_param('im_livechat_ai.max_active_jobs_total', '0')
        self.assertTrue(Job._create_for_message(session, message), '0 turns the database cap off')


class TestAlertConcurrency(RuntimeCase):
    """The claim of the blocked alert runs inside its savepoint: a concurrent update is re-raised so
    Odoo retries the request, and the transaction stays usable (review #10). The claim is one UPDATE of the
    channel row with a 10-minute window (review r2 #1, #11)."""

    def test_claim_conflict_is_re_raised(self):
        self.env.flush_all()
        self.env.cr.execute("UPDATE im_livechat_ai_connection SET api_key_secret = NULL WHERE id = %s",
                            (self.channel.sudo().ai_assistant_id.connection_id.id,))
        self.env.invalidate_all()
        session, guest, _m = self.session(text=None)
        Channel = type(self.env['im_livechat.channel'])
        with patch.object(Channel, '_ai_claim_alert', side_effect=psycopg2.errors.SerializationFailure('update')), \
                self.assertRaises(psycopg2.errors.SerializationFailure), mute_logger(CHANNEL_LOGGER):
            self.guest_post(session, guest, '你好')
        self.env.cr.execute("SELECT 1")
        self.assertEqual(self.env.cr.fetchone(), (1,), 'the cursor is still usable')

    def test_claim_reads_the_row(self):
        """The flag another transaction set wins over this transaction's cache (job threads read committed
        rows: check-then-set on the cache let each thread alert)."""
        channel = self.channel.sudo()
        self.assertFalse(channel.ai_blocked_alert_sent)  # cached
        self.env.cr.execute("UPDATE im_livechat_channel SET ai_blocked_alert_sent = TRUE WHERE id = %s",
                            (channel.id,))
        notify = MagicMock()
        self.channel._ai_alert_once('blocked', notify)
        notify.assert_not_called()

    def test_claim_does_not_conflict_with_foreign_key_locks(self):
        """Review r3 #1/#2: inserts that reference the channel (sessions, jobs, call logs, usage) take FOR KEY
        SHARE on its row. The claim takes FOR NO KEY UPDATE: it neither skips because of such a lock nor
        makes it wait. Two connections; the channel must be committed, so the first existing one is used."""
        with self.registry.cursor() as other:
            other.execute("SELECT id FROM im_livechat_channel ORDER BY id LIMIT 1")
            row = other.fetchone()
            if not row:
                self.skipTest('no committed live chat channel in this database')
            channel = self.env['im_livechat.channel'].browse(row[0])
            other.execute("SELECT 1 FROM im_livechat_channel WHERE id = %s FOR KEY SHARE", row)
            self.assertTrue(channel._ai_claim_alert('blocked'), 'an insert in flight does not make it skip')
            other.rollback()
        with self.registry.cursor() as other:
            # this transaction holds the claim: an insert of another one is not blocked by it
            other.execute("SELECT 1 FROM im_livechat_channel WHERE id = %s FOR KEY SHARE NOWAIT", row)
            self.assertEqual(other.fetchone(), (1,))
            other.rollback()

    def _age_alert(self, minutes):
        self.env.flush_all()
        self.env.cr.execute("UPDATE im_livechat_channel SET ai_blocked_alert_at = ai_blocked_alert_at "
                            "- interval '%s minutes' WHERE id = %%s" % int(minutes), (self.channel.id,))
        self.env.invalidate_all()

    def test_window(self):
        notify = MagicMock()
        channel = self.channel.sudo()
        self.channel._ai_alert_once('blocked', notify)
        self.assertEqual(notify.call_count, 1)
        self.assertTrue(channel.ai_blocked_alert_sent and channel.ai_blocked_alert_at)
        self._age_alert(11)
        self.channel._ai_alert_once('blocked', notify)
        self.assertEqual(notify.call_count, 1, 'the period has not ended (no reply queued)')
        channel.ai_blocked_alert_sent = False  # a reply was queued: the period ends
        self.channel._ai_alert_once('blocked', notify)
        self.assertEqual(notify.call_count, 2, 'a new period after the window')
        channel.ai_blocked_alert_sent = False
        self.channel._ai_alert_once('blocked', notify)
        self.assertEqual(notify.call_count, 2, 'a new period within the window: no alert')

    def test_blocked_and_full_alerts_are_separate(self):
        """Review r3 #7: the cap alert does not hide a later blocked alert (and the other way round)."""
        full, blocked = MagicMock(return_value=True), MagicMock(return_value=True)
        self.channel._ai_alert_once('full', full)
        self.channel._ai_alert_once('blocked', blocked)
        self.channel._ai_alert_once('full', full)
        self.assertEqual((full.call_count, blocked.call_count), (1, 1))

    def test_an_alert_that_reached_nobody_is_not_counted(self):
        nobody = MagicMock(return_value=False)
        self.channel._ai_alert_once('blocked', nobody)
        channel = self.channel.sudo()
        self.assertFalse(channel.ai_blocked_alert_sent or channel.ai_blocked_alert_at, 'the claim is undone')
        told = MagicMock(return_value=True)
        self.channel._ai_alert_once('blocked', told)
        self.assertEqual(told.call_count, 1, 'the next message alerts')


class TestFailureAlertClaim(RuntimeCase):
    """Review r2 #7 and #14: one alert per kind of failure and channel in 10 minutes, whatever the order in
    which jobs that fail together commit; the window starts at the alert."""

    def _failed(self, error, alerted, minutes_ago):
        session, _g, message = self.session()
        job = self.env['im_livechat.ai.job']._create_for_message(session, message)
        job.write({'state': 'failed', 'error': error, 'alert_sent': alerted,
                   'finished_at': fields.Datetime.now() - timedelta(minutes=minutes_ago)})
        return job

    def test_an_alert_by_a_later_job_counts(self):
        mine = self._failed('HTTP 500: x', False, 0)
        self._failed('HTTP 500: y', True, 1)  # a higher id that committed first
        self.assertFalse(mine._claim_failure_alert('HTTP 500: z'))
        self.assertFalse(mine.alert_sent)

    def test_the_window_starts_at_the_alert(self):
        self._failed('HTTP 500: a', True, 11)  # the alert, 11 minutes ago
        self._failed('HTTP 500: b', False, 2)  # announced by that alert
        mine = self._failed('HTTP 500: c', False, 0)
        self.assertTrue(mine._claim_failure_alert('HTTP 500: c'))
        self.assertTrue(mine.alert_sent)
        later = self._failed('HTTP 500: d', False, 0)
        self.assertFalse(later._claim_failure_alert('HTTP 500: d'), 'within the new window')
        self.assertTrue(later._claim_failure_alert('the backend did not answer in time (ReadTimeout)'),
                        'another kind')


class TestAnswerAuthor(RuntimeCase):
    """Review r2 #12: the answer is posted under the assistant that wrote it, also when a manager switches
    the channel's assistant while the backend answers."""

    @patch(POST)
    def test_assistant_switched_during_the_call(self, mock_post):
        writer = self.channel._get_bot_partner()
        other = make_assistant(self.env, name='另一位助理')

        def answer(*_args, **_kwargs):
            self.channel.sudo().ai_assistant_id = other
            return _ok('原助理的回答')

        mock_post.side_effect = answer
        session, guest, _m = self.session(text=None)
        self.guest_post(session, guest, '請問')
        job = self.env['im_livechat.ai.job'].search([('discuss_channel_id', '=', session.id)])
        job._run_job(commit=False)
        self.assertEqual(job.state, 'done')
        self.assertEqual(job.reply_message_id.author_id, writer)
        self.assertNotEqual(writer, other.partner_id)


class TestUnexpectedErrorFrames(RuntimeCase):
    """An unexpected exception in the reply path is logged with its type and code frames, never its text
    (review #12, contract 3.9)."""

    @patch(POST)
    def test_frames_without_text(self, mock_post):
        mock_post.side_effect = RuntimeError('sentinel-text-4242')
        session, _g, _m = self.session()
        with self.assertLogs(CHANNEL_LOGGER, level='WARNING') as logs, mute_logger(JOB_LOGGER):
            run_ai_job(self.env, session)
        lines = '\n'.join(logs.output)
        self.assertIn('RuntimeError', lines)
        self.assertIn('File "', lines, 'code frames')
        self.assertNotIn('sentinel-text-4242', lines)

    @patch(POST)
    def test_expected_failures_stay_one_line(self, mock_post):
        mock_post.side_effect = requests.ReadTimeout('sentinel-text-4243')
        session, _g, _m = self.session()
        with self.assertLogs(CHANNEL_LOGGER, level='WARNING') as logs, mute_logger(JOB_LOGGER):
            run_ai_job(self.env, session)
        lines = '\n'.join(logs.output)
        self.assertNotIn('File "', lines)
        self.assertNotIn('sentinel-text-4243', lines)


class TestGateWhenTheJobRuns(RuntimeCase):
    """Contract 3.5: the gate applies again when the job runs and before it posts the answer."""

    def _block(self):
        self.env.flush_all()
        self.env.cr.execute("UPDATE im_livechat_ai_connection SET model = NULL WHERE id = %s",
                            (self.channel.sudo().ai_assistant_id.connection_id.id,))
        self.env.invalidate_all()

    def _notices(self, session):
        return session.message_ids.filtered(lambda m: m.message_type == 'notification'
                                            and 'cannot answer right now' in (m.body or ''))

    @patch(POST)
    def test_blocked_before_the_job_runs(self, mock_post):
        session, guest, _m = self.session(text=None)
        self.guest_post(session, guest, '排隊中')
        job = self.env['im_livechat.ai.job'].search([('discuss_channel_id', '=', session.id)])
        self._block()
        with mute_logger(CHANNEL_LOGGER):
            job._run_job(commit=False)
        mock_post.assert_not_called()
        self.assertEqual(job.state, 'skipped')
        self.assertEqual(len(self._notices(session)), 1, 'one notice')

    @patch(POST)
    def test_blocked_while_the_backend_answers(self, mock_post):
        def answer(*_args, **_kwargs):
            self._block()
            return _ok('不會貼出')
        mock_post.side_effect = answer
        session, guest, _m = self.session(text=None)
        self.guest_post(session, guest, '請問')
        job = self.env['im_livechat.ai.job'].search([('discuss_channel_id', '=', session.id)])
        bot = self.channel._get_bot_partner()
        with mute_logger(CHANNEL_LOGGER):
            job._run_job(commit=False)
        self.assertEqual(mock_post.call_count, 1)
        self.assertEqual(job.state, 'skipped')
        self.assertFalse(session.message_ids.filtered(lambda m: m.author_id == bot and m.message_type == 'comment'),
                         'the answer is not posted')
        self.assertEqual(len(self._notices(session)), 1)

    @patch(POST)
    def test_ai_turned_off_while_queued(self, mock_post):
        session, guest, _m = self.session(text=None)
        self.guest_post(session, guest, '你好')
        job = self.env['im_livechat.ai.job'].search([('discuss_channel_id', '=', session.id)])
        self.channel.sudo().ai_enabled = False
        job._run_job(commit=False)
        mock_post.assert_not_called()
        self.assertEqual(job.state, 'skipped')
        self.assertFalse(self._notices(session), 'the AI is off: no notice')


class TestJobSlots(TransactionCase):
    """Review r3 #3-#5: each Odoo process lets only so many job threads hold a database connection (half of
    what its pool leaves after the cron threads); a thread waits for a slot holding no connection, and one that
    waits too long leaves its job pending for the recovery cron. The recovery threads of the cron process take
    the same slots (wait=False)."""

    def setUp(self):
        super().setUp()
        jobs._reset_job_slots()
        self.addCleanup(jobs._reset_job_slots)

    def test_slot_count(self):
        for pool, cron, slots in ((6, 0, 3), (8, 2, 3), (16, 3, 6), (64, 2, 31), (1, 0, 1), (None, 0, 32)):
            with patch.dict(config.options, {'db_maxconn': pool, 'max_cron_threads': cron}):
                self.assertEqual(jobs.job_slot_count(), slots, (pool, cron))

    def test_slots_bound_concurrent_job_cursors(self):
        state = {'open': 0, 'peak': 0, 'runs': []}
        lock = threading.Lock()

        def step(_db_name, job_id):
            with lock:
                state['open'] += 1
                state['peak'] = max(state['peak'], state['open'])
            time.sleep(0.05)
            with lock:
                state['open'] -= 1
                state['runs'].append(job_id)
            return True, None, None

        start = time.time()
        with patch.dict(config.options, {'db_maxconn': 4, 'max_cron_threads': 0}), \
                patch.object(jobs, '_run_job_step', step):
            threads = [threading.Thread(target=jobs._job_worker, args=(self.env.cr.dbname, job_id),
                                        kwargs={'wait': False}) for job_id in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
        self.assertLessEqual(state['peak'], 2, 'two slots for a pool of 4')
        self.assertGreaterEqual(time.time() - start, 0.18, 'eight 50 ms runs through two slots')
        self.assertEqual(sorted(state['runs']), list(range(8)), 'every job ran after waiting')

    def test_a_thread_that_waits_too_long_leaves_its_job_pending(self):
        step = MagicMock(return_value=(True, None, None))
        with patch.dict(config.options, {'db_maxconn': 2, 'max_cron_threads': 0}), \
                patch.object(jobs, '_run_job_step', step), patch.object(jobs, 'RECOVERY_SLOT_WAIT_SECONDS', 0.1), \
                self.assertLogs(JOB_LOGGER, level=logging.INFO) as logs:
            with jobs._job_slot(1):  # the only slot of this process is taken
                jobs._job_worker(self.env.cr.dbname, 7, wait=False)
        step.assert_not_called()
        self.assertTrue(any('stays pending for the recovery cron' in line for line in logs.output))

    def test_new_process_makes_its_own_slots(self):
        """After fork() a worker makes its own slots from its own pool (os.register_at_fork)."""
        with patch.dict(config.options, {'db_maxconn': 6, 'max_cron_threads': 0}):
            with jobs._job_slot(1):
                first = jobs._job_slots
            jobs._reset_job_slots()
            self.assertIsNone(jobs._job_slots)
            with jobs._job_slot(1):
                self.assertIsNot(jobs._job_slots, first)
