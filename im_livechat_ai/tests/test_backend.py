# -*- coding: utf-8 -*-
"""18.0.1.2.0: per-channel backend connection (OpenAI compatible / n8n).

Access to the connection fields, URL validation, the OpenAI request shape,
n8n signing and answers, the retry policy per backend, per-channel log
settings and the 18.0.1.1.0 -> 18.0.1.2.0 migration of the system
parameters. All HTTP is mocked; tokens are dummy values.
"""

import hashlib
import hmac
import importlib.util
import json
import time
from datetime import timedelta
from unittest.mock import MagicMock, patch

import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.modules.module import get_module_path
from odoo.tests.common import TransactionCase, new_test_user
from odoo.tools import mute_logger

from odoo.addons.im_livechat_ai.models.im_livechat_channel import (
    LLM_MAX_RETRIES,
    LLM_REQUEST_TIMEOUT,
    LLM_RETRY_BACKOFF,
    MAX_N8N_REPLIES,
    MAX_REQUEST_TIMEOUT,
    N8N_REQUEST_TIMEOUT,
    N8N_TEST_TIMEOUT,
    TOKEN_COLUMN,
    endpoint_url_allowed,
    n8n_signature_headers,
)

from .common import (
    TEST_API_KEY,
    TEST_BACKEND,
    TEST_BASE_URL,
    TEST_N8N_BACKEND,
    TEST_N8N_SECRET,
    TEST_N8N_URL,
    call_backend,
    ok_response,
    split_time_line,
)
from .common import (add_legacy_channel_columns, legacy_channel_values, make_ai_channel, sent_json, set_ai,
                     set_legacy_channel_values)

POST = 'odoo.addons.im_livechat_ai.models.im_livechat_channel.requests.post'
SLEEP = 'odoo.addons.im_livechat_ai.models.im_livechat_channel.time.sleep'
CHANNEL_LOGGER = 'odoo.addons.im_livechat_ai.models.im_livechat_channel'


def _json_response(data, status=200):
    response = MagicMock()
    response.status_code = status
    response.json.return_value = data
    response.text = json.dumps(data)
    return response


def _not_sent_error():
    """What requests raises when the connection could not be opened."""
    return requests.ConnectionError(MaxRetryError(None, '/webhook', NewConnectionError(None, 'refused')))


