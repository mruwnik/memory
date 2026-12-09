"""
Tests for photo processing tasks.
"""

import hashlib
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from PIL import Image
from PIL.ExifTags import IFD

from memory.common import settings
from memory.common.db.models import PendingJob, Photo
from memory.workers.tasks import photo


# Test extract_exif_data


@patch("memory.workers.tasks.photo.open_image")
def test_extract_exif_successfully(mock_open):
    mock_img = MagicMock()
    mock_img._getexif.return_value = {
        271: "Canon",  # Make
        272: "Canon EOS 5D",  # Model
        306: "2023:01:15 14:30:45",  # DateTime
    }
    mock_open.return_value.__enter__.return_value = mock_img

    result = photo.extract_exif_data(Path("/test/photo.jpg"))

    assert "Make" in result
    assert "Model" in result
    assert "DateTime" in result


@patch("memory.workers.tasks.photo.open_image")
def test_extract_exif_returns_empty_dict_when_no_exif(mock_open):
    mock_img = MagicMock()
    mock_img._getexif.return_value = None
    mock_open.return_value.__enter__.return_value = mock_img

    result = photo.extract_exif_data(Path("/test/photo.jpg"))

    assert result == {}


@patch("memory.workers.tasks.photo.open_image")
def test_extract_exif_handles_image_open_error(mock_open):
    mock_open.side_effect = IOError("Cannot open image")

    result = photo.extract_exif_data(Path("/test/photo.jpg"))

    assert result == {}


@patch("memory.workers.tasks.photo.open_image")
def test_extract_exif_handles_extraction_error(mock_open):
    mock_img = MagicMock()
    mock_img._getexif.side_effect = AttributeError("No EXIF")
    mock_open.return_value.__enter__.return_value = mock_img

    result = photo.extract_exif_data(Path("/test/photo.jpg"))

    assert result == {}


# Test parse_exif_datetime


@pytest.mark.parametrize(
    "field_name",
    ["DateTimeOriginal", "DateTime", "DateTimeDigitized"],
)
def test_parse_exif_datetime_from_field(field_name):
    exif_data = {field_name: "2023:01:15 14:30:45"}
    result = photo.parse_exif_datetime(exif_data, "UTC")

    assert result == datetime(2023, 1, 15, 14, 30, 45, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    "exif_data, zone, taken_at_utc",
    [
        # The camera's own offset wins over the owner's zone.
        ({"DateTimeOriginal": "2026:01:01 23:30:00", "OffsetTimeOriginal": "+10:00"}, "America/New_York", (1, 13, 30)),
        # No offset: the wall clock is the owner's (Sydney is +11:00 in January).
        ({"DateTimeOriginal": "2026:01:01 23:30:00"}, "Australia/Sydney", (1, 12, 30)),
        ({"DateTimeOriginal": "2026:01:01 23:30:00", "OffsetTimeOriginal": "   :  "}, "Australia/Sydney", (1, 12, 30)),
        ({"DateTimeOriginal": "2026:01:01 23:30:00", "OffsetTimeOriginal": b"+10:00"}, "Australia/Sydney", (1, 12, 30)),
        # Each time has its own offset field.
        ({"DateTime": "2026:01:01 23:30:00", "OffsetTimeOriginal": "+10:00"}, "UTC", (1, 23, 30)),
        ({"DateTime": "2026:01:01 23:30:00", "OffsetTime": "-05:00"}, "UTC", (2, 4, 30)),
    ],
)
def test_parse_exif_datetime_reads_the_wall_clock_in_its_zone(exif_data, zone, taken_at_utc):
    day, hour, minute = taken_at_utc

    assert photo.parse_exif_datetime(exif_data, zone) == datetime(2026, 1, day, hour, minute, tzinfo=timezone.utc)


def test_parse_exif_datetime_prioritizes_original():
    exif_data = {
        "DateTimeOriginal": "2023:01:15 14:30:45",
        "DateTime": "2023:01:16 10:00:00",
        "DateTimeDigitized": "2023:01:17 12:00:00",
    }
    result = photo.parse_exif_datetime(exif_data, "UTC")

    # Should use DateTimeOriginal
    assert result == datetime(2023, 1, 15, 14, 30, 45, tzinfo=timezone.utc)


