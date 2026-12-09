import importlib.util
from datetime import datetime, timezone
from pathlib import Path
from sqlalchemy.orm import Session
from unittest.mock import MagicMock, patch
from typing import cast
import pytest
from PIL import Image
from memory.common import settings, chunker, extract, summarizer
from memory.common.content_processing import process_content_item
from memory.common.db.connection import make_session
from memory.common.db.models.source_item import (
    Chunk,
    SourceItem,
    add_pics,
    capped_chunks,
    chunk_mixed,
    clean_filename,
    handle_duplicate_sha256,
    image_filenames,
)
from memory.common.db.models.source_items import (
    BlogPost,
    CalendarEvent,
    EmailAttachment,
    GithubIssue,
    GithubItem,
    GithubPR,
    GoogleDoc,
    MailMessage,
    Meeting,
    Task,
)
from memory.common.db.models.sources import (
    ArticleFeed,
    CalendarAccount,
    EmailAccount,
    GithubAccount,
    GithubRepo,
    GoogleAccount,
    GoogleFolder,
    Person,
    Project,
    TranscriptAccount,
)
from memory.common.db.models.users import HumanUser
from tests.conftest import unique_sha256

MIGRATION_PATH = (
    Path(__file__).parents[5]
    / "db/migrations/versions/20261028_source_item_creators.py"
)
migration_spec = importlib.util.spec_from_file_location(
    "source_item_creators_migration", MIGRATION_PATH
)
assert migration_spec and migration_spec.loader
creators_migration = importlib.util.module_from_spec(migration_spec)
migration_spec.loader.exec_module(creators_migration)


@pytest.fixture
def default_chunk_size():
    chunk_length = chunker.DEFAULT_CHUNK_TOKENS
    real_chunker = chunker.chunk_text

    def chunk_text(text: str, max_tokens: int = 0):
        return real_chunker(text, max_tokens=chunk_length)

    def set_size(new_size: int):
        nonlocal chunk_length
        chunk_length = new_size

    with patch.object(chunker, "chunk_text", chunk_text):
        yield set_size


@pytest.mark.parametrize(
    "input_filename,expected",
    [
        ("normal_file.txt", "normal_file_txt"),
        ("file with spaces.pdf", "file_with_spaces_pdf"),
        ("file-with-dashes.doc", "file_with_dashes_doc"),
        ("file@#$%^&*()+={}[]|\\:;\"'<>,.?/~`", "file"),
        ("___multiple___underscores___", "multiple___underscores"),
        ("", ""),
        ("123", "123"),
        ("file.with.multiple.dots.txt", "file_with_multiple_dots_txt"),
    ],
)
def test_clean_filename(input_filename, expected):
    assert clean_filename(input_filename) == expected


def test_image_filenames_with_existing_filenames(tmp_path):
    """Test image_filenames when images already have filenames"""
    chunk_id = "test_chunk_123"

    # Create actual test images and load them from files (which sets filename)
    image1_path = tmp_path / "existing1.png"
    image2_path = tmp_path / "existing2.jpg"

    # Create and save images first
    img1 = Image.new("RGB", (1, 1), color="red")
    img1.save(image1_path)
    img2 = Image.new("RGB", (1, 1), color="blue")
    img2.save(image2_path)

    # Load images from files (this sets the filename attribute)
    image1 = Image.open(image1_path)
    image2 = Image.open(image2_path)

    images = [image1, image2]
    result = image_filenames(chunk_id, images)

    assert result == [str(image1_path), str(image2_path)]


@pytest.mark.parametrize(
    "mode, image_format",
    [("RGBA", "PNG"), ("RGB", "JPEG"), ("P", "GIF"), ("RGB", None), ("L", "TIFF")],
)
def test_image_filenames_saves_webp(mode, image_format):
    image = Image.new(mode, (10, 10))
    image.format = image_format

    [path] = image_filenames("chunk", [image])

    assert path == str(settings.CHUNK_STORAGE_DIR / "chunk_0.webp")
    assert Image.open(path).format == "WEBP"


@pytest.mark.parametrize(
    "size, expected",
    [
        ((1000, 1000), (1000, 1000)),
        ((4000, 1000), (2828, 707)),
        ((200, 20000), (141, 14100)),
        ((30000, 30), (16000, 16)),
        ((1, 40000), (1, 16383)),
        ((40000, 1), (16383, 1)),
    ],
)
def test_image_filenames_caps_to_voyage_and_webp_limits(size, expected):
    image = Image.new("RGB", size)

    [path] = image_filenames("chunk", [image])

    assert Image.open(path).size == expected
    assert image.size == expected


def test_image_filenames_saves_shrunk_copy_of_large_stored_image(tmp_path):
    original = tmp_path / "big.png"
    Image.new("RGB", (4000, 1000)).save(original)
    image = Image.open(original)

    first = image_filenames("chunk", [image])
    second = image_filenames("other", [image])

    assert first == second == [str(settings.CHUNK_STORAGE_DIR / "chunk_0.webp")]
    assert Image.open(original).size == (4000, 1000)


def test_add_pics():
    """Test add_pics function with mock-like behavior"""
    chunk = "This is a test chunk with image1.png content"

    image1 = Image.new("RGB", (1, 1), color="red")
    object.__setattr__(image1, "filename", "image1.png")

    image2 = Image.new("RGB", (1, 1), color="blue")
    object.__setattr__(image2, "filename", "image2.jpg")

    ignored_image = Image.new("RGB", (1, 1), color="blue")

    images = [image1, image2, ignored_image]
    result = add_pics(chunk, images)

    # Should include the chunk and only images whose filename is in the chunk
    assert result == [chunk, image1]


def test_chunk_data_property_content_only():
    """Test Chunk.data property when only content is set"""
    source = SourceItem(sha256=b"test123", content="test", modality="text")
    chunk = Chunk(source=source, content="Test content", embedding_model="test-model")

    result = chunk.data
    assert result == ["Test content"]


@pytest.mark.parametrize("suffix", ["png", "PNG", "JPEG", "jpeg", "GIF", "webp"])
def test_chunk_data_reads_images_whatever_the_suffix_case(tmp_path, suffix):
    image_file = tmp_path / f"chunk_0.{suffix}"
    Image.new("RGB", (1, 1)).save(image_file, format="PNG")
    source = SourceItem(sha256=b"test123", content="test", modality="text")
    chunk = Chunk(source=source, file_paths=[str(image_file)], embedding_model="m")

    [image] = chunk.data

    assert isinstance(image, Image.Image)


