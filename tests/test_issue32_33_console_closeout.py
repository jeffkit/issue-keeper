"""#32 / #33：控制台路径（engine=v2-console）的 engine_error 收尾。

实证（2026-12-25，tunely#22 金丝雀 execution d612e212…）：评审节点 rev1 被模型
接口 429 打断，节点重试 4 次后 execution 判 error。keeper 的收尾三处失真——

- worktree 报成旧本地管线的 `.worktrees/issue-N` 并称「不存在」，而真实 worktree
  （含未提交的修复）在 `<仓>/.flowcast/runs/<run_id>/worktree`；防丢的 wip 快照
  拍在空路径上；
- 错误摘录是「头截断 500 → 再取尾 280」得到的中段（一条 retrying WARN），看不出
  失败节点与重试次数，半截 ANSI 转义也进了公开评论；
- 控制台路径 `node_exhausted` 写死 False，宿主已判终局的失败被当普通崩溃计连击。

同批补一条处置：模型/网络侧瞬态错误（限流 429、5xx、连接失败）不该惊动人——按
retry-later 的指数档位退避后重派，连击到上限才升级（额度与其它用量共用时 429 是
常态，jeffkit 2026-12-25 确认共用）。
"""
from __future__ import annotations

import json
import subprocess
import time
from os import PathLike
from types import SimpleNamespace

import pytest

from issue_keeper import console_exec as ce
from issue_keeper import keeper as K
from issue_keeper.config import RepoBinding
from tests.test_console_exec import FakeClient
from tests.test_pipeline_dispatch_guard import _in_flight_state, _pipeline_cfg

RUN_ID = "pipeline-7-1225123456"

# 现场形态：message = 宿主结论 + recursive 的彩色 WARN 日志；结论性字段在载荷末尾
_RATE_LIMITED = (
    "节点执行失败（重试 4 次后仍失败）: 执行节点rev1出错了: AgentRunError: executor "
    "'recursive' exited 1: checkpoint: per-turn snapshots active\n"
    "\x1b[2m2026-12-25T08:24:29Z\x1b[0m \x1b[33m WARN\x1b[0m llm.complete: transient "
    "HTTP error, retrying \x1b[3mattempt\x1b[0m=\x1b[0m0 backoff_ms=1000 "
    "\x1b[3mstatus\x1b[0m=\x1b[0m429 turn=0 step=1 provider=anthropic")


def _error_detail(message=_RATE_LIMITED, **extra):
    return {"status": "error", "error": {"message": message, **extra}}


def _rate_limited_detail():
    return _error_detail(_RATE_LIMITED, node_retries=4, code=-9527,
                         error_type="node_error", failed_node="rev1")


# ── 纯函数：分类与摘要 ─────────────────────────────────────────────────────

class TestErrorProfile:
    def test_node_retry_exhausted_and_rate_limited(self):
        p = ce.error_profile(_rate_limited_detail()["error"])
        assert p == {"node_retry_exhausted": True, "transient": True}

    def test_plain_crash_is_neither(self):
        p = ce.error_profile({"message": "executor 'recursive' exited 1: boom"})
        assert p == {"node_retry_exhausted": False, "transient": False}

    def test_exhausted_by_code_failure_is_not_transient(self):
        """节点耗尽但原因是代码/断言失败 → 是终局（D6 直接升级），不是瞬态。"""
        err = _error_detail("节点执行失败（重试 4 次后仍失败）: AssertionError: x == 1",
                            error_type="node_error", node_retries=4)["error"]
        assert ce.error_profile(err) == {"node_retry_exhausted": True, "transient": False}

    def test_bare_429_as_line_number_is_not_rate_limit(self):
        err = _error_detail("AgentRunError: 源码第 429 行 AttributeError: x",
                            error_type="node_error")["error"]
        assert ce.error_profile(err)["transient"] is False

    @pytest.mark.parametrize("text", [
        "HTTP 503 Service Unavailable", "HTTP 429 Too Many Requests",
        "status=502", "上游返回：您当前使用该 API 的并发数过高",
        "Rate limit reached; please retry later", "Overloaded",
        "openai.APITimeoutError: Request timed out.", "ReadTimeout: Read timed out. (read timeout=600)",
        "ConnectionResetError: [Errno 104] Connection reset by peer",
    ])
    def test_transient_wording(self, text):
        assert ce.error_profile({"message": text})["transient"] is True, text

    @pytest.mark.parametrize("text", [
        "impl_timeout exceeded: agent budget exhausted", "gate timeout_secs=900",
        "节点执行失败（重试 4 次后仍失败）: TypeError: unsupported operand",
        "AgentRunError: agent timed out after 7200s（wall timeout，预算墙）",
        "节点执行超时（impl_timeout_secs=7200）",
    ])
    def test_terminal_wording_is_not_transient(self, text):
        assert ce.error_profile({"message": text})["transient"] is False, text


