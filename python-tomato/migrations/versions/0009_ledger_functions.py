"""One round trip for each step of the ledger

Revision ID: 0009
Revises: 0008

The gateway used to send each step as a transaction of five or six statements, and a team's row
stayed locked while the later ones travelled. These functions do the same work inside PostgreSQL.
Gateways of the previous release do not call them and keep working.
"""

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

# Returns nothing if the hold was made. Otherwise nothing at all is written, and the one row says
# which account was full, its limits, and what it has used and holds.
RESERVE = """
CREATE FUNCTION tomato_reserve(
    p_id uuid, p_team uuid, p_key uuid, p_request text, p_attempt integer, p_provider text,
    p_model text, p_mode text, p_period date, p_cost numeric, p_tokens bigint, p_rates jsonb,
    p_at timestamptz, p_review_at timestamptz, p_pool uuid, p_pool_budget numeric
) RETURNS TABLE (
    full_account uuid, budget numeric, token_cap bigint, used_inr numeric, used_tokens bigint
) LANGUAGE plpgsql AS $$
DECLARE
    v_team record;
    v_accounts uuid[];
    v_account uuid;
    v_budget numeric;
    v_cap bigint;
BEGIN
    -- Read here, not from the gateway's cache: a lowered budget applies at once.
    SELECT t.kind = 'evaluator' AS pooled, t.monthly_budget_inr, t.monthly_token_cap
        INTO STRICT v_team FROM teams t WHERE t.id = p_team;
    -- Always the team, then the pool, so two reservations can never wait for each other.
    v_accounts := CASE WHEN v_team.pooled THEN ARRAY[p_team, p_pool] ELSE ARRAY[p_team] END;
    BEGIN
        FOREACH v_account IN ARRAY v_accounts LOOP
            IF v_account = p_pool THEN
                v_budget := p_pool_budget;
                v_cap := NULL;
            ELSE
                v_budget := v_team.monthly_budget_inr;
                v_cap := v_team.monthly_token_cap;
            END IF;
            IF v_budget <= 0 OR p_cost > v_budget OR p_tokens > v_cap THEN
                RAISE SQLSTATE 'TM001';
            END IF;
            -- PostgreSQL checks the WHERE again after waiting for another reservation.
            INSERT INTO spend_accounts AS a (
                account_id, provider_mode, period,
                reserved_inr, reserved_tokens, spent_inr, spent_tokens
            ) VALUES (v_account, p_mode, p_period, p_cost, p_tokens, 0, 0)
            ON CONFLICT (account_id, provider_mode, period) DO UPDATE
                SET reserved_inr = a.reserved_inr + p_cost,
                    reserved_tokens = a.reserved_tokens + p_tokens
                WHERE a.spent_inr + a.reserved_inr + p_cost <= v_budget
                  AND (v_cap IS NULL OR a.spent_tokens + a.reserved_tokens + p_tokens <= v_cap);
            IF NOT FOUND THEN
                RAISE SQLSTATE 'TM001';
            END IF;
        END LOOP;
    EXCEPTION WHEN SQLSTATE 'TM001' THEN  -- also gives back the team's hold if the pool is full
        RETURN QUERY
            SELECT v_account, v_budget, v_cap,
                   coalesce(max(a.spent_inr + a.reserved_inr), 0),
                   coalesce(max(a.spent_tokens + a.reserved_tokens), 0)
            FROM spend_accounts a
            WHERE a.account_id = v_account AND a.provider_mode = p_mode AND a.period = p_period;
        RETURN;
    END;
    INSERT INTO usage_attempts (
        id, team_id, key_id, request_id, attempt, provider, model, provider_mode, period,
        state, pooled, reserved_inr, reserved_tokens, rates, created_at, review_at
    ) VALUES (
        p_id, p_team, p_key, p_request, p_attempt, p_provider, p_model, p_mode, p_period,
        'reserved', v_team.pooled, p_cost, p_tokens, p_rates, p_at, p_review_at
    );
    INSERT INTO usage_ledger (
        at, entry, attempt_id, team_id, key_id, request_id, attempt, provider, model,
        provider_mode, period, hold_inr, hold_tokens, spend_inr, spend_tokens
    ) VALUES (
        p_at, 'reserved', p_id, p_team, p_key, p_request, p_attempt, p_provider, p_model,
        p_mode, p_period, p_cost, p_tokens, 0, 0
    );
END $$
"""

