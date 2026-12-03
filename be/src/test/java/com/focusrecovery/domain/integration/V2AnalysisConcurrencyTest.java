package com.focusrecovery.domain.integration;

import static org.assertj.core.api.Assertions.*;
import java.nio.file.Path;
import java.time.Instant;
import java.util.*;
import java.util.concurrent.*;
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

// Slow fake AI with the real AI's request semantics: one inference slot that is not released when the HTTP
// client gives up, 409 ANALYSIS_IN_PROGRESS for the same running id, 503 AI_NOT_READY while another id runs,
// and replay of a finished id. BE: analysis-concurrency=1, response-timeout=1s, max 4 attempts every 300ms.
class V2AnalysisConcurrencyTest {
	@TempDir Path directory;

	/** Fake AI state; analysis roles follow the order in which ids first arrive (BE sends oldest first). */
	static class SlowAi {
		final MockV2AiServer server = new MockV2AiServer();
		final List<String> order = new CopyOnWriteArrayList<>();
		final Map<String, Integer> requests = new ConcurrentHashMap<>(), inferences = new ConcurrentHashMap<>();
		final Map<String, MockV2AiServer.Reply> finished = new ConcurrentHashMap<>();
		final Map<Integer, CountDownLatch> hold = Map.of(0, new CountDownLatch(1), 2, new CountDownLatch(1));
		volatile String running; // the single inference slot
		volatile int maxConcurrentInferences, concurrent;

		SlowAi() {
			server.handler = (path, body) -> {
				if (path.endsWith("window-compositions")) return server.normal(path, body);
				String id = body.get("analysisId").stringValue();
				requests.merge(id, 1, Integer::sum);
				int role;
				synchronized (this) {
					if (finished.containsKey(id)) return finished.get(id);
					if (id.equals(running)) return error(409, "ANALYSIS_IN_PROGRESS");
					if (running != null) return error(503, "AI_NOT_READY");
					running = id; if (!order.contains(id)) order.add(id); role = order.indexOf(id);
					inferences.merge(id, 1, Integer::sum); maxConcurrentInferences = Math.max(maxConcurrentInferences, ++concurrent);
				}
				MockV2AiServer.Reply reply;
				try {
					if (hold.containsKey(role)) hold.get(role).await(20, TimeUnit.SECONDS); // keeps "inferring" after BE timeout
					reply = role == 1 ? error(500, "AI_ANALYSIS_FAILED") : server.normal(path, body);
				} catch (InterruptedException e) { Thread.currentThread().interrupt(); reply = error(500, "AI_ANALYSIS_FAILED"); }
				synchronized (this) { if (reply.status() == 200) finished.put(id, reply); running = null; concurrent--; }
				return reply;
			};
		}
		static MockV2AiServer.Reply error(int status, String code) {
			return new MockV2AiServer.Reply(status, "{\"apiContractVersion\":2,\"code\":\"" + code + "\",\"message\":\"synthetic\",\"fieldErrors\":[]}");
		}
		int requests(int role) { return order.size() > role ? requests.getOrDefault(order.get(role), 0) : 0; }
		int otherRequests(int role) { return requests.entrySet().stream().filter(e -> !e.getKey().equals(order.get(role))).mapToInt(Map.Entry::getValue).sum(); }
	}

