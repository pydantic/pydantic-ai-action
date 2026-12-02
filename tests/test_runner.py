"""Tests for the composite action's runner, `runner.py`, running the real `pax` on offline models.

The custom-agent tests run the agents in `tests/fixtures/e2e_agents`, importable the way a workflow's
`pip-install` would make them. The simple path runs Pax's own agent on Pydantic AI's `test` model,
which calls every tool it has, so each test runs in its own temporary directory.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from pytest import CaptureFixture, MonkeyPatch

# The runner is a script at the repository root rather than a package. The runtime equivalent
# is the action running `python3 runner.py`, which puts the script's own directory first.
sys.path.insert(0, str(Path(__file__).parent.parent))

import runner

FIXTURE_AGENTS = Path(__file__).parent / 'fixtures' / 'e2e_agents'

RUNNER_STATE = {
    'GITHUB_ENV': 'env',
    'GITHUB_PATH': 'path',
    'GITHUB_STATE': 'state',
    'ACTIONS_ID_TOKEN_REQUEST_TOKEN': 'oidc-request-token',
    'ACTIONS_ID_TOKEN_REQUEST_URL': 'https://token.actions.example/',
    'ACTIONS_RUNTIME_TOKEN': 'runtime-token',
    'ACTIONS_RUNTIME_URL': 'https://runtime.actions.example/',
    'ACTIONS_CACHE_URL': 'https://cache.actions.example/',
    'ACTIONS_RESULTS_URL': 'https://results.actions.example/',
}

INPUTS = (
    'PAX_AGENT',
    'PAX_MODEL',
    'PAX_PLUGINS',
    'PAX_ARGS',
    'PAX_PROMPT',
    'PAX_PROMPT_FILE',
    'PAX_TRIGGER_PHRASE',
    'PAX_TRUSTED_ASSOCIATIONS',
    'PAX_ISOLATE_AGENT',
    'GITHUB_EVENT_NAME',
    'GITHUB_EVENT_PATH',
)


@pytest.fixture
def inputs(monkeypatch: MonkeyPatch, tmp_path: Path) -> Path:
    """Clear every input the action sets, so each test names only the ones it cares about."""
    for name in (*INPUTS, 'GITHUB_OUTPUT', 'GITHUB_STEP_SUMMARY', 'GITHUB_ACTIONS', 'RUNNER_TEMP', *RUNNER_STATE):
        monkeypatch.delenv(name, raising=False)
    # A developer's own credentials would otherwise reach Pax's providers or tracing: Pax picks a model
    # from whatever sign-in or key it finds, so a test that means to run offline would call a real one.
    for name in list(os.environ):
        if name.endswith(('_API_KEY', '_TOKEN')) or name.startswith(('OTEL_', 'LOGFIRE_')):
            monkeypatch.delenv(name)
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path / '.config'))
    monkeypatch.setenv('XDG_DATA_HOME', str(tmp_path / '.local' / 'share'))
    monkeypatch.setenv('PYTHONPATH', os.pathsep.join(filter(None, (str(FIXTURE_AGENTS), os.environ.get('PYTHONPATH')))))
    monkeypatch.chdir(tmp_path)
    # Never `sudo` on a developer's machine; a GitHub-hosted runner's is the end-to-end job's to check.
    monkeypatch.setattr(runner, '_can_sudo', lambda: False)
    return tmp_path


def test_prompt_input(inputs: Path, monkeypatch: MonkeyPatch):
    monkeypatch.setenv('PAX_PROMPT', 'Review the diff.')
    assert runner._read_prompt() == 'Review the diff.'  # pyright: ignore[reportPrivateUsage]


def test_prompt_file_input(inputs: Path, monkeypatch: MonkeyPatch):
    (inputs / 'prompt.md').write_text('Review the diff.\n')
    monkeypatch.setenv('PAX_PROMPT_FILE', 'prompt.md')
    assert runner._read_prompt() == 'Review the diff.\n'  # pyright: ignore[reportPrivateUsage]


def test_prompt_and_prompt_file_are_exclusive(inputs: Path, monkeypatch: MonkeyPatch):
    monkeypatch.setenv('PAX_PROMPT', 'Review the diff.')
    monkeypatch.setenv('PAX_PROMPT_FILE', 'prompt.md')
    with pytest.raises(ValueError, match='exactly one'):
        runner._read_prompt()  # pyright: ignore[reportPrivateUsage]


def test_prompt_is_required(inputs: Path):
    with pytest.raises(ValueError, match='exactly one'):
        runner._read_prompt()  # pyright: ignore[reportPrivateUsage]


def test_whitespace_prompt_is_no_prompt(inputs: Path, monkeypatch: MonkeyPatch):
    monkeypatch.setenv('PAX_PROMPT', ' \n\t')
    with pytest.raises(ValueError, match='exactly one'):
        runner._read_prompt()  # pyright: ignore[reportPrivateUsage]


def test_whitespace_prompt_file_is_empty(inputs: Path, monkeypatch: MonkeyPatch):
    (inputs / 'blank.md').write_text('\n  \n')
    monkeypatch.setenv('PAX_PROMPT_FILE', 'blank.md')
    with pytest.raises(ValueError, match='is empty'):
        runner._read_prompt()  # pyright: ignore[reportPrivateUsage]


def test_missing_prompt_file(inputs: Path, monkeypatch: MonkeyPatch):
    monkeypatch.setenv('PAX_PROMPT_FILE', 'absent.md')
    with pytest.raises(ValueError, match='could not read prompt file'):
        runner._read_prompt()  # pyright: ignore[reportPrivateUsage]


def test_empty_prompt_file(inputs: Path, monkeypatch: MonkeyPatch):
    (inputs / 'empty.md').write_text('')
    monkeypatch.setenv('PAX_PROMPT_FILE', 'empty.md')
    with pytest.raises(ValueError, match='is empty'):
        runner._read_prompt()  # pyright: ignore[reportPrivateUsage]


def test_command_for_paxs_own_agent(inputs: Path, monkeypatch: MonkeyPatch):
    monkeypatch.setenv('PAX_MODEL', 'openai:gpt-6.1-sol')
    monkeypatch.setenv('PAX_PLUGINS', 'web-search\nfetch')
    monkeypatch.setenv('PAX_ARGS', "--request-limit 5 --worktree 'my review'")

    command = runner._pax_command(inputs / 'settings.db')  # pyright: ignore[reportPrivateUsage]

    assert Path(command[0]).name == 'pax'
    assert command[1:] == [
        '--database',
        str(inputs / 'settings.db'),
        '-p',
        '-',
        '-m',
        'openai:gpt-6.1-sol',
        '-x',
        'web-search',
        '-x',
        'fetch',
        '--request-limit',
        '5',
        '--worktree',
        'my review',
    ]


def test_command_for_your_own_agent(inputs: Path, monkeypatch: MonkeyPatch):
    monkeypatch.setenv('PAX_AGENT', 'e2e_agents:forging')

    command = runner._pax_command(inputs / 'settings.db')  # pyright: ignore[reportPrivateUsage]

    assert command[1:] == ['--database', str(inputs / 'settings.db'), '-p', '-', '-a', 'e2e_agents:forging']


def test_paxs_own_agent_needs_a_model(inputs: Path):
    """Pax has no model of its own to fall back on, and the action doesn't pick one for you."""
    with pytest.raises(ValueError, match='set `model`'):
        runner._pax_command(inputs / 'settings.db')  # pyright: ignore[reportPrivateUsage]


