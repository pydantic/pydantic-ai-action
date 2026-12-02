"""Run Pax headless, for the composite action defined in `action.yml`.

The action passes every input through the environment rather than as arguments, so a prompt that
starts with a dash or spans several lines needs no quoting rules of its own. The prompt reaches Pax
on stdin, so a long prompt file isn't cut short by the limit on a single command-line argument.
"""

from __future__ import annotations

import os
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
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

        # stderr goes straight to the job log, so Pax's own errors and notices read as it wrote them.
        completed = subprocess.run(command, input=prompt, stdout=subprocess.PIPE, text=True, check=False)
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
