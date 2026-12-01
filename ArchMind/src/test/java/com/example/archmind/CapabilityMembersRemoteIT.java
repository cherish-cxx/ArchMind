package com.example.archmind;

import com.example.archmind.dto.response.CapabilityMemberLinkDto;
import com.example.archmind.service.domain.DomainQueryService;
import org.junit.jupiter.api.Assumptions;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;

import java.util.List;

import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertTrue;

/**
 * 只读远端冒烟：确认「类 → 领域/能力」映射在真实图上确实有数据。
 *
 * <p>类名不以 Test 结尾，`mvn test` 不会执行；显式开启：
 * <pre>./mvnw -Dtest=CapabilityMembersRemoteIT -Dfusion.smoke=true test</pre>
 *
 * <p>默认项目是 hmall（{@code 2122566927033626625}），可用 {@code -Dfusion.projectId=...} 覆盖。
 * 不写任何数据。
 */
@SpringBootTest
class CapabilityMembersRemoteIT {

    @Autowired
    private DomainQueryService domainQueryService;

    @BeforeEach
    void requireExplicitOptIn() {
        Assumptions.assumeTrue(Boolean.getBoolean("fusion.smoke"),
                "需要 -Dfusion.smoke=true 才执行远端只读冒烟");
    }

    @Test
    void capabilityMembershipExistsOnRealGraph() {
        long projectId = Long.getLong("fusion.projectId", 2122566927033626625L);
        List<CapabilityMemberLinkDto> links = domainQueryService.listCapabilityMemberLinks(projectId);

        assertFalse(links.isEmpty(), "真实图上应至少有一条类-能力链接");
        assertTrue(links.stream().allMatch(link ->
                        link.classUid() != null && !link.classUid().isBlank()
                                && link.areaUid() != null && !link.areaUid().isBlank()
                                && link.capabilityUid() != null && !link.capabilityUid().isBlank()),
                "每条链接都必须有类 uid、领域 uid 与能力 uid");
        assertTrue(links.stream().anyMatch(link -> "pay".equals(link.areaUid())),
                "hmall 的支付领域应至少有一条成员链接");
    }
}
