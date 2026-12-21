"""MySQL 8.0 初始化迁移脚本：创建全部 8 张核心业务表与索引。

所属模块：Phase 0 公共基础（MySQL Schema 初始化，严格对齐 `docs/specs/00` 第 4.1 节）
核心职责：
    创建系统用户（`sys_user`）、目的地树字典（`dict_destination`）、品类标签（`dict_category_tag`）、
    知识文档主表（`kb_document`）、文档版本表（`kb_document_version`）、文档图片表（`kb_document_image`）、
    问答反馈表（`qa_feedback`）与审计日志表（`sys_audit_log`），并提供对称回滚能力。
核心对外导出：
    - upgrade: 正向建表与建索引
    - downgrade: 逆序删表回滚

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-21
"""

from alembic import op
import sqlalchemy as sa

revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None

# 统一锁定 InnoDB 与 utf8mb4_0900_ai_ci，确保完整支持中文与 Emoji 存储及事务隔离
MYSQL_TABLE_KWARGS = {
    "mysql_charset": "utf8mb4",
    "mysql_collate": "utf8mb4_0900_ai_ci",
    "mysql_engine": "InnoDB",
}


def upgrade() -> None:
    """正向执行初始 8 张业务表及配套唯一约束/复合索引的创建。

    副作用:
        在目标 MySQL 数据库中创建全部 Phase 0 公共基础表结构。
    """
    op.create_table(
        "sys_user",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("username", sa.String(64), nullable=False, unique=True),
        sa.Column("password_hash", sa.String(255), nullable=False),
        sa.Column("display_name", sa.String(64), nullable=False),
        sa.Column("role", sa.Enum("admin", "editor", "staff", name="sys_user_role"), nullable=False, server_default="staff"),
        sa.Column("status", sa.SmallInteger(), nullable=False, server_default="1", comment="1启用 0禁用"),
        sa.Column("last_login_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        **MYSQL_TABLE_KWARGS,
    )

    op.create_table(
        "dict_destination",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("parent_id", sa.BigInteger(), nullable=True, comment="顶级为NULL"),
        # MySQL 唯一索引对 NULL 不判重，通过持久化计算列 IFNULL(parent_id, 0) 保障顶级目的地并发同名唯一性
        sa.Column(
            "parent_id_norm",
            sa.BigInteger(),
            sa.Computed("IFNULL(parent_id, 0)", persisted=True),
            nullable=False,
            comment="并发唯一性归一化列（规避NULL不判重）",
        ),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("level", sa.Enum("province", "city", "scenic", name="destination_level"), nullable=False),
        sa.Column("path", sa.String(255), nullable=False, comment="规范路径如 /云南/大理/大理古城"),
        sa.Column("aliases", sa.JSON(), nullable=True, comment="别名数组，供实体归一化"),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("is_enabled", sa.SmallInteger(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("parent_id_norm", "name", name="uk_parent_norm_name"),
        **MYSQL_TABLE_KWARGS,
    )
    op.create_index("idx_path", "dict_destination", ["path"])

    op.create_table(
        "dict_category_tag",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("category", sa.Enum("traffic", "scenic", "route", "food", "hotel", name="kb_category"), nullable=False),
        sa.Column("tag_name", sa.String(64), nullable=False),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("is_enabled", sa.SmallInteger(), nullable=False, server_default="1"),
        sa.UniqueConstraint("category", "tag_name", name="uk_cat_tag"),
        **MYSQL_TABLE_KWARGS,
    )

    op.create_table(
        "kb_document",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("destination_id", sa.BigInteger(), nullable=False),
        sa.Column("destination_path", sa.String(255), nullable=False),
        sa.Column("category", sa.Enum("traffic", "scenic", "route", "food", "hotel", name="kb_category"), nullable=False),
        sa.Column("tags", sa.JSON(), nullable=True),
        sa.Column("visibility", sa.Enum("public", "internal", name="kb_visibility"), nullable=False, server_default="public"),
        sa.Column("valid_from", sa.Date(), nullable=False),
        sa.Column("valid_to", sa.Date(), nullable=True, comment="NULL表示长期有效"),
        sa.Column("current_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("minio_object_key", sa.String(512), nullable=False),
        sa.Column("md_object_key", sa.String(512), nullable=True),
        sa.Column("file_ext", sa.String(16), nullable=False),
        sa.Column("file_size", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("parse_status", sa.Enum("pending", "processing", "ready", "failed", name="doc_parse_status"), nullable=False, server_default="pending"),
        sa.Column("error_msg", sa.Text(), nullable=True),
        sa.Column("is_enabled", sa.SmallInteger(), nullable=False, server_default="1"),
        sa.Column("remark", sa.String(500), nullable=True),
        sa.Column("created_by", sa.BigInteger(), nullable=False),
        sa.Column("updated_by", sa.BigInteger(), nullable=False),
        sa.Column("is_deleted", sa.SmallInteger(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        **MYSQL_TABLE_KWARGS,
    )
    # 覆盖 B 端文档筛选与检索前 MySQL 二次核验（红线 1 / P0-01/02）的高频组合条件
    op.create_index("idx_filter", "kb_document", ["is_deleted", "is_enabled", "visibility", "category", "destination_path"])
    op.create_index("idx_valid_to", "kb_document", ["valid_to"])
    op.create_index("idx_parse_status", "kb_document", ["parse_status"])

    op.create_table(
        "kb_document_version",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("doc_id", sa.BigInteger(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("file_name", sa.String(255), nullable=False),
        sa.Column("file_hash", sa.CHAR(64), nullable=False, comment="SHA-256"),
        sa.Column("minio_object_key", sa.String(512), nullable=False),
        sa.Column("md_object_key", sa.String(512), nullable=True),
        sa.Column("chunk_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("entity_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("image_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.Enum("pending", "processing", "active", "archived", "failed", name="doc_ver_status"), nullable=False, server_default="pending"),
        sa.Column("error_msg", sa.Text(), nullable=True),
        sa.Column("created_by", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("doc_id", "version", name="uk_doc_ver"),
        **MYSQL_TABLE_KWARGS,
    )
    op.create_index("idx_doc_status", "kb_document_version", ["doc_id", "status"])

    op.create_table(
        "kb_document_image",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("doc_id", sa.BigInteger(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("image_key", sa.String(64), nullable=False, unique=True),
        sa.Column("minio_object_key", sa.String(512), nullable=False),
        sa.Column("mime_type", sa.String(64), nullable=False),
        sa.Column("visibility", sa.Enum("public", "internal", name="kb_visibility"), nullable=False),
        sa.Column("caption_hint", sa.String(255), nullable=True),
        sa.Column("is_deleted", sa.SmallInteger(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        **MYSQL_TABLE_KWARGS,
    )
    op.create_index("idx_doc_ver", "kb_document_image", ["doc_id", "version"])

    op.create_table(
        "qa_feedback",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("session_id", sa.String(64), nullable=False),
        sa.Column("message_id", sa.String(64), nullable=False),
        sa.Column("client_type", sa.Enum("c_end", "b_end", name="fb_client_type"), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=True),
        sa.Column("rating", sa.Enum("up", "down", name="fb_rating"), nullable=False),
        sa.Column("reason_tags", sa.JSON(), nullable=True),
        sa.Column("comment", sa.String(1000), nullable=True),
        sa.Column("status", sa.Enum("pending", "resolved", "ignored", name="fb_status"), nullable=False, server_default="pending"),
        sa.Column("related_doc_ids", sa.JSON(), nullable=True),
        sa.Column("source_type", sa.String(16), nullable=True),
        sa.Column("handler_id", sa.BigInteger(), nullable=True),
        sa.Column("handle_note", sa.String(500), nullable=True),
        sa.Column("handled_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        # 同一条回答在单端仅允许保留一条最新反馈记录，防止重复提交污染负反馈统计
        sa.UniqueConstraint("message_id", "client_type", name="uk_msg_client"),
        **MYSQL_TABLE_KWARGS,
    )
    op.create_index("idx_status_rating", "qa_feedback", ["status", "rating", "created_at"])

    op.create_table(
        "sys_audit_log",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.BigInteger(), nullable=True),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("target_type", sa.String(32), nullable=False),
        sa.Column("target_id", sa.String(64), nullable=False),
        sa.Column("detail", sa.JSON(), nullable=True),
        sa.Column("ip", sa.String(64), nullable=True),
        sa.Column("trace_id", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        **MYSQL_TABLE_KWARGS,
    )
    op.create_index("idx_action_time", "sys_audit_log", ["action", "created_at"])


def downgrade() -> None:
    """逆序删除初始迁移创建的全部 8 张业务表。

    副作用:
        彻底清理 MySQL 业务表及所有数据，仅用于开发/测试环境回滚。
    """
    op.drop_table("sys_audit_log")
    op.drop_table("qa_feedback")
    op.drop_table("kb_document_image")
    op.drop_table("kb_document_version")
    op.drop_table("kb_document")
    op.drop_table("dict_category_tag")
    op.drop_table("dict_destination")
    op.drop_table("sys_user")
