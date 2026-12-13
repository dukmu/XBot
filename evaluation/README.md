# XBot Inspect Evaluation

This is an independent Inspect AI project. It evaluates Agent frameworks through
their public ACP commands and does not import XBot runtime internals.

## Setup

Install Docker and make sure the current user can run it. Install the small
host-side runner environment from the repository root:

```bash
uv sync --project evaluation
```

Build the evaluation image before running the runner:

```bash
docker build \
  -f evaluation/docker/Dockerfile -t xbot-evaluation:local \
  --build-arg USER_ID="$(id -u)" \
  --build-arg GROUP_ID="$(id -g)" .
```

`APT_MIRROR` overrides the Ubuntu package mirror. `PIP_MIRROR` configures
both pip and uv for package installation inside the evaluation container.
The runner never builds or pulls an image implicitly. The image installs XBot
and the evaluation adapter in editable mode against `/opt/xbot`; at runtime the
runner bind-mounts the current repository at that path. Source changes therefore
do not require rebuilding the dependency image.

On Linux, a proxy reachable through the default Docker bridge can be enabled
for the image build with Docker's predefined proxy arguments:

```bash
docker build \
    -f evaluation/docker/Dockerfile \
    -t xbot-evaluation:local \
    --build-arg USER_ID="$(id -u)" \
    --build-arg GROUP_ID="$(id -g)" \
    --build-arg HTTP_PROXY="http://172.17.0.1:10808" \
    --build-arg HTTPS_PROXY="http://172.17.0.1:10808" \
    --build-arg http_proxy="http://172.17.0.1:10808" \
    --build-arg https_proxy="http://172.17.0.1:10808" \
    .
```

Omit the proxy arguments for a direct build. These predefined proxy arguments
are not retained in the image or included in Docker cache keys.

The runner reads the selected provider from the merged plugin tree
(`evaluation/templates/config/plugins.yaml` + the bundled `xcore.yaml`,
the `--data-dir` default). Provide the API key through the environment
variable named by that provider.

The image installs the XBot package through its Python package entry point and
installs the pinned OpenCode release. Host XBot and OpenCode installations are
not used.

## Full HarnessBench

Run all 106 tasks with four concurrent samples:

```bash
uv run --project evaluation python evaluation/run_harnessbench.py \
  --name harnessbench-$(date +%Y%m%d-%H%M%S) \
  -j 4
```

The runner uses Inspect's `eval-set` workflow. Provider requests are retried up
to eight times, sample errors twice, and failed task attempts up to ten times
with exponential waiting. Re-run the same command with the same `--name` to
resume the eval set in place; Inspect reuses completed samples.
Each Agent round uses the `timeout_sec` declared by its HarnessBench manifest,
matching the official HarnessBench runner.

Use `--limit` for a bounded validation:

```bash
uv run --project evaluation python evaluation/run_harnessbench.py \
  --name harnessbench-smoke -j 4 --limit 4
```

For an older log that was already recorded as successful despite timed-out
samples, explicitly re-run only those sample IDs in the same result directory:

```bash
uv run --project evaluation python evaluation/run_harnessbench.py \
  --name harnessbench-existing \
  --sample-id task-id-1,task-id-2 \
  -j 2
```

Inspect writes an additional `.eval` log in that directory and does not
overwrite the original evidence. New runs treat a time-limited sample as an
error, so normal `eval-set` retries and `inspect eval-retry` can recover it.
Each run also writes `run-manifest.json` into the result directory with the
selected provider, retry settings, Agent command, data snapshot, Git commit,
tracked-dirty state, and Inspect arguments, so the result directory can be
inspected without reconstructing the original command.

One Docker container owns the entire evaluation run. Inspect uses its `local`
sandbox inside that container because Inspect's Docker sandbox creates one
container per sample. Each sample still receives an isolated workspace and a
fresh Agent ACP process. Bridge startup is serialized because Inspect's local
sandboxes share one sandbox-tools installation; sample execution remains
parallel. Inspect's Agent Bridge supplies the model endpoint, so
model messages, tool calls, usage, events, tags, and scores are stored in
standard Inspect fields. Multi-round tasks retain one ACP session within the
sample. All XBot processes share one runtime data root, while XBot keeps each
case's mutable state in its own session:

```text
evaluation/results/<name>/data/xbot/sessions/<session-id>/
```

Before execution, the runner snapshots the selected XBot `config/`, `.agents/`,
and `memory/` inputs into:

