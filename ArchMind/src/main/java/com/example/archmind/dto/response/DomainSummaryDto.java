package com.example.archmind.dto.response;

/**
 * 领域摘要：areaUid 是领域 uid，不是类 uid，不能用于类级查询或被引用。
 */
public record DomainSummaryDto(String areaUid, String name, String kind, String description,
                               int classCount, int capabilityCount) {
}
