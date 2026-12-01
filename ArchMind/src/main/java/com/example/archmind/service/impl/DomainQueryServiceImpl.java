package com.example.archmind.service.impl;

import com.example.archmind.common.exception.BusinessException;
import com.example.archmind.dto.response.AreaCallDto;
import com.example.archmind.dto.response.AreaDto;
import com.example.archmind.dto.response.CapabilityDetailDto;
import com.example.archmind.dto.response.CapabilityDetailResponse;
import com.example.archmind.dto.response.CapabilityDto;
import com.example.archmind.dto.response.CapabilityMemberLinkDto;
import com.example.archmind.dto.response.CapabilitySummaryDto;
import com.example.archmind.dto.response.DomainDetailDto;
import com.example.archmind.dto.response.DomainMapResponse;
import com.example.archmind.dto.response.DomainSummaryDto;
import com.example.archmind.dto.response.EdgeDto;
import com.example.archmind.dto.response.MemberDto;
import com.example.archmind.service.domain.DomainQueryService;
import org.neo4j.driver.Driver;
import org.neo4j.driver.Record;
import org.neo4j.driver.Session;
import org.neo4j.driver.Values;
import org.springframework.stereotype.Component;

import java.util.ArrayList;
import java.util.Comparator;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;

/**
 * 读 DOMAIN 阶段落图的领域与能力。查询只负责跑 Cypher 并取 {@code record.asMap()}；
 * 行到 DTO 的映射全部收在包级私有纯函数里，可脱库测试。
 */
@Component
public class DomainQueryServiceImpl implements DomainQueryService {

    /**
     * 一条查询摊平「领域 → 能力 → 成员计数」。用 OPTIONAL MATCH 保证没有能力的领域
     * （基础设施、或能力生成失败的领域）也会返回一行，此时 capUid 为 null。
     * classCount 走 BELONGS_TO 单独计数：一个类可属于多个能力，能力成员数相加会重复。
     */
    private static final String DOMAIN_MAP = """
            MATCH (a:BusinessArea {projectId:$pid})
            CALL {
              WITH a
              MATCH (ac:Class {projectId:$pid})-[:BELONGS_TO]->(a)
              RETURN count(ac) AS classCount
            }
            OPTIONAL MATCH (cap:Capability {projectId:$pid})-[:IN_AREA]->(a)
            OPTIONAL MATCH (c:Class {projectId:$pid})-[:PART_OF_CAPABILITY]->(cap)
            RETURN a.uid AS areaUid, a.name AS areaName, a.kind AS kind, a.description AS description,
                   classCount,
                   cap.uid AS capUid, cap.name AS capName, cap.description AS capDescription,
                   cap.entryUid AS entryUid,
                   count(c) AS memberCount
            ORDER BY a.uid, cap.uid
            """;

    private static final String CAPABILITY = """
            MATCH (cap:Capability {projectId:$pid, uid:$uid})
            RETURN cap.uid AS uid, cap.name AS name, cap.description AS description, cap.entryUid AS entryUid
            """;

    private static final String CAPABILITY_MEMBERS = """
            MATCH (c:Class {projectId:$pid})-[r:PART_OF_CAPABILITY]->(cap:Capability {projectId:$pid, uid:$uid})
            RETURN c.uid AS uid, c.name AS name, r.depth AS depth, c.role AS role
            """;

    /**
     * 成员类之间的调用边：先取能力成员，再把方法级 CALLS 收窄到两端都在成员内的边，
     * 按 owner 类去重。链路的诚实来源只有这里，不能让前端按 depth 猜。
     */
    private static final String CAPABILITY_EDGES = """
            MATCH (cap:Capability {projectId:$pid, uid:$uid})<-[:PART_OF_CAPABILITY]-(c:Class {projectId:$pid})
            WITH cap, collect(DISTINCT c.uid) AS memberUids
            MATCH (m1:Method {projectId:$pid})-[:CALLS]->(m2:Method {projectId:$pid})
            WHERE m1.owner IN memberUids AND m2.owner IN memberUids AND m1.owner <> m2.owner
            RETURN DISTINCT m1.owner AS fromUid, m2.owner AS toUid
            """;