class BackendCase(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.manager = new_test_user(
            cls.env, login='be_manager', name='Live Chat 主管',
            groups='base.group_user,im_livechat.im_livechat_group_manager',
        )
        cls.admin = new_test_user(
            cls.env, login='be_admin', name='系統管理員',
            groups='base.group_user,base.group_system,im_livechat.im_livechat_group_manager',
        )
        cls.operator_user = new_test_user(
            cls.env, login='be_operator', name='客服小明',
            groups='base.group_user,im_livechat.im_livechat_group_user',
        )
        cls.channel = make_ai_channel(cls.env, {
            **TEST_BACKEND,
            'name': '官網客服',
            'ai_enabled': True,
            'ai_system_prompt': '你是官網客服。',
            'ai_max_retries': 0,
        })
        cls.n8n = make_ai_channel(cls.env, {
            **TEST_N8N_BACKEND,
            'name': 'n8n 客服',
            'ai_enabled': True,
            'ai_max_retries': 2,
        })
        cls.env['ir.config_parameter'].sudo().set_param('database.uuid', '0edfec80-1111-2222-3333-444455556666')

    def _guest_session(self, channel, text='請問營業時間？', guest_name='訪客 42'):
        guest = self.env['mail.guest'].create({'name': guest_name, 'lang': 'en_US'})
        session = self.env['discuss.channel'].create({
            'name': 'Guest Session',
            'channel_type': 'livechat',
            'livechat_operator_id': self.operator_user.partner_id.id,
            'livechat_channel_id': channel.id,
            'channel_member_ids': [(0, 0, {'partner_id': self.operator_user.partner_id.id})],
        })
        self.env['discuss.channel.member'].create({'channel_id': session.id, 'guest_id': guest.id})
        message = self.env['mail.message'].create({
            'body': text, 'model': 'discuss.channel', 'res_id': session.id,
            'message_type': 'comment', 'author_id': False, 'author_guest_id': guest.id,
        }) if text else None
        return session, guest, message

    def _post_bot(self, session, channel, text):
        return self.env['mail.message'].create({
            'body': text, 'model': 'discuss.channel', 'res_id': session.id,
            'message_type': 'comment', 'author_id': channel._get_bot_partner().id,
        })


class TestConnectionAccess(BackendCase):
    """Owner decisions Q12 A and Q13 ② (18.0.2.0.0): system administrators set
    up the AI connections and assistants; a Live Chat manager only picks an
    assistant on the channel and turns the AI on. The key is write-only and
    lives on the connection (see test_connection.py)."""

    def test_manager_reads_the_channel_ai_not_the_connection(self):
        channel = self.env['im_livechat.channel'].with_user(self.manager).browse(self.channel.id)
        values = channel.read(['ai_enabled', 'ai_assistant_id', 'ai_state', 'ai_state_reason'])[0]
        self.assertTrue(values['ai_enabled'])
        self.assertEqual(values['ai_state'], 'ok')
        self.assertFalse(values['ai_state_reason'])
        with self.assertRaises(AccessError):
            self.channel.sudo().ai_assistant_id.connection_id.with_user(self.manager).read(['endpoint_url'])
        with self.assertRaises(AccessError):
            self.channel.sudo().ai_assistant_id.with_user(self.manager).read(['connection_id'])
        row = channel.search_read([('id', '=', self.channel.id)])[0]
        self.assertNotIn(TEST_API_KEY, json.dumps(row, default=str))
        self.assertNotIn(TEST_BASE_URL, json.dumps(row, default=str))

    def test_manager_cannot_write_connection_or_assistant(self):
        assistant = self.channel.sudo().ai_assistant_id
        with self.assertRaises(AccessError):
            assistant.connection_id.with_user(self.manager).write({'endpoint_url': 'https://evil.example/v1'})
        with self.assertRaises(AccessError):
            assistant.with_user(self.manager).write({'name': 'renamed'})
        with self.assertRaises(AccessError):
            self.env['im_livechat.ai.connection'].with_user(self.manager).create({'name': 'x'})
        # A manager may create a channel (no assistant) and switch AI off/on.
        new = self.env['im_livechat.channel'].with_user(self.manager).create({'name': 'Manager Channel'})
        self.assertEqual(new.sudo().ai_state, 'off')
        channel = self.channel.with_user(self.manager)
        channel.write({'ai_enabled': False})
        channel.write({'ai_enabled': True})

    def test_manager_cannot_enable_without_assistant(self):
        new = self.env['im_livechat.channel'].create({'name': 'No Assistant'})
        with self.assertRaises(UserError) as caught:
            new.with_user(self.manager).write({'ai_enabled': True})
        self.assertIn('has no AI assistant that can answer yet', str(caught.exception))
        self.assertIn('Live Chat > Configuration > AI Assistants', str(caught.exception))

    def test_form_fields_per_group(self):
        def arch(user):
            return self.env['im_livechat.channel'].with_user(user).get_views(
                [(False, 'form')])['views']['form']['arch']
        manager_arch = arch(self.manager)
        for fname in ('action_test_ai_connection', 'action_view_api_logs', 'endpoint_url', 'api_key'):
            self.assertNotIn(fname, manager_arch)
        for fname in ('ai_enabled', 'ai_assistant_id', 'ai_state', 'ai_state_reason', 'ai_handoff_keywords',
                      'ai_welcome_message'):
            self.assertIn(fname, manager_arch)
        admin_arch = arch(self.admin)
        for fname in ('action_test_ai_connection', 'action_view_api_logs', 'ai_assistant_id'):
            self.assertIn(fname, admin_arch)
        operator_arch = arch(self.operator_user)
        self.assertNotIn('ai_assistant_id', operator_arch)

    @patch('odoo.addons.im_livechat_ai.models.ai_connection.requests.get')
    def test_connection_test_is_admin_only(self, mock_get):
        mock_get.return_value = _json_response({'data': [{'id': 'chatgpt-pool/gpt-6-sol'}]})
        with self.assertRaises(AccessError):
            self.channel.with_user(self.manager).action_test_ai_connection()
        mock_get.assert_not_called()
        result = self.channel.with_user(self.admin).action_test_ai_connection()
        self.assertEqual(result['params']['type'], 'success')
        args, kwargs = mock_get.call_args
        self.assertEqual(args[0], TEST_BASE_URL + '/models')
        self.assertEqual(kwargs['headers']['Authorization'], 'Bearer ' + TEST_API_KEY)
        self.assertIs(kwargs['allow_redirects'], False)
        self.assertNotIn(TEST_API_KEY, result['params']['message'])

    def test_copy_keeps_an_active_assistant_and_turns_ai_off(self):
        copy = self.channel.with_user(self.manager).copy()
        self.assertFalse(copy.sudo().ai_enabled)
        self.assertEqual(copy.sudo().ai_assistant_id, self.channel.sudo().ai_assistant_id)
        self.channel.write({'ai_enabled': False})
        self.channel.sudo().ai_assistant_id.active = False
        self.assertFalse(self.channel.copy().sudo().ai_assistant_id)


class TestEndpointUrlValidation(BackendCase):
    """https only; http only for local and in-cluster hosts (aligned with Discuss AI)."""

    def test_allowed_and_refused(self):
        allowed = (
            'https://litellm.example.com/v1', 'https://n8n.example.com/webhook/x',
            'http://localhost:4000/v1', 'http://127.0.0.1:8642/v1', 'http://[::1]:8642/v1',
            'http://agents.ai.svc.cluster.local:8642/v1', 'HTTPS://Upper.Example/v1',
        )
        refused = (
            'http://agents:8642/v1', 'http://litellm.example.com/v1', 'ftp://example.com',
            'litellm.example.com/v1', 'javascript:alert(1)', 'http://svc.cluster.local.evil.com/v1',
            'https://', 'not a url',
        )
        for url in allowed:
            self.assertTrue(endpoint_url_allowed(url), url)
        for url in refused:
            self.assertFalse(endpoint_url_allowed(url), url)

    def test_constraint_on_save(self):
        connection = self.channel.sudo().ai_assistant_id.connection_id
        for url in ('http://agents:8642/v1', 'http://example.com/hook', 'ftp://x.example'):
            with self.assertRaises(ValidationError, msg=url), self.env.cr.savepoint():
                connection.write({'endpoint_url': url, 'api_key': 'dummy-new-key'})
        connection.write({'endpoint_url': 'http://agents.ai.svc.cluster.local:8642/v1', 'api_key': 'dummy-new-key'})
        self.assertEqual(connection.readiness, 'ok')
        self.assertTrue(self.channel._ai_connection_is_ready())

    @patch(POST)
    def test_url_set_in_sql_is_refused_at_runtime(self, mock_post):
        """A URL that bypassed the constraint (e.g. migrated) is never called."""
        connection = self.channel.sudo().ai_assistant_id.connection_id
        self.env.flush_all()
        self.env.cr.execute("UPDATE im_livechat_ai_connection SET endpoint_url = 'http://litellm:4000/v1' "
                            "WHERE id = %s", (connection.id,))
        self.env.invalidate_all()
        self.assertEqual(connection.readiness, 'blocked')
        self.assertFalse(self.channel._ai_connection_is_ready())
        with mute_logger(CHANNEL_LOGGER):
            result = call_backend(self.channel)
        mock_post.assert_not_called()
        self.assertIn('the AI assistant or its AI connection is not set up', result['error'])


class TestOpenAiRequest(BackendCase):
    """openai: POST {url}/chat/completions, no tools, no temperature."""

    @patch(POST)
    def test_request_shape(self, mock_post):
        mock_post.return_value = ok_response('您好')
        session, guest, _message = self._guest_session(self.channel)
        result = call_backend(self.channel, session=session)
        self.assertEqual(result['replies'], ['您好'])
        args, kwargs = mock_post.call_args
        self.assertEqual(args[0], TEST_BASE_URL + '/chat/completions')
        self.assertEqual(kwargs['headers']['Authorization'], 'Bearer ' + TEST_API_KEY)
        connect, read = kwargs['timeout']
        self.assertEqual(connect, 10)
        self.assertAlmostEqual(read, LLM_REQUEST_TIMEOUT, delta=1)
        self.assertIs(kwargs['allow_redirects'], False)
        payload = json.loads(kwargs['data'])
        self.assertEqual(list(payload), ['model', 'messages', 'user', 'metadata'])
        session_id = 'woow-ai-0edfec80-%s' % session.id
        self.assertEqual(payload['user'], session_id)
        system = payload['messages'][0]
        self.assertEqual(system['role'], 'system')
        # the prompt, then the current time line (contract 3.7)
        self.assertEqual(split_time_line(system['content'])[0], '你是官網客服。')
        self.assertEqual(payload['messages'][1:], [{'role': 'user', 'content': '請問營業時間？'}])
        metadata = payload['metadata']
        self.assertEqual(metadata['session_id'], session_id)
        self.assertEqual(metadata['odoo_guest_id'], str(guest.id))
        self.assertEqual(metadata['odoo_is_guest'], 'true')
        self.assertEqual(metadata['odoo_is_portal'], 'false')
        self.assertEqual(metadata['odoo_name'], '訪客 42')
        self.assertEqual(metadata['livechat_channel'], '官網客服')
        # the contract's surface keys (session_id first, then surface_*, then odoo_*)
        self.assertEqual(metadata['surface_type'], 'livechat')
        self.assertEqual(metadata['surface_livechat_channel_id'], str(self.channel.id))
        self.assertEqual(list(metadata)[:3], ['session_id', 'surface_type', 'surface_livechat_channel_id'])
        self.assertTrue(all(isinstance(v, str) for v in metadata.values()))
        self.assertLessEqual(len(metadata), 16)
        self.assertTrue(set(metadata) <= {'session_id', 'surface_type', 'surface_livechat_channel_id',
                                          'odoo_partner_id', 'odoo_guest_id', 'odoo_name', 'odoo_lang',
                                          'odoo_is_portal', 'odoo_is_guest', 'livechat_channel'})

    @patch(POST)
    def test_portal_identity_has_no_email_in_metadata(self, mock_post):
        mock_post.return_value = ok_response()
        portal = new_test_user(self.env, login='be_portal', name='王小明', email='portal@example.com',
                               groups='base.group_portal')
        session = self.env['discuss.channel'].create({
            'name': 'Portal Session', 'channel_type': 'livechat',
            'livechat_operator_id': self.operator_user.partner_id.id,
            'livechat_channel_id': self.channel.id,
            'channel_member_ids': [(0, 0, {'partner_id': self.operator_user.partner_id.id}),
                                   (0, 0, {'partner_id': portal.partner_id.id})],
        })
        self.env['mail.message'].create({
            'body': '我的訂單呢？', 'model': 'discuss.channel', 'res_id': session.id,
            'message_type': 'comment', 'author_id': portal.partner_id.id,
        })
        call_backend(self.channel, session=session)
        payload = sent_json(mock_post.call_args)
        self.assertEqual(payload['metadata']['odoo_partner_id'], str(portal.partner_id.id))
        self.assertEqual(payload['metadata']['odoo_is_portal'], 'true')
        self.assertEqual(payload['metadata']['odoo_is_guest'], 'false')
        self.assertNotIn('portal@example.com', json.dumps(payload, ensure_ascii=False))

    @patch(POST)
    def test_messages_start_and_end_with_user_turn(self, mock_post):
        """The welcome message before the first visitor message is dropped; a
        bot message after the last visitor message moves before it."""
        mock_post.return_value = ok_response()
        set_ai(self.channel, {'ai_system_prompt': False})
        session, guest, _m = self._guest_session(self.channel, text=None)
        self._post_bot(session, self.channel, '歡迎光臨')
        self.env['mail.message'].create({
            'body': '有現貨嗎？', 'model': 'discuss.channel', 'res_id': session.id,
            'message_type': 'comment', 'author_id': False, 'author_guest_id': guest.id,
        })
        self._post_bot(session, self.channel, '抱歉，AI 暫時無法回覆。')
        call_backend(self.channel, session=session)
        messages = sent_json(mock_post.call_args)['messages']
        # No prompt and no event: the system message holds the current time line only (contract 3.7).
        self.assertEqual(messages[0]['role'], 'system')
        self.assertEqual(split_time_line(messages[0]['content'])[0], '')
        self.assertEqual(messages[1:], [
            {'role': 'user', 'content': '[Messages you (the assistant) sent before this user message]\n'
                                        '抱歉，AI 暫時無法回覆。'},
            {'role': 'user', 'content': '有現貨嗎？'},
        ])
        self.assertEqual(messages[-1], {'role': 'user', 'content': '有現貨嗎？'})

    @patch(SLEEP)
    @patch(POST)
    def test_openai_retry_policy(self, mock_post, mock_sleep):
        """Q13 ③ (18.0.2.0.0): LiteLLM follows the n8n rule. Retried (3 s, then 10
        s): not sent, HTTP 429 and 503; never a read timeout, a 401, a 502 or a
        reset after sending (the backend may already be answering)."""
        set_ai(self.channel, {'ai_max_retries': 2})
        status_429, status_503 = ok_response(), ok_response()
        status_429.status_code, status_503.status_code = 429, 503
        mock_post.side_effect = [status_429, status_503, ok_response('第三次')]
        with mute_logger(CHANNEL_LOGGER):
            result = call_backend(self.channel)
        self.assertEqual(result['replies'], ['第三次'])
        self.assertEqual(mock_post.call_count, 3)
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [3, 10])
        for outcome in (requests.ReadTimeout('slow'), _json_response({}, status=401),
                        _json_response({}, status=502),
                        requests.ConnectionError('Connection aborted after the request was sent')):
            with self.subTest(outcome=outcome):
                mock_post.reset_mock(side_effect=True, return_value=True)
                mock_sleep.reset_mock()
                mock_post.side_effect = [outcome, ok_response('不該到這裡')]
                with mute_logger(CHANNEL_LOGGER):
                    result = call_backend(self.channel)
                self.assertTrue(result['error'])
                self.assertEqual(mock_post.call_count, 1)
                mock_sleep.assert_not_called()

    @patch(SLEEP)
    @patch(POST)
    def test_timeout_is_the_total_of_one_answer(self, mock_post, mock_sleep):
        """The connection's timeout bounds the whole answer, retries included: a
        retry is made only while its wait fits in the time left, and each call
        reads at most the time left."""
        set_ai(self.channel, {'ai_max_retries': 2, 'ai_request_timeout': 12})
        status_429 = ok_response()
        status_429.status_code = 429
        clock = [1000.0]

        def fake_time():
            return clock[0]

        def fake_sleep(seconds):
            clock[0] += seconds
        mock_sleep.side_effect = fake_sleep
        mock_post.side_effect = [status_429, status_429, ok_response('不會到')]
        with patch('odoo.addons.im_livechat_ai.models.im_livechat_channel.time.time', side_effect=fake_time), \
                mute_logger(CHANNEL_LOGGER):
            result = call_backend(self.channel)
        # 12 s: the first wait (3 s) fits, the second (10 s) does not
        self.assertEqual(mock_post.call_count, 2)
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [3])
        self.assertIn('HTTP 429', result['error'])
        reads = [c.kwargs['timeout'][1] for c in mock_post.call_args_list]
        self.assertEqual(reads, [12, 9])


class TestN8nRequest(BackendCase):
    """n8n: woow_ai_contact docs/PROTOCOL.md "n8n backend"."""

    def _call(self, mock_post, response, session=None):
        mock_post.return_value = response
        if session is None:
            session, _guest, _m = self._guest_session(self.n8n)
        return call_backend(self.n8n, session=session), session

    @patch(POST)
    def test_signed_request(self, mock_post):
        before = int(time.time())
        result, session = self._call(mock_post, _json_response({'reply': {'text': '您好'}}))
        self.assertEqual(result['replies'], ['您好'])
        args, kwargs = mock_post.call_args
        self.assertEqual(args[0], TEST_N8N_URL)
        headers = kwargs['headers']
        self.assertNotIn('Authorization', headers)
        self.assertNotIn('json', kwargs)
        body = kwargs['data']
        self.assertIsInstance(body, bytes)
        ts = headers['X-Woow-Timestamp']
        self.assertTrue(ts.isdigit())
        self.assertLessEqual(abs(int(ts) - before), 5)
        expected = 'sha256=' + hmac.new(TEST_N8N_SECRET.encode(), ts.encode() + b'.' + body,
                                        hashlib.sha256).hexdigest()
        self.assertEqual(headers['X-Woow-Signature'], expected)
        self.assertNotIn(TEST_N8N_SECRET.encode(), body)
        self.assertNotIn(TEST_N8N_SECRET, json.dumps(headers))
        # Compact UTF-8 JSON (the exact bytes that were signed)
        self.assertIn('營業時間'.encode(), body)
        self.assertNotIn(b'": ', body)

    def test_signature_helper(self):
        headers = n8n_signature_headers('whsec-dummy', b'{"a":1}', timestamp=1793430000)
        self.assertEqual(headers['X-Woow-Timestamp'], '1793430000')
        self.assertEqual(headers['X-Woow-Signature'], 'sha256=' + hmac.new(
            b'whsec-dummy', b'1793430000.{"a":1}', hashlib.sha256).hexdigest())

    @patch(POST)
    def test_payload(self, mock_post):
        set_ai(self.n8n, {'ai_system_prompt': '你是 n8n 客服。'})
        session, guest, message = self._guest_session(self.n8n, text='第一個問題')
        self._post_bot(session, self.n8n, '第一個回答')
        second = self.env['mail.message'].create({
            'body': '<p>第二個問題</p>', 'model': 'discuss.channel', 'res_id': session.id,
            'message_type': 'comment', 'author_id': False, 'author_guest_id': guest.id,
        })
        self._call(mock_post, _json_response({'skip': True}), session=session)
        payload = json.loads(mock_post.call_args.kwargs['data'])
        self.assertEqual(payload['event'], 'message')
        self.assertEqual(payload['session_id'], 'woow-ai-0edfec80-%s' % session.id)
        self.assertEqual(payload['contact'], {'id': self.n8n.id, 'name': 'n8n 客服'})
        self.assertEqual(payload['system_prompt'], '你是 n8n 客服。')
        self.assertEqual(payload['message'], {'id': second.id, 'text': '第二個問題', 'attachments': []})
        self.assertEqual(payload['history'], [
            {'role': 'user', 'text': '第一個問題', 'attachments': []},
            {'role': 'assistant', 'text': '第一個回答', 'attachments': []},
        ])
        self.assertEqual(payload['events'], [])
        # n8n Chat Trigger aliases next to the protocol fields
        self.assertEqual(payload['action'], 'sendMessage')
        self.assertEqual(payload['sessionId'], payload['session_id'])
        self.assertEqual(payload['chatInput'], '第二個問題')
        user = payload['user']
        self.assertEqual(user['guest_id'], guest.id)
        self.assertIsNone(user['user_id'])
        self.assertIsNone(user['partner_id'])
        self.assertTrue(user['is_guest'])
        self.assertFalse(user['is_portal'])
        self.assertEqual(user['visitor_key'], 'guest:%s' % guest.id)
        self.assertEqual(user['email'], '')
        channel = payload['channel']
        self.assertEqual(channel['id'], session.id)
        self.assertEqual(channel['type'], 'livechat')
        livechat = channel['livechat']
        self.assertEqual(livechat['channel_id'], self.n8n.id)
        self.assertEqual(livechat['channel_name'], 'n8n 客服')
        self.assertEqual(livechat['livechat_channel_id'], self.n8n.id)
        self.assertEqual(livechat['livechat_channel_name'], 'n8n 客服')
        self.assertEqual(livechat['visitor_kind'], 'guest')
        self.assertEqual(livechat['operator_name'], '客服小明')

    @patch(POST)
    def test_event_for_an_offline_handoff(self, mock_post):
        session, guest, asked = self._guest_session(self.n8n)
        job = self.env['im_livechat.ai.job']._create_for_message(session, asked, kind='handoff')
        with patch.object(type(self.n8n), '_ai_serves_offline', lambda channel: True):
            job._run_job(commit=False)
        self.env['mail.message'].create({
            'body': '0912345678', 'model': 'discuss.channel', 'res_id': session.id,
            'message_type': 'comment', 'author_id': False, 'author_guest_id': guest.id,
        })
        mock_post.return_value = _json_response({'skip': True})
        self.n8n._generate_ai_reply(session, session._ai_conversation(self.n8n))
        events = json.loads(mock_post.call_args.kwargs['data'])['events']
        self.assertEqual([(sorted(e), e['kind']) for e in events], [(['kind', 'text', 'time'], 'offline_handoff')])

    @patch(POST)
    def test_events_for_operator_and_resume(self, mock_post):
        session, guest, _m = self._guest_session(self.n8n)
        self.env['mail.message'].create({
            'body': '我來幫您', 'model': 'discuss.channel', 'res_id': session.id,
            'message_type': 'comment', 'author_id': self.operator_user.partner_id.id,
        })
        self.env['mail.message'].create({
            'body': '謝謝', 'model': 'discuss.channel', 'res_id': session.id,
            'message_type': 'comment', 'author_id': False, 'author_guest_id': guest.id,
        })
        mock_post.return_value = _json_response({'skip': True})
        conversation = session._ai_conversation(self.n8n, resume=True)
        self.n8n._generate_ai_reply(session, conversation)
        payload = json.loads(mock_post.call_args.kwargs['data'])
        self.assertEqual([e['kind'] for e in payload['events']], ['operator', 'resume'])
        for event in payload['events']:
            self.assertTrue(event['time'].endswith('Z'))
            self.assertTrue(event['text'])
        self.assertIn({'role': 'user', 'text': '[真人客服 客服小明] 我來幫您', 'attachments': []},
                      payload['history'])
        self.assertEqual(payload['message']['text'], '謝謝')
        # The channel prompt stays the channel prompt (events are separate).
        self.assertEqual(payload['system_prompt'], '')

    @patch(POST)
    def test_answer_forms(self, mock_post):
        cases = (
            ({'reply': {'text': '一則'}}, ['一則'], False),
            ({'reply': '純文字'}, ['純文字'], False),
            ({'replies': [{'text': '第一則'}, '第二則']}, ['第一則', '第二則'], False),
            ([{'reply': {'text': '項目清單'}}], ['項目清單'], False),
            ({'reply': {'text': '<think>想一下</think>答案'}}, ['答案'], False),
            ({'skip': True}, [], True),
            ({'replies': [{'text': str(i)} for i in range(15)]}, [str(i) for i in range(MAX_N8N_REPLIES)], False),
            # n8n AI Agent / Chat Trigger default answer
            ({'output': '**粗體**與[連結](https://aiot.example/shop/a)'}, ['**粗體**與[連結](https://aiot.example/shop/a)'], False),
            ([{'output': '項目清單的 output'}], ['項目清單的 output'], False),
            ({'output': '<think>x</think>答案'}, ['答案'], False),
        )
        for data, replies, skip in cases:
            with self.subTest(data=data):
                result, _s = self._call(mock_post, _json_response(data))
                self.assertFalse(result['error'])
                self.assertEqual(result['replies'], replies)
                self.assertIs(result['skip'], skip)

    @patch(POST)
    def test_invalid_answers_are_errors(self, mock_post):
        cases = (
            ({'text': 'no reply key'}, 'the answer has an invalid format'),
            ({'reply': {'text': ''}}, 'the AI answer is empty'),
            ({'reply': {'text': '   '}}, 'the AI answer is empty'),
            ({'replies': 'not a list'}, 'the answer has an invalid format'),
            ({'replies': [123]}, 'the answer has an invalid format'),
            ({'skip': 'yes'}, 'the answer has an invalid format'),
            ('just a string', 'the answer has an invalid format'),
            ({'output': ''}, 'the AI answer is empty'),
            ({'output': {'text': 'x'}}, 'the answer has an invalid format'),
            ([{'output': None}], 'the answer has an invalid format'),
        )
        with mute_logger(CHANNEL_LOGGER):
            for data, error in cases:
                with self.subTest(data=data):
                    result, _s = self._call(mock_post, _json_response(data))
                    self.assertFalse(result['replies'])
                    self.assertIn(error, result['error'])
            not_json = _json_response({})
            not_json.json.side_effect = ValueError('no json')
            result, _s = self._call(mock_post, not_json)
            self.assertIn('the answer has an invalid format', result['error'])
            result, _s = self._call(mock_post, _json_response({'error': 'agent_failed'}, status=502))
            self.assertIn('HTTP 502', result['error'])
        # Each of these was one call: answers are never retried.
        self.assertEqual(mock_post.call_count, len(cases) + 2)

    @patch(SLEEP)
    @patch(POST)
    def test_retry_policy(self, mock_post, mock_sleep):
        """n8n is retried only when the call could not be delivered or got
        HTTP 429 / 503 (decision 26 of woow_ai_contact)."""
        never = (
            _json_response({}, status=500), _json_response({}, status=502), _json_response({}, status=504),
            _json_response({}, status=524), _json_response({}, status=401),
            requests.ReadTimeout('read timeout'),
            requests.ConnectionError('Connection aborted after the request was sent'),
        )
        with mute_logger(CHANNEL_LOGGER):
            for outcome in never:
                with self.subTest(outcome=outcome):
                    mock_post.reset_mock(side_effect=True, return_value=True)
                    mock_sleep.reset_mock()
                    mock_post.side_effect = [outcome]
                    result, _s = self._call(mock_post, None)
                    self.assertTrue(result['error'])
                    self.assertEqual(mock_post.call_count, 1)
                    mock_sleep.assert_not_called()
            retried = (_json_response({}, status=429), _json_response({}, status=503),
                       _not_sent_error(), requests.ConnectTimeout('connect timeout'))
            for outcome in retried:
                with self.subTest(outcome=outcome):
                    mock_post.reset_mock(side_effect=True, return_value=True)
                    mock_sleep.reset_mock()
                    mock_post.side_effect = [outcome, _json_response({'reply': '好了'})]
                    result, _s = self._call(mock_post, None)
                    self.assertEqual(result['replies'], ['好了'])
                    self.assertEqual(mock_post.call_count, 2)
                    self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [3])
            # At most ai_max_retries (2) retries.
            mock_post.reset_mock(side_effect=True, return_value=True)
            mock_sleep.reset_mock()
            mock_post.side_effect = [_json_response({}, status=503)] * 5
            result, _s = self._call(mock_post, None)
            self.assertIn('HTTP 503', result['error'])
            self.assertEqual(mock_post.call_count, 3)
            self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [3, 10])

    @patch(POST)
    def test_retry_is_signed_again(self, mock_post):
        with patch(SLEEP):
            mock_post.side_effect = [_json_response({}, status=429), _json_response({'reply': 'ok'})]
            self._call(mock_post, None)
        for call in mock_post.call_args_list:
            headers, body = call.kwargs['headers'], call.kwargs['data']
            expected = 'sha256=' + hmac.new(TEST_N8N_SECRET.encode(),
                                            headers['X-Woow-Timestamp'].encode() + b'.' + body,
                                            hashlib.sha256).hexdigest()
            self.assertEqual(headers['X-Woow-Signature'], expected)

    @patch(POST)
    def test_connection_test_ping(self, mock_post):
        mock_post.return_value = _json_response({'skip': True})
        result = self.n8n.with_user(self.admin).action_test_ai_connection()
        self.assertEqual(result['params']['type'], 'success')
        kwargs = mock_post.call_args.kwargs
        body = kwargs['data']
        assistant = self.n8n.sudo().ai_assistant_id
        connection = assistant.connection_id
        self.assertEqual(json.loads(body), {
            'event': 'ping', 'contact': {'id': self.n8n.id, 'name': 'n8n 客服'},
            'assistant': {'id': assistant.id, 'name': assistant.name},
            'connection': {'id': connection.id, 'name': connection.name},
            'action': 'loadPreviousSession', 'sessionId': 'woow-ai-ping-%s' % self.n8n.id,
        })
        self.assertNotIn('Authorization', kwargs['headers'])
        expected = 'sha256=' + hmac.new(TEST_N8N_SECRET.encode(),
                                        kwargs['headers']['X-Woow-Timestamp'].encode() + b'.' + body,
                                        hashlib.sha256).hexdigest()
        self.assertEqual(kwargs['headers']['X-Woow-Signature'], expected)
        mock_post.return_value = _json_response({'error': 'bad signature'}, status=401)
        with mute_logger(CHANNEL_LOGGER):
            result = self.n8n.with_user(self.admin).action_test_ai_connection()
        self.assertEqual(result['params']['type'], 'danger')
        self.assertIn('HTTP 401', result['params']['message'])
        self.assertNotIn('bad signature', result['params']['message'])


