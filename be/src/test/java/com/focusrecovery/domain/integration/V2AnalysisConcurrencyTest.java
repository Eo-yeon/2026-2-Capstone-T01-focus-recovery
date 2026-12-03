package com.focusrecovery.domain.integration;

import static org.assertj.core.api.Assertions.*;
import java.nio.file.Path;
import java.time.Instant;
import java.util.*;
import java.util.concurrent.*;
import java.util.concurrent.atomic.AtomicInteger;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import org.springframework.boot.WebApplicationType;
import org.springframework.boot.builder.SpringApplicationBuilder;
import org.springframework.context.ConfigurableApplicationContext;
import com.focusrecovery.FocusRecoveryApplication;
import com.focusrecovery.domain.analysis.entity.AnalysisResult;
import com.focusrecovery.domain.analysis.entity.AnalysisStatus;
import com.focusrecovery.domain.analysis.repository.AnalysisResultRepository;
import com.focusrecovery.domain.analysis.service.V2Dispatcher;
import com.focusrecovery.domain.composition.repository.ComposeRequestRepository;
import com.focusrecovery.domain.composition.service.CompositionService;
import com.focusrecovery.domain.session.service.WorkSessionService;
import com.focusrecovery.domain.visit.dto.CreatePageVisitRequest;
import com.focusrecovery.domain.visit.service.PageVisitService;
import com.focusrecovery.support.MockV2AiServer;

// Delayed mock AI: analysis-concurrency=1 with workers=2 must keep one analysis HTTP call in flight,
// free its slot after failure and timeout, and leave the other worker for window composition.
class V2AnalysisConcurrencyTest {
	@TempDir Path directory;

	@Test void analysisHttpCallsNeverExceedLimitAndSlotsReturnAfterFailureAndTimeout() throws Exception {
		try (var ai = new MockV2AiServer(); var app = new SpringApplicationBuilder(FocusRecoveryApplication.class).profiles("test").web(WebApplicationType.NONE).run(
			"--spring.datasource.url=jdbc:h2:file:" + directory.resolve("concurrency") + ";MODE=MySQL;DATABASE_TO_LOWER=TRUE",
			"--focus-recovery.ai.base-url=" + ai.url(), "--focus-recovery.v2.storage.enabled=true", "--focus-recovery.v2.dispatch.enabled=true",
			"--focus-recovery.v2.dispatch.interval=1h", "--focus-recovery.v2.storage.recovery-interval=1h",
			"--focus-recovery.v2.dispatch.workers=2", "--focus-recovery.v2.dispatch.analysis-concurrency=1",
			"--focus-recovery.v2.dispatch.response-timeout=1s", "--focus-recovery.v2.dispatch.lease=3s", "--focus-recovery.v2.dispatch.commit-margin=0s",
			"--spring.main.banner-mode=off", "--logging.level.root=ERROR")) {
			com.focusrecovery.support.SyntheticIdentities.seed(app.getBean(org.springframework.jdbc.core.JdbcTemplate.class));
			com.focusrecovery.support.SyntheticIdentities.bind();
			var dispatcher = app.getBean(V2Dispatcher.class);
			var results = app.getBean(AnalysisResultRepository.class);
			CountDownLatch failFirst = new CountDownLatch(1), abandonSecond = new CountDownLatch(1);
			AtomicInteger inFlight = new AtomicInteger(), maxInFlight = new AtomicInteger();
			ai.handler = (path, body) -> {
				if (path.endsWith("window-compositions")) return ai.normal(path, body);
				int call = ai.analysisCalls.get();
				maxInFlight.accumulateAndGet(inFlight.incrementAndGet(), Math::max);
				try {
					if (call == 1) { failFirst.await(10, TimeUnit.SECONDS); return new MockV2AiServer.Reply(500, "{\"code\":\"AI_UNAVAILABLE\"}"); }
					if (call == 2) abandonSecond.await(10, TimeUnit.SECONDS); // BE gives up after its 1s response timeout
					else Thread.sleep(100);
					return ai.normal(path, body);
				} catch (InterruptedException e) { Thread.currentThread().interrupt(); return new MockV2AiServer.Reply(500, "{}"); }
				finally { inFlight.decrementAndGet(); }
			};
			for (int i = 0; i < 3; i++) { UUID session = session(app); UUID job = UUID.randomUUID(); app.getBean(CompositionService.class).prepareNext(session, job); dispatcher.runComposition(session, job); }
			UUID late = session(app); UUID lateJob = UUID.randomUUID(); app.getBean(CompositionService.class).prepareNext(late, lateJob);
			assertThat(results.findAll()).hasSize(3).allMatch(a -> a.getProcessingStatus() == AnalysisStatus.PENDING);

			// 1) First analysis blocks in the AI. Repeated ticks add no analysis call, yet the composition still completes.
			dispatcher.dispatch();
			V2LiveHttpTest.await(() -> inFlight.get() == 1);
			V2LiveHttpTest.await(() -> { dispatcher.dispatch(); return app.getBean(ComposeRequestRepository.class).findById(lateJob).orElseThrow().getProcessingStatus().equals("COMPLETED"); });
			assertThat(ai.analysisCalls.get()).isEqualTo(1);

			// 2) HTTP failure releases the slot; the next analysis then times out on the BE side and also releases it.
			failFirst.countDown();
			V2LiveHttpTest.await(() -> errors(results).contains("AI_UNAVAILABLE"));
			V2LiveHttpTest.await(() -> { dispatcher.dispatch(); return ai.analysisCalls.get() == 2; });
			for (int i = 0; i < 3; i++) dispatcher.dispatch();
			assertThat(ai.analysisCalls.get()).isEqualTo(2);
			V2LiveHttpTest.await(() -> errors(results).contains("AI_TIMEOUT"));
			abandonSecond.countDown();
			V2LiveHttpTest.await(() -> inFlight.get() == 0);

			// 3) Remaining analyses (including the late session's) still run, one at a time.
			V2LiveHttpTest.await(() -> { dispatcher.dispatch(); return results.findAll().stream().allMatch(a -> a.getProcessingStatus() == AnalysisStatus.COMPLETED || a.getProcessingStatus() == AnalysisStatus.FAILED); });
			assertThat(results.findAll()).hasSize(4).filteredOn(a -> a.getProcessingStatus() == AnalysisStatus.COMPLETED).hasSize(2);
			assertThat(ai.analysisCalls.get()).isEqualTo(4);
			assertThat(maxInFlight.get()).isEqualTo(1);
		}
	}

	private static List<String> errors(AnalysisResultRepository results) {
		return results.findAll().stream().map(AnalysisResult::getErrorCode).filter(Objects::nonNull).toList();
	}

	private static UUID session(ConfigurableApplicationContext app) {
		UUID session = app.getBean(WorkSessionService.class).create("합성 동시성 비교 목표", null, "2.0").sessionId();
		for (int seq : List.of(1, 3, 8))
			app.getBean(PageVisitService.class).save(session, new CreatePageVisitRequest(UUID.randomUUID().toString(), seq, "synthetic-tab", "https://example.org/docs", "example.org", "합성 문서",
				"합성 동시성 테스트를 위한 공개 예제 본문입니다. ".repeat(4), null, false, Instant.EPOCH, 5000L, 0, 1L, "SUCCESS"));
		return session;
	}
}
