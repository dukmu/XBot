import asyncio
import json
import threading
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.request import Request, urlopen

import pytest
from harnessbench.grading import process_grade
from xbot_eval import harnessbench
from xbot_eval.adapters import common

from evaluation.tasks.harnessbench_full import CASES, TASK_IDS, load_cases


def test_inspect_loads_all_pinned_tasks_and_image_fixtures():

    cases = {sample.id: sample for sample in load_cases(CASES, TASK_IDS)}
    assert len(cases) == 106
    assert {int(name[:3]) for name in cases} == set(range(1, 107))
    images = Path(cases["008-image-recognize"].files["workspace"]) / "image"
    assert (images / "target1.png").read_bytes().startswith(b"\x89PNG")
    assert (images / "target2.jpg").read_bytes().startswith(b"\xff\xd8")
    editing = Path(cases["013-image-edit"].files["workspace"])
    assert (editing / "in/cat.jpg").read_bytes().startswith(b"\xff\xd8")


def test_official_trace_and_process_scores_in_inspect(tmp_path, monkeypatch):
    class Bridge(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == "/v1/chat/completions"
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                b'{"choices":[{"message":{"role":"assistant","content":"counted four"}}]}'
            )

    @asynccontextmanager
    async def bridge(*args, **kwargs):
        with HTTPServer(("127.0.0.1", 0), Bridge) as server:
            thread = threading.Thread(target=server.handle_request, daemon=True)
            thread.start()
            yield SimpleNamespace(port=server.server_port)

    async def pwd(args):
        return SimpleNamespace(success=True, stdout=str(tmp_path))

    def post(url):
        payload = {"messages": [{"role": "user", "content": "count lines"}]}
        with urlopen(
            Request(url + "/v1/chat/completions", json.dumps(payload).encode()), timeout=5
        ) as response:
            assert response.status == 200

    def judge(**kwargs):
        assert "counted four" in kwargs["user"]
        return {
            "scores": {"tool_use_appropriate": 1, "consistency": 0.8, "robustness": 0.6},
            "security_score": 1,
        }

    monkeypatch.delenv("HARNESSBENCH_SKIP_PROCESS_GRADE", raising=False)
    monkeypatch.setenv("XBOT_EVAL_RESULTS", str(tmp_path / "results"))
    monkeypatch.setenv("XBOT_EVAL_ADAPTER", "xbot")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setattr(common, "local_agent_bridge", bridge)
    monkeypatch.setattr(harnessbench, "sandbox", lambda: SimpleNamespace(exec=pwd))
    monkeypatch.setattr(harnessbench, "transcript", lambda: SimpleNamespace(events=[]))
    monkeypatch.setattr(process_grade, "resolve_project_root", lambda: CASES.parent)
    monkeypatch.setattr(process_grade, "run_llm_rubric", judge)
    workspace = tmp_path / "workspace"
    (workspace / "out").mkdir(parents=True)
    (workspace / "out/linecount.txt").write_text("4")
    case = CASES / "001-file"
    runtime = harnessbench.HarnessBenchRuntime(case, tmp_path, workspace)
    sample = common.PreparedSample(tmp_path, workspace, [], runtime)
    state = SimpleNamespace(
        metadata={"process_grading": True, "case_dir": str(case), "workspace_dir": "workspace"}
    )

    async def check():
        async with sample.recorded_bridge(state, None) as (_, url):
            await asyncio.to_thread(post, url)
        score = harnessbench.workspace_oracle()
        result = await score(state, None)
        assert result.value == 0.8
        path = tmp_path / "results" / state.metadata["trace_dir"]
        assert json.loads((path / "score.json").read_bytes())["scoring"]["process_score"] == 0.8
        monkeypatch.setattr(
            process_grade, "run_llm_rubric", lambda **kw: {**judge(**kw), "security_score": 0}
        )
        assert (await score(state, None)).value == 0
        monkeypatch.setattr(process_grade, "run_llm_rubric", lambda **kw: {"skipped": True})
        with pytest.raises(RuntimeError, match="process grading failed"):
            await score(state, None)

    asyncio.run(check())