def test_parse_exif_datetime_falls_back_to_datetime():
    exif_data = {
        "DateTime": "2023:01:16 10:00:00",
        "DateTimeDigitized": "2023:01:17 12:00:00",
    }
    result = photo.parse_exif_datetime(exif_data, "UTC")

    # Should use DateTime when DateTimeOriginal is missing
    assert result == datetime(2023, 1, 16, 10, 0, 0, tzinfo=timezone.utc)


def test_parse_exif_datetime_returns_none_when_no_datetime():
    exif_data = {"Make": "Canon", "Model": "EOS 5D"}
    result = photo.parse_exif_datetime(exif_data, "UTC")

    assert result is None


@pytest.mark.parametrize(
    "invalid_value",
    ["invalid-format", None, "", 12345],
)
def test_parse_exif_datetime_handles_invalid_values(invalid_value):
    exif_data = {"DateTimeOriginal": invalid_value}
    result = photo.parse_exif_datetime(exif_data, "UTC")

    assert result is None


# Test get_camera_info


def test_get_camera_info_returns_make_and_model():
    exif_data = {"Make": "Canon", "Model": "EOS 5D"}
    result = photo.get_camera_info(exif_data)

    assert result == "Canon EOS 5D"


def test_get_camera_info_avoids_duplicate_make():
    # Some cameras include make in model string
    exif_data = {"Make": "Canon", "Model": "Canon EOS 5D"}
    result = photo.get_camera_info(exif_data)

    # Should not duplicate "Canon"
    assert result == "Canon EOS 5D"


def test_get_camera_info_model_only():
    exif_data = {"Model": "iPhone 12 Pro"}
    result = photo.get_camera_info(exif_data)

    assert result == "iPhone 12 Pro"


def test_get_camera_info_make_only():
    exif_data = {"Make": "Canon"}
    result = photo.get_camera_info(exif_data)

    assert result == "Canon"


def test_get_camera_info_returns_none_when_neither_present():
    exif_data = {"DateTime": "2023:01:15 14:30:45"}
    result = photo.get_camera_info(exif_data)

    assert result is None


@pytest.mark.parametrize(
    "make,model,expected",
    [
        ("", "EOS 5D", "EOS 5D"),
        ("Canon", "", "Canon"),
        ("", "", None),
    ],
)
def test_get_camera_info_handles_empty_strings(make, model, expected):
    exif_data = {"Make": make, "Model": model}
    result = photo.get_camera_info(exif_data)

    assert result == expected


# Test get_gps_coordinates


def test_get_gps_coordinates_north_east():
    exif_data = {
        "GPSInfo": {
            2: (40, 45, 30),  # Latitude 40°45'30"
            1: "N",  # North
            4: (73, 59, 15),  # Longitude 73°59'15"
            3: "E",  # East
        }
    }
    lat, lon = photo.get_gps_coordinates(exif_data)

    assert lat == pytest.approx(40.758333, rel=1e-5)
    assert lon == pytest.approx(73.9875, rel=1e-5)


def test_get_gps_coordinates_south_latitude():
    exif_data = {
        "GPSInfo": {
            2: (33, 52, 0),
            1: "S",  # South
            4: (151, 12, 0),
            3: "E",
        }
    }
    lat, lon = photo.get_gps_coordinates(exif_data)

    # South latitude should be negative
    assert lat == pytest.approx(-33.866667, rel=1e-5)
    assert lon == pytest.approx(151.2, rel=1e-5)


def test_get_gps_coordinates_west_longitude():
    exif_data = {
        "GPSInfo": {
            2: (37, 46, 30),
            1: "N",
            4: (122, 25, 10),
            3: "W",  # West
        }
    }
    lat, lon = photo.get_gps_coordinates(exif_data)

    assert lat == pytest.approx(37.775, rel=1e-5)
    # West longitude should be negative
    assert lon == pytest.approx(-122.419444, rel=1e-5)


