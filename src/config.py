from __future__ import annotations

from dataclasses import dataclass, field, fields
from typing import Any, Dict, Mapping, Tuple
from .ai_summary_service import validate_prompt_template, DEFAULT_PROMPT_TEMPLATE


DEFAULT_CONFIG = {
    "input_root": "./data/projects",
    "output_root": "",
    "recursive_scan": False,
    "web_browse_roots": [],
    "default_interval_seconds": 20,
    "final_grace_seconds": 20,
    "merge_character_images": False,
    "merge_character_images_max": 3,
    "max_images_per_character": 0,
    "random_select_character_images": False,
    "show_image_selection_details": False,
    "send_timeout_seconds": 90,
    "score_min": 1,
    "score_max": 10,
    "same_user_vote_policy": "last_wins",
    "allow_quoted_vote_after_window": True,
    "ack_vote": False,
    "admin_only_start": True,
    "allowed_group_ids": [],
    "report_mode": "directory",
    "report_include_participants": True,
    "report_include_avatars": True,
    "report_image_format": "webp",
    "report_image_policy": "character_cover",
    "report_image_max_width": 1920,
    "report_image_max_height": 1920,
    "report_image_quality": 82,
    "thumbnail_width": 480,
    "thumbnail_quality": 72,
    "strip_metadata": True,
    "single_html_max_mb": 50,
    "ai_summary_enabled": True,
    "ai_provider_id": "",
    "ai_prompt_template": DEFAULT_PROMPT_TEMPLATE,
    "ai_top_n": 5,
    "ai_bottom_n": 3,
    "auto_resume_after_restart": False,
    "auto_cleanup_reports": False,
    "report_retention_days": 30,
    "avatar_cache_retention_days": 30,
    "thumbnail_cache_retention_days": 7,
    "thumbnail_cache_max_mb": 64,
    "max_send_retries": 3,
    "send_retry_base_seconds": 2,
    "send_failure_pause_threshold": 3,
    "notify_on_finish": True,
    "auto_report_on_finish": True,
    "send_report_html": False,
    "machine_api_enabled": False,
    "machine_api_secret": "",
    "machine_api_allowed_umos": [],
    "machine_api_max_skew_seconds": 120,
    "external_connector_enabled": False,
    "external_connector_base_url": '',
    "external_connector_token": '',
    "external_connector_timeout_seconds": 15,
    "external_connector_include_character_bio": True,
}


def _flatten_mapping(mapping: Mapping[str, Any]) -> Dict[str, Any]:
    """AstrBot 按 _conf_schema.json 的分组保存配置，这里同时兼容分组与扁平两种结构。"""
    flat: Dict[str, Any] = {}
    for key, value in mapping.items():
        if isinstance(value, Mapping):
            flat.update(_flatten_mapping(value))
        else:
            flat[key] = value
    return flat


