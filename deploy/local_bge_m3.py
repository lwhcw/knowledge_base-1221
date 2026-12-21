"""M09 本机开发推理入口，导出 create_app 与 main，从磁盘加载 BGE-M3 并提供稠密向量接口。"""

import argparse
from hmac import compare_digest
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Annotated

import numpy as np
import uvicorn
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field, StringConstraints
from pydantic_settings import BaseSettings, SettingsConfigDict

if TYPE_CHECKING:
    from sentence_transformers import SentenceTransformer


class LocalEmbeddingSettings(BaseSettings):
    """从部署配置读取 M09 已有的模型标识、维度与访问凭证。"""

    model_config = SettingsConfigDict(
        env_file=Path(__file__).with_name(".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )
    EMBED_MODEL: str
    EMBED_DIM: int
    EMBED_API_KEY: str = ""


EmbeddingText = Annotated[str, StringConstraints(min_length=1, max_length=6000)]
EmbeddingBatch = Annotated[list[EmbeddingText], Field(min_length=1, max_length=32)]


class EmbeddingRequest(BaseModel):
    """接收 M09 使用的 OpenAI 兼容模型标识与单条或批量文本。"""

    model: str
    input: EmbeddingText | EmbeddingBatch


def create_app(
    model: "SentenceTransformer", settings: LocalEmbeddingSettings
) -> FastAPI:
    """创建本机推理应用，串行占用显卡并按输入顺序输出有限的稠密向量。"""
    if model.get_sentence_embedding_dimension() != settings.EMBED_DIM:
        raise RuntimeError("本地模型的向量维度与 EMBED_DIM 不一致")
    app = FastAPI(title="本机 BGE-M3 Embedding")
    inference_lock = Lock()

    @app.post("/v1/embeddings")
    def embeddings(
        request: EmbeddingRequest, authorization: Annotated[str | None, Header()] = None
    ):
        """验证模型和凭证，返回带原始下标的向量批次。"""
        if settings.EMBED_API_KEY and not compare_digest(
            (authorization or "").encode(),
            f"Bearer {settings.EMBED_API_KEY}".encode(),
        ):
            raise HTTPException(status_code=401, detail="Embedding 凭证无效")
        if request.model != settings.EMBED_MODEL:
            raise HTTPException(
                status_code=404, detail="本机未部署请求的 Embedding 模型"
            )
        texts = [request.input] if isinstance(request.input, str) else request.input
        # 单卡每次只处理一个请求，将批量输入拆成小批，控制峰值显存。
        with inference_lock:
            vectors = model.encode(
                texts, batch_size=2, normalize_embeddings=True, show_progress_bar=False
            )
        if (
            vectors.shape != (len(texts), settings.EMBED_DIM)
            or not np.isfinite(vectors).all()
        ):
            raise HTTPException(status_code=500, detail="Embedding 向量维度或数值无效")
        return {
            "object": "list",
            "model": settings.EMBED_MODEL,
            "data": [
                {"object": "embedding", "index": index, "embedding": vector.tolist()}
                for index, vector in enumerate(vectors)
            ],
        }

    return app


def main() -> None:
    """从指定本地目录离线加载模型，在 Windows 本机回环地址启动服务。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--model-path", required=True, type=Path, help="本地模型权重目录"
    )
    parser.add_argument("--port", default=8001, type=int, help="本机 HTTP 端口")
    parser.add_argument(
        "--device", default="auto", choices=("auto", "cuda", "cpu"), help="推理设备"
    )
    args = parser.parse_args()
    if not args.model_path.is_dir():
        parser.error("模型路径必须是已存在的本地目录")
    settings = LocalEmbeddingSettings()

    import torch
    from sentence_transformers import SentenceTransformer

    device = args.device
    if device == "auto":
        device = "cuda" if torch.cuda.is_available() else "cpu"
    model = SentenceTransformer(
        str(args.model_path.resolve()),
        device=device,
        local_files_only=True,
        trust_remote_code=False,
        model_kwargs={"torch_dtype": torch.float16} if device == "cuda" else {},
    )
    app = create_app(model, settings)
    # 启动前完成一次推理，避免首个后端健康检查承担 CUDA 初始化时间。
    model.encode(
        ["本地向量服务探活"], normalize_embeddings=True, show_progress_bar=False
    )
    uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False)


if __name__ == "__main__":
    main()
