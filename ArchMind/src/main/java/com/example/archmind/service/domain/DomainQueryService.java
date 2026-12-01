package com.example.archmind.service.domain;

import com.example.archmind.dto.response.CapabilityDetailResponse;
import com.example.archmind.dto.response.CapabilityDetailDto;
import com.example.archmind.dto.response.CapabilityMemberLinkDto;
import com.example.archmind.dto.response.CapabilitySummaryDto;
import com.example.archmind.dto.response.DomainDetailDto;
import com.example.archmind.dto.response.DomainMapResponse;
import com.example.archmind.dto.response.DomainSummaryDto;

import java.util.List;

/**
 * 领域与能力查询：读 DOMAIN 阶段落图的 BusinessArea / Capability。
 *
 * <p>面向 Agent 的四个只读查询以 {@code areaUid}/{@code capabilityUid} 命名，
 * 与类 uid 明确区分：它们只用于导航，不能进入类级查询或被引用。</p>
 */
public interface DomainQueryService {

    /** 项目领域地图：全部业务领域，能力按 uid 排序；无能力的领域保留为空列表。 */
    DomainMapResponse domainMap(Long projectId);

    /** 单个能力详情：能力摘要 + 成员 + 跨领域调用。 */
    CapabilityDetailResponse capability(Long projectId, String uid);

    /** 项目全部领域摘要，按 areaUid 升序；无能力的领域也保留。 */
    List<DomainSummaryDto> listDomains(Long projectId);

    /** 单个领域详情：领域摘要 + 能力清单 + 跨领域调用；领域不存在时抛 BusinessException。 */
    DomainDetailDto domainDetail(Long projectId, String areaUid);

    /** 能力摘要清单，按 areaUid、capabilityUid 升序；areaUid 为 null 表示全项目。 */
    List<CapabilitySummaryDto> listCapabilities(Long projectId, String areaUid, int limit);

    /** 单个能力详情：能力摘要 + 成员 + 成员边 + 跨领域调用；能力不存在时抛 BusinessException。 */
    CapabilityDetailDto capabilityDetail(Long projectId, String capabilityUid);

    /** 全部「类 → 领域/能力」成员链接，按 classUid、depth、capabilityUid 升序。 */
    List<CapabilityMemberLinkDto> listCapabilityMemberLinks(Long projectId);
}
