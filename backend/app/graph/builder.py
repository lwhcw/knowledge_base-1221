"""M05 LangGraph 状态图构建器模块。

所属模块：M05 智能问答引擎（Graph Builder 层，对应 docs/specs/M05 §4.2）
核心职责：
    - 装配 `StateGraph(QAState)` 的节点与条件路由边，严格执行：
      1. `chitchat` 快路径直出；
      2. `travel_qa / realtime` 经过改写 → 混合检索+MySQL 核验+RRF/Rerank → `realtime_check`；
      3. 强实时 / 路线规划补充 / KB 未命中且开启联网 → `web_search` → `prepare_web`（或无结果降级 `prepare_kb`/`prepare_refuse`）；
      4. 高置信或命中 KB 且无需联网补充 → `prepare_kb`；
      5. 未命中且关闭联网 → `prepare_refuse`。
核心对外导出：
    - `build_qa_graph`
"""

from typing import Literal

from langgraph.graph import END, StateGraph

from app.graph.nodes import QAGraphDeps, make_qa_nodes
from app.graph.state import QAState


def _route_after_intent(state: QAState) -> Literal["chitchat", "rewrite"]:
    """意图路由后分流：闲聊直接结束规划交由流式闲聊生成，其余进入检索改写。"""
    if state.get("intent") == "chitchat":
        return "chitchat"
    return "rewrite"


def _route_after_realtime_check(state: QAState) -> Literal["web_search", "prepare_kb", "prepare_refuse"]:
    """M05 §4.2 节点 7 门控路由：决定走联网搜索、纯知识库生成还是诚实拒答引导。"""
    intent = state.get("intent", "travel_qa")
    web_enabled = bool(state.get("web_search_enabled", True))
    hit_kb = bool(state.get("hit_kb", False))
    needs_route = bool(state.get("needs_route_search", False))

    if intent == "realtime":
        return "web_search" if web_enabled else "prepare_refuse"
    if needs_route and web_enabled:
        # 路线规划/换乘问题在开启联网时即使命中景点知识库，仍需联网补充可靠路线
        return "web_search"
    if hit_kb:
        return "prepare_kb"
    return "web_search" if web_enabled else "prepare_refuse"


def _route_after_web_search(state: QAState) -> Literal["prepare_web", "prepare_kb", "prepare_refuse"]:
    """M05 §4.2 节点 8 后分流：有联网结果走 Web/Hybrid，无结果或限流时若命中 KB 则降级 KB，否则拒答。"""
    if state.get("web_results"):
        return "prepare_web"
    if state.get("hit_kb"):
        return "prepare_kb"
    return "prepare_refuse"


def build_qa_graph(deps: QAGraphDeps):
    """装配并编译 M05 LangGraph 智能问答规划与检索状态图。

    参数:
        deps (QAGraphDeps): 运行期依赖容器（MySQL 会话、Provider 工厂、限流与状态推送回调）。
    返回值:
        CompiledStateGraph: 可直接 `await graph.ainvoke(initial_state)` 的已编译状态图。
    """
    nodes = make_qa_nodes(deps)
    graph = StateGraph(QAState)

    graph.add_node("route_intent", nodes["route_intent"])
    graph.add_node("rewrite", nodes["rewrite"])
    graph.add_node("hybrid_retrieve_rerank", nodes["hybrid_retrieve_rerank"])
    graph.add_node("realtime_check", nodes["realtime_check"])
    graph.add_node("web_search", nodes["web_search"])
    graph.add_node("prepare_kb", nodes["prepare_kb"])
    graph.add_node("prepare_web", nodes["prepare_web"])
    graph.add_node("prepare_refuse", nodes["prepare_refuse"])

    graph.set_entry_point("route_intent")
    graph.add_conditional_edges(
        "route_intent",
        _route_after_intent,
        {"chitchat": END, "rewrite": "rewrite"},
    )
    graph.add_edge("rewrite", "hybrid_retrieve_rerank")
    graph.add_edge("hybrid_retrieve_rerank", "realtime_check")
    graph.add_conditional_edges(
        "realtime_check",
        _route_after_realtime_check,
        {
            "web_search": "web_search",
            "prepare_kb": "prepare_kb",
            "prepare_refuse": "prepare_refuse",
        },
    )
    graph.add_conditional_edges(
        "web_search",
        _route_after_web_search,
        {
            "prepare_web": "prepare_web",
            "prepare_kb": "prepare_kb",
            "prepare_refuse": "prepare_refuse",
        },
    )
    graph.add_edge("prepare_kb", END)
    graph.add_edge("prepare_web", END)
    graph.add_edge("prepare_refuse", END)

    return graph.compile()
