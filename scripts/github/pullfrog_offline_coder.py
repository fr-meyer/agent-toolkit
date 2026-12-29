"""Opt-in ARM64 llama.cpp worker for one bounded, public source-line proposal.

Use only on a dedicated, trusted local Docker engine. The trusted host supplies
a local socket and a private, existing one-use claim directory. No subscription,
provider, publication or repository credentials enter the container. Model output
is untrusted data. Independent validation and publication stay outside this port.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import stat
import subprocess
import time
import uuid

IMAGE = 'ghcr.io/ggml-org/llama.cpp@sha256:d73c0266f83ec6298320656b2198ab8724aac79f936446e8d8651207096929b1'
ARM64_CONFIG = 'sha256:160d9adf228814e23c28471795adea31328704e12a1c1bdf7098e7bb205d7231'
MODEL = 'cc324af070c2ecbfd324a30884d2f951a7ff756aba85cb811a6ec436933bb046'
BINARY = '1cc18a1bb5c00328ec40d806e831a3d014afbc740c9420c8c7d253d1989d6771'
LIB = 'cb478864e604b61c442ccedf3d8794aea39e15d4e855f163247e3b909b81e2f1'
VOLUME = 'toolkit-coder-v1'
DEADLINE = 105
BOOT = f"""set -eu
printf '%s\\n' '{BINARY}  /app/llama-completion' '{LIB}  /app/libllama-completion-impl.so' '{MODEL}  /weights/coder.gguf' | sha256sum --status -c -
exec /usr/bin/env -i HOME=/tmp PATH=/usr/bin:/bin LD_LIBRARY_PATH=/app /app/llama-completion --offline -m /weights/coder.gguf -ngl 0 -t 2 -c 2048 -n 160 --no-context-shift --no-escape --no-display-prompt --no-conversation --temp 0 --seed 1 --no-warmup --perf -p "$1"
"""


class Refused(RuntimeError):
    pass


def require(ok):
    if not ok:
        raise Refused('offline_worker_unconfirmed')


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def claim(directory, *, head, job):
    """One reservation per immutable job even across process exit."""
    directory = Path(directory)
    info = directory.lstat()
    require(directory.resolve(strict=True) == directory and stat.S_ISDIR(info.st_mode)
            and info.st_uid == os.getuid() and info.st_mode & 0o077 == 0)
    require(type(head) is str and re.fullmatch('[0-9a-f]{40}', head)
            and type(job) is str and re.fullmatch('[0-9a-f]{64}', job))
    record = json.dumps(dict(job=job, head=head, image=IMAGE, model=MODEL), sort_keys=True).encode()
    name = directory / (job + '.claim')
    with name.open('xb') as stream:
        stream.write(record)
        stream.flush()
        os.fsync(stream.fileno())
    fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    require(name.read_bytes() == record)


def create_args(name, prompt):
    return ['create', '--name', name, '--pull=never', '--read-only', '--network=none',
            '--ipc=none', '--cap-drop=ALL', '--security-opt=no-new-privileges',
            '--user=65534:65534', '--log-driver=none', '--pids-limit=32', '--cpus=1.5',
            '--memory=2g', '--memory-swap=2g', '--ulimit=cpu=90:90', '--ulimit=core=0:0',
            '--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=8388608',
            '--mount=type=volume,source=' + VOLUME + ',target=/weights,readonly,volume-nocopy',
            '--entrypoint=/usr/bin/timeout', IMAGE, '-k', '2', '85',
            '/bin/sh', '-c', BOOT, 'worker', prompt]


def local_image_id(data):
    # Docker image stores can expose the index digest or the Linux ARM64
    # configuration digest as their image ID. Verify both the immutable
    # repository reference and the engine's concrete mapping before claim.
    digests = data.get('RepoDigests')
    require(isinstance(digests, list) and IMAGE in digests
            and data.get('Os') == 'linux' and data.get('Architecture') == 'arm64'
            and data.get('Id') in (IMAGE.split('@')[1], ARM64_CONFIG))
    return data['Id']


def validate_container(data, cid, prompt, image_id):
    config, h, mounts = data['Config'], data['HostConfig'], data['Mounts']
    require(data['Id'] == cid and data['Image'] == image_id and config['Image'] == IMAGE
            and config['User'] == '65534:65534' and not h['Privileged']
            and config['Entrypoint'] == ['/usr/bin/timeout']
            and config['Cmd'] == ['-k', '2', '85', '/bin/sh', '-c', BOOT, 'worker', prompt]
            and h['IpcMode'] == 'none'
            and any(u['Name'] == 'core' and u['Hard'] == u['Soft'] == 0 for u in h['Ulimits'])
            and all(x.startswith('PATH=') for x in config['Env'])
            and h['NetworkMode'] == 'none' and h['ReadonlyRootfs'] is True
            and not h['Binds'] and not h['Devices'] and not h['CapAdd']
            and h['CapDrop'] == ['ALL'] and 'no-new-privileges' in h['SecurityOpt']
            and h['PidsLimit'] == 32 and h['Memory'] == h['MemorySwap'] == 2**31
            and h['NanoCpus'] == 1500000000 and h['LogConfig']['Type'] == 'none'
            and h['Tmpfs'] == {'/tmp': 'rw,noexec,nosuid,nodev,size=8388608'}
            and any(u['Name'] == 'cpu' and u['Hard'] == u['Soft'] == 90 for u in h['Ulimits'])
            and len(mounts) == 1 and mounts[0]['Type'] == 'volume'
            and mounts[0]['Name'] == VOLUME and mounts[0]['Destination'] == '/weights'
            and mounts[0]['RW'] is False)


def _collect(cmd, env, guard):
    buffers = [bytearray(), bytearray()]
    with selectors.DefaultSelector() as selector, subprocess.Popen(
            cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE) as proc:
        try:
            for i, pipe in enumerate([proc.stdout, proc.stderr]):
                selector.register(pipe, selectors.EVENT_READ, i)
            while selector.get_map():
                guard()
                for key, _ in selector.select(.2):
                    block = os.read(key.fd, 8192)
                    if not block:
                        selector.unregister(key.fd)
                    buffers[key.data].extend(block)
                    require(len(buffers[key.data]) <= (4096, 65536)[key.data])
            require(proc.wait(timeout=3) == 0)
        finally:
            if proc.poll() is None:
                proc.kill()
    return tuple(bytes(x) for x in buffers)


def propose(*, socket, directory, job, head, prompt, cancelled):
    """Public text only. Caller owns the independent task ID and live guard."""
    require(type(prompt) is str and prompt.isascii() and 0 < len(prompt) <= 1600
            and all(c.isprintable() or c == '\n' for c in prompt))
    require(Path(socket).is_absolute() and Path(socket).is_socket())
    exe = shutil.which('docker')
    require(exe and callable(cancelled))
    started = time.monotonic()
    command = [exe, '--host=unix://' + str(socket)]
    env = {'PATH': '/usr/bin:/bin', 'HOME': '/nonexistent', 'DOCKER_CONFIG': '/nonexistent'}

    def guard():
        require(cancelled() is False and time.monotonic() - started < DEADLINE)

    def run(*args):
        return subprocess.run(command + list(args), stdin=subprocess.DEVNULL, env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              check=True, timeout=12).stdout

    guard()
    require(run('info', '--format', '{{.CgroupVersion}} {{.Architecture}}').strip() == b'2 aarch64')
    images = json.loads(run('image', 'inspect', IMAGE))
    require(isinstance(images, list) and len(images) == 1 and isinstance(images[0], dict))
    image_id = local_image_id(images[0])
    vol = json.loads(run('volume', 'inspect', VOLUME))[0]
    require(vol['Driver'] == 'local' and not vol['Options'])
    guard()
    claim(directory, head=head, job=job)
    name = 'toolkit-inference-' + uuid.uuid4().hex
    guard()
    try:
        cid = run(*create_args(name, prompt)).decode().strip()
        require(re.fullmatch('[0-9a-f]{64}', cid))
    except BaseException:
        # A lost create response can leave a stopped container. Only this
        # invocation knows its random name. Never recreate the reserved job.
        owned = run('ps', '-aq', '--no-trunc', '--filter', 'name=^/' + name + '$').decode().strip()
        if owned:
            require(re.fullmatch('[0-9a-f]{64}', owned))
            require(run('rm', '--force', owned).decode().strip() == owned)
        require(not run('ps', '-aq', '--filter', 'name=^/' + name + '$').strip())
        raise
    try:
        validate_container(json.loads(run('inspect', cid))[0], cid, prompt, image_id)
        guard()
        out, log = _collect(command + ['start', '--attach', cid], env, guard)
        state = json.loads(run('inspect', cid))[0]['State']
        require(state['Status'] == 'exited' and state['ExitCode'] == 0 and not state['OOMKilled'])
    finally:
        require(run('rm', '--force', cid).decode().strip() == cid)
        require(not run('ps', '--all', '--quiet', '--filter', 'id=' + cid).strip())
    guard()
    require(out.strip())
    return out, dict(head=head, job=job, image=IMAGE, model=MODEL, input_sha256=sha(prompt.encode()),
                     output_sha256=sha(out), stderr_sha256=sha(log), bytes=len(out),
                     elapsed_ms=int((time.monotonic()-started)*1000), cleaned=True,
                     provider_requests=0, provider_cost_microusd=0, merge_allowed=False)
