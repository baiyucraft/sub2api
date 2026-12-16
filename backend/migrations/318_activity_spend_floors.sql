CREATE TABLE IF NOT EXISTS activity_spend_floors (
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    activity_date DATE NOT NULL,
    covered_from TIMESTAMPTZ NOT NULL,
    amount NUMERIC NOT NULL CHECK (amount > 0 AND amount < 'Infinity'::numeric),
    PRIMARY KEY (user_id, activity_date, covered_from),
    CHECK (activity_date = (covered_from AT TIME ZONE 'Asia/Shanghai')::date)
);
