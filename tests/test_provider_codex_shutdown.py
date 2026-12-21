"""Exercise orderly helper shutdown and refusal to replace unconfirmed exits."""
from __future__ import annotations

import ctypes
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import usage_monitor.providers.codex.app_server as app_server_mod
from usage_monitor.providers.codex.app_server import AppServerTransport, TransportError


__all__: list[str] = []


def fake_command(scenario: str = 'normal', log: str = '') -> list[str]:
    """Use the direct native interpreter for adversarial child retirement.

    The independent Store launcher regression in test_provider_codex_containment
    exercises actual Job membership and preserves exact process identities.
    """
    return [sys._base_executable, str(Path(__file__).with_name('fake_app_server.py')), '--scenario', scenario, '--log', log]


def simple_body(operation):
    return operation.request('account/rateLimits/read', {})


class TestOrderlyShutdown(unittest.TestCase):
    """Use real Windows children without launching Codex or accessing credentials."""

    def test_failed_job_assignment_retains_unconfirmed_child_and_blocks_replacement(self):
        transport = AppServerTransport(command=fake_command())
        self.addCleanup(transport.shutdown)
        with patch.object(app_server_mod, '_assign_kill_on_close_job', side_effect=TransportError('assignment failed')), \
                patch.object(transport, '_wait_for_exit', return_value=False), patch.object(app_server_mod, 'CLEANUP_RETRY_DELAY', 0):
            with self.assertRaises(TransportError):
                transport.run_operation(simple_body)
            process = transport._proc
            self.assertIsNotNone(process)
            self.assertIsNone(transport._job_handle)
            with self.assertRaises(TransportError):
                transport.run_operation(simple_body)
            self.assertIs(transport._proc, process)
            self.assertEqual(transport._generation, 1)
        transport.shutdown()
        self.assertIsNotNone(process.poll())

    def test_shutdown_interrupts_an_outgoing_write_to_a_blocked_server(self):
        transport = AppServerTransport(command=fake_command('blocked-reply'), rpc_timeout=30)
        self.addCleanup(transport.shutdown)
        transport.run_operation(simple_body)
        deadline = time.monotonic() + 3
        while not transport._stdin_lock.locked() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(transport._stdin_lock.locked())
        failures = []

        def request():
            try:
                transport.run_operation(simple_body)
            except TransportError as error:
                failures.append(error)

        worker = threading.Thread(target=request, daemon=True)
        worker.start()
        while not transport._writers and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(transport._writers)
        with patch.object(app_server_mod, 'SHUTDOWN_GRACE', 0.05):
            transport.shutdown()
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(failures), 1)
        self.assertEqual(transport._generation, 1)
        self.assertFalse(transport._writers)

    def test_shutdown_allows_child_to_observe_eof(self):
        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / 'messages.jsonl'
            transport = AppServerTransport(command=fake_command(log=str(log_path)))
            self.addCleanup(transport.shutdown)
            transport.run_operation(simple_body)
            process = transport._proc
            transport.shutdown()
            events = [json.loads(line) for line in log_path.read_text().splitlines()]
            self.assertIn({'event': 'stdin-eof'}, events)
            self.assertEqual(process.returncode, 0)
            self.assertIsNone(transport._proc)
            self.assertIsNone(transport._job_handle)

    def test_ttl_replacement_follows_orderly_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / 'messages.jsonl'
            transport = AppServerTransport(command=fake_command(log=str(log_path)), child_ttl=0)
            self.addCleanup(transport.shutdown)
            transport.run_operation(simple_body)
            old_process = transport._proc
            transport.run_operation(simple_body)
            events = [json.loads(line) for line in log_path.read_text().splitlines()]
            self.assertIn({'event': 'stdin-eof'}, events)
            eof_index = events.index({'event': 'stdin-eof'})
            initialize_indexes = [i for i, event in enumerate(events) if event.get('method') == 'initialize']
            self.assertLess(eof_index, initialize_indexes[1])
            self.assertEqual(old_process.returncode, 0)
            self.assertNotEqual(transport._proc.pid, old_process.pid)

    def test_uncooperative_child_uses_bounded_forced_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / 'messages.jsonl'
            transport = AppServerTransport(command=fake_command('ignore-eof', log=str(log_path)))
            self.addCleanup(transport.shutdown)
            transport.run_operation(simple_body)
            process = transport._proc
            started = time.monotonic()
            with patch.object(app_server_mod, 'SHUTDOWN_GRACE', 0.1):
                transport.shutdown()
            self.assertLess(time.monotonic() - started, 5)
            events = [json.loads(line) for line in log_path.read_text().splitlines()]
            self.assertIn({'event': 'stdin-eof'}, events)
            self.assertIsNotNone(process.poll())
            self.assertNotEqual(process.returncode, 0)

    def test_blocked_server_reply_cannot_prevent_forced_shutdown(self):
        transport = AppServerTransport(command=fake_command('blocked-reply'))
        transport.run_operation(simple_body)
        deadline = time.monotonic() + 2
        while not transport._stdin_lock.locked() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(transport._stdin_lock.locked())
        errors = []

        def shutdown():
            try:
                transport.shutdown()
            except Exception as error:
                errors.append(error)

        with patch.object(app_server_mod, 'SHUTDOWN_GRACE', 0.1):
            worker = threading.Thread(target=shutdown, daemon=True)
            worker.start()
            try:
                worker.join(timeout=2)
                self.assertFalse(worker.is_alive(), 'blocked stdin writer prevented forced termination')
                self.assertEqual(errors, [])
                self.assertIsNone(transport._proc)
            finally:
                if worker.is_alive():
                    app_server_mod._terminate_job(transport._job_handle)
                    worker.join(timeout=5)
                transport.shutdown()

    def test_reader_start_failure_reaps_child_and_allows_retry(self):
        for failed_start in (1, 2):
            with self.subTest(failed_start=failed_start):
                transport = AppServerTransport(command=fake_command())
                self.addCleanup(transport.shutdown)
                start = threading.Thread.start
                calls = 0

                def start_reader(reader):
                    nonlocal calls
                    calls += 1
                    if calls == failed_start:
                        raise RuntimeError('synthetic thread startup failure')
                    start(reader)

                with patch.object(threading.Thread, 'start', start_reader):
                    with self.assertRaises(TransportError):
                        transport.run_operation(simple_body)
                self.assertIsNone(transport._proc)
                self.assertIsNone(transport._job_handle)
                self.assertIn('rateLimits', transport.run_operation(simple_body))


