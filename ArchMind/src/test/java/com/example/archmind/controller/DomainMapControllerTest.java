package com.example.archmind.controller;

import com.example.archmind.common.exception.BusinessException;
import com.example.archmind.common.result.ResultCode;
import com.example.archmind.common.util.CheckProjectUtil;
import com.example.archmind.dto.response.CapabilityMemberLinkDto;
import com.example.archmind.service.domain.DomainQueryService;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.mockito.Mock;
import org.mockito.junit.jupiter.MockitoExtension;

import java.util.List;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.mockito.Mockito.doThrow;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.verifyNoInteractions;
import static org.mockito.Mockito.when;

@ExtendWith(MockitoExtension.class)
class DomainMapControllerTest {

    @Mock
    private DomainQueryService domainQueryService;
    @Mock
    private CheckProjectUtil checkProjectUtil;

    private DomainMapController controller;

    @BeforeEach
    void setUp() {
        controller = new DomainMapController(domainQueryService, checkProjectUtil);
    }

    @Test
    void capabilityMembersDelegatesAfterProjectCheck() {
        List<CapabilityMemberLinkDto> links = List.of(new CapabilityMemberLinkDto(
                "a.C", "order", "订单", "POST /orders", "POST /orders", 0));
        when(domainQueryService.listCapabilityMemberLinks(1L)).thenReturn(links);

        var result = controller.capabilityMembers(1L);

        assertEquals(ResultCode.SUCCESS.getCode(), result.getCode());
        assertEquals(links, result.getData());
        verify(checkProjectUtil).checkProject(1L);
        verify(domainQueryService).listCapabilityMemberLinks(1L);
    }

    @Test
    void capabilityMembersPropagatesProjectCheckFailureWithoutQuerying() {
        doThrow(new BusinessException("无权操作该项目")).when(checkProjectUtil).checkProject(99L);

        assertThrows(BusinessException.class, () -> controller.capabilityMembers(99L));

        verifyNoInteractions(domainQueryService);
    }
}
