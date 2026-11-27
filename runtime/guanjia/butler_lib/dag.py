# -*- coding: utf-8 -*-
"""butler_lib.dag — 纯函数 DAG 引擎（计划任务依赖校验与调度排序）。

注意：计划变更必须换 plan_revision；本模块不落盘。
只做内存内校验与排序：任务节点、依赖边、环拒绝、缺失依赖拒绝、
拓扑就绪队列、批次(stage) barrier。stage 仅用于批次 barrier 排序与汇报，
不做额外语义。不做 IO；import plan 为显式参数。
"""
from __future__ import annotations

import re
from collections import defaultdict

# taskId 单一约束源：副本目录名、状态文件键、组单引用都用它——
# 收紧到安全文件名字符，杜绝 "../"、路径分隔符等进入文件系统路径。
TASK_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

def task_id_ok(tid) -> bool:
    return isinstance(tid, str) and TASK_ID_PATTERN.fullmatch(tid) is not None


class Dag:
    """plan 任务图。plan 结构见模块 docstring / __init__ 参数注释。"""

    def __init__(self, plan: dict) -> None:
  # plan={"original_request":str, "plan_revision":int,
  #       "tasks":[{"id":str,"goal":str,"deps":[str],"stage":int,
  #                 "outputs":[str],"acceptance":[dict]}]}
        self.plan = plan or {}
        self._tasks = list(self.plan.get("tasks") or [])
        self._by_id: dict[str, dict] = {}
        for t in self._tasks:
            tid = t.get("id")
            if isinstance(tid, str) and tid not in self._by_id:
                self._by_id[tid] = t
        self._errors_cache: list[str] | None = None

  # ---------- 校验 ----------

    def errors(self) -> list[str]:
        """返回全部校验错误；空列表 = 合法。

        错误码：
        - E_DUP_ID                       重复任务 id
        - E_MISSING_DEP:<dep>            deps 引用不存在的 id
        - E_CYCLE:<id1>→<id2>→...        依赖环（给出环路径）
        - E_EMPTY_GOAL:<id>              goal 为空/非字符串
        - E_BAD_STAGE:<id>               stage 不是非负 int
        - E_BAD_TASK_ID:<id>             id 不是 1-64 位 [A-Za-z0-9_-]
        - E_STAGE_INVERSION:<id>         stage 逆序依赖：deps 中任一依赖的
                                         stage 大于本任务 stage（同 stage 合法）
        """
        if self._errors_cache is not None:
            return list(self._errors_cache)
        errs: list[str] = []
        seen: set[str] = set()
        dup_reported: set[str] = set()
        for t in self._tasks:
            tid = t.get("id")
            if not isinstance(tid, str):
                continue
            if tid in seen:
                if tid not in dup_reported:
                    errs.append("E_DUP_ID")
                    dup_reported.add(tid)
                continue
            seen.add(tid)
            if not task_id_ok(tid):
                errs.append(f"E_BAD_TASK_ID:{tid}")
            goal = t.get("goal")
            if not isinstance(goal, str) or not goal.strip():
                errs.append(f"E_EMPTY_GOAL:{tid}")
            stage = t.get("stage")
            if not isinstance(stage, int) or isinstance(stage, bool) or stage < 0:
                errs.append(f"E_BAD_STAGE:{tid}")
            for dep in t.get("deps") or []:
                if dep not in self._by_id:
                    errs.append(f"E_MISSING_DEP:{dep}")
  # stage 逆序依赖：依赖方的 stage 不得大于被依赖任务的 stage
  # （否则该任务在本 stage 内永不 ready、stage 循环不回访 → 永挂 not_started）
        for t in self._tasks:
            tid = t.get("id")
            if not isinstance(tid, str) or tid not in self._by_id:
                continue
            stage = t.get("stage")
            if not isinstance(stage, int) or isinstance(stage, bool) or stage < 0:
                continue  # 非法 stage 已由 E_BAD_STAGE 报告
            for dep in t.get("deps") or []:
                dt = self._by_id.get(dep)
                if dt is None:
                    continue  # 缺失依赖已由 E_MISSING_DEP 报告
                ds = dt.get("stage")
                if isinstance(ds, int) and not isinstance(ds, bool) and ds > stage:
                    errs.append(f"E_STAGE_INVERSION:{tid}")
                    break  # 每任务至多报一条
  # 环检测（仅在有缺失依赖无法判定时仍可做：用出现过的边）
        errs.extend(self._cycle_errors())
        self._errors_cache = errs
        return list(errs)

    def _cycle_errors(self) -> list[str]:
  # DFS 三色标记，报告每个环的路径
        graph: dict[str, list[str]] = defaultdict(list)
        for t in self._tasks:
            tid = t.get("id")
            if isinstance(tid, str) and tid in self._by_id:
                for dep in t.get("deps") or []:
                    if dep in self._by_id:
                        graph[tid].append(dep)
        WHITE, GRAY, BLACK = 0, 1, 2
        color = {tid: WHITE for tid in graph}
        stack: list[str] = []
        reported: set[str] = set()
        errs: list[str] = []

        def dfs(u: str) -> None:
            color[u] = GRAY
            stack.append(u)
            for v in graph[u]:
                if color.get(v) == GRAY:
  # 环路径：从栈中 v 的位置到当前 u
                    i = stack.index(v)
                    cycle = stack[i:] + [v]
                    key = frozenset(cycle[:-1])
                    if key not in reported:
                        reported.add(key)
                        errs.append("E_CYCLE:" + "→".join(cycle))
                elif color.get(v) == WHITE:
                    dfs(v)
            stack.pop()
            color[u] = BLACK

        for tid in sorted(graph):
            if color.get(tid) == WHITE:
                dfs(tid)
        return errs

    def is_valid(self) -> bool:
        return not self.errors()

  # ---------- 调度 ----------

    def ready(self, done: set[str]) -> list[str]:
        """deps 全在 done 内的未完成任务 id，按 (stage, id) 排序（id 去重，取首次出现）。"""
        out = []
        for t in self._by_id.values():
            tid = t.get("id")
            if not isinstance(tid, str) or tid in done:
                continue
            if all(d in done for d in (t.get("deps") or [])):
                out.append((t.get("stage") or 0, tid))
        out.sort()
        return [tid for _, tid in out]

    def stages(self) -> list[int]:
        """升序去重的 stage 列表。"""
        vals = set()
        for t in self._tasks:
            s = t.get("stage")
            if isinstance(s, int) and not isinstance(s, bool) and s >= 0:
                vals.add(s)
        return sorted(vals)

    def blocked_by(self, failed: set[str]) -> set[str]:
        """failed 的传递闭包后继（含间接）：所有直接或间接依赖 failed 的任务。"""
  # 反向边：dep -> 依赖它的任务
        dependents: dict[str, set[str]] = defaultdict(set)
        for t in self._tasks:
            tid = t.get("id")
            if not isinstance(tid, str):
                continue
            for dep in t.get("deps") or []:
                dependents[dep].add(tid)
        result: set[str] = set()
        frontier = set(failed)
        while frontier:
            nxt: set[str] = set()
            for f in frontier:
                for succ in dependents.get(f, ()):
                    if succ not in result and succ not in failed:
                        result.add(succ)
                        nxt.add(succ)
            frontier = nxt
        return result

  # ---------- 查询 ----------

    def task(self, tid: str) -> dict | None:
        return self._by_id.get(tid)

    def all_ids(self) -> list[str]:
        return [t.get("id") for t in self._tasks if isinstance(t.get("id"), str)]