class TestUnconfirmedExit(unittest.TestCase):
    """Inject OS wait failures that cannot be safely reproduced with live Codex."""

    def setUp(self):
        self.transport = AppServerTransport(command=['synthetic-child'])
        self.process = MagicMock()
        self.process.pid = 1234
        self.process._handle = 123
        self.process.poll.return_value = 0
        self.process.returncode = 0
        self.transport._proc = self.process
        self.transport._job_handle = 456
        self.transport._dead = True
        self.start_patch('_close_job_handle')
        self.start_patch('_job_process_ids', return_value=[])
        self.start_patch('_terminate_job')
        self.start_patch('_wait_process_handle', return_value=False)
        for name in ('SHUTDOWN_GRACE', 'SHUTDOWN_TIMEOUT'):
            patcher = patch.object(app_server_mod, name, 0.01)
            patcher.start()
            self.addCleanup(patcher.stop)

    def start_patch(self, name, **kwargs):
        patcher = patch.object(app_server_mod, name, **kwargs)
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def test_cached_exit_code_cannot_authorize_replacement(self):
        with patch.object(self.transport, '_spawn') as spawn:
            with self.assertRaises(TransportError):
                self.transport.run_operation(lambda operation: None)
        spawn.assert_not_called()
        self.assertIs(self.transport._proc, self.process)
        self.assertEqual(self.transport._job_handle, 456)

    def test_retry_retains_old_child_until_native_wait_succeeds(self):
        with self.assertRaises(TransportError):
            self.transport.shutdown()
        with patch.object(app_server_mod, '_wait_process_handle', return_value=True), \
             patch.object(app_server_mod.time, 'monotonic', return_value=time.monotonic() + 60):
            self.transport.shutdown()
        self.assertIsNone(self.transport._proc)
        self.assertIsNone(self.transport._job_handle)

    def test_cleanup_failure_defers_repeated_attempts(self):
        with patch.object(self.transport, '_spawn') as spawn, \
             patch.object(app_server_mod, '_terminate_job') as terminate:
            for _ in range(2):
                with self.assertRaises(TransportError):
                    self.transport.run_operation(lambda operation: None)
        self.assertEqual(terminate.call_count, 1)
        spawn.assert_not_called()
        self.assertIs(self.transport._proc, self.process)

    def test_native_wait_error_retains_ownership(self):
        with patch.object(app_server_mod, '_wait_process_handle', side_effect=TransportError('synthetic wait failure')):
            with self.assertRaises(TransportError):
                self.transport.shutdown()
        self.assertIs(self.transport._proc, self.process)
        self.assertEqual(self.transport._job_handle, 456)

    def test_job_query_error_prevents_replacement(self):
        with patch.object(app_server_mod, '_job_process_ids', side_effect=TransportError('synthetic query failure')), \
             patch.object(self.transport, '_spawn') as spawn:
            with self.assertRaises(TransportError):
                self.transport.run_operation(lambda operation: None)
        spawn.assert_not_called()
        self.assertIs(self.transport._proc, self.process)

    def test_zero_job_count_does_not_release_unsignaled_descendant(self):
        self.transport._exit_handles = {9000: 900}
        with patch.object(app_server_mod, '_wait_process_handle', side_effect=lambda handle, timeout: handle != 900):
            with self.assertRaises(TransportError):
                self.transport.shutdown()
        self.assertEqual(self.transport._exit_handles, {9000: 900})
        self.assertIs(self.transport._proc, self.process)

    def test_forced_termination_error_retains_job_for_later_cleanup(self):
        with patch.object(app_server_mod, '_terminate_job', side_effect=TransportError('synthetic termination failure')):
            with self.assertRaises(TransportError):
                self.transport.shutdown()
        self.assertIs(self.transport._proc, self.process)
        self.assertEqual(self.transport._job_handle, 456)

    def test_reader_reports_failure_without_terminating_process(self):
        self.transport._dead = False
        pending = app_server_mod._Pending()
        self.transport._pending[1] = pending
        self.transport._fail_generation(self.process, self.transport._generation)
        self.assertTrue(pending.event.is_set())
        self.assertTrue(self.transport._dead)
        self.assertEqual(self.transport._job_handle, 456)
        self.process.kill.assert_not_called()


