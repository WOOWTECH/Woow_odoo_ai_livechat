# -*- coding: utf-8 -*-
"""A request for a human (keyword) while the answer to the same visitor's earlier question is still being written.

The handoff runs beside the reply: it does not get the session lock (another thread holds it) and must not touch the
reply jobs. One test transaction cannot hold a lock against itself, so the session lock is reported as taken."""

from contextlib import closing
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.sql_db import db_connect
from odoo.tests.common import tagged

from odoo.addons.im_livechat_ai.models.livechat_ai_job import (
    HANDOFF_LOCK_NAMESPACE, LOCK_NAMESPACE, STALE_RUNNING_SECONDS,
)

from .test_answer_offline import OfflineCase
from .test_handoff import POST, _ok


@tagged('post_install', '-at_install')
class TestHandoffBesideReply(OfflineCase):

    def _run_beside(self, job):
        """Run `job` as another thread would while a reply holds the session lock."""
        with patch.object(type(self.Job), '_try_lock_session', lambda model, session_id: False):
            return job._run_job(commit=False)

    def _ask(self, during, answer='月費另計'):
        """The visitor asks a question; during() happens while the backend is answering it."""
        def post(*args, **kwargs):
            during()
            return _ok(answer)
        self._guest_post('請問費用？')
        question = self._jobs()
        with patch(POST, side_effect=post) as mock_post:
            question._run_job(commit=False)
        self.assertEqual(mock_post.call_count, 1)
        return question

    def _human(self):
        self._guest_post('我要真人客服')
        handoff = self._jobs().filtered(lambda job: job.kind == 'handoff')[-1]
        self.assertEqual(self._run_beside(handoff), (self.session.id, True))
        self.assertEqual(handoff.state, 'done')
        self.assertEqual(len(self._bot_messages()), 1)
        self.assertEqual(len(self._odoobot_chat_messages(self.operator)), 1)
        # the question is the other thread's: untouched
        self.assertEqual(self._jobs()[0].state, 'running')

    def test_operator_online(self):
        """The visitor and the operator are told at once; the late answer is dropped."""
        with self._online():
            question = self._ask(self._human)
        self.assertEqual(question.state, 'skipped')
        self.assertEqual(len(self._bot_messages()), 1)
        self.assertEqual(len(self._odoobot_chat_messages(self.operator)), 1)
        self.assertTrue(self.session._ai_waiting_for_human())

    def test_nobody_online(self):
        """No wait: the answer comes after the request for contact details."""
        with self._online(False):
            question = self._ask(self._human)
        self.assertEqual(question.state, 'done')
        self.assertEqual(len(self._bot_messages()), 2)
        self.assertIn('月費另計', self._bot_messages()[-1].body)
        self.assertEqual(len(self._odoobot_chat_messages(self.operator)), 1)

    def test_operator_replies_before_the_late_answer(self):
        for online in (True, False):
            with self.subTest(online=online), self.env.cr.savepoint() as savepoint, self._online(online):
                def human_then_operator():
                    self._human()
                    self._post('您好，我是客服', self.operator)
                question = self._ask(human_then_operator)
                self.assertEqual(question.state, 'skipped')
                self.assertEqual(len(self._bot_messages()), 1)
                savepoint.rollback()
                self.env.invalidate_all()

    def test_late_answer_hands_over_too(self):
        """The backend asks for a human as well: no second message, no second notification."""
        with self._online(False):
            question = self._ask(self._human, answer='[[handoff]]')
        self.assertEqual((question.state, question.handoff_source), ('done', 'backend'))
        self.assertEqual(len(self._bot_messages()), 1)
        self.assertEqual(len(self._odoobot_chat_messages(self.operator)), 1)

    def _late(self, older=False):
        """(request by keyword, question): both written while nobody is online, neither has run yet."""
        with self._online(False):
            for text in ('請問費用？', '我要真人客服') if older else ('我要真人客服', '請問費用？'):
                self._guest_post(text)
        jobs = self._jobs()
        handoff = jobs.filtered(lambda job: job.kind == 'handoff')
        return handoff, jobs - handoff

    def _assert_handed_over_once(self, handoff, question, online, text):
        self.assertEqual((question.state, question.handoff_source, handoff.state), ('done', 'backend', 'skipped'))
        # the fixed message once: after the backend's own text while nobody is online, instead of it otherwise
        self.assertEqual(len(self._bot_messages()), 2 if text and not online else 1)
        self.assertEqual(len(self._odoobot_chat_messages(self.operator)), 1)

    def test_late_handoff_meets_an_answer_that_hands_over(self):
        """The request starts late, while the answer to a newer question, [[handoff]] itself, is being posted: it
        claims its job and waits for the session row; the answer marks it as skipped (or its claim overwrites that)."""
        JobModel = type(self.Job)
        real_lock, real_try = JobModel._lock_session_row, JobModel._try_lock_session
        for online, text, claimed_after in ((False, '', False), (False, '我請同事協助', False), (True, '', False),
                                            (True, '我請同事協助', False), (False, '', True), (True, '', True)):
            with self.subTest(online=online, text=text, claimed_after=claimed_after), \
                    self.env.cr.savepoint() as savepoint:
                handoff, question = self._late()
                waited = []

                def lock(job):
                    if job == handoff and not waited:
                        waited.append(handoff.state)
                        with patch.object(JobModel, '_try_lock_session', real_try):
                            question._run_job(commit=False)
                        self.assertEqual(handoff.state, 'skipped')
                        if claimed_after:
                            handoff.write({'state': 'running'})
                            self.env.flush_all()
                    return real_lock(job)
                with self._online(online), patch(POST, return_value=_ok(text + '[[handoff]]')), \
                        patch.object(JobModel, '_lock_session_row', lock):
                    self._run_beside(handoff)
                self.assertEqual(waited, ['running'])
                self._assert_handed_over_once(handoff, question, online, text)
                savepoint.rollback()
                self.env.invalidate_all()

    def test_handoff_after_the_older_answer_handed_over(self):
        """The answer to the question before the request, [[handoff]] itself, is posted just before the handoff runs."""
        for online in (False, True):
            with self.subTest(online=online), self.env.cr.savepoint() as savepoint:
                handoff, question = self._late(older=True)
                with self._online(online), patch(POST, return_value=_ok('[[handoff]]')):
                    question._run_job(commit=False)
                    self.assertEqual(handoff.state, 'pending')
                    handoff._run_job(commit=False)
                self._assert_handed_over_once(handoff, question, online, '')
                savepoint.rollback()
                self.env.invalidate_all()

    def test_late_handoff_done_before_the_newer_answer(self):
        """The other way round: the visitor has the message already, whether the handoff ran before the question went
        to the backend or meanwhile. A request written after that is a new one."""
        for before in (True, False):
            with self.subTest(before=before), self.env.cr.savepoint() as savepoint:
                self._done_before_the_answer(before)
                savepoint.rollback()
                self.env.invalidate_all()

    def _done_before_the_answer(self, before):
        with self._online(False):
            handoff, question = self._late()

            def run_handoff(*args, **kwargs):
                if not before:
                    self._run_beside(handoff)
                return _ok('[[handoff]]')
            if before:
                self._run_beside(handoff)
            with patch(POST, side_effect=run_handoff):
                question._run_job(commit=False)
            self.assertEqual((handoff.state, question.state), ('done', 'done'))
            self.assertEqual(len(self._bot_messages()), 1)
            self._guest_post('真人客服')
            again = self._jobs()[-1]
            again._run_job(commit=False)
        self.assertEqual((again.kind, again.state), ('handoff', 'done'))
        self.assertEqual(len(self._bot_messages()), 2)
        self.assertEqual(len(self._odoobot_chat_messages(self.operator)), 1)

    def test_operator_reply_seen_while_waiting_for_the_row(self):
        """The reason of the pause is read again under the row lock: an operator's reply committed meanwhile closes
        the question instead of putting it off."""
        handoff, question = self._late()
        handoff._finish('done', False)
        self.session._ai_pause(minutes=10, reason='handoff')
        self.env.flush_all()
        JobModel = type(self.Job)
        real_lock = JobModel._lock_session_row

        def lock(job):  # another transaction: past the ORM cache
            self.env.cr.execute("UPDATE discuss_channel SET ai_pause_reason = 'operator' WHERE id = %s",
                                (self.session.id,))
            return real_lock(job)
        with patch.object(JobModel, '_lock_session_row', lock), patch(POST) as mock_post:
            question._run_job(commit=False)
        mock_post.assert_not_called()
        self.assertEqual((question.state, question.deferred), ('skipped', False))

    def test_message_after_the_request_waits(self):
        """Nobody was online at the request, somebody is when it runs: what the visitor wrote after it is answered
        when the wait ends, whether its job had not started or was already with the backend."""
        for running in (False, True):
            with self.subTest(running=running), self.env.cr.savepoint() as savepoint:
                with self._online(False):
                    self._guest_post('我要真人客服')
                    self._guest_post('請問費用？')
                handoff, question = self._jobs()

                def run_handoff(*args, **kwargs):
                    with self._online():
                        self._run_beside(handoff)
                    return _ok('月費另計')
                with patch(POST, side_effect=run_handoff) as mock_post, self._online():
                    if not running:
                        run_handoff()
                        self.assertEqual((question.state, question.deferred), ('pending', False))
                    question._run_job(commit=False)
                    self.assertEqual(mock_post.call_count, int(running))
                until = self.session.ai_paused_until
                self.assertEqual((question.state, question.deferred, question.run_after), ('pending', True, until))
                self.assertEqual(len(self._bot_messages()), 1)
                self.session.ai_paused_until = question.run_after = fields.Datetime.now() - timedelta(seconds=1)
                with patch(POST, return_value=_ok('月費另計')), self._online():
                    self.Job._cron_recover_jobs(commit=False)
                self.assertEqual(question.state, 'done')
                self.assertIn('月費另計', self._bot_messages()[-1].body)
                savepoint.rollback()
                self.env.invalidate_all()

    def test_locks_and_recovery(self):
        """Real locks of another connection: one handoff at a time; a lost handoff is run again beside the reply,
        the reply itself is left alone, and a live handoff is not started twice."""
        with self._online(False):
            self._guest_post('請問費用？')
            self._guest_post('我要真人客服')
            question, handoff = self._jobs()
            (question | handoff).write({
                'state': 'running', 'attempts': 1,
                'started_at': fields.Datetime.now() - timedelta(seconds=STALE_RUNNING_SECONDS + 5),
            })
            with closing(db_connect(self.env.cr.dbname).cursor()) as other, patch(POST) as mock_post:
                for namespace in (LOCK_NAMESPACE, HANDOFF_LOCK_NAMESPACE):
                    other.execute("SELECT pg_advisory_lock(%s, %s)", (namespace, self.session.id))
                try:
                    self.assertEqual(self.Job._cron_recover_jobs(commit=False), 0)
                    self.assertEqual(handoff._run_job(commit=False), (self.session.id, False))
                    other.execute("SELECT pg_advisory_unlock(%s, %s)", (HANDOFF_LOCK_NAMESPACE, self.session.id))
                    self.assertEqual(self.Job._cron_recover_jobs(commit=False), 1)
                    self.assertFalse(self.Job._session_lock_held(self.session.id, HANDOFF_LOCK_NAMESPACE))
                finally:
                    other.execute("SELECT pg_advisory_unlock_all()")
                mock_post.assert_not_called()
        self.assertEqual((question.state, question.attempts), ('running', 1))
        self.assertEqual((handoff.state, handoff.attempts), ('done', 2))
        self.assertEqual(len(self._odoobot_chat_messages(self.operator)), 1)