@dataclass(frozen=True)
class VoteConfig:
    input_root: str
    output_root: str
    recursive_scan: bool = False
    web_browse_roots: Tuple[str, ...] = ()
    default_interval_seconds: int = 20
    final_grace_seconds: int = 20
    merge_character_images: bool = False
    merge_character_images_max: int = 3
    max_images_per_character: int = 0
    random_select_character_images: bool = False
    show_image_selection_details: bool = False
    send_timeout_seconds: int = 90
    score_min: int = 1
    score_max: int = 10
    same_user_vote_policy: str = "last_wins"
    allow_quoted_vote_after_window: bool = True
    ack_vote: bool = False
    admin_only_start: bool = True
    allowed_group_ids: Tuple[str, ...] = ()
    report_mode: str = "directory"
    report_include_participants: bool = True
    report_include_avatars: bool = True
    report_image_policy: str = "character_cover"
    report_image_format: str = "webp"
    report_image_max_width: int = 1920
    report_image_max_height: int = 1920
    report_image_quality: int = 82
    thumbnail_width: int = 480
    thumbnail_quality: int = 72
    strip_metadata: bool = True
    single_html_max_mb: int = 50
    ai_summary_enabled: bool = True
    ai_provider_id: str = ""
    ai_prompt_template: str = DEFAULT_PROMPT_TEMPLATE
    ai_top_n: int = 5
    ai_bottom_n: int = 3
    auto_resume_after_restart: bool = False
    auto_cleanup_reports: bool = False
    report_retention_days: int = 30
    avatar_cache_retention_days: int = 30
    thumbnail_cache_retention_days: int = 7
    thumbnail_cache_max_mb: int = 64
    max_send_retries: int = 3
    send_retry_base_seconds: int = 2
    send_failure_pause_threshold: int = 3
    notify_on_finish: bool = True
    auto_report_on_finish: bool = True
    send_report_html: bool = False
    machine_api_enabled: bool = False
    machine_api_secret: str = field(default="", repr=False)
    machine_api_allowed_umos: Tuple[str, ...] = ()
    machine_api_max_skew_seconds: int = 120
    external_connector_enabled: bool = False
    external_connector_base_url: str = ''
    external_connector_token: str = field(default="", repr=False)
    external_connector_timeout_seconds: int = 15
    external_connector_include_character_bio: bool = True

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, Any]) -> "VoteConfig":
        values: Dict[str, Any] = dict(DEFAULT_CONFIG)
        values.update(_flatten_mapping(mapping))
        field_names = {item.name for item in fields(cls)}
        values = {key: value for key, value in values.items() if key in field_names}
        umos = values["machine_api_allowed_umos"]
        if not isinstance(umos, (tuple, list)) or not all(isinstance(u, str) for u in umos):
            raise ValueError("机器群白名单必须为文本列表")
        values["machine_api_allowed_umos"] = tuple(umos)
        values["allowed_group_ids"] = tuple(str(item) for item in values.get("allowed_group_ids", []))
        values["web_browse_roots"] = tuple(str(item) for item in values.get("web_browse_roots", []))
        if isinstance(values.get("ai_prompt_template"), str) and not values["ai_prompt_template"].strip():
            values["ai_prompt_template"] = DEFAULT_PROMPT_TEMPLATE
        config = cls(**values)
        config.validate()
        return config

    def validate(self) -> None:
        if type(self.max_images_per_character) is not int or self.max_images_per_character < 0:
            raise ValueError("max_images_per_character must be a non-negative integer")
        if type(self.random_select_character_images) is not bool:
            raise ValueError("random_select_character_images must be a boolean")
        if type(self.show_image_selection_details) is not bool:
            raise ValueError("show_image_selection_details must be a boolean")
        if type(self.machine_api_enabled) is not bool or not isinstance(self.machine_api_secret, str):
            raise ValueError("机器接口配置无效")
        if type(self.machine_api_max_skew_seconds) is not int or not 10 <= self.machine_api_max_skew_seconds <= 600:
            raise ValueError("机器时钟偏差须为 10 至 600 秒")
        if not isinstance(self.external_connector_base_url, str) or not isinstance(self.external_connector_token, str):
            raise ValueError("连接器地址与令牌必须为文本")
        if type(self.external_connector_timeout_seconds) is not int or self.external_connector_timeout_seconds <= 0:
            raise ValueError("连接器超时必须为正整数")
        if type(self.external_connector_enabled) is not bool or type(self.external_connector_include_character_bio) is not bool:
            raise ValueError("连接器开关必须为布尔值")
        validate_prompt_template(self.ai_prompt_template)
        if self.score_min < 0 or self.score_max > 100 or self.score_min > self.score_max:
            raise ValueError("score_min/score_max must satisfy 0 <= min <= max <= 100")
        if self.default_interval_seconds <= 0:
            raise ValueError("default_interval_seconds must be positive")
        if self.final_grace_seconds < 0:
            raise ValueError("final_grace_seconds cannot be negative")
        if self.same_user_vote_policy not in {"last_wins", "first_wins", "max_score", "min_score"}:
            raise ValueError(
                "same_user_vote_policy must be one of last_wins / first_wins / max_score / min_score"
            )
        if self.report_mode not in {"directory", "single_html"}:
            raise ValueError("report_mode must be directory or single_html")
        if self.report_image_policy not in {"character_cover", "all"}:
            raise ValueError("report_image_policy must be character_cover or all")
        if self.report_image_format.lower() not in {"webp", "jpeg", "jpg", "png"}:
            raise ValueError("unsupported report image format")
        for name in ("report_image_quality", "thumbnail_quality"):
            value = getattr(self, name)
            if not 1 <= value <= 100:
                raise ValueError("%s must be between 1 and 100" % name)
        for name in ("report_image_max_width", "report_image_max_height", "thumbnail_width"):
            if getattr(self, name) <= 0:
                raise ValueError("%s must be positive" % name)
        if self.single_html_max_mb <= 0:
            raise ValueError("single_html_max_mb must be positive")
        if self.ai_top_n < 0 or self.ai_bottom_n < 0:
            raise ValueError("ai_top_n/ai_bottom_n cannot be negative")
        if self.send_failure_pause_threshold < 0:
            raise ValueError("send_failure_pause_threshold cannot be negative")
        if self.thumbnail_cache_retention_days <= 0 or self.thumbnail_cache_max_mb <= 0:
            raise ValueError("thumbnail cache retention and size must be positive")
        if self.avatar_cache_retention_days < 0:
            raise ValueError("avatar_cache_retention_days cannot be negative")

    @property
    def effective_final_grace_seconds(self) -> int:
        return max(self.final_grace_seconds, self.default_interval_seconds, 20)
