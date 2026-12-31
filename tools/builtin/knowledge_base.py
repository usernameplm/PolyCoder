# tools/builtin/knowledge_base.py
"""
多模态本地知识库检索工具（BM25 + 向量双路召回 + RRF 融合 + Cross-Encoder 重排）。

支持三种文件格式：
  .txt / .md  → TextLoader（切成多个语义 chunk）
  .pdf        → PDFLoader（docling 解析文本/表格/图片 block，表格转 Markdown + 并发调用视觉 LLM 描述图片）
  .jpg .png 等 → ImageLoader（调用视觉 LLM 描述整张图片）

检索算法——三层漏斗（业界两阶段检索的标准架构）：
  1. 双路召回（各取 top 30，便宜且可索引）：
     - 稠密：bge-small-zh-v1.5 编码 512 维向量存 Qdrant（cosine），懂语义；
     - 稀疏：rank-bm25 进程内索引，擅长精确术语/型号/错误码；
  2. RRF 融合（取 top 20）：按"名次"做 Reciprocal Rank Fusion（k=60）——
     双路共识优先，天然消除 cosine 与 BM25 量纲不可比的问题；
  3. Cross-Encoder 重排（bge-reranker）：query 与文档拼接联合编码，attention 层
     词级交互，输出 sigmoid 后 0~1 的相关性分数——精度最高但无法预计算，只对少量
     候选精排。rerank_score 是最终排序依据与未命中判定（全部候选低于 RERANK_MIN_SCORE
     则 found=false，无关查询真拒答——RRF 名次分做不了绝对判断，这一层可以）。

为什么是 bge-small-zh-v1.5 + Qdrant + rank-bm25 + bge-reranker：
  - bge-small-zh-v1.5：BAAI 开源、中文效果强、仅 ~100MB，CPU 就能跑，完全免费、离线、数据不出本地；
  - Qdrant：专用向量库，Docker 一键启动，原生支持 cosine 距离 / HNSW 索引 / 元数据过滤；
  - rank-bm25：纯 Python、零外部服务，索引进程内现建，几万块以内毫秒级；
  - bge-reranker-base：与 bge embedding 同一家（BAAI），中文精排效果好，CPU 可跑
    （20 个候选约 0.5~1s），CrossEncoder 加载即用、无需新增依赖；
  - 四者都无需 API Key，和项目"本地 + Docker 部署"的调性一致。
"""

import asyncio
import json
import re
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sentence_transformers import CrossEncoder, SentenceTransformer
    from rank_bm25 import BM25Okapi

from tools.base import BaseTool
from pc_monitor import probes
from tools.document_loaders.base import DocumentChunk
from providers.types import ToolDefinition


# ── Embedding 模型（进程内单例，避免重复加载 ~100MB 权重）─────────────────────────

_EMBED_MODEL_NAME = "BAAI/bge-small-zh-v1.5"
_EMBED_DIM = 512  # bge-small-zh-v1.5 输出维度
_RRF_K = 60       # RRF 融合常数（业界惯例；越大越平滑，越小越偏向头部名次）
_embedder: "SentenceTransformer | None" = None

# RRF 融合后进入 Cross-Encoder 重排的候选数：比 top_k（3~5）宽、比召回（30+30）窄——
# 漏斗腰部。20 个候选 CPU 精排约 0.5~1s；调小到 10 可减半时延（质量略降）。
_RERANK_N = 20
_reranker: "CrossEncoder | None" = None


def _tokenize(text: str) -> list[str]:
    """BM25 分词：保留字母数字型号/错误码（如 err4001）与单个中文字符。
    与 DDH-main-agent 的 _tokenize 一致——中文按字切，英文/数字按 token 切。"""
    return re.findall(r"[a-z0-9]+|[一-鿿]", text.lower())


def _get_embedder() -> "SentenceTransformer":
    """懒加载 embedding 模型。首次调用会自动从 HuggingFace 下载权重并缓存到本地。"""
    global _embedder
    if _embedder is None:
        from sentence_transformers import SentenceTransformer
        # 首次加载耗时几秒；normalize_embeddings 在 encode 时开启，配合 cosine 距离
        _embedder = SentenceTransformer(_EMBED_MODEL_NAME)
    return _embedder


