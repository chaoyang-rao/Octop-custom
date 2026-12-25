"""Feedback forms and the stable sidebar section catalogue."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, Field, field_validator

from octop.infra.enterprise_resources.models import StrictModel

Status = Literal["new", "in_progress", "resolved"]
Kind = Literal["problem", "suggestion", "other"]
DiagnosisId = Annotated[str, Field(pattern=r"^D-[a-f0-9]{32}$")]
FaultStage = Literal["connection", "response", "model", "tool"]
FaultCode = Literal[
    "connect_failed",
    "interrupted",
    "timeout",
    "rate_limit",
    "permission_denied",
    "authentication",
    "insufficient_balance",
    "provider_unavailable",
    "context_length",
    "tool_failed",
    "response_failed",
]
ClientPlatform = Literal["", "macos", "windows", "linux", "web"]

# Section IDs match the sidebar; paths omit account, conversation and file IDs.
SECTIONS = (
    ("general", "feedback.general", "/"),
    ("chat", "nav.chat", "/chat"),
    ("conversations", "nav.conversations", "/conversations"),
    ("experts", "nav.experts", "/experts"),
    ("tasks", "nav.tasks", "/tasks"),
    ("task-queue", "nav.taskQueue", "/task-queue"),
    ("token-usage", "nav.tokenUsage", "/token-usage"),
    ("companion", "nav.companion", "/companion"),
    ("personalization", "nav.personalization", "/personalization"),
    ("channels", "nav.channels", "/personalization/channels"),
    ("connectors", "nav.connectors", "/connectors"),
    ("account-connections", "nav.accountConnections", "/account-connections"),
    ("mobile-access", "nav.mobileAccess", "/mobile-access"),
    ("skill-packages", "nav.skillPackages", "/skill-packages"),
    ("knowledge-bases", "nav.knowledgeBases", "/knowledge-bases"),
    ("bridge", "nav.bridge", "/bridge"),
    ("workbench", "nav.workbench", "/workbench"),
    ("remote-desktop", "nav.remoteDesktop", "/remote-desktop"),
    ("acp", "nav.acp", "/acp"),
    ("admin-users", "nav.adminUsers", "/admin/users"),
    ("models", "nav.models", "/admin/models"),
    ("admin-storage", "nav.adminStorage", "/admin/backend"),
    ("admin-plugins", "nav.adminPlugins", "/admin/plugins"),
    ("admin-security", "nav.security", "/admin/security"),
    ("admin-advanced", "nav.adminAdvanced", "/admin/advanced"),
)
SECTION_KEYS = frozenset(key for key, _, _ in SECTIONS)


class FeedbackCreate(StrictModel):
    submission_key: str = Field(pattern=r"^[a-f0-9]{32}$")
    section: str = Field(max_length=64)
    kind: Kind = "problem"
    title: str = Field(min_length=1, max_length=160)
    content: str = Field(min_length=1, max_length=6000)
    client_version: str = Field(default="", pattern=r"^[a-zA-Z0-9.+_-]{0,80}$")
    client_platform: ClientPlatform = ""
    diagnosis_id: DiagnosisId | None = None

    @field_validator("section")
    @classmethod
    def section_exists(cls, value: str) -> str:
        if value not in SECTION_KEYS:
            raise ValueError("Unknown feedback section")
        return value

    @field_validator("title", "content")
    @classmethod
    def not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Feedback text is required")
        return value.strip()


class FeedbackRecord(BaseModel):
    feedback_id: str
    author_name: str
    section: str
    kind: Kind
    title: str
    content: str
    client_version: str
    client_platform: str
    diagnosis_id: DiagnosisId | None = None
    status: Status
    reply: str
    revision: int
    created_at: int
    updated_at: int


# Never accept exception text, tool arguments or file paths. The dashboard
# renders localized summaries from a closed set of diagnostic identifiers.
FaultDetail = Literal[
    "",
    "tool_schema_not_loaded",
    "tool_not_authorized",
    "path_not_found",
    "windows_absolute_path",
    "windows_shell_syntax",
    "command_failed",
    "invalid_arguments",
    "tool_error",
    "access_denied",
    "tool_timeout",
]


class ChatFault(StrictModel):
    tool_name: str = Field(default="", max_length=128, pattern=r"^(?:[A-Za-z_][A-Za-z0-9_.-]*)?$")
    detail_code: FaultDetail = ""
    outcome: Literal["unknown", "recovered", "partial", "failed"] = "unknown"
    diagnosis_id: DiagnosisId
    stage: FaultStage
    code: FaultCode
    elapsed_ms: int = Field(ge=0, le=86_400_000, strict=True)
    occurred_at: int = Field(ge=0, le=4_102_444_800, strict=True)
    client_version: str = Field(
        default="",
        pattern=r"^(?:[0-9]+(?:\.[0-9]+){0,3}(?:(?:a|b|rc|\.post|\.dev)[0-9]+){0,2})?$",
        max_length=80,
    )


class CompanyChatFault(ChatFault):
    client_platform: ClientPlatform


class ChatFaultRecord(ChatFault):
    id: int
    user_id: int
    author_name: str
    client_platform: ClientPlatform


class ChatFaultList(BaseModel):
    items: list[ChatFaultRecord]
    total: int


class FeedbackList(BaseModel):
    items: list[FeedbackRecord]
    total: int
    limit: int
    offset: int


class FeedbackUpdate(StrictModel):
    expected_revision: int = Field(ge=1)
    status: Status
    reply: str = Field(default="", max_length=4000)


class FeedbackSection(BaseModel):
    key: str
    label_key: str
    path: str


class FeedbackOptions(BaseModel):
    sections: list[FeedbackSection]
    destination: Literal["company", "local"]
    local_admin: bool
    diagnosis_links: bool = False
