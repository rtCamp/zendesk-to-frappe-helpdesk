"""Background job for the parallel ticket load: one id range per job."""

from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import ERROR_COUNTER


def run_range(profile=None, **kwargs):
    """Load one id range, resuming from its own checkpoint.

    Raises if the load logged errors, so that the job fails. *profile* is the path of the coordinating
    run's profile, because a worker process has no --profile option.
    """
    from ..profile import use_profile
    from .migrate import TicketMigration

    if profile:
        use_profile(profile)
    before = ERROR_COUNTER.count
    TicketMigration(skip_setup=True, workers=1, drop_indexes=False, post_load=False, **kwargs).run()
    errors = ERROR_COUNTER.count - before
    if errors:
        raise RuntimeError(
            f"{errors} error(s) logged while loading tickets {kwargs.get('id_from')}..{kwargs.get('id_to')}; "
            "see migration_errors_hd_ticket_*.csv"
        )
