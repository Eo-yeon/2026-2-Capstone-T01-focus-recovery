package com.focusrecovery.domain.analysis.service;

import java.time.Clock;
import java.util.UUID;
import java.util.concurrent.Semaphore;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Qualifier;
import org.springframework.core.task.TaskExecutor;
import org.springframework.core.task.TaskRejectedException;
import org.springframework.data.domain.PageRequest;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Service;
import com.focusrecovery.domain.analysis.client.*;
import com.focusrecovery.domain.analysis.dto.V2AnalysisInput;
import com.focusrecovery.domain.analysis.repository.AnalysisOutboxRepository;
import com.focusrecovery.domain.composition.repository.ComposeRequestRepository;
import com.focusrecovery.domain.composition.service.CompositionService;
import com.focusrecovery.domain.session.repository.WorkSessionRepository;
import com.focusrecovery.domain.window.repository.AnalysisWindowRepository;
import com.focusrecovery.domain.window.service.WindowDecisionService;
import com.focusrecovery.global.config.V2StorageGate;
import tools.jackson.databind.json.JsonMapper;

@Service
public class V2Dispatcher {
	private static final Logger log = LoggerFactory.getLogger(V2Dispatcher.class);
	private static final PageRequest BATCH = PageRequest.of(0, 100);
	private static final java.util.Set<String> STILL_PROCESSING = java.util.Set.of("AI_TIMEOUT", "ANALYSIS_IN_PROGRESS", "AI_NOT_READY");
	private final V2StorageGate gate;
	private final V2DispatchProperties properties;
	private final WorkSessionRepository sessions;
	private final ComposeRequestRepository composeJobs;
	private final AnalysisOutboxRepository analysisJobs;
	private final AnalysisWindowRepository windows;
	private final CompositionService compositions;
	private final V2AnalysisOutboxService analyses;
	private final WindowDecisionService decisions;
	private final V2AiClient ai;
	private final TaskExecutor executor;
	private final JsonMapper mapper;
	private final Clock clock;
	private final Semaphore analysisSlots;
	private boolean analysisFirst;
	public V2Dispatcher(V2StorageGate gate, V2DispatchProperties properties, WorkSessionRepository sessions,
		ComposeRequestRepository composeJobs, AnalysisOutboxRepository analysisJobs, AnalysisWindowRepository windows,
		CompositionService compositions, V2AnalysisOutboxService analyses, WindowDecisionService decisions, V2AiClient ai,
		@Qualifier("v2TaskExecutor") TaskExecutor executor, JsonMapper mapper, Clock clock) {
		this.gate = gate; this.properties = properties; this.sessions = sessions; this.composeJobs = composeJobs;
		this.analysisJobs = analysisJobs; this.windows = windows; this.compositions = compositions; this.analyses = analyses;
		this.decisions = decisions; this.ai = ai; this.executor = executor; this.mapper = mapper; this.clock = clock;
		this.analysisSlots = new Semaphore(properties.analysisConcurrency());
	}
	@Scheduled(fixedDelayString = "${focus-recovery.v2.dispatch.interval:1s}", initialDelayString = "${focus-recovery.v2.dispatch.interval:1s}")
	public void dispatch() {
		if (!gate.enabled() || !properties.enabled()) return;
		for (var session : sessions.findDirtyCompositionCandidates(BATCH))
			isolate(() -> compositions.prepareDirty(session.getSessionId()));
		// Alternate admission order so sustained composition traffic cannot starve analyses.
		if (analysisFirst) { submitAnalyses(); submitCompositions(); }
		else { submitCompositions(); submitAnalyses(); }
		analysisFirst = !analysisFirst;
		for (var window : windows.findReadyDecisions(BATCH))
			isolate(() -> decisions.process(window.getSessionId(), window.getWindowId()));
	}
	// Claim and complete are separate proxied transactions; this method never holds a DB transaction across HTTP.
	public void runComposition(UUID sessionId, UUID requestId) {
		isolate(() -> {
			var claim = compositions.claim(sessionId, requestId);
			if (claim == null) return;
			try {
				var output = ai.compose(claim.input());
				compositions.complete(sessionId, requestId, claim.token(), output);
			} catch (V2AiException e) {
				if (e.retryable()) compositions.retryWithBackoff(sessionId, requestId, claim.token(), e.code());
				else compositions.fail(sessionId, requestId, claim.token(), e.code());
			}
		});
	}
	public void runAnalysis(UUID sessionId, UUID analysisId) {
		isolate(() -> {
			var claim = analyses.claim(sessionId, analysisId);
			if (claim == null) return;
			var input = mapper.readValue(claim.inputSnapshot(), V2AnalysisInput.class);
			for (int attempt = 1; ; attempt++) {
				try {
					analyses.complete(sessionId, analysisId, claim.token(), ai.analyze(input));
					return;
				} catch (V2AiException e) {
					// Other failures are terminal. These mean the AI may still be inferring (or is busy), so the same
					// analysisId/snapshot is polled while this slot stays held; a finished run replays its stored result.
					if (!STILL_PROCESSING.contains(e.code()) || attempt >= properties.analysisMaxAttempts()) {
						analyses.fail(sessionId, analysisId, claim.token(), e.code());
						return;
					}
				}
				try { Thread.sleep(properties.analysisRetryInterval()); }
				catch (InterruptedException e) { Thread.currentThread().interrupt(); return; } // lease recovery finishes it
				analyses.renew(sessionId, analysisId, claim.token());
			}
		});
	}
	private void submitCompositions() {
		for (var job : composeJobs.findByProcessingStatusAndNextAttemptAtLessThanEqualOrderByRequestedAt("PENDING", clock.instant(), BATCH))
			submit(() -> runComposition(job.getSessionId(), job.getComposeRequestId()));
	}
	private void submitAnalyses() {
		for (var task : analysisJobs.findByProcessingStatusOrderByRequestedAt("PENDING", BATCH)) {
			// Non-blocking: when all slots are busy the rest stay PENDING, so no worker waits and compositions keep running.
			if (!analysisSlots.tryAcquire()) return;
			Runnable work = () -> { try { runAnalysis(task.getSessionId(), task.getAnalysisId()); } finally { analysisSlots.release(); } };
			if (!submit(work)) analysisSlots.release();
		}
	}
	private boolean submit(Runnable work) {
		try { executor.execute(work); return true; } catch (TaskRejectedException e) { return false; /* durable PENDING remains unclaimed */ }
	}
	private static void isolate(Runnable work) {
		try { work.run(); } catch (RuntimeException e) {
			// Includes lost ownership/privacy races. Lease recovery handles DB/commit failures.
			log.warn("v2 작업 미적용 type={}", e.getClass().getSimpleName());
		}
	}
}
