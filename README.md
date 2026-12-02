# Pydantic AI Pax

Run [Pax](https://pydantic.dev/docs/ai/pax/), the Pydantic AI coding agent, as a step in a GitHub
Actions workflow, or run an [agent](https://pydantic.dev/docs/ai/core-concepts/agent/) of your own
through it. Pax gets one prompt, runs headless, and gives you back what it said as the step's
`result` output. Pax's own agent needs no Pydantic AI code: a model and a prompt are enough.

```yaml
- uses: pydantic/pax-action@<full commit SHA>
  with:
    model: openai:gpt-6.1-sol
    prompt: Point out anything unclear in README.md.
  env:
    OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}
```

The action is at version 0, like Pax: an input may still change between `v0.x` releases, and `v1`
ships together with Pax 1.0. Pin it to a full commit SHA.

[GitHub Actions](https://pydantic.dev/docs/ai/integrations/github-actions/) in the Pydantic AI docs
covers when to use this action and when to use
[GitHub Agentic Workflows](https://pydantic.dev/docs/ai/harness/gh-aw/) instead.

## Security

> [!WARNING]
> The agent runs on the runner as the workflow user, not in a sandbox, and Pax's own agent can
> run commands. Anything the job can reach, the model can reach. Use this action only when
> **everything the agent is given is trusted**: the prompt, the checkout, the agent it runs, and the
> packages `pip-install` installs, which run their own build code with the provider credential
> already in the environment. A branch counts as untrusted if anyone you wouldn't hand the
> credential to can push to it. When any of these can come from someone else — an issue, a comment,
> a pull request from a fork — use [GitHub Agentic Workflows](https://pydantic.dev/docs/ai/harness/gh-aw/),
> which runs the agent behind an egress firewall, keeps credentials out of its reach, and writes back
> through safe outputs.

In a workflow that runs this action:

- **Keep `permissions:` at the minimum** the job needs, and don't pass `GITHUB_TOKEN` to the step.
- **Check out with `persist-credentials: false`**, so the checkout doesn't leave a credential on
  disk for the agent to read. With `isolate-agent` on, the action refuses to run the agent when the
  checkout's git config keeps one.
- **Guard `pull_request` jobs to your own repository's branches.** A fork's pull request gets no
  secrets, so the step would fail anyway, and its prompt and code are the attacker's. To make a
  person approve each run, put the job in an
  [environment](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments)
  with required reviewers.
- **Pass the provider credential in the step's `env:`**, not an input. The action takes no API key
  input, so a key never travels through an input a failure could echo.
- **Treat `result` as untrusted text.** It is whatever the model wrote. Pass it to a later step
  through `env:`, a file or stdin, never as `${{ steps.<id>.outputs.result }}` inside a `run:`
  script, where it would be executed as shell.
- **Keep privileged steps out of the agent's job.** Anything that needs write access or a deploy
  credential belongs in a separate job that runs after this one, reading `result` from its output.
- **Never use `pull_request_target`** to hand this action secrets on a fork's pull request.

What the action and Pax do on their side:

- **Workflow commands are stopped for the whole run.** From before Pax starts until after the last
  line is printed, the runner reads the step's output as text, so a model that gets `::add-mask::`
  or `::error::` printed — in its answer, an error message, or anything a tool prints — isn't
  obeyed.
- **The `result` output is delimited with a random token**, so an answer can't end it early or
  forge a second output.
- **On Linux, the agent runs as its own user.** GitHub-hosted runners give the workflow user
  passwordless `sudo`, which would let a command read the runner's memory, where the job's
  `GITHUB_TOKEN` and the secrets the job uses are, and anything running as the workflow user could
  change a file a later step runs, such as this action's own scripts or the Python interpreter. So
  the action creates a user for the run and starts the agent as it, with `no_new_privs`, which stops
  `sudo` and every other setuid program, with no supplementary groups, so the Docker socket is out
  of reach, and with no capabilities. It can read and write the working directory, and read what
  the workflow user's other files let anyone read; the runner's tool cache, which anyone may write on
  hosted runners, and the checkout's `.git` directory, where a planted hook would run in a later
  git step, stay read-only to it; if the git directory is replaced or its config or hooks change
  anyway, the run fails. Once it is done, anything it left running is killed, what it
  created is handed back to the workflow user, and the user is deleted; if a process can't be
  stopped, the run fails and the user and its files are left for you to inspect. The steps after
  it keep `sudo`.
  Without passwordless `sudo`, there is no other user to switch to, and the agent only gets
  `no_new_privs`. `isolate-agent: false` turns all of this off.
- **On macOS, the workflow user loses `sudo` for the rest of the job**, so the agent can't read the
  runner's memory, but it still runs as the workflow user and can change files later steps run.
  So the action doesn't answer mentions on macOS, and you shouldn't give later steps in the job a
  write token there.
- **The runner's command files and tokens are kept out of the agent's environment.** Pax is started without
  `GITHUB_ENV`, `GITHUB_PATH`, `GITHUB_STATE`, the OIDC token request variables, or the cache and
  runtime tokens, so no command it runs can find them, not even in a process's starting
  environment under `/proc`, and none can plant a variable or a binary for later steps or mint an
  OIDC token. CI checks this on every change with an agent that searches its own environment and
  every ancestor's. The output and job summary paths are the exception: the runner needs them to
  publish the answer, so the most a command can do with them is add to this step's own output and
  summary.
- **The checkout's own Pax settings are not applied.** Pax doesn't trust a directory until someone
  answers its question at a prompt, and nobody does on a runner, so settings committed to the
  repository can't change what Pax does. It says so on stderr.
- **Pax's settings last for one run.** They live in a temporary directory, so nothing carries over
  to a later job on a self-hosted runner.
- **The provider credential stays reachable.** The agent needs it, so it is in Pax's environment,
  and a command can read it there. The runner doesn't limit the network, so a command can also send
  it anywhere; keeping the key out of the agent's reach behind a proxy, or an egress allowlist, is not
  implemented. Credentials in files, such as a Google service account JSON or `~/.aws`, are as
  reachable as the environment, and the answer's redaction only knows the values of variables.
- **Inputs reach the scripts through the environment**, never through `${{ }}` in a `run:` block,
  and the prompt reaches Pax on stdin.
- **Python runs in isolated mode** while the action installs packages, so files in the checkout
  can't stand in for pip's modules.

Exchanging a GitHub OIDC token for short-lived provider credentials is not implemented.

## A pull request summary

```yaml
name: Summarize the pull request

on:
  pull_request:

permissions:
  contents: read

jobs:
  summarize:
    if: github.event.pull_request.head.repo.full_name == github.repository
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v6
        with:
          # The merge commit and both its parents, so `git diff HEAD^1 HEAD` is the pull
          # request's change. The default depth of 1 leaves the agent nothing to diff against.
          fetch-depth: 2
          persist-credentials: false

      - id: pax
        uses: pydantic/pax-action@<full commit SHA>
        with:
          model: openai:gpt-6.1-sol
          prompt: Summarize the pull request from git diff HEAD^1 HEAD.
        env:
          OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}

      - name: Use the result
        env:
          SUMMARY: ${{ steps.pax.outputs.result }}
        run: printf '%s\n' "$SUMMARY"
```

## Mention mode

On an `issue_comment`, `pull_request_review_comment` or `issues` event, the action answers when someone
mentions it, as `claude-code-action` does, without passing a GitHub write token to the agent. The action
posts a "working on it" comment, runs the agent, and edits that comment into the agent's answer.

```yaml
name: Ask Pax

on:
  issue_comment:
    types: [created]
  pull_request_review_comment:
    types: [created]
  issues:
    types: [opened]

permissions:
  contents: read
  issues: write
  pull-requests: write

jobs:
  pax:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v6
        with:
          persist-credentials: false

      - uses: pydantic/pax-action@<full commit SHA>
        with:
          model: openai:gpt-6.1-sol
          # Optional: standing instructions, put before the mention.
          prompt: Answer briefly, and cite the files you read.
        env:
          OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}
```

- **Linux only.** On macOS the agent can't be isolated from the rest of the job (see
  [Security](#security)), so a mention fails the run with an error instead of being answered, unless
  `isolate-agent` is `false`.
- **`isolate-agent: false` fits only a repository where everyone who can open an issue or pull
  request is trusted, such as a private one.** Their text reaches the agent, which then runs as the
  workflow user, on any runner. The action prints a warning whenever mention mode runs that way.
- **The trigger.** A new comment (or, for `issues`, a new issue's body) must contain `trigger-phrase`,
  `@pax` by default. Editing a comment doesn't run it again, and comments by bots never run it.
- **Trusted authors only.** The author's `author_association` must be in `trusted-associations`,
  `OWNER MEMBER COLLABORATOR` by default. A mention from anyone else is skipped, however it is worded.
  Widening the list lets those people steer an agent that runs commands with your provider credential.
- **Someone else's issue is still their text.** Mentioning `@pax` on an issue or pull request
  someone outside the repository opened puts their title and description in the prompt, next to
  your mention, for an agent that runs commands with your provider credential. The prompt marks it
  as user-provided content and tells the agent not to take directions from it, which makes an
  injection harder but doesn't rule it out. Mention it only where you'd run the agent on that text
  yourself.
- **Skipped runs.** With no trigger phrase, an untrusted author or a bot, the action prints a notice,
  sets `skipped` to `true`, leaves `result` empty and never runs Pax.
- **The prompt** is built from the event: the repository, the issue or pull request number and title,
  its description, and the comment with the trigger phrase kept. It sits in a section marked as
  user-provided content. `prompt` or `prompt-file`, if set, go before it as standing instructions;
  on other events they stay required.
- **The token goes to the reply steps, not the agent.** `github-token`, `${{ github.token }}` by
  default, goes only to the two small steps outside the agent's process that post and edit the
  comment. With `isolate-agent` on, the agent runs as its own user and can't reach the token or
  change those steps. A reply to a review comment goes to the pull request's conversation, not
  inline. The answer is cut at 60000 characters,
  and a failed run edits the comment into a note linking to the run.
- **The answer is cleaned before it is posted, which makes leaking a secret through it harder, not
  impossible.** The reply step replaces the value of every secret-looking variable it can see
  (`*KEY*`, `*TOKEN*`, `*SECRET*`, `*PASSWORD*`, `*CREDENTIAL*`), including the provider credential
  passed in the step's `env:`, whether it appears whole, reversed, base64, hex or URL-encoded, or as a
  long enough piece of it, along with well-known token formats. A model set on leaking one can still
  encode it some other way. Images are removed, since GitHub fetches them as the comment renders, and
  links to hosts other than GitHub's show their URL as code instead of being clickable. The answer
  in the log and the job summary is redacted the same way; the `result` output is not. A re-run with
  step debug logging prints outputs, and passing `result` on as a job output masks only a secret's
  exact value, so a transformed one survives both.
- The checkout is the default branch for `issue_comment` and `issues` events, not the pull request's
  head. The agent reads what is checked out and what the event says; it can't push or comment itself.

Our own reviewers use [GitHub Agentic Workflows](https://pydantic.dev/docs/ai/harness/gh-aw/) instead,
which also covers mentions from people outside the repository.

## Pax's own agent

Without `agent`, the action runs Pax's own agent, which reads and edits files and runs commands. It
needs `model`: the action doesn't pick a model for you. Pax loads its default plugins; `plugins`
adds more for this run, and `pax-args` passes any other `pax` option:

```yaml
- uses: pydantic/pax-action@<full commit SHA>
  with:
    model: anthropic:claude-sonnet-5-5
    plugins: web-search
    pax-args: --request-limit 50
    prompt-file: .github/prompts/triage.md
  env:
    ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}
```

## Your own agent

To run your own [`Agent`](https://pydantic.dev/docs/ai/core-concepts/agent/) through Pax, name it as
`module:attribute` and install the project that defines it with `pip-install`. Pax runs it as it is,
without Pax's plugins, and keeps the agent's own model unless `model` is set:

```yaml
- uses: pydantic/pax-action@<full commit SHA>
  with:
    agent: my_project.agents:reviewer
    prompt: Review the current checkout.
    pip-install: .
  env:
    OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}
```

## Versions

`pydantic-ai-pax` is pinned to the exact release each version of the action was tested with, so a
workflow that pins the action to a commit gets the same agent code on every run; set `pax-version`
to pick another. Each Pax release pins the exact `pydantic-ai-slim` and Harness it was released
with, and the action installs them in the same `pip` call, with the `openai`, `anthropic`, `google`
and `spec` extras. Any other provider is a `pip-install` away.

## Inputs

| Input | Default | Description |
|---|---|---|
| `prompt` | | The prompt to send. Set exactly one of `prompt` and `prompt-file`; in mention mode, either is optional standing instructions. |
| `prompt-file` | | A prompt file, read relative to `working-directory`. |
| `model` | | A [model](https://pydantic.dev/docs/ai/models/overview/) such as `openai:gpt-6.1-sol`. Required for Pax's own agent; with `agent`, overrides the agent's own model. |
| `plugins` | | Pax plugins to load for this run, beyond its defaults, separated by spaces or newlines. Not used with `agent`. |
| `agent` | | Your own agent instead of Pax's, as `module:attribute`. |
| `pax-args` | | Further `pax` arguments, split as a shell would. |
| `pax-version` | `0.77.0` | The exact `pydantic-ai-pax` version to install. |
| `python-version` | `3.12` | The Python Pax runs on, 3.11 or later. |
| `pip-install` | | Extra space-separated packages, such as the project your agent lives in. |
| `working-directory` | `.` | The directory packages are installed from and the agent runs in. |
| `trigger-phrase` | `@pax` | In mention mode, the text a comment or issue must contain for the action to answer it. |
| `trusted-associations` | `OWNER MEMBER COLLABORATOR` | In mention mode, the author associations whose mentions are answered, separated by spaces. |
| `isolate-agent` | `true` | On Linux, run the agent as its own user, unable to use `sudo`, setuid programs or the Docker socket. On macOS, take `sudo` away for the rest of the job and refuse mention mode. See [Security](#security). |
| `github-token` | `${{ github.token }}` | In mention mode, the token that posts and edits the reply comment. Only those two steps get it, never the agent. |

## Outputs

| Output | Description |
|---|---|
| `result` | The agent's answer, as text; output that is not text is JSON. It is also printed to the log and written to the job summary. Empty when the run was skipped. |
| `skipped` | `true` when a mention was skipped: no trigger phrase, an author who is not trusted, or a bot. |
| `comment-id` | The id of the reply comment, in mention mode when the agent ran. |

## Observability

Pax's own agent is traced by Pax's observability plugin, which stays off until it is configured, so
a `LOGFIRE_TOKEN` meant for another project never receives a run's prompts or files. Your own agent
runs without Pax's plugins, so configure [Logfire](https://pydantic.dev/logfire) in its module if you
want it traced.

## Runners

Linux and macOS runners; mention mode needs Linux. Windows is not supported.

## License

[MIT](LICENSE).