def test_chunk_data_property_with_files(tmp_path):
    """Test Chunk.data property when file_paths are set"""
    # Create test files
    text_file = tmp_path / "test.txt"
    text_file.write_text("Text file content")

    bin_file = tmp_path / "test.bin"
    bin_file.write_bytes(b"Binary content")

    image_file = tmp_path / "test.png"
    # Create a simple 1x1 pixel PNG
    img = Image.new("RGB", (1, 1), color="red")
    img.save(image_file)

    source = SourceItem(sha256=b"test123", content="test", modality="text")
    chunk = Chunk(
        source=source,
        file_paths=[
            str(text_file),
            str(bin_file),
            str(image_file),
            "/missing/file.png",
        ],
        embedding_model="test-model",
    )

    result = chunk.data
    assert len(result) == 3
    assert result[0] == "Text file content"
    assert result[1] == b"Binary content"
    assert isinstance(result[2], Image.Image)


@pytest.mark.parametrize(
    "chunk_length, expected",
    (
        (
            100000,
            [
                [
                    "Lorem ipsum dolor sit amet, consectetur adipiscing elit. Sed do eiusmod tempor incididunt ut labore et dolore magna aliqua. Ut enim ad minim veniam, quis nostrud exercitation ullamco laboris nisi ut aliquip ex ea commodo consequat. Duis aute irure dolor in reprehenderit in voluptate velit esse cillum dolore eu fugiat nulla pariatur. Excepteur sint occaecat cupidatat non proident, sunt in culpa qui officia deserunt mollit anim id est laborum."
                ]
            ],
        ),
        (
            10,
            [
                ["Lorem ipsum dolor sit amet, consectetur"],
                ["adipiscing elit."],
                ["Sed do eiusmod tempor incididunt ut labore"],
                ["et dolore magna aliqua."],
                ["Ut enim ad minim veniam, quis nostrud"],
                ["exercitation ullamco laboris nisi ut"],
                ["aliquip ex ea commodo consequat."],
                ["Duis aute irure dolor in reprehenderit in"],
                ["voluptate velit esse cillum dolore eu"],
                ["fugiat nulla pariatur."],
                ["Excepteur sint occaecat cupidatat non"],
                ["proident, sunt in culpa qui officia"],
                ["deserunt mollit anim id est laborum."],
            ],
        ),
        (
            20,
            [
                ["Lorem ipsum dolor sit amet, consectetur adipiscing elit."],
                ["Sed do eiusmod tempor incididunt ut labore et dolore magna aliqua."],
                [
                    "Ut enim ad minim veniam, quis nostrud exercitation ullamco laboris nisi ut aliquip"
                ],
                ["ex ea commodo consequat."],
                [
                    "Duis aute irure dolor in reprehenderit in voluptate velit esse cillum dolore eu"
                ],
                ["fugiat nulla pariatur."],
                [
                    "Excepteur sint occaecat cupidatat non proident, sunt in culpa qui officia deserunt"
                ],
                ["mollit anim id est laborum."],
            ],
        ),
    ),
)
def test_source_item_chunk_contents_text(chunk_length, expected, default_chunk_size):
    """Test SourceItem._chunk_contents for text content"""
    source = SourceItem(
        sha256=b"test123",
        content="Lorem ipsum dolor sit amet, consectetur adipiscing elit. Sed do eiusmod tempor incididunt ut labore et dolore magna aliqua. Ut enim ad minim veniam, quis nostrud exercitation ullamco laboris nisi ut aliquip ex ea commodo consequat. Duis aute irure dolor in reprehenderit in voluptate velit esse cillum dolore eu fugiat nulla pariatur. Excepteur sint occaecat cupidatat non proident, sunt in culpa qui officia deserunt mollit anim id est laborum.",
        modality="text",
    )

    default_chunk_size(chunk_length)
    assert source._chunk_contents() == [
        extract.DataChunk(data=e, modality="text") for e in expected
    ]


def test_source_item_chunk_contents_image(tmp_path):
    """Test SourceItem._chunk_contents for image content"""
    image_file = tmp_path / "test.png"
    img = Image.new("RGB", (10, 10), color="red")
    img.save(image_file)

    source = SourceItem(
        sha256=b"test123",
        filename=str(image_file),
        modality="image",
        mime_type="image/png",
    )

    result = source._chunk_contents()

    assert len(result) == 1
    assert len(result[0].data) == 1
    assert isinstance(result[0].data[0], Image.Image)


def test_source_item_chunk_contents_mixed(tmp_path):
    """Test SourceItem._chunk_contents for image content"""
    image_file = tmp_path / "test.png"
    img = Image.new("RGB", (10, 10), color="red")
    img.save(image_file)

    source = SourceItem(
        sha256=b"test123",
        content="Bla bla",
        filename=str(image_file),
        modality="image",
        mime_type="image/png",
    )

    result = source._chunk_contents()

    assert len(result) == 2
    assert result[0].data[0] == "Bla bla"
    assert isinstance(result[1].data[0], Image.Image)


@pytest.mark.parametrize(
    "texts, expected_content",
    (
        ([], None),
        (["", "     \n ", "    "], None),
        (["Hello"], "Hello"),
        (["Hello", "World"], "Hello\n\nWorld"),
        (["Hello", "World", ""], "Hello\n\nWorld"),
        (["Hello", "World", "", ""], "Hello\n\nWorld"),
        (["Hello", "World", "", "", ""], "Hello\n\nWorld"),
        (["Hello", "World", "", "", "", ""], "Hello\n\nWorld"),
        (["Hello", "World", "", "", "", "", "bla"], "Hello\n\nWorld\n\nbla"),
    ),
)
def test_source_item_make_chunk(tmp_path, texts, expected_content):
    """Test SourceItem.make_chunk method"""
    source = SourceItem(
        sha256=b"test123",
        content="test",
        modality="text",
        tags=["tag1"],
        size=1024,
    )
    # Initialize people relationship for testing outside of database session
    source.people = []
    # Create actual image
    image_file = tmp_path / "test.png"
    img = Image.new("RGB", (1, 1), color="red")
    img.save(image_file)
    # Use object.__setattr__ to set filename
    object.__setattr__(img, "filename", str(image_file))

    data = [*texts, img]
    metadata = {"extra": "data"}

    chunk = source.make_chunk(extract.DataChunk(data=data), metadata)

    assert chunk.id is not None
    assert chunk.source == source
    assert cast(str, chunk.content) == expected_content
    assert cast(list[str], chunk.file_paths) == [str(image_file)]
    # embedding_model may be None if there's no text and images don't have multimodal support
    if expected_content:
        assert chunk.embedding_model is not None

    # Check that metadata is merged correctly
    expected_payload = {
        "source_id": source.id,
        "tags": {"tag1"},
        "extra": "data",
        "size": 1024,
        "people": [],
        "project_id": None,
        "sensitivity": "basic",  # Default when not explicitly set
        "creator_id": None,
    }
    assert chunk.item_metadata == expected_payload


