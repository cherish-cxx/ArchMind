package com.example.archmind.service.domain;

import com.example.archmind.dto.response.CapabilityDetailDto;
import com.example.archmind.dto.response.CapabilitySummaryDto;
import com.example.archmind.dto.response.EdgeDto;
import com.example.archmind.dto.response.MemberDto;
import org.junit.jupiter.api.Test;

import java.util.ArrayList;
import java.util.List;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertTrue;

/**
 * DomainEvidenceBuilder 纯函数单测：领域/能力结果 → 可引用 evidence。
 * 规则：只发类级 CLASS 与成员边 EDGE，绝不把 areaUid / capabilityUid 当 uid 发出去。
 */
class DomainEvidenceBuilderTest {

    @Test
    void forCapabilitiesEmitsClassEvidenceForEntryClasses() {
        var caps = List.of(new CapabilitySummaryDto("POST /orders", "POST /orders", "d",
                "order", "订单", "o.OrderController#create()", "o.OrderController", "HTTP", 2));
        var evidence = DomainEvidenceBuilder.forCapabilities(caps);
        assertEquals(1, evidence.size());
        assertEquals("CLASS", evidence.get(0).getKind());
        assertEquals("o.OrderController", evidence.get(0).getFrom());
    }

    @Test
    void forCapabilityDetailEmitsMembersAndEdges() {
        var cap = new CapabilitySummaryDto("POST /orders", "POST /orders", "d",
                "order", "订单", "o.C#create()", "o.C", "HTTP", 2);
        var detail = new CapabilityDetailDto(cap,
                List.of(new MemberDto("o.C", "C", 0, "entry"),
                        new MemberDto("o.S", "S", 1, "business")),
                List.of(new EdgeDto("o.C", "o.S")), List.of());
        var evidence = DomainEvidenceBuilder.forCapabilityDetail(detail);
        assertEquals(3, evidence.size()); // 2 CLASS + 1 EDGE
        var edge = evidence.stream().filter(e -> "EDGE".equals(e.getKind())).findFirst().orElseThrow();
        assertEquals("CALLS", edge.getRel());
    }

    @Test
    void forCapabilitiesDeduplicatesEntryClasses() {
        var caps = List.of(
                new CapabilitySummaryDto("GET /orders", "GET /orders", "d",
                        "order", "订单", "o.OrderController#list()", "o.OrderController", "HTTP", 2),
                new CapabilitySummaryDto("POST /orders", "POST /orders", "d",
                        "order", "订单", "o.OrderController#create()", "o.OrderController", "HTTP", 3));
        var evidence = DomainEvidenceBuilder.forCapabilities(caps);
        assertEquals(1, evidence.size());
        assertEquals("o.OrderController", evidence.get(0).getFrom());
    }

    @Test
    void evidenceNeverContainsAreaOrCapabilityUids() {
        var cap = new CapabilitySummaryDto("POST /orders", "POST /orders", "d",
                "order", "订单", "o.C#create()", "o.C", "HTTP", 2);
        var detail = new CapabilityDetailDto(cap, List.of(), List.of(), List.of());
        var all = new ArrayList<>(DomainEvidenceBuilder.forCapabilities(List.of(cap)));
        all.addAll(DomainEvidenceBuilder.forCapabilityDetail(detail));
        assertTrue(all.stream().noneMatch(e ->
                "order".equals(e.getFrom()) || "POST /orders".equals(e.getFrom())));
    }
}