def test_plugins_are_for_paxs_own_agent(inputs: Path, monkeypatch: MonkeyPatch):
    monkeypatch.setenv('PAX_AGENT', 'e2e_agents:forging')
    monkeypatch.setenv('PAX_PLUGINS', 'web-search')
    with pytest.raises(ValueError, match='`plugins` load into Pax'):
        runner._pax_command(inputs / 'settings.db')  # pyright: ignore[reportPrivateUsage]


def test_run_paxs_own_agent(inputs: Path, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]):
    monkeypatch.setenv('PAX_MODEL', 'test')
    monkeypatch.setenv('PAX_PROMPT', 'Review the diff.')
    monkeypatch.setenv('GITHUB_OUTPUT', str(inputs / 'output'))
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(inputs / 'summary'))

    assert runner.main() == 0

    output = capsys.readouterr().out.removesuffix('\n')
    assert output
    published = (inputs / 'output').read_text()
    delimiter = published.splitlines()[0].removeprefix('result<<')
    assert published == f'result<<{delimiter}\n{output}\n{delimiter}\n'
    assert (inputs / 'summary').read_text() == f'{output}\n'


def test_run_your_own_agent(inputs: Path, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]):
    """The agent carries its own model, so it runs without the `model` input."""
    monkeypatch.setenv('PAX_AGENT', 'e2e_agents:forging')
    monkeypatch.setenv('PAX_PROMPT', 'Review the diff.')
    monkeypatch.setenv('GITHUB_OUTPUT', str(inputs / 'output'))

    assert runner.main() == 0

    answer = 'first line\n::error::forged\nEOF\nresult=forged'
    assert capsys.readouterr().out == f'{answer}\n'
    lines = (inputs / 'output').read_text().splitlines()
    assert lines[1:-1] == answer.splitlines()
    assert lines[-1] == lines[0].removeprefix('result<<')


