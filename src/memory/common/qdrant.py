import logging
import threading
from typing import Any, cast, Generator, Sequence

import qdrant_client
from qdrant_client.http import models as qdrant_models
from qdrant_client.http.exceptions import UnexpectedResponse, ApiException
from memory.common import settings
from memory.common.collections import ALL_COLLECTIONS, Collection, DistanceType, Vector

logger = logging.getLogger(__name__)


# Payload fields that need an index for exact-match filtering, beyond the
# always-present "tags"/"people". sender_email/recipient_emails are derived
# (bare addresses parsed from the raw headers) in MailMessage.as_payload();
# "folder" is the mail folder; "email_account_id" is the ingesting account.
# All are mail-only but indexed on every collection for uniformity, the same way
# tags/people are. An unindexed payload key may silently match nothing in
# Qdrant, so every key a FilterSpec (or special filter) routes to Qdrant with an
# exact-match op must be listed here with its schema.
EXTRA_PAYLOAD_INDEXES: dict[str, "qdrant_models.PayloadSchemaType"] = {
    "sender_email": qdrant_models.PayloadSchemaType.KEYWORD,
    "recipient_emails": qdrant_models.PayloadSchemaType.KEYWORD,
    "folder": qdrant_models.PayloadSchemaType.KEYWORD,
    "email_account_id": qdrant_models.PayloadSchemaType.INTEGER,
    # The network and chat filters resolve to Beeper chat ids
    "beeper_chat_id": qdrant_models.PayloadSchemaType.INTEGER,
    # Date-restricted searches filter on long source_id lists
    "source_id": qdrant_models.PayloadSchemaType.INTEGER,
    # Every non-admin search filters on these (build_access_qdrant_filter)
    "project_id": qdrant_models.PayloadSchemaType.INTEGER,
    "sensitivity": qdrant_models.PayloadSchemaType.KEYWORD,
    "creator_id": qdrant_models.PayloadSchemaType.INTEGER,
}


def ensure_payload_indexes(
    client: qdrant_client.QdrantClient, collection_name: str
) -> None:
    """Create the EXTRA_PAYLOAD_INDEXES payload indexes if absent.

    ``create_payload_index`` is idempotent for an unchanged field schema, so
    this is safe to call on every startup; it brings existing collections up to
    date without recreating them.
    """
    for field_name, field_schema in EXTRA_PAYLOAD_INDEXES.items():
        try:
            client.create_payload_index(
                collection_name=collection_name,
                field_name=field_name,
                field_schema=field_schema,
            )
        except (UnexpectedResponse, ApiException) as e:
            logger.warning(
                f"Could not create payload index {field_name} on "
                f"{collection_name}: {e}"
            )


def get_qdrant_client(timeout: int = settings.QDRANT_TIMEOUT) -> qdrant_client.QdrantClient:
    """Create and return a Qdrant client using environment configuration."""
    logger.debug(
        f"Connecting to Qdrant at {settings.QDRANT_HOST}:{settings.QDRANT_PORT}"
    )

    return qdrant_client.QdrantClient(
        host=settings.QDRANT_HOST,
        port=settings.QDRANT_PORT,
        grpc_port=settings.QDRANT_GRPC_PORT or 6334,
        prefer_grpc=settings.QDRANT_PREFER_GRPC,
        api_key=settings.QDRANT_API_KEY,
        timeout=timeout,
    )


thread_clients = threading.local()


def thread_qdrant_client() -> qdrant_client.QdrantClient:
    """A long-lived search client owned by the calling thread.

    Never share a sync QdrantClient between threads: under concurrent searches
    its connection pool can close a socket another thread is using
    (``[Errno 9] Bad file descriptor``, or a hang until the read timeout).
    """
    client = getattr(thread_clients, "client", None)
    if client is None:
        client = thread_clients.client = get_qdrant_client(settings.QDRANT_SEARCH_TIMEOUT)
    return client