@pytest.mark.parametrize(
    "exif_data",
    [
        {"Make": "Canon"},  # No GPSInfo
        {"GPSInfo": {}},  # Empty GPSInfo
    ],
)
def test_get_gps_coordinates_returns_none_when_missing(exif_data):
    lat, lon = photo.get_gps_coordinates(exif_data)

    assert lat is None
    assert lon is None


def test_get_gps_coordinates_handles_invalid_format():
    exif_data = {
        "GPSInfo": {
            2: "invalid",  # Not a tuple
            1: "N",
            4: (73, 59, 15),
            3: "E",
        }
    }
    lat, lon = photo.get_gps_coordinates(exif_data)

    assert lat is None
    # Longitude should still work
    assert lon == pytest.approx(73.9875, rel=1e-5)


def test_get_gps_coordinates_missing_latitude():
    exif_data = {
        "GPSInfo": {
            4: (73, 59, 15),
            3: "E",
        }
    }
    lat, lon = photo.get_gps_coordinates(exif_data)

    assert lat is None
    assert lon == pytest.approx(73.9875, rel=1e-5)


def test_get_gps_coordinates_missing_longitude():
    exif_data = {
        "GPSInfo": {
            2: (40, 45, 30),
            1: "N",
        }
    }
    lat, lon = photo.get_gps_coordinates(exif_data)

    assert lat == pytest.approx(40.758333, rel=1e-5)
    assert lon is None


def test_get_gps_coordinates_decimal_seconds():
    exif_data = {
        "GPSInfo": {
            2: (40, 45, 30.5),  # Half second
            1: "N",
            4: (73, 59, 15.25),
            3: "E",
        }
    }
    lat, lon = photo.get_gps_coordinates(exif_data)

    assert lat == pytest.approx(40.758472, rel=1e-5)
    assert lon == pytest.approx(73.987569, rel=1e-5)


# Test prepare_photo_for_reingest


@patch("memory.workers.tasks.photo.clear_item_chunks")
def test_prepare_photo_for_reingest_clears_chunks(mock_clear):
    mock_session = MagicMock()
    mock_photo = MagicMock()
    mock_session.get.return_value = mock_photo

    result = photo.prepare_photo_for_reingest(mock_session, 123)

    assert result is mock_photo
    mock_clear.assert_called_once_with(mock_photo, mock_session)
    mock_session.flush.assert_called_once()


def test_prepare_photo_for_reingest_returns_none_when_not_found():
    mock_session = MagicMock()
    mock_session.get.return_value = None

    result = photo.prepare_photo_for_reingest(mock_session, 999)

    assert result is None


# Test validate_and_parse_photo


@patch("memory.workers.tasks.photo.extract_exif_data")
@patch("memory.workers.tasks.photo.Path")
def test_validate_and_parse_photo_absolute_path(mock_path_class, mock_extract):
    mock_path = MagicMock()
    mock_path.is_absolute.return_value = True
    mock_path.exists.return_value = True
    mock_path.read_bytes.return_value = b"fake image data"
    mock_path_class.return_value = mock_path

    mock_extract.return_value = {"Make": "Canon"}

    result_path, content, exif, sha256 = photo.validate_and_parse_photo("/absolute/path/photo.jpg")

    assert content == b"fake image data"
    assert exif == {"Make": "Canon"}
    # Hash is now computed inside validate_and_parse_photo so sync_photo
    # can dedupe-check and create_photo_from_file can reuse it without
    # rehashing the image bytes.
    assert sha256 == hashlib.sha256(b"fake image data").digest()


@patch("memory.workers.tasks.photo.extract_exif_data")
@patch("memory.workers.tasks.photo.settings")
def test_validate_and_parse_photo_relative_path(mock_settings, mock_extract):
    # Create a mock path that looks absolute after resolution
    mock_storage_dir = MagicMock()
    mock_resolved = MagicMock()
    mock_resolved.is_absolute.return_value = True  # After resolution, it's absolute
    mock_resolved.exists.return_value = True
    mock_resolved.read_bytes.return_value = b"image"

    mock_storage_dir.__truediv__ = MagicMock(return_value=mock_resolved)
    mock_settings.PHOTO_STORAGE_DIR = mock_storage_dir

    mock_extract.return_value = {}

    with patch("memory.workers.tasks.photo.Path") as mock_path:
        # First call creates relative path object
        mock_path.return_value.is_absolute.return_value = False
        result_path, content, exif, sha256 = photo.validate_and_parse_photo("relative/photo.jpg")

    assert content == b"image"
    assert sha256 == hashlib.sha256(b"image").digest()