@pytest.mark.parametrize(
    "metadata, is_summary",
    [({"type": "summary", "tags": ["t"]}, True), ({"type": "page"}, False), ({}, False)],
)
def test_make_chunk_marks_summary_chunks(metadata, is_summary):
    source = SourceItem(sha256=b"test123", content="test", modality="text", tags=[])
    source.people = []

    chunk = source.make_chunk(extract.DataChunk(data=["text"], metadata=metadata))

    assert chunk.is_summary is is_summary


def test_source_item_as_payload():
    source = SourceItem(
        id=123,
        sha256=b"test123",
        content="test",
        modality="text",
        tags=["tag1", "tag2"],
        size=1024,
    )
    # Initialize people relationship (empty list) for testing outside of database session
    source.people = []

    payload = source.as_payload()
    assert payload == {
        "source_id": 123,
        "tags": ["tag1", "tag2"],
        "size": 1024,
        "people": [],
        "project_id": None,
        "sensitivity": "basic",  # Default when not explicitly set
        "creator_id": None,
    }


@pytest.mark.parametrize(
    "content,filename",
    [
        ("Test content", None),
        (None, "test.txt"),
        ("Test content", "test.txt"),
        (None, None),
    ],
)
def test_source_item_display_contents(content, filename):
    """Test SourceItem.display_contents property"""
    source = SourceItem(
        sha256=b"test123",
        content=content,
        filename=filename,
        modality="text",
        mime_type="text/plain",
        size=123,
        tags=["bla", "ble"],
    )
    source.people = []
    assert source.display_contents == {
        "content": content,
        "filename": filename,
        "mime_type": "text/plain",
        "size": 123,
        "tags": ["bla", "ble"],
        "people": [],
        "project_id": None,
        "sensitivity": "basic",  # Default when not explicitly set
        "creator_id": None,
    }


@pytest.mark.parametrize(
    "field, value, stale",
    [
        ("sensitivity", "basic", False),
        ("sensitivity", "internal", True),
        ("project_id", None, False),
        ("creator_id", None, False),
    ],
)
def test_assigning_access_control_marks_the_payload_stale_only_on_change(
    db_session: Session, field, value, stale
):
    item = SourceItem(sha256=unique_sha256(), content="x", modality="email")
    db_session.add(item)
    db_session.commit()  # expires the attributes, so the old value is unloaded

    setattr(item, field, value)

    assert item.access_payload_stale is stale


@pytest.mark.parametrize("change", ["append", "remove", "assign"])
def test_changing_people_marks_the_payload_stale(db_session: Session, change):
    alice, bob = Person(identifier="alice-s", display_name="Alice"), Person(identifier="bob-s", display_name="Bob")
    item = SourceItem(sha256=unique_sha256(), content="x", modality="email", people=[alice])
    db_session.add_all([item, bob])
    db_session.commit()
    item.access_payload_stale = False
    db_session.commit()

    {
        "append": lambda: item.people.append(bob),
        "remove": lambda: item.people.remove(alice),
        "assign": lambda: setattr(item, "people", [bob]),
    }[change]()

    assert item.access_payload_stale is True


@pytest.mark.parametrize("meanwhile, stale", [("basic", False), ("internal", True)])
def test_embed_stored_leaves_the_payload_stale_if_access_moved_meanwhile(
    db_session: Session, meanwhile, stale
):
    item = SourceItem(sha256=unique_sha256(), content="x", modality="email", sensitivity="basic")
    db_session.add(item)
    db_session.commit()
    payload = dict(item.as_payload())
    with make_session() as other:
        other.get_one(SourceItem, item.id).sensitivity = meanwhile
        other.commit()

    item.embed_stored(payload)
    db_session.commit()

    db_session.refresh(item)
    assert (item.sensitivity, item.access_payload_stale) == (meanwhile, stale)


def test_unique_source_items_same_commit(db_session: Session):
    source_item1 = SourceItem(sha256=b"1234567890", content="test1", modality="email")
    source_item2 = SourceItem(sha256=b"1234567890", content="test2", modality="email")
    source_item3 = SourceItem(sha256=b"1234567891", content="test3", modality="email")
    db_session.add(source_item1)
    db_session.add(source_item2)
    db_session.add(source_item3)
    db_session.commit()

    assert db_session.query(SourceItem.sha256, SourceItem.content).order_by(SourceItem.sha256).all() == [
        (b"1234567890", "test1"),
        (b"1234567891", "test3"),
    ]


def test_unique_source_items_previous_commit(db_session: Session):
    db_session.add_all(
        [
            SourceItem(sha256=b"1234567890", content="test1", modality="email"),
            SourceItem(sha256=b"1234567891", content="test2", modality="email"),
            SourceItem(sha256=b"1234567892", content="test3", modality="email"),
        ]
    )
    db_session.commit()

    db_session.add_all(
        [
            SourceItem(sha256=b"1234567890", content="test4", modality="email"),
            SourceItem(sha256=b"1234567893", content="test5", modality="email"),
            SourceItem(sha256=b"1234567894", content="test6", modality="email"),
        ]
    )
    db_session.commit()

    assert db_session.query(SourceItem.sha256, SourceItem.content).order_by(SourceItem.sha256).all() == [
        (b"1234567890", "test1"),
        (b"1234567891", "test2"),
        (b"1234567892", "test3"),
        (b"1234567893", "test5"),
        (b"1234567894", "test6"),
    ]


def test_source_item_chunk_contents_empty_content():
    """Test SourceItem._chunk_contents with empty content"""
    source = SourceItem(sha256=b"test123", content=None, modality="text")

    assert source._chunk_contents() == []


def test_source_item_chunk_contents_no_mime_type(tmp_path):
    """Test SourceItem._chunk_contents with filename but no mime_type"""
    image_file = tmp_path / "test.png"
    img = Image.new("RGB", (10, 10), color="red")
    img.save(image_file)

    source = SourceItem(
        sha256=b"test123", filename=str(image_file), modality="image", mime_type=None
    )

    assert source._chunk_contents() == []


