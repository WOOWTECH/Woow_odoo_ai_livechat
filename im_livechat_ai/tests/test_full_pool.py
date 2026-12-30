# -*- coding: utf-8 -*-
"""18.0.2.4.3: the operators are notified although the connection pool is full at the commit before it.

The job is done by then, so nothing runs it again: an exception there lost the notification."""

from unittest.mock import patch

from psycopg2.pool import PoolError

from odoo.tests.common import tagged
from odoo.tools.misc import Callbacks

from odoo.addons.im_livechat_ai.models import livechat_ai_job as jobs

from .test_answer_offline import OfflineCase
from .test_handoff import POST, _ok
from .test_runtime_reads import _json


class _FullPool(Callbacks):
    """Post-commit hooks of a process whose pool has no connection left for the bus notification."""
    __slots__ = ['failed']

    def __init__(self):
        super().__init__()
        self.failed = 0

    def run(self):
        if self.data.pop('bus.bus.channels', None):
            self.failed += 1
            raise PoolError('The Connection Pool Is Full')
        self.clear()  # the threads of other jobs are not started here


@tagged('post_install', '-at_install')
class TestNotificationWithFullPool(OfflineCase):

    def _run_full(self, text, online, answer=None):
        with self._online(online), patch(POST, return_value=answer or _ok('好的')):
            self._guest_post(text)
            job = self._jobs()
            cr, hooks = self.env.cr, _FullPool()
            with patch.object(cr, 'postcommit', hooks), patch.object(cr, 'commit', hooks.run), \
                    patch.object(cr, 'rollback'), patch.object(jobs, 'COMMIT_NOTIFY_ATTEMPTS', 2), \
                    patch.object(jobs, 'COMMIT_NOTIFY_WAIT', 0), self.assertLogs(jobs._logger, 'WARNING') as logs:
                job._run_job(commit=True)
        self.assertGreaterEqual(hooks.failed, 2)
        self.assertFalse([line for line in logs.output if 'failed unexpectedly' in line])
        self.assertEqual(len(self._odoobot_chat_messages(self.operator)), 1)
        self.assertEqual(len(self._bot_messages()), 1)
        return job

    def test_keyword_handoff(self):
        job = self._run_full('我要真人客服', online=True)
        self.assertEqual((job.state, job.handoff_source), ('done', 'keyword'))
        self.assertTrue(self.session._ai_waiting_for_human())

    def test_keyword_handoff_while_nobody_is_online(self):
        job = self._run_full('我要真人客服', online=False)
        self.assertEqual((job.state, job.handoff_source, job.alert_sent), ('done', 'keyword', True))

    def test_backend_handoff(self):
        job = self._run_full('我想找你們主管談', online=True, answer=_ok('我請同事協助您。\n[[handoff]]'))
        self.assertEqual((job.state, job.handoff_source), ('done', 'backend'))

    def test_answer_that_failed(self):
        job = self._run_full('請問費用？', online=True, answer=_json({}, status=500))
        self.assertEqual((job.state, job.alert_sent), ('failed', True))
