"""用户画像与项目偏好共享调用者事务，不依赖向量索引。"""

import json

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.memory import detect_explicit
from app.models.memory import MAX_TEXT_CHARS, MemoryScope, MemoryStatus, MemoryType
from app.models.profile import PROFILE_FIELDS, ProfileUpdate, explicit_updates
from app.store.orm import Memory, Turn, UserProfile


async def _replace(s, row, profile, sources):
    result = await s.execute(update(UserProfile).where(
        UserProfile.id == row.id, UserProfile.version == row.version,
    ).values(profile_json=profile, sources_json=sources, version=row.version + 1))
    if result.rowcount != 1:
        raise RuntimeError("用户画像版本已变化，回滚本批更新")


async def merge_profile(
    s: AsyncSession, user_id: int, project_id: int, conversation_id: str,
    updates: list[ProfileUpdate], turn_ids: dict[int, int],
) -> bool:
    if not updates or not settings.memory_enabled:
        return False
    row = (await s.execute(select(UserProfile).where(
        UserProfile.user_id == user_id
    ).with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
    values = dict(row.profile_json) if row else {}
    sources = dict(row.sources_json) if row else {}
    for item in sorted(updates, key=lambda item: item.source_turn_no):
        key, no = item.field, item.source_turn_no
        tid = turn_ids[no]
        previous = sources.get(key, {})
        # 同一会话按锁内发号顺序，跨会话按流水主键，不能按蒸馏时间。
        if previous.get("conversationId") == conversation_id:
            if previous["turnNo"] >= no:
                continue
        elif previous.get("sequence", -1) >= tid:
            continue
        values[key] = item.value
        sources[key] = dict(projectId=project_id, conversationId=conversation_id,
                            turnNo=no, sequence=tid)
    if row is None:
        s.add(UserProfile(user_id=user_id, profile_json=values, sources_json=sources))
        await s.flush()
        return True
    changed = values != row.profile_json
    if sources != row.sources_json:
        await _replace(s, row, values, sources)
    return changed


async def save_explicit_profile(
    s: AsyncSession, user_id: int, project_id: int, conversation_id: str,
    turn_no: int, message: str,
) -> bool | None:
    if not settings.memory_enabled:
        return None
    updates = explicit_updates(detect_explicit(message) or "", turn_no)
    if not updates:
        return None
    tid = (await s.execute(select(Turn.id).where(
        Turn.user_id == user_id, Turn.project_id == project_id,
        Turn.conversation_id == conversation_id, Turn.turn_no == turn_no,
    ))).scalar_one()
    return await merge_profile(s, user_id, project_id, conversation_id, updates, {turn_no: tid})


async def load_profile(s: AsyncSession, user_id: int, project_id: int) -> str:
    if not settings.memory_enabled:
        return ""
    data = (await s.execute(select(UserProfile.profile_json).where(
        UserProfile.user_id == user_id
    ))).scalar_one_or_none() or {}
    profile = {k: data[k][:MAX_TEXT_CHARS] for k in PROFILE_FIELDS if isinstance(data.get(k), str)}
    preferences = (await s.execute(select(Memory.text).where(
        Memory.user_id == user_id, Memory.project_id == project_id,
        Memory.type == MemoryType.PREFERENCE, Memory.scope == MemoryScope.PROJECT,
        Memory.status == MemoryStatus.ACTIVE,
        or_(Memory.expires_at.is_(None), Memory.expires_at > func.now()),
    ).order_by(Memory.updated_at.desc(), Memory.id.desc()).limit(5))).scalars()
    local = [text[:MAX_TEXT_CHARS] for text in preferences]
    if not profile and not local:
        return ""
    return json.dumps({"profile": profile, "projectPreferences": local}, ensure_ascii=False)


async def clear_project_sources(s: AsyncSession, project_id: int) -> None:
    # 仅清除来源链接，保留顺序水位，避免其他项目迟到的旧批次覆盖全局值。
    query = select(UserProfile).where(or_(*(
        UserProfile.sources_json[key]["projectId"].as_integer() == project_id
        for key in PROFILE_FIELDS
    ))).with_for_update().execution_options(populate_existing=True)
    for row in (await s.execute(query)).scalars():
        sources = {k: ({"sequence": v["sequence"]} if v.get("projectId") == project_id else v)
                   for k, v in row.sources_json.items()}
        if sources != row.sources_json:
            await _replace(s, row, row.profile_json, sources)
