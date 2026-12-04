import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    """
    Attestations for ePoster presenters who only filled in the final
    submission form (never registered, so no Participant): a send log row
    can point to that final submission instead of a participant.

    Guarded SQL instead of plain AlterField/AddField: production has
    repeatedly lost rows from django_migrations, so this migration can be
    replayed against a database that already has these changes.
    """

    dependencies = [
        ('dashboard', '0065_attestation_text_wrapping'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql="""
                    ALTER TABLE dashboard_attestationsendlog ALTER COLUMN participant_id DROP NOT NULL;
                    ALTER TABLE dashboard_attestationsendlog ADD COLUMN IF NOT EXISTS final_submission_id uuid NULL;
                    DO $$
                    BEGIN
                        IF NOT EXISTS (
                            SELECT 1 FROM pg_constraint WHERE conname = 'dashboard_attestationsendlog_final_submission_fk'
                        ) THEN
                            ALTER TABLE dashboard_attestationsendlog
                                ADD CONSTRAINT dashboard_attestationsendlog_final_submission_fk
                                FOREIGN KEY (final_submission_id) REFERENCES dashboard_eposterfinalsubmission (id)
                                ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED;
                        END IF;
                    END $$;
                    CREATE INDEX IF NOT EXISTS dashboard_attestationsendlog_final_submission_idx
                        ON dashboard_attestationsendlog (final_submission_id);
                    """,
                    reverse_sql="""
                    ALTER TABLE dashboard_attestationsendlog DROP COLUMN IF EXISTS final_submission_id;
                    """,
                ),
            ],
            state_operations=[
                migrations.AlterField(
                    model_name='attestationsendlog',
                    name='participant',
                    field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE,
                                            related_name='attestation_sends', to='events.participant'),
                ),
                # No AddField for final_submission: the final-submission
                # model (table dashboard_eposterfinalsubmission) is not in
                # the migration graph's state under any name (see 0045),
                # so a state FK to it makes `migrate` fail with "lazy
                # reference ... doesn't provide model". The column, FK
                # constraint and index are created by the SQL above; the
                # ORM reads the field from models_attestation.py at runtime.
            ],
        ),
    ]
