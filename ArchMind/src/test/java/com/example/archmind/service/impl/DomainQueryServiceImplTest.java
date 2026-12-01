package com.example.archmind.service.impl;

import com.example.archmind.common.exception.BusinessException;
import com.example.archmind.dto.response.CapabilityMemberLinkDto;
import com.example.archmind.dto.response.DomainSummaryDto;
import com.example.archmind.dto.response.MemberDto;
import org.junit.jupiter.api.Test;
import org.neo4j.driver.Driver;
import org.neo4j.driver.Record;
import org.neo4j.driver.Result;
import org.neo4j.driver.Session;
import org.neo4j.driver.Value;

import java.util.List;
import java.util.Map;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

/**
 * DomainQueryServiceImpl 纯函数单测：行 → DTO 的分组与排序，不连库。
 * Cypher 本身是否命中正确数据，需另靠真库冒烟。
 */
class DomainQueryServiceImplTest {

    @Test
    void assembleMapGroupsCapabilitiesUnderArea() {
        List<Map<String, Object>> rows = List.of(
                Map.of("areaUid", "item", "areaName", "item", "kind", "business", "description", "商品管理",
                        "classCount", 4L,
                        "capUid", "GET /items", "capName", "GET /items", "capDescription", "按分类查商品。",
                        "entryUid", "a.C#l()", "memberCount", 2L),
                Map.of("areaUid", "item", "areaName", "item", "kind", "business", "description", "商品管理",
                        "classCount", 4L,
                        "capUid", "POST /items", "capName", "POST /items", "capDescription", "上架新商品。",
                        "entryUid", "a.C#c()", "memberCount", 3L));
        var resp = DomainQueryServiceImpl.assembleMap(rows);
        assertEquals(1, resp.areas().size());
        assertEquals(4, resp.areas().get(0).classCount());
        assertEquals(2, resp.areas().get(0).capabilities().size());
        assertEquals("GET /items", resp.areas().get(0).capabilities().get(0).uid());
        assertEquals("按分类查商品。", resp.areas().get(0).capabilities().get(0).description());
    }

    @Test
    void assembleMapKeepsAreaWithoutCapability() {
        List<Map<String, Object>> rows = List.of(
                Map.of("areaUid", "infrastructure", "areaName", "infrastructure",
                        "kind", "infrastructure", "description", "", "classCount", 7L));
        var resp = DomainQueryServiceImpl.assembleMap(rows);
        assertEquals(1, resp.areas().size());
        assertEquals(7, resp.areas().get(0).classCount());
        assertTrue(resp.areas().get(0).capabilities().isEmpty());
    }

    @Test
    void assembleDetailSortsMembersByDepth() {
        Map<String, Object> cap = Map.of("uid", "POST /orders", "name", "POST /orders",
                "description", "创建订单。", "entryUid", "o.C#c()");
        List<Map<String, Object>> members = List.of(
                Map.of("uid", "o.S", "name", "S", "depth", 1L, "role", "business"),
                Map.of("uid", "o.C", "name", "C", "depth", 0L, "role", "entry"));
        List<Map<String, Object>> edges = List.of(
                Map.of("fromUid", "o.S", "toUid", "o.C"),
                Map.of("fromUid", "o.C", "toUid", "o.S"));
        List<Map<String, Object>> areaCalls = List.of(
                Map.of("toAreaUid", "item", "toAreaName", "商品", "count", 3L,
                        "fromClassUids", List.of("o.S")));
        var resp = DomainQueryServiceImpl.assembleDetail(cap, members, edges, areaCalls);
        assertEquals("创建订单。", resp.capability().description());
        assertEquals(List.of("o.C", "o.S"), resp.members().stream().map(MemberDto::uid).toList());
        assertEquals("o.C->o.S", resp.edges().get(0).fromUid() + "->" + resp.edges().get(0).toUid());
        assertEquals(List.of("o.S"), resp.areaCalls().get(0).fromClassUids());
    }

    @Test
    void assembleDomainSummariesCountsCapabilitiesAndClasses() {
        List<Map<String, Object>> rows = List.of(
                Map.of("areaUid", "order", "areaName", "订单", "kind", "business",
                       "description", "订单域", "classCount", 12L, "capabilityCount", 3L),
                Map.of("areaUid", "infrastructure", "areaName", "基础设施", "kind", "infrastructure",
                       "description", "基础设施", "classCount", 40L, "capabilityCount", 0L));
        var summaries = DomainQueryServiceImpl.assembleDomainSummaries(rows);
        assertEquals(List.of("infrastructure", "order"),
                     summaries.stream().map(DomainSummaryDto::areaUid).toList());
        assertEquals(3, summaries.get(1).capabilityCount());
    }