def _embed(texts: list[str]) -> list[list[float]]:
    """把一批文本编码成归一化向量（L2 归一化后配合 cosine 距离即等价于点积）。"""
    model = _get_embedder()
    vectors = model.encode(
        texts,
        normalize_embeddings=True,   # 归一化，cosine 相似度更稳定
        convert_to_numpy=True,
    )
    return vectors.tolist()


def get_reranker() -> "CrossEncoder":
    """懒加载 Cross-Encoder 重排模型（进程内单例，避免重复加载 ~1.1GB 权重）。

    首次调用需读盘/下载权重（数秒），之后复用。模型名来自 settings.rerank_model
    （.env 的 RERANK_MODEL）。公开命名供 main.py 启动预热调用，避免首次查询多等数秒。
    """
    global _reranker
    if _reranker is None:
        from sentence_transformers import CrossEncoder
        from core.config import settings
        _reranker = CrossEncoder(
            settings.rerank_model,
            max_length=512,   # 超长 searchable_text 截断——重排看头部语义足够
        )
    return _reranker


def _extract_best_chunk(content: str, chunk_size: int = 2000) -> str:
    """返回 chunk 正文（超长才裁剪），检索命中的是整块，这里只做长度兜底。

    为什么是 2000 而不是更早的 500：chunk 本身已由 splitter 按 MAX_TOKENS=350
    （约 700 汉字）控长，500 字符会把相当一部分 chunk 截断成半截规范——而 Skill
    要求"原样引用规范原文、不得编造"，拿到半句规范的 LLM 容易顺势补全（幻觉）。
    2000 足以容纳完整 chunk，截断几乎不再发生；top_k=3 时最多约 6000 字符，
    token 成本可接受。
    """
    content = content.strip()
    if len(content) <= chunk_size:
        return content
    return content[:chunk_size] + "..."


# ── 知识库工具 ─────────────────────────────────────────────────────────────────