@patch("memory.workers.tasks.photo.Path")
def test_validate_and_parse_photo_raises_when_not_found(mock_path_class):
    mock_path = MagicMock()
    mock_path.is_absolute.return_value = True
    mock_path.exists.return_value = False
    mock_path_class.return_value = mock_path

    with pytest.raises(FileNotFoundError, match="Photo file not found"):
        photo.validate_and_parse_photo("/nonexistent/photo.jpg")


# Test create_photo_from_file


@patch("memory.workers.tasks.photo.get_gps_coordinates")
@patch("memory.workers.tasks.photo.get_camera_info")
@patch("memory.workers.tasks.photo.parse_exif_datetime")
@patch.object(settings, "FILE_STORAGE_DIR", Path("/storage"))
def test_create_photo_from_file_with_all_exif(
    mock_parse_dt, mock_camera, mock_gps
):
    mock_parse_dt.return_value = datetime(2023, 1, 15, 14, 30, 45)
    mock_camera.return_value = "Canon EOS 5D"
    mock_gps.return_value = (40.7589, -73.9851)

    path = Path("/storage/photos/vacation.jpg")
    content = b"fake jpg content"
    exif_data = {"Make": "Canon", "Model": "EOS 5D"}
    tags = ["vacation", "2023"]
    sha256 = hashlib.sha256(content).digest()

    result = photo.create_photo_from_file(path, content, exif_data, tags, sha256)

    assert result.filename == "photos/vacation.jpg"
    assert result.mime_type == "image/jpeg"
    assert result.modality == "photo"
    assert result.size == len(content)
    assert result.tags == tags
    assert result.exif_taken_at == datetime(2023, 1, 15, 14, 30, 45)
    assert result.exif_lat == 40.7589
    assert result.exif_lon == -73.9851
    assert result.camera == "Canon EOS 5D"
    assert result.embed_status == "RAW"


@pytest.mark.parametrize(
    "extension,expected_mime",
    [
        (".jpg", "image/jpeg"),
        (".jpeg", "image/jpeg"),
        (".png", "image/png"),
        (".gif", "image/gif"),
        (".webp", "image/webp"),
        (".unknown", "image/jpeg"),  # Default
    ],
)
@patch.object(settings, "FILE_STORAGE_DIR", Path("/storage"))
def test_create_photo_from_file_mime_types(extension, expected_mime):
    path = Path(f"/storage/image{extension}")
    content = b"data"
    sha256 = hashlib.sha256(content).digest()

    result = photo.create_photo_from_file(path, content, {}, [], sha256)

    assert result.mime_type == expected_mime


def test_create_photo_from_file_outside_storage_dir():
    # Photos outside FILE_STORAGE_DIR violate the unified
    # FILE_STORAGE_DIR-relative filename convention (would never be matched
    # by core_fetch_file / serve_file), so refuse to ingest them.
    path = Path("/other/location/photo.jpg")
    content = b"data"
    sha256 = hashlib.sha256(content).digest()

    with pytest.raises(ValueError):
        photo.create_photo_from_file(path, content, {}, [], sha256)


def test_create_photo_from_file_uses_caller_sha256():
    """create_photo_from_file no longer hashes content itself — it uses
    the sha256 the caller provides. This avoids hashing photo bytes
    twice on the ingestion hot path (once by sync_photo for dedupe, once
    here)."""
    # Use the autouse mock_file_storage'd FILE_STORAGE_DIR so the path is
    # FILE_STORAGE_DIR-relative — the unified convention for SourceItem.
    path = settings.FILE_STORAGE_DIR / "photos" / "photo.jpg"
    path.parent.mkdir(parents=True, exist_ok=True)
    content = b"test content"
    path.write_bytes(content)

    expected_hash = hashlib.sha256(content).digest()

    result = photo.create_photo_from_file(path, content, {}, [], expected_hash)

    assert result.sha256 == expected_hash


