package com.example.archmind.service.domain;

import com.example.archmind.dto.response.CapabilityDetailDto;
import com.example.archmind.dto.response.CapabilitySummaryDto;
import com.example.archmind.dto.response.EdgeDto;
import com.example.archmind.dto.response.Evidence;
import com.example.archmind.dto.response.MemberDto;

import java.util.ArrayList;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Set;

/**
 * 领域/能力查询结果 → 可引用 evidence 的纯函数集合。
 *
 * <p>{@code areaUid} 与 {@code capabilityUid} 只用于导航，**绝不能**作为 evidence 的
 * {@code from}/{@code to} 发出去：引用只能落在类/方法 uid 上。因此这里只发入口类
 * CLASS evidence 与能力成员边 EDGE evidence，按 uid/端点对去重。</p>
 */
public final class DomainEvidenceBuilder {

    private DomainEvidenceBuilder() {
    }

    /** 每个非空 entryClassUid 一条 CLASS evidence，按 uid 去重。 */
    public static List<Evidence> forCapabilities(List<CapabilitySummaryDto> capabilities) {
        List<Evidence> evidence = new ArrayList<>();
        if (capabilities == null) {
            return evidence;
        }
        Set<String> seen = new LinkedHashSet<>();
        for (CapabilitySummaryDto capability : capabilities) {
            String uid = capability == null ? null : capability.entryClassUid();
            if (uid != null && !uid.isBlank() && seen.add(uid)) {
                evidence.add(classEvidence(uid));
            }
        }
        return evidence;
    }

    /** 每个成员 uid 一条 CLASS；每条成员边一条 CALLS EDGE（count 留空），均去重。 */
    public static List<Evidence> forCapabilityDetail(CapabilityDetailDto detail) {
        List<Evidence> evidence = new ArrayList<>();
        if (detail == null) {
            return evidence;
        }
        Set<String> memberUids = new LinkedHashSet<>();
        for (MemberDto member : detail.members()) {
            if (member != null && member.uid() != null && !member.uid().isBlank()
                    && memberUids.add(member.uid())) {
                evidence.add(classEvidence(member.uid()));
            }
        }
        Set<String> edgeEndpoints = new LinkedHashSet<>();
        for (EdgeDto edge : detail.edges()) {
            if (edge == null || edge.fromUid() == null || edge.toUid() == null) {
                continue;
            }
            if (edgeEndpoints.add(edge.fromUid() + "\u0000" + edge.toUid())) {
                Evidence e = new Evidence();
                e.setKind("EDGE");
                e.setFrom(edge.fromUid());
                e.setTo(edge.toUid());
                e.setRel("CALLS");
                evidence.add(e);
            }
        }
        return evidence;
    }

    private static Evidence classEvidence(String uid) {
        Evidence e = new Evidence();
        e.setKind("CLASS");
        e.setFrom(uid);
        return e;
    }
}