class KnowledgeBaseTool(BaseTool):

    def __init__(
        self,
        kb_dir: str = "knowledge_base",
        qdrant_url: str = "http://localhost:6333",
        collection: str = "knowledge_base",
    ):
        self.kb_dir = Path(kb_dir)
        self.collection = collection
        self._qdrant_url = qdrant_url
        self._docs: list[DocumentChunk] = []
        self._bm25: "BM25Okapi | None" = None   # 稀疏索引，_build_index 时现建
        self._loaded = False
        self._load_lock = asyncio.Lock()
        self._qdrant_client = None

    @property
    def _qdrant(self):
        if self._qdrant_client is None:
            from qdrant_client import QdrantClient
            if self._qdrant_url == ":memory:":
                self._qdrant_client = QdrantClient(":memory:")
            else:
                self._qdrant_client = QdrantClient(url=self._qdrant_url)
        return self._qdrant_client

    async def ensure_loaded(self):
        """延迟加载：第一次被调用时触发文档加载 + 建两路索引（向量+BM25），之后直接返回。

        加锁 + double-check：后台预热任务和用户首次调用可能并发到这里，先到的构建、
        后到的排队（醒来后 _loaded 已 True 直接返回）。_build_index 是 CPU 密集的
        同步操作（全量 embedding），放线程池跑，避免阻塞事件循环卡住所有请求。
        """
        if self._loaded:
            return
        async with self._load_lock:
            if self._loaded:
                return
            await self._load_all()
            with probes.step("index"):
                await asyncio.to_thread(self._build_index)
            self._loaded = True

    @probes.watch("load")
    async def _load_all(self):
        """扫描目录，对每个文件调用对应的加载器（得到 DocumentChunk 列表）。"""
        if not self.kb_dir.exists():
            print(f"  [KnowledgeBase] 目录不存在：{self.kb_dir}")
            return

        from tools.document_loaders.text_loader import TextLoader
        from tools.document_loaders.pdf_loader import PDFLoader
        from tools.document_loaders.image_loader import ImageLoader

        text_loader = TextLoader()
        pdf_loader = PDFLoader()
        image_loader = ImageLoader()

        text_paths = (
            sorted(self.kb_dir.rglob("*.txt")) +
            sorted(self.kb_dir.rglob("*.md"))
        )
        pdf_paths = sorted(self.kb_dir.rglob("*.pdf"))
        image_paths = []
        for ext in image_loader.SUPPORTED_EXTENSIONS:
            image_paths.extend(sorted(self.kb_dir.rglob(f"*{ext}")))

        total = len(text_paths) + len(pdf_paths) + len(image_paths)
        print(f"  [KnowledgeBase] 发现 {total} 个文件"
              f"（文本 {len(text_paths)}，PDF {len(pdf_paths)}，图片 {len(image_paths)}）")

        for path in text_paths:
            self._docs.extend(text_loader.load(path))

        if pdf_paths:
            pdf_results = await asyncio.gather(*[
                pdf_loader.load(path) for path in pdf_paths
            ])
            for chunks in pdf_results:
                self._docs.extend(chunks)

        if image_paths:
            img_results = await asyncio.gather(*[
                image_loader.load(path) for path in image_paths
            ])
            for chunks in img_results:
                self._docs.extend(chunks)

        print(f"  [KnowledgeBase] 加载完成，共 {len(self._docs)} 个文档块")

    @staticmethod
    def _index_text(doc: DocumentChunk) -> str:
        """真正拿去检索的文本：优先 searchable_text（含标题路径），回退 text。"""
        return doc.searchable_text or doc.text

    def _build_index(self):
        """建两路索引：Qdrant 稠密向量 + rank-bm25 稀疏索引（都用 searchable_text）。"""
        from qdrant_client.models import Distance, VectorParams, PointStruct
        from rank_bm25 import BM25Okapi

        # 稠密：每次重建 Qdrant 集合（按 embedding 维度 + cosine 距离）
        self._qdrant.recreate_collection(
            collection_name=self.collection,
            vectors_config=VectorParams(size=_EMBED_DIM, distance=Distance.COSINE),
        )
        self._bm25 = None

        if not self._docs:
            return

        index_texts = [self._index_text(doc) for doc in self._docs]

        # 稠密索引：编码 searchable_text → 写入 Qdrant。id 用 chunk 下标，检索后据此回取
        vectors = _embed(index_texts)
        points = [
            PointStruct(
                id=i,
                vector=vec,
                # payload 存原始内容 + 定位信息，命中后直接取回，无需回查文件
                payload={
                    "title": doc.title,
                    "source": doc.source,
                    "text": doc.text,
                    "title_path": doc.title_path,
                    "page_num": doc.page_num,
                    "image_count": doc.image_count,
                },
            )
            for i, (vec, doc) in enumerate(zip(vectors, self._docs))
        ]
        self._qdrant.upsert(collection_name=self.collection, points=points)

        # 稀疏索引：用同一份语料在进程内现建 BM25（下标与 self._docs 对齐）
        self._bm25 = BM25Okapi([_tokenize(t) for t in index_texts])

        print(f"  [KnowledgeBase] 双路索引完成：{len(points)} 个向量"
              f"（{_EMBED_MODEL_NAME}，{_EMBED_DIM} 维）+ BM25 稀疏索引")

    async def reload(self):
        """重新加载知识库并重建向量索引（热更新，不重启服务）。

        ⚠️ 整个流程必须放进 _load_lock：早期版本的 clear() 在锁外执行，
        当预热/前一次加载正在进行时（await 图片描述让出控制权的间隙），
        reload 的 clear 会清掉那次加载已 extend 的中间状态、随后又被
        double-check 拦下自己不干活——最终只剩 gather 之后才 extend 的块，
        之前的文本块全部无声消失。锁内整体串行后，reload 与 ensure_loaded
        互斥，不再交错破坏对方的中间状态。
        """
        async with self._load_lock:
            self._docs.clear()
            self._loaded = False
            await self._load_all()
            with probes.step("index"):
                await asyncio.to_thread(self._build_index)
            self._loaded = True

    @property
    def name(self) -> str:
        return "search_knowledge_base"

    @property
    def description(self) -> str:
        # 只声明"能力"（这个工具能查什么、返回什么），不承载"检索策略"。
        # 何时改写重试、怎么带来源归因等策略，写在 knowledge-base-rag 这个 Skill 里，
        # 由 knowledge_agent 通过 get_skill_guide 按需加载（见 15.11）。
        count = len(self._docs)
        return (
            f"搜索本地知识库（已加载 {count} 个文档块，支持 PDF、图片、文本）。"
            "需要查内部 API 规范、编码规范、错误码、架构约定等文档内容时调用。"
            "采用 BM25 + 向量双路召回、RRF 融合、Cross-Encoder 精排，"
            "返回最相关的文档片段（含 title/source/title_path/rerank_score）作为回答依据；"
            "相关性过低的结果会被过滤，全部过滤时返回 found=false。"
        )

    @property
    def input_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "搜索问题或关键词，越具体结果越准确",
                },
                "top_k": {
                    "type": "integer",
                    "description": "返回最相关的文档数量（1-5），默认 3",
                    "default": 3,
                    "minimum": 1,
                    "maximum": 5,
                },
            },
            "required": ["query"],
        }

    # 双路各召回的候选数（融合前）：取得比 top_k 宽，给 RRF/重排足够的重排空间
    _RECALL_N = 30

    def _dense_rank(self, query: str) -> list[int]:
        """稠密召回：query 编码后在 Qdrant 找近邻，返回 chunk 下标按相似度降序。"""
        with probes.step("embed"):
            query_vec = _embed([query])[0]
        # qdrant-client 1.12+ 已移除废弃的 .search()，统一走 query_points()。
        # 返回 QueryResponse.points（每项含 id / score / payload），按 score 降序。
        with probes.step("vector"):
            response = self._qdrant.query_points(
                collection_name=self.collection,
                query=query_vec,
                limit=self._RECALL_N,
            )
        return [int(p.id) for p in response.points]

    @probes.watch("bm25")
    def _sparse_rank(self, query: str) -> list[int]:
        """稀疏召回：BM25 对 query 打分，返回 chunk 下标按分数降序（取前 _RECALL_N）。"""
        if self._bm25 is None:
            return []
        scores = self._bm25.get_scores(_tokenize(query))
        order = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)
        # 只保留有正分的（BM25 无任何词命中时为 0，无意义）
        return [i for i in order if scores[i] > 0][:self._RECALL_N]

    @probes.watch("rag")
    async def execute(self, inputs: dict) -> str:
        """
        检索知识库：BM25 + 向量双路召回 → RRF 融合 → Cross-Encoder 重排 → top_k。

        三层漏斗（业界两阶段检索的标准架构）：
        1. 召回（各取前 _RECALL_N=30）：BM25 + 向量，便宜且可索引；
        2. RRF 融合（取前 _RERANK_N=20）：名次融合，双路共识优先；
        3. Cross-Encoder 精排：query 与文档联合编码输出相关性（sigmoid 后 0~1），
           rerank_score 为最终排序依据，也是未命中判定——全部候选低于
           settings.rerank_min_score 时 found=false（无关查询真拒答）。

        inputs 字典由 LLM 填写，包含：
            query   搜索问题（必填）
            top_k   返回数量（可选，默认 3）
        """
        await self.ensure_loaded()

        query = inputs.get("query", "")
        top_k = int(inputs.get("top_k", 3))

        if not self._docs:
            probes.mark("empty_index", "rag")
            return json.dumps({
                "error": f"知识库为空。请在 {self.kb_dir}/ 目录放置文档。"
            }, ensure_ascii=False)

        # 1. 双路召回：稠密（语义）+ 稀疏（字面），各得一份按名次排好的 chunk 下标列表
        dense = self._dense_rank(query)
        sparse = self._sparse_rank(query)

        # 2. RRF 融合：每路里第 rank 名（0 基）贡献 1/(k + rank + 1)，两路相加后重排。
        #    只看名次、不看原始分数，天然消除 cosine 与 BM25 量纲不可比的问题。
        rrf: dict[int, float] = {}
        for rank, i in enumerate(dense):
            rrf[i] = rrf.get(i, 0.0) + 1.0 / (_RRF_K + rank + 1)
        for rank, i in enumerate(sparse):
            rrf[i] = rrf.get(i, 0.0) + 1.0 / (_RRF_K + rank + 1)

        # RRF 只负责"选出谁进精排"（名次分无法做绝对判断），最终排序交给重排
        ranked = sorted(rrf, key=lambda i: rrf[i], reverse=True)[:_RERANK_N]
        if not ranked:
            probes.mark("miss", "rag")
            return json.dumps({
                "found": False,
                "message": "未找到相关内容",
            }, ensure_ascii=False)

        # 3. Cross-Encoder 重排：query 与完整 searchable_text（含标题路径）逐对联合编码。
        #    CPU 密集（每对一次前向），放线程池避免阻塞事件循环。
        #    activation_fn 显式传 Sigmoid：ST 5.x 的 predict 默认输出 raw logits，
        #    sigmoid 后才是 0~1 相关性分数（对排序无影响，但阈值判断必须有确定量纲）。
        import torch
        pairs = [(query, self._index_text(self._docs[i])) for i in ranked]
        with probes.step("rerank"):
            scores = await asyncio.to_thread(
                get_reranker().predict, pairs, activation_fn=torch.nn.Sigmoid(),
            )

        order = sorted(range(len(ranked)), key=lambda j: scores[j], reverse=True)
        probes.top_score(float(scores[order[0]]))

        from core.config import settings
        results = []
        for j in order:
            score = float(scores[j])
            if score < settings.rerank_min_score:   # 低于相关性阈值：不相关，其后更低，截断
                break
            i = ranked[j]
            doc = self._docs[i]
            results.append({
                "title": doc.title,
                "source": doc.source,
                "title_path": doc.title_path,          # 命中片段所在的标题层级，供来源归因
                "rerank_score": round(score, 4),       # 最终排序依据：Cross-Encoder 相关性（0~1）
                "rrf_score": round(rrf[i], 4),         # 参考：双路一致性（双路命中≈0.03x / 单路≈0.01x）
                "content": _extract_best_chunk(doc.text),
                "has_images": doc.image_count > 0,
            })
            if len(results) >= top_k:
                break

        if not results:
            probes.mark("miss", "rag")
            return json.dumps({
                "found": False,
                "message": "未找到相关内容",
            }, ensure_ascii=False)

        probes.mark("hit", "rag")
        return json.dumps({
            "found": True,
            "query": query,
            "total_docs": len(self._docs),
            "results": results,
        }, ensure_ascii=False, indent=2)


# ── 全局单例 ─────────────────────────────────────────────────────────────────

_kb_tool_instance: KnowledgeBaseTool | None = None


def get_kb_tool() -> KnowledgeBaseTool:
    """默认配置的全局单例：registry 注册 / KnowledgeAgent / POST /kb/reload 共用。

    为什么要单例：懒加载缓存（_docs / _bm25 / _loaded）都在实例上。若 registry
    和 knowledge_agent 各 new 一个，reload 端点只能刷新其中一个——另一个还拿着
    旧 _docs 和旧 BM25，检索结果与 Qdrant 里的新索引不一致。
    需要自定义 kb_dir / qdrant_url 的测试、demo（如 demo_kb.py 的 :memory: 模式）
    仍直接 new KnowledgeBaseTool(...)，不走本工厂。
    """
    global _kb_tool_instance
    if _kb_tool_instance is None:
        from core.config import settings
        _kb_tool_instance = KnowledgeBaseTool(qdrant_url=settings.qdrant_url)
    return _kb_tool_instance