    /** 本区域出去的全部跨领域调用。能力经 IN_AREA 找到所属领域，再取该领域的 AREA_CALLS。 */
    private static final String AREA_CALLS = """
            MATCH (cap:Capability {projectId:$pid, uid:$uid})-[:IN_AREA]->(a:BusinessArea {projectId:$pid})
            MATCH (a)-[e:AREA_CALLS]->(to:BusinessArea {projectId:$pid})
            RETURN to.uid AS toAreaUid, to.name AS toAreaName, e.count AS count,
                   coalesce(e.fromClassUids, []) AS fromClassUids
            """;

    /** 全部领域摘要；OPTIONAL MATCH 保证没有能力的领域也返回一行（capabilityCount 为 0）。 */
    private static final String DOMAIN_SUMMARY = """
            MATCH (a:BusinessArea {projectId:$pid})
            OPTIONAL MATCH (ac:Class {projectId:$pid})-[:BELONGS_TO]->(a)
            WITH a, count(DISTINCT ac) AS classCount
            OPTIONAL MATCH (cap:Capability {projectId:$pid})-[:IN_AREA]->(a)
            RETURN a.uid AS areaUid, a.name AS areaName, a.kind AS kind, a.description AS description,
                   classCount, count(DISTINCT cap) AS capabilityCount
            ORDER BY areaUid
            """;

    /**
     * 单领域详情：能力行为可空行，没有能力的领域仍返回一行（capUid 为 null）。
     * count(DISTINCT c) 防止 e 的笛卡尔放大把成员数算多。
     */
    private static final String DOMAIN_DETAIL = """
            MATCH (a:BusinessArea {projectId:$pid, uid:$areaUid})
            OPTIONAL MATCH (ac:Class {projectId:$pid})-[:BELONGS_TO]->(a)
            WITH a, count(DISTINCT ac) AS classCount
            OPTIONAL MATCH (cap:Capability {projectId:$pid})-[:IN_AREA]->(a)
            OPTIONAL MATCH (c:Class {projectId:$pid})-[:PART_OF_CAPABILITY]->(cap)
            OPTIONAL MATCH (e:Endpoint {projectId:$pid}) WHERE e.uid = cap.uid
            RETURN a.uid AS areaUid, a.name AS areaName, a.kind AS kind, a.description AS description,
                   classCount, cap.uid AS capUid, cap.name AS capName, cap.description AS capDescription,
                   cap.entryUid AS entryUid, head(collect(DISTINCT e.kind)) AS entryKind,
                   count(DISTINCT c) AS memberCount
            ORDER BY capUid
            """;

    /** 领域出去的全部跨领域调用：不经过能力，直接取领域的 AREA_CALLS。 */
    private static final String DOMAIN_AREA_CALLS = """
            MATCH (a:BusinessArea {projectId:$pid, uid:$areaUid})-[e:AREA_CALLS]->(to:BusinessArea {projectId:$pid})
            RETURN to.uid AS toAreaUid, to.name AS toAreaName, e.count AS count,
                   coalesce(e.fromClassUids, []) AS fromClassUids
            """;

    /** 能力平铺清单。areaUid 为 null 表示全项目；LIMIT 由调用方多取一条判断截断。 */
    private static final String CAPABILITY_LIST = """
            MATCH (cap:Capability {projectId:$pid})-[:IN_AREA]->(a:BusinessArea {projectId:$pid})
            WHERE $areaUid IS NULL OR a.uid = $areaUid
            OPTIONAL MATCH (c:Class {projectId:$pid})-[:PART_OF_CAPABILITY]->(cap)
            OPTIONAL MATCH (e:Endpoint {projectId:$pid}) WHERE e.uid = cap.uid
            RETURN cap.uid AS capUid, cap.name AS capName, cap.description AS capDescription,
                   a.uid AS areaUid, a.name AS areaName, cap.entryUid AS entryUid,
                   head(collect(DISTINCT e.kind)) AS entryKind, count(DISTINCT c) AS memberCount
            ORDER BY areaUid, capUid
            LIMIT $limit
            """;

    /**
     * 领域存在性校验：能力清单必须能区分「该领域没有能力」与「根本没有这个领域」，
     * 未知 areaUid 要显式报错，不能拿空列表冒充。
     */
    private static final String AREA_EXISTS = """
            MATCH (a:BusinessArea {projectId:$pid, uid:$areaUid})
            RETURN count(a) AS cnt
            """;

