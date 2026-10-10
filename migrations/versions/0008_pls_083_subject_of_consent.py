"""Add the subject of consent for `kind='linked_case'` (`PLS-083`, TB-09).

`14 v0.5` §19 names exactly four schema changes and `PLS-083` (`26 v0.6`) names
TB-09 as their owner:

* `decision_intent.subject_hash` — the hash of the twelve-field subject of
  §3.5.1, mandatory for `kind='linked_case'`;
* `consent.subject_hash` — the same value carried onto the consent, so what was
  agreed to can be re-checked after the fact. `revision_id` and `content_hash`
  keep their meaning — the revision that was shown — and are not loaded with
  the subject of the launch (§19 row 2);
* `linked_case.consent_id` — NOT NULL, FK, **UNIQUE**: one consent justifies one
  launch and no second one (§5 п. 16);
* `linked_case.late_evidence_id` — NOT NULL, FK: the launch is tied to the
  particular late answer it rests on (§5 п. 17).

**Why the two NOT NULL columns can be added directly.** §8 requires the
expand/contract order, and adding a NOT NULL column without a default to a
populated table would fail. `linked_case` is empty by construction: R78 — the
only rule that writes it — has never had an execution contract, so no row can
exist. The migration asserts that rather than assuming it, and refuses loudly
if a row is found; the fix for such a state is forward (§8), never a weakened
constraint. The same check is why no backfill is written: there is nothing to
backfill, and inventing a `consent_id` for an existing launch would be the
fictitious reference `14 v0.5` §3.5.1 forbids.

The `subject_hash` columns are nullable at the column level and fenced by
CHECKs: the form (64 lowercase hex) wherever a value is present, and presence
itself wherever `kind='linked_case'`. Nullable is correct — the other eight
kinds have no subject defined for them, and demanding a value would invent one.

The obligation of §5 п. 17 that the late answer belong to the *old* case is a
cross-table condition, is not expressible as a constraint, and stays with the
protocol `17 v0.6` §3.6 and its mandatory test (`14 v0.5` appendix A).
"""

from alembic import op

revision = "0008_pls_083_subject_of_consent"
down_revision = "0007_monitor_hold_notification"
branch_labels = None
depends_on = None

_HEX64 = "^[0-9a-f]{64}$"


def upgrade() -> None:
    # 1. The subject of consent travels with the intent and with the consent.
    op.execute(
        f"""
        ALTER TABLE decision_intent ADD COLUMN subject_hash text;
        ALTER TABLE decision_intent ADD CONSTRAINT ck_intent_subject_hash_form
          CHECK (subject_hash IS NULL OR subject_hash ~ '{_HEX64}');
        ALTER TABLE decision_intent ADD CONSTRAINT ck_intent_subject_hash_required
          CHECK (kind <> 'linked_case' OR subject_hash IS NOT NULL);

        ALTER TABLE consent ADD COLUMN subject_hash text;
        ALTER TABLE consent ADD CONSTRAINT ck_consent_subject_hash_form
          CHECK (subject_hash IS NULL OR subject_hash ~ '{_HEX64}');
        """
    )

    # 2. `linked_case` must be empty: R78 has never been executable, so a row
    #    here would mean the launch was written by something other than the
    #    rule, and a NOT NULL column cannot be added over it honestly.
    op.execute(
        """
        DO $$
        DECLARE launches bigint;
        BEGIN
          SELECT count(*) INTO launches FROM linked_case;
          IF launches > 0 THEN
            RAISE EXCEPTION
              'linked_case holds % row(s); PLS-083 adds consent_id and '
              'late_evidence_id as NOT NULL and no launch can be bound to a '
              'consent after the fact without inventing one (14 v0.5 3.5.1). '
              'Establish where these rows came from; the fix is forward (14 v0.5 8).',
              launches;
          END IF;
        END $$;

        ALTER TABLE linked_case ADD COLUMN consent_id uuid NOT NULL;
        ALTER TABLE linked_case ADD CONSTRAINT ck_linked_case_consent_uuid
          CHECK (pls_is_uuid_v7(consent_id));
        ALTER TABLE linked_case ADD CONSTRAINT fk_linked_case_consent
          FOREIGN KEY (consent_id) REFERENCES consent (id);
        ALTER TABLE linked_case ADD CONSTRAINT uq_linked_case_consent
          UNIQUE (consent_id);

        ALTER TABLE linked_case ADD COLUMN late_evidence_id uuid NOT NULL;
        ALTER TABLE linked_case ADD CONSTRAINT ck_linked_case_late_evidence_uuid
          CHECK (pls_is_uuid_v7(late_evidence_id));
        ALTER TABLE linked_case ADD CONSTRAINT fk_linked_case_late_evidence
          FOREIGN KEY (late_evidence_id) REFERENCES late_evidence (id);
        """
    )


def downgrade() -> None:
    raise RuntimeError("`14 v0.5` §8: database rollback is not performed — corrections go forward")
