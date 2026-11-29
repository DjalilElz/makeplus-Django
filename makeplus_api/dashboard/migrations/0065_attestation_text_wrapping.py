from django.db import migrations, models


class Migration(migrations.Migration):
    """
    Wrapping box for the ePoster title and co-authors. Guarded
    (ADD COLUMN IF NOT EXISTS) instead of plain AddField: production has
    repeatedly lost rows from django_migrations, so this migration can be
    replayed against a database that already has the columns.
    """

    dependencies = [
        ('dashboard', '0064_campaign_sheet_import'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql="""
                    ALTER TABLE dashboard_attestationtemplate
                        ADD COLUMN IF NOT EXISTS title_max_width double precision NOT NULL DEFAULT 0.8,
                        ADD COLUMN IF NOT EXISTS title_max_lines integer NOT NULL DEFAULT 2,
                        ADD COLUMN IF NOT EXISTS co_authors_max_width double precision NOT NULL DEFAULT 0.8,
                        ADD COLUMN IF NOT EXISTS co_authors_max_lines integer NOT NULL DEFAULT 3;
                    """,
                    reverse_sql="""
                    ALTER TABLE dashboard_attestationtemplate
                        DROP COLUMN IF EXISTS title_max_width,
                        DROP COLUMN IF EXISTS title_max_lines,
                        DROP COLUMN IF EXISTS co_authors_max_width,
                        DROP COLUMN IF EXISTS co_authors_max_lines;
                    """,
                ),
            ],
            state_operations=[
                migrations.AddField(
                    model_name='attestationtemplate',
                    name='title_max_width',
                    field=models.FloatField(default=0.8, verbose_name='Titre - Largeur max (fraction)'),
                ),
                migrations.AddField(
                    model_name='attestationtemplate',
                    name='title_max_lines',
                    field=models.PositiveIntegerField(default=2, verbose_name='Titre - Lignes max'),
                ),
                migrations.AddField(
                    model_name='attestationtemplate',
                    name='co_authors_max_width',
                    field=models.FloatField(default=0.8, verbose_name='Co-auteurs - Largeur max (fraction)'),
                ),
                migrations.AddField(
                    model_name='attestationtemplate',
                    name='co_authors_max_lines',
                    field=models.PositiveIntegerField(default=3, verbose_name='Co-auteurs - Lignes max'),
                ),
            ],
        ),
    ]