@pytest.mark.parametrize(
    "content,file_paths,description",
    [
        ("Test content", None, "content is set"),
        (None, ["test.txt"], "file_paths is set"),
    ],
)
def test_chunk_constraint_validation(
    db_session: Session, content, file_paths, description
):
    """Test that Chunk enforces the constraint that either file_paths or content must be set"""
    source = SourceItem(sha256=b"test123", content="test", modality="text")
    db_session.add(source)
    db_session.commit()

    chunk = Chunk(
        source=source,
        content=content,
        file_paths=file_paths,
        embedding_model="test-model",
    )
    db_session.add(chunk)
    db_session.commit()
    assert chunk.id is not None


def test_subclass_deletion_cascades_to_source_item(db_session: Session):
    mail_message = MailMessage(
        sha256=b"test_email_cascade",
        content="test email content",
        message_id="<cascade_test@example.com>",
        subject="Cascade Test",
        sender="sender@example.com",
        recipients=["recipient@example.com"],
        folder="INBOX",
    )
    db_session.add(mail_message)
    db_session.commit()

    source_item_id = mail_message.id
    mail_message_id = mail_message.id

    # Verify both records exist
    assert db_session.query(SourceItem).filter_by(id=source_item_id).first() is not None
    assert (
        db_session.query(MailMessage).filter_by(id=mail_message_id).first() is not None
    )

    # Delete the MailMessage subclass
    db_session.delete(mail_message)
    db_session.commit()

    # Verify both the MailMessage and SourceItem records are deleted
    assert db_session.query(MailMessage).filter_by(id=mail_message_id).first() is None
    assert db_session.query(SourceItem).filter_by(id=source_item_id).first() is None


def test_subclass_deletion_cascades_from_source_item(db_session: Session):
    mail_message = MailMessage(
        sha256=b"test_email_cascade",
        content="test email content",
        message_id="<cascade_test@example.com>",
        subject="Cascade Test",
        sender="sender@example.com",
        recipients=["recipient@example.com"],
        folder="INBOX",
    )
    db_session.add(mail_message)
    db_session.commit()

    source_item_id = mail_message.id
    mail_message_id = mail_message.id

    # Verify both records exist
    source_item = db_session.get(SourceItem, source_item_id)
    assert source_item
    assert db_session.get(MailMessage, mail_message_id)

    # Delete the MailMessage subclass
    db_session.delete(source_item)
    db_session.commit()

    # Verify both the MailMessage and SourceItem records are deleted
    assert db_session.query(MailMessage).filter_by(id=mail_message_id).first() is None
    assert db_session.query(SourceItem).filter_by(id=source_item_id).first() is None


@pytest.mark.parametrize(
    "content,image_paths,expected_chunks",
    [
        ("", [], 0),  # Empty content returns empty list
        ("   \n  ", [], 0),  # Whitespace-only content returns empty list
        ("Short content", [], 1),  # Short content returns just full_text chunk
        ("A" * 10, [], 1),  # Very short content returns just full_text chunk
    ],
)
def test_chunk_mixed_basic_cases(tmp_path, content, image_paths, expected_chunks):
    """Test chunk_mixed function with basic cases"""
    # Create test images if needed
    actual_image_paths = []
    for i, _ in enumerate(image_paths):
        image_file = tmp_path / f"test{i}.png"
        img = Image.new("RGB", (1, 1), color="red")
        img.save(image_file)
        actual_image_paths.append(image_file.name)

    # Mock settings.FILE_STORAGE_DIR to point to tmp_path
    with patch.object(settings, "FILE_STORAGE_DIR", tmp_path):
        result = chunk_mixed(content, actual_image_paths)

    assert len(result) == expected_chunks


def test_chunk_mixed_with_images(tmp_path):
    """Test chunk_mixed function with images"""
    # Create test images
    image1 = tmp_path / "image1.png"
    image2 = tmp_path / "image2.jpg"
    Image.new("RGB", (1, 1), color="red").save(image1)
    Image.new("RGB", (1, 1), color="blue").save(image2)

    content = "This content mentions image1.png and image2.jpg"
    image_paths = [image1.name, image2.name]

    with patch.object(settings, "FILE_STORAGE_DIR", tmp_path):
        result = chunk_mixed(content, image_paths)

    assert len(result) >= 1
    # First chunk should contain the full text and images
    assert content.strip() in result[0].data
    assert len([d for d in result[0].data if isinstance(d, Image.Image)]) == 2


def test_chunk_mixed_embeds_the_text_of_a_post_whose_image_file_is_gone(tmp_path):
    Image.new("RGB", (1, 1), color="red").save(tmp_path / "kept.png")

    with patch.object(settings, "FILE_STORAGE_DIR", tmp_path):
        result = chunk_mixed("Post text", ["kept.png", "gone.png"])

    assert [type(d).__name__ for d in result[0].data] == ["str", "PngImageFile"]


@pytest.mark.parametrize("words", [10, 600, 819])
def test_chunk_mixed_content_within_two_chunks_is_only_tagged(words):
    content = "word " * words
    prompts = []

    def fn(prompt):
        prompts.append(prompt)
        return {"summary": None, "tags": ["t"]}

    with summarizer.summarising(fn):
        result = chunk_mixed(content, [])

    assert [(c.data, c.metadata) for c in result] == [([content.strip()], {"tags": ["t"]})]
    assert "Text to summarize" not in prompts[0]


@pytest.mark.parametrize("words", [821, 3000])
def test_chunk_mixed_long_content_is_chunked_and_summarised(words):
    content = "word " * words
    with summarizer.summarising(lambda prompt: {"summary": "s", "tags": ["t"]}):
        result = chunk_mixed(content, [])

    assert [c.data for c in result] == [
        [content.strip()],
        *[[c] for c in chunker.chunk_text(content)],
        ["s"],
    ]
    assert {frozenset(c.metadata["tags"]) for c in result} == {frozenset({"t"})}
    assert [c.metadata.get("type") for c in result] == [None] * (len(result) - 1) + ["summary"]


