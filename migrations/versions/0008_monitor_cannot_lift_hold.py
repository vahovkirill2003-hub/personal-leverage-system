"""Forbid `pls_monitor` from lifting a diagnostic hold.

`PLS-074` gave the monitor UPDATE on `diagnostic_hold` and `reason_event_id` so
it can *place* a hold. Column privilege cannot say "true, not false", so the
same grant also let the monitor clear a hold with a single UPDATE. Exit is an
admin command (`17` §5): a compromised monitor that can lift a hold unblocks a
case the integrity contour, or an operator, had frozen.

The case update guard now refuses that direction for `pls_monitor` only. The
monitor can still set a hold; the worker and admin paths that exit a hold are
unchanged.
"""

from alembic import op

revision = "0008_monitor_cannot_lift_hold"
down_revision = "0007_monitor_hold_notification"
branch_labels = None
depends_on = None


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
          -- Exit is `ExitDiagnosticHold`, an admin command (`17` §5). The
          -- monitor's column grant cannot distinguish placing a hold from
          -- lifting one, so the direction is enforced here.
          IF current_user = 'pls_monitor'
             AND OLD.diagnostic_hold
             AND NOT NEW.diagnostic_hold THEN
            RAISE EXCEPTION 'pls_monitor cannot lift a diagnostic hold'
              USING ERRCODE = '42501';
          END IF;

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

        ALTER FUNCTION pls_case_update_guard() OWNER TO pls_migrator;
        """
    )


def downgrade() -> None:
    raise RuntimeError("PLS database migrations are forward-only")
