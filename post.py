"""Post the tracking comment before a mention-mode run and put the answer in it afterwards.

This is the only part of the action that holds a GitHub token, and it runs in steps of its own, so
the agent never has one. It uses only the standard library, and builds each request in a pure function.

`start` decides whether the event is a mention to answer and, if so, posts the tracking comment;
`finish` replaces it with the answer, with secrets redacted and images and outside links defanged first.
Both report through `GITHUB_OUTPUT`.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import urllib.parse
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


REDACTED = '[redacted]'

_SECRET_NAME = re.compile(r'KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL', re.IGNORECASE)
"""Environment variables whose values the answer must not carry, such as `OPENAI_API_KEY` or `PAX_GITHUB_TOKEN`."""

_MIN_SECRET_LENGTH = 8
"""Shorter values, like `true` in a variable named `..._AUTH`, would redact ordinary words."""

_SECRET_CHUNK = 12
"""A run of this many characters from a secret, forwards or backwards, counts as the secret leaking."""

_WELL_KNOWN_TOKENS = re.compile(
    r'\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,}'
    r'|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,}|xox[abposr]-[A-Za-z0-9-]{10,})'
)
"""GitHub, OpenAI and Anthropic, AWS, Google and Slack tokens, whether or not the job holds them."""

_CODE = re.compile(
    r'(^ {0,3}```[^\n]*\n[\s\S]*?^ {0,3}```[ \t]*$|^ {0,3}~~~[^\n]*\n[\s\S]*?^ {0,3}~~~[ \t]*$|`[^`\n]+`)', re.MULTILINE
)
"""Fenced code blocks, which start a line, and code spans: GitHub renders no links or images in them."""

_MARKDOWN_IMAGE = re.compile(r'!\[([^\]]*)\](?:\([^)]*\)|\[[^\]]*\])?')
_HTML_MEDIA = re.compile(r'<\s*(?:img|picture|source|video|audio|iframe|object|embed)\b[^>]*>', re.IGNORECASE)
_HTML_LINK = re.compile(r'<\s*/?\s*a\b[^>]*>', re.IGNORECASE)
_MARKDOWN_LINK = re.compile(r'\[([^\]]*)\]\(\s*<?([^)\s>]+)>?(?:\s+"[^"]*")?\s*\)')
_REFERENCE_DEFINITION = re.compile(r'^( {0,3}\[[^\]]+\]:\s*)<?(\S+?)>?(\s.*)?$', re.MULTILINE)
_BARE_URL = re.compile(r'<?\b(?:https?://|www\.)[^\s<>()]+>?', re.IGNORECASE)

_GITHUB_HOSTS = ('github.com', 'githubusercontent.com')
"""Not `github.io`: anyone can publish a Pages site there."""


def secret_values(environment: dict[str, str]) -> list[str]:
    """The values of the secrets the step can see: the provider credential the workflow passed, and the token."""
    return [
        value
        for name, value in environment.items()
        if _SECRET_NAME.search(name) and len(value.strip()) >= _MIN_SECRET_LENGTH
    ]


def _secret_forms(secret: str) -> set[str]:
    raw = secret.encode()
    return {
        secret,
        secret[::-1],
        base64.b64encode(raw).decode().rstrip('='),
        base64.urlsafe_b64encode(raw).decode().rstrip('='),
        raw.hex(),
        raw.hex().upper(),
        urllib.parse.quote(secret, safe=''),
    }


def redact(text: str, secrets: list[str]) -> str:
    """`text` with every secret, reversed or encoded or any long enough piece of it, and well-known tokens replaced.

    Actions masks secrets in the log but not in a comment, and a model told to leak a key can drop its
    prefix, reverse it or encode it; a run of `_SECRET_CHUNK` characters of it in either direction is caught.
    """
    hidden = [False] * len(text)
    chunks: set[str] = set()
    for secret in secrets:
        for form in _secret_forms(secret):
            for match in re.finditer(re.escape(form), text):
                hidden[match.start() : match.end()] = [True] * len(form)
        for direction in (secret, secret[::-1]):
            chunks.update(direction[i : i + _SECRET_CHUNK] for i in range(len(direction) - _SECRET_CHUNK + 1))
    if chunks:
        for start in range(len(text) - _SECRET_CHUNK + 1):
            if text[start : start + _SECRET_CHUNK] in chunks:
                hidden[start : start + _SECRET_CHUNK] = [True] * _SECRET_CHUNK
    for match in _WELL_KNOWN_TOKENS.finditer(text):
        hidden[match.start() : match.end()] = [True] * (match.end() - match.start())

    parts: list[str] = []
    for index, character in enumerate(text):
        if not hidden[index]:
            parts.append(character)
        elif index == 0 or not hidden[index - 1]:
            parts.append(REDACTED)
    return ''.join(parts)


def _is_github(url: str) -> bool:
    if url.startswith(('#', '/')) and not url.startswith('//'):
        return True
    try:
        host = (urllib.parse.urlsplit(url if '//' in url else f'//{url}').hostname or '').lower()
    except ValueError:
        # Not a URL Python can parse, like `https://[example`: not one of GitHub's, then.
        return False
    return any(host == allowed or host.endswith(f'.{allowed}') for allowed in _GITHUB_HOSTS)


def _unlinked(url: str) -> str:
    return f'`{url.replace("`", "")}`'


def _defang_prose(text: str) -> str:
    # GitHub fetches images as the comment is rendered, so an image URL reaches its host without a click.
    text = _MARKDOWN_IMAGE.sub(lambda m: f'[image: {m.group(1) or "removed"}]', text)
    text = _HTML_MEDIA.sub('[image removed]', text)
    text = _HTML_LINK.sub('', text)

    def link(match: re.Match[str]) -> str:
        label, url = match.group(1), match.group(2)
        return match.group(0) if _is_github(url) else f'{label} ({_unlinked(url)})'

    def definition(match: re.Match[str]) -> str:
        url = match.group(2)
        return match.group(0) if _is_github(url) else f'{match.group(1)}{_unlinked(url)}{match.group(3) or ""}'

    def bare(match: re.Match[str]) -> str:
        url = match.group(0).strip('<>')
        return match.group(0) if _is_github(url) else _unlinked(url)

    text = _MARKDOWN_LINK.sub(link, text)
    text = _REFERENCE_DEFINITION.sub(definition, text)
    # Links and definitions already rewritten sit in code spans now; only the prose between them is left.
    return ''.join(part if index % 2 else _BARE_URL.sub(bare, part) for index, part in enumerate(_CODE.split(text)))


def defang(text: str) -> str:
    """`text` with no images, and no clickable links to hosts other than GitHub's.

    Links keep their text, and their URL shows as code, so the answer loses nothing a reader needs. Code
    blocks and spans are left alone, since GitHub renders neither links nor images in them.
    """
    return ''.join(part if index % 2 else _defang_prose(part) for index, part in enumerate(_CODE.split(text)))


def final_body(result: str, outcome: str, run_url: str, secrets: list[str] | None = None) -> str:
    """What the tracking comment becomes: the answer, or a note linking to the run when it failed.

    The answer is model text going into a public comment, so `secrets` are redacted from it and its
    images and links to other hosts defanged first.
    """
    if outcome != 'success':
        return f'Pax could not answer: the run failed. See [the run]({run_url}) for details.'
    if not result.strip():
        return f'Pax finished without an answer. See [the run]({run_url}).'
    # Redacted last, so markup `defang` strips can't join pieces of a secret back together.
    return truncate(redact(defang(result), secrets or []))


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

    isolated = os.environ.get('PAX_ISOLATE_AGENT', 'true').strip().lower() != 'false'
    if sys.platform == 'darwin' and isolated:
        print(
            '::error::Mention mode runs the agent on text from the issue or pull request, and the action can only '
            'isolate the agent from the rest of the job on Linux. Run mention mode on a Linux runner.'
        )
        return 1
    if not isolated:
        print(
            '::warning::Mention mode is running with isolate-agent: false, so the agent runs as the workflow user '
            'on text anyone who can open an issue or pull request here wrote. That fits only a repository where '
            'all of them are trusted, such as a private one.'
        )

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
    body = final_body(
        os.environ.get('PAX_RESULT', ''),
        os.environ.get('PAX_RUN_OUTCOME', ''),
        run_url,
        secret_values(dict(os.environ)),
    )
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
