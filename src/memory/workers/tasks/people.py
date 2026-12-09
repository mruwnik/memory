"""
Celery tasks for tracking people.
"""

import json
import logging

from memory.common.db.connection import make_session
from memory.common.db.models import Person, PersonTidbit
from memory.common.celery_app import (
    app,
    SYNC_PERSON_TIDBIT,
)
from memory.common.content_processing import (
    check_content_exists,
    create_content_hash,
    create_task_result,
    process_content_item,
)
from memory.common.jobs import tracked_task

logger = logging.getLogger(__name__)


@app.task(name=SYNC_PERSON_TIDBIT)
@tracked_task
def sync_person_tidbit(
    person_id: int,
    content: str,
    tidbit_type: str = "note",
    tags: list[str] | None = None,
    project_id: int | None = None,
    sensitivity: str = "basic",
    creator_id: int | None = None,
):
    """
    Create a tidbit of information about a person.

    Tidbits are searchable pieces of information with access control.

    Args:
        person_id: ID of the person this tidbit is about
        content: The information to record
        tidbit_type: Type of tidbit (note, preference, fact, etc.)
        tags: Categorization tags
        project_id: Project ID for access control (None = creator-only)
        sensitivity: Sensitivity level
        creator_id: ID of user creating this tidbit
    """
    logger.info(f"Creating tidbit for person: {person_id}")

    with make_session() as session:
        # Verify person exists
        person = session.get(Person, person_id)
        if not person:
            logger.warning(f"Person not found: {person_id}")
            return {"status": "not_found", "person_id": person_id}

        # Owner and placement are part of the key: another user's tidbit, or the same
        # text in another project or sensitivity, is a tidbit of its own.
        sha256 = create_content_hash(
            json.dumps(
                ["person_tidbit", person_id, creator_id, project_id, sensitivity, tidbit_type, content]
            )
        )
        legacy = check_content_exists(
            session,
            PersonTidbit,
            sha256=create_content_hash(f"person_tidbit:{person.identifier}:{tidbit_type}:{content}"),
        )
        if legacy is not None and (legacy.creator_id, legacy.project_id, legacy.sensitivity) == (
            creator_id,
            project_id,
            sensitivity,
        ):
            return create_task_result(
                legacy, "already_exists", person_id=person_id, person_identifier=person.identifier
            )

        tidbit = PersonTidbit(
            person_id=person_id,
            creator_id=creator_id,
            tidbit_type=tidbit_type,
            modality="person_tidbit",
            mime_type="text/plain",
            sha256=sha256,
            size=len(content),
            content=content,
            tags=tags or [],
            project_id=project_id,
            sensitivity=sensitivity,
        )

        result = process_content_item(tidbit, session)
        result["person_id"] = person_id
        result["person_identifier"] = person.identifier

    return result
