"""只接受用户明确自述的增量。保留原句，避免把模型对能力的猜测持久化。"""

import re
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field

from app.models.memory import MAX_TEXT_CHARS, normalize_text

ProfileField = Literal["role", "stage", "technicalBackground", "learningGoal", "globalPreference"]
PROFILE_FIELDS = get_args(ProfileField)


class ProfileUpdate(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", populate_by_name=True)

    field: ProfileField
    value: str = Field(min_length=2, max_length=MAX_TEXT_CHARS)
    source_turn_no: int = Field(alias="sourceTurnNo", gt=0)


def is_temporary(text: str) -> bool:
    return bool(re.search(
        r"这次|本次|这轮|本轮|今天|这回|暂时|仅限|下次|以后再|[？?]|吗$|假如|假设|如果|可能|不确定|扮演|例如|比如|举例|\bthis time\b",
        text, re.I,
    ))


def is_project_role(text: str) -> bool:
    return bool(
        not is_temporary(text)
        and re.search(r"项目|本仓库|这个仓库", text)
        and re.search(r"我.{0,32}(?:是|负责|担任|角色|身份|做)", text)
    )


def _field(text: str) -> ProfileField | None:
    if re.search(r"全局|所有项目|任何项目|跨项目|每个项目|不论哪个项目", text):
        if re.search(r"偏好|喜欢|习惯|默认|回答|回复|讲解|解释|输出|优先|先给", text):
            return "globalPreference"
        return None
    if re.search(r"项目|仓库", text):
        return None
    if re.match(r"(?:我的)?(?:学习目标|目标是)|我(?:想|希望|计划|正在)(?:学习|学会|掌握|找|应聘)", text):
        return "learningGoal"
    if re.match(r"我(?:是|现在|目前|在读|今年|读|处于)*(?:大[一二三四五]|研[一二三]|高[一二三]|本科|硕士|博士|入门阶段)", text):
        return "stage"
    if re.match(r"(?:我的)?(?:技术背景|技术栈)|我(?:主要|目前|平时)?(?:熟悉|擅长|会用|常用|有.+基础|不熟悉|精通|使用)", text):
        return "technicalBackground"
    if re.match(r"我(?:现在|目前)?(?:是(?!否)|从事|做|担任)|我的(?:角色|身份|职业)是", text):
        return "role"
    return None


def explicit_updates(text: str, turn_no: int) -> list[ProfileUpdate]:
    if is_temporary(text) or is_project_role(text):
        return []
    if re.search(r"项目|仓库", text) and _field(text) != "globalPreference":
        return []
    updates = []
    for part in re.split(r"[，,。；;\n！!]", text):
        value = normalize_text(part)
        if 2 <= len(value) <= MAX_TEXT_CHARS and (key := _field(value)):
            updates.append(ProfileUpdate(field=key, value=value, source_turn_no=turn_no))
    return updates