    /** 能力详情摘要；成员/边/跨领域调用复用 CAPABILITY_MEMBERS / CAPABILITY_EDGES / AREA_CALLS。 */
    private static final String CAPABILITY_DETAIL = """
            MATCH (cap:Capability {projectId:$pid, uid:$capUid})-[:IN_AREA]->(a:BusinessArea {projectId:$pid})
            OPTIONAL MATCH (e:Endpoint {projectId:$pid}) WHERE e.uid = cap.uid
            RETURN cap.uid AS capUid, cap.name AS capName, cap.description AS capDescription,
                   a.uid AS areaUid, a.name AS areaName, cap.entryUid AS entryUid,
                   head(collect(DISTINCT e.kind)) AS entryKind
            """;

    /** 全部「类 → 领域/能力」成员链接，供前端按 classUid 建反查索引。 */
    private static final String CAPABILITY_MEMBER_LINKS = """
            MATCH (c:Class {projectId:$pid})-[p:PART_OF_CAPABILITY]->(cap:Capability {projectId:$pid})-[:IN_AREA]->(a:BusinessArea {projectId:$pid})
            RETURN c.uid AS classUid, a.uid AS areaUid, a.name AS areaName,
                   cap.uid AS capabilityUid, cap.name AS capabilityName, p.depth AS depth
            ORDER BY classUid, depth, capabilityUid
            """;

    private final Driver driver;

    public DomainQueryServiceImpl(Driver driver) {
        this.driver = driver;
    }

    @Override
    public DomainMapResponse domainMap(Long projectId) {
        try (Session session = driver.session()) {
            List<Map<String, Object>> rows = new ArrayList<>();
            for (Record record : session.run(DOMAIN_MAP, Values.parameters("pid", projectId)).list()) {
                rows.add(record.asMap());
            }
            return assembleMap(rows);
        }
    }

    @Override
    public CapabilityDetailResponse capability(Long projectId, String uid) {
        try (Session session = driver.session()) {
            List<Map<String, Object>> capRows =
                    session.run(CAPABILITY, Values.parameters("pid", projectId, "uid", uid))
                            .list(Record::asMap);
            if (capRows.isEmpty()) {
                throw new BusinessException("能力不存在: " + uid);
            }
            List<Map<String, Object>> memberRows =
                    session.run(CAPABILITY_MEMBERS, Values.parameters("pid", projectId, "uid", uid))
                            .list(Record::asMap);
            List<Map<String, Object>> edgeRows =
                    session.run(CAPABILITY_EDGES, Values.parameters("pid", projectId, "uid", uid))
                            .list(Record::asMap);
            List<Map<String, Object>> areaCallRows =
                    session.run(AREA_CALLS, Values.parameters("pid", projectId, "uid", uid))
                            .list(Record::asMap);
            return assembleDetail(capRows.get(0), memberRows, edgeRows, areaCallRows);
        }
    }

    @Override
    public List<DomainSummaryDto> listDomains(Long projectId) {
        try (Session session = driver.session()) {
            List<Map<String, Object>> rows = session.run(DOMAIN_SUMMARY, Values.parameters("pid", projectId))
                    .list(Record::asMap);
            return assembleDomainSummaries(rows);
        }
    }

    @Override
    public DomainDetailDto domainDetail(Long projectId, String areaUid) {
        try (Session session = driver.session()) {
            List<Map<String, Object>> rows = session.run(DOMAIN_DETAIL,
                            Values.parameters("pid", projectId, "areaUid", areaUid))
                    .list(Record::asMap);
            if (rows.isEmpty()) {
                throw new BusinessException("领域不存在: " + areaUid);
            }
            List<Map<String, Object>> areaCallRows = session.run(DOMAIN_AREA_CALLS,
                            Values.parameters("pid", projectId, "areaUid", areaUid))
                    .list(Record::asMap);
            return assembleDomainDetail(rows, areaCallRows);
        }
    }

    @Override
    public List<CapabilitySummaryDto> listCapabilities(Long projectId, String areaUid, int limit) {
        int size = Math.max(1, Math.min(limit, 201));
        try (Session session = driver.session()) {
            ensureAreaExists(session, projectId, areaUid);
            List<Map<String, Object>> rows = session.run(CAPABILITY_LIST,
                            Values.parameters("pid", projectId, "areaUid", areaUid, "limit", size))
                    .list(Record::asMap);
            return assembleCapabilitySummaries(rows);
        }
    }

