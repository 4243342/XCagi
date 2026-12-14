from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from modstore_server import employee_cron_registration_ledger as ledger
from modstore_server import workflow_scheduler_merged as scheduler_module


class RegistrationRefreshTests(TestCase):
    def test_only_live_scheduled_callbacks_are_confirmed(self):
        now = datetime.now(UTC)
        future = now + timedelta(hours=2)
        runner = Mock()
        jobs = {
            "live": SimpleNamespace(func=runner, next_run_time=future),
            "paused": SimpleNamespace(func=runner, next_run_time=None),
            "late": SimpleNamespace(func=runner, next_run_time=now - timedelta(hours=1)),
            "replaced": SimpleNamespace(func=Mock(), next_run_time=future),
        }
        assignments = {key: (key, runner) for key in [*jobs, "missing"]}
        scheduler = SimpleNamespace(running=True, get_job=jobs.get)
        facade = SimpleNamespace(_scheduler=scheduler)
        with (
            patch.object(scheduler_module, "_facade", return_value=facade),
            patch.object(ledger, "record_employee_cron_registration") as record,
        ):
            scheduler_module._refresh_employee_registrations(scheduler, assignments)
            record.assert_called_once_with("live", status="success")
            runner.assert_not_called()
            record.reset_mock()
            scheduler.running = False
            scheduler_module._refresh_employee_registrations(scheduler, assignments)
            scheduler.running = True
            facade._scheduler = None
            scheduler_module._refresh_employee_registrations(scheduler, assignments)
            record.assert_not_called()