	@Test void timedOutInferenceIsPolledNotDuplicatedAndNextWorkWaitsForTheSlot() throws Exception {
		var ai = new SlowAi(); var server = ai.server;
		try (server; var app = new SpringApplicationBuilder(FocusRecoveryApplication.class).profiles("test").web(WebApplicationType.NONE).run(
			"--spring.datasource.url=jdbc:h2:file:" + directory.resolve("concurrency") + ";MODE=MySQL;DATABASE_TO_LOWER=TRUE",
			"--focus-recovery.ai.base-url=" + ai.server.url(), "--focus-recovery.v2.storage.enabled=true", "--focus-recovery.v2.dispatch.enabled=true",
			"--focus-recovery.v2.dispatch.interval=1h", "--focus-recovery.v2.storage.recovery-interval=1h",
			"--focus-recovery.v2.dispatch.workers=2", "--focus-recovery.v2.dispatch.analysis-concurrency=1",
			"--focus-recovery.v2.dispatch.response-timeout=1s", "--focus-recovery.v2.dispatch.lease=3s", "--focus-recovery.v2.dispatch.commit-margin=0s",
			"--focus-recovery.v2.dispatch.analysis-max-attempts=4", "--focus-recovery.v2.dispatch.analysis-retry-interval=300ms",
			"--spring.main.banner-mode=off", "--logging.level.root=ERROR")) {
			com.focusrecovery.support.SyntheticIdentities.seed(app.getBean(org.springframework.jdbc.core.JdbcTemplate.class));
			com.focusrecovery.support.SyntheticIdentities.bind();
			var dispatcher = app.getBean(V2Dispatcher.class);
			var results = app.getBean(AnalysisResultRepository.class);
			for (int i = 0; i < 3; i++) { UUID session = session(app); UUID job = UUID.randomUUID(); app.getBean(CompositionService.class).prepareNext(session, job); dispatcher.runComposition(session, job); }
			UUID late = session(app), lateJob = UUID.randomUUID(); app.getBean(CompositionService.class).prepareNext(late, lateJob);

			// 1) Analysis 0 outlives the 1s BE timeout. BE polls the same id (409 IN_PROGRESS) and sends nothing else,
			//    while composition still runs on the other worker. Once inference ends, the poll gets the stored result.
			dispatcher.dispatch();
			V2LiveHttpTest.await(() -> ai.requests(0) >= 2);
			V2LiveHttpTest.await(() -> { dispatcher.dispatch(); return app.getBean(ComposeRequestRepository.class).findById(lateJob).orElseThrow().getProcessingStatus().equals("COMPLETED"); });
			assertThat(ai.otherRequests(0)).isZero();
			ai.hold.get(0).countDown();
			V2LiveHttpTest.await(() -> status(results, ai.order.get(0)) == AnalysisStatus.COMPLETED);
			assertThat(ai.inferences.get(ai.order.get(0))).isEqualTo(1);
			assertThat(ai.requests(0)).isBetween(2, 4);

			// 2) Analysis 1 fails inside the AI: terminal, no retry, and the next analysis is still sent.
			V2LiveHttpTest.await(() -> { dispatcher.dispatch(); return status(results, ai.order.size() > 1 ? ai.order.get(1) : null) == AnalysisStatus.FAILED; });
			assertThat(ai.requests(1)).isEqualTo(1);
			assertThat(error(results, ai.order.get(1))).isEqualTo("AI_ANALYSIS_FAILED");

			// 3) Analysis 2 never finishes in time: exactly 4 attempts, then FAILED. Its inference keeps the AI slot, so the
			//    last analysis is refused (503) instead of queuing, and only runs once that inference really ends.
			V2LiveHttpTest.await(() -> { dispatcher.dispatch(); return status(results, ai.order.size() > 2 ? ai.order.get(2) : null) == AnalysisStatus.FAILED; });
			assertThat(ai.requests(2)).isEqualTo(4);
			assertThat(error(results, ai.order.get(2))).isEqualTo("ANALYSIS_IN_PROGRESS");
			assertThat(ai.inferences.get(ai.order.get(2))).isEqualTo(1);
			UUID last = results.findAll().stream().map(AnalysisResult::getAnalysisId).filter(id -> !ai.order.subList(0, 3).contains(id.toString())).findFirst().orElseThrow();
			dispatcher.dispatch();
			V2LiveHttpTest.await(() -> ai.requests.getOrDefault(last.toString(), 0) >= 2);
			assertThat(ai.inferences.get(last.toString())).isNull();
			ai.hold.get(2).countDown();
			V2LiveHttpTest.await(() -> { dispatcher.dispatch(); return status(results, last.toString()) != AnalysisStatus.PENDING && status(results, last.toString()) != AnalysisStatus.RUNNING; });
			assertThat(status(results, last.toString())).isEqualTo(AnalysisStatus.COMPLETED);
			assertThat(ai.maxConcurrentInferences).isEqualTo(1);
			assertThat(ai.inferences.values()).allMatch(n -> n == 1);
		}
	}

	private static AnalysisStatus status(AnalysisResultRepository results, String id) {
		return id == null ? null : results.findById(UUID.fromString(id)).map(AnalysisResult::getProcessingStatus).orElse(null);
	}
	private static String error(AnalysisResultRepository results, String id) {
		return results.findById(UUID.fromString(id)).orElseThrow().getErrorCode();
	}

	private static UUID session(ConfigurableApplicationContext app) {
		UUID session = app.getBean(WorkSessionService.class).create("합성 동시성 비교 목표", null, "2.0").sessionId();
		for (int seq : List.of(1, 3, 8))
			app.getBean(PageVisitService.class).save(session, new CreatePageVisitRequest(UUID.randomUUID().toString(), seq, "synthetic-tab", "https://example.org/docs", "example.org", "합성 문서",
				"합성 동시성 테스트를 위한 공개 예제 본문입니다. ".repeat(4), null, false, Instant.EPOCH, 5000L, 0, 1L, "SUCCESS"));
		return session;
	}
}