class TestSqueezeError:
    def test_keeps_head_and_tail_and_strips_ansi(self):
        head = "节点执行失败（重试 4 次后仍失败）: 执行节点rev1出错了: AgentRunError"
        mid = "x" * 2000
        tail = "'node_retries': 4, 'code': -9527, 'error_type': 'node_error', 'failed_node': 'rev1'"
        out = ce.squeeze_error(f"\x1b[33m{head}\x1b[0m {mid} {tail}", head=40, tail=60)
        assert "\x1b" not in out
        assert out.startswith(head[:40])
        assert out.endswith(tail[-60:]), "结论在尾部，必须保留"
        assert "略" in out

    def test_truncated_escape_sequence_is_removed(self):
        assert ce.squeeze_error("turn=0\x1b[") == "turn=0"

    def test_short_message_only_normalized(self):
        assert ce.squeeze_error("  AgentRunError: boom\n") == "AgentRunError: boom"


class TestVerdictMapping:
    def test_error_verdict_carries_flags_and_keeps_conclusion(self):
        v = ce.verdict_from_execution(_rate_limited_detail())
        assert v["verdict"] == "engine_error"
        assert v["node_retry_exhausted"] is True and v["transient"] is True
        assert "\x1b" not in v["why"]
        assert "failed_node=rev1" in v["why"] and "node_retries=4" in v["why"]
        row = ce.map_verdict(v)
        assert row["status"] == "engine_error"
        assert row["node_retry_exhausted"] is True and row["transient"] is True
        assert "failed_node=rev1" in row["error"], "台账行的错误文本也要保住结论"
        assert "status=429" in row["error"], "最内层的错误行（尾部）也要保留"

    def test_short_error_without_flags_unchanged(self):
        v = ce.verdict_from_execution({"status": "error", "error": {"message": "boom"}})
        assert v == {"verdict": "engine_error", "why": "boom"}
        row = ce.map_verdict(v)
        assert "node_retry_exhausted" not in row and "transient" not in row
        assert row["error"] == "boom"


# ── 收尾路径 ───────────────────────────────────────────────────────────────

@pytest.fixture
def env(tmp_path, monkeypatch):
    """镜像克隆 + 在途条目 + 旧派发记录（worktree_dir 仍是 .worktrees/issue-N）。"""
    monkeypatch.setenv("HOME", str(tmp_path))
    clone = tmp_path / "clone"
    clone.mkdir()
    state, it, art = _in_flight_state(tmp_path, repo="a/b")
    cfg = _pipeline_cfg(tmp_path / "b", console_retry_max=1, console_transient_retry_max=3)
    binding = RepoBinding(repo="a/b", profile="p", cwd=str(clone))
    ns = SimpleNamespace(state=state, it=it, art=art, cfg=cfg, binding=binding,
                         clone=clone, posted=[], labels=[])
    monkeypatch.setattr(K, "_gh_post_comment",
                        lambda kind, repo, number, body: ns.posted.append(body))
    monkeypatch.setattr(K, "_gh_add_label",
                        lambda kind, repo, number, label: ns.labels.append(label))
    monkeypatch.setattr(K, "_channel_reply_posted", lambda *a, **kw: False)
    (art / K.CONSOLE_EXEC_RECORD).write_text(json.dumps({
        "execution_id": "exec-123", "flow_id": "self-improve-v2", "run_id": RUN_ID,
        "retry_count": 1, "engine": "v2-console"}))
    (art / "dispatch.json").write_text(json.dumps({
        "repo_full": "a/b", "issue_number": 7, "engine": "v2-console",
        "worktree_dir": f"{clone}/.worktrees/issue-7", "base_branch": "main"}))
    return ns


def _wire(monkeypatch, detail):
    client = FakeClient(detail)
    monkeypatch.setattr(ce, "engine_client_from_config", lambda cfg: client)
    return client


def _reap(ns):
    K._reap_pipelines(ns.cfg, ns.state, [ns.binding])


def _ledger_rows(art):
    ledger = art.parent / "runs.jsonl"
    return [json.loads(x) for x in ledger.read_text().strip().splitlines()] if ledger.exists() else []


def _dirty_worktree(clone: PathLike) -> "PathLike":
    wt = clone / ".flowcast" / "runs" / RUN_ID / "worktree"
    wt.mkdir(parents=True)
    git = lambda *a: subprocess.run(["git", "-C", str(wt), *a], capture_output=True, text=True, check=True)
    git("init", "-q", "-b", "v2-pipeline-7")
    git("config", "user.email", "t@t")
    git("config", "user.name", "t")
    (wt / "a.py").write_text("v1\n")
    git("add", "-A")
    git("commit", "-q", "-m", "init")
    (wt / "a.py").write_text("v2\n")  # 未提交的产出
    return wt


