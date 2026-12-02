"""Run Pax headless, for the composite action defined in `action.yml`.

The action passes every input through the environment rather than as arguments, so a prompt that
starts with a dash or spans several lines needs no quoting rules of its own. The prompt reaches Pax
on stdin, so a long prompt file isn't cut short by the limit on a single command-line argument.
"""

from __future__ import annotations

import grp
import hashlib
import json
import os
import pwd
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from pathlib import Path

# `python3 -I` leaves the script's own directory off `sys.path`; this is the action's directory, not the checkout.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import mention
import post

_RUNNER_COMMAND_FILES = ('GITHUB_ENV', 'GITHUB_PATH', 'GITHUB_OUTPUT', 'GITHUB_STATE', 'GITHUB_STEP_SUMMARY')
"""Files the runner reads back once the step ends: whatever is appended to them steers the steps after it."""

_RUNNER_TOKENS = (
    'ACTIONS_ID_TOKEN_REQUEST_TOKEN',
    'ACTIONS_ID_TOKEN_REQUEST_URL',
    'ACTIONS_RUNTIME_TOKEN',
    'ACTIONS_RUNTIME_URL',
    'ACTIONS_CACHE_URL',
    'ACTIONS_RESULTS_URL',
)
"""What a step gets to mint an OIDC token or reach the job's cache, neither of which is the agent's to use."""


def _pax_command(database: Path) -> list[str]:
    """The `pax` command line for the action's inputs, without the prompt, which goes to stdin.

    Without `agent`, Pax runs its own agent, the Coder, with the plugins it loads by default plus any
    `plugins` names. With `agent`, Pax runs that agent, a `module:attribute` target or an agent spec
    file, and loads no plugins. Pax has no model of its own to fall back on, so the simple path
    needs `model`.
    """
    agent = os.environ.get('PAX_AGENT', '').strip()
    model = os.environ.get('PAX_MODEL', '').strip()
    plugins = os.environ.get('PAX_PLUGINS', '').split()
    if not agent and not model:
        raise ValueError('set `model`, such as openai:gpt-6.1-sol, or `agent` to run an agent that names its own')
    if agent and plugins:
        raise ValueError("`plugins` load into Pax's own agent; an `agent` runs without them")

    executable = shutil.which('pax', path=str(Path(sys.executable).parent)) or shutil.which('pax')
    if executable is None:
        raise ValueError('`pax` is not installed; the action installs it, so run this script through the action')

    command = [executable, '--database', str(database), '-p', '-']
    if agent:
        command += ['-a', agent]
    if model:
        command += ['-m', model]
    for plugin in plugins:
        command += ['-x', plugin]
    return command + shlex.split(os.environ.get('PAX_ARGS', ''))


_MACOS_DROP_SUDO = r"""
user="$1"
if dseditgroup -o checkmember -m "$user" admin >/dev/null 2>&1; then
  dseditgroup -o edit -d "$user" -t user admin
fi
for file in /etc/sudoers /etc/sudoers.d/*; do
  if [ -f "$file" ]; then
    sed -i '' -E "/^[[:space:]]*$user[[:space:]]/d" "$file"
  fi
done
"""
"""Run as root: take the user out of `admin` and drop the sudoers lines that name it."""

AGENT_USER_PREFIX = 'pax-agent-'
"""The agent runs as a user of its own on Linux, created for the run and deleted after it: not the
workflow user, so it can't change the files later steps run, and not shared with another job's run on
the same machine, so cleaning up after one never touches the other."""

_RESTORE_ENVIRONMENT = """
import json, os, sys
path, command = sys.argv[1], sys.argv[3:]
with open(path, encoding='utf-8') as file:
    environment = json.load(file)
os.unlink(path)
os.execve(command[0], command, environment)
"""
"""Run as the agent user once privileges are dropped: `sudo` reset the environment, so it comes back from a file."""


