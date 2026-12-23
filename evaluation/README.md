# XBot evaluation

Inspect AI runs the 106 bundled HarnessBench tasks through ACP. The official
HarnessBench usage proxy records each sample between the agent and Inspect's
model bridge. Inspect displays the combined score returned by HarnessBench
and saves the underlying workspace, process and security scores in the log.

## Inspect AI setup

Inspect runs the agents via ACP. The launcher reads XBot provider settings
through its plugin tree loader.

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

Both the classic Docker builder and BuildKit support this Dockerfile.
To pull Ubuntu from Huawei Cloud on amd64, add
`--build-arg BASE_IMAGE=swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io/ubuntu:22.04`.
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

## Bundled HarnessBench tasks via Inspect

Set `RUBRIC_API_KEY`, `RUBRIC_BASE_URL` and `RUBRIC_MODEL` for the judge.
Use an endpoint reachable from inside Docker. For a service listening on the
Docker host's bridge interface at port 8080, set
`RUBRIC_BASE_URL=http://host.docker.internal:8080/v1`. Container loopback
points to the container itself. Tasks 008 and 013 require image support.
Set `RUBRIC_VISION_MODEL` if the same endpoint offers a separate vision model.

With `OPENCODEGO_API_KEY` set, start the interactive display from the repository root.

```bash
uv run --project evaluation python evaluation/run_harnessbench.py \
  --name harnessbench-dsv41f --provider opencode-go --display full -j 4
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

The runner mounts the source checkout and the result directory. The manifest
records the Git revision and image ID.
The shared provider configuration resolves each process's Agent Bridge URL from
`XBOT_EVAL_BRIDGE_URL`, so concurrent cases do not rewrite configuration. The
evaluation runs from the XBot data snapshot. Inspect `.eval` files and input snapshots are local
evidence and are ignored by Git.

The evaluation depends on the official HarnessBench package, pinned from
`Qihoo360/harness-bench` at commit `1025086a446653702b80cfb48babbeec35db6b2c`.
Task manifests and lifecycle hooks are loaded through the package's public
`load_tasks()` and `load_hooks()` functions.
HarnessBench `compute_scoring` combines the outcome, process and security gate.
The image includes the upstream default rubric from `evaluation/cases/grading/`,
which the pinned upstream wheel omits. Rebuild older images before use.
Each attempt has a separate directory under
`evaluation/results/<name>/traces/<task>/<attempt>/`. It contains the
`usage-proxy/` records and `score.json` when grading returns. These files
can contain prompts and tool output. Keep them private. A missing process
score raises a grading error so incomplete grades cannot inflate the mean.
For workspace-only checks set both `HARNESSBENCH_SKIP_PROCESS_GRADE=1` and
`HARNESSBENCH_SKIP_ORACLE_QUALITY_LLM=1`. Use a distinct run name for that mode.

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

One anonymous volume backs the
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

Compare runs with the same grading mode, task revision and judge. By default,
Inspect reports the combined HarnessBench score. The raw workspace checks
and judge output are available in each sample's score metadata. Earlier
workspace-only runs measure a different quantity.

## SWE-bench Lite and Verified samples

Run the installed CLI in a fresh workspace per issue. Use an external
directory for the original test records, pinned source archives, private
sessions, logs and predictions. The runner processes one issue at a time.
It leaves model steps, tool calls and solve duration unrestricted. Only
the solve command calls the model. All commands below run from the repository root.

### Fetch one case

Choose an ID from [Lite](https://huggingface.co/datasets/princeton-nlp/SWE-bench_Lite) or [Verified](https://huggingface.co/datasets/princeton-nlp/SWE-bench_Verified).
The row numbers below apply to the original Princeton split. Verify the
returned ID before saving any data. Reuse existing files when available.

#### Lite

| Case | Instance | Row | Target |
| --- | --- | --- | --- |
| 11148 | pytest-dev__pytest-11148 | 168 | Duplicate imports |
| 11143 | pytest-dev__pytest-11143 | 167 | Assertion rewriting |
| 24066 | sympy__sympy-24066 | 295 | Dimensionless quantities |

#### Verified

| Case | Instance | Row | Target |
| --- | --- | --- | --- |
| 7590 | sphinx-doc__sphinx-7590 | 392 | C++ user-defined literals |
| 6992 | pydata__xarray-6992 | 316 | Reset indexes consistently |
| 16597 | sympy__sympy-16597 | 455 | Assumptions and inference |
| 16263 | django__django-16263 | 223 | Count queries with unused annotations |
| 15957 | django__django-15957 | 211 | Prefetch sliced querysets |
| 13344 | django__django-13344 | 108 | Async middleware |
| 11885 | django__django-11885 | 65 | Combine deletion queries |

Set `split` to `Lite` or `Verified` and copy the case, row and instance from the same table.

```bash
cache=../.cache/xbot-swe
mkdir -p "$cache"
split=Lite
case_id=24066
row=295
instance=sympy__sympy-24066
if [ ! -f "$cache/$instance.json" ]; then
  curl -fsSL "https://datasets-server.huggingface.co/rows?dataset=princeton-nlp%2FSWE-bench_${split}&config=default&split=test&offset=$row&length=1" |
    .venv/bin/python -c 'import json, sys, pathlib