@pytest.mark.parametrize(
    "sha256_values,expected_committed",
    [
        ([b"unique1", b"unique2", b"unique3"], 3),  # All unique
        ([b"duplicate", b"duplicate", b"unique"], 2),  # One duplicate pair
        ([b"same", b"same", b"same"], 1),  # All duplicates
        ([b"dup1", b"dup1", b"dup2", b"dup2"], 2),  # Two duplicate pairs
    ],
)
def test_handle_duplicate_sha256_behavior(
    db_session: Session, sha256_values, expected_committed
):
    """Test that handle_duplicate_sha256 event listener prevents duplicate sha256 values"""
    # Create SourceItems with the given sha256 values
    items = []
    for i, sha256 in enumerate(sha256_values):
        item = SourceItem(sha256=sha256, content=f"test content {i}", modality="text")
        items.append(item)
        db_session.add(item)

    # Commit should trigger the event listener
    db_session.commit()

    # Query how many items were actually committed
    committed_count = db_session.query(SourceItem).count()
    assert committed_count == expected_committed

    # Verify all sha256 values in database are unique
    sha256_in_db = [row[0] for row in db_session.query(SourceItem.sha256).all()]
    assert len(sha256_in_db) == len(set(sha256_in_db))  # All unique


def test_handle_duplicate_sha256_with_existing_data(db_session: Session):
    """Test duplicate handling when items already exist in database"""
    # Add initial items
    existing_item = SourceItem(sha256=b"existing", content="original", modality="text")
    db_session.add(existing_item)
    db_session.commit()

    # Try to add new items with same and different sha256
    new_items = [
        SourceItem(
            sha256=b"existing", content="duplicate", modality="text"
        ),  # Should be rejected
        SourceItem(
            sha256=b"new_unique", content="new content", modality="text"
        ),  # Should be kept
    ]
    for item in new_items:
        db_session.add(item)

    db_session.commit()

    # Should have 2 items total (original + new unique)
    assert db_session.query(SourceItem).count() == 2

    # Original content should be preserved
    existing_in_db = db_session.query(SourceItem).filter_by(sha256=b"existing").first()
    assert existing_in_db is not None
    assert str(existing_in_db.content) == "original"  # Original should be preserved


def test_handle_duplicate_sha256_records_expunged_in_session_info(db_session: Session):
    """Regression: callers need a way to see what got silently expunged so
    bulk-ingest counters and post-flush ``.id`` access can branch correctly.
    The listener writes the dropped objects to ``session.info['expunged_dupes']``.
    """
    # Pre-existing row in the DB
    pre = SourceItem(sha256=b"pre-existing", content="seed", modality="text")
    db_session.add(pre)
    db_session.commit()

    # Two new items: one collides with the DB row, one is intra-batch dup,
    # one is unique.
    db_collision = SourceItem(
        sha256=b"pre-existing", content="dup of db row", modality="text"
    )
    intra_a = SourceItem(sha256=b"intra-batch", content="first", modality="text")
    intra_b = SourceItem(sha256=b"intra-batch", content="second", modality="text")
    unique = SourceItem(sha256=b"fresh", content="new", modality="text")
    for it in (db_collision, intra_a, intra_b, unique):
        db_session.add(it)
    db_session.commit()

    expunged = db_session.info.get("expunged_dupes", [])

    # Two were dropped (db_collision + intra_b); intra_a and unique persisted.
    expunged_ids = {id(obj) for obj in expunged}
    assert id(db_collision) in expunged_ids
    assert id(intra_b) in expunged_ids
    assert id(intra_a) not in expunged_ids
    assert id(unique) not in expunged_ids
    assert len(expunged) == 2

    # And only the right rows committed.
    sha_in_db = {row[0] for row in db_session.query(SourceItem.sha256).all()}
    assert sha_in_db == {b"pre-existing", b"intra-batch", b"fresh"}


def test_handle_duplicate_sha256_clears_expunged_when_no_new_items(db_session: Session):
    """Successive flushes with no SourceItems should not surface a stale
    ``expunged_dupes`` list from a previous flush.

    Note: SQLAlchemy short-circuits ``flush()`` when nothing is pending and
    does NOT fire ``before_flush`` in that case. To exercise the listener's
    reset path we must include at least one non-SourceItem pending change
    on the second flush.
    """
    # Flush 1: produce an expunge so session.info has a non-empty list
    db_session.add(SourceItem(sha256=b"x", content="a", modality="text"))
    db_session.add(SourceItem(sha256=b"x", content="b", modality="text"))
    db_session.flush()
    assert db_session.info.get("expunged_dupes")  # non-empty

    # Flush 2: no new SourceItems but at least one other pending change
    # so SQLAlchemy actually invokes before_flush — list must be reset.
    db_session.add(Person(identifier="some-person", display_name="Some Person"))
    db_session.flush()
    assert db_session.info.get("expunged_dupes") == []


# ====== resolve_access_control independent-resolution regression ======


# Build a non-ORM stand-in for the algorithm: SourceItem.resolve_access_control
# walks self.get_data_source_chain() and picks project_id and sensitivity
# independently. We test the algorithm itself by binding the unbound
# SourceItem.resolve_access_control method to a plain attribute container,
# bypassing SQLAlchemy's ORM descriptors. The behaviour we care about
# (chain walking + independent field resolution) is in the BASE class —
# subclasses just provide the chain.


class _FakeMessage:
    """Plain Python stand-in for a SourceItem subclass with hierarchical sources.

    Has the same surface that resolve_access_control reads (project_id,
    sensitivity, project_id_inherited, sensitivity_inherited,
    default_project_id, default_sensitivity, get_data_source_chain).
    """

    default_project_id: int | None = None
    default_sensitivity: str = "basic"

    def __init__(
        self,
        project_id,
        sensitivity,
        chain,
        project_id_inherited=None,
        sensitivity_inherited=None,
        creator_id=None,
    ):
        self.project_id = project_id
        self.sensitivity = sensitivity
        self.creator_id = creator_id
        self._chain = chain
        # A value supplied to the constructor models an explicit override
        # (inherited=False) by default; pass *_inherited=True explicitly to
        # model a value the row merely *inherited* on a previous run.
        self.project_id_inherited = (
            project_id is None
            if project_id_inherited is None
            else project_id_inherited
        )
        self.sensitivity_inherited = (
            not sensitivity
            if sensitivity_inherited is None
            else sensitivity_inherited
        )

    def get_data_source_chain(self):
        return self._chain

    # Bind the real methods off SourceItem so we test the actual algorithm,
    # not a hand-rolled clone.
    def resolve_access_control(self):
        return SourceItem.resolve_access_control(self)  # pyright: ignore[reportArgumentType]

    def resolve_creator_id(self):
        return SourceItem.resolve_creator_id(self)  # pyright: ignore[reportArgumentType]

    def apply_inherited_access_control(self):
        return SourceItem.apply_inherited_access_control(self)  # pyright: ignore[reportArgumentType]