# Test execute_photo_processing


@patch("memory.workers.tasks.photo.job_utils")
@patch("memory.workers.tasks.photo.process_content_item")
def test_execute_photo_processing_success(mock_process, mock_job_utils):
    mock_session = MagicMock()
    mock_photo = MagicMock()
    mock_photo.id = 123
    mock_photo.filename = "test.jpg"

    mock_process.return_value = {"status": "created", "photo_id": 123}

    result = photo.execute_photo_processing(mock_session, mock_photo)

    assert result == {"status": "created", "photo_id": 123, "error": ""}
    mock_process.assert_called_once_with(mock_photo, mock_session)
    mock_session.commit.assert_called_once()


@pytest.mark.parametrize("status, completed, failed", [("created", 1, 0), ("failed", 0, 1)])
@patch("memory.workers.tasks.photo.job_utils")
@patch("memory.workers.tasks.photo.process_content_item")
def test_execute_photo_processing_settles_the_job_by_outcome(
    mock_process, mock_job_utils, status, completed, failed
):
    mock_session = MagicMock()
    mock_photo = MagicMock()
    mock_photo.id = 123

    mock_process.return_value = {"status": status}

    result = photo.execute_photo_processing(mock_session, mock_photo, job_id=456)

    assert result.get("status") == status
    assert (mock_job_utils.complete_job.call_count, mock_job_utils.fail_job.call_count) == (completed, failed)


@patch("memory.workers.tasks.photo.job_utils")
@patch("memory.workers.tasks.photo.process_content_item")
def test_execute_photo_processing_handles_error(mock_process, mock_job_utils):
    mock_session = MagicMock()
    mock_photo = MagicMock()
    mock_photo.id = 123

    mock_process.side_effect = ValueError("Processing failed")

    result = photo.execute_photo_processing(mock_session, mock_photo)

    assert result.get("status") == "error"
    assert "Processing failed" in (result.get("error") or "")
    assert result.get("photo_id") == 123
    mock_session.rollback.assert_called_once()


@patch("memory.workers.tasks.photo.job_utils")
@patch("memory.workers.tasks.photo.process_content_item")
def test_execute_photo_processing_fails_job_on_error(mock_process, mock_job_utils):
    mock_session = MagicMock()
    mock_photo = MagicMock()
    mock_photo.id = 123

    mock_process.side_effect = ValueError("Processing failed")

    photo.execute_photo_processing(mock_session, mock_photo, job_id=456)

    mock_job_utils.fail_job.assert_called_once()
    assert mock_session.commit.call_count == 1


# Test sync_photo


def upload_photo(uploader, scopes=None, **kwargs):
    """Upload the same bytes to the uploader's own path, as /photos/upload does."""
    creator_id = uploader and uploader.id
    path = settings.PHOTO_STORAGE_DIR / f"dupe_{creator_id}.png"
    Image.new("RGB", (8, 8), "red").save(path)
    return photo.sync_photo(str(path), creator_id=creator_id, creator_scopes=scopes, **kwargs)


@pytest.mark.parametrize(
    "first, second, second_scopes, deduped",
    [
        ("regular", "regular", ["read"], True),
        ("regular", None, None, True),  # an operator may see everything
        ("admin", "regular", ["read"], False),
        ("regular", "admin", ["*"], True),
        ("regular", "admin", ["read"], False),  # an admin's narrowed key
    ],
)
def test_sync_photo_dedups_only_onto_a_photo_the_uploader_can_read(
    db_session, admin_user, regular_user, first, second, second_scopes, deduped
):
    users = {"admin": admin_user, "regular": regular_user, None: None}
    original = upload_photo(users[first])
    again = upload_photo(users[second], second_scopes)

    assert (again.get("status") == "already_exists") == deduped
    assert (again.get("photo_id") == original.get("photo_id")) == deduped
    assert db_session.query(Photo).count() == (1 if deduped else 2)


DATETIME_ORIGINAL, OFFSET_TIME_ORIGINAL = 0x9003, 0x9011


