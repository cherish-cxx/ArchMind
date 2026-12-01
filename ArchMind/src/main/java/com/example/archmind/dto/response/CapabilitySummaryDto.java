package com.example.archmind.dto.response;

/**
 * 能力摘要：capabilityUid 是能力 uid，不是类 uid；entryUid 为入口方法 uid，
 * entryClassUid 为其所属类（entryUid 第一个 {@code #} 左边），不能拿 capabilityUid 当类 uid 用。
 */
public record CapabilitySummaryDto(String capabilityUid, String name, String description,
                                   String areaUid, String areaName, String entryUid,
                                   String entryClassUid, String entryKind, int memberCount) {
}