class _FakeSource:
    def __init__(self, project_id, sensitivity, content_owner_id=None):
        self.project_id = project_id
        self.sensitivity = sensitivity
        self.content_owner_id = content_owner_id


@pytest.mark.parametrize(
    "item_project,item_sensitivity,chain_specs,expected",
    [
        # Channel sets sensitivity but not project_id; workspace supplies project.
        # Pre-fix: channel was dropped from consideration because the older
        # get_data_source returned workspace whenever channel.project_id was
        # None — so the channel's sensitivity override was lost. Post-fix:
        # the chain walk picks each field independently.
        (
            None,
            None,
            [(None, "confidential"), (10, "basic")],
            (10, "confidential"),
        ),
        # Channel has both → channel wins for both fields.
        (
            None,
            None,
            [(99, "confidential"), (10, "basic")],
            (99, "confidential"),
        ),
        # Channel has neither → workspace supplies both.
        (None, None, [(None, None), (10, "basic")], (10, "basic")),
        # Item-level sensitivity wins over chain regardless.
        (
            None,
            "internal",
            [(None, "confidential"), (10, "basic")],
            (10, "internal"),
        ),
        # Item-level project_id wins over chain regardless.
        (
            42,
            None,
            [(None, "confidential"), (10, "basic")],
            (42, "confidential"),
        ),
        # Empty chain → class defaults (None / "basic").
        (None, None, [], (None, "basic")),
    ],
)
def test_resolve_access_control_walks_chain_independently(
    item_project, item_sensitivity, chain_specs, expected
):
    chain = [_FakeSource(p, s) for p, s in chain_specs]
    msg = _FakeMessage(item_project, item_sensitivity, chain)
    assert msg.resolve_access_control() == expected


def test_resolve_access_control_skips_chain_entries_without_either_field():
    """Chain entries with both project_id=None and sensitivity=None are
    transparent to the walk — the algorithm continues to the next entry."""
    chain = [
        _FakeSource(None, None),  # Empty entry — should be skipped
        _FakeSource(7, "internal"),  # This one supplies both
    ]
    msg = _FakeMessage(None, None, chain)
    assert msg.resolve_access_control() == (7, "internal")


def test_resolve_access_control_field_resolution_uses_first_non_empty():
    """Each field stops at the first non-empty source independently. So a
    chain of [(None, 'X'), (P, 'Y')] gives (P, 'X') — the second source's
    sensitivity is ignored because the first already supplied one."""
    chain = [_FakeSource(None, "X"), _FakeSource(99, "Y")]
    msg = _FakeMessage(None, None, chain)
    assert msg.resolve_access_control() == (99, "X")


# ====== resolve_access_control inherited vs explicit ======


def test_resolve_access_control_reresolves_inherited_value():
    """A stored value with *_inherited=True is NOT treated as the item's own
    — it is re-resolved from the chain, so a source that moved to a new
    project propagates instead of the stale value sticking."""
    chain = [_FakeSource(10, "internal")]
    msg = _FakeMessage(
        project_id=42,
        sensitivity="confidential",
        chain=chain,
        project_id_inherited=True,
        sensitivity_inherited=True,
    )
    # Stored (42, confidential) is ignored; chain wins.
    assert msg.resolve_access_control() == (10, "internal")


def test_resolve_access_control_keeps_explicit_override():
    """A stored value with *_inherited=False is an explicit override and
    short-circuits resolution even when the chain disagrees."""
    chain = [_FakeSource(10, "internal")]
    msg = _FakeMessage(
        project_id=42,
        sensitivity="confidential",
        chain=chain,
        project_id_inherited=False,
        sensitivity_inherited=False,
    )
    assert msg.resolve_access_control() == (42, "confidential")


def test_resolve_access_control_mixed_inherited_and_explicit():
    """The two fields are independent: an explicit project_id can coexist
    with an inherited sensitivity that re-resolves from the chain."""
    chain = [_FakeSource(10, "internal")]
    msg = _FakeMessage(
        project_id=42,
        sensitivity="confidential",
        chain=chain,
        project_id_inherited=False,  # explicit — kept
        sensitivity_inherited=True,  # inherited — re-resolved
    )
    assert msg.resolve_access_control() == (42, "internal")


# ====== apply_inherited_access_control ======


def test_apply_inherited_access_control_persists_resolved_values():
    """For an inherited row, apply_* writes the chain-resolved values back
    onto the row and keeps the *_inherited flags True."""
    chain = [_FakeSource(10, "internal")]
    msg = _FakeMessage(None, None, chain)  # both inherited

    effective = msg.apply_inherited_access_control()

    assert effective == (10, "internal")
    assert msg.project_id == 10
    assert msg.sensitivity == "internal"
    assert msg.project_id_inherited is True
    assert msg.sensitivity_inherited is True


def test_apply_inherited_access_control_reresolves_stale_inherited_value():
    """A previously-resolved inherited value is overwritten when the chain
    changes (source moved between projects)."""
    chain = [_FakeSource(99, "confidential")]
    msg = _FakeMessage(
        project_id=10,
        sensitivity="internal",
        chain=chain,
        project_id_inherited=True,
        sensitivity_inherited=True,
    )

    effective = msg.apply_inherited_access_control()

    assert effective == (99, "confidential")
    assert msg.project_id == 99
    assert msg.sensitivity == "confidential"


def test_apply_inherited_access_control_leaves_explicit_override_untouched():
    """An explicit override (*_inherited=False) is never overwritten, even
    when the chain resolves to something else."""
    chain = [_FakeSource(10, "internal")]
    msg = _FakeMessage(
        project_id=42,
        sensitivity="confidential",
        chain=chain,
        project_id_inherited=False,
        sensitivity_inherited=False,
    )

    effective = msg.apply_inherited_access_control()

    # Returned values reflect what is in effect on the row (the explicit ones).
    assert effective == (42, "confidential")
    assert msg.project_id == 42
    assert msg.sensitivity == "confidential"
    assert msg.project_id_inherited is False
    assert msg.sensitivity_inherited is False