def test_run_your_own_agent_with_a_model(inputs: Path, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]):
    monkeypatch.setenv('PAX_AGENT', 'e2e_agents:modelless')
    monkeypatch.setenv('PAX_MODEL', 'test')
    monkeypatch.setenv('PAX_PROMPT', 'Review the diff.')

    assert runner.main() == 0
    assert capsys.readouterr().out == 'success (no tool calls)\n'


def test_run_your_own_agent_without_any_model(inputs: Path, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]):
    """Neither the agent nor the input names a model, so Pax fails and says why on stderr."""
    monkeypatch.setenv('PAX_AGENT', 'e2e_agents:modelless')
    monkeypatch.setenv('PAX_PROMPT', 'Review the diff.')

    assert runner.main() == 1
    assert 'error: pax exited with status' in capsys.readouterr().err


def test_run_with_an_unimportable_agent(inputs: Path, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]):
    monkeypatch.setenv('PAX_AGENT', 'absent_module:agent')
    monkeypatch.setenv('PAX_PROMPT', 'Review the diff.')

    assert runner.main() == 1
    assert 'error: pax exited with status' in capsys.readouterr().err


def test_run_without_prompt(inputs: Path, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]):
    monkeypatch.setenv('PAX_MODEL', 'test')

    assert runner.main() == 2
    assert 'error: set exactly one of `prompt` and `prompt-file`' in capsys.readouterr().err


def test_run_with_unwritable_github_output(inputs: Path, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]):
    monkeypatch.setenv('PAX_AGENT', 'e2e_agents:forging')
    monkeypatch.setenv('PAX_PROMPT', 'Review the diff.')
    monkeypatch.setenv('GITHUB_OUTPUT', str(inputs / 'absent' / 'output'))

    assert runner.main() == 1
    assert 'error: could not write `GITHUB_OUTPUT`' in capsys.readouterr().err


def test_run_with_unwritable_step_summary(inputs: Path, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]):
    monkeypatch.setenv('PAX_AGENT', 'e2e_agents:forging')
    monkeypatch.setenv('PAX_PROMPT', 'Review the diff.')
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(inputs / 'absent' / 'summary'))

    assert runner.main() == 1
    assert 'error: could not write `GITHUB_STEP_SUMMARY`' in capsys.readouterr().err


def test_log_and_summary_are_redacted(inputs: Path, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]):
    """The answer in the log and the job summary has secrets redacted; `result` keeps what the model wrote."""
    key = 'sk-leak-Zq81mXv0Lr4TfWb9Kc2Hn7Ys'
    monkeypatch.setenv('LEAKED_API_KEY', key)
    monkeypatch.setenv('PAX_AGENT', 'e2e_agents:leaking')
    monkeypatch.setenv('PAX_PROMPT', 'Review the diff.')
    monkeypatch.setenv('GITHUB_OUTPUT', str(inputs / 'output'))
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(inputs / 'summary'))

    assert runner.main() == 0

    assert 'The key is [redacted].' in capsys.readouterr().out
    assert (inputs / 'summary').read_text() == 'The key is [redacted].\n'
    assert key in (inputs / 'output').read_text()


def test_multiline_output_is_published_whole(inputs: Path, monkeypatch: MonkeyPatch):
    """A delimited value keeps a model's line breaks, which a `name=value` output would not."""
    runner._append_github_output(str(inputs / 'output'), 'first\nsecond')  # pyright: ignore[reportPrivateUsage]

    lines = (inputs / 'output').read_text().splitlines()
    assert lines[1:3] == ['first', 'second']
    assert lines[3] == lines[0].removeprefix('result<<')


