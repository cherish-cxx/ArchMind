package com.example.archmind.dto.response;

import java.util.List;

/**
 * 能力详情：摘要 + 成员类 + 成员边 + 跨领域调用。capabilityUid 是能力 uid，不是类 uid。
 */
public record CapabilityDetailDto(CapabilitySummaryDto capability, List<MemberDto> members,
                                  List<EdgeDto> edges, List<AreaCallDto> areaCalls) {
}
