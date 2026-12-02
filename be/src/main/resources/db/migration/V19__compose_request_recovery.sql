-- Explicit operator recovery of a FAILED composition. Existing rows keep the original three-claim ceiling.
ALTER TABLE compose_request ADD COLUMN attempt_limit INT NOT NULL DEFAULT 3;

-- Append-only history: one row per recovery, recording the failure it reopened.
CREATE TABLE compose_recovery (
    compose_request_id CHAR(36) NOT NULL,
    recovery_number INT NOT NULL,
    failed_error_code VARCHAR(100) NOT NULL,
    failed_attempts INT NOT NULL,
    failed_at DATETIME(3) NULL,
    recovered_at DATETIME(3) NOT NULL,
    operator_id CHAR(36) NOT NULL,
    evidence_ref VARCHAR(255) NOT NULL,
    CONSTRAINT pk_compose_recovery PRIMARY KEY (compose_request_id, recovery_number),
    CONSTRAINT fk_compose_recovery_request FOREIGN KEY (compose_request_id) REFERENCES compose_request(compose_request_id),
    CONSTRAINT ck_compose_recovery_number CHECK (recovery_number BETWEEN 1 AND 3)
);