def ensure_collection_exists(
    client: qdrant_client.QdrantClient,
    collection_name: str,
    dimension: int,
    distance: DistanceType = "Cosine",
    on_disk: bool = True,
    shards: int = 1,
) -> bool:
    """
    Ensure a collection exists with the specified parameters.

    Args:
        client: Qdrant client
        collection_name: Name of the collection
        dimension: Vector dimension
        distance: Distance metric (Cosine, Dot, Euclidean)
        on_disk: Whether to store vectors on disk
        shards: Number of shards for the collection

    Returns:
        True if the collection was created, False if it already existed
    """
    try:
        client.get_collection(collection_name)
        logger.debug(f"Collection {collection_name} already exists")
        return False
    except (UnexpectedResponse, ValueError):
        logger.info(f"Creating collection {collection_name} with dimension {dimension}")
        client.create_collection(
            collection_name=collection_name,
            vectors_config=qdrant_models.VectorParams(
                size=dimension,
                distance=cast(qdrant_models.Distance, distance),
            ),
            on_disk_payload=on_disk,
            shard_number=shards,
        )

        # Create common payload indexes
        client.create_payload_index(
            collection_name=collection_name,
            field_name="tags",
            field_schema=qdrant_models.PayloadSchemaType.KEYWORD,
        )
        # Index for person-based search filtering. The 'people' field in chunk
        # metadata contains Person IDs associated with the content (e.g., email
        # senders/recipients, meeting attendees). This enables queries like
        # "show content involving person X". Items without people get an empty
        # list and are returned for all person-filtered queries (no restriction).
        client.create_payload_index(
            collection_name=collection_name,
            field_name="people",
            field_schema=qdrant_models.PayloadSchemaType.INTEGER,
        )
        ensure_payload_indexes(client, collection_name)

        return True


def initialize_collections(
    client: qdrant_client.QdrantClient,
    collections: dict[str, Collection] | None = None,
) -> None:
    """
    Initialize all required collections in Qdrant.

    Args:
        client: Qdrant client
        collections: Dictionary mapping collection names to their parameters.
                    If None, defaults to the DEFAULT_COLLECTIONS.
    """
    if collections is None:
        collections = ALL_COLLECTIONS

    logger.info("Initializing collections:")
    for name, params in collections.items():
        logger.info(f" - {name}")
        created = ensure_collection_exists(
            client,
            collection_name=name,
            dimension=params["dimension"],
            distance=params.get("distance", "Cosine"),
            on_disk=params.get("on_disk", True),
            shards=params.get("shards", 1),
        )
        # Bring already-existing collections (created=False) up to date with
        # indexes added after their creation; new collections already have them.
        if not created:
            ensure_payload_indexes(client, name)


def setup_qdrant() -> qdrant_client.QdrantClient:
    """Get a Qdrant client and initialize collections.

    Returns:
        Configured Qdrant client
    """
    client = get_qdrant_client()
    initialize_collections(client)
    return client


def upsert_vectors(
    client: qdrant_client.QdrantClient,
    collection_name: str,
    ids: list[str],
    vectors: list[Vector],
    payloads: list[dict[str, Any]] | None = None,
) -> None:
    """Upsert vectors into a collection.

    Args:
        client: Qdrant client
        collection_name: Name of the collection
        ids: List of vector IDs (as strings)
        vectors: List of vectors
        payloads: List of payloads, one per vector
    """
    if payloads is None:
        payloads = [{} for _ in ids]

    points = [
        qdrant_models.PointStruct(
            id=str(id_val),  # Convert UUID to string if needed
            vector=vector,
            payload=payload,
        )
        for id_val, vector, payload in zip(ids, vectors, payloads)
    ]

    client.upsert(
        collection_name=collection_name,
        points=points,  # pyright: ignore[reportArgumentType]
    )

    logger.debug(f"Upserted {len(ids)} vectors into {collection_name}")