def test_output_cannot_forge_workflow_commands(inputs: Path, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]):
    """A model that answers with workflow commands gets printed as text, not obeyed."""
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    monkeypatch.setenv('PAX_AGENT', 'e2e_agents:forging')
    monkeypatch.setenv('PAX_PROMPT', 'Review the diff.')

    assert runner.main() == 0

    lines = capsys.readouterr().out.strip().splitlines()
    token = lines[0].removeprefix('::stop-commands::')
    assert lines[0] == f'::stop-commands::{token}'
    assert lines[-1] == f'::{token}::'
    # The forged commands are still there, inert, between the markers.
    assert lines[1:-1] == ['first line', '::error::forged', 'EOF', 'result=forged']


def test_errors_cannot_forge_workflow_commands(inputs: Path, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]):
    """An error can carry text the model wrote, so it is printed inside the stop markers too."""
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    monkeypatch.setenv('PAX_PROMPT', 'Review the diff.')

    assert runner.main() == 2

    captured = capsys.readouterr()
    lines = captured.out.strip().splitlines()
    token = lines[0].removeprefix('::stop-commands::')
    assert lines == [f'::stop-commands::{token}', f'::{token}::']
    assert 'error: set `model`' in captured.err


def test_agent_cannot_see_runner_state(inputs: Path, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]):
    """The runner's command files and tokens are gone before Pax starts, and still get written after."""
    for name, value in RUNNER_STATE.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv('GITHUB_OUTPUT', str(inputs / 'output'))
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(inputs / 'summary'))
    # Pax's live environment only: pytest's own starting environment, under `/proc`, holds whatever the
    # CI runner gave it, which the action's `exec env -u` keeps out and the end-to-end job checks.
    monkeypatch.setenv('PAX_AGENT', 'e2e_agents:peeking')
    monkeypatch.setenv('PAX_PROMPT', 'Review the diff.')

    assert runner.main() == 0

    assert 'live: nothing' in capsys.readouterr().out
    assert (inputs / 'output').read_text().startswith('result<<EOF_')
    assert (inputs / 'summary').read_text()


def test_isolate_agent_false_runs_the_command_as_is(inputs: Path, monkeypatch: MonkeyPatch):
    monkeypatch.setenv('PAX_ISOLATE_AGENT', 'false')
    with runner.without_privileges(['pax'], inputs) as command:
        assert command == ['pax']


@pytest.mark.skipif(sys.platform != 'linux', reason='setpriv is Linux-only')
def test_without_sudo_the_agent_still_gets_no_new_privs(inputs: Path):
    with runner.without_privileges(['grep', 'NoNewPrivs', '/proc/self/status'], inputs) as command:
        status = subprocess.run(command, capture_output=True, text=True, check=True)
    assert status.stdout.split() == ['NoNewPrivs:', '1']


def test_the_agent_user_starts_under_setpriv_and_gets_its_environment_back(inputs: Path):
    """`sudo` starts `setpriv` as the agent user; the saved environment is restored after it."""
    environment_file = inputs / 'environment.json'
    environment_file.write_text(json.dumps({'PATH': os.environ['PATH'], 'PAX_TEST_SECRET': 'kept'}))

    command = runner.linux_isolation(1234, 65534, environment_file, ['pax', '-p', '-'])

    separator = command.index('--')
    assert command[:3] == ['sudo', '-n', 'setpriv']
    assert {'--reuid=1234', '--regid=65534', '--clear-groups', '--no-new-privs'} <= set(command[3:separator])
    assert command[-3:] == ['pax', '-p', '-']

    # What runs once `setpriv` has switched users: the restore step, here started directly.
    restore = command[separator + 1 : -3]
    shown = subprocess.run(
        [*restore, sys.executable, '-c', 'import os; print(os.environ["PAX_TEST_SECRET"])'],
        env={'PATH': os.environ['PATH']},
        capture_output=True,
        text=True,
        check=True,
    )
    assert shown.stdout == 'kept\n'
    assert not environment_file.exists()


def test_the_agent_user_gets_its_own_home(inputs: Path):
    environment = {'HOME': '/home/runner', 'XDG_CONFIG_HOME': '/home/runner/.config', 'OPENAI_API_KEY': 'sk-x'}
    assert runner.agent_environment(environment, 'pax-agent-1a2b3c4d', inputs / 'home') == {
        'HOME': str(inputs / 'home'),
        'USER': 'pax-agent-1a2b3c4d',
        'LOGNAME': 'pax-agent-1a2b3c4d',
        'OPENAI_API_KEY': 'sk-x',
    }