# ---------- 自然语言阶段结构 → 现有 tasks/deps/stage 形态 ----------

def normalize_plan(plan: dict) -> dict:
    """把自然语言多阶段结构归一化为现有 tasks/deps/stage 字段形态（纯函数，不落盘）。

    用户/宿主只需给出目标 + 阶段结构，无需手写每个任务的 DAG：
    - plan 含非空 stages 数组时展开为 tasks：第 i 个 stage 的任务 stage=i；
      每个任务的 deps 自动连到该 stage ``depends`` 所指阶段的全部任务
      （depends 缺省=上一阶段；显式 [] = 独立无依赖）。depends 项可为阶段
      name 或下标。任务自带 deps 时尊重之（不再自动连线）。
    - 已是 tasks 形态时仅补齐缺省 deps=[]/stage=0（与编排器 _stage_of 缺省
      一致），保证 Dag 校验可通过。
    返回新 plan（不改动调用方原 dict）；非法 stages 结构抛 ValueError。
    展开后的依赖仍由 Dag.errors()/ready() 做真实校验与调度（环/缺失/逆序拒绝）。
    """
    plan = dict(plan or {})
    stages = plan.get("stages")
    if isinstance(stages, list) and stages:
        tasks: list[dict] = []
        stage_ids: list[list[str]] = []
        names: dict[str, int] = {}
        for i, st in enumerate(stages):
            if not isinstance(st, dict):
                raise ValueError("E_BAD_PLAN: stages[%d] 必须是 object" % i)
            ids: list[str] = []
            for j, t in enumerate(st.get("tasks") or []):
                if not isinstance(t, dict):
                    raise ValueError("E_BAD_PLAN: stages[%d].tasks[%d] 必须是 object" % (i, j))
                t = dict(t)
                tid = t.get("id") or ("s%d-%d" % (i, j))
                t["id"] = tid
                t["stage"] = i
                ids.append(tid)
                tasks.append(t)
            stage_ids.append(ids)
            if st.get("name") is not None:
                names[str(st["name"])] = i
            names[str(i)] = i
        for i, st in enumerate(stages):
            depends = st.get("depends")
            if depends is None:
                dep_idx = [i - 1] if i > 0 else []
            else:
                if not isinstance(depends, list):
                    raise ValueError("E_BAD_PLAN: stages[%d].depends 必须是数组" % i)
                dep_idx = []
                for d in depends:
                    key = str(d)
                    if key not in names:
                        raise ValueError("E_MISSING_DEP: 阶段 %r 不存在" % d)
                    dep_idx.append(names[key])
            dep_ids = [tid for k in dep_idx for tid in stage_ids[k]]
            for t in tasks:
                if t["stage"] == i and not t.get("deps"):
                    t["deps"] = list(dep_ids)
        plan["tasks"] = tasks
        plan.pop("stages", None)
    else:
        tasks = [dict(t) for t in (plan.get("tasks") or []) if isinstance(t, dict)]
        for t in tasks:
            t.setdefault("deps", [])
            t.setdefault("stage", 0)
        plan["tasks"] = tasks
    return plan