class TestN8nChatTrigger(BackendCase):
    """n8n Chat Trigger ("hosted chat") workflows: public, no signing secret,
    answer {"output": ...}, slow agents (owner addendum to the 1.2.0 spec)."""

    CHAT_URL = 'https://n8n.test/webhook/0b1c2d3e-advisor/chat'

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.chat = make_ai_channel(cls.env, {
            'name': '智居顧問', 'ai_backend_type': 'n8n', 'ai_endpoint_url': cls.CHAT_URL,
            'ai_enabled': True, 'ai_max_retries': 2,
        })

    def test_token_optional_for_n8n_only(self):
        self.assertTrue(self.chat.ai_enabled)
        self.assertTrue(self.chat._ai_connection_is_ready())
        self.assertFalse(self.chat.sudo().ai_assistant_id.connection_id.api_key_set)
        openai = make_ai_channel(self.env, {
            'name': 'OpenAI no token', 'ai_endpoint_url': TEST_BASE_URL, 'ai_model': 'm',
        })
        self.assertFalse(openai._ai_connection_is_ready())
        with self.assertRaises(UserError):
            openai.write({'ai_enabled': True})

    @patch(POST)
    def test_unsigned_request_and_output_answer(self, mock_post):
        mock_post.return_value = _json_response({'output': '推薦 **A1**：[A1](https://aiot.example/shop/a1)'})
        session, _guest, message = self._guest_session(self.chat, text='臥室燈怎麼選？')
        result = call_backend(self.chat, session=session)
        self.assertEqual(result['replies'], ['推薦 **A1**：[A1](https://aiot.example/shop/a1)'])
        args, kwargs = mock_post.call_args
        self.assertEqual(args[0], self.CHAT_URL)
        self.assertNotIn('X-Woow-Signature', kwargs['headers'])
        self.assertNotIn('X-Woow-Timestamp', kwargs['headers'])
        self.assertNotIn('Authorization', kwargs['headers'])
        body = json.loads(kwargs['data'])
        self.assertEqual(body['action'], 'sendMessage')
        self.assertEqual(body['chatInput'], '臥室燈怎麼選？')
        self.assertEqual(body['sessionId'], 'woow-ai-0edfec80-%s' % session.id)
        self.assertEqual(body['sessionId'], body['session_id'])
        # The protocol fields are still there for Webhook-node workflows.
        self.assertEqual(body['event'], 'message')
        self.assertEqual(body['message']['text'], '臥室燈怎麼選？')

    @patch(POST)
    def test_reply_job_posts_output(self, mock_post):
        mock_post.return_value = _json_response([{'output': '您好，**歡迎**'}])
        session, _guest, message = self._guest_session(self.chat)
        job = self.env['im_livechat.ai.job']._create_for_message(session, message)
        job._run_job(commit=False)
        self.assertEqual(job.state, 'done')
        self.assertIn('<strong>歡迎</strong>', job.reply_message_id.body)

    @patch(POST)
    def test_timeouts_per_backend(self, mock_post):
        self.assertEqual(N8N_REQUEST_TIMEOUT, 120)
        self.assertEqual(LLM_REQUEST_TIMEOUT, 45)
        mock_post.return_value = _json_response({'output': 'ok'})
        call_backend(self.chat)
        self.assertEqual(self.chat.sudo().ai_assistant_id.connection_id.timeout_seconds, 120)
        self.assertAlmostEqual(mock_post.call_args.kwargs['timeout'][1], 120, delta=1)
        mock_post.return_value = ok_response()
        call_backend(self.channel)
        self.assertAlmostEqual(mock_post.call_args.kwargs['timeout'][1], 45, delta=1)

    @patch(SLEEP)
    @patch(POST)
    def test_read_timeout_not_retried(self, mock_post, mock_sleep):
        """The agent may still be running: a retry would double the cost."""
        mock_post.side_effect = [requests.ReadTimeout('no answer in 90 s'), _json_response({'output': 'late'})]
        with mute_logger(CHANNEL_LOGGER):
            result = call_backend(self.chat)
        self.assertIn('the backend did not answer in time', result['error'])
        self.assertEqual(mock_post.call_count, 1)
        mock_sleep.assert_not_called()

    @patch(POST)
    def test_connection_test_without_secret(self, mock_post):
        mock_post.return_value = _json_response({'data': []})
        result = self.chat.with_user(self.admin).action_test_ai_connection()
        self.assertEqual(result['params']['type'], 'success')
        kwargs = mock_post.call_args.kwargs
        self.assertNotIn('X-Woow-Signature', kwargs['headers'])
        body = json.loads(kwargs['data'])
        # A Chat Trigger answers loadPreviousSession without running the agent.
        self.assertEqual(body['action'], 'loadPreviousSession')
        self.assertEqual(body['event'], 'ping')
        self.assertNotIn('chatInput', body)

    @patch(POST)
    def test_secret_set_later_signs(self, mock_post):
        set_ai(self.chat, {'ai_api_token': 'dummy-chat-secret'})
        mock_post.return_value = _json_response({'output': 'ok'})
        call_backend(self.chat)
        headers, body = mock_post.call_args.kwargs['headers'], mock_post.call_args.kwargs['data']
        expected = 'sha256=' + hmac.new(b'dummy-chat-secret', headers['X-Woow-Timestamp'].encode() + b'.' + body,
                                        hashlib.sha256).hexdigest()
        self.assertEqual(headers['X-Woow-Signature'], expected)


