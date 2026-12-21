"""Phase 3 单元测试共享内存替身模块（FakeMongoDB / FakeRedis / FakeProviders）。

所属模块：Phase 3 自动化测试支撑（M05 / M06 / M08）
核心职责：
    - 提供轻量级内存 MongoDB 集合（支持 `$in` / `$ne` / `$gte` / `$gt` / `$lte`、排序、分页与 `insert_many`）、
      内存 Redis（支持 `get` / `setex` / `incr` / `eval`）及可控的 M09 Provider 替身，
      让 M05/M06/M08 全部红线与业务逻辑测试在无外部中间件下毫秒级确定性运行。
核心对外导出：
    - `FakeMongoDB`
    - `FakeRedis`
    - `FakeChatModel` / `FakeEmbeddingModel` / `FakeRerankModel` / `FakeWebSearchTool` / `FakeProviderFactory`
"""

from collections.abc import AsyncIterator
from copy import deepcopy
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, create_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker

from app.models.base import Base
from app.providers.base import RerankResult, WebSearchItem


@compiles(BigInteger, "sqlite")
def _compile_big_integer_sqlite(_type, _compiler, **_kw):
    """SQLite 仅对 INTEGER PRIMARY KEY 自动递增，测试编译期将 BigInteger 映射为 INTEGER。"""
    return "INTEGER"


class AsyncSQLiteSessionAdapter:
    """将内置同步 sqlite3 SQLAlchemy Session 轻量适配为 AsyncSession 接口，免去 aiosqlite 外部依赖。"""

    def __init__(self, sync_session: Session, engine) -> None:
        self._s = sync_session
        self._engine = engine

    def add(self, instance: Any) -> None:
        self._s.add(instance)

    async def get(self, entity: Any, ident: Any) -> Any:
        return self._s.get(entity, ident)

    async def scalar(self, stmt: Any) -> Any:
        return self._s.scalar(stmt)

    async def scalars(self, stmt: Any) -> Any:
        return self._s.scalars(stmt)

    async def execute(self, stmt: Any) -> Any:
        return self._s.execute(stmt)

    async def commit(self) -> None:
        self._s.commit()

    async def refresh(self, instance: Any) -> None:
        self._s.refresh(instance)

    async def close(self) -> None:
        self._s.close()
        self._engine.dispose()


def make_memory_async_db() -> AsyncSQLiteSessionAdapter:
    """创建带完整 ORM 建表的内存 SQLite 异步适配会话（零外部依赖）。"""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    return AsyncSQLiteSessionAdapter(session, engine)


def _match_filter(doc: dict[str, Any], flt: dict[str, Any]) -> bool:
    """支持测试所需子集的 MongoDB 查询匹配器。"""
    for k, cond in flt.items():
        val = doc.get(k)
        if isinstance(cond, dict):
            for op, target in cond.items():
                if op == "$in" and val not in target:
                    return False
                elif op == "$ne" and val == target:
                    return False
                elif op == "$gt" and (val is None or not (val > target)):
                    return False
                elif op == "$gte" and (val is None or not (val >= target)):
                    return False
                elif op == "$lte" and (val is None or not (val <= target)):
                    return False
        else:
            if val != cond:
                return False
    return True


class _FakeCursor:
    def __init__(self, docs: list[dict[str, Any]]) -> None:
        self._docs = docs

    def sort(self, field: str, direction: int = 1) -> "_FakeCursor":
        self._docs = sorted(
            self._docs,
            key=lambda d: (d.get(field) or datetime.min, d.get("_seq", 0)),
            reverse=(direction < 0),
        )
        return self

    def skip(self, n: int) -> "_FakeCursor":
        self._docs = self._docs[n:]
        return self

    def limit(self, n: int) -> "_FakeCursor":
        self._docs = self._docs[:n]
        return self

    async def to_list(self, length: int | None = None) -> list[dict[str, Any]]:
        if length is None:
            return [deepcopy(d) for d in self._docs]
        return [deepcopy(d) for d in self._docs[:length]]


class _FakeCollection:
    def __init__(self) -> None:
        self.docs: list[dict[str, Any]] = []
        self._seq: int = 0

    async def insert_one(self, doc: dict[str, Any]) -> None:
        self._seq += 1
        item = deepcopy(doc)
        item["_seq"] = self._seq
        self.docs.append(item)

    async def insert_many(self, docs: list[dict[str, Any]]) -> None:
        for d in docs:
            self._seq += 1
            item = deepcopy(d)
            item["_seq"] = self._seq
            self.docs.append(item)

    async def find_one(self, flt: dict[str, Any]) -> dict[str, Any] | None:
        for d in self.docs:
            if _match_filter(d, flt):
                return deepcopy(d)
        return None

    def find(self, flt: dict[str, Any]) -> _FakeCursor:
        matched = [deepcopy(d) for d in self.docs if _match_filter(d, flt)]
        return _FakeCursor(matched)

    async def count_documents(self, flt: dict[str, Any]) -> int:
        return sum(1 for d in self.docs if _match_filter(d, flt))

    async def update_one(self, flt: dict[str, Any], update: dict[str, Any]) -> None:
        for d in self.docs:
            if _match_filter(d, flt):
                if "$set" in update:
                    for k, v in update["$set"].items():
                        d[k] = deepcopy(v)
                if "$inc" in update:
                    for k, v in update["$inc"].items():
                        d[k] = d.get(k, 0) + v
                return


