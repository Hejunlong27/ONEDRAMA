"""配置系统（规范 §15）。

原则：
1. 密钥只从环境变量读取，**永不落盘、永不进日志、永不进请求快照**。
2. 模型选型与「算力位置」是配置项，不是代码常量 —— 这是本项目支持
   「先走 RunningHub 云工作流 → 后期迁自租独占 GPU」的关键。
3. 一切预算与重试上限可配置（规范 §7.4）。
"""

from __future__ import annotations

from enum import Enum
from pathlib import Path

from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Capability(str, Enum):
    """模型能力分类。"""

    TTS = "tts"
    IMAGE = "image"
    VIDEO = "video"
    LLM = "llm"


class ComputeBackend(str, Enum):
    """★ 算力位置。

    同一个模型的调用口径在上面完全一致，只有 backend 不同。
    迁移 = 改配置，不改业务代码。
    """

    RUNNINGHUB_WORKFLOW = "runninghub_workflow"  # 阶段一：云工作流（boss 自建）
    RUNNINGHUB_MODEL_API = "runninghub_model_api"  # 备选：平台标准模型 API
    LOCAL_GPU = "local_gpu"  # 阶段二：自租独占 GPU / 本机 GPU
    LOCAL_CPU = "local_cpu"  # 兜底：无 GPU（仅限轻量模型）
    #: 本地官方 CLI（如即梦 dreamina）—— 走本机已登录的官方工具
    LOCAL_CLI = "local_cli"
    MOCK = "mock"  # 测试/干跑


class ModelBinding(BaseModel):
    """一个能力位绑定到哪个模型、跑在哪里。"""

    key: str
    backend: ComputeBackend

    #: 远程通道参数（RunningHub 工作流/AI 应用）
    remote_workflow_id: str | None = None
    remote_webapp_id: str | None = None
    remote_endpoint: str | None = None

    #: 本地产物路径 / 推理入口
    local_weights_dir: str | None = None
    local_endpoint: str | None = None

    #: 许可与合规元数据（规范 §18 第 8 条：必须留存来源与许可）
    license_name: str = "UNKNOWN"
    license_note: str = ""
    requires_commercial_review: bool = False

    #: 资源画像（用于判断本机/租赁 GPU 是否够用）
    min_vram_gb: float | None = None

    def is_remote(self) -> bool:
        return self.backend in (
            ComputeBackend.RUNNINGHUB_WORKFLOW,
            ComputeBackend.RUNNINGHUB_MODEL_API,
        )

    def is_local(self) -> bool:
        return self.backend in (ComputeBackend.LOCAL_GPU, ComputeBackend.LOCAL_CPU)

    def is_cloud_workflow(self) -> bool:
        """是否走 RunningHub 云端工作流（boss 自建的那条）。"""
        return self.backend is ComputeBackend.RUNNINGHUB_WORKFLOW


class BudgetConfig(BaseModel):
    """预算与重试上限（规范 §7.4 / §9.6）。"""

    project_budget_limit: float = 10.00
    per_shot_budget_limit: float = 0.20
    dynamic_coverage_target: float = 0.20

    max_attempts_default: int = 2
    max_attempts_network: int = 3
    backoff_seconds: tuple[int, ...] = (8, 16, 32, 64, 90)

    #: 钱包/算力点耗尽时，是否硬停止新增付费任务
    halt_on_budget_exhausted: bool = True


class PathConfig(BaseModel):
    """本地存储路径。MVP 用本地目录；S3/MinIO 在 Phase 7 接入。"""

    root: Path = PROJECT_ROOT / "storage"
    db_path: Path = PROJECT_ROOT / "storage" / "autodrama.db"
    assets_dir: Path = PROJECT_ROOT / "storage" / "assets"
    artifacts_dir: Path = PROJECT_ROOT / "storage" / "artifacts"
    manifests_dir: Path = PROJECT_ROOT / "workflows" / "manifests"

    def ensure(self) -> None:
        for p in (self.root, self.assets_dir, self.artifacts_dir, self.manifests_dir):
            p.mkdir(parents=True, exist_ok=True)


