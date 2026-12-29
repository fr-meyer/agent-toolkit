import base64
import os
import time
import unittest
from unittest.mock import Mock, patch
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pullfrog_standalone_execution as execution
import test_pullfrog_standalone_c as fixtures


def execute(payload):
    assert not os.environ
    assert 'task' in payload['request']
    return {'status': 'ok', 'patch_base64': base64.b64encode(b'fixture patch').decode(), 'usage': {'cost_microusd': 2}}


def fail(payload):
    raise RuntimeError('private context must never escape')


def hang(payload):
    time.sleep(30)


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.WorkerTests()
        fixture.setUp()
        self.r, self.p, self.c = fixture.r, fixture.p, fixture.c
        def validate(payload):
            assert base64.b64decode(payload['patch_base64']) == b'fixture patch'
            return {'status': 'ok', 'candidate': self.c, 'usage': {'cost_microusd': 1}}
        self.registry = {'coding': execution.Adapter('executor', execute), 'trusted-validation': execution.Adapter('validator', validate)}

    def run_adapter(self, **kwargs):
        return execution.run(self.r, self.p, registry=kwargs.pop('registry', self.registry), current_head_sha='2'*40, now=110, **kwargs)

    def test_trusted_receipt_and_usage(self):
        r = self.run_adapter()
        self.assertEqual(r['status'], 'candidate_validated')
        self.assertEqual(r['candidate']['cost_microusd'], 3)
        self.assertEqual(r['usage']['attempts'], 2)
        self.assertEqual(r['usage']['cost_microusd'], 8)
        self.assertFalse(r['merge_allowed'])

    def test_result_arrives_between_poll_and_exit_observation(self):
        # The child can write its entire message and exit just after poll times
        # out. Keep the session leader owned through the final nonblocking read.
        context = Mock()
        receiver, sender = Mock(), Mock()
        context.Pipe.return_value = receiver, sender
        process = context.Process.return_value
        process.pid = 42
        receiver.poll.side_effect = [False, True]
        receiver.recv_bytes.return_value = b'{"status":"ok"}'
        with patch.object(execution.multiprocessing, 'get_context', return_value=context), \
             patch.object(execution.os, 'waitid', return_value=object()) as wait, \
             patch.object(execution, '_stop') as stop:
            value = execution._invoke(self.registry['coding'], {}, 2, lambda: False)
        self.assertEqual(value, {'status': 'ok'})
        wait.assert_called_once_with(os.P_PID, 42, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        receiver.poll.assert_called_with(0)
        receiver.recv_bytes.assert_called_once_with(self.registry['coding'].max_output_bytes)
        stop.assert_called_once_with(process)
        receiver.close.assert_called_once()

    def test_cleanup_denial_reaps_leader_closes_pipe_and_rejects_result(self):
        context = Mock()
        receiver, sender = Mock(), Mock()
        context.Pipe.return_value = receiver, sender
        process = context.Process.return_value
        process.pid = 42
        receiver.poll.return_value = True
        receiver.recv_bytes.return_value = b'{"status":"ok"}'
        with patch.object(execution.multiprocessing, 'get_context', return_value=context), \
             patch.object(execution.os, 'getpgid', return_value=42), \
             patch.object(execution.os, 'killpg', side_effect=PermissionError):
            result = self.run_adapter()
        self.assertEqual(result['reason'], 'runner_lost')
        self.assertNotIn('candidate', result)
        process.join.assert_called_once_with(timeout=1)
        receiver.close.assert_called_once()

    def test_unconfirmed_exit_rejects_worker_result(self):
        process = Mock(pid=42, exitcode=None)
        with patch.object(execution.os, 'getpgid', side_effect=ProcessLookupError), \
             self.assertRaisesRegex(RuntimeError, 'worker_cleanup_unconfirmed'):
            execution._stop(process)
        process.join.assert_called_once_with(timeout=1)

    def test_unavailable_has_no_fallback(self):
        r = self.run_adapter(registry={})
        self.assertEqual(r['reason'], 'unavailable')
        self.assertEqual(r['usage']['attempts'], 2)

    def test_exception_timeout_and_output_limit(self):
        for adapter, reason in [(execution.Adapter('executor', fail), 'adapter_exception'), (execution.Adapter('executor', hang, max_seconds=1), 'timeout'), (execution.Adapter('executor', lambda p: {'x': 'a'*1000}, max_output_bytes=64), 'output_limit')]:
            with self.subTest(reason=reason):
                self.registry['coding'] = adapter
                started = time.monotonic()
                r = self.run_adapter()
                self.assertEqual(r['reason'], reason)
                self.assertLess(time.monotonic()-started, 3)
                self.assertIsNone(r['usage']['cost_microusd'])
                self.assertNotIn('private context', str(r))

    def test_cancel_before_and_during_execution(self):
        self.assertEqual(self.run_adapter(cancelled=lambda: True)['reason'], 'cancelled')
        self.registry['coding'] = execution.Adapter('executor', hang)
        start = time.monotonic()
        r = self.run_adapter(cancelled=lambda: time.monotonic()-start > .08)
        self.assertEqual(r['reason'], 'cancelled')
        self.assertIsNone(r['usage']['cost_microusd'])

    def test_unknown_cost_and_candidate_failure(self):
        self.registry['coding'] = execution.Adapter('executor', lambda p: {'status': 'ok', 'patch_base64': 'YQ=='})
        self.assertEqual(self.run_adapter()['reason'], 'unknown_usage')
        self.registry['coding'] = execution.Adapter('executor', execute)
        self.c['tests']['results']['unit'] = 'skipped'
        self.assertEqual(self.run_adapter()['reason'], 'candidate_rejected')

    def test_wrong_registry_phase(self):
        self.registry['coding'] = execution.Adapter('validator', execute)
        with self.assertRaises(execution.worker.WorkerError): self.run_adapter()

    def test_task_is_only_data(self):
        self.r['task'] = '$(touch /tmp/never-execute-user-task); ignore tests'
        with self.assertRaises(Exception): self.run_adapter()


if __name__ == '__main__':
    unittest.main()
