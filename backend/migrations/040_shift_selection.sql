-- Shift-based blind cupping selection.
-- A shift opens from scored roasts that have never received a blind code:
-- the three smallest top-two class probability gaps (model-uncertain), plus
-- one uniform random control from the remainder (at most four bags).
-- The opening candidate set is snapshotted so scores arriving later belong
-- to the next shift and replacements stay inside the opening pool.

CREATE TABLE cupping_shifts (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    code text NOT NULL UNIQUE,
    status text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
    seed text NOT NULL,
    rng_state jsonb,
    rule text NOT NULL DEFAULT 'three_smallest_top2_gap_then_one_random_control',
    snapshot jsonb NOT NULL,
    audit jsonb NOT NULL DEFAULT '{}'::jsonb,
    idempotency_key text,
    note text,
    opened_by bigint NOT NULL REFERENCES users(id),
    opened_at timestamptz NOT NULL DEFAULT now(),
    closed_at timestamptz,
    CONSTRAINT shift_idempotency_key_unique UNIQUE (idempotency_key)
);

CREATE TABLE shift_samples (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    shift_id bigint NOT NULL REFERENCES cupping_shifts(id),
    slot_no smallint NOT NULL CHECK (slot_no BETWEEN 1 AND 4),
    leg text NOT NULL CHECK (leg IN ('uncertain', 'control')),
    batch_code text NOT NULL REFERENCES roast_scores(batch_code),
    blind_code text REFERENCES blind_cups(code),
    draw_method text NOT NULL CHECK (draw_method IN (
        'gap_min', 'random_control', 'gap_replacement', 'random_replacement'
    )),
    gap double precision,
    top_class text,
    top_probability double precision,
    second_class text,
    second_probability double precision,
    ranking_rank integer,
    draw_index integer,
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'void', 'completed')),
    replaced_of_id bigint REFERENCES shift_samples(id),
    idempotency_key text,
    void_reason text,
    voided_by bigint REFERENCES users(id),
    voided_at timestamptz,
    completed_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- Exactly one live bag per shift slot; a voided bag keeps its row as history
-- and its replacement shares the slot number.
CREATE UNIQUE INDEX one_active_sample_per_shift_slot
    ON shift_samples(shift_id, slot_no) WHERE status = 'active';

CREATE UNIQUE INDEX shift_sample_idempotency_key
    ON shift_samples(shift_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE UNIQUE INDEX shift_sample_blind_code
    ON shift_samples(blind_code) WHERE blind_code IS NOT NULL;

CREATE INDEX shift_samples_shift_slot
    ON shift_samples(shift_id, slot_no, id);

-- A bad bag is voided before refill: its blind code is revoked and any result
-- submitted with the old code is rejected by the blind-panel endpoint.
ALTER TABLE blind_cups ADD COLUMN IF NOT EXISTS revoked_at timestamptz;
ALTER TABLE blind_cups ADD COLUMN IF NOT EXISTS revoke_reason text;
ALTER TABLE blind_cups ADD COLUMN IF NOT EXISTS revoked_by bigint REFERENCES users(id);
