# -*- coding: utf-8 -*-
"""18.0.2.4.0: the AI receives the visitors while no operator is online."""

import json
from datetime import timedelta
from unittest.mock import patch

from psycopg2.errors import DeadlockDetected

from odoo import fields
from odoo.tests.common import HttpCase, tagged, new_test_user

from odoo.addons.im_livechat_ai.models.discuss_channel import OFFLINE_HANDOFF_SYSTEM_NOTE
from odoo.addons.im_livechat_ai.models.im_livechat_channel import (
    DEFAULT_HANDOFF_MESSAGE, DEFAULT_OFFLINE_HANDOFF_MESSAGE, DEFAULT_WELCOME_MESSAGE, HANDOFF_KEYWORDS_1_1_0,
)
from .common import make_connection, set_ai
from .test_handoff import POST, HandoffCase, _ok

ONLINE = 'odoo.addons.bus.models.res_users.ResUsers._is_user_available'


class OfflineCase(HandoffCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.channel.user_ids = [(6, 0, cls.operator_user.ids)]
        cls.session.channel_member_ids = [(0, 0, {'partner_id': cls.operator.id})]

    def _online(self, online=True):
        return patch(ONLINE, lambda user: online)

    def _vals(self, **kwargs):
        return self.channel._get_livechat_discuss_channel_vals('Visitor', **kwargs)


class TestAnswerOffline(OfflineCase):

    def test_new_conversation_goes_to_an_offline_operator(self):
        with self._online(False):
            self.assertTrue(self.channel._ai_serves_offline())
            self.assertEqual(self._vals()['livechat_operator_id'], self.operator.id)

    def test_previous_operator_is_kept(self):
        other = new_test_user(self.env, login='offline_second', name='第二位', groups='base.group_user')
        self.channel.user_ids += other
        with self._online(False):
            self.assertEqual(self._vals(previous_operator_id=other.partner_id.id)['livechat_operator_id'],
                             other.partner_id.id)

    def test_online_operator_is_unchanged(self):
        with self._online():
            self.assertFalse(self.channel._ai_serves_offline())
            self.assertEqual(self._vals()['livechat_operator_id'], self.operator.id)

    def test_hidden_as_before(self):
        """Switch off, AI off, AI not usable, or no operator at all: Odoo's own behaviour."""
        for prepare in (lambda c: c.write({'ai_answer_offline': False}),
                        lambda c: c.write({'ai_enabled': False}),
                        # as after a problem no form stops (the key removed in SQL, a neutralized copy)
                        lambda c: self.env.cr.execute("UPDATE im_livechat_ai_connection SET active = FALSE"),
                        lambda c: c.write({'user_ids': [(5,)]})):
            with self.env.cr.savepoint() as savepoint, self._online(False):
                self.env.flush_all()
                prepare(self.channel)
                self.env.flush_all()
                self.env.invalidate_all()
                self.assertFalse(self.channel._ai_serves_offline())
                self.assertFalse(self._vals())
                self.assertFalse(self.channel.get_livechat_info()['available'])
                savepoint.rollback()
                self.env.invalidate_all()

    def test_widget_is_loaded(self):
        with self._online(False):
            info = self.channel.get_livechat_info()
        self.assertTrue(info['available'])
        self.assertEqual(info['options']['channel_id'], self.channel.id)
        self.assertTrue(info['options']['default_username'])

    def test_chatbot_script_still_finds_nobody(self):
        with self._online(False):
            self.assertFalse(self.channel._get_operator())

    def test_keyword_asks_for_contact_details(self):
        with self._online(False), patch(POST, return_value=_ok('可以，請問公司名稱？')) as post:
            self._guest_post('我要真人客服')
            job = self._jobs()
            self.assertEqual(job.kind, 'handoff')
            job._run_job(commit=False)
            self.assertFalse(post.called)
            self.assertIn(self.channel._ai_offline_handoff_message_text(self.session._ai_visitor_own_lang()),
                          self._bot_messages()[-1].body.replace('<br>', '\n'))
            self.assertFalse(self.session._ai_is_paused())
            self.assertEqual(job.handoff_source, 'keyword')
            told = self._odoobot_chat_messages(self.operator)
            self.assertEqual(len(told), 1)
            # the visitor goes on: the AI answers at once
            self._guest_post('王小明 0912345678')
            self._jobs()[-1]._run_job(commit=False)
            self.assertTrue(post.called)
            self.assertIn('請問公司名稱', self._bot_messages()[-1].body)
            # asked again: the message again, no second notification
            self._guest_post('真人客服')
            self._jobs()[-1]._run_job(commit=False)
            self.assertEqual(self._jobs()[-1].state, 'done')
            self.assertEqual(self._odoobot_chat_messages(self.operator), told)

    def _system(self, post):
        return json.loads(post.call_args.kwargs['data'])['messages'][0]['content']

    def test_contact_details_left_after_the_notice(self):
        """stg, 2027-01-01: asked for a phone number, the visitor wrote it and the bot answered that it could not
        write it down. The backend is told what happened, until an operator answers."""
        with patch(POST, return_value=_ok('好的')) as post:
            with self._online(False):
                self._guest_post('請問費用？')
                self._jobs()[-1]._run_job(commit=False)
                self.assertNotIn(OFFLINE_HANDOFF_SYSTEM_NOTE, self._system(post), 'nobody was asked for yet')
                self._guest_post('我要真人客服')
                self._jobs()[-1]._run_job(commit=False)
                for text in ('我的電話是0912345678', '那營業時間呢？'):
                    self._guest_post(text)
                    self._jobs()[-1]._run_job(commit=False)
                    self.assertEqual(self._system(post).count(OFFLINE_HANDOFF_SYSTEM_NOTE), 1, text)
            self._post('您好，我是客服', self.operator)
            self.session.sudo().write({'ai_paused_until': False, 'ai_pause_reason': False})
            self._guest_post('謝謝，再問一題')
            self._jobs()[-1]._run_job(commit=False)
            self.assertNotIn(OFFLINE_HANDOFF_SYSTEM_NOTE, self._system(post), 'an operator answered')

    def test_contact_details_after_the_backend_decided(self):
        with self._online(False), patch(POST, return_value=_ok('我請同事協助您。\n[[handoff]]')) as post:
            self._guest_post('我想找你們主管談')
            self._jobs()[-1]._run_job(commit=False)
            post.return_value = _ok('好的')
            self._guest_post('0912345678')
            self._jobs()[-1]._run_job(commit=False)
            self.assertIn(OFFLINE_HANDOFF_SYSTEM_NOTE, self._system(post))

    def test_no_contact_note_when_an_operator_is_online(self):
        with self._online(), patch(POST, return_value=_ok('好的')) as post:
            self._guest_post('我要真人客服')
            self._jobs()[-1]._run_job(commit=False)
            self.session.sudo().write({'ai_paused_until': False, 'ai_pause_reason': False})
            self._guest_post('0912345678')
            self._jobs()[-1]._run_job(commit=False)
            self.assertNotIn(OFFLINE_HANDOFF_SYSTEM_NOTE, self._system(post))

    def test_later_message_does_not_drop_the_handoff(self):
        """Question, request for a human and phone number arrive together: all three are dealt with."""
        with self._online(False), patch(POST, return_value=_ok('好的')):
            self._guest_post('請問費用？')
            self._guest_post('我要真人客服')
            self._guest_post('王小明 0912345678')
            question, handoff, phone = self._jobs()
            self.assertEqual(handoff.kind, 'handoff')
            self.assertEqual(self.Job._next_pending_job_id(self.session.id), handoff.id)
            # the newest reply runs first (its thread got the session lock)
            phone._run_job(commit=False)
            self.assertEqual(question.state, 'skipped')
            self.assertEqual(handoff.state, 'pending')
            handoff._run_job(commit=False)
        self.assertEqual(handoff.state, 'done')
        self.assertEqual(len(self._odoobot_chat_messages(self.operator)), 1)

    def test_question_before_the_request_is_answered(self):
        with self._online(False), patch(POST, return_value=_ok('月費另計')):
            self._guest_post('請問費用？')
            self._guest_post('我要真人客服')
            question, handoff = self._jobs()
            question._run_job(commit=False)
            self.assertEqual((question.state, handoff.state), ('done', 'pending'))

    def test_every_operator_is_told_and_can_open_it(self):
        second = new_test_user(self.env, login='offline_told', name='第二位',
                               groups='base.group_user,im_livechat.im_livechat_group_user')
        share = self.portal_user
        self.channel.user_ids += second + share
        # as in a real session: the visitor is a member before any operator joins
        guest = self.env['mail.guest'].create({'name': 'Website Visitor'})
        self.session.channel_member_ids = [(0, 0, {'guest_id': guest.id})]
        with self._online(False):
            self.assertFalse(self.env['discuss.channel'].with_user(second).search([('id', '=', self.session.id)]))
            self._guest_post('我要真人客服')
            self._jobs()._run_job(commit=False)
        for partner in self.operator + second.partner_id:
            self.assertEqual(len(self._odoobot_chat_messages(partner)), 1)
        self.assertTrue(self.env['discuss.channel'].with_user(second).search([('id', '=', self.session.id)]))
        self.assertNotIn(share.partner_id, self.session.channel_member_ids.partner_id)
        self.assertEqual(self.session.livechat_operator_id, self.operator)
        # any of them takes over
        self._post('我是第二位', second.partner_id)
        self.assertTrue(self.session._ai_is_paused())

    def _two_operators(self):
        """The assigned operator has the higher id, so the assigned one first and the ids disagree."""
        first = new_test_user(self.env, login='notify_first', name='甲', groups='base.group_user')
        assigned = new_test_user(self.env, login='notify_assigned', name='乙', groups='base.group_user')
        self.channel.user_ids = [(6, 0, (first + assigned).ids)]
        self.session.livechat_operator_id = assigned.partner_id
        return first.partner_id, assigned.partner_id

    def test_operators_are_told_in_the_same_order(self):
        """Two visitors of different operators ask at the same moment: the jobs lock the chats in one order."""
        first, assigned = self._two_operators()
        self.assertLess(first.id, assigned.id)
        order = []
        Channel = self.env.registry['discuss.channel']
        channel_get = Channel.channel_get

        def spy(records, partners_to, pin=True, force_open=False):
            order.append(partners_to[0])
            return channel_get(records, partners_to, pin=pin, force_open=force_open)
        with self._online(False), patch.object(Channel, 'channel_get', spy):
            self._guest_post('我要真人客服')
            self._jobs()._run_job(commit=False)
        # the operators have joined the conversation by now; the assigned one is the first of the recipients
        recipients = self.Job._ai_recipients(self.session, self.channel)
        self.assertEqual(recipients[0], assigned)
        self.assertLessEqual((first + assigned), recipients)
        self.assertEqual(order, sorted(recipients.ids))

    def test_notification_is_sent_again_after_a_deadlock(self):
        """The job is already committed as done: nothing else would send the notification."""
        first, assigned = self._two_operators()
        with self._online(False):
            self._guest_post('我要真人客服')
            job = self._jobs()
            Job = self.env.registry['im_livechat.ai.job']
            notify, calls = Job._ai_notify, []

            def deadlock_once(records, *args, **kwargs):
                calls.append(1)
                if len(calls) == 1:
                    raise DeadlockDetected()
                return notify(records, *args, **kwargs)
            with patch.object(Job, '_ai_notify', deadlock_once), patch.object(self.env.cr, 'rollback') as rollback, \
                    patch('odoo.addons.im_livechat_ai.models.livechat_ai_job.time.sleep'):
                job._run_job(commit=False)
        self.assertEqual((len(calls), rollback.call_count, job.state), (2, 1, 'done'))
        for partner in first + assigned:
            self.assertEqual(len(self._odoobot_chat_messages(partner)), 1)

    def test_operator_who_replied_first_is_not_followed_by_the_handoff_message(self):
        """The request waits behind an earlier answer and an operator replies meanwhile: the visitor is not told
        afterwards that the team was notified, the operators are notified all the same."""
        for online in (False, True):
            with self.subTest(online=online), self.env.cr.savepoint() as savepoint:
                second = self._second_operator()
                with self._online(online):
                    self._guest_post('我要真人客服')
                    job = self._jobs()[-1]
                    self._post('您好，我是真人客服', second.partner_id)
                    before = self._bot_messages()
                    job._run_job(commit=False)
                self.assertEqual((job.kind, job.state, job.handoff_source), ('handoff', 'done', 'keyword'))
                self.assertEqual(self._bot_messages(), before)
                self.assertIn('already replied', job.error)
                self.assertTrue(self.session._ai_operator_took_over())
                told = self._odoobot_chat_messages(self.operator)
                self.assertEqual(len(told), 1)
                self.assertIn('already replied', told.body)
                self.assertNotIn('take over', told.body)
                savepoint.rollback()
                self.env.invalidate_all()

    def test_handoff_message_again_after_the_operator_pause(self):
        """An operator's reply of an earlier, ended pause does not silence a new request."""
        with self._online():
            self._post('您好，我是真人客服', self.operator)
            self.session.ai_paused_until = fields.Datetime.now() - timedelta(minutes=1)
            self._guest_post('我要真人客服')
            job = self._jobs()[-1]
            job._run_job(commit=False)
        self.assertEqual((job.state, job.error), ('done', False))
        self.assertTrue(job.reply_message_id)
        self.assertTrue(self.session._ai_waiting_for_human())
        self.assertIn('take over soon', self._odoobot_chat_messages(self.operator).body)

    def test_operator_who_replies_before_the_notification(self):
        """The reply comes after the handoff was committed, before the operators are notified, for every kind."""
        take_over = type(self.Job)._notify_handoff

        def notify(job, build, commit_step):
            self._post('您好，我是真人客服', self.operator)
            return take_over(job, build, commit_step)

        for online, text in ((True, '我要真人客服'), (False, '我要真人客服'), (True, '我想找你們主管談')):
            with self.subTest(online=online, text=text), self.env.cr.savepoint() as savepoint:
                with self._online(online), patch.object(type(self.Job), '_notify_handoff', notify), \
                        patch(POST, return_value=_ok('我請同事協助您。\n[[handoff]]')):
                    self._guest_post(text)
                    self._jobs()._run_job(commit=False)
                told = self._odoobot_chat_messages(self.operator)
                self.assertEqual(len(told), 1)
                self.assertIn('already replied', told.body)
                savepoint.rollback()
                self.env.invalidate_all()

    def test_operator_replied_text_is_translated(self):
        self.env['res.lang']._activate_lang('zh_TW')
        self.env['ir.module.module'].search([('name', '=', 'im_livechat_ai')])._update_translations('zh_TW')
        self.operator_user.lang = 'zh_TW'
        with self._online():
            self._guest_post('我要真人客服')
            self._post('您好，我是真人客服', self.operator)
            self._jobs()._run_job(commit=False)
        self.assertIn('已經有客服回覆', self._odoobot_chat_messages(self.operator).body)

    def test_repeated_requests_are_announced_again_after_the_wait(self):
        with self._online(False):
            for minutes, count in ((0, 1), (6, 1), (12, 2)):
                self._jobs().write({'finished_at': fields.Datetime.now() - timedelta(minutes=6)})
                if minutes == 12:
                    self._jobs()[0].finished_at = fields.Datetime.now() - timedelta(minutes=12)
                self._guest_post('真人客服')
                self._jobs()[-1]._run_job(commit=False)
                self.assertEqual(len(self._odoobot_chat_messages(self.operator)), count)

    def test_operator_comes_online_before_the_job_runs(self):
        with self._online(False):
            self._guest_post('我要真人客服')
            self._guest_post('王小明 0912345678')
        self.assertFalse(self.session._ai_is_paused())
        handoff, phone = self._jobs()
        with self._online():
            handoff._run_job(commit=False)
        self.assertTrue(self.session._ai_is_paused())
        # what was written after the request is answered when the wait ends, not dropped
        self.assertEqual((phone.state, phone.deferred, phone.run_after),
                         ('pending', True, self.session.ai_paused_until))

    def _second_operator(self):
        """A second operator of the channel, not in the conversation (which has a visitor, as in a real one)."""
        second = new_test_user(self.env, login='offline_told', name='第二位',
                               groups='base.group_user,im_livechat.im_livechat_group_user')
        self.channel.user_ids += second
        guest = self.env['mail.guest'].create({'name': 'Website Visitor'})
        self.session.channel_member_ids = [(0, 0, {'guest_id': guest.id})]
        return second

    def _only_online(self, users):
        return patch(ONLINE, lambda user: user in users)

    def _assert_told(self, user, told=True):
        self.assertEqual(len(self._odoobot_chat_messages(user.partner_id)), int(told))
        self.assertEqual(bool(self.env['discuss.channel'].with_user(user).search([('id', '=', self.session.id)])), told)

    def test_the_operator_online_is_told_when_the_assigned_one_is_away(self):
        second = self._second_operator()
        with self._only_online(second):
            self._guest_post('我要真人客服')
            self._jobs()._run_job(commit=False)
        self.assertTrue(self.session._ai_waiting_for_human())
        self._assert_told(second)

    def test_the_operator_who_comes_online_is_told(self):
        second = self._second_operator()
        with self._online(False):
            self._guest_post('我要真人客服')
        with self._only_online(second):
            self._jobs()._run_job(commit=False)
        self.assertTrue(self.session._ai_waiting_for_human())
        self._assert_told(second)

    def test_backend_handoff_tells_the_operator_online(self):
        second = self._second_operator()
        with self._only_online(second), patch(POST, return_value=_ok('我請同事協助您。\n[[handoff]]')):
            self._guest_post('我想找你們主管談')
            self._jobs()._run_job(commit=False)
        self.assertTrue(self.session._ai_waiting_for_human())
        self._assert_told(second)

    def test_assigned_operator_online_keeps_the_others_out(self):
        second = self._second_operator()
        with self._online():
            self._guest_post('我要真人客服')
            self._jobs()._run_job(commit=False)
        self._assert_told(second, told=False)
        self.assertEqual(len(self._odoobot_chat_messages(self.operator)), 1)

    def test_question_waiting_behind_the_request_is_answered(self):
        """The handoff goes first (another job was running): the question before it is not covered by it."""
        with self._online(False), patch(POST, return_value=_ok('月費另計')):
            self._guest_post('請問費用？')
            self._guest_post('我要真人客服')
            question, handoff = self._jobs()
            handoff._run_job(commit=False)
            self.assertEqual((question.state, handoff.state), ('pending', 'done'))
            question._run_job(commit=False)
        self.assertEqual(question.state, 'done')

    def test_contact_request_is_not_repeated_after_a_backend_text(self):
        with self._online(False), patch(POST, return_value=_ok('我請同事協助您。\n[[handoff]]')):
            self._guest_post('我要真人客服')
            self._jobs()._run_job(commit=False)
            self._guest_post('我是王小明，請主管找我')
            self._jobs()[-1]._run_job(commit=False)
        bodies = self._bot_messages().mapped('body')
        self.assertEqual(len(bodies), 2)
        self.assertIn('我請同事協助您', bodies[-1])
        self.assertEqual(len(self._odoobot_chat_messages(self.operator)), 1)

    def test_operator_trying_the_chat_gets_another_operator(self):
        other = new_test_user(self.env, login='offline_other', name='另一位', groups='base.group_user')
        with self._online(False):
            self.assertEqual(self._vals(user_id=self.operator_user.id)['livechat_operator_id'], self.operator.id)
            self.channel.user_ids += other
            self.assertEqual(self._vals(user_id=self.operator_user.id)['livechat_operator_id'], other.partner_id.id)

    def test_unknown_visitor_language_sends_the_stored_text(self):
        """A LINE customer has no language in Odoo; the operator's (English) one is not used."""
        self.env['res.lang']._activate_lang('zh_TW')
        self.env['ir.module.module'].search([('name', '=', 'im_livechat_ai')])._update_translations('zh_TW')
        self.env.company.partner_id.lang = 'zh_TW'
        self.operator_user.lang = 'en_US'
        chinese = self.channel._ai_handoff_message_text('zh_TW')
        self.assertNotEqual(chinese, DEFAULT_HANDOFF_MESSAGE)
        self.channel.ai_handoff_message = chinese
        guest = self.env['mail.guest'].create({'name': 'LINE customer', 'lang': False})
        self.session.channel_member_ids = [(0, 0, {'guest_id': guest.id})]
        self.assertEqual(self.session._ai_visitor_own_lang(), '')
        self.assertEqual(self.channel._ai_handoff_message_text(self.session._ai_visitor_own_lang()), chinese)
        self.channel.ai_offline_handoff_message = False
        self.assertEqual(self.channel._ai_offline_handoff_message_text(''),
                         self.channel._ai_offline_handoff_message_text('zh_TW'))
        self.assertIn('真人客服', self.channel._ai_offline_handoff_message_text(''))
        # the English default nobody changed is not what a Chinese site's customer should get
        self.channel.ai_handoff_message = DEFAULT_HANDOFF_MESSAGE
        self.assertEqual(self.channel._ai_handoff_message_text(''), chinese)
        guest.lang = 'en_US'
        self.assertEqual(self.channel._ai_handoff_message_text(self.session._ai_visitor_own_lang()),
                         DEFAULT_HANDOFF_MESSAGE)

    def test_backend_handoff_offline(self):
        with self._online(False), patch(POST, return_value=_ok('我請同事協助您。\n[[handoff]]')):
            self._guest_post('我想找你們主管談')
            job = self._jobs()
            job._run_job(commit=False)
        bodies = self._bot_messages().mapped('body')
        self.assertEqual(len(bodies), 2)
        self.assertIn('我請同事協助您', bodies[0])
        self.assertFalse(self.session._ai_is_paused())
        self.assertEqual(job.handoff_source, 'backend')
        self.assertEqual(len(self._odoobot_chat_messages(self.operator)), 1)

    def test_keyword_online_waits_as_before(self):
        with self._online():
            self._guest_post('我要真人客服')
            self._jobs()._run_job(commit=False)
        self.assertTrue(self.session._ai_is_paused())
        text = self.channel._ai_handoff_message_text(self.session._ai_visitor_own_lang())
        self.assertIn(text, self._bot_messages()[-1].body)

    def test_switch_off_waits_as_before(self):
        self.channel.ai_answer_offline = False
        with self._online(False):
            self._guest_post('我要真人客服')
        self.assertTrue(self.session._ai_is_paused())

    def test_bot_api_has_built_in_keywords(self):
        self.channel.ai_handoff_keywords = False
        self.assertFalse(self.channel._ai_is_handoff_request('我要找真人'))
        self.channel.ai_enabled = False
        self.channel.ai_assistant_id.connection_id = make_connection(self.env, name='Bot', backend_type='bot_api')
        self.assertTrue(self.channel._ai_is_handoff_request('我要找真人'))
        self.assertEqual(len(self.channel._ai_handoff_keyword_list()), len(HANDOFF_KEYWORDS_1_1_0.split(',')))
        self.channel.ai_handoff_keywords = '主管'
        self.assertFalse(self.channel._ai_is_handoff_request('我要找真人'))

    def test_default_texts_follow_the_language(self):
        self.env['res.lang']._activate_lang('zh_TW')
        self.env['ir.module.module'].search([('name', '=', 'im_livechat_ai')])._update_translations('zh_TW')
        self.env.company.partner_id.lang = 'zh_TW'
        self.channel.write({'ai_welcome_message': DEFAULT_WELCOME_MESSAGE,
                            'ai_handoff_message': DEFAULT_HANDOFF_MESSAGE,
                            'ai_offline_handoff_message': 'Own text'})
        self.assertIn('找真人', self.channel.with_context(lang='zh_TW')._get_channel_infos()['default_message'])
        self.assertIn('客服', self.channel._ai_handoff_message_text('zh_TW'))
        self.assertEqual(self.channel._ai_offline_handoff_message_text('zh_TW'), 'Own text')
        self.env['im_livechat.channel']._ai_localize_default_texts()
        self.assertIn('找真人', self.channel.ai_welcome_message)
        self.assertEqual(self.channel.ai_offline_handoff_message, 'Own text')
        self.assertEqual(self.channel._ai_handoff_message_text('en_US'), DEFAULT_HANDOFF_MESSAGE)
        self.channel.ai_offline_handoff_message = False
        self.assertEqual(self.channel._ai_offline_handoff_message_text('en_US'), DEFAULT_OFFLINE_HANDOFF_MESSAGE)


@tagged('post_install', '-at_install')
class TestAnswerOfflineHttp(HttpCase):

    def test_button_and_conversation(self):
        operator = new_test_user(self.env, login='offline_http', groups='base.group_user')
        channel = self.env['im_livechat.channel'].create({'name': 'Offline HTTP', 'user_ids': [(6, 0, operator.ids)]})
        init = lambda: self.make_jsonrpc_request('/im_livechat/init', {'channel_id': channel.id})  # noqa: E731
        self.assertFalse(init()['available_for_me'])
        set_ai(channel, {'ai_backend_type': 'openai', 'ai_endpoint_url': 'https://litellm.test/v1',
                         'ai_api_token': 'dummy', 'ai_model': 'm'})
        channel.ai_enabled = True
        self.assertTrue(init()['available_for_me'])
        session = self.make_jsonrpc_request('/im_livechat/get_session', {
            'channel_id': channel.id, 'anonymous_name': 'Visitor'})
        self.assertEqual(session['discuss.channel'][0]['operator']['id'], operator.partner_id.id)
        rule = self.env['im_livechat.channel.rule'].create({
            'channel_id': channel.id, 'action': 'hide_button', 'regex_url': '/'})
        self.assertFalse(self.make_jsonrpc_request(
            '/im_livechat/init', {'channel_id': channel.id}, headers={'Referer': self.base_url() + '/'},
        )['available_for_me'])
        rule.unlink()
