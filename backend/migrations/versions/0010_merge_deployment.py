"""合并部署运维与培训功能两条迁移历史。"""

revision = "0010_merge_deployment"
down_revision = ("0004_app_settings", "0009_knowledge_scripts")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
