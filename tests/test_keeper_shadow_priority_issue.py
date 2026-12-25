"""keeper-shadow 派发段的「按单插队」（pipeline_priority_issues）语义。

背景（2026-12-25 管线重启金丝雀实证）：config 钉了 ["jeffkit/tunely#22"]，派发
仍按仓/单号序派出 #3——两处断线叠加：① Config 未建模该 yaml 键，只有 flow 的
facts 节点读过原始 yaml；② facts 给每条算出的 prio_issue 没有被 gate（MAP 节点，
按固定键重建字典）带下去，dispatch 排序读 r.get("prio_issue") 恒为 None。

dispatch 节点的逻辑活在 flow 源码的 code 串里；这里用 ast 取串直接执行（不经
plaita 编译，测试零 plaita 依赖），keeper 库函数一律替身，只观测派发次序。
"""
from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import pytest

from issue_keeper.config import Config, PipelineRepoConfig, RepoBinding, load_config

FLOW_SRC = Path(__file__).resolve().parent.parent / "flows" / "keeper_shadow_flow.py"
REPO = "jeffkit/tunely"


def _dispatch_run():
    """取 flow 源码里 CODE(id="dispatch") 的 code 串，exec 出 run(input)。"""
    for node in ast.walk(ast.parse(FLOW_SRC.read_text(encoding="utf-8"))):
        if not isinstance(node, ast.Call):
            continue
        kw = {k.arg: k.value for k in node.keywords}
        ident = kw.get("id")
        if isinstance(ident, ast.Constant) and ident.value == "dispatch":
            ns: dict = {}
            exec(ast.literal_eval(kw["code"]), ns)  # noqa: S102 — 被测对象即这段 code
            return ns["run"]
    raise AssertionError("flow 源码里找不到 CODE(id='dispatch') 节点")


class _Item:
    blocked = False
    screener_retry_streak = 0
    retry_after = None
    in_flight_since = None


class _RepoState:
    def __init__(self):
        self.items: dict = {}

    def item(self, num):
        return self.items.setdefault(num, _Item())


class _FakeState:
    def __init__(self):
        self.repos: dict = {}

    def repo(self, slug):
        return self.repos.setdefault(slug, _RepoState())


def _rows(*nums, decision="would_dispatch"):
    return [{"repo": REPO, "num": n, "title": f"t{n}", "author": "okguitar",
             "decision": decision, "reason": "可派发", "has_state": True}
            for n in nums]


def _cfg(**over) -> Config:
    base = dict(pipeline_mode=True,
                pipeline_repos={REPO: PipelineRepoConfig(test_command="pytest")},
                repos=[RepoBinding(repo=REPO, profile="p", cwd="/tmp/nonexistent-clone")],
                pipeline_max_in_flight=1)
    base.update(over)
    return Config(**base)


def _run_dispatch(monkeypatch, cfg, rows):
    """跑 dispatch 节点，返回 (派发次序, 节点输出)。keeper 库函数与 gh 调用全替身。"""
    import issue_keeper.config as C
    import issue_keeper.keeper as K
    import issue_keeper.state as S

    order: list = []
    monkeypatch.setattr(C, "load_config", lambda _path: cfg)
    monkeypatch.setattr(S, "load_state", lambda _path: _FakeState())
    monkeypatch.setattr(S, "save_state_item", lambda *a, **k: None)

    def _dispatch(_cfg, binding, res, it, label, pc=None):
        order.append(res.number)
        it.in_flight_since = 1.0
        return {"status": "dispatched"}

    monkeypatch.setattr(K, "_dispatch_pipeline", _dispatch)
    # gh issue view（节点内取标题/正文）：离线化为失败返回，节点会退回 rows 里的字段
    monkeypatch.setattr(subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a[0], 1, "", ""))
    out = _dispatch_run()({"rows": rows, "dispatch_repos": [REPO],
                           "ik_home": "/nonexistent", "repo_root": ""})
    return order, out


def test_插队单先于更小单号占槽(monkeypatch):
    """钉了 #22：即便 #3/#21 单号更小，唯一的一个槽位也必须给 #22。"""
    order, out = _run_dispatch(monkeypatch,
                               _cfg(pipeline_priority_issues=(f"{REPO}#22",)),
                               _rows(3, 21, 22, 26))
    assert order == [22], "插队单必须占第一个槽位"
    assert [s["num"] for s in out["skipped"]] == [3, 21, 26], \
        "其余单按仓/单号序排在插队单之后，因预算用尽被跳过"
    assert all(s["why"].startswith("预算用尽") for s in out["skipped"])


def test_未配置插队时保持仓名单号序(monkeypatch):
    order, _ = _run_dispatch(monkeypatch, _cfg(), _rows(26, 3, 21))
    assert order == [3], "未配置插队 = 纯仓/单号序，行为不变"


def test_插队单本轮不可派时不吞槽位(monkeypatch):
    """插队单被闸门跳过（如已处理）时，槽位顺延给常规序的首单。"""
    rows = _rows(22, decision="skip") + _rows(3, 21)
    order, _ = _run_dispatch(monkeypatch,
                             _cfg(pipeline_priority_issues=(f"{REPO}#22",)), rows)
    assert order == [3]


def test_插队标记比对大小写不敏感(monkeypatch):
    """Config 侧已规范成小写；即便绕过 load_config 直接塞大写，比对也不得漏。"""
    order, _ = _run_dispatch(monkeypatch,
                             _cfg(pipeline_priority_issues=(f"{REPO.upper()}#21",)),
                             _rows(3, 21))
    assert order == [21]


# ── Config 装配：yaml 键必须真的被读进来（防再成死旋钮）────────────────────

def _db_path(tmp: Path) -> str:
    return str(tmp / "internal.db")


def _valid_screener() -> str:
    return ("screener:\n"
            "  enabled: true\n"
            "  provider: openai\n"
            "  api_key: sk-test\n"
            '  base_url: "https://api.deepseek.com/v1"\n'
            "  model: deepseek-chat\n")


def _load(tmp: Path, extra: str) -> Config:
    p = tmp / "config.yaml"
    p.write_text(f"internal_db: {_db_path(tmp)}\n" + extra + _valid_screener(),
                 encoding="utf-8")
    return load_config(str(p))


def test_config读取并规范化插队名单(tmp_path):
    cfg = _load(tmp_path, 'pipeline_priority_issues: ["Jeffkit/Tunely#22", " a/b#7 ", ""]\n')
    assert cfg.pipeline_priority_issues == (f"{REPO}#22", "a/b#7"), \
        "须去空白、转小写、丢弃空串"


def test_config未配置插队名单默认空(tmp_path):
    assert _load(tmp_path, "").pipeline_priority_issues == ()


def test_config插队名单非列表大声报错(tmp_path):
    with pytest.raises(ValueError, match="pipeline_priority_issues"):
        _load(tmp_path, "pipeline_priority_issues: nope\n")
