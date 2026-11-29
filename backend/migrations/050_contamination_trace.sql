-- 成品夹色退回后的留样追查：立案、留样条目、发样回执、事件日志。
CREATE TABLE contamination_investigations (
    code text PRIMARY KEY,
    line_code text NOT NULL REFERENCES coating_lines(code),
    origin_changeover_code text NOT NULL REFERENCES color_changeovers(code),
    origin_coupon_serial text NOT NULL REFERENCES check_coupons(serial),
    reference_snapshot jsonb NOT NULL,
    reference_count integer NOT NULL CHECK (reference_count >= 0),
    reference_digest text NOT NULL CHECK (length(reference_digest) = 64),
    opened_by text NOT NULL,
    status text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
    opened_at timestamptz NOT NULL DEFAULT now(),
    closed_at timestamptz
);

-- 同一喷房同时只允许一个未结案的追查。
CREATE UNIQUE INDEX one_open_trace_per_line ON contamination_investigations(line_code)
WHERE status = 'open';

CREATE TABLE retained_sample_items (
    investigation_code text NOT NULL REFERENCES contamination_investigations(code) ON DELETE CASCADE,
    changeover_code text NOT NULL,
    coupon_serial text NOT NULL,
    in_scope boolean NOT NULL DEFAULT true,
    risk_probability double precision CHECK (risk_probability BETWEEN 0 AND 1),
    risk_decision text CHECK (risk_decision IN ('hold', 'inspect', 'unknown')),
    risk_training_digest text,
    scored_at timestamptz,
    reinspection_result text CHECK (reinspection_result IN ('normal', 'abnormal')),
    reinspected_by text,
    reinspected_at timestamptz,
    reinspection_note text,
    included_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (investigation_code, changeover_code),
    FOREIGN KEY (changeover_code, coupon_serial)
        REFERENCES first_article_releases(changeover_code, coupon_serial),
    CHECK ((risk_decision = 'unknown') = (risk_probability IS NULL))
);

CREATE TABLE retained_sample_dispatches (
    investigation_code text NOT NULL,
    changeover_code text NOT NULL,
    receipt_serial text NOT NULL UNIQUE,
    dispatched_by text NOT NULL,
    dispatched_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (investigation_code, changeover_code),
    FOREIGN KEY (investigation_code, changeover_code)
        REFERENCES retained_sample_items(investigation_code, changeover_code) ON DELETE CASCADE
);

CREATE TABLE investigation_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    investigation_code text NOT NULL REFERENCES contamination_investigations(code) ON DELETE CASCADE,
    event_type text NOT NULL CHECK (event_type IN
        ('opened', 'included', 'boundary_moved', 'dispatched', 'reinspected', 'closed')),
    changeover_code text,
    detail jsonb NOT NULL DEFAULT '{}'::jsonb,
    actor text,
    happened_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX investigation_events_order
    ON investigation_events(investigation_code, id);
