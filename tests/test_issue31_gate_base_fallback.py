"""#31：分支无提交时 changed_files 误退本地 <base>——陈旧的本地 main 把上游改动算成本次改动。

实证（2026-12-25，tunely#22 金丝雀）：本单只改了一个 Python 文件，g1 却输出
`changed_files=13` 并把 rust-test / ts-typecheck 一并跑了。原因是「分支已提交」
那一步先对 origin/main...HEAD 取 diff，为空就退回本地 main...HEAD；而首次跑门时
分支上还没有提交，diff 本来就空。镜像克隆的本地 main 落后 origin/main 22 个提交，
于是那 22 个提交碰过的文件全成了「本次改动」。第一轮里那条坏掉的 ts-typecheck
门（#30）正是这样被一行 Python 改动触发出来的。

现场形态：origin 持续前进；镜像克隆只 fetch、本地 main 不动；工作分支自
origin/main 切出、无提交、改动在工作区。夹具照此搭。
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

RUNNER = Path(__file__).resolve().parents[1] / "flows" / "gates" / "gate_runner.py"
UPSTREAM = ("rust/Cargo.toml", "typescript/package.json", ".github/workflows/ci.yml")


def _load_runner():
    spec = importlib.util.spec_from_file_location("gate_runner_issue31", RUNNER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)


def _git_out(*args, cwd) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


def _identity(cwd):
    _git("config", "user.email", "t@t", cwd=cwd)
    _git("config", "user.name", "t", cwd=cwd)


def _write(cwd: Path, rel: str, text: str = "x\n") -> None:
    p = cwd / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _commit_all(cwd: Path, msg: str) -> None:
    _git("add", "-A", cwd=cwd)
    _git("commit", "-q", "-m", msg, cwd=cwd)


@pytest.fixture
def mirror(tmp_path):
    """镜像克隆：origin 上 base 分支领先本地 base；工作分支自 origin/<base> 切出、无提交。"""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git("init", "-q", "-b", "main", cwd=origin)
    _identity(origin)
    _write(origin, "readme")
    _commit_all(origin, "init")
    clone = tmp_path / "mirror"
    _git("clone", "-q", str(origin), str(clone), cwd=tmp_path)
    _identity(clone)
    for rel in UPSTREAM:  # origin 上后来的合入（dependabot 形态）
        _write(origin, rel)
    _commit_all(origin, "chore(deps): bump")
    _git("fetch", "-q", "origin", cwd=clone)  # origin/main 前移，本地 main 不动
    _git("checkout", "-q", "-b", "work", "origin/main", cwd=clone)
    _write(clone, "python/a.py")  # 本次 run 的改动，未提交
    return clone


@pytest.fixture
def offline(tmp_path):
    """无远端的离线仓（测试/本地形态）。"""
    wt = tmp_path / "offline"
    wt.mkdir()
    _git("init", "-q", "-b", "main", cwd=wt)
    _identity(wt)
    _write(wt, "readme")
    _commit_all(wt, "init")
    return wt


def test_branch_without_commits_does_not_inherit_stale_local_base_upstream(mirror):
    mod = _load_runner()
    # 前置：现场成立——本地 main 落后、分支上没有提交
    assert set(_git_out("diff", "--name-only", "main...HEAD", cwd=mirror).split()) == set(UPSTREAM)
    assert _git_out("diff", "--name-only", "origin/main...HEAD", cwd=mirror) == ""
    assert mod.resolve_base(str(mirror), "main") == "origin/main"

    changed = mod.changed_files(str(mirror), "main")
    assert changed == {"python/a.py"}
    assert mod.gate_applies({"paths": ["python/**"]}, changed)
    assert not mod.gate_applies({"paths": ["rust/**"]}, changed)
    assert not mod.gate_applies({"paths": ["typescript/**"]}, changed)


def test_remote_base_with_slash_in_name_resolves(mirror):
    """base 名带斜线（release/1.x 形态）时远端 ref 也要能拼对。"""
    mod = _load_runner()
    _git("branch", "-q", "release/1.x", "main", cwd=mirror.parent / "origin")
    _git("fetch", "-q", "origin", cwd=mirror)  # → refs/remotes/origin/release/1.x
    assert mod.resolve_base(str(mirror), "release/1.x") == "origin/release/1.x"
    assert mod.changed_files(str(mirror), "release/1.x") == {"python/a.py"}


def test_local_branch_named_like_base_is_not_mistaken_for_remote(mirror):
    """只有同名本地分支、没有远端跟踪分支时仍退本地（看的是 refs/remotes/origin/<base>）。"""
    mod = _load_runner()
    _git("branch", "-q", "release/1.x", "origin/main", cwd=mirror)
    assert mod.resolve_base(str(mirror), "release/1.x") == "release/1.x"


def test_committed_changes_on_branch_still_counted_against_origin_base(mirror):
    mod = _load_runner()
    _write(mirror, "rust/x.rs")
    _commit_all(mirror, "feat: rust side")
    assert mod.changed_files(str(mirror), "main") == {"python/a.py", "rust/x.rs"}


def test_offline_repo_without_remote_falls_back_to_local_base(offline):
    mod = _load_runner()
    _git("checkout", "-q", "-b", "work", cwd=offline)
    _write(offline, "f.txt")
    _commit_all(offline, "branch work")
    assert mod.resolve_base(str(offline), "main") == "main"
    assert mod.changed_files(str(offline), "main") == {"f.txt"}


def _run(spec: Path, cwd: Path):
    return subprocess.run(
        [sys.executable, str(RUNNER), "--spec", str(spec), "--cwd", str(cwd)],
        capture_output=True, text=True, timeout=60,
    )


def test_unrelated_gates_are_skipped_and_base_is_reported_truthfully(mirror, tmp_path):
    spec = tmp_path / "gates.json"
    spec.write_text(json.dumps({"base": "main", "gates": [
        {"name": "python-test", "command": "true", "paths": ["python/**"]},
        {"name": "rust-test", "command": "true", "paths": ["rust/**"]},
        # 跑了就会红：修复前它会被拉起来并让整次门禁失败
        {"name": "ts-typecheck", "command": "false", "paths": ["typescript/**"]},
    ]}), encoding="utf-8")
    r = _run(spec, mirror)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "base=origin/main changed_files=1" in r.stdout
    assert "PASS python-test" in r.stdout
    assert "SKIP rust-test" in r.stdout and "SKIP ts-typecheck" in r.stdout


def test_offline_run_reports_local_base(offline, tmp_path):
    spec = tmp_path / "gates.json"
    spec.write_text(json.dumps({"base": "main", "gates": [{"name": "a", "command": "true"}]}),
                    encoding="utf-8")
    r = _run(spec, offline)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "base=main " in r.stdout
    assert "base=origin/main" not in r.stdout