class FakeMongoDB:
    """提供 `chat_sessions` 与 `chat_messages` 两个内存集合的 MongoDB 替身。"""

    def __init__(self) -> None:
        self.chat_sessions = _FakeCollection()
        self.chat_messages = _FakeCollection()


class FakeRedis:
    """支持热点缓存与滑动窗口限流的内存 Redis 替身。"""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.rate_limit_allow: bool = True

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def setex(self, key: str, ttl: int, value: str) -> None:
        self.store[key] = value
        self.ttls[key] = ttl

    async def incr(self, key: str) -> int:
        val = int(self.store.get(key, "0")) + 1
        self.store[key] = str(val)
        return val

    async def eval(self, _script: str, _numkeys: int, *_args: Any) -> list[int]:
        return [1, 10] if self.rate_limit_allow else [0, 0]


class FakeChatModel:
    """可编程响应的 `ChatModel` 替身，支持 JSON 响应、流式 Token 输出与异常注入。"""

    def __init__(
        self,
        *,
        json_responses: list[dict[str, Any]] | None = None,
        stream_tokens: list[str] | None = None,
        stream_error: Exception | None = None,
    ) -> None:
        self.json_responses = list(json_responses or [{"intent": "travel_qa", "need_rewrite": False, "needs_route_search": False, "entities": ["大理古城"]}])
        self.stream_tokens = list(stream_tokens or ["大理古城推荐品尝烤乳扇[1]。", "\n{{IMG:img_01}}"])
        self.stream_error = stream_error
        self.json_calls: list[list[dict[str, str]]] = []
        self.stream_calls: list[list[dict[str, str]]] = []

    async def ainvoke(self, messages: list[dict[str, str]], temperature: float = 0.2) -> str:
        return "".join(self.stream_tokens)

    async def ainvoke_json(self, messages: list[dict[str, str]], temperature: float = 0.0) -> dict[str, Any]:
        self.json_calls.append(messages)
        if len(self.json_responses) > 1:
            return self.json_responses.pop(0)
        return self.json_responses[0]

    async def astream(self, messages: list[dict[str, str]], temperature: float = 0.2) -> AsyncIterator[str]:
        self.stream_calls.append(messages)
        for tok in self.stream_tokens:
            yield tok
            if self.stream_error is not None:
                raise self.stream_error


class FakeEmbeddingModel:
    """返回固定 1024 维向量的 `EmbeddingModel` 替身。"""

    async def aembed_query(self, text: str) -> list[float]:
        return [0.1] * 1024


class FakeRerankModel:
    """可控分数或异常的 `RerankModel` 替身。"""

    def __init__(self, scores: list[float] | None = None, error: Exception | None = None) -> None:
        self.scores = scores if scores is not None else [0.86]
        self.error = error
        self.calls: int = 0

    async def arerank(self, query: str, documents: list[str], top_n: int = 5) -> list[RerankResult]:
        self.calls += 1
        if self.error is not None:
            raise self.error
        results = []
        for idx in range(min(top_n, len(documents))):
            sc = self.scores[idx] if idx < len(self.scores) else 0.2
            results.append(RerankResult(index=idx, score=sc))
        return results


class FakeWebSearchTool:
    """可控联网返回项的 `WebSearchTool` 替身。"""

    def __init__(self, items: list[WebSearchItem] | None = None) -> None:
        self.items = items if items is not None else [
            WebSearchItem(
                title="大理今日天气与交通",
                url="https://example.com/dali-weather",
                snippet="大理今日晴，15-24℃，高铁站可乘三塔专线直达古城。",
                domain="example.com",
                published_at="2026-12-21",
            )
        ]
        self.calls: list[dict[str, Any]] = []

    async def asearch(self, query: str, top_k: int = 5, freshness: str = "month") -> list[WebSearchItem]:
        self.calls.append({"query": query, "top_k": top_k, "freshness": freshness})
        return self.items[:top_k]


class FakeNeo4jDriver:
    """返回可控图谱记录的 Neo4j AsyncDriver 内存替身，避免单测触碰真实连接池。"""

    def __init__(self, records: list[dict[str, Any]] | None = None) -> None:
        self._records = list(records or [])

    def session(self):
        records = self._records

        class _Sess:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return False

            async def run(self, *_a, **_kw):
                class _Res:
                    async def data(self_inner):
                        return records

                return _Res()

        return _Sess()


class FakeProviderFactory:
    """向 `QAService` 注入可控 Provider 的工厂替身。"""

    def __init__(
        self,
        *,
        main_llm: FakeChatModel | None = None,
        light_llm: FakeChatModel | None = None,
        embedding: FakeEmbeddingModel | None = None,
        rerank: FakeRerankModel | None = None,
        web_search: FakeWebSearchTool | None = None,
    ) -> None:
        self.main_llm = main_llm or FakeChatModel()
        self.light_llm = light_llm or FakeChatModel()
        self.embedding = embedding or FakeEmbeddingModel()
        self.rerank = rerank or FakeRerankModel()
        self.web_search = web_search or FakeWebSearchTool()

    def get_chat_model(self, profile: str = "main") -> FakeChatModel:
        return self.light_llm if profile == "light" else self.main_llm

    def get_embedding_model(self) -> FakeEmbeddingModel:
        return self.embedding

    def get_rerank_model(self) -> FakeRerankModel:
        return self.rerank

    def get_web_search_tool(self) -> FakeWebSearchTool:
        return self.web_search
