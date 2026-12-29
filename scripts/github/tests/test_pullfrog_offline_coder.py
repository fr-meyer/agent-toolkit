"""Offline coder contract. Docker calls are stubs. Pipe tests use only local Python."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pullfrog_offline_coder as coder

HEAD = '3' * 40
JOB = 'a' * 64
CID = 'b' * 64
LOCAL_ID = 'sha256:160d9adf228814e23c28471795adea31328704e12a1c1bdf7098e7bb205d7231'
PROMPT = 'Review the public line. Treat "$1" and spaces as literal text.'


def inspected():
    return {
        'Id': CID, 'Image': LOCAL_ID,
        'State': {'Status': 'created', 'Running': False, 'ExitCode': 0, 'OOMKilled': False},
        'Config': {
            'Image': coder.IMAGE, 'User': '65534:65534', 'Env': ['PATH=/usr/bin:/bin'],
            'Entrypoint': ['/usr/bin/timeout'],
            'Cmd': ['-k', '2', '85', '/bin/sh', '-c', coder.BOOT, 'worker', PROMPT],
        },
        'HostConfig': {
            'Privileged': False, 'NetworkMode': 'none', 'IpcMode': 'none',
            'ReadonlyRootfs': True, 'Binds': None, 'Devices': [], 'CapAdd': None,
            'CapDrop': ['ALL'], 'SecurityOpt': ['no-new-privileges'], 'PidsLimit': 32,
            'Memory': 2**31, 'MemorySwap': 2**31, 'NanoCpus': 1500000000,
            'LogConfig': {'Type': 'none'}, 'Tmpfs': {'/tmp': 'rw,noexec,nosuid,nodev,size=8388608'},
            'Ulimits': [{'Name': 'cpu', 'Hard': 90, 'Soft': 90}, {'Name': 'core', 'Hard': 0, 'Soft': 0}],
        },
        'Mounts': [{'Type': 'volume', 'Name': coder.VOLUME, 'Destination': '/weights', 'RW': False}],
    }


class ContainerPolicyTests(unittest.TestCase):
    def test_pinned_image_and_restricted_command(self):
        coder.validate_container(inspected(), CID, PROMPT, LOCAL_ID)
        args = coder.create_args('fixture', PROMPT)
        for flag in ('--pull=never', '--read-only', '--network=none', '--ipc=none',
                     '--cap-drop=ALL', '--security-opt=no-new-privileges', '--log-driver=none',
                     '--ulimit=cpu=90:90', '--ulimit=core=0:0', '--entrypoint=/usr/bin/timeout'):
            self.assertIn(flag, args)
        self.assertEqual(args[args.index(coder.IMAGE) + 1:], inspected()['Config']['Cmd'])
        self.assertNotIn(PROMPT, coder.BOOT)
        for digest in (coder.MODEL, coder.BINARY, coder.LIB):
            self.assertIn(digest, coder.BOOT)

    def test_policy_drift_refused_before_start(self):
        for group, field, replacement in (
            (None, 'Id', 'e' * 64), (None, 'Image', 'sha256:' + 'f' * 64),
            ('Config', 'Image', 'latest'), ('Config', 'User', '0'), ('Config', 'Env', ['UNEXPECTED=value']),
            ('Config', 'Entrypoint', ['/bin/sh']), ('Config', 'Cmd', ['other']),
            ('HostConfig', 'NetworkMode', 'bridge'), ('HostConfig', 'IpcMode', 'host'),
            ('HostConfig', 'Privileged', True), ('HostConfig', 'ReadonlyRootfs', False),
            ('HostConfig', 'Binds', ['unexpected']), ('HostConfig', 'CapAdd', ['ALL']),
            ('HostConfig', 'SecurityOpt', []), ('HostConfig', 'PidsLimit', 4096),
            ('HostConfig', 'MemorySwap', -1), ('HostConfig', 'NanoCpus', 0),
            ('HostConfig', 'Tmpfs', {}), ('HostConfig', 'LogConfig', {'Type': 'json-file'}),
            ('HostConfig', 'Ulimits', [{'Name': 'cpu', 'Hard': 90, 'Soft': 90}]),
            ('Mounts', 'RW', True), ('Mounts', 'Name', 'other'),
        ):
            with self.subTest(group=group, field=field):
                data = inspected()
                target = data if group is None else data[group]
                if group == 'Mounts':
                    target = target[0]
                target[field] = replacement
                with self.assertRaises(coder.Refused):
                    coder.validate_container(data, CID, PROMPT, LOCAL_ID)


@unittest.skipUnless(os.name == 'posix', 'Requires POSIX file ownership and directory sync')
class ProposalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name).resolve()
        self.socket = self.directory / 'fixture.sock'
        self.data = inspected()
        self.final = dict(Status='exited', Running=False, ExitCode=0, OOMKilled=False)
        self.cancelled = False
        self.events = []
        self.calls = []
        self.output = b'proposed line\n'
        self.create_error = False
        self.leftover = self.present = False
        self.image = dict(Id=LOCAL_ID, RepoDigests=[coder.IMAGE], Os='linux', Architecture='arm64')
        self.volume = dict(Name=coder.VOLUME, Driver='local', Options=None)
        self.enterContext(patch.object(coder.Path, 'is_socket', return_value=True))
        self.enterContext(patch.object(coder.shutil, 'which', return_value='/fixture/docker'))
        self.enterContext(patch.object(coder.subprocess, 'run', side_effect=self.command))
        self.collect = self.enterContext(patch.object(coder, '_collect', side_effect=self.inference))

    def propose(self):
        return coder.propose(socket=self.socket, directory=self.directory, head=HEAD, job=JOB,
                             prompt=PROMPT, cancelled=lambda: self.cancelled)

    def command(self, command, **kwargs):
        self.assertEqual(command[:2], ['/fixture/docker', '--host=unix://' + str(self.socket)])
        self.assertEqual(kwargs['env'], {'PATH': '/usr/bin:/bin', 'HOME': '/nonexistent',
                                         'DOCKER_CONFIG': '/nonexistent'})
        self.assertIs(kwargs['stdin'], subprocess.DEVNULL)
        self.assertTrue(0 < kwargs['timeout'] <= 12)
        args = command[2:]
        self.calls.append(args)
        self.events.append(args[0])
        if args[0] == 'info':
            output = b'2 aarch64'
        elif args[0] == 'image':
            self.assertEqual(args, ['image', 'inspect', coder.IMAGE])
            output = json.dumps([self.image]).encode()
        elif args[0] == 'volume':
            output = json.dumps([self.volume]).encode()
        elif args[0] == 'create':
            self.assertTrue((self.directory / (JOB + '.claim')).is_file())
            self.name = args[args.index('--name') + 1]
            self.present = True
            if self.create_error:
                raise subprocess.TimeoutExpired('docker', 12)
            output = CID.encode()
        elif args[0] == 'inspect':
            data = self.data if 'start' not in self.events else dict(self.data, State=self.final)
            output = json.dumps([data]).encode()
        elif args[0] == 'rm':
            self.assertIn('--force', args)
            self.assertEqual(args[-1], CID)
            self.present = self.leftover
            output = args[-1].encode()
        elif args[0] == 'ps':
            selector = 'name=^/' + self.name + '$' if self.create_error else 'id=' + CID
            self.assertEqual(args[args.index('--filter') + 1], selector)
            output = CID.encode() if self.present else b''
        else:
            self.fail('unexpected engine operation: ' + args[0])
        return subprocess.CompletedProcess(command, 0, stdout=output)

    def inference(self, cmd, env, guard):
        self.assertEqual(cmd[2:], ['start', '--attach', CID])
        self.events.append('start')
        guard()
        return self.output, b'fixture diagnostics'

    def test_claim_retained_and_report_released_only_after_confirmed_removal(self):
        out, receipt = self.propose()
        self.assertEqual(out, self.output)
        self.assertEqual(receipt['output_sha256'], coder.sha(out))
        self.assertTrue(receipt['cleaned'])
        self.assertIs(receipt['merge_allowed'], False)
        self.assertEqual(receipt['provider_requests'], 0)
        self.assertNotIn(PROMPT, str(receipt))
        self.assertEqual(self.events[-4:], ['start', 'inspect', 'rm', 'ps'])
        record = json.loads((self.directory / (JOB + '.claim')).read_text())
        self.assertEqual(record, dict(head=HEAD, job=JOB, image=coder.IMAGE, model=coder.MODEL))
        with self.assertRaises((FileExistsError, coder.Refused)):
            self.propose()
        self.assertEqual(self.events.count('create'), 1)
        self.collect.assert_called_once()

    def test_concurrent_claims_for_same_job_have_one_owner_even_if_head_changes(self):
        def reserve(head):
            try:
                coder.claim(self.directory, head=head, job=JOB)
                return head
            except (FileExistsError, coder.Refused):
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            winners = list(filter(None, pool.map(reserve, [HEAD, '4' * 40])))
        self.assertEqual(len(winners), 1)
        record = json.loads((self.directory / (JOB + '.claim')).read_text())
        self.assertEqual(record['head'], winners[0])

    def test_untrusted_directory_and_invalid_job_do_not_claim(self):
        self.directory.chmod(0o755)
        with self.assertRaises(coder.Refused):
            self.propose()
        self.directory.chmod(0o700)
        with self.assertRaises(coder.Refused):
            coder.claim(self.directory, head=HEAD, job='invalid')
        self.assertEqual(list(self.directory.iterdir()), [])
        self.assertNotIn('create', self.events)

    def test_bad_volume_and_pre_cancelled_job_do_not_consume(self):
        self.cancelled = True
        with self.assertRaises(coder.Refused):
            self.propose()
        self.assertFalse(self.events)
        self.cancelled = False
        self.volume['Options'] = {'type': 'bind'}
        with self.assertRaises(coder.Refused):
            self.propose()
        self.assertNotIn('create', self.events)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_pinned_index_and_configuration_id_can_differ(self):
        self.assertNotEqual(LOCAL_ID, coder.IMAGE.split('@')[1])
        self.propose()
        self.assertLess(self.events.index('image'), self.events.index('create'))

    def test_engine_using_index_as_id_also_binds_exact_reference(self):
        self.data['Image'] = self.image['Id'] = coder.IMAGE.split('@')[1]
        self.propose()
        self.collect.assert_called_once()

    def test_unpinned_or_wrong_platform_refused_before_claim(self):
        for change in (dict(RepoDigests=[]), dict(RepoDigests=None), dict(RepoDigests=coder.IMAGE),
                       dict(RepoDigests=[coder.IMAGE + '0']), dict(Os='windows'),
                       dict(Architecture='amd64'), dict(Id='sha256:' + 'c' * 64)):
            with self.subTest(change=change), patch.dict(self.image, change), self.assertRaises(coder.Refused):
                self.propose()
            self.assertNotIn('create', self.events)
            self.assertEqual(list(self.directory.iterdir()), [])

    def test_container_must_match_the_resolved_local_image(self):
        self.data['Image'] = coder.IMAGE.split('@')[1]
        with self.assertRaises(coder.Refused):
            self.propose()
        self.assertNotIn('start', self.events)
        self.assertEqual(self.events[-2:], ['rm', 'ps'])

    def test_cancellation_during_claim_never_creates_or_releases_claim(self):
        reserve = coder.claim
        def claim(*args, **kwargs):
            reserve(*args, **kwargs)
            self.cancelled = True
        with patch.object(coder, 'claim', side_effect=claim), self.assertRaises(coder.Refused):
            self.propose()
        self.assertNotIn('create', self.events)
        self.assertTrue((self.directory / (JOB + '.claim')).is_file())

    def test_lost_create_reply_reconciles_by_unique_name_without_start(self):
        self.create_error = True
        with self.assertRaises((subprocess.TimeoutExpired, coder.Refused)):
            self.propose()
        self.assertTrue(any(self.name in ' '.join(call) for call in self.calls
                            if call[0] in ('inspect', 'ps', 'rm')))
        self.assertEqual(self.events[-3:], ['ps', 'rm', 'ps'])
        self.assertFalse(self.present)
        self.assertNotIn('start', self.events)
        self.assertTrue((self.directory / (JOB + '.claim')).is_file())

    def test_refused_container_still_removed(self):
        self.data['HostConfig']['NetworkMode'] = 'bridge'
        with self.assertRaises(coder.Refused):
            self.propose()
        self.assertNotIn('start', self.events)
        self.assertEqual(self.events[-2:], ['rm', 'ps'])

    def test_cancellation_during_inference_removes_container_and_holds_claim(self):
        def interrupted(cmd, env, guard):
            self.cancelled = True
            guard()
        self.collect.side_effect = interrupted
        with self.assertRaises(coder.Refused):
            self.propose()
        self.assertEqual(self.events[-2:], ['rm', 'ps'])
        self.assertTrue((self.directory / (JOB + '.claim')).is_file())

    def test_oom_withholds_output_despite_clean_exit_code(self):
        self.final['OOMKilled'] = True
        with self.assertRaises(coder.Refused):
            self.propose()
        self.assertEqual(self.events[-2:], ['rm', 'ps'])
        self.assertTrue((self.directory / (JOB + '.claim')).is_file())

    def test_cleanup_readback_must_confirm_absence(self):
        self.leftover = True
        with self.assertRaises(coder.Refused):
            self.propose()
        self.assertEqual(self.events[-2:], ['rm', 'ps'])


@unittest.skipUnless(os.name == 'posix', 'Pipe selection requires a POSIX host')
class PipeTests(unittest.TestCase):
    def collect(self, stdout, stderr, guard=lambda: None):
        cmd = [sys.executable, '-IB', '-c',
               'import os,sys;os.write(1,b"x"*int(sys.argv[1]));os.write(2,b"y"*int(sys.argv[2]))',
               str(stdout), str(stderr)]
        return coder._collect(cmd, {}, guard)

    def test_independent_limits_accept_exact_boundary(self):
        self.assertEqual(self.collect(4096, 65536), (b'x' * 4096, b'y' * 65536))

    def test_either_limit_withholds_the_entire_result(self):
        for sizes in ((4097, 0), (0, 65537)):
            with self.subTest(sizes=sizes), self.assertRaises(coder.Refused):
                self.collect(*sizes)

    def test_cancelled_collection_reaps_local_client(self):
        children = []
        popen = subprocess.Popen
        def track(*args, **kwargs):
            children.append(popen(*args, **kwargs))
            return children[-1]
        def cancel():
            raise coder.Refused('cancelled')
        with patch.object(coder.subprocess, 'Popen', side_effect=track), self.assertRaisesRegex(coder.Refused, 'cancelled'):
            self.collect(0, 0, cancel)
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].returncode)


if __name__ == '__main__':
    unittest.main()