# Whoever comes second finds the state already changed, writes nothing and gets false.
MOVE = """
CREATE FUNCTION tomato_move(
    p_id uuid, p_from text[], p_state text, p_at timestamptz, p_pool uuid, p_reason text,
    p_review_at timestamptz, p_spend_inr numeric, p_spend_tokens bigint, p_input bigint,
    p_cached bigint, p_cache_write bigint, p_output bigint, p_reasoning bigint
) RETURNS boolean LANGUAGE plpgsql AS $$
DECLARE
    v usage_attempts;
    v_closes boolean := p_state <> 'pending';  -- a pending attempt keeps its hold
    v_spend_inr numeric := coalesce(p_spend_inr, 0);
    v_spend_tokens bigint := coalesce(p_spend_tokens, 0);
BEGIN
    UPDATE usage_attempts a SET state = p_state, review_at = coalesce(p_review_at, a.review_at)
        WHERE a.id = p_id AND a.state = ANY (p_from) RETURNING a.* INTO v;
    IF NOT FOUND THEN
        RETURN false;
    END IF;
    IF p_state = 'estimated' THEN  -- nobody knows the usage, so the whole hold is charged
        v_spend_inr := v.reserved_inr;
        v_spend_tokens := v.reserved_tokens;
    END IF;
    INSERT INTO usage_ledger (
        at, entry, attempt_id, team_id, key_id, request_id, attempt, provider, model,
        provider_mode, period, hold_inr, hold_tokens, spend_inr, spend_tokens, reason,
        input_tokens, cached_input_tokens, cache_write_tokens, output_tokens, reasoning_tokens
    ) VALUES (
        p_at, p_state, v.id, v.team_id, v.key_id, v.request_id, v.attempt, v.provider, v.model,
        v.provider_mode, v.period,
        CASE WHEN v_closes THEN -v.reserved_inr ELSE 0 END,
        CASE WHEN v_closes THEN -v.reserved_tokens ELSE 0 END,
        v_spend_inr, v_spend_tokens, p_reason,
        p_input, p_cached, p_cache_write, p_output, p_reasoning
    );
    IF v_closes THEN
        -- The month it was reserved in, even if the answer came after midnight on the 1st.
        UPDATE spend_accounts a
            SET reserved_inr = a.reserved_inr - v.reserved_inr,
                reserved_tokens = a.reserved_tokens - v.reserved_tokens,
                spent_inr = a.spent_inr + v_spend_inr,
                spent_tokens = a.spent_tokens + v_spend_tokens
            WHERE a.account_id = v.team_id AND a.provider_mode = v.provider_mode
              AND a.period = v.period;
        IF v.pooled THEN
            UPDATE spend_accounts a
                SET reserved_inr = a.reserved_inr - v.reserved_inr,
                    reserved_tokens = a.reserved_tokens - v.reserved_tokens,
                    spent_inr = a.spent_inr + v_spend_inr,
                    spent_tokens = a.spent_tokens + v_spend_tokens
                WHERE a.account_id = p_pool AND a.provider_mode = v.provider_mode
                  AND a.period = v.period;
        END IF;
    END IF;
    RETURN true;
END $$
"""


def upgrade() -> None:
    op.execute(RESERVE)
    op.execute(MOVE)


def downgrade() -> None:
    op.execute("DROP FUNCTION tomato_move")
    op.execute("DROP FUNCTION tomato_reserve")