def search_vectors_batch(
    client: qdrant_client.QdrantClient,
    collection_name: str,
    query_vectors: Sequence[Vector],
    filter_params: dict | None = None,
    limit: int = 10,
) -> list[list[qdrant_models.ScoredPoint]]:
    """Search one collection with several query vectors in a single request.

    Returns one result list per query vector, without payloads: search only
    needs ids and scores, and payloads dominate the response size.
    """
    filter_obj = qdrant_models.Filter(**filter_params) if filter_params else None
    return client.search_batch(
        collection_name=collection_name,
        requests=[
            qdrant_models.SearchRequest(
                vector=vector, filter=filter_obj, limit=limit, with_payload=False
            )
            for vector in query_vectors
        ],
    )


def delete_points(
    client: qdrant_client.QdrantClient,
    collection_name: str,
    ids: list[str],
) -> None:
    """
    Delete points from a collection.

    Args:
        client: Qdrant client
        collection_name: Name of the collection
        ids: List of vector IDs to delete
    """
    try:
        client.delete(
            collection_name=collection_name,
            points_selector=qdrant_models.PointIdsList(
                points=ids,  # pyright: ignore[reportArgumentType]
            ),
        )

        logger.debug(f"Deleted {len(ids)} vectors from {collection_name}")
    except (ApiException, UnexpectedResponse) as e:
        logger.exception(f"Error deleting points from {collection_name}")
        raise IOError(f"Error deleting points from {collection_name}: {e}")


def get_collection_sizes(client: qdrant_client.QdrantClient) -> dict[str, int]:
    """Get the size of each collection."""
    collections = [i.name for i in client.get_collections().collections]
    return {
        collection_name: client.count(collection_name).count
        for collection_name in collections
    }


def batch_ids(
    client: qdrant_client.QdrantClient, collection_name: str, batch_size: int = 1000
) -> Generator[list[str], None, None]:
    """Iterate over all IDs in a collection."""
    offset = None
    while resp := client.scroll(
        collection_name=collection_name,
        with_vectors=False,
        offset=offset,
        limit=batch_size,
    ):
        points, offset = resp
        yield [cast(str, point.id) for point in points]

        if not offset:
            return


def find_missing_points(
    client: qdrant_client.QdrantClient, collection_name: str, ids: Sequence[str]
) -> set[str]:
    found = client.retrieve(
        collection_name, ids=ids, with_payload=False, with_vectors=False
    )
    return set(ids) - {str(r.id) for r in found}


def set_payload(
    client: qdrant_client.QdrantClient,
    collection_name: str,
    point_id: str,
    payload: dict[str, Any],
) -> None:
    """Set payload for a single point without modifying its vector.

    Args:
        client: Qdrant client
        collection_name: Name of the collection
        point_id: Vector ID (as string)
        payload: New payload to set
    """
    set_payloads(client, collection_name, [point_id], payload)


def set_payloads(
    client: qdrant_client.QdrantClient,
    collection_name: str,
    point_ids: list[str],
    payload: dict[str, Any],
) -> None:
    """Set the same payload keys on many points in one request, vectors untouched."""
    client.set_payload(
        collection_name=collection_name,
        payload=payload,
        points=qdrant_models.PointIdsList(points=cast(list[qdrant_models.ExtendedPointId], point_ids)),
    )
    logger.debug("Set payload for %d points in %s", len(point_ids), collection_name)


def get_payloads(
    client: qdrant_client.QdrantClient, collection_name: str, ids: list[str]
) -> dict[str, dict[str, Any]]:
    """Retrieve payloads for multiple points.

    Args:
        client: Qdrant client
        collection_name: Name of the collection
        ids: List of vector IDs (as strings)

    Returns:
        Dictionary mapping point IDs to their payloads
    """
    points = client.retrieve(
        collection_name=collection_name, ids=ids, with_payload=True, with_vectors=False
    )

    return {str(point.id): point.payload or {} for point in points}