@pytest.mark.parametrize(
    "offset_tags, taken_at",
    [
        ({OFFSET_TIME_ORIGINAL: "+10:00"}, datetime(2026, 1, 1, 13, 30, tzinfo=timezone.utc)),
        ({}, datetime(2026, 1, 1, 12, 30, tzinfo=timezone.utc)),
    ],
)
@pytest.mark.stores_items("photo")
def test_sync_photo_stores_the_camera_time_in_its_zone(db_session, regular_user, offset_tags, taken_at):
    regular_user.timezone = "Australia/Sydney"
    db_session.commit()
    path = settings.PHOTO_STORAGE_DIR / "sydney.jpg"
    exif = Image.Exif()
    exif.get_ifd(IFD.Exif).update({DATETIME_ORIGINAL: "2026:01:01 23:30:00", **offset_tags})
    Image.new("RGB", (8, 8), "red").save(path, exif=exif)

    result = photo.sync_photo(str(path), creator_id=regular_user.id)

    assert db_session.get(Photo, result.get("photo_id")).exif_taken_at == taken_at


def test_sync_photo_links_the_job_to_the_uploaders_own_photo(
    db_session, admin_user, regular_user
):
    others = upload_photo(admin_user)
    job = PendingJob(job_type="content_ingest")
    db_session.add(job)
    db_session.commit()

    own = upload_photo(regular_user, job_id=job.id)
    again = upload_photo(regular_user)

    db_session.refresh(job)
    assert job.status == "complete"
    assert job.result_id == own.get("photo_id") != others.get("photo_id")
    assert again == {"status": "already_exists", "photo_id": own.get("photo_id")}


def test_a_photo_that_fails_before_processing_fails_its_job(db_session, regular_user):
    job = PendingJob(job_type="content_ingest")
    db_session.add(job)
    db_session.commit()

    with patch.object(photo, "create_photo_from_file", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError):
            upload_photo(regular_user, job_id=job.id)

    db_session.refresh(job)
    assert (job.status, job.error_message) == ("failed", "boom")


# Test reprocess_photo


@patch("memory.workers.tasks.photo.execute_photo_processing")
@patch("memory.workers.tasks.photo.prepare_photo_for_reingest")
@patch("memory.workers.tasks.photo.job_utils")
@patch("memory.workers.tasks.photo.make_session")
def test_reprocess_photo_success(
    mock_make_session, mock_job_utils, mock_prepare, mock_execute
):
    mock_session = MagicMock()
    mock_make_session.return_value.__enter__.return_value = mock_session

    mock_photo = MagicMock()
    mock_prepare.return_value = mock_photo

    mock_execute.return_value = {"status": "reprocessed", "photo_id": 123}

    result = photo.reprocess_photo(123)

    assert result == {"status": "reprocessed", "photo_id": 123}
    mock_prepare.assert_called_once_with(mock_session, 123)
    mock_execute.assert_called_once_with(mock_session, mock_photo, job_id=None)


@patch("memory.workers.tasks.photo.prepare_photo_for_reingest")
@patch("memory.workers.tasks.photo.job_utils")
@patch("memory.workers.tasks.photo.make_session")
def test_reprocess_photo_not_found(mock_make_session, mock_job_utils, mock_prepare):
    mock_session = MagicMock()
    mock_make_session.return_value.__enter__.return_value = mock_session

    mock_prepare.return_value = None

    result = photo.reprocess_photo(999)

    assert result.get("status") == "error"
    assert "not found" in str(result.get("error", ""))


@patch("memory.workers.tasks.photo.prepare_photo_for_reingest")
@patch("memory.workers.tasks.photo.job_utils")
@patch("memory.workers.tasks.photo.make_session")
def test_reprocess_photo_fails_job_when_not_found(
    mock_make_session, mock_job_utils, mock_prepare
):
    mock_session = MagicMock()
    mock_make_session.return_value.__enter__.return_value = mock_session

    mock_prepare.return_value = None

    photo.reprocess_photo(999, job_id=456)

    mock_job_utils.fail_job.assert_called_once()
    # Check the error message (third positional arg: session, job_id, error_message)
    call_args = mock_job_utils.fail_job.call_args[0]
    assert "not found" in call_args[2].lower()
