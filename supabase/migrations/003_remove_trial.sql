-- 003_remove_trial.sql — remove the free trial (John's rule,
-- 2026-11-16: "No more free trial 1st month half off").
--
-- WHAT THIS DOES: drops the trial table, the claim function, and
-- its public RPC wrapper from the `tap` schema:
--   * table tap.trials
--   * function tap.claim_trial(text, uuid)
--   * function public.tap_claim_trial(text, uuid)
-- The first-month half-off offer (Starter $9.50, Pro $24.50,
-- Full Label $64.50, then full monthly price) is a Stripe coupon
-- ("first_month_half_off", 50% off, once) — it needs no database
-- change, so nothing is added here.
--
-- APPLYING IT: this file is ADDED, NOT APPLIED. Applying it is a
-- Supabase-dashboard step (John's): SQL Editor in the jga-apps
-- project, paste this file, run it. The app no longer calls any
-- of the dropped objects, so the app keeps working whether or
-- not this has been applied yet — applying it only removes the
-- dead trial objects from the database.
--
-- HISTORY: migrations 001_tap_core.sql and 002_tap_public_wrappers.sql
-- created the trial objects; they are APPLIED history and are left
-- untouched. This migration is the removal.
begin;

drop function if exists public.tap_claim_trial(text, uuid);
drop function if exists tap.claim_trial(text, uuid);
drop table if exists tap.trials;

commit;