class TestN8nJobs(BackendCase):
    """Replies, skip and errors through the reply job."""

    def _bot_messages(self, session):
        return self.env['mail.message'].search([
            ('model', '=', 'discuss.channel'), ('res_id', '=', session.id),
            ('author_id', '=', self.n8n._get_bot_partner().id),
        ], order='id')

    def _run(self, session, message):
        job = self.env['im_livechat.ai.job']._create_for_message(session, message)
        job._run_job(commit=False)
        return job

    @patch(POST)
    def test_replies_are_posted(self, mock_post):
        mock_post.return_value = _json_response({'replies': [{'text': '第一則'}, {'text': '**第二則**'}]})
        session, _guest, message = self._guest_session(self.n8n)
        job = self._run(session, message)
        self.assertEqual(job.state, 'done')
        bodies = self._bot_messages(session).mapped('body')
        self.assertEqual(len(bodies), 2)
        self.assertIn('第一則', bodies[0])
        self.assertIn('<strong>第二則</strong>', bodies[1])
        self.assertEqual(job.reply_message_id, self._bot_messages(session)[0])

    @patch(POST)
    def test_skip_posts_nothing(self, mock_post):
        mock_post.return_value = _json_response({'skip': True})
        session, _guest, message = self._guest_session(self.n8n)
        job = self._run(session, message)
        self.assertEqual(job.state, 'done')
        self.assertIn('skip', job.error)
        self.assertFalse(self._bot_messages(session))
        log = self.env['llm.api.log'].search([('discuss_channel_id', '=', session.id)])
        self.assertEqual(log.status, 'ok')
        self.assertEqual(log.backend_type, 'n8n')
        self.assertEqual(log.http_status, 200)

    @patch(POST)
    def test_error_posts_error_message(self, mock_post):
        mock_post.return_value = _json_response({'error': 'agent_failed'}, status=502)
        set_ai(self.n8n, {'ai_error_message': '後端暫時無法回覆'})
        session, _guest, message = self._guest_session(self.n8n)
        with mute_logger(CHANNEL_LOGGER, 'odoo.addons.im_livechat_ai.models.livechat_ai_job'):
            job = self._run(session, message)
        self.assertEqual(job.state, 'failed')
        self.assertIn('HTTP 502', job.error)
        self.assertIn('後端暫時無法回覆', self._bot_messages(session).body)
        log = self.env['llm.api.log'].search([('discuss_channel_id', '=', session.id)])
        self.assertEqual(log.status, 'http_error')
        self.assertEqual(log.http_status, 502)
        self.assertEqual(log.error_message, 'HTTPError')
        self.assertEqual(log.assistant_id, self.n8n.sudo().ai_assistant_id)
        self.assertEqual(log.connection_id, self.n8n.sudo().ai_assistant_id.connection_id)