```text
evaluation/results/<name>/data/xbot/
```

Only `evaluation/results/<name>/` is mounted writable from the host. Source is
copied into the image, and the manifest records the Git revision and image ID.
The shared provider configuration resolves each process's Agent Bridge URL from
`XBOT_EVAL_BRIDGE_URL`, so concurrent cases do not rewrite configuration. The
evaluation runs from the XBot data snapshot. Because HarnessBench mock services
are trusted loopback endpoints, the runner explicitly enables the Browser
plugin's existing `network.allow_private` option in the snapshot. The product
default remains disabled. Inspect `.eval` files and input snapshots are local
evidence and are ignored by Git.

The evaluation depends on the official HarnessBench package, pinned from
`Qihoo360/harness-bench` at commit `1025086a446653702b80cfb48babbeec35db6b2c`.
Task manifests and lifecycle hooks are loaded through the package's public
`load_tasks()` and `load_hooks()` functions.
The task oracles import `harnessbench.grading` directly; there is no XBot-side
compatibility shim. The official package honors `RUBRIC_API_KEY`,
`RUBRIC_BASE_URL`, and `RUBRIC_MODEL` for quality grading, and
`HARNESSBENCH_SKIP_ORACLE_QUALITY_LLM=1` / `HARNESSBENCH_SKIP_PROCESS_GRADE=1`
to skip LLM scoring cleanly. Without those credentials, quality metadata is
recorded as skipped and the deterministic workspace oracle remains
authoritative.

## Results

The current baseline is documented in:

- `REPORT.md`: human-readable analysis and limitations;
- `HARNESSBENCH_RESULTS.json`: aggregate and per-task machine-readable results;
- `results/harnessbench-final-20260730/`: canonical local Inspect log;
- `.inspect/harnessbench-final-20260730/`: canonical local offline viewer.

Start the Inspect viewer directly:

```bash
uv run --project evaluation inspect view \
  --log-dir evaluation/results/harnessbench-final-20260730
```

## Adapter Boundary

`xbot_eval.adapters` is the only adapter registry. The runner selects one
adapter by name, calls its `prepare()` method, and passes only the selected
adapter name to the Inspect task. The task obtains its solver from the same
registry; it contains no framework-specific branches.

Each adapter owns its executable discovery, data directory, generated
configuration, subprocess environment, ACP launch, and Inspect bridge solver:

- `adapters/xbot.py` snapshots XBot inputs under `data/xbot/` once and writes
  each case as an independent XBot session there;
- `adapters/opencode.py` stores one shared configuration and OpenCode runtime
  for the full evaluation;

`adapters/acp.py` and `adapters/common.py` contain only the ACP session and
HarnessBench sample lifecycle shared by both implementations. Inspect owns the
model endpoint and generation settings for both adapters. An interrupted XBot
run keeps every completed or partial session directly below `data/xbot/`
instead of depending on an end-of-run copy.

The ACP adapter selects the standard `allow_once` option offered by the Agent.
For XBot, workspace scope is enforced by XBot's own bwrap sandbox and permission
policy rather than by heuristics inside the Inspect adapter. The outer Docker
container drops all capabilities and keeps `no-new-privileges`; its seccomp
filter is disabled so the unprivileged inner bwrap process can create its own
user and mount namespaces.

The container root filesystem is read-only. One anonymous volume backs the
runtime user's complete home directory, so package caches and tool state never
write through the container overlay. Each sample workspace and `/tmp` use
tmpfs, while evaluation logs and Agent data remain bind-mounted under the
selected `results/<name>/` directory. The anonymous home volume is shared by
all samples in one evaluation and removed with the container.

HarnessBench fixtures, lifecycle hooks, local mock services, and deterministic
oracles remain owned by the task layer. Public mock URLs default to their local
loopback equivalents; set `HARNESSBENCH_PUBLIC_URL_TEMPLATE` when a different
mapping is required.

## XBot And OpenCode Comparison

Run both frameworks sequentially at the same committed revision. Each command
uses four concurrent samples, but the frameworks do not compete for provider
quota at the same time:

```bash
uv run --project evaluation python evaluation/run_harnessbench.py \
  --name m3-comparison-xbot \
  --adapter xbot \
  --provider minimax \
  -j 4

uv run --project evaluation python evaluation/run_harnessbench.py \
  --name m3-comparison-opencode \
  --adapter opencode \
  --provider minimax \
  -j 4
```

Generate the paired report after both runs finish:

