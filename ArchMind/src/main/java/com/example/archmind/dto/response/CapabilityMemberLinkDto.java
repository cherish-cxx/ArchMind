package com.example.archmind.dto.response;

/**
 * 类 → 领域/能力的成员链接：前端据此按 classUid 建索引，
 * 在引用点击时判断一个类属于哪个领域与能力。
 */
public record CapabilityMemberLinkDto(String classUid, String areaUid, String areaName,
                                      String capabilityUid, String capabilityName, int depth) {
}