class Secrets(BaseModel):
    """密钥容器。使用 SecretStr，repr 与日志自动打码。"""

    runninghub_api_key: SecretStr | None = None
    llm_api_key: SecretStr | None = None

    model_config = {"arbitrary_types_allowed": True}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        # 只写变量名与占位符，不提交真实密钥（规范 §15）
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_env: str = "development"
    log_level: str = "INFO"

    paths: PathConfig = Field(default_factory=PathConfig)
    budget: BudgetConfig = Field(default_factory=BudgetConfig)

    #: ★ 三个能力位的模型绑定 —— 迁移只改这里
    tts: ModelBinding = Field(
        default_factory=lambda: ModelBinding(
            key="indextts-2.5",
            backend=ComputeBackend.LOCAL_GPU,
            license_name="bilibili-model-license",
            license_note=(
                "月活>1亿 或 年营收>10亿元 的主体需另行书面授权；"
                "禁止用于虚假信息/歧视/侵犯隐私内容；禁止医疗、自动驾驶等高风险场景。"
            ),
            requires_commercial_review=False,
            min_vram_gb=6.0,
        )
    )
    #: ★ 图像默认走即梦 4.0（boss 会员权益下积分消耗为 0，实测 12.2s/张 @2560×1440）
    #: 备选：本地 ComfyUI + Qwen-Image-2.1（50s/张，占 GPU 但完全离线）
    image: ModelBinding = Field(
        default_factory=lambda: ModelBinding(
            key="dreamina-4.0",
            backend=ComputeBackend.LOCAL_CLI,
            license_name="commercial-service",
            license_note=(
                "即梦（Dreamina）官方 CLI。★ 硬约束：只允许 model_version=4.0，"
                "该版本在会员权益下 0 积分；**禁止调用其它版本的生图模型或任何视频模型**"
                "（见 autodrama/providers/image/dreamina.py 的白名单）。"
            ),
            requires_commercial_review=True,
        )
    )
    #: 本地 ComfyUI 通道（备选，离线可用）
    comfyui_image: ModelBinding = Field(
        default_factory=lambda: ModelBinding(
            key="qwen-image-2.1",
            backend=ComputeBackend.LOCAL_GPU,
            license_name="apache-2.0",
            license_note="Qwen-Image-2.1 权重 Apache-2.0；本地 ComfyUI 实例自带环境",
            min_vram_gb=8.0,
        )
    )
    video: ModelBinding = Field(
        default_factory=lambda: ModelBinding(
            key="ltx-2.3",
            backend=ComputeBackend.RUNNINGHUB_WORKFLOW,
            license_name="TO_VERIFY",
            license_note="LTX-2.3 权重许可待核查；工作流许可待核查",
        )
    )

    #: LLM 端点（OpenAI 兼容）。实测可用模型：qwen-plus / qwen-max
    llm_base_url: str = "https://maas.qianwenaiapi.com/compatible-mode/v1"
    llm_model: str = "qwen-plus"

    #: ★ 默认画风 key（来自 RHSTORY 画风库 306 条，见 autodrama/data/styles.json）
    #: 漫剧偏 2D，默认取「日式赛璐璐」。可选：cinematic / ink-wash / cyberpunk ...
    default_style_key: str = "cel-shading"
    #: 画风提示词语言偏好。注意：库里 137 条的「中文」栏实际是英文，会如实回退。
    style_prompt_lang: str = "zh"

    #: 密钥（env：RUNNINGHUB_API_KEY / LLM_API_KEY）
    runninghub_api_key: SecretStr | None = None
    llm_api_key: SecretStr | None = None

    def secrets(self) -> Secrets:
        return Secrets(
            runninghub_api_key=self.runninghub_api_key,
            llm_api_key=self.llm_api_key,
        )

    def binding_for(self, capability: Capability) -> ModelBinding:
        if capability is Capability.TTS:
            return self.tts
        if capability is Capability.IMAGE:
            return self.image
        if capability is Capability.VIDEO:
            return self.video
        raise KeyError(f"no binding for capability={capability}")

    def migrate_backend(
        self, capability: Capability, backend: ComputeBackend
    ) -> "Settings":
        """把某个能力位切换到另一个算力位置。

        ★ 这就是「云工作流 → 自租独占 GPU」的迁移动作，业务代码零改动。
        """
        binding = self.binding_for(capability)
        if not isinstance(backend, ComputeBackend):
            backend = ComputeBackend(backend)
        copy = self.model_copy(deep=True)
        updated = binding.model_copy(update={"backend": backend})
        if capability is Capability.TTS:
            copy.tts = updated
        elif capability is Capability.IMAGE:
            copy.image = updated
        else:
            copy.video = updated
        return copy


#: 未配置算力位置的模型登记表（供文档与健康检查使用）
MODEL_CATALOG: dict[str, dict] = {
    "indextts-2.5": {
        "capability": Capability.TTS.value,
        "vendor": "bilibili IndexTeam",
        "open_source": True,
        "languages": ["zh", "en", "ja", "es", "ar"],
        "highlights": ["情感与音色解耦", "零样本音色克隆", "精准卡时长"],
        "min_vram_gb": 6.0,
    },
    "qwen-image-2.1": {
        "capability": Capability.IMAGE.value,
        "vendor": "Alibaba Qwen",
        "open_source": True,
        "params_b": 7,
        "min_vram_gb": 16.0,
    },
    "ltx-2.3": {
        "capability": Capability.VIDEO.value,
        "vendor": "Lightricks (via RunningHub)",
        "open_source": "TO_VERIFY",
    },
}