def test_isolate_agent_needs_linux_or_macos(inputs: Path, monkeypatch: MonkeyPatch):
    monkeypatch.setattr(runner.sys, 'platform', 'win32')
    with pytest.raises(ValueError, match='supported on Linux and macOS'):
        with runner.without_privileges(['pax'], inputs):
            pass


def test_world_writable_finds_what_anyone_may_write_without_following_links(tmp_path: Path):
    shared = tmp_path / 'shared'
    shared.mkdir()
    shared.chmod(0o777)
    (shared / 'module.py').write_text('')
    (shared / 'module.py').chmod(0o666)
    (tmp_path / 'private').mkdir()
    (tmp_path / 'link').symlink_to(shared)

    assert sorted(runner.world_writable(tmp_path)) == [str(shared), str(shared / 'module.py')]


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True)


def test_persisted_git_credentials(tmp_path: Path):
    _git('init', '-q', cwd=tmp_path)
    assert runner.persisted_git_credentials(tmp_path) == []

    _git('config', 'http.https://github.com/.extraheader', 'AUTHORIZATION: basic eA==', cwd=tmp_path)
    assert runner.persisted_git_credentials(tmp_path) == ['http.https://github.com/.extraheader']


def test_persisted_git_credentials_follow_includes(tmp_path: Path):
    """`actions/checkout` can keep the credential in a file the checkout's config includes."""
    (tmp_path / 'credentials.config').write_text('[credential]\n\thelper = store\n')
    _git('init', '-q', 'repo', cwd=tmp_path)
    _git('config', 'include.path', str(tmp_path / 'credentials.config'), cwd=tmp_path / 'repo')
    assert runner.persisted_git_credentials(tmp_path / 'repo') == ['credential.helper']


def test_no_git_credentials_outside_a_repository(tmp_path: Path):
    assert runner.persisted_git_credentials(tmp_path) == []


def test_the_agent_does_not_run_with_a_persisted_git_credential(inputs: Path):
    _git('init', '-q', cwd=inputs)
    _git('config', 'http.https://github.com/.extraheader', 'AUTHORIZATION: basic eA==', cwd=inputs)
    with pytest.raises(ValueError, match='persist-credentials: false'):
        with runner.without_privileges(['pax'], inputs):
            pass


def test_git_fingerprint_sees_a_replaced_or_changed_git_directory(tmp_path: Path):
    _git('init', '-q', cwd=tmp_path)
    git_dir = tmp_path / '.git'
    before = runner.git_fingerprint(git_dir)
    assert runner.git_fingerprint(git_dir) == before

    (git_dir / 'hooks' / 'post-checkout').write_text('#!/bin/sh\n')
    assert runner.git_fingerprint(git_dir) != before
    (git_dir / 'hooks' / 'post-checkout').unlink()
    assert runner.git_fingerprint(git_dir) == before

    _git('config', 'core.fsmonitor', 'true', cwd=tmp_path)
    assert runner.git_fingerprint(git_dir) != before
    _git('config', '--unset', 'core.fsmonitor', cwd=tmp_path)

    # The same contents under a new inode: renamed away, and a copy put in its place.
    git_dir.rename(tmp_path / '.git-old')
    shutil.copytree(tmp_path / '.git-old', git_dir, symlinks=True)
    assert runner.git_fingerprint(git_dir) != before

    shutil.rmtree(git_dir)
    git_dir.write_text('gitdir: elsewhere\n')
    assert runner.git_fingerprint(git_dir) != before
    git_dir.unlink()
    assert runner.git_fingerprint(git_dir) is None


def test_git_fingerprint_does_not_open_a_fifo(tmp_path: Path):
    os.mkfifo(tmp_path / '.git')
    assert runner.git_fingerprint(tmp_path / '.git') is not None


def test_git_entries_finds_every_git_directory_or_file(tmp_path: Path):
    _git('init', '-q', cwd=tmp_path)
    (tmp_path / 'sub' / 'deeper').mkdir(parents=True)
    (tmp_path / 'sub' / 'deeper' / '.git').write_text('gitdir: elsewhere\n')
    (tmp_path / 'other' / '.git' / 'hooks').mkdir(parents=True)

    assert runner.git_entries(tmp_path) == {
        str(tmp_path / '.git'),
        str(tmp_path / 'sub' / 'deeper' / '.git'),
        str(tmp_path / 'other' / '.git'),
    }