    /** 只在按领域过滤时校验；areaUid 为空表示全项目，无需校验。 */
    private void ensureAreaExists(Session session, Long projectId, String areaUid) {
        if (areaUid == null || areaUid.isBlank()) {
            return;
        }
        List<Record> rows = session.run(AREA_EXISTS,
                Values.parameters("pid", projectId, "areaUid", areaUid)).list();
        long count = 0L;
        if (!rows.isEmpty()) {
            Object raw = rows.get(0).asMap().get("cnt");
            count = raw instanceof Number number ? number.longValue() : 0L;
        }
        if (count == 0L) {
            throw new BusinessException("领域不存在: " + areaUid);
        }
    }

    @Override
    public CapabilityDetailDto capabilityDetail(Long projectId, String capabilityUid) {
        try (Session session = driver.session()) {
            List<Map<String, Object>> capRows = session.run(CAPABILITY_DETAIL,
                            Values.parameters("pid", projectId, "capUid", capabilityUid))
                    .list(Record::asMap);
            if (capRows.isEmpty()) {
                throw new BusinessException("能力不存在: " + capabilityUid);
            }
            List<Map<String, Object>> memberRows = session.run(CAPABILITY_MEMBERS,
                            Values.parameters("pid", projectId, "uid", capabilityUid))
                    .list(Record::asMap);
            List<Map<String, Object>> edgeRows = session.run(CAPABILITY_EDGES,
                            Values.parameters("pid", projectId, "uid", capabilityUid))
                    .list(Record::asMap);
            List<Map<String, Object>> areaCallRows = session.run(AREA_CALLS,
                            Values.parameters("pid", projectId, "uid", capabilityUid))
                    .list(Record::asMap);
            return assembleCapabilityDetail(capRows.get(0), memberRows, edgeRows, areaCallRows);
        }
    }

    @Override
    public List<CapabilityMemberLinkDto> listCapabilityMemberLinks(Long projectId) {
        try (Session session = driver.session()) {
            List<Map<String, Object>> rows = session.run(CAPABILITY_MEMBER_LINKS,
                            Values.parameters("pid", projectId))
                    .list(Record::asMap);
            return assembleCapabilityMemberLinks(rows);
        }
    }

    /** 行 → 成员链接，按 classUid、depth、capabilityUid 升序（Cypher 已排，这里防驱动顺序变化）。 */
    static List<CapabilityMemberLinkDto> assembleCapabilityMemberLinks(List<Map<String, Object>> rows) {
        List<CapabilityMemberLinkDto> links = new ArrayList<>();
        for (Map<String, Object> row : rows) {
            links.add(new CapabilityMemberLinkDto(asString(row.get("classUid")),
                    asString(row.get("areaUid")), asString(row.get("areaName")),
                    asString(row.get("capabilityUid")), asString(row.get("capabilityName")),
                    asInt(row.get("depth"))));
        }
        links.sort(Comparator.comparing(CapabilityMemberLinkDto::classUid,
                        Comparator.nullsFirst(Comparator.naturalOrder()))
                .thenComparingInt(CapabilityMemberLinkDto::depth)
                .thenComparing(CapabilityMemberLinkDto::capabilityUid,
                        Comparator.nullsFirst(Comparator.naturalOrder())));
        return List.copyOf(links);
    }

    /** 领域摘要按 areaUid 升序；没有能力的领域也保留（capabilityCount 为 0）。 */
    static List<DomainSummaryDto> assembleDomainSummaries(List<Map<String, Object>> rows) {
        List<DomainSummaryDto> summaries = new ArrayList<>();
        for (Map<String, Object> row : rows) {
            summaries.add(new DomainSummaryDto(asString(row.get("areaUid")), asString(row.get("areaName")),
                    asString(row.get("kind")), asString(row.get("description")),
                    asInt(row.get("classCount")), asInt(row.get("capabilityCount"))));
        }
        summaries.sort(Comparator.comparing(DomainSummaryDto::areaUid));
        return List.copyOf(summaries);
    }

    /** 领域详情：保留没有能力的领域一行；能力行去重后按 areaUid、capabilityUid 排序。 */
    static DomainDetailDto assembleDomainDetail(List<Map<String, Object>> rows,
                                                List<Map<String, Object>> areaCallRows) {
        Map<String, Object> first = rows.get(0);
        List<Map<String, Object>> capRows = new ArrayList<>();
        Set<String> capUids = new LinkedHashSet<>();
        for (Map<String, Object> row : rows) {
            String capUid = asString(row.get("capUid"));
            if (capUid != null && capUids.add(capUid)) {
                capRows.add(row);
            }
        }
        DomainSummaryDto area = new DomainSummaryDto(asString(first.get("areaUid")),
                asString(first.get("areaName")), asString(first.get("kind")),
                asString(first.get("description")), asInt(first.get("classCount")), capUids.size());
        return new DomainDetailDto(area, assembleCapabilitySummaries(capRows),
                assembleAreaCalls(areaCallRows));
    }

