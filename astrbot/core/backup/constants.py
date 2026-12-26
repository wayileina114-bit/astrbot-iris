"""AstrBot 备份模块共享常量

此文件定义了导出器和导入器共享的常量，确保两端配置一致。
"""

from pathlib import Path

from sqlmodel import SQLModel

from astrbot.core.db.po import (
    ApiKey,
    Attachment,
    ChatUIProject,
    CommandConfig,
    CommandConflict,
    CompanionCursor,
    CompanionHead,
    CompanionPendingAffect,
    CompanionRevision,
    CompanionVectorJob,
    ConversationV2,
    CronJob,
    DashboardTrustedDevice,
    DrawingReservation,
    DrawingUsageDay,
    ExternalActionJob,
    ExternalSourceFetch,
    ExternalSourceGrant,
    ExternalSourceHead,
    ExternalSourceMedia,
    ExternalSourceObservation,
    ExternalSourceRevision,
    ExternalVisualJob,
    HistorySummaryChunk,
    HistorySummaryPart,
    Persona,
    PersonaFolder,
    PixivDeliveryClaim,
    PixivPageCursor,
    PlatformMessageHistory,
    PlatformNotice,
    PlatformSession,
    PlatformStat,
    Preference,
    ProviderStat,
    QzonePatrolReceipt,
    QzonePatrolReceiptDetail,
    SessionProjectRelation,
    SourceAudioJob,
    SourceHead,
    SourceRevision,
    UmoAlias,
    UmoSender,
    WebChatThread,
)
from astrbot.core.knowledge_base.models import (
    KBDocument,
    KBMedia,
    KnowledgeBase,
)
from astrbot.core.utils.astrbot_path import (
    get_astrbot_config_path,
    get_astrbot_data_path,
    get_astrbot_plugin_data_path,
    get_astrbot_plugin_path,
    get_astrbot_skills_path,
    get_astrbot_t2i_templates_path,
    get_astrbot_temp_path,
    get_astrbot_webchat_path,
    get_astrbot_workspaces_path,
)

# ============================================================
# 共享常量 - 确保导出和导入端配置一致
# ============================================================

# 主数据库模型类映射
MAIN_DB_MODELS: dict[str, type[SQLModel]] = {
    "platform_stats": PlatformStat,
    "provider_stats": ProviderStat,
    "conversations": ConversationV2,
    "cron_jobs": CronJob,
    "personas": Persona,
    "persona_folders": PersonaFolder,
    "preferences": Preference,
    "platform_message_history": PlatformMessageHistory,
    "platform_sessions": PlatformSession,
    "webchat_threads": WebChatThread,
    "chatui_projects": ChatUIProject,
    "session_project_relations": SessionProjectRelation,
    "attachments": Attachment,
    "command_configs": CommandConfig,
    "command_conflicts": CommandConflict,
    "umo_aliases": UmoAlias,
    "umo_senders": UmoSender,
    "api_keys": ApiKey,
    "source_heads": SourceHead,
    "source_revisions": SourceRevision,
    "source_audio_jobs": SourceAudioJob,
    "external_source_heads": ExternalSourceHead,
    "external_source_revisions": ExternalSourceRevision,
    "external_source_observations": ExternalSourceObservation,
    "external_source_fetches": ExternalSourceFetch,
    "external_source_grants": ExternalSourceGrant,
    "external_source_media": ExternalSourceMedia,
    "external_visual_jobs": ExternalVisualJob,
    "external_action_jobs": ExternalActionJob,
    "companion_heads": CompanionHead,
    "companion_revisions": CompanionRevision,
    "companion_pending_affect": CompanionPendingAffect,
    "companion_cursors": CompanionCursor,
    "companion_vector_jobs": CompanionVectorJob,
    "qzone_patrol_receipts": QzonePatrolReceipt,
    "qzone_patrol_receipt_details": QzonePatrolReceiptDetail,
    "drawing_usage_days": DrawingUsageDay,
    "drawing_reservations": DrawingReservation,
    "pixiv_delivery_claims": PixivDeliveryClaim,
    "pixiv_page_cursors": PixivPageCursor,
    "history_summary_parts": HistorySummaryPart,
    "history_summary_chunks": HistorySummaryChunk,
    "platform_notices": PlatformNotice,
}

# Device trust must be re-established after restore, never copied from a backup.
EXCLUDED_MAIN_DB_MODELS: dict[str, type[SQLModel]] = {
    "dashboard_trusted_devices": DashboardTrustedDevice,
}

# 知识库元数据模型类映射
KB_METADATA_MODELS: dict[str, type[SQLModel]] = {
    "knowledge_bases": KnowledgeBase,
    "kb_documents": KBDocument,
    "kb_media": KBMedia,
}

OPTIONAL_CONFIG_FILES = {
    "mcp_server.json": "mcp_config",
    "skills.json": "skills_config",
}

OPTIONAL_DATA_FILES = {
    "companion/attribution.json": (
        "config/companion_attribution.json",
        "companion_attribution",
    ),
}


def get_backup_directories() -> dict[str, str]:
    """获取需要备份的目录列表

    使用 astrbot_path 模块动态获取路径，支持通过环境变量 ASTRBOT_ROOT 自定义根目录。

    Returns:
        dict: 键为备份文件中的目录名称，值为目录的绝对路径
    """
    data = Path(get_astrbot_data_path())
    return {
        "companion_media": str(data / "companion" / "media"),
        "companion_soul": str(data / "companion_soul"),
        "workspaces": get_astrbot_workspaces_path(),
        "plugins": get_astrbot_plugin_path(),  # 插件本体
        "plugin_data": get_astrbot_plugin_data_path(),  # 插件数据
        "config": get_astrbot_config_path(),  # 配置目录
        "t2i_templates": get_astrbot_t2i_templates_path(),  # T2I 模板
        "webchat": get_astrbot_webchat_path(),  # WebChat 数据
        "temp": get_astrbot_temp_path(),  # 临时文件
        "skills": get_astrbot_skills_path(),  # Skills
    }


# 备份清单版本号
BACKUP_MANIFEST_VERSION = "1.1"
