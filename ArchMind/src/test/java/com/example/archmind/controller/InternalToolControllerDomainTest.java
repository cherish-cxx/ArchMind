package com.example.archmind.controller;

import com.example.archmind.common.exception.BusinessException;
import com.example.archmind.common.util.CheckProjectUtil;
import com.example.archmind.dto.response.CapabilitySummaryDto;
import com.example.archmind.dto.response.DomainSummaryDto;
import com.example.archmind.dto.response.ToolEnvelope;
import com.example.archmind.service.ProjectOverviewService;
import com.example.archmind.service.ast.CallChainService;
import com.example.archmind.service.ast.CodeGraphQueryService;
import com.example.archmind.service.ast.GraphRevService;
import com.example.archmind.service.ast.MethodBodyService;
import com.example.archmind.service.domain.CapabilityCardQueryService;
import com.example.archmind.service.domain.DomainQueryService;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.mockito.Mock;
import org.mockito.junit.jupiter.MockitoExtension;

import java.util.List;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertTrue;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyLong;
import static org.mockito.Mockito.doThrow;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

/**
 * 领域/能力四个内部 GET 端点的控制器单测：参数校验、截断、graphRev 与业务失败信封。
 */
@ExtendWith(MockitoExtension.class)
class InternalToolControllerDomainTest {

    @Mock
    private ProjectOverviewService projectOverviewService;
    @Mock
    private CodeGraphQueryService codeGraphQueryService;
    @Mock
    private CallChainService callChainService;
    @Mock
    private MethodBodyService methodBodyService;
    @Mock
    private GraphRevService graphRevService;
    @Mock
    private CheckProjectUtil checkProjectUtil;
    @Mock
    private CapabilityCardQueryService capabilityCardQueryService;
    @Mock
    private DomainQueryService domainQueryService;

    private InternalToolController controller;

    @BeforeEach
    void setUp() {
        controller = new InternalToolController(projectOverviewService, codeGraphQueryService,
                callChainService, methodBodyService, graphRevService, checkProjectUtil,
                capabilityCardQueryService, domainQueryService);
        when(graphRevService.currentRev(anyLong())).thenReturn(7L);
    }

    @Test
    void domainsReturnsOkAndGraphRev() {
        when(domainQueryService.listDomains(1L)).thenReturn(List.of(
                new DomainSummaryDto("order", "订单", "business", "订单域", 12, 3)));

        ToolEnvelope<List<DomainSummaryDto>> env = controller.domains(1L);

        assertTrue(env.isOk());
        assertEquals(1, env.getData().size());
        assertEquals(7L, env.getGraphRev());
        assertTrue(env.getEvidence().isEmpty());
    }

    @Test
    void domainRejectsBlankAreaUidWithoutCallingService() {
        ToolEnvelope<?> env = controller.domain(1L, "   ");

        assertFalse(env.isOk());
        assertTrue(env.getNote().contains("缺少参数 areaUid"));
        verify(domainQueryService, never()).domainDetail(any(), any());
    }

    @Test
    void capabilityRejectsBlankCapabilityUidWithoutCallingService() {
        ToolEnvelope<?> env = controller.capability(1L, " ");

        assertFalse(env.isOk());
        assertTrue(env.getNote().contains("缺少参数 capabilityUid"));
        assertEquals(7L, env.getGraphRev());
        verify(domainQueryService, never()).capabilityDetail(any(), any());
    }

    @Test
    void capabilitiesCapsLimitAndMarksTruncated() {
        when(domainQueryService.listCapabilities(1L, null, 3)).thenReturn(List.of(
                cap("a"), cap("b"), cap("c")));

        ToolEnvelope<List<CapabilitySummaryDto>> env = controller.capabilities(1L, null, 2);

        assertTrue(env.isTruncated());
        assertEquals(2, env.getData().size());
        verify(domainQueryService).listCapabilities(1L, null, 3);
    }

    @Test
    void checkProjectExistsFailureReturnsEnvelopeFailure() {
        doThrow(new BusinessException("项目不存在: 99"))
                .when(checkProjectUtil).checkProjectExists(99L);

        ToolEnvelope<?> env = controller.domains(99L);

        assertFalse(env.isOk());
        assertEquals("项目不存在: 99", env.getNote());
        verify(domainQueryService, never()).listDomains(any());
    }

    @Test
    void unknownAreaUidReturnsFailure() {
        when(domainQueryService.listCapabilities(1L, "ghost", 41))
                .thenThrow(new BusinessException("领域不存在: ghost"));

        ToolEnvelope<?> env = controller.capabilities(1L, "ghost", 40);

        assertFalse(env.isOk());
        assertEquals("领域不存在: ghost", env.getNote());
    }

    @Test
    void serviceBusinessExceptionReturnsFailureWithoutThrowing() {
        when(domainQueryService.listDomains(1L)).thenThrow(new BusinessException("图未就绪"));

        ToolEnvelope<?> env = controller.domains(1L);

        assertFalse(env.isOk());
        assertEquals("图未就绪", env.getNote());
        assertEquals(7L, env.getGraphRev());
    }

    private CapabilitySummaryDto cap(String uid) {
        return new CapabilitySummaryDto(uid, uid, null, "order", "订单",
                "o.C#m()", "o.C", "HTTP", 1);
    }
}