    @Test
    void assembleDomainDetailKeepsCapabilitylessArea() {
        List<Map<String, Object>> rows = List.of(Map.of(
                "areaUid", "infrastructure", "areaName", "基础设施", "kind", "infrastructure",
                "description", "公共设施", "classCount", 40L));
        var detail = DomainQueryServiceImpl.assembleDomainDetail(rows, List.of());
        assertEquals("infrastructure", detail.area().areaUid());
        assertTrue(detail.capabilities().isEmpty());
    }

    @Test
    void assembleCapabilityListSortsByAreaThenCapability() {
        List<Map<String, Object>> rows = List.of(
                Map.of("capUid", "POST /pay", "capName", "POST /pay", "areaUid", "pay",
                       "areaName", "支付", "entryUid", "p.PayController#pay()",
                       "entryKind", "HTTP", "memberCount", 2L),
                Map.of("capUid", "GET /items", "capName", "GET /items", "areaUid", "item",
                       "areaName", "商品", "entryUid", "i.ItemController#list()",
                       "entryKind", "HTTP", "memberCount", 1L));
        var caps = DomainQueryServiceImpl.assembleCapabilitySummaries(rows);
        assertEquals("i.ItemController", caps.get(0).entryClassUid());
        assertEquals("POST /pay", caps.get(1).capabilityUid());
    }

    @Test
    void assembleCapabilityDetailDerivesEntryClassUidAndSortsMembers() {
        Map<String, Object> cap = Map.of("capUid", "SCHEDULED a.Job#run()", "capName", "SCHEDULED a.Job#run()",
                         "areaUid", "order", "areaName", "订单", "entryUid", "a.Job#run()",
                         "entryKind", "SCHEDULED");
        List<Map<String, Object>> members = List.of(
                Map.of("uid", "a.Service", "name", "Service", "depth", 1L, "role", "business"),
                Map.of("uid", "a.Job", "name", "Job", "depth", 0L, "role", "entry"));
        List<Map<String, Object>> edges = List.of(Map.of("fromUid", "a.Job", "toUid", "a.Service"));
        List<Map<String, Object>> areaCalls = List.of(Map.of("toAreaUid", "pay", "toAreaName", "支付",
                                       "count", 2L, "fromClassUids", List.of("a.Service")));
        var detail = DomainQueryServiceImpl.assembleCapabilityDetail(cap, members, edges, areaCalls);
        assertEquals("a.Job", detail.capability().entryClassUid());
        assertEquals(List.of("a.Job", "a.Service"),
                     detail.members().stream().map(MemberDto::uid).toList());
        assertEquals("pay", detail.areaCalls().get(0).toAreaUid());
    }

    @Test
    void assembleCapabilityMemberLinksSortsByClassDepthAndCapability() {
        List<Map<String, Object>> rows = List.of(
            Map.of("classUid", "a.S", "areaUid", "order", "areaName", "订单",
                   "capabilityUid", "POST /orders", "capabilityName", "POST /orders", "depth", 2L),
            Map.of("classUid", "a.S", "areaUid", "pay", "areaName", "支付",
                   "capabilityUid", "POST /pay", "capabilityName", "POST /pay", "depth", 1L),
            Map.of("classUid", "a.C", "areaUid", "order", "areaName", "订单",
                   "capabilityUid", "POST /orders", "capabilityName", "POST /orders", "depth", 0L));
        var links = DomainQueryServiceImpl.assembleCapabilityMemberLinks(rows);
        assertEquals(List.of("a.C", "a.S", "a.S"),
                     links.stream().map(CapabilityMemberLinkDto::classUid).toList());
        assertEquals("POST /pay", links.get(1).capabilityUid());
        assertEquals(1, links.get(1).depth());
    }

    @Test
    void listCapabilitiesRejectsUnknownAreaBeforeListingCapabilities() {
        Driver driver = mock(Driver.class);
        Session session = mock(Session.class);
        Result areaResult = mock(Result.class);
        Record row = mock(Record.class);
        when(driver.session()).thenReturn(session);
        when(session.run(anyString(), any(Value.class))).thenReturn(areaResult);
        when(areaResult.list()).thenReturn(List.of(row));
        when(row.asMap()).thenReturn(Map.of("cnt", 0L));

        DomainQueryServiceImpl service = new DomainQueryServiceImpl(driver);

        BusinessException ex = assertThrows(BusinessException.class,
                () -> service.listCapabilities(1L, "ghost", 40));
        assertTrue(ex.getMessage().contains("领域不存在: ghost"));
        // 领域不存在时只跑了存在性校验，没有继续查能力清单
        verify(session).run(anyString(), any(Value.class));
        verify(session).close();
    }
}