class TestReapConsoleExecution:
    def test_row_carries_real_worktree_dir(self, env, monkeypatch):
        _wire(monkeypatch, _rate_limited_detail())
        row = K._reap_console_execution(
            env.cfg, env.binding, env.it, "7", "l", env.art,
            json.loads((env.art / K.CONSOLE_EXEC_RECORD).read_text()), time.time())
        assert row["worktree_dir"] == str(env.clone / ".flowcast" / "runs" / RUN_ID / "worktree")

    def test_row_without_run_id_has_no_worktree_dir(self, env, monkeypatch):
        _wire(monkeypatch, _rate_limited_detail())
        env.art.joinpath(K.CONSOLE_EXEC_RECORD).write_text(json.dumps({
            "execution_id": "exec-123", "retry_count": 1}))  # 旧锚没有 run_id
        row = K._reap_console_execution(
            env.cfg, env.binding, env.it, "7", "l", env.art,
            {"execution_id": "exec-123", "retry_count": 1}, time.time())
        assert "worktree_dir" not in row


class TestTransientCloseout:
    def test_rate_limited_arms_backoff_redispatch_without_escalation(self, env, monkeypatch):
        _wire(monkeypatch, _rate_limited_detail())
        before = time.time()
        _reap(env)
        assert env.posted == [] and env.labels == [], "限流不该惊动人：不发评论、不打标"
        assert not env.it.processed
        assert env.it.in_flight_since is None, "清在途 = 退避后自动重派"
        assert env.it.retry_after and env.it.retry_after > before + 60
        assert env.it.retry_later_streak == 1
        rows = _ledger_rows(env.art)
        assert rows[-1]["status"] == "engine_error"
        assert rows[-1]["transient"] is True and rows[-1]["node_retry_exhausted"] is True
        assert not (env.art / K.CONSOLE_EXEC_RECORD).exists()

    def test_rate_limited_over_cap_escalates_with_reason(self, env, monkeypatch):
        _wire(monkeypatch, _rate_limited_detail())
        env.it.retry_later_streak = 3  # 已自动重派 3 次
        _reap(env)
        assert len(env.posted) == 1
        assert "瞬态错误" in env.posted[0] and "自动重派 3 次仍未成功" in env.posted[0]
        assert env.labels == [env.cfg.pipeline_needs_human_label]
        assert env.it.processed and env.it.in_flight_since is None
        assert env.it.retry_later_streak == 0

    def test_backoff_grows_along_the_chain(self, env, monkeypatch):
        """第一次 7min 档；同一链上再来一次 → 1h 档（复用 retry-later 的指数档位）。"""
        _wire(monkeypatch, _rate_limited_detail())
        cfg0 = env.cfg.poll_interval_secs
        _reap(env)
        d1 = env.it.retry_after - time.time()
        env.it.in_flight_since = time.time()
        (env.art / K.CONSOLE_EXEC_RECORD).write_text(json.dumps({
            "execution_id": "exec-124", "run_id": RUN_ID, "retry_count": 1}))
        _reap(env)
        d2 = env.it.retry_after - time.time()
        assert d1 < cfg0 + 5 and d2 > 3000


class TestExhaustedCloseout:
    def _terminal_detail(self):
        return _error_detail(
            "节点执行失败（重试 4 次后仍失败）: 执行节点rev1出错了: AssertionError: x == 1",
            error_type="node_error", node_retries=4, failed_node="rev1")

    def test_non_transient_exhausted_escalates_directly_with_label_and_reason(self, env, monkeypatch):
        _wire(monkeypatch, self._terminal_detail())
        _reap(env)
        assert env.it.processed, "宿主已判终局：不自动重派"
        assert env.labels == [env.cfg.pipeline_needs_human_label], "升级必须带标签，人工队列才可见"
        assert len(env.posted) == 1
        body = env.posted[0]
        assert "宿主已耗尽节点内重试" in body and "node_retry_exhausted" in body
        assert "管线引擎异常终止" not in body
        assert "failed_node=rev1" in body, "评论里要能看到失败节点"
        assert "\x1b" not in body

    def test_wip_snapshot_lands_in_real_worktree_and_comment_reports_it(self, env, monkeypatch):
        wt = _dirty_worktree(env.clone)
        _wire(monkeypatch, self._terminal_detail())
        _reap(env)
        assert env.posted, "终局耗尽必须留下兜底回评"
        body = env.posted[0]
        assert "clone/.flowcast/runs/" + RUN_ID in body and "（存在）" in body
        assert ".worktrees/issue-7" not in body, "不能再报旧本地管线的布局"
        assert "已快照为本地提交" in body
        head = subprocess.run(["git", "-C", str(wt), "log", "-1", "--format=%s"],
                              capture_output=True, text=True).stdout
        assert head.startswith("wip(issue-7)"), "未提交的产出要被快照成 wip 提交"
        dirty = subprocess.run(["git", "-C", str(wt), "status", "--porcelain"],
                               capture_output=True, text=True).stdout
        assert dirty.strip() == ""
