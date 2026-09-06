"""Hold-only case updates (`DMV-7`) and the invariant monitor role (TB-11).

Two independent changes, both required before a diagnostic hold can be set at
all.

`pls_case_update_guard` gains the symmetric half it was missing. `14 v0.4`
§3.1 and §5 п. 15 (`PLS-075`): `diagnostic_hold` and `reason_event_id` are
diagnostic metadata of the projection, not an advance of it, so an update
touching nothing else must not move `case_version`. The previous rule already
exempted those columns from the terminal lock but demanded a version bump on a
non-terminal case, which no actor could satisfy: raising the version would put
the projection ahead of the ledger, the one divergence class `PLS-073` refuses
to repair by command.

`pls_monitor` is the role of `20` §2.2 п. 2 — the integrity job runs under it
in the scheduler process, so that a compromised worker can neither silence the
monitor nor hold its privileges (`PLS-074`). It reads everything and writes
exactly twice: an event, and the two diagnostic columns of `case_record`.
"""

from alembic import op

revision = "0006_hold_and_monitor"
down_revision = "0005_schema_v03_errata"
branch_labels = None
depends_on = None

READABLE = (
    "case_record, experiment_anchor, active_experiment_slot, pre_experiment_dismissal, "
    "dossier, dossier_revision, area_record, carry_forward, event, state_transition, inbox, outbox, "
    "command_receipt, gate_attempt, gate_review_session, coverage_cell, finding, gate_record, defect, "
    "decision_intent, consent, authority_grant, expense, external_action, workload_ledger, fact_record, "
    "evidence, artifact, late_evidence, linked_case, evidence_retention_policy, timer, "
    "preparation_interval, time_grant, context_package, agent_run, model_call, cost_record, "
    "price_catalog, data_policy_registry, cost_envelope, closure, decision_update, condition_record, "
    "review_stop_record, cycle_review_record"
)


def upgrade() -> None:
    op.execute(
        r"""
        CREATE OR REPLACE FUNCTION pls_case_update_guard()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $function$
        DECLARE
          diagnostic_changed boolean;
          everything_else_unchanged boolean;
        BEGIN
          -- `PLS-075` / `14 v0.4` §5 п. 15. The hold-only branch is stated
          -- first and explicitly, as a rule of the model rather than as an
          -- early return that happens to precede the terminal-lock check: a
          -- terminal case admits a hold-only update *because the rule says so*.
          diagnostic_changed :=
            (OLD.diagnostic_hold, OLD.reason_event_id)
            IS DISTINCT FROM
            (NEW.diagnostic_hold, NEW.reason_event_id);

          everything_else_unchanged :=
            (to_jsonb(OLD) - 'diagnostic_hold' - 'reason_event_id')
            IS NOT DISTINCT FROM
            (to_jsonb(NEW) - 'diagnostic_hold' - 'reason_event_id');

          IF diagnostic_changed AND everything_else_unchanged THEN
            -- Diagnostic metadata, not an advance of the projection: no
            -- `state_transition` accompanies it and `case_version` stays put,
            -- for a terminal and a non-terminal case alike.  Requiring a bump
            -- here would put the projection ahead of the ledger — the
            -- divergence `PLS-073` refuses to repair by command.
            RETURN NEW;
          END IF;

          -- Every other change to a terminal case is refused (`14` §5 п. 3).
          IF OLD.terminal_locked_at IS NOT NULL THEN
            RAISE EXCEPTION 'terminal case is locked' USING ERRCODE = '55000';
          END IF;

          -- Every other change advances the projection and must carry a
          -- strictly greater version (`14` §3.1).  An update that touches a
          -- diagnostic column together with any other column lands here, not
          -- in the exception above.
          IF NEW.case_version <= OLD.case_version THEN
            RAISE EXCEPTION 'case_version must strictly increase on update' USING ERRCODE = '23514';
          END IF;

          RETURN NEW;
        END
        $function$;

        -- `DMV-8` / `PLS-073` п. 6: a defect registered by `RegisterDefect`
        -- outside a gate has no source gate record.  `14` §3.4 never required
        -- NOT NULL here; the TB-04 migration chose it, and that choice made an
        -- accepted decision unexecutable.
        ALTER TABLE defect ALTER COLUMN source_gate_record_id DROP NOT NULL;

        DO $roles$
        BEGIN
          IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'pls_monitor') THEN
            CREATE ROLE pls_monitor NOLOGIN NOINHERIT;
          END IF;
        END
        $roles$;

        ALTER FUNCTION pls_case_update_guard() OWNER TO pls_migrator;

        GRANT USAGE ON SCHEMA public TO pls_monitor;
        GRANT EXECUTE ON FUNCTION pls_is_uuid_v7(uuid) TO pls_monitor;
        """
    )
    op.execute(
        f"""
        -- The monitor compares projections against ledger and hashes (`14` §10.2),
        -- so it reads the whole schema.
        GRANT SELECT ON TABLE {READABLE}, tr_return_counter, preparation_budget TO pls_monitor;

        -- Exactly two write privileges (`PLS-074`), and no more: the event that
        -- carries the reason, and the two diagnostic columns it points at.
        -- The column list is the privilege — a table-wide UPDATE would let the
        -- monitor advance a case, which is not its job.
        GRANT INSERT ON TABLE event TO pls_monitor;
        GRANT UPDATE (diagnostic_hold, reason_event_id) ON TABLE case_record TO pls_monitor;
        """
    )


def downgrade() -> None:
    raise RuntimeError("PLS database migrations are forward-only")
