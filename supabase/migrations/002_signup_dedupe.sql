BEGIN;

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

-- The small smoke_test_signups table holds landing-page signups. This lock blocks
-- writes during deduplication and the index build while allowing reads.
-- CREATE INDEX CONCURRENTLY cannot run inside a transaction block. Running it
-- outside the transaction would allow new duplicates between cleanup and index
-- creation, which could cause the index build to fail.
LOCK TABLE public.smoke_test_signups IN SHARE ROW EXCLUSIVE MODE;

WITH ranked_signups AS (
    SELECT
        id,
        ROW_NUMBER() OVER (
            PARTITION BY opportunity_id, LOWER(email)
            ORDER BY created_at ASC NULLS LAST, id
        ) AS signup_rank
    FROM public.smoke_test_signups
    WHERE opportunity_id IS NOT NULL
)
DELETE FROM public.smoke_test_signups AS signup
USING ranked_signups
WHERE signup.id = ranked_signups.id AND ranked_signups.signup_rank > 1;

CREATE UNIQUE INDEX IF NOT EXISTS idx_signups_opportunity_email_lower
    ON public.smoke_test_signups (opportunity_id, LOWER(email));

CREATE OR REPLACE FUNCTION public.increment_opportunity_signups(opp_id UUID)
RETURNS INTEGER
LANGUAGE SQL
SECURITY INVOKER
SET search_path = ''
AS $$
    UPDATE public.opportunities
    SET signups = COALESCE(signups, 0) + 1
    WHERE id = opp_id
    RETURNING signups;
$$;

REVOKE EXECUTE ON FUNCTION public.increment_opportunity_signups(UUID)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.increment_opportunity_signups(UUID) TO service_role;

COMMIT;