class TestCallLogs(BackendCase):
    """Content logging is a setting of the AI connection; call logs and finished
    jobs are kept 30 days (Q13 ①, aligned with Discuss AI and Project AI)."""

    @patch(POST)
    def test_payload_only_for_connection_with_logging_on(self, mock_post):
        mock_post.return_value = ok_response('回覆內容')
        set_ai(self.channel, {'ai_log_payload': True})
        on_session, _g, _m = self._guest_session(self.channel, text='保固多久？')
        call_backend(self.channel, session=on_session)
        mock_post.return_value = _json_response({'reply': 'n8n 回覆'})
        off_session, _g, _m = self._guest_session(self.n8n, text='運費多少？')
        call_backend(self.n8n, session=off_session)
        on_log = self.env['llm.api.log'].search([('discuss_channel_id', '=', on_session.id)])
        off_log = self.env['llm.api.log'].search([('discuss_channel_id', '=', off_session.id)])
        self.assertIn('保固多久', on_log.request_payload)
        self.assertIn('回覆內容', on_log.response_payload)
        self.assertNotIn(TEST_API_KEY, on_log.request_payload)
        self.assertFalse(off_log.request_payload)
        self.assertFalse(off_log.response_payload)
        self.assertEqual(off_log.backend_type, 'n8n')
        self.assertEqual(on_log.status, 'ok')
        self.assertEqual(on_log.surface_type, 'livechat')
        self.assertGreaterEqual(on_log.duration_ms, 0)
        # Turning logging off erases the stored content of that connection only.
        other = self.env['llm.api.log'].create({
            'status': 'ok', 'livechat_channel_id': self.n8n.id, 'request_payload': '{"x": 1}',
            'connection_id': self.n8n.sudo().ai_assistant_id.connection_id.id,
        })
        set_ai(self.channel, {'ai_log_payload': False})
        self.assertFalse(on_log.request_payload)
        self.assertFalse(on_log.response_payload)
        self.assertEqual(other.request_payload, '{"x": 1}')

    def test_retention_is_30_days(self):
        Log = self.env['llm.api.log']
        Job = self.env['im_livechat.ai.job']
        now = fields.Datetime.now()
        logs = {days: Log.create({'status': 'ok', 'livechat_channel_id': self.channel.id,
                                  'timestamp': now - timedelta(days=days)}) for days in (2, 29, 31, 60)}
        legacy = Log.create({'status': 'retry', 'timestamp': now - timedelta(days=10)})
        session, _g, _m = self._guest_session(self.channel)
        job_old = Job.create({'discuss_channel_id': session.id, 'livechat_channel_id': self.channel.id,
                              'state': 'done'})
        job_new = Job.create({'discuss_channel_id': session.id, 'livechat_channel_id': self.channel.id,
                              'state': 'failed'})
        job_running = Job.create({'discuss_channel_id': session.id, 'livechat_channel_id': self.channel.id,
                                  'state': 'running'})
        self.env.cr.execute("UPDATE im_livechat_ai_job SET create_date = %s WHERE id IN %s",
                            (now - timedelta(days=31), (job_old.id, job_running.id)))
        self.env.cr.execute("UPDATE im_livechat_ai_job SET create_date = %s WHERE id = %s",
                            (now - timedelta(days=29), job_new.id))
        self.env.invalidate_all()
        self.assertEqual(Log._cleanup_old_logs(), 2)
        self.assertEqual({days for days, log in logs.items() if log.exists()}, {2, 29})
        self.assertTrue(legacy.exists(), '1.x rows stay readable until they age out')
        self.assertFalse(job_old.exists())
        self.assertTrue(job_new.exists())
        self.assertTrue(job_running.exists(), 'unfinished jobs are never cleaned up')

    def test_cron_uses_cleanup(self):
        cron = self.env.ref('im_livechat_ai.ir_cron_cleanup_llm_api_logs')
        self.assertIn('_cleanup_old_logs', cron.code)
        old = self.env['llm.api.log'].create({
            'status': 'ok', 'livechat_channel_id': self.channel.id,
            'timestamp': fields.Datetime.now() - timedelta(days=31),
        })
        cron.method_direct_trigger()
        self.assertFalse(old.exists())