@pytest.mark.parametrize(
    "item_creator,chain_owners,expected",
    [
        (None, [None, 7], 7),
        (None, [5, 7], 5),
        (3, [7], 3),
        (None, [None], None),
        (None, [], None),
    ],
)
def test_resolve_creator_id_prefers_item_then_chain(
    item_creator, chain_owners, expected
):
    chain = [_FakeSource(None, None, owner) for owner in chain_owners]
    msg = _FakeMessage(None, None, chain, creator_id=item_creator)
    assert msg.resolve_creator_id() == expected


@pytest.mark.parametrize(
    "item_creator,chain_owner,expected",
    [
        (None, 7, 7),
        (3, 7, 3),
    ],
)
def test_apply_inherited_access_control_fills_missing_creator(
    item_creator, chain_owner, expected
):
    msg = _FakeMessage(
        None, None, [_FakeSource(10, "internal", chain_owner)], creator_id=item_creator
    )

    msg.apply_inherited_access_control()

    assert msg.creator_id == expected


def test_handle_duplicate_sha256_skips_db_query_when_all_items_have_no_sha256():
    """Pure-unit regression: previously the dead ``if not new_items: return``
    after the loop never short-circuited because ``new_items`` is computed
    pre-loop and never modified, so we always issued
    ``SourceItem.sha256.in_({})`` against the DB even when no item had a
    sha256. The fix tests ``items`` (the dict populated by the loop)
    instead, so all-None batches skip the DB query.
    """
    fake_session = MagicMock()
    fake_session.info = {}
    # Two items with no sha256 — items dict will stay empty.
    item_a = SourceItem(sha256=None, content="a", modality="text")
    item_b = SourceItem(sha256=None, content="b", modality="text")
    fake_session.new = [item_a, item_b]

    handle_duplicate_sha256(fake_session, None, None)

    # The DB query MUST NOT have been issued.
    fake_session.query.assert_not_called()
    # Empty list because nothing was expunged.
    assert fake_session.info["expunged_dupes"] == []


# ====== inherited-flag columns: set-listener + flush round-trip ======


def test_inherited_flags_default_true_after_flush(db_session: Session):
    """A row created without an explicit project_id / sensitivity persists
    with both *_inherited flags True."""
    item = SourceItem(sha256=b"inh" + bytes(29), modality="text", content="x")
    db_session.add(item)
    db_session.commit()
    db_session.refresh(item)

    assert item.project_id_inherited is True
    assert item.sensitivity_inherited is True


def test_explicit_project_id_marks_flag_false(db_session: Session):
    """Assigning project_id flips project_id_inherited to False, and the
    flag survives a commit / reload."""
    project = Project(title="P", state="open")
    db_session.add(project)
    db_session.flush()

    item = SourceItem(
        sha256=b"exp" + bytes(29),
        modality="text",
        content="x",
        project_id=project.id,
    )
    assert item.project_id_inherited is False  # listener fired on the kwarg

    db_session.add(item)
    db_session.commit()
    db_session.expire(item)

    assert item.project_id_inherited is False
    assert item.sensitivity_inherited is True  # sensitivity never touched


def test_explicit_sensitivity_marks_flag_false(db_session: Session):
    """Assigning sensitivity flips only sensitivity_inherited to False."""
    item = SourceItem(sha256=b"sen" + bytes(29), modality="text", content="x")
    item.sensitivity = "confidential"

    # Explicit assignment fires the set-listener immediately, so this flag
    # flips in-memory before any flush. project_id was never assigned, so it
    # keeps the column default (True) which materializes at flush — checked
    # after commit below.
    assert item.sensitivity_inherited is False

    db_session.add(item)
    db_session.commit()
    db_session.expire(item)

    assert item.sensitivity_inherited is False
    assert item.project_id_inherited is True


def test_loading_inherited_row_does_not_mark_it_explicit(db_session: Session):
    """Reloading an inherited row from the DB must not fire the set-listener
    — population during a load is not an explicit assignment."""
    item = SourceItem(sha256=b"load" + bytes(28), modality="text", content="x")
    db_session.add(item)
    db_session.commit()
    item_id = item.id

    # Drop it from the identity map and re-query from the database.
    db_session.expunge(item)
    reloaded = db_session.get(SourceItem, item_id)

    assert reloaded is not None
    assert reloaded.project_id_inherited is True
    assert reloaded.sensitivity_inherited is True


def test_apply_inherited_access_control_public_default_subclass(db_session: Session):
    """A subclass with default_sensitivity='public' (BlogPost) is created as
    an ordinary inherited row — NOT flagged as an explicit override — and
    apply_inherited_access_control resolves it to the class default."""
    post = BlogPost(
        sha256=b"blogpost" + bytes(24),
        modality="blog",
        url="https://example.com/post",
        title="Post",
        content="body",
    )
    db_session.add(post)
    db_session.commit()
    db_session.refresh(post)

    # Ingestion never set sensitivity, so the row is inherited, not explicit
    # — this is the case the migration backfill must not mis-flag.
    assert post.sensitivity_inherited is True
    assert post.project_id_inherited is True

    effective = post.apply_inherited_access_control()

    # No data-source chain -> falls through to the class default "public".
    assert effective == (None, "public")
    assert post.sensitivity == "public"
    assert post.sensitivity_inherited is True


# ====== creator inheritance from data-source owners (real models) ======


def make_user(db_session: Session, label: str) -> HumanUser:
    user = HumanUser(
        name=label,
        email=f"{label}-{unique_sha256().hex()[:8]}@example.com",
        password_hash="x",
    )
    db_session.add(user)
    db_session.flush()
    return user


def make_email_account(db_session: Session, owner: HumanUser) -> EmailAccount:
    account = EmailAccount(
        name="Owned",
        email_address=f"{owner.id}@example.com",
        imap_server="imap.example.com",
        imap_port=993,
        username="u",
        password="pw",
        use_ssl=True,
        folders=["INBOX"],
        tags=[],
        active=True,
        user_id=owner.id,
    )
    db_session.add(account)
    return account


def make_transcript_account(db_session: Session, owner: HumanUser) -> TranscriptAccount:
    account = TranscriptAccount(user_id=owner.id, name="FF", provider="fireflies")
    account.api_key = "k"
    db_session.add(account)
    return account


def mail_message(db_session: Session, owner: HumanUser):
    return MailMessage(
        sha256=unique_sha256("mail"),
        email_account=make_email_account(db_session, owner),
    )


def email_attachment(db_session: Session, owner: HumanUser):
    return EmailAttachment(
        sha256=unique_sha256("att"),
        modality="doc",
        mail_message=mail_message(db_session, owner),
    )


