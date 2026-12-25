"""Let the worker release `active_experiment_slot` (`14 v0.5` §3.1, `17 v0.6` §3.4).

The slot is a projection, not an append-only history row: `14 v0.5` §3.1 says
the row is deleted at a terminal status and at `PRE_EXPERIMENT_DISMISSED`, and
`17 v0.6` §3.4 puts that DELETE in the dismissal commit bundle. The worker is
the process that executes those commands (`14 v0.5` §12). `0004` granted it
SELECT and INSERT on the slot and never granted DELETE, so every release —
dismissal today, a terminal transition as soon as that route is open — fails
with `permission denied` under `pls_worker` and rolls the whole command back.

DELETE is granted on this one projection table only. Append-only tables stay
without UPDATE or DELETE, which is what T04 continues to enforce.
"""

from alembic import op

revision = "0008_worker_slot_release"
down_revision = "0007_monitor_hold_notification"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("GRANT DELETE ON TABLE active_experiment_slot TO pls_worker")


def downgrade() -> None:
    raise RuntimeError("PLS database migrations are forward-only")