    /** 能力摘要按 areaUid、再按 capabilityUid 升序。 */
    static List<CapabilitySummaryDto> assembleCapabilitySummaries(List<Map<String, Object>> rows) {
        List<CapabilitySummaryDto> capabilities = new ArrayList<>();
        for (Map<String, Object> row : rows) {
            capabilities.add(capabilitySummary(row));
        }
        capabilities.sort(Comparator.comparing(CapabilitySummaryDto::areaUid,
                        Comparator.nullsFirst(Comparator.naturalOrder()))
                .thenComparing(CapabilitySummaryDto::capabilityUid));
        return List.copyOf(capabilities);
    }

    /** 能力详情：成员按 depth、再按 uid 排序；边按两端 uid 排序；跨领域调用按目标领域 uid 排序。 */
    static CapabilityDetailDto assembleCapabilityDetail(Map<String, Object> capRow,
                                                        List<Map<String, Object>> memberRows,
                                                        List<Map<String, Object>> edgeRows,
                                                        List<Map<String, Object>> areaCallRows) {
        List<MemberDto> members = new ArrayList<>();
        for (Map<String, Object> row : memberRows) {
            members.add(new MemberDto(asString(row.get("uid")), asString(row.get("name")),
                    asInt(row.get("depth")), asString(row.get("role"))));
        }
        members.sort(Comparator.comparingInt(MemberDto::depth).thenComparing(MemberDto::uid));

        List<EdgeDto> edges = new ArrayList<>();
        for (Map<String, Object> row : edgeRows) {
            String from = asString(row.get("fromUid"));
            String to = asString(row.get("toUid"));
            if (from != null && to != null) {
                edges.add(new EdgeDto(from, to));
            }
        }
        edges.sort(Comparator.comparing(EdgeDto::fromUid).thenComparing(EdgeDto::toUid));

        String entryUid = asString(capRow.get("entryUid"));
        CapabilitySummaryDto capability = new CapabilitySummaryDto(asString(capRow.get("capUid")),
                orDefault(capRow.get("capName"), asString(capRow.get("capUid"))),
                asString(capRow.get("capDescription")), asString(capRow.get("areaUid")),
                asString(capRow.get("areaName")), entryUid, entryClassUid(entryUid),
                asString(capRow.get("entryKind")), members.size());
        return new CapabilityDetailDto(capability, List.copyOf(members), List.copyOf(edges),
                assembleAreaCalls(areaCallRows));
    }

    /** 从一行能力查询产出一条摘要；memberCount 直接读行内计数。 */
    private static CapabilitySummaryDto capabilitySummary(Map<String, Object> row) {
        String entryUid = asString(row.get("entryUid"));
        return new CapabilitySummaryDto(asString(row.get("capUid")),
                orDefault(row.get("capName"), asString(row.get("capUid"))),
                asString(row.get("capDescription")), asString(row.get("areaUid")),
                asString(row.get("areaName")), entryUid, entryClassUid(entryUid),
                asString(row.get("entryKind")), asInt(row.get("memberCount")));
    }

    /** 跨领域调用行 → DTO，按目标领域 uid 排序。 */
    private static List<AreaCallDto> assembleAreaCalls(List<Map<String, Object>> rows) {
        List<AreaCallDto> areaCalls = new ArrayList<>();
        for (Map<String, Object> row : rows) {
            areaCalls.add(new AreaCallDto(asString(row.get("toAreaUid")), asString(row.get("toAreaName")),
                    asInt(row.get("count")), asStringList(row.get("fromClassUids"))));
        }
        areaCalls.sort(Comparator.comparing(AreaCallDto::toAreaUid));
        return List.copyOf(areaCalls);
    }

    /** entryUid 为空时返回 null，否则取第一个 '#' 左边；没有 '#' 时原样返回。 */
    private static String entryClassUid(String entryUid) {
        if (entryUid == null || entryUid.isEmpty()) {
            return null;
        }
        int index = entryUid.indexOf('#');
        return index < 0 ? entryUid : entryUid.substring(0, index);
    }