def github_item(db_session: Session, owner: HumanUser):
    account = GithubAccount(user_id=owner.id, name="gh", auth_type="pat", active=True)
    repo = GithubRepo(account=account, owner="org", name="repo")
    db_session.add(repo)
    db_session.flush()
    return GithubItem(
        sha256=unique_sha256("gh"),
        modality="github",
        kind="issue",
        repo_path="org/repo",
        repo_id=repo.id,
    )


def google_doc(db_session: Session, owner: HumanUser):
    account = GoogleAccount(
        user_id=owner.id, name="g", email=f"{owner.id}@gmail.example.com"
    )
    folder = GoogleFolder(account=account, folder_id="f1", folder_name="Folder")
    return GoogleDoc(
        sha256=unique_sha256("gdoc"),
        modality="doc",
        google_file_id=f"file-{owner.id}",
        title="Doc",
        folder=folder,
    )


def calendar_event(db_session: Session, owner: HumanUser):
    account = CalendarAccount(
        name="Cal", calendar_type="caldav", user_id=owner.id, active=True
    )
    return CalendarEvent(
        sha256=unique_sha256("cal"),
        event_title="Standup",
        start_time=datetime(2026, 1, 1, tzinfo=timezone.utc),
        calendar_account=account,
    )


def meeting(db_session: Session, owner: HumanUser):
    return Meeting(
        sha256=unique_sha256("meeting"),
        transcript_account=make_transcript_account(db_session, owner),
    )


def meeting_task(db_session: Session, owner: HumanUser):
    return Task(
        sha256=unique_sha256("task"),
        task_title="Follow up",
        source_item=meeting(db_session, owner),
    )


def blog_post(db_session: Session, owner: HumanUser):
    feed = ArticleFeed(user_id=owner.id, url=f"https://feed.example.com/{owner.id}")
    return BlogPost(sha256=unique_sha256("blog"), modality="blog", feed=feed)


def test_github_items_load_as_the_type_of_their_kind(db_session: Session):
    db_session.add_all(
        [
            cls(sha256=unique_sha256(kind), modality="github", kind=kind, repo_path="o/r")
            for cls, kind in [(GithubPR, "pr"), (GithubIssue, "issue"), (GithubItem, "comment")]
        ]
    )
    db_session.commit()
    db_session.expunge_all()

    loaded = db_session.query(GithubItem).order_by(GithubItem.id).all()

    assert [(type(i), i.type, i.kind) for i in loaded] == [
        (GithubPR, "github_pr", "pr"),
        (GithubIssue, "github_issue", "issue"),
        (GithubItem, "github_item", "comment"),
    ]
    assert [i.kind for i in db_session.query(GithubPR)] == ["pr"]
    assert [i.kind for i in db_session.query(GithubIssue)] == ["issue"]


SOURCE_OWNED_ITEMS = [
    mail_message,
    email_attachment,
    github_item,
    google_doc,
    calendar_event,
    meeting,
    meeting_task,
    blog_post,
]


@pytest.mark.parametrize("make_item", SOURCE_OWNED_ITEMS)
def test_process_content_item_inherits_source_owner(
    db_session: Session, qdrant, make_item
):
    owner = make_user(db_session, "owner")
    item = make_item(db_session, owner)

    process_content_item(item, db_session)
    db_session.expire(item)

    assert item.creator_id == owner.id


@pytest.mark.parametrize("make_item", SOURCE_OWNED_ITEMS)
def test_creator_backfill_migration_fills_source_owner(
    db_session: Session, make_item
):
    owner = make_user(db_session, "owner")
    item = make_item(db_session, owner)
    db_session.add(item)
    db_session.commit()

    creators_migration.backfill(db_session.connection(), batch_size=1)
    db_session.expire(item)

    assert item.creator_id == owner.id


@pytest.mark.parametrize("make_item", SOURCE_OWNED_ITEMS)
def test_apply_inherited_access_control_keeps_explicit_creator(
    db_session: Session, make_item
):
    owner = make_user(db_session, "owner")
    uploader = make_user(db_session, "uploader")
    item = make_item(db_session, owner)
    item.creator_id = uploader.id
    db_session.add(item)
    db_session.commit()

    item.apply_inherited_access_control()

    assert item.creator_id == uploader.id


def test_meeting_inherits_transcript_account_access_control(db_session: Session):
    owner = make_user(db_session, "owner")
    project = Project(title="Meetings", state="open")
    db_session.add(project)
    db_session.flush()
    account = make_transcript_account(db_session, owner)
    account.project_id = project.id
    account.sensitivity = "internal"
    item = Meeting(sha256=unique_sha256("meeting"), transcript_account=account)
    task = Task(sha256=unique_sha256("task"), task_title="Do it", source_item=item)
    db_session.add_all([item, task])
    db_session.commit()

    assert item.apply_inherited_access_control() == (project.id, "internal")
    assert task.apply_inherited_access_control() == (project.id, "internal")


def text_chunk(text: str) -> extract.DataChunk:
    return extract.DataChunk(data=[text], modality="text")


@pytest.mark.parametrize(
    "limit, expected",
    [
        (10, ["0", "1", "2", "3", "4", "sum"]),
        (6, ["0", "1", "2", "3", "4", "sum"]),
        (5, ["0", "1", "2", "3", "sum"]),
        (4, ["0", "1", "2", "sum"]),
        (1, ["sum"]),
        (0, ["sum"]),
    ],
)
def test_capped_chunks_keeps_the_head_and_the_summary(monkeypatch, limit, expected):
    monkeypatch.setattr(settings, "MAX_EMBEDDED_CHUNKS_PER_ITEM", limit)
    chunks = [text_chunk(str(i)) for i in range(5)] + [extract.summary_chunk("sum", [], {}, "text")]

    assert [c.data[0] for c in capped_chunks(1, chunks)] == expected


def test_data_chunks_of_a_long_email_are_capped(monkeypatch):
    monkeypatch.setattr(settings, "MAX_EMBEDDED_CHUNKS_PER_ITEM", 3)
    monkeypatch.setattr(chunker, "DEFAULT_CHUNK_TOKENS", 20)
    words = " ".join(f"word{i}" for i in range(2000))
    mail = MailMessage(
        sha256=b"long", message_id="<long@example.com>", subject="s", sender="a@example.com",
        content=f"From: a@example.com\nSubject: s\n\n{words}",
    )

    chunks = mail.data_chunks()

    assert len(chunks) == 3
    assert "word0 " in (chunks[0].content or "")
