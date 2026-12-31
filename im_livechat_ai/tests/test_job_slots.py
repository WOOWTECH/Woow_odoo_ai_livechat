# -*- coding: utf-8 -*-
"""18.0.2.4.3: how the job slots of a process are divided, and a commit while the connection pool is full.

No database is used (BaseCase)."""

import logging
import threading
from unittest.mock import MagicMock, patch

from psycopg2.pool import PoolError

from odoo.tests.common import BaseCase
from odoo.tools import config

from odoo.addons.im_livechat_ai.models import livechat_ai_job as jobs

A, B, C = ('db', 1), ('db', 2), ('db', 3)


class TestSlotLimits(BaseCase):

    def setUp(self):
        super().setUp()
        jobs._reset_job_slots()
        self.addCleanup(jobs._reset_job_slots)

    def _pool(self, pool, cron=2, workers=5):
        jobs._reset_job_slots()
        return patch.dict(config.options, {'db_maxconn': pool, 'max_cron_threads': cron, 'workers': workers})

    def _free(self, connection=None):
        try:
            with jobs._job_slot(0.02, connection):
                return True
        except jobs._NoJobSlot:
            return False

    def test_limits(self):
        for pool, cron, workers, limits in (
            (8, 2, 5, (4, 3, 2)),      # a tenant site: the handoff slot is a fourth one, half of the pool
            (12, 2, 5, (6, 5, 4)),
            (64, 2, 5, (32, 31, 30)),
            (6, 2, 5, (3, 2, 2)),      # two reply slots: not divided by connection
            (8, 2, 0, (3, 2, 2)),      # threaded server: the cron threads use the same pool
            (4, 0, 5, (2, 1, 1)),
            (2, 0, 5, (1, 1, 1)),      # one slot: shared by everything
            (1, 0, 0, (1, 1, 1)),
        ):
            with self._pool(pool, cron, workers):
                self.assertEqual(jobs.slot_limits(), limits, (pool, cron, workers))
                self.assertLessEqual(limits[0], max(1, pool // 2), 'never more than half of the pool')

    def test_two_slow_connections_leave_the_handoff_slot(self):
        with self._pool(8):
            with jobs._job_slot(1, A), jobs._job_slot(1, A):
                self.assertFalse(self._free(A), 'one connection leaves a reply slot')
                self.assertTrue(self._free(B))
                with jobs._job_slot(1, B):
                    self.assertFalse(self._free(B))
                    self.assertFalse(self._free(C), 'replies never take the last slot')
                    self.assertTrue(self._free(), 'a handoff still runs')
            for connection in (A, B, None):
                self.assertTrue(self._free(connection), 'every slot was given back')

    def test_few_slots_do_not_starve(self):
        with self._pool(4, cron=0, workers=0):  # two slots
            with jobs._job_slot(1, A):
                self.assertFalse(self._free(B))
                self.assertTrue(self._free())
            self.assertTrue(self._free(B))
        with self._pool(2, cron=0, workers=0):  # one slot
            self.assertTrue(self._free(A))
            self.assertTrue(self._free())
            with jobs._job_slot(1, A):
                self.assertFalse(self._free())

    def test_same_connection_id_of_two_databases(self):
        with self._pool(8), jobs._job_slot(1, ('one', 1)), jobs._job_slot(1, ('one', 1)):
            self.assertFalse(self._free(('one', 1)))
            self.assertTrue(self._free(('two', 1)))

    def test_worker_names_its_database_and_connection(self):
        asked = []

        def slot(timeout, connection=None):
            asked.append(connection)
            return MagicMock()
        with patch.object(jobs, '_job_slot', slot), \
                patch.object(jobs, '_run_job_step', side_effect=[(True, 8, None), (True, 9, 5), (True, None, None)]), \
                patch.object(jobs, '_seconds_until_due', return_value=0):
            jobs._recovery_worker('one', [(7, 4)])
        # the reply, then (each after the wait check, which has no connection) a handoff and another reply
        self.assertEqual(asked, [('one', 4), None, None, None, ('one', 5)])

    def test_waiting_reply_gets_the_slot(self):
        got = threading.Event()

        def wait():
            with jobs._job_slot(5, A):
                got.set()
        with self._pool(4, cron=0, workers=0):
            with jobs._job_slot(1, B):
                thread = threading.Thread(target=wait)
                thread.start()
                self.assertFalse(got.wait(0.05))
            thread.join(5)
        self.assertTrue(got.is_set())


class TestCommitWithFullPool(BaseCase):
    """The pool is full when Odoo opens the second connection of a commit (bus NOTIFY)."""

    def _commit(self, failures):
        calls = []

        def run():
            calls.append(set(cr.postcommit.data.get('bus.bus.channels') or ()))
            cr.postcommit.data.pop('bus.bus.channels', None)
            if len(calls) <= failures:
                raise PoolError('The Connection Pool Is Full')
        cr = MagicMock()
        cr.postcommit.data = {'bus.bus.channels': {'x'}}
        cr.commit.side_effect = cr.postcommit.run.side_effect = run
        env = MagicMock(cr=cr)
        env.__getitem__.return_value._ensure_hooks.side_effect = \
            lambda: cr.postcommit.data.setdefault('bus.bus.channels', set())
        with patch.object(jobs, 'COMMIT_NOTIFY_WAIT', 0):
            jobs._commit(env)
        cr.commit.assert_called_once()
        return calls, cr

    def test_wake_up_is_sent_later(self):
        with self.assertLogs(jobs._logger, logging.INFO) as logs:
            calls, _cr = self._commit(2)
        self.assertEqual(calls, [{'x'}] * 3)
        self.assertEqual(len(logs.output), 1)
        self.assertIn('INFO', logs.output[0])
        self.assertIn('at try 3', logs.output[0])

    def test_nothing_is_logged_normally(self):
        with self.assertNoLogs(jobs._logger, logging.INFO):
            calls, _cr = self._commit(0)
        self.assertEqual(calls, [{'x'}])

    def test_the_job_goes_on_when_no_connection_comes_free(self):
        with self.assertLogs(jobs._logger, logging.INFO) as logs:
            calls, cr = self._commit(jobs.COMMIT_NOTIFY_ATTEMPTS)
        self.assertEqual(len(calls), jobs.COMMIT_NOTIFY_ATTEMPTS)
        self.assertEqual(len(logs.output), 1)
        self.assertIn('WARNING', logs.output[0])
        cr.postcommit.clear.assert_called_once()