record = json.load(sys.stdin)["rows"][0]["row"]
assert record["instance_id"] == sys.argv[1]
pathlib.Path(sys.argv[2]).write_text(json.dumps(record))' "$instance" "$cache/$instance.json"
fi
if [ ! -f "$cache/$case_id.tar.gz" ]; then
  url=$(.venv/bin/python -c 'import json, sys
r = json.load(open(sys.argv[1]))
print("https://codeload.github.com/{}/tar.gz/{}".format(r["repo"],r["base_commit"]))' "$cache/$instance.json")
  curl -fsSL "$url" -o "$cache/$case_id.tar.gz"
fi
```

### Solve in the task image

Install Docker and bwrap on the host. Export `OPENCODEGO_API_KEY` for
the default provider. Run the following in Bash, then use the official
scorer below. Each solve needs a fresh run directory.

```bash
image="swebench/sweb.eval.x86_64.${instance/__/_1776_}:latest"
docker image inspect "$image" >/dev/null 2>&1 || docker pull "$image"
run="$cache/candidate-$case_id"
env -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY -u SOCKS_PROXY \
    -u http_proxy -u https_proxy -u all_proxy -u socks_proxy \
.venv/bin/python evaluation/swe_sample.py "$cache" "$run" "$case_id" --docker
```

The CLI runs on the host. Each shell command runs as the calling user in a
fresh offline container using the image ID recorded in `image.txt`. Commands
share the checkout and a private `/tmp`. File tools use XBot's bwrap sandbox.
Before calling the model, the runner checks that imports come from the
checkout and a host environment variable stays outside the task shell.
Keep credentials out of the checkout.

### Solve and verify Lite locally

Export `OPENCODEGO_API_KEY` and set `GRADE_PYTHON` to the absolute interpreter
path in a dedicated Python 3.11 environment with pytest, pluggy 1.5,
iniconfig, packaging and the target project's dependencies (mpmath for
SymPy). Use a local installation of Git and bwrap. Keep secrets outside
the interpreter directory and workspace.

```bash
run="$cache/candidate-$case_id"
.venv/bin/python evaluation/swe_sample.py "$cache" "$run" "$case_id" --shell-python "$GRADE_PYTHON"
.venv/bin/python evaluation/swe_sample.py "$cache" "$run" "$case_id" --grade "$GRADE_PYTHON" --before
.venv/bin/python evaluation/swe_sample.py "$cache" "$run" "$case_id" --grade "$GRADE_PYTHON"
```

To compare a configured provider, use a fresh run directory and append
`--provider NAME --plugins ~/.xbot/config/plugins.yaml` to the solve command.
Only that LLM route is copied. Supply credentials via the API key field or
its environment variable. Routes with custom headers are rejected to avoid
writing tokens into the task directory. Export reads the actual provider
and model from the run's recorded request.

Before contacting the model, the runner opens a temporary XBot session with
the same shell and filesystem policy. From `/tmp`, it checks that Python
imports the checkout, the installed package source is hidden, network access
is disabled and a sentinel environment variable cannot cross into the shell.
Treat a failed check as an environment error. Keep the task directory private.

Omit `--shell-python` for edit-only runs. Shell runs have a single local
Git snapshot, a private temporary directory, no network and a cleared
command environment. They see the grading environment read-only with the
installed project package masked. The checkout stays importable from
temporary reproduction directories.

Local grading applies the upstream test patch to a separate clean checkout.
It takes production changes from the submitted source tree and checks both
failures and regression counts. For pytest, the grader supplies the missing
version module and filters the newer pluggy hookwrapper warning. It runs the
entire assertion rewrite file because some parameter IDs were truncated.
A local pass alone does not establish an upstream harness result.

### Score the submitted patch in the official container

Use the upstream `swebench==3.0.17` harness with the original records above.
The 5.x harness requires newer records containing an image and an evaluation
script. Set `SWE_PYTHON` to the interpreter containing the harness and Docker
SDK. The export command computes a diff against the original archive outside
the agent's checkout. Review the patch before executing it.

```bash
.venv/bin/python evaluation/swe_sample.py "$cache" "$run" "$case_id" --export
(
  cd "$run" || exit 1
  HF_HUB_OFFLINE=1 HF_DATASETS_OFFLINE=1 "$SWE_PYTHON" -m swebench.harness.run_evaluation \
    --dataset_name instance.json --instance_ids "$instance" --predictions_path prediction.jsonl \
    --run_id candidate --max_workers 1 --cache_level instance
)
```

The local dataset contains only the selected row. Docker downloads the
corresponding image on first use. Check the harness report for resolved,
empty, errored and incomplete results separately. Keep raw artifacts private.
