"""Post the tracking comment before a mention-mode run and put the answer in it afterwards.

This is the only part of the action that holds a GitHub token, and it runs in steps of its own, so
the agent never has one. It uses only the standard library, and builds each request in a pure function.

`start` decides whether the event is a mention to answer and, if so, posts the tracking comment;
`finish` replaces it with the answer. Both report through `GITHUB_OUTPUT`.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# `python3 -I` leaves the script's own directory off `sys.path`; this is the action's directory, not the checkout.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import mention

MAX_COMMENT_LENGTH = 60000
"""GitHub rejects a comment over 65536 characters; this leaves room for the note that says it was cut."""

TRACKING_TEXT = 'Pax is working on it…'


@dataclass(frozen=True)
class Call:
    """An HTTP request to the GitHub API."""

    method: str
    url: str
    body: dict[str, str]


def create_comment_call(api_url: str, repository: str, number: int, body: str) -> Call:
    """The request that comments on an issue or pull request; both take comments through the issues API."""
    return Call('POST', f'{api_url.rstrip("/")}/repos/{repository}/issues/{number}/comments', {'body': body})


def edit_comment_call(api_url: str, repository: str, comment_id: str, body: str) -> Call:
    """The request that replaces the text of a comment."""
    return Call('PATCH', f'{api_url.rstrip("/")}/repos/{repository}/issues/comments/{comment_id}', {'body': body})


def truncate(answer: str) -> str:
    """The answer, cut with a note when it is too long for a comment."""
    if len(answer) <= MAX_COMMENT_LENGTH:
        return answer
    return answer[:MAX_COMMENT_LENGTH].rstrip() + '\n\n_The answer was too long for a comment and was cut here._'


def final_body(result: str, outcome: str, run_url: str) -> str:
    """What the tracking comment becomes: the answer, or a note linking to the run when it failed."""
    if outcome != 'success':
        return f'Pax could not answer: the run failed. See [the run]({run_url}) for details.'
    if not result.strip():
        return f'Pax finished without an answer. See [the run]({run_url}).'
    return truncate(result)


def send(call: Call, token: str) -> dict[str, Any]:
    """Send the request and return the JSON the API answered with."""
    request = urllib.request.Request(
        call.url,
        data=json.dumps(call.body).encode(),
        method=call.method,
        headers={
            'Authorization': f'Bearer {token}',
            'Accept': 'application/vnd.github+json',
            'Content-Type': 'application/json',
            'User-Agent': 'pydantic-ai-pax-action',
            'X-GitHub-Api-Version': '2022-11-28',
        },
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        result: dict[str, Any] = json.load(response)
    return result


def _set_output(name: str, value: str) -> None:
    """Publish an output. Only ids and booleans go through here: nothing a model or a person wrote."""
    path = os.environ.get('GITHUB_OUTPUT')
    if path:
        with Path(path).open('a', encoding='utf-8') as output_file:
            output_file.write(f'{name}={value}\n')


def start() -> int:
    """Decide whether to run, and post the tracking comment when the event is a mention to answer."""
    event_name = os.environ.get('GITHUB_EVENT_NAME', '')
    if event_name not in mention.MENTION_EVENTS:
        _set_output('skipped', 'false')
        return 0

    event = mention.load_event(os.environ['GITHUB_EVENT_PATH'])
    prompt = mention.decide(
        event_name,
        event,
        os.environ.get('PAX_TRIGGER_PHRASE', ''),
        os.environ.get('PAX_TRUSTED_ASSOCIATIONS', ''),
    )
    if prompt is None:
        print(
            f'::notice::Skipped: the {event_name} event has no mention of the trigger phrase from a trusted, '
            'non-bot author.'
        )
        _set_output('skipped', 'true')
        return 0

    call = create_comment_call(
        os.environ['GITHUB_API_URL'],
        os.environ['GITHUB_REPOSITORY'],
        mention.issue_number(event_name, event),
        TRACKING_TEXT,
    )
    comment = send(call, os.environ['PAX_GITHUB_TOKEN'])
    _set_output('skipped', 'false')
    _set_output('comment-id', str(comment['id']))
    return 0


def finish() -> int:
    """Edit the tracking comment into the answer, or into a note that the run failed."""
    run_url = f'{os.environ["GITHUB_SERVER_URL"]}/{os.environ["GITHUB_REPOSITORY"]}/actions/runs/{os.environ["GITHUB_RUN_ID"]}'
    body = final_body(os.environ.get('PAX_RESULT', ''), os.environ.get('PAX_RUN_OUTCOME', ''), run_url)
    call = edit_comment_call(
        os.environ['GITHUB_API_URL'], os.environ['GITHUB_REPOSITORY'], os.environ['PAX_COMMENT_ID'], body
    )
    send(call, os.environ['PAX_GITHUB_TOKEN'])
    return 0


def main(argv: list[str]) -> int:
    """Run `start` or `finish`."""
    commands = {'start': start, 'finish': finish}
    if len(argv) != 2 or argv[1] not in commands:
        print('usage: post.py start|finish', file=sys.stderr)
        return 2
    return commands[argv[1]]()


if __name__ == '__main__':
    raise SystemExit(main(sys.argv))