def _load_migration(version, name):
    path = f"{get_module_path('im_livechat_ai')}/migrations/{version}/{name}.py"
    spec = importlib.util.spec_from_file_location(
        f'im_livechat_ai_mig_{version.replace(".", "_")}_{name.replace("-", "_")}', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestMigration18012(TransactionCase):
    """18.0.1.1.0 -> 18.0.1.2.0: system parameters move to every channel (the 18.0.1.2.0
    script still runs on the way up from 18.0.1.1.x, on the 18.0.1.x columns)."""

    DUMMY_URL = 'https://litellm.dummy.test/v1/chat/completions/'
    DUMMY_KEY = 'dummy-migration-key'

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.post = _load_migration('18.0.1.2.0', 'post-migrate')
        Channel = cls.env['im_livechat.channel']
        cls.on = Channel.create({'name': 'Legacy On'})
        cls.off = Channel.create({'name': 'Legacy Off'})
        cls.env.flush_all()
        add_legacy_channel_columns(cls.env.cr)
        # 18.0.1.1.0 state: AI on, no connection on the channel.
        cls.env.cr.execute("UPDATE im_livechat_channel SET ai_enabled = (id = %s) WHERE id IN %s",
                           (cls.on.id, (cls.on.id, cls.off.id)))
        set_legacy_channel_values(cls.env.cr, cls.on.id, ai_model='chatgpt-pool/gpt-6-sol')
        set_legacy_channel_values(cls.env.cr, cls.off.id, ai_model='MiniMax-M1')
        cls.env.invalidate_all()

    def _legacy(self, channel):
        values = legacy_channel_values(self.env.cr, channel.id, 'ai_backend_type', 'ai_endpoint_url',
                                       'ai_log_payload', 'ai_log_retention_days', 'ai_model')
        self.env.cr.execute("SELECT md5(ai_api_token_secret) = md5(%s), ai_api_token_secret IS NOT NULL "
                            "FROM im_livechat_channel WHERE id = %s", (self.DUMMY_KEY, channel.id))
        values['key_is_dummy'], values['has_key'] = self.env.cr.fetchone()
        return values

    def _set_params(self, **params):
        ICP = self.env['ir.config_parameter'].sudo()
        for key, value in params.items():
            ICP.set_param('im_livechat_ai.' + key, value)

    def _params(self):
        self.env.flush_all()
        self.env.cr.execute("SELECT count(*) FROM ir_config_parameter WHERE key LIKE 'im_livechat_ai.%%'")
        return self.env.cr.fetchone()[0]

    def test_params_copied_to_every_channel(self):
        self._set_params(base_url=self.DUMMY_URL, api_key=self.DUMMY_KEY, log_payload='True',
                         log_retention_days='21', model_cache='["a"]')
        with self.assertLogs(self.post.__name__, level='WARNING') as logs:
            self.post.migrate(self.env.cr, '18.0.1.1.0')
        self.env.invalidate_all()
        self.assertEqual(self._params(), 0)
        for channel in (self.on, self.off):
            values = self._legacy(channel)
            self.assertEqual(values['ai_backend_type'], 'openai')
            self.assertEqual(values['ai_endpoint_url'], 'https://litellm.dummy.test/v1')
            self.assertTrue(values['key_is_dummy'])
            self.assertTrue(values['ai_log_payload'])
            self.assertEqual(values['ai_log_retention_days'], 21)
        # AI state and model are kept: the enabled channel keeps working.
        self.assertTrue(self.on.ai_enabled)
        self.assertFalse(self.off.ai_enabled)
        self.assertEqual(self._legacy(self.off)['ai_model'], 'MiniMax-M1')
        # The summary has counts only, never the URL or the key.
        output = '\n'.join(logs.output)
        self.assertIn('access token copied to', output)
        self.assertNotIn(self.DUMMY_KEY, output)
        self.assertNotIn('litellm.dummy.test', output)

    def test_idempotent_and_never_overwrites(self):
        self._set_params(base_url=self.DUMMY_URL, api_key=self.DUMMY_KEY)
        with mute_logger(self.post.__name__):
            self.post.migrate(self.env.cr, '18.0.1.1.0')
        self.env.invalidate_all()
        # An administrator changes one channel afterwards.
        set_legacy_channel_values(self.env.cr, self.off.id, ai_backend_type='n8n',
                                  ai_endpoint_url='https://n8n.test/webhook/x', ai_api_token_secret='dummy-n8n')
        # Parameters re-created (e.g. by hand) are copied only where empty.
        self._set_params(base_url='https://other.test/v1', api_key='dummy-other')
        with mute_logger(self.post.__name__):
            self.post.migrate(self.env.cr, '18.0.1.1.0')
            self.post.migrate(self.env.cr, '18.0.1.1.0')
        off, on = self._legacy(self.off), self._legacy(self.on)
        self.assertEqual(off['ai_backend_type'], 'n8n')
        self.assertEqual(off['ai_endpoint_url'], 'https://n8n.test/webhook/x')
        self.assertFalse(off['key_is_dummy'])
        self.assertEqual(on['ai_endpoint_url'], 'https://litellm.dummy.test/v1')
        self.assertTrue(on['key_is_dummy'])
        self.assertEqual(self._params(), 0)

    def test_without_params_nothing_is_enabled(self):
        """Production: no parameters, AI off everywhere -> nothing changes."""
        self.env.cr.execute("UPDATE im_livechat_channel SET ai_enabled = FALSE")
        self.env.invalidate_all()
        with self.assertLogs(self.post.__name__, level='WARNING') as logs:
            self.post.migrate(self.env.cr, '18.0.1.1.0')
        self.env.invalidate_all()
        for channel in (self.on, self.off):
            values = self._legacy(channel)
            self.assertFalse(channel.ai_enabled)
            self.assertFalse(values['ai_endpoint_url'])
            self.assertFalse(values['has_key'])
            self.assertEqual(values['ai_backend_type'], 'openai')
            self.assertFalse(values['ai_log_payload'])
            self.assertEqual(values['ai_log_retention_days'], 14)
        self.assertIn('0 im_livechat_ai.* system parameter(s) deleted', '\n'.join(logs.output))

    def test_key_without_url_uses_the_1_1_0_default(self):
        self._set_params(api_key=self.DUMMY_KEY)
        with mute_logger(self.post.__name__):
            self.post.migrate(self.env.cr, '18.0.1.1.0')
        self.assertEqual(self._legacy(self.on)['ai_endpoint_url'], self.post.LEGACY_DEFAULT_BASE_URL)
        self.assertTrue(self._legacy(self.on)['key_is_dummy'])

    def test_fresh_install_is_noop(self):
        self._set_params(api_key=self.DUMMY_KEY)
        self.post.migrate(self.env.cr, None)
        self.assertEqual(self._params(), 1)


class TestRequestTimeout(BackendCase):
    """The AI connection's timeout bounds one answer, retries included (10-300 s;
    new connections: LiteLLM 45 s, n8n 120 s; live test: the n8n advisor took
    112 s). Each call reads at most the time left; the connect timeout is 10 s."""

    def _timeout(self, mock_post, channel, response):
        mock_post.return_value = response
        call_backend(channel)
        return mock_post.call_args.kwargs['timeout']

    @patch(POST)
    def test_defaults_per_backend(self, mock_post):
        self.assertEqual(self.channel.sudo().ai_assistant_id.connection_id.timeout_seconds, 45)
        self.assertEqual(self.n8n.sudo().ai_assistant_id.connection_id.timeout_seconds, 120)
        connect, read = self._timeout(mock_post, self.channel, ok_response())
        self.assertEqual(connect, 10)
        self.assertAlmostEqual(read, 45, delta=1)
        connect, read = self._timeout(mock_post, self.n8n, _json_response({'skip': True}))
        self.assertAlmostEqual(read, 120, delta=1)

    @patch(POST)
    def test_connection_value_is_used(self, mock_post):
        set_ai(self.n8n, {'ai_request_timeout': 180})
        set_ai(self.channel, {'ai_request_timeout': 20})
        self.assertAlmostEqual(self._timeout(mock_post, self.n8n, _json_response({'skip': True}))[1], 180, delta=1)
        self.assertAlmostEqual(self._timeout(mock_post, self.channel, ok_response())[1], 20, delta=1)

    @patch(POST)
    def test_out_of_range_stored_value_is_clamped(self, mock_post):
        """A value written around the constraint never reaches requests."""
        connection = self.n8n.sudo().ai_assistant_id.connection_id
        self.env.flush_all()
        self.env.cr.execute("UPDATE im_livechat_ai_connection SET timeout_seconds = 5000 WHERE id = %s",
                            (connection.id,))
        connection.invalidate_recordset(['timeout_seconds'])
        self.assertAlmostEqual(self._timeout(mock_post, self.n8n, _json_response({'skip': True}))[1], 300, delta=1)

    def test_range_constraint(self):
        connection = self.channel.sudo().ai_assistant_id.connection_id
        for value in (10, 112, 300):
            connection.timeout_seconds = value
            connection.flush_recordset()
        for value in (5, 9, 301, -1):
            with self.assertRaises(ValidationError), self.env.cr.savepoint():
                connection.timeout_seconds = value
                connection.flush_recordset()

    def test_manager_cannot_set_it(self):
        """Q12 A in place: the call settings are for system administrators only."""
        connection = self.channel.sudo().ai_assistant_id.connection_id
        with self.assertRaises(AccessError):
            connection.with_user(self.manager).timeout_seconds = 150

    @patch('odoo.addons.im_livechat_ai.models.ai_connection.requests.get')
    @patch(POST)
    def test_connection_test_timeouts_unchanged(self, mock_post, mock_get):
        set_ai(self.channel, {'ai_request_timeout': 250})
        set_ai(self.n8n, {'ai_request_timeout': 250})
        mock_get.return_value = _json_response({'data': [{'id': 'chatgpt-pool/gpt-6-sol'}]})
        self.channel.with_user(self.admin).action_test_ai_connection()
        self.assertEqual(mock_get.call_args.kwargs['timeout'], (10, N8N_TEST_TIMEOUT))
        mock_post.return_value = _json_response({'skip': True})
        self.n8n.with_user(self.admin).action_test_ai_connection()
        self.assertEqual(mock_post.call_args.kwargs['timeout'], (10, N8N_TEST_TIMEOUT))

    def test_job_thresholds_cover_the_longest_run(self):
        from odoo.addons.im_livechat_ai.models import livechat_ai_job as jobs
        longest = (LLM_MAX_RETRIES + 1) * MAX_REQUEST_TIMEOUT + sum(LLM_RETRY_BACKOFF)
        self.assertEqual(jobs.MAX_RUN_SECONDS, longest)
        self.assertGreater(jobs.JOB_MAX_AGE_MINUTES * 60, longest)
        self.assertEqual(MAX_REQUEST_TIMEOUT, 300)


class TestMigration18121(TransactionCase):
    """18.0.1.2.1 pre-migration: the 18.0.1.1.0 settings view is removed before the module loads.

    18.0.1.2.0 dropped the Settings page. Odoo deletes a record whose file is gone only after
    every module has loaded, and it commits module by module, so during `-u` the old view
    (still active, still pointing at the removed livechat_ai_* fields) took part in the
    res.config.settings form of every module loaded after this one. Validating such a view
    (woow_paas_platform on production, 2026-11-02) failed and aborted the whole upgrade.
    """

    XMLID = 'res_config_settings_view_form_livechat_ai'

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.pre = _load_migration('18.0.1.2.1', 'pre-migrate')

    def _legacy_view(self):
        base = self.env.ref('base.res_config_settings_view_form')
        # Inserted with SQL like the 18.0.1.1.0 view: its arch names a field that no longer exists,
        # so the ORM would refuse it.
        self.env.cr.execute(
            "INSERT INTO ir_ui_view (name, model, type, mode, priority, active, inherit_id, arch_db) "
            "VALUES ('res.config.settings.view.form.livechat.ai', 'res.config.settings', 'form', "
            "'extension', 16, true, %s, %s) RETURNING id",
            (base.id, '{"en_US": "<xpath expr=\\"//form\\" position=\\"inside\\">'
                       '<field name=\\"livechat_ai_base_url\\"/></xpath>"}'))
        view_id = self.env.cr.fetchone()[0]
        self.env['ir.model.data'].create({
            'module': 'im_livechat_ai', 'name': self.XMLID, 'model': 'ir.ui.view',
            'res_id': view_id, 'noupdate': False})
        return view_id

    def _exists(self, view_id):
        self.env.flush_all()
        self.env.cr.execute("SELECT count(*) FROM ir_ui_view WHERE id = %s", (view_id,))
        views = self.env.cr.fetchone()[0]
        self.env.cr.execute("SELECT count(*) FROM ir_model_data WHERE module = 'im_livechat_ai' AND name = %s",
                            (self.XMLID,))
        return views, self.env.cr.fetchone()[0]

    def test_legacy_view_breaks_the_settings_form(self):
        """Guard for the scenario itself: with the old view present the combined form is invalid."""
        self._legacy_view()
        self.env.invalidate_all()
        with self.assertRaises(ValidationError):
            self.env.ref('base.res_config_settings_view_form')._check_xml()

    def test_removes_the_view_and_its_xmlid(self):
        view_id = self._legacy_view()
        # SQL again: the ORM would validate the child together with its broken parent.
        self.env.cr.execute(
            "INSERT INTO ir_ui_view (name, model, type, mode, priority, active, inherit_id, arch_db) "
            "VALUES ('child of the legacy view', 'res.config.settings', 'form', 'extension', 16, true, %s, "
            "'{\"en_US\": \"<xpath expr=\\\"//form\\\" position=\\\"inside\\\"/>\"}') RETURNING id",
            (view_id,))
        child_id = self.env.cr.fetchone()[0]
        self.pre.migrate(self.env.cr, '18.0.1.2.0')
        self.env.invalidate_all()
        self.assertEqual(self._exists(view_id), (0, 0))
        self.assertEqual(self._exists(child_id)[0], 0)
        self.env.ref('base.res_config_settings_view_form')._check_xml()

    def test_noop_without_the_view_and_on_fresh_install(self):
        self.pre.migrate(self.env.cr, '18.0.1.2.0')
        self.pre.migrate(self.env.cr, None)
        self.assertEqual(self._exists(0), (0, 0))

    def test_fresh_install_leaves_a_view_alone(self):
        view_id = self._legacy_view()
        self.pre.migrate(self.env.cr, None)
        self.assertEqual(self._exists(view_id), (1, 1))
