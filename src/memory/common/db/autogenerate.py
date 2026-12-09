"""What alembic autogenerate compares between the models and the database."""

# Managed by Celery.
EXCLUDED_TABLES = {
    "celery_taskmeta",
    "celery_tasksetmeta",
    # Converted by 20261213_time_events; kept until their drop is released.
    "scheduled_tasks",
    "task_executions",
}


def include_object(object, name, type_, reflected, compare_to) -> bool:
    return not (type_ == "table" and name in EXCLUDED_TABLES)