    /** 按 areaUid 分组；capUid 为空的行只产出区域，不产出能力。 */
    static DomainMapResponse assembleMap(List<Map<String, Object>> rows) {
        Map<String, AreaAccumulator> areas = new LinkedHashMap<>();
        for (Map<String, Object> row : rows) {
            String areaUid = asString(row.get("areaUid"));
            AreaAccumulator area = areas.computeIfAbsent(areaUid, key -> new AreaAccumulator(
                    asString(row.get("areaName")), asString(row.get("kind")), asString(row.get("description")),
                    asInt(row.get("classCount"))));
            String capUid = asString(row.get("capUid"));
            if (capUid != null) {
                area.capabilities.add(new CapabilityDto(capUid,
                        orDefault(row.get("capName"), capUid),
                        asString(row.get("capDescription")),
                        asString(row.get("entryUid")),
                        asInt(row.get("memberCount"))));
            }
        }

        List<AreaDto> result = new ArrayList<>();
        areas.entrySet().stream()
                .sorted(Map.Entry.comparingByKey())
                .forEach(entry -> {
                    List<CapabilityDto> capabilities = new ArrayList<>(entry.getValue().capabilities);
                    capabilities.sort(Comparator.comparing(CapabilityDto::uid));
                    result.add(new AreaDto(entry.getKey(), entry.getValue().name, entry.getValue().kind,
                            entry.getValue().description, entry.getValue().classCount, List.copyOf(capabilities)));
                });
        return new DomainMapResponse(List.copyOf(result));
    }

    /** 成员按 depth、再按 uid 排序；边按两端 uid 排序；跨领域调用按目标领域 uid 排序。 */
    static CapabilityDetailResponse assembleDetail(Map<String, Object> capRow,
                                                   List<Map<String, Object>> memberRows,
                                                   List<Map<String, Object>> edgeRows,
                                                   List<Map<String, Object>> areaCallRows) {
        List<MemberDto> members = new ArrayList<>();
        for (Map<String, Object> row : memberRows) {
            members.add(new MemberDto(asString(row.get("uid")), asString(row.get("name")),
                    asInt(row.get("depth")), asString(row.get("role"))));
        }
        members.sort(Comparator.comparingInt(MemberDto::depth).thenComparing(MemberDto::uid));

        List<EdgeDto> edges = new ArrayList<>();
        for (Map<String, Object> row : edgeRows) {
            String from = asString(row.get("fromUid"));
            String to = asString(row.get("toUid"));
            if (from != null && to != null) {
                edges.add(new EdgeDto(from, to));
            }
        }
        edges.sort(Comparator.comparing(EdgeDto::fromUid).thenComparing(EdgeDto::toUid));

        List<AreaCallDto> areaCalls = new ArrayList<>();
        for (Map<String, Object> row : areaCallRows) {
            areaCalls.add(new AreaCallDto(asString(row.get("toAreaUid")), asString(row.get("toAreaName")),
                    asInt(row.get("count")), asStringList(row.get("fromClassUids"))));
        }
        areaCalls.sort(Comparator.comparing(AreaCallDto::toAreaUid));

        CapabilityDto capability = new CapabilityDto(asString(capRow.get("uid")),
                asString(capRow.get("name")), asString(capRow.get("description")),
                asString(capRow.get("entryUid")), members.size());
        return new CapabilityDetailResponse(capability, List.copyOf(members), List.copyOf(edges),
                List.copyOf(areaCalls));
    }

    private static String asString(Object value) {
        return value == null ? null : value.toString();
    }

    private static String orDefault(Object value, String fallback) {
        String text = asString(value);
        return text == null ? fallback : text;
    }

    private static int asInt(Object value) {
        return value instanceof Number number ? number.intValue() : 0;
    }

    private static List<String> asStringList(Object value) {
        if (!(value instanceof Iterable<?> iterable)) {
            return List.of();
        }
        List<String> values = new ArrayList<>();
        for (Object item : iterable) {
            if (item != null) {
                values.add(item.toString());
            }
        }
        return List.copyOf(values);
    }

    /** 同一领域内累积能力；首行决定领域元信息。 */
    private static final class AreaAccumulator {
        private final String name;
        private final String kind;
        private final String description;
        private final int classCount;
        private final List<CapabilityDto> capabilities = new ArrayList<>();

        private AreaAccumulator(String name, String kind, String description, int classCount) {
            this.name = name;
            this.kind = kind;
            this.description = description;
            this.classCount = classCount;
        }
    }
}