def _can_sudo() -> bool:
    """Whether this user can run a command as root without a password, as on GitHub-hosted runners."""
    sudo = shutil.which('sudo')
    if sudo is None:
        return False
    probe = subprocess.run([sudo, '-n', 'true'], stdin=subprocess.DEVNULL, capture_output=True, check=False)
    return probe.returncode == 0


def _unprivileged_gid() -> int:
    """The agent's group: not the workflow user's own, which is `docker` on GitHub-hosted runners."""
    for name in ('nogroup', 'nobody'):
        try:
            return grp.getgrnam(name).gr_gid
        except KeyError:
            continue
    raise ValueError('`isolate-agent` needs a `nogroup` or `nobody` group to run the agent under')


def _as_root(*command: str) -> None:
    subprocess.run(['sudo', '-n', *command], stdin=subprocess.DEVNULL, check=True)


def _create_agent_user(gid: int) -> tuple[str, int]:
    """A new user for this run, with no home and no login shell: its name and uid."""
    name = f'{AGENT_USER_PREFIX}{secrets.token_hex(4)}'
    _as_root('useradd', '--system', '--no-create-home', '--shell', '/usr/sbin/nologin', '--gid', str(gid), name)
    return name, pwd.getpwnam(name).pw_uid


def _ancestors(*paths: Path) -> list[Path]:
    """Every directory above `paths`, which the agent user needs to be able to pass through."""
    return sorted({parent for path in paths for parent in path.resolve().parents})


def world_writable(*roots: Path) -> list[str]:
    """Every directory and file under `roots` that anyone may write, not following links.

    The hosted runners' tool cache, where `setup-python` puts the interpreter later steps run, is one.
    """
    found: dict[str, None] = {}
    for root in roots:
        for directory, subdirectories, files in os.walk(root):
            for name in (*subdirectories, *files):
                path = os.path.join(directory, name)
                try:
                    mode = os.lstat(path).st_mode
                except OSError:
                    continue
                if not stat.S_ISLNK(mode) and mode & stat.S_IWOTH:
                    found[path] = None
            if os.lstat(directory).st_mode & stat.S_IWOTH:
                found[directory] = None
    return list(found)


