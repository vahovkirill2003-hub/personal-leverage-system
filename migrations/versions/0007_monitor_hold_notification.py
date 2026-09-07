"""Let the monitor raise its own hold notification, and nothing else (`PLS-076`).

`17 v0.3` §5 requires entry into and exit from a diagnostic hold to create an
informational outbox row, and `14` §3.3 requires that row to be written in the
same transaction as its event. `PLS-074` gave `pls_monitor` two write
privileges, neither of which is an outbox insert, so the monitor could not
place a hold at all: the notification failed and took the whole entry with it.

The fix is not a table-wide `GRANT INSERT`. That would let the monitor raise a
decision message, or point a notification at another case's event —
authority well beyond raising the alarm about a divergence it found.
`UNIQUE(logical_notification_id)` does not help here: it prevents duplicates
and says nothing about a row's kind or what it references.

So the privilege is narrowed twice over, and both halves are enforced by the
database rather than by the calling code:

* by column — the monitor may set only the creation columns, never the
  delivery ones, so it cannot touch a notification's status or attempts;
* by row policy — the row must be `informational` and must reference a
  diagnostic-hold event **of the same case**.

Row security is enabled on `outbox` for this, so every other role that touches
the table gets an explicit policy of its own. Those policies restate the
privileges each role already holds; they are written out rather than implied
because an unstated policy on an RLS table denies, and a notification silently
not written is the failure mode this whole contour exists to avoid.
"""

from alembic import op

revision = "0007_monitor_hold_notification"
down_revision = "0006_hold_and_monitor"
branch_labels = None
depends_on = None

HOLD_EVENTS = ("DIAGNOSTIC_HOLD_ENTERED", "DIAGNOSTIC_HOLD_EXITED")


def upgrade() -> None:
    op.execute(
        f"""
        ALTER TABLE outbox ENABLE ROW LEVEL SECURITY;

        -- The worker owns notifications: it creates them and drives delivery.
        -- Its privileges are unchanged; the policy restates them so that
        -- enabling row security does not quietly take them away.
        CREATE POLICY outbox_worker ON outbox
          FOR ALL TO pls_worker USING (true) WITH CHECK (true);

        -- Read-only readers.
        CREATE POLICY outbox_web_read ON outbox
          FOR SELECT TO pls_web USING (true);
        CREATE POLICY outbox_monitor_read ON outbox
          FOR SELECT TO pls_monitor USING (true);

        -- `PLS-076`: the monitor may create exactly one shape of row — an
        -- informational notification about a diagnostic-hold event of the same
        -- case. A decision message fails this check; so does a notification
        -- pointing at another case's event, or at an event that is not a hold
        -- event at all. The transaction that attempted it fails with it, which
        -- is what makes the hold entry atomic: no hold is left standing behind
        -- a notification that was refused.
        CREATE POLICY outbox_monitor_hold_notification ON outbox
          FOR INSERT TO pls_monitor
          WITH CHECK (
            kind = 'informational'
            AND case_id IS NOT NULL
            AND EXISTS (
              SELECT 1
              FROM event e
              WHERE e.id = outbox.created_tx_event_id
                AND e.case_id = outbox.case_id
                AND e.type IN {HOLD_EVENTS!r}
            )
          );

        -- Creation columns only: the delivery fields stay out of reach, so the
        -- monitor cannot mark a message delivered or reset its attempts.
        GRANT INSERT (id, logical_notification_id, case_id, kind, payload_ref, created_tx_event_id)
          ON TABLE outbox TO pls_monitor;
        """
    )


def downgrade() -> None:
    raise RuntimeError("PLS database migrations are forward-only")
