package com.focusrecovery.domain.analysis.service;

import java.time.Duration;
import org.springframework.boot.context.properties.ConfigurationProperties;
import org.springframework.boot.context.properties.bind.DefaultValue;

// 합성 테스트용 한도다. AI의 queue wait + soft inference budget은 hard deadline이 아니다.
@ConfigurationProperties("focus-recovery.v2.dispatch")
public record V2DispatchProperties(
	@DefaultValue("false") boolean enabled,
	@DefaultValue("130s") Duration responseTimeout,
	@DefaultValue("180s") Duration lease,
	@DefaultValue("15s") Duration commitMargin,
	@DefaultValue("1s") Duration retryBackoff,
	@DefaultValue("2") int workers,
	// BE 인스턴스 하나에서 동시에 진행 중인 분석 HTTP 요청 수. workers 이하여야 composition 몫의 worker가 남는다.
	@DefaultValue("2") int analysisConcurrency,
	// AI가 아직 같은 analysisId를 처리 중일 수 있는 오류에서 같은 요청을 다시 보내는 총 시도 횟수와 간격.
	@DefaultValue("4") int analysisMaxAttempts,
	@DefaultValue("15s") Duration analysisRetryInterval
) {
	public V2DispatchProperties {
		if (responseTimeout.isNegative() || responseTimeout.isZero() || commitMargin.isNegative()
			|| lease.compareTo(responseTimeout.plus(commitMargin)) <= 0
			|| retryBackoff.isNegative() || workers < 1 || workers > 16
			|| analysisConcurrency < 1 || analysisConcurrency > workers
			|| analysisMaxAttempts < 1 || analysisMaxAttempts > 10 || analysisRetryInterval.isNegative() || analysisRetryInterval.isZero()
			// 재시도 대기 뒤 lease를 연장하므로, 한 번의 응답 대기와 재시도 간격이 lease 안에 들어가야 한다.
			|| lease.compareTo(responseTimeout.plus(commitMargin).plus(analysisRetryInterval)) <= 0)
			throw new IllegalArgumentException("v2 dispatch timeout/lease/resource limits are inconsistent");
	}
}
