-- One live apply per plan item; run quality and the prompt/model versions behind it;
-- the error behind a failed model call. Additive and idempotent.

create unique index if not exists audit_log_one_live_apply
    on spreeblick.audit_log (plan_item_id)
 where reverted_at is null and action <> 'revert' and plan_item_id is not null;

alter table spreeblick.plan_runs
    add column if not exists quality  jsonb not null default '{}'::jsonb,
    add column if not exists versions jsonb not null default '{}'::jsonb;

create index if not exists plan_runs_vendor_started
    on spreeblick.plan_runs (vendor_id, started_at);

alter table spreeblick.model_calls
    add column if not exists error text;