def persisted_git_credentials(workdir: Path) -> list[str]:
    """The keys in the checkout's own git config, includes followed, that hand git a credential.

    `actions/checkout` leaves the job's `GITHUB_TOKEN` in an `extraheader` unless told
    `persist-credentials: false`, and the agent can read the checkout's git config.
    """
    found = subprocess.run(
        [
            'git',
            '-C',
            str(workdir),
            'config',
            '--local',
            '--includes',
            '--name-only',
            '--get-regexp',
            r'extraheader$|^credential\..*helper$',
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    # 1: none; anything else, such as not being in a repository, has no config of its own to hold one.
    return sorted(set(found.stdout.split())) if found.returncode == 0 else []


def _git_dir(workdir: Path) -> Path | None:
    found = subprocess.run(
        ['git', '-C', str(workdir), 'rev-parse', '--absolute-git-dir'],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    return Path(found.stdout.strip()) if found.returncode == 0 else None


def git_fingerprint(git_dir: Path) -> tuple[int, int, int, str] | None:
    """What a later git step would run from `git_dir`: the entry itself, its config files and its hooks.

    The agent can't write inside a read-only git directory, but with write access to the directory
    above, it could rename the whole thing away and put its own in its place. The device, inode and
    type of the entry catch that; the digest catches anything changed inside.
    """
    try:
        entry = git_dir.lstat()
    except FileNotFoundError:
        return None
    digest = hashlib.sha256()
    if stat.S_ISDIR(entry.st_mode):
        paths = [git_dir / 'config', git_dir / 'config.worktree', *sorted((git_dir / 'hooks').rglob('*'))]
        for path in paths:
            digest.update(str(path.relative_to(git_dir)).encode() + b'\0')
            try:
                mode = path.lstat().st_mode
                content = (
                    os.readlink(path).encode()
                    if stat.S_ISLNK(mode)
                    else path.read_bytes()
                    if stat.S_ISREG(mode)
                    else b''
                )
                digest.update(f'{mode:o}'.encode() + b'\0' + content + b'\0')
            except FileNotFoundError:
                digest.update(b'absent\0')
    elif stat.S_ISREG(entry.st_mode):
        # Only a regular file is read: opening a FIFO the agent put there would block.
        digest.update(git_dir.read_bytes())
    return entry.st_dev, entry.st_ino, stat.S_IFMT(entry.st_mode), digest.hexdigest()


def git_entries(workdir: Path) -> set[str]:
    """Every `.git` under `workdir`, not following links: a git step run in that directory would use it."""
    found: set[str] = set()
    for directory, subdirectories, files in os.walk(workdir):
        if '.git' in subdirectories or '.git' in files:
            found.add(os.path.join(directory, '.git'))
        subdirectories[:] = [name for name in subdirectories if name != '.git']
    return found


def _stop_processes(user: str, uid: int, gid: int) -> None:
    """Kill every process `user` has, or raise.

    `kill -1` from that user signals all of them in one pass of the kernel, which a process can't fork its
    way out of; checking afterwards makes sure.
    """
    for _ in range(10):
        subprocess.run(
            [
                'sudo',
                '-n',
                'setpriv',
                f'--reuid={uid}',
                f'--regid={gid}',
                '--clear-groups',
                '--',
                'kill',
                '-KILL',
                '-1',
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
        )
        if subprocess.run(['pgrep', '-u', user], capture_output=True, check=False).returncode == 1:
            return
    raise RuntimeError(f'could not stop every process of the agent user {user}')


def _chunks(paths: list[str], size: int = 500) -> list[list[str]]:
    return [paths[i : i + size] for i in range(0, len(paths), size)]


def agent_environment(environment: dict[str, str], user: str, home: Path) -> dict[str, str]:
    """The agent's environment as the agent user: its own home, and none of the workflow user's directories."""
    isolated = {name: value for name, value in environment.items() if not name.startswith('XDG_')}
    return {**isolated, 'HOME': str(home), 'USER': user, 'LOGNAME': user}


def linux_isolation(uid: int, gid: int, environment_file: Path, command: list[str]) -> list[str]:
    """`command`, started by `sudo` as the agent user, with `no_new_privs`, no supplementary groups and no capabilities.

    `no_new_privs` stops `sudo` and every other setuid program for the agent and everything it starts.
    """
    restore = [sys.executable, '-I', '-c', _RESTORE_ENVIRONMENT, str(environment_file), '--']
    # `sudo` drops `LD_LIBRARY_PATH`, which the interpreter can need before it reads the file.
    if library_path := os.environ.get('LD_LIBRARY_PATH'):
        restore = ['/usr/bin/env', f'LD_LIBRARY_PATH={library_path}', *restore]
    return [
        'sudo',
        '-n',
        'setpriv',
        f'--reuid={uid}',
        f'--regid={gid}',
        '--clear-groups',
        '--no-new-privs',
        '--bounding-set=-all',
        '--inh-caps=-all',
        '--ambient-caps=-all',
        '--',
        *restore,
        *command,
    ]


@contextmanager
def without_privileges(command: list[str], settings: Path) -> Generator[list[str]]:
    """Yield `command` started so nothing it runs can gain root, reach the Docker daemon, or change the job's files.

    It refuses to start when the checkout's git config keeps a credential, which the agent could read.

    Passwordless `sudo` would let any command the agent runs read the runner's memory, where the job's
    GitHub token and secrets are; the Docker socket is as good as root; and a command running as the
    workflow user could rewrite a file a later step runs, such as this action's own scripts or the
    Python interpreter, while that step holds a token.

    On Linux with passwordless `sudo`, the agent runs as a user created for the run, with `no_new_privs`,
    no supplementary groups and no capabilities. It can read and write the working directory and the run's
    settings, but not the checkout's `.git` directory or the tool cache, and read what the workflow user's
    other files let anyone read. Once it is done, every process it left behind is killed (or the run fails,
    leaving the user and its files as they are), what it created is handed back to the workflow user, and
    the user is deleted. The steps after this one keep `sudo`.

    On Linux without `sudo`, there is no other user to switch to, so the agent only gets `no_new_privs`.
    On macOS, the workflow user loses `sudo` for the rest of the job instead: it leaves the `admin`
    group, and its own sudoers lines go. The agent still runs as the workflow user there.
    """
    if os.environ.get('PAX_ISOLATE_AGENT', 'true').strip().lower() == 'false':
        yield command
        return
    if keys := persisted_git_credentials(Path.cwd()):
        raise ValueError(
            f'the checkout keeps a git credential the agent could read ({", ".join(keys)}); '
            'check out with `persist-credentials: false`'
        )
    if sys.platform == 'darwin':
        if _can_sudo():
            user = pwd.getpwuid(os.getuid()).pw_name
            _as_root('/bin/sh', '-c', _MACOS_DROP_SUDO, 'sh', user)
            subprocess.run(['sudo', '-K'], stdin=subprocess.DEVNULL, check=False)
            if _can_sudo():
                raise ValueError(
                    'could not take `sudo` away from the agent; set `isolate-agent: false` to run it anyway'
                )
        yield command
        return
    if sys.platform != 'linux':
        raise ValueError(
            f'`isolate-agent` is supported on Linux and macOS, not {sys.platform}; set `isolate-agent: false`'
        )
    if shutil.which('setpriv') is None:
        raise ValueError('`isolate-agent` needs `setpriv`, from util-linux; install it or set `isolate-agent: false`')
    if not _can_sudo():
        # No other user to switch to: nothing to drop but what a setuid program could hand out.
        yield ['setpriv', '--no-new-privs', '--', *command]
        return
    if shutil.which('setfacl') is None:
        raise ValueError(
            '`isolate-agent` needs `setfacl`, from the acl package; install it or set `isolate-agent: false`'
        )

    gid = _unprivileged_gid()
    workdir = Path.cwd()
    owner = f'{os.getuid()}:{os.getgid()}'
    # Each undo is registered as soon as what it undoes exists, so a setup that fails halfway still leaves
    # no user, ACL entry or file of the agent's behind.
    # Set while the agent may still have something running, or after it changed the git directory: its
    # files and user then stay as they are, for someone to look at.
    running: list[bool] = []

    def unless_running(*command: str) -> None:
        if not running:
            _as_root(*command)

    with ExitStack() as cleanup:
        user, uid = _create_agent_user(gid)
        cleanup.callback(unless_running, 'userdel', user)

        home = settings / 'home'
        home.mkdir()
        environment_file = settings / 'environment.json'
        environment_file.write_text(json.dumps(agent_environment(dict(os.environ), user, home)), encoding='utf-8')
        environment_file.chmod(0o600)
        _as_root('chown', '-R', '-P', '-h', f'{uid}:{gid}', str(settings))
        # `-P -h`: a link the agent planted is changed itself, never what it points at; `--from`: only its files.
        cleanup.callback(unless_running, 'chown', '-R', '-P', '-h', f'--from={uid}', owner, str(workdir), str(settings))

        entry = f'u:{user}'
        passable = [str(path) for path in _ancestors(workdir, settings, Path(sys.executable))]
        _as_root('setfacl', '-m', f'{entry}:x', *passable)
        cleanup.callback(_as_root, 'setfacl', '-x', entry, *passable)
        _as_root('setfacl', '-R', '-P', '-m', f'{entry}:rwX,d:{entry}:rwX', str(workdir))
        cleanup.callback(_as_root, 'setfacl', '-R', '-P', '-x', f'{entry},d:{entry}', str(workdir))
        # Read-only: a hook or `core.fsmonitor` planted there would run in a later step that runs git.
        # Removed with the working directory's entries when it is inside it, as it usually is.
        git_dir = _git_dir(workdir)
        if git_dir is not None and not git_dir.is_relative_to(workdir.resolve()):
            git_dir = None
        if git_dir is not None:
            _as_root('setfacl', '-R', '-P', '-m', f'{entry}:rX,d:{entry}:rX', str(git_dir))
        before = git_fingerprint(git_dir) if git_dir is not None else None
        # A `.git` the agent adds anywhere it can write, such as next to a working directory below the
        # checkout's root, would be the one a later git step there uses.
        entries_before = git_entries(workdir)

        # A user's own ACL entry outranks the permissions everyone else gets, so these stay read-only to it.
        tools = {Path(sys.prefix).resolve(), *(Path(cache) for cache in [os.environ.get('RUNNER_TOOL_CACHE')] if cache)}
        for chunk in _chunks(world_writable(*tools)):
            _as_root('setfacl', '-m', f'{entry}:rX', *chunk)
            cleanup.callback(_as_root, 'setfacl', '-x', entry, *chunk)

        # Undone first, as the last registered: whatever the agent left running could otherwise still
        # change the working directory after its files are handed back.
        running.append(True)

        def stop() -> None:
            _stop_processes(user, uid, gid)
            if git_dir is not None and git_fingerprint(git_dir) != before:
                raise RuntimeError(
                    f'the agent changed or replaced the git directory {git_dir}; later git steps would run it'
                )
            if added := sorted(git_entries(workdir) - entries_before):
                raise RuntimeError(f'the agent added a git directory, {", ".join(added)}; later git steps would run it')
            running.clear()

        cleanup.callback(stop)
        yield linux_isolation(uid, gid, environment_file, command)


def _answer(stdout: str) -> str:
    """The answer Pax printed: a headless run prints nothing else on stdout, then one newline."""
    return stdout.removesuffix('\n')


def _read_prompt(*, optional: bool = False) -> str:
    """Return the prompt, from the `prompt` input or the file `prompt-file` names.

    With `optional`, as in mention mode where they are standing instructions, neither may be set.
    """
    prompt = os.environ.get('PAX_PROMPT', '')
    prompt_file = os.environ.get('PAX_PROMPT_FILE', '')
    # A prompt of only whitespace would still be sent, and paid for; it counts as no prompt at all.
    if optional and not prompt.strip() and not prompt_file.strip():
        return ''
    if bool(prompt.strip()) == bool(prompt_file.strip()):
        raise ValueError('set exactly one of `prompt` and `prompt-file`')

    if prompt_file:
        try:
            prompt = Path(prompt_file).read_text(encoding='utf-8')
        except OSError as error:
            raise ValueError(f'could not read prompt file {prompt_file!r}: {error}') from error
        if not prompt.strip():
            raise ValueError(f'prompt file {prompt_file!r} is empty')

    return prompt


def _append_github_output(path: str, output: str) -> None:
    """Publish `output` as the step's `result` output.

    The delimiter is random and checked against the output because a model writes whatever it
    likes: a run whose output happened to contain the delimiter on a line of its own could
    otherwise close the value early and leave the rest of it parsed as further outputs.
    """
    output_lines = set(output.splitlines())
    delimiter = f'EOF_{secrets.token_hex(16)}'
    while delimiter in output_lines:
        delimiter = f'EOF_{secrets.token_hex(16)}'

    with Path(path).open('a', encoding='utf-8') as output_file:
        output_file.write(f'result<<{delimiter}\n{output}\n{delimiter}\n')


def _append_step_summary(path: str, output: str) -> None:
    with Path(path).open('a', encoding='utf-8') as summary_file:
        summary_file.write(output)
        if not output.endswith('\n'):
            summary_file.write('\n')


def _withhold_runner_state() -> tuple[str | None, str | None]:
    """Take the runner's command files and tokens out of the environment the agent inherits.

    The default agent can run commands, and a command can append to `GITHUB_ENV` or `GITHUB_PATH`
    as easily as the runner can, planting a variable or a binary for every step after this one, or
    use the OIDC request token to mint credentials. `action.yml` starts this process without them,
    which is what keeps them out of `/proc/<pid>/environ`; removing them here covers the output and
    summary paths it has to start with, and running the script some other way.

    Returns:
        The output and step summary paths, which the runner itself still writes once the agent is done.
    """
    github_output = os.environ.get('GITHUB_OUTPUT')
    step_summary = os.environ.get('GITHUB_STEP_SUMMARY')
    for name in (*_RUNNER_COMMAND_FILES, *_RUNNER_TOKENS):
        os.environ.pop(name, None)
    return github_output, step_summary


@contextmanager
def _workflow_commands_stopped() -> Generator[None]:
    """Have the runner read everything the step prints as text, not as workflow commands.

    The runner reads commands such as `::add-mask::` out of a step's own output, so a model that
    gets one printed, in its answer, in an error message, or through anything a tool or library
    prints, is steering the workflow rather than answering. A random stop token from before the
    agent is imported until after the last line is printed covers all of it. Outside Actions
    nothing reads those lines, and the markers would only be noise.
    """
    if os.environ.get('GITHUB_ACTIONS') != 'true':
        yield
        return

    token = f'PAX_{secrets.token_hex(16)}'
    # Flushed, so the marker reaches the runner before anything a child process writes directly.
    print(f'::stop-commands::{token}', flush=True)
    try:
        yield
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        print(f'::{token}::', flush=True)


def main() -> int:
    """Resolve the action's inputs, run Pax, and publish what it said."""
    github_output, step_summary = _withhold_runner_state()
    with _workflow_commands_stopped():
        return _run(github_output, step_summary)


def _mention_prompt() -> str | None:
    """The prompt for a mention-mode event, or None when the event is one to skip."""
    event_name = os.environ['GITHUB_EVENT_NAME']
    event = mention.load_event(os.environ['GITHUB_EVENT_PATH'])
    return mention.decide(
        event_name,
        event,
        os.environ.get('PAX_TRIGGER_PHRASE', ''),
        os.environ.get('PAX_TRUSTED_ASSOCIATIONS', ''),
        _read_prompt(optional=True),
    )


def _run(github_output: str | None, step_summary: str | None) -> int:
    # Pax's settings for this run only: a runner's home can outlive the job on a self-hosted machine.
    with tempfile.TemporaryDirectory(dir=os.environ.get('RUNNER_TEMP') or None) as settings:
        try:
            if os.environ.get('GITHUB_EVENT_NAME') in mention.MENTION_EVENTS:
                prompt = _mention_prompt()
                if prompt is None:
                    # The action skips the run before it gets here; this covers running the script alone.
                    print('Skipped: not a mention from a trusted author.')
                    if github_output:
                        _append_github_output(github_output, '')
                    return 0
            else:
                prompt = _read_prompt()
            command = _pax_command(Path(settings) / 'settings.db')
        except (ValueError, OSError, KeyError) as error:
            print(f'error: {error}', file=sys.stderr)
            return 2

        try:
            with without_privileges(command, Path(settings)) as isolated:
                # stderr goes straight to the job log, so Pax's own errors and notices read as it wrote them.
                completed = subprocess.run(isolated, input=prompt, stdout=subprocess.PIPE, text=True, check=False)
        except (ValueError, OSError, RuntimeError, subprocess.CalledProcessError) as error:
            print(f'error: could not run the agent without privileges: {error}', file=sys.stderr)
            return 2
    if completed.returncode != 0:
        print(f'error: pax exited with status {completed.returncode}', file=sys.stderr)
        return 1
    output = _answer(completed.stdout)

    if github_output:
        try:
            _append_github_output(github_output, output)
        except OSError as error:
            print(f'error: could not write `GITHUB_OUTPUT`: {error}', file=sys.stderr)
            return 1

    # The log and the job summary are public on a public repository, and Actions doesn't mask a secret
    # reversed or encoded, so they get the same redaction as a mention-mode reply. `result` stays as the
    # model wrote it, for the workflow to handle as untrusted text.
    shown = post.redact(output, post.secret_values(dict(os.environ)))

    if step_summary:
        try:
            _append_step_summary(step_summary, shown)
        except OSError as error:
            print(f'error: could not write `GITHUB_STEP_SUMMARY`: {error}', file=sys.stderr)
            return 1

    print(shown)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
