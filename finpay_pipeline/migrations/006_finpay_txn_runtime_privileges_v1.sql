-- Fresh FinPay transaction target only; Top-Up remains in the finpay database.
BEGIN;

DO $$
DECLARE
    state_table TEXT;
    has_rows BOOLEAN;
BEGIN
    IF current_database() <> 'finpay_txn' THEN
        RAISE EXCEPTION 'FinPay transaction finalization requires finpay_txn';
    END IF;
    IF current_user <> 'finpay_txn' THEN
        RAISE EXCEPTION 'FinPay transaction finalization requires the finpay_txn role';
    END IF;
    IF to_regclass('public.finpay_cell_configs_v1') IS NULL
       OR to_regclass('public.finpay_cell_sources_v1') IS NULL
       OR to_regclass('public.finpay_cell_ledger_v1') IS NULL
       OR to_regclass('public.finpay_cell_calculations_v1') IS NULL
       OR to_regclass('public.finpay_cell_current_v1') IS NULL
       OR to_regclass('public.finpay_cell_current_results_v1') IS NULL THEN
        RAISE EXCEPTION 'required FinPay cell relations are missing';
    END IF;
    IF to_regclass('public.finpay_topup_txn') IS NOT NULL THEN
        RAISE EXCEPTION 'Top-Up tables must remain in finpay';
    END IF;

    FOREACH state_table IN ARRAY ARRAY[
        'finpay_cell_manual_resets_v1',
        'finpay_cell_publication_dates_v1',
        'finpay_cell_publications_v1',
        'finpay_cell_target_operations_v1',
        'finpay_cell_dirty_dates_v1'
    ] LOOP
        IF to_regclass(format('public.%I', state_table)) IS NOT NULL THEN
            EXECUTE format(
                'LOCK TABLE public.%I IN ACCESS EXCLUSIVE MODE', state_table
            );
            EXECUTE format(
                'SELECT EXISTS (SELECT 1 FROM public.%I LIMIT 1)', state_table
            ) INTO has_rows;
            IF has_rows THEN
                RAISE EXCEPTION
                    'refusing to remove non-empty legacy publication state: %', state_table;
            END IF;
        END IF;
    END LOOP;
END
$$;

DROP TABLE IF EXISTS public.finpay_cell_manual_resets_v1;
DROP TABLE IF EXISTS public.finpay_cell_publication_dates_v1;
DROP TABLE IF EXISTS public.finpay_cell_publications_v1;
DROP TABLE IF EXISTS public.finpay_cell_target_operations_v1;
DROP TABLE IF EXISTS public.finpay_cell_dirty_dates_v1;

GRANT USAGE ON SCHEMA public TO finpay_txn;
GRANT SELECT, INSERT ON TABLE public.finpay_cell_configs_v1 TO finpay_txn;
GRANT SELECT, INSERT ON TABLE public.finpay_cell_sources_v1 TO finpay_txn;
GRANT SELECT, INSERT ON TABLE public.finpay_cell_ledger_v1 TO finpay_txn;
GRANT SELECT, INSERT ON TABLE public.finpay_cell_calculations_v1 TO finpay_txn;
GRANT SELECT, INSERT, UPDATE ON TABLE public.finpay_cell_current_v1 TO finpay_txn;
GRANT SELECT ON TABLE public.finpay_cell_current_results_v1 TO finpay_txn;

COMMIT;
