import threading

import pytest
from unittest.mock import MagicMock, patch, Mock

import qdrant_client
from qdrant_client.http import models as qdrant_models
from qdrant_client.http.exceptions import UnexpectedResponse

from memory.common.qdrant import (
    ALL_COLLECTIONS,
    ensure_collection_exists,
    initialize_collections,
    upsert_vectors,
    delete_points,
    batch_ids,
    search_vectors_batch,
    thread_qdrant_client,
)
from memory.common import settings


@pytest.fixture
def mock_qdrant_client():
    with patch.object(
        qdrant_client, "QdrantClient", return_value=MagicMock()
    ) as mock_client:
        yield mock_client


KEYWORD = qdrant_models.PayloadSchemaType.KEYWORD
INTEGER = qdrant_models.PayloadSchemaType.INTEGER
# Every non-admin vector search filters on these.
ACCESS_INDEXES = {"project_id": INTEGER, "sensitivity": KEYWORD, "creator_id": INTEGER}


def indexed_fields(client):
    return {
        call.kwargs["field_name"]: call.kwargs["field_schema"]
        for call in client.create_payload_index.call_args_list
    }


def test_ensure_collection_exists_existing(mock_qdrant_client):
    mock_qdrant_client.get_collection.return_value = {}
    assert not ensure_collection_exists(mock_qdrant_client, "test_collection", 128)

    mock_qdrant_client.get_collection.assert_called_once_with("test_collection")
    mock_qdrant_client.create_collection.assert_not_called()


def test_ensure_collection_exists_new(mock_qdrant_client):
    mock_qdrant_client.get_collection.side_effect = UnexpectedResponse(
        status_code=404,
        reason_phrase="asd",
        content=b"asd",
        headers=None,  # pyright: ignore[reportArgumentType]
    )

    assert ensure_collection_exists(mock_qdrant_client, "test_collection", 128)

    mock_qdrant_client.get_collection.assert_called_once_with("test_collection")
    mock_qdrant_client.create_collection.assert_called_once()
    assert indexed_fields(mock_qdrant_client) == {
        "tags": KEYWORD,
        "people": INTEGER,
        "sender_email": KEYWORD,
        "recipient_emails": KEYWORD,
        "folder": KEYWORD,
        "email_account_id": INTEGER,
        "beeper_chat_id": INTEGER,
        "source_id": INTEGER,
        **ACCESS_INDEXES,
    }


def test_initialize_collections(mock_qdrant_client):
    initialize_collections(mock_qdrant_client)

    assert mock_qdrant_client.get_collection.call_count == len(ALL_COLLECTIONS)
    # Existing collections pick up indexes added after they were created.
    assert ACCESS_INDEXES.items() <= indexed_fields(mock_qdrant_client).items()


def test_upsert_vectors(mock_qdrant_client):
    ids = ["1", "2"]
    vectors = [[0.1, 0.2], [0.3, 0.4]]
    payloads = [{"tag": "test1"}, {"tag": "test2"}]

    upsert_vectors(mock_qdrant_client, "test_collection", ids, vectors, payloads)

    mock_qdrant_client.upsert.assert_called_once()
    args, kwargs = mock_qdrant_client.upsert.call_args
    assert kwargs["collection_name"] == "test_collection"
    assert len(kwargs["points"]) == 2

    # Check points were created correctly
    points = kwargs["points"]
    assert points[0].id == "1"
    assert points[0].vector == [0.1, 0.2]
    assert points[0].payload == {"tag": "test1"}
    assert points[1].id == "2"
    assert points[1].vector == [0.3, 0.4]
    assert points[1].payload == {"tag": "test2"}


def test_delete_vectors(mock_qdrant_client):
    ids = ["1", "2"]

    delete_points(mock_qdrant_client, "test_collection", ids)

    mock_qdrant_client.delete.assert_called_once()
    args, kwargs = mock_qdrant_client.delete.call_args

    assert kwargs["collection_name"] == "test_collection"
    assert isinstance(kwargs["points_selector"], qdrant_models.PointIdsList)
    assert kwargs["points_selector"].points == ids


def test_batch_ids(mock_qdrant_client):
    mock_qdrant_client.scroll.side_effect = [
        ([Mock(id="1"), Mock(id="2")], "3"),
        ([Mock(id="3"), Mock(id="4")], None),
    ]

    assert list(batch_ids(mock_qdrant_client, "test_collection")) == [
        ["1", "2"],
        ["3", "4"],
    ]


HIDDEN = {"key": "sensitivity", "match": {"value": "hidden"}}
PROJECT_ACCESS = {"should": [{"key": "project_id", "match": {"value": 3}}]}


@pytest.mark.parametrize(
    "filter_params, expected_filter",
    [
        (None, None),
        ({"must_not": [HIDDEN]}, qdrant_models.Filter.model_validate({"must_not": [HIDDEN]})),
        (
            {"must": [PROJECT_ACCESS], "must_not": [HIDDEN]},
            qdrant_models.Filter.model_validate({"must": [PROJECT_ACCESS], "must_not": [HIDDEN]}),
        ),
    ],
)
def test_search_vectors_batch_sends_one_filtered_request_without_payloads(
    filter_params, expected_filter
):
    client = MagicMock()
    client.search_batch.return_value = [[], []]

    result = search_vectors_batch(
        client, "text", [[0.1, 0.2], [0.3, 0.4]], filter_params=filter_params, limit=7
    )

    client.search_batch.assert_called_once()
    requests = client.search_batch.call_args.kwargs["requests"]
    assert [(r.vector, r.limit, r.with_payload, r.filter) for r in requests] == [
        ([0.1, 0.2], 7, False, expected_filter),
        ([0.3, 0.4], 7, False, expected_filter),
    ]
    assert result == [[], []]


def test_thread_qdrant_client_uses_the_search_timeout(mock_qdrant_client):
    clients = []
    worker = threading.Thread(target=lambda: clients.append(thread_qdrant_client()))
    worker.start()
    worker.join()

    assert clients
    assert mock_qdrant_client.call_args.kwargs["timeout"] == settings.QDRANT_SEARCH_TIMEOUT
