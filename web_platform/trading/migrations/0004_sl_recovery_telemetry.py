from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("trading", "0003_livesession_created_at_livesession_error_message_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="backtesttrade",
            name="sl_recovery_resets",
            field=models.IntegerField(
                default=0,
                help_text="Number of times the stop-loss recovery window reset before this trade exited",
            ),
        ),
        migrations.AddField(
            model_name="backtesttrade",
            name="sl_recovery_events",
            field=models.JSONField(
                blank=True,
                default=list,
                help_text="Per-breach observation events: [{time, price, stop_price, reset_no, ...}]",
            ),
        ),
        migrations.AddField(
            model_name="livetrade",
            name="sl_recovery_resets",
            field=models.IntegerField(
                default=0,
                help_text="Number of times the stop-loss recovery window reset before this trade exited",
            ),
        ),
        migrations.AddField(
            model_name="livetrade",
            name="sl_recovery_events",
            field=models.JSONField(
                blank=True,
                default=list,
                help_text="Per-breach observation events: [{time, price, stop_price, reset_no, ...}]",
            ),
        ),
    ]
