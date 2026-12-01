package com.example.archmind.dto.response;

import java.util.List;

/**
 * 领域详情：摘要 + 能力清单 + 跨领域调用。areaUid 是领域 uid，不是类 uid，不能用于类级查询。
 */
public record DomainDetailDto(DomainSummaryDto area, List<CapabilitySummaryDto> capabilities,
                              List<AreaCallDto> areaCalls) {
}