class TestWindowsExitPrimitives(unittest.TestCase):
    """Check Windows failure and variable-length buffer handling at the OS boundary."""

    def test_native_wait_distinguishes_timeout_from_failure(self):
        with patch.object(app_server_mod._kernel32, 'WaitForSingleObject', return_value=258):
            self.assertFalse(app_server_mod._wait_process_handle(0x123456789, 0))
        with patch.object(app_server_mod._kernel32, 'WaitForSingleObject', return_value=0xFFFFFFFF):
            with self.assertRaises(TransportError):
                app_server_mod._wait_process_handle(0x123456789, 0)

    def test_job_snapshot_grows_to_include_all_members(self):
        def query(job, info_class, buffer, size, returned_size):
            header = (ctypes.wintypes.DWORD * 2).from_buffer(buffer)
            header[0] = 20
            if size < 8 + 20 * ctypes.sizeof(ctypes.c_size_t):
                header[1] = 0
                ctypes.set_last_error(234)
                return False
            header[1] = 20
            members = (ctypes.c_size_t * 20).from_buffer(buffer, 8)
            for index in range(20):
                members[index] = 100 + index
            return True

        with patch.object(app_server_mod._kernel32, 'QueryInformationJobObject', side_effect=query):
            self.assertEqual(app_server_mod._job_process_ids(456), list(range(100, 120)))

    def test_job_snapshot_rejects_oversized_or_inconsistent_results(self):
        for assigned, returned in ((5000, 0), (0, 1)):
            with self.subTest(assigned=assigned, returned=returned):
                def query(job, info_class, buffer, size, returned_size):
                    header = (ctypes.wintypes.DWORD * 2).from_buffer(buffer)
                    header[0], header[1] = assigned, returned
                    return True

                with patch.object(app_server_mod._kernel32, 'QueryInformationJobObject', side_effect=query):
                    with self.assertRaises(TransportError):
                        app_server_mod._job_process_ids(456)

    def test_job_snapshot_reports_native_error(self):
        with patch.object(app_server_mod._kernel32, 'QueryInformationJobObject', return_value=False), \
             patch.object(app_server_mod.ctypes, 'get_last_error', return_value=5):
            with self.assertRaises(TransportError):
                app_server_mod._job_process_ids(456)

    def test_inaccessible_member_is_not_treated_as_exited(self):
        with patch.object(app_server_mod._kernel32, 'OpenProcess', return_value=None), \
             patch.object(app_server_mod.ctypes, 'get_last_error', return_value=5):
            with self.assertRaises(TransportError):
                app_server_mod._open_job_process(456, 100)

    def test_vanished_member_is_tolerated(self):
        with patch.object(app_server_mod._kernel32, 'OpenProcess', return_value=None), \
             patch.object(app_server_mod.ctypes, 'get_last_error', return_value=87):
            self.assertIsNone(app_server_mod._open_job_process(456, 100))

    def test_reused_pid_outside_job_is_not_retained(self):
        with patch.object(app_server_mod._kernel32, 'OpenProcess', return_value=0x123456789), \
             patch.object(app_server_mod._kernel32, 'IsProcessInJob', return_value=True), \
             patch.object(app_server_mod._kernel32, 'CloseHandle') as close:
            self.assertIsNone(app_server_mod._open_job_process(456, 100))
        close.assert_called_once_with(0x123456789)


class TestCompletePipeWrites(unittest.TestCase):
    def transport(self):
        transport = AppServerTransport(command=['synthetic-provider'])
        process = MagicMock()
        transport._proc = process
        transport._generation = 1
        transport._dead = False
        return transport, process

    def test_partial_utf8_writes_complete_one_jsonl_line(self):
        transport, process = self.transport()
        process.stdin.buffer.write.side_effect = [1, 2]
        transport._write_line('\u03c0', 1, process)
        self.assertEqual(
            [call.args[0] for call in process.stdin.buffer.write.call_args_list],
            [b'\xcf\x80\n', b'\x80\n'],
        )
        process.stdin.flush.assert_called_once()

    def test_zero_progress_is_a_transport_failure(self):
        transport, process = self.transport()
        process.stdin.buffer.write.return_value = 0
        with self.assertRaises(TransportError):
            transport._write_line('synthetic', 1, process)


if __name__ == '__main__':
    unittest.main()