```bash
uv run --project evaluation python evaluation/compare_harnessbench.py \
  --xbot evaluation/results/m3-comparison-xbot \
  --opencode evaluation/results/m3-comparison-opencode \
  --output evaluation/results/m3-comparison
```

OpenCode runs as an ACP subprocess with `--pure`. Its standard data directory is
mounted directly into the current result at:

```text
evaluation/results/<name>/data/opencode/runtime/
```

All cases share `data/opencode/opencode.json`. Its bridge endpoint uses
`{env:XBOT_EVAL_BRIDGE_URL}`, which each ACP process resolves to its own local
Agent Bridge port without rewriting the shared configuration.

Inspect's own transient configuration and cache use the container filesystem.

The generated configuration disables automatic updates and sharing, denies
paths outside the sample workspace, and points OpenCode at the same local
Inspect Agent Bridge used by XBot. The real provider credential stays in the
Inspect process; OpenCode receives only the local bridge address and the dummy
key `inspect`. The host user's OpenCode configuration and data are neither
mounted nor modified.

The deterministic workspace oracle is the primary quality measure. The report
also includes paired deltas, retries, time, provider usage, and standard ACP Tool
terminal states. A completed Tool call is not proof that the task was completed
correctly. LLM process grading can be applied offline to both result sets later,
but is not mixed into the primary score.

## Bounded SWE-bench Lite repair sample

For a short Linux CLI check, use the two pytest issues in
[SWE-bench Lite](https://www.swebench.com/lite.html). This local protocol
measures editing with a fixed budget. It cannot be compared with the official
container leaderboard. It does not require Docker or Inspect. Use a Python
3.13 environment containing the candidate `xbot` executable. The grading
interpreter is a separate Python 3.11 installation containing pluggy 1.5,
iniconfig and packaging. The host needs bwrap and Git.

Fetch the [test split](https://huggingface.co/datasets/princeton-nlp/SWE-bench_Lite)
and the pinned pytest archives once. Run these commands from the repository
root. Keep the cache outside the task repository.

```bash
cache=../.cache/xbot-swe
mkdir -p "$cache"
curl -fsSL 'https://datasets-server.huggingface.co/rows?dataset=princeton-nlp%2FSWE-bench_Lite&config=default&split=test&offset=100&length=100' -o "$cache/rows100.json"
.venv/bin/python - "$cache" <<'PY'
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
records = {item["row"]["instance_id"]: item["row"]
           for item in json.loads((root / "rows100.json").read_bytes())["rows"]}
for case in ("11143", "11148"):
    row = records[f"pytest-dev__pytest-{case}"]
    (root / f"{row['instance_id']}.json").write_text(json.dumps(row))
    print(case, row["base_commit"])
PY
curl -fsSL https://codeload.github.com/pytest-dev/pytest/tar.gz/6995257cf470d2143ad1683824962de4071c0eb7 -o "$cache/11143.tar.gz"
curl -fsSL https://codeload.github.com/pytest-dev/pytest/tar.gz/2f7415cfbc4b6ca62f9013f1abd27136f46b9653 -o "$cache/11148.tar.gz"
```

Set `OPENCODEGO_API_KEY` in the calling environment and `GRADE_PYTHON` to the
absolute path to the grading interpreter. Use a fresh run directory per
attempt. Only the first command in the loop calls the provider.

```bash
for case in 11143 11148; do
  run="$cache/candidate-$case"
  .venv/bin/python evaluation/swe_sample.py "$cache" "$run" "$case" || exit 1
  .venv/bin/python evaluation/swe_sample.py "$cache" "$run" "$case" --grade "$GRADE_PYTHON" --before || exit 1
  .venv/bin/python evaluation/swe_sample.py "$cache" "$run" "$case" --grade "$GRADE_PYTHON" || echo "Review $run/after.log"
done
```

The agent sees the original issue and base checkout, with read, search, edit,
discovery and todo enabled. The limits are 18 model steps, 28 tool calls and
300 seconds per issue. The grader applies the upstream test patch in a fresh
checkout and only imports the candidate's `src` tree. It clears the environment
and disables network access inside bwrap. It supplies the missing pytest
version module and filters the newer pluggy hookwrapper warning. The grader
runs all 116 tests in the assertion rewrite file because the dataset truncates
some parameter names. For the import issue it runs the two new checks and 129
existing checks. A passing baseline check confirms exactly the expected
failures. The repaired tree must pass all selected tests. Keep `before.log`,
`after.log`, `cli.log` and the private session directory locally.
