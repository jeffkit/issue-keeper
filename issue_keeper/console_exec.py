"""plaita-console executions API 客户端 + verdict 映射（G5/G6，engine=v2-console）。

台账写入迁移（D5）：engine=v2-console 下没有 bridge 进程落台账——reaper 从
execution 终态 + 节点输出自行落账，映射函数在本模块（与 flows/v2_bridge.py
的 verdict→status 表同形状，keeper 既有收尾/重试/升级语义零改动复用）。

两层重试决策表（设计稿 §G5）：
| 错误类型           | 判定源                    | 处置                                  |
| 引擎/节点崩溃      | execution status=error    | resume-retry ×1（续原 execution）     |
| retry 后仍 error   | 台账连续 engine_error     | 既有升级人工语义（封顶 2）            |
| 模型/网络瞬态错误  | error 载荷含限流/5xx/连接失败 | 指数退避后重派（封顶 console_transient_retry_max）|
| 节点重试耗尽       | error 载荷 error_type=node_error | 跳过自动重派直接升级（D6）        |
| 记录未落（排队中） | GET 404 且记录年龄 < 宽限 | 视为 queued，不动作不重派（plaita#18）|
| worker zombie      | last_update_time 年龄超阈 | cancel + 重派（engine_error 台账行）  |
| 环境性             | verdict=retry-later       | 既有 retry-later 不消费语义           |
| 内容性             | verdict=failed-preserved  | 既有 failed 语义                      |

出害口节点（git_publish/github_comment）自身幂等（dedup marker / ls-remote
查重），resume-retry 重放安全；G1b 的「出害口排除」依赖失败节点名上报，当前
execution error 载荷拿不到——按全部可 retry 处理，节点级幂等兜底（记为已知
边界，failure log 出现出害口节点名时值守应人工复核是否重复副作用）。
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request

# v2 flow 末端 verdict 节点 id 约定（console 发布的 self-improve v2 flow 须
# 把 verdict dict 赋进 $NODE.<verdict 节点>；发布契约见 flows/README.md）。
VERDICT_NODE_IDS = ("verdict", "final_verdict")

# ANSI 转义序列（CSI / OSC / 单字符序列）。引擎 err 里带 CLI 的彩色日志；
# 截断又可能把序列切成半截，所以 strip_ansi 在序列之外再兜一次裸 ESC。
_ANSI_RE = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")

# 模型/网络侧的瞬态错误：限流（HTTP 429 / 各家「并发、频率、请求过多、已达上限」
# 文案）、5xx、网络超时与连接失败。判据只认明确写法——裸的 `429` 可能是行号
# （「源码第 429 行」）；泛化的「timeout」不收，agent 预算墙是终局而非瞬态。
_TRANSIENT_RE = re.compile(
    r"status\s*=\s*(429|5\d\d)\b|\b(429|5\d\d)\b.{0,3}(Too Many Requests|Internal Server Error"
    r"|Bad Gateway|Service Unavailable|Gateway Timeout)|Too Many Requests|rate[_ -]?limit"
    r"|限流|并发数过高|并发.{0,6}超限|调用频率过高|频率超限|请求过多|稍后重试|已达上限"
    r"|overloaded|temporarily unavailable|ETIMEDOUT|ECONNRESET|ECONNREFUSED"
    r"|(?:Read|Connect|Connection|API|Request|Pool|Gateway)Timeout(?:Error)?\b"
    r"|(?:read|connect|connection|request) timed out|Connection (reset|refused)"
    r"|Temporary failure in name resolution",
    re.IGNORECASE)


_CSI_PARTIAL_RE = re.compile(r"\x1b\[[0-9;?]*$")


def strip_ansi(text) -> str:
    t = _CSI_PARTIAL_RE.sub("", str(text or ""))
    return _ANSI_RE.sub("", t).replace("\x1b", "")


def squeeze_error(text, head: int = 320, tail: int = 520) -> str:
    """错误文本摘要：先剥转义、压空白，再保头保尾。

    结论（失败节点、重试次数、最内层异常）通常在消息末尾；只取头会把它们整段
    切掉（issue-keeper#32：升级评论里贴出来的曾是一条「retrying」WARN 的中段，
    看不出失败节点与重试次数）。
    """
    t = " ".join(strip_ansi(text).split())
    if len(t) <= head + tail + 12:
        return t
    return f"{t[:head]} …（略 {len(t) - head - tail} 字）… {t[-tail:]}"


def error_profile(err) -> dict:
    """execution 的 error 载荷 → 节点重试是否已耗尽、是否模型/网络侧瞬态错误。

    宿主（plaita）在节点级重试用尽后判 error，载荷除 message 外还带
    `error_type=node_error` / `node_retries` / `failed_node`（issue-keeper#33）。
    """
    if not isinstance(err, dict):
        err = {"message": str(err or "")}
    exhausted = (str(err.get("error_type") or "") == "node_error"
                 or bool(err.get("node_retries")))
    text = " ".join(str(err.get(k) or "") for k in ("message", "error_type", "code"))
    return {"node_retry_exhausted": exhausted,
            "transient": _TRANSIENT_RE.search(strip_ansi(text)) is not None}


class ConsoleExecError(RuntimeError):
    """console API 请求失败（HTTP 非 2xx / 响应不可解析）。"""


class ConsoleExecUnavailable(ConsoleExecError):
    """console 不可达/超时——reaper fail-open 跳过本轮，不判死。"""


class ConsoleExecNotFound(ConsoleExecError):
    """execution 不存在（被清理/TTL 过期）——按终态处理。"""


class ConsoleExecClient:
    """executions API 最小客户端（urllib，无新依赖）。"""

    def __init__(self, url: str, api_key: str, timeout: float = 30.0):
        self.base = (url or "").rstrip("/")
        self.api_key = api_key or ""
        self.timeout = timeout

    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        req = urllib.request.Request(
            f"{self.base}{path}",
            method=method,
            data=json.dumps(body).encode("utf-8") if body is not None else None,
            headers={
                "Content-Type": "application/json",
                "X-Admin-API-Key": self.api_key,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise ConsoleExecNotFound(f"{path}: 404") from e
            raise ConsoleExecError(f"{method} {path}: HTTP {e.code}") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise ConsoleExecUnavailable(f"{method} {path}: {e}") from e
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except ValueError as e:
            raise ConsoleExecError(f"{path}: 响应非 JSON") from e

    # ---- executions API ----

    def start_execution(self, flow_id: str, params: dict,
                        version: str | None = None) -> str:
        """POST /api/executions → execution_id（BFF 提交时铸造，即刻可轮询）。"""
        body: dict = {"flow_id": flow_id, "params": params}
        if version:
            body["version"] = version
        out = self._request("POST", "/api/executions", body)
        eid = str(out.get("execution_id") or "")
        if not eid:
            raise ConsoleExecError(f"start 未返回 execution_id: {out}")
        return eid

    def get_execution(self, execution_id: str) -> dict:
        """GET /api/executions/{id} → 状态载荷（status/context/error/…）。"""
        return self._request("GET", f"/api/executions/{execution_id}")

    def resume(self, execution_id: str, resume_type: str,
               data: dict | None = None) -> dict:
        return self._request("POST", f"/api/executions/{execution_id}/resume",
                             {"resume_type": resume_type, "data": data})

    def cancel(self, execution_id: str) -> dict:
        return self._request("POST", f"/api/executions/{execution_id}/cancel", {})


def client_from_config(config) -> ConsoleExecClient:
    pc = config.pipeline.console
    if not (pc.url and pc.api_key):
        raise ConsoleExecError("pipeline.console 未配置 url/api_key")
    return ConsoleExecClient(pc.url, pc.api_key)


def engine_client_from_config(config) -> ConsoleExecClient:
    """engine=v2-console **真执行**派发/收尾的 client（2026-10-06 修正）。

    与 ``client_from_config``（旧链路 screener/bridge 用 ``pipeline.console``）
    区分：v2-console 的语义是「走新系统执行」，目标应是**新系统 console**
    （``pipeline.shadow_console``，多机 worker 集群所在）。此前两者共用
    ``pipeline.console``，导致金丝雀首次试切把单派进了本机旧 console
    （8123，本地单机档），而非新系统（远端 8323）——实测缺口。

    ``shadow_console`` 未配（url/api_key 空）时回退 ``pipeline.console``：
    单机演练/无新系统场景行为不变（零回归）。
    """
    sc = getattr(config.pipeline, "shadow_console", None)
    if sc is not None and sc.url and sc.api_key:
        return ConsoleExecClient(sc.url, sc.api_key)
    return client_from_config(config)


# ---- verdict 提取与映射（D5：台账写入责任迁到 keeper） ----

def verdict_from_execution(detail: dict) -> dict:
    """execution 终态载荷 → v2 verdict dict（与 v2_bridge._read_verdict 同形状）。

    completed 从 context.$NODE 提取 verdict 节点输出；error/cancelled/suspended
    统一 engine_error（why 带死因）。
    """
    status = str(detail.get("status") or "")
    if status == "completed":
        nodes = ((detail.get("context") or {}).get("$NODE")) or {}
        for nid in VERDICT_NODE_IDS:
            v = nodes.get(nid)
            if isinstance(v, dict) and v.get("verdict"):
                return v
        for v in reversed(list(nodes.values())):  # 兜底：末个含 verdict 的节点
            if isinstance(v, dict) and v.get("verdict"):
                return v
        return {"verdict": "engine_error",
                "why": "execution completed 但无 verdict 节点输出（flow 契约漂移?）"}
    if status == "error":
        err = detail.get("error")
        msg = err.get("message") if isinstance(err, dict) else str(err or "")
        why = squeeze_error(msg or "execution error")
        if isinstance(err, dict):
            # 失败节点 / 重试次数 / 错误类型与 message 平级，不在正文里——显式拼上，
            # 升级评论才自解释（拼在摘要之后，不会被截）。
            facts = {k: err[k] for k in ("failed_node", "node_retries", "error_type")
                     if err.get(k) not in (None, "")}
            if facts:
                why += " " + " ".join(f"{k}={v}" for k, v in facts.items())
        out = {"verdict": "engine_error", "why": why}
        out.update({k: True for k, v in error_profile(err).items() if v})
        return out
    if status == "cancelled":
        return {"verdict": "engine_error", "why": "execution cancelled（zombie 处置/人工）"}
    if status == "suspended":
        return {"verdict": "engine_error",
                "why": "execution suspended（v2 flow 无挂起节点，需人工接手）"}
    return {"verdict": "engine_error", "why": f"unexpected execution status: {status!r}"}


def map_verdict(verdict: dict) -> dict:
    """verdict → 台账行字段（flows/v2_bridge.py::_finish 同表；comment_posted
    恒 False——console 模式回评由 keeper 收尾层负责，见 keeper._console_closing）。"""
    v = str(verdict.get("verdict") or "")
    if v == "committed":
        return {"status": "done", "pushed": True, "merged": True,
                "comment_posted": False, "note": str(verdict.get("via") or "")}
    if v == "skip-commit":
        return {"status": "done", "pushed": False, "merged": False,
                "comment_posted": False,
                "note": str(verdict.get("why") or "no changes")}
    if v == "retry-later":
        return {"status": "retry-later", "pushed": False, "merged": False,
                "comment_posted": False, "stage": verdict.get("stage"),
                "error": str(verdict.get("why") or "retry-later")[-500:]}
    if v == "failed-preserved":
        return {"status": "failed", "pushed": False, "merged": False,
                "comment_posted": False, "stage": verdict.get("stage"),
                "error": str(verdict.get("why") or verdict.get("gate") or "failed")[-500:]}
    row = {"status": "engine_error", "pushed": False, "merged": False,
           "comment_posted": False,
           "error": squeeze_error(verdict.get("why") or "engine_error")}
    # 节点重试耗尽 / 瞬态错误的判定随行进台账，reaper 据此分流（#33）
    row.update({k: True for k in ("node_retry_exhausted", "transient") if verdict.get(k)})
    return row


def record_queued(crec: dict, grace_secs: float,
                  inflight_since: float | None = None,
                  now: float | None = None) -> bool:
    """在途记录仍在「已派发未消费」窗口内（plaita#18）？

    时序事实：console POST 只把消息写进 Redis（execution_id 铸造但不落记录），
    执行记录由 worker 消费时才首次落盘——两次之间 `GET /api/executions/<id>`
    恒为 404。背压排队下这个窗口可远超一个 keeper 巡检周期，把 404 判成
    engine_error 会重派同一 issue（重复执行）。

    年龄取记录里的 `dispatched_at`（派发时刻），缺失则退 `inflight_since`
    （reaper 的在途基线，与派发同一时钟读数）。
    """
    ts = str(crec.get("dispatched_at") or "")
    base: float | None = None
    if ts:
        try:
            from datetime import datetime
            base = datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
        except ValueError:
            base = None
    if base is None:
        base = inflight_since
    if base is None:
        return False
    return ((now if now is not None else time.time()) - base) < grace_secs


def _ts_age(ts: str, now: float | None = None) -> float | None:
    """ISO 时间戳 → 距今秒数；解析不了返回 None。"""
    if not ts:
        return None
    try:
        from datetime import datetime
        return (now if now is not None else time.time()) - \
            datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


#: 「在跑节点」作为活证据时，容许的状态停更上限（秒）。
#: 超此值即认为该「在跑」不再可信（进程可能已死而 node_timings 未更新）——
#: 2026-10-11 实测：健康 impl 中位 23min / 最长 75min 且期间持续刷新，
#: 故 1h 停更判死是安全的；无此判据会出现「两条线都漏」的孤儿永生。
_NODE_LIVENESS_STALE_SECS = 3600.0


def worker_alive(detail: dict, lease_ttl_secs: float = 120.0,
                 now: float | None = None,
                 node_stale_secs: float = 1800.0) -> bool | None:
    """worker 活性三判据（D-0027 修正版）：节点在跑 / 租约 TTL / worker 心跳。

    返回 True=确证活着（任一活信号）；False=确证死亡（节点史最新 ended_at
    已停滞超 node_stale_secs、无任何活信号）；None=无判据（刚起步、节点间
    空档、末节点刚结束等中间形态——不下结论，交给 last_update_time 兜底与
    在途预算线）。

    plaita#28 病灶（2026-10-09）：console 说 running、实际节点重试耗尽后状态
    滞后，而 keeper 旧判据只看 last_update_time 年龄——失败后它永不刷新，
    永远等不满阈值。这里优先看**活性证据**而非滞后时间戳：
    - node_timings 里有 started 且未 ended 的节点（且 started 不太老）→ 活着
      （在跑节点是最强活证据，优先于一切租约/心跳字段）；
    - lease/heartbeat 带未来时间戳或新鲜年龄 → 活着；
    - 节点史全部 ended 且**最新** ended_at 停滞超 node_stale_secs → 死。
      阈值必须远大于节点间调度空档（上一节点结束到下一节点启动、末节点
      结束到终态落盘只有秒级窗口）——无停滞前提的「有节点史=死」会被
      reaper 轮询落进空档误杀健康 run（重复执行/git 撞合并，plaita#18）。
    """
    if str(detail.get("status") or "") != "running":
        return False
    now = now if now is not None else time.time()

    # ① 节点在跑：有 started 无 ended 的节点视为活证据（impl 节点跑 1-2h 正常，
    # 但 started 已超 1 天的「在跑」节点不会再产出任何状态刷新，不作活证据——
    # 它是死证据还是观测残缺交给 ③/兜底，不在此处下结论）
    # ① 的「活证据」**必须带新鲜度**（2026-10-11 修，实测漏收一例）：
    # 原判据只要「有 started 无 ended 的节点且 started 未超 1 天」就判活，
    # **不看状态是否还在刷新**。于是进程已消失、租约已释放、last_update 停摆
    # 近 3h 的执行仍被判「活着」，永久不被收尸（实测 execution 77228014：
    # impl 起于 08:29、进程已无、无租约、last_update 停 2.9h，而 status 恒
    # running）。
    #
    # 为什么会暴露：预算线刚从 10800 抬到 24300（本日另一改动）⇒ 3h 的孤儿
    # **够不到预算线**，而 zombie 线又因本条判活 ⇒ **两条线都漏**。故本处必须
    # 补新鲜度，否则「抬预算」会换来「孤儿永生」。
    #
    # 阈值 3600s 的依据（生产实测）：健康 impl 中位 23min、P90 55min、
    # **最长 75min**，且期间 worker 持续写 node_progress ⇒ 正常刷新间隔远小于
    # 1h。1h 无任何状态刷新 + 无租约 ⇒ 判死是安全的。
    _lu_age = _ts_age(str(detail.get("last_update_time") or ""), now=now)
    _stale = _lu_age is not None and _lu_age > _NODE_LIVENESS_STALE_SECS
    for v in (detail.get("node_timings") or {}).values():
        if not isinstance(v, dict) or not v.get("started_at") or v.get("ended_at"):
            continue
        age = _ts_age(str(v.get("started_at")), now=now)
        if age is None or age <= 86400:
            # 在跑节点但状态已停更超阈 ⇒ 不作活证据，继续看 ②/③
            if _stale:
                continue
            return True

    # ② 租约/心跳字段（console/worker 侧显式上报的活性；带 TTL 语义才可信。
    # 字段形态今天未实测、属推测——故过期租约只在 ① 无在跑节点时才有否决权）
    for lease_key in ("lease_expires_at", "lease_until"):
        exp = _ts_age(str(detail.get(lease_key) or ""), now=now)
        if exp is not None:
            return exp < 0            # 到期时刻在未来（age<0）= 未过期 = 活
    lease = detail.get("lease")
    if isinstance(lease, dict):
        for lease_key in ("expires_at", "until", "expiry"):
            exp = _ts_age(str(lease.get(lease_key) or ""), now=now)
            if exp is not None:
                return exp < 0
    for hb_key in ("worker_heartbeat", "heartbeat"):
        age = _ts_age(str(detail.get(hb_key) or ""), now=now)
        if age is not None:
            return age <= lease_ttl_secs

    # ③ 停滞判死：看节点史里**最新**的 ended_at——它停滞超阈才说明再无任何
    # 节点会启动、终态也迟迟不落。停滞不足（刚结束）或史里无 ended_at → None：
    # last_update_time 兜底线与在途预算线（inflight_overrun）接手。
    ended_ages = [a for a in (_ts_age(str(v.get("ended_at") or ""), now=now)
                              for v in (detail.get("node_timings") or {}).values()
                              if isinstance(v, dict) and v.get("started_at"))
                  if a is not None]
    if ended_ages and min(ended_ages) > node_stale_secs:
        return False
    return None


def zombie(detail: dict, threshold_secs: float, now: float | None = None,
           node_stale_secs: float = 1800.0) -> bool:
    """running 执行的滞后判死（D6，plaita#28 后与 worker_alive 合流）。

    语义：活性确证死亡（worker_alive=False：末节点 ended_at 停滞超阈）直接
    判死——不再要求 last_update_time 年龄超阈（失败后该时间戳永不刷新，旧
    判据对无 TTL 持久键永不成立）；活性确证活着（True）永不判死——长 impl
    节点（1-2h）期间 last_update_time 老化是正常形态；无判据（None：刚起步、
    节点间空档、末节点刚结束未落终态）才退回旧时间戳兜底（阈值必须高于
    最长节点预算，默认 2h）。
    """
    if str(detail.get("status") or "") != "running":
        return False
    alive = worker_alive(detail, now=now, node_stale_secs=node_stale_secs)
    if alive is not None:
        return alive is False
    ts = str(detail.get("last_update_time") or detail.get("start_time") or "")
    age = _ts_age(ts, now=now)
    return age is not None and age > threshold_secs


def inflight_overrun(detail: dict, budget_secs: float,
                     now: float | None = None) -> bool:
    """在途总时长越过 run 级预算 → 兜底判死（不要求任何「无租约」前提）。

    plaita#28 验收第 2 条：对「在途 >> 节点预算」的 run，无论 console 状态
    怎么滞后（worker_alive 无判据 / last_update_time 被人为 resume 刷新），
    超预算本身就是收尸依据。时长基线用 start_time，缺失则返回 False（连
    基线都没有，交给 zombie 线）。budget_secs<=0 = 兜底线关闭。
    """
    if str(detail.get("status") or "") != "running" or budget_secs <= 0:
        return False
    age = _ts_age(str(detail.get("start_time") or ""), now=now)
    return age is not None and age > budget_secs
