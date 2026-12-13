from src.main import (
    search_notes,
    extract_result,
    get_note,
    remember,
    request_note_deletion,
    execute_deletion,
    update_note,
)
import pytest
import os
import sys
import tempfile
from unittest.mock import patch

# Add src to python path so we can import main and db
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


@pytest.fixture
def temp_db():
    # Create a temporary file for the database
    fd, path = tempfile.mkstemp()
    os.environ["SQLITE_DB_PATH"] = path

    yield path

    # Clean up
    os.close(fd)
    os.remove(path)


@pytest.fixture
def mock_ollama():
    with patch("src.main.get_embedding") as mock_embed:
        # Return a simple mock embedding of 384 zeros
        # We can modify a specific index based on the prompt for testing
        def side_effect(text):
            vec = [0.0] * 384
            if "test query" in text.lower():
                vec[0] = 1.0
            elif "apple" in text.lower():
                vec[1] = 1.0
            else:
                vec[2] = 1.0
            return vec

        mock_embed.side_effect = side_effect
        yield mock_embed


def test_remember_and_get_note(temp_db, mock_ollama):
    # Remember a note
    result = extract_result(remember("Apple Recipe", "How to make apple pie"))
    assert result.get("status") == "success"
    note_id = result.get("id")
    assert note_id is not None

    # Get the note
    note = extract_result(get_note(note_id))
    assert note.get("id") == note_id
    assert note.get("title") == "Apple Recipe"
    assert note.get("content") == "How to make apple pie"


def test_search_notes(temp_db, mock_ollama):
    # Add a few notes
    extract_result(remember("Apple Pie", "Delicious apple pie recipe"))
    extract_result(remember("Banana Bread", "Easy banana bread recipe"))

    # Add a large note to test blurb truncation
    large_content = "x" * 2500
    extract_result(remember("Large Note", large_content))

    # Search for something that will match apple pie better based on mock
    # Our mock makes "test query" vector have vec[0]=1.0
    # "Apple" has vec[1]=1.0
    # "Banana" has vec[2]=1.0
    # Let's adjust mock logic or just test it returns something
    results = extract_result(search_notes("apple query"))
    assert len(results) == 3

    # Results should contain blurb, title, id
    assert "blurb" in results[0]
    assert "id" in results[0]
    assert "title" in results[0]

    # Top result should contain full_body
    assert "full_body" in results[0]
    assert results[0]["full_body"] is not None

    # Second result should NOT contain full_body
    if len(results) > 1:
        assert "full_body" not in results[1]

    # Verify blurb truncation
    large_note_result = next(r for r in results if r["title"] == "Large Note")
    assert len(large_note_result["blurb"]) == 2003
    assert large_note_result["blurb"].endswith("...")


def test_delete_note_flow(temp_db, mock_ollama):
    # Add a note
    result = extract_result(remember("To be deleted", "Delete this content"))
    note_id = result.get("id")

    # Verify it exists and get hash
    note = extract_result(get_note(note_id))
    assert note.get("id") == note_id
    content_hash = note.get("content_hash")

    # Request deletion
    req_result = extract_result(request_note_deletion(note_id, "Test deletion"))
    assert "deletion_token" in req_result
    token = req_result["deletion_token"]

    # Execute deletion
    attestation = {
        "content_hash": content_hash,
        "confirmation_statement": "I confirm the user explicitly requested the permanent, irreversible destruction of this note, and I understand this data cannot be recovered.",
    }
    exec_result = extract_result(execute_deletion(token, "To be deleted", attestation))
    assert exec_result.get("status") == "success"

    # Verify it's gone
    note_after = extract_result(get_note(note_id))
    assert note_after.get("error") == "Note not found"


def test_delete_nonexistent_note(temp_db):
    result = extract_result(request_note_deletion("nonexistent_id", "Test"))
    assert result.get("error") == "Note not found"


def test_get_nonexistent_note(temp_db):
    result = extract_result(get_note("nonexistent_id"))
    assert result.get("error") == "Note not found"


def test_update_note_success(temp_db, mock_ollama):
    # Remember a note
    result = extract_result(remember("Update Test", "Initial content"))
    assert result.get("status") == "success"
    note_id = result.get("id")

    # Get the note and its timestamp
    note = extract_result(get_note(note_id))
    timestamp = note.get("updated_time")
    assert timestamp is not None

    # Update the note (append)
    update_res = extract_result(
        update_note(note_id, "Appended content", "append", timestamp, "Test append")
    )
    assert update_res.get("status") == "success"

    # Verify the update
    updated_note = extract_result(get_note(note_id))
    assert "Initial content\n\nAppended content" in updated_note.get("content")
    assert updated_note.get("updated_time") >= timestamp


def test_update_note_prepend(temp_db, mock_ollama):
    # Remember a note
    result = extract_result(remember("Update Prepend Test", "Initial content"))
    assert result.get("status") == "success"
    note_id = result.get("id")

    # Get the note and its timestamp
    note = extract_result(get_note(note_id))
    timestamp = note.get("updated_time")

    # Update the note (prepend)
    update_res = extract_result(
        update_note(note_id, "Prepended content", "prepend", timestamp, "Test prepend")
    )
    assert update_res.get("status") == "success"

    # Verify the update
    updated_note = extract_result(get_note(note_id))
    assert "Prepended content\n\nInitial content" in updated_note.get("content")
    assert updated_note.get("updated_time") >= timestamp


def test_update_note_occ_failure(temp_db, mock_ollama):
    # Remember a note
    result = extract_result(remember("OCC Test", "Initial content"))
    note_id = result.get("id")

    # Get the note to get initial timestamp
    note = extract_result(get_note(note_id))
    initial_timestamp = note.get("updated_time")

    # Provide a wrong/stale timestamp
    stale_timestamp = initial_timestamp - 1000

    # Update should fail
    update_res = extract_result(
        update_note(
            note_id, "This should fail", "full_replace", stale_timestamp, "Test OCC"
        )
    )
    assert (
        update_res.get("error")
        == "Error: Note has been modified since you last read it. Retrieve the note again before updating."
    )


def test_config_caching():
    from src.main import get_config, verify_token
    import src.main as main_module
    import time
    import json
    from fastapi.security import HTTPAuthorizationCredentials

    # Reset cache for testing
    main_module._config_cache = {}
    main_module._config_mtime = 0

    fd, path = tempfile.mkstemp()
    with open(path, "w") as f:
        json.dump(
            {
                "token": "test-token",
                "embedding": {
                    "provider": "ollama",
                    "baseUrl": "http://test-url",
                    "model": "test-model",
                },
            },
            f,
        )

    os.environ["CONFIG_PATH"] = path

    # First call, should read from file
    with patch("builtins.open", side_effect=open) as mock_open:
        config1 = get_config()
        assert config1["embedding"]["baseUrl"] == "http://test-url"
        assert mock_open.call_count >= 1
        initial_call_count = mock_open.call_count

        # Second call, should use cache
        _ = get_config()
        assert mock_open.call_count == initial_call_count

    # Modify the file and its modification time
    new_time = time.time() + 10
    with open(path, "w") as f:
        json.dump(
            {
                "api_keys": [{"key": "new-token"}],
                "embedding": {
                    "provider": "ollama",
                    "baseUrl": "http://new-url",
                    "model": "test-model",
                },
            },
            f,
        )
    os.utime(path, (new_time, new_time))

    with patch("builtins.open", side_effect=open) as mock_open:
        # Third call, should reload because mtime changed
        config3 = get_config()
        assert config3["embedding"]["baseUrl"] == "http://new-url"
        assert mock_open.call_count >= 1
        reload_call_count = mock_open.call_count

        # Check verify_token uses the same cache
        creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials="new-token")
        token = verify_token(creds)
        assert token == "new-token"
        assert mock_open.call_count == reload_call_count  # No new reads

    os.close(fd)
    os.remove(path)


def _extract_user_display(tool_result):
    """Helper to extract the audience=['user'] TextContent text from an MCP tool result."""
    for item in tool_result:
        if (
            getattr(item, "annotations", None)
            and "user" in (item.annotations.audience or [])
        ):
            return item.text
    raise AssertionError("No audience=['user'] TextContent found in tool result")


def test_search_display_includes_note_id_and_enables_get(temp_db, mock_ollama):
    """Regression test for BUG-JOPLIN-MCP-001: display output must include note_id,
    strip CRLF/OneNote headers, use real newlines, and allow direct joplin_notes_get."""
    import re

    onenote_body = (
        "Automation training\r\n"
        "Friday, June 11, 2021\r\n"
        "3:54 PM\r\n"
        "Step 1: learn to code with Python automation scripts and CI pipelines."
    )
    created1 = extract_result(remember("Automation training\r", onenote_body))
    expected_id = created1["id"]
    extract_result(
        remember(
            "Verizon onboarding\r",
            "AM\r\nClick here to learn to code in the onboarding portal.",
        )
    )

    raw_response = search_notes('"learn to code"', alpha=0.0, limit=10)
    assistant_results = extract_result(raw_response)
    display_str = _extract_user_display(raw_response)

    # 1. No raw CR or double-escaped literal \n in display output or titles
    assert "\r" not in display_str
    assert "\\n" not in display_str
    assert "\n" in display_str  # Real newline separates multiple hits
    for item in assistant_results:
        assert "\r" not in item["title"]

    # 2. note_id is explicitly included in display_str for every result
    assert f"[id: {expected_id}] Automation training:" in display_str

    # 3. Blurb skips OneNote duplicate title & timestamp headers to surface body text
    auto_line = next(
        line for line in display_str.split("\n") if expected_id in line
    )
    assert "learn to code" in auto_line
    assert "Friday, June 11, 2021" not in auto_line
    assert "3:54 PM" not in auto_line

    # 4. Extracting note_id from display_str and calling get_note succeeds
    match = re.search(r"\[id: ([0-9a-f]{32})\] Automation training:", display_str)
    assert match is not None
    fetched = extract_result(get_note(match.group(1)))
    assert fetched["id"] == expected_id
    assert "learn to code" in fetched["content"]


def test_search_display_long_title_bounded_no_negative_slice(temp_db, mock_ollama):
    """Ensure titles >= 78 chars do not trigger negative-slice runaway blurbs."""
    long_title = (
        "Nginx Proxy Manager - PR #5797 Long Title That Previously Triggered "
        "Negative Slice Truncation Bug"
    )
    long_body = "Intro paragraph. " + ("word " * 500)
    created = extract_result(remember(long_title, long_body))

    raw_response = search_notes("Nginx Proxy Manager", alpha=0.0, limit=5)
    display_str = _extract_user_display(raw_response)

    assert f"[id: {created['id']}] {long_title}:" in display_str
    blurb_part = display_str.split(f"{long_title}: ", 1)[1]
    assert len(blurb_part) <= 240
    assert blurb_part.endswith("...")


def test_search_display_keyword_centered_blurb(temp_db, mock_ollama):
    """For keyword/hybrid search (alpha < 1), blurb should center around query match."""
    prefix_filler = "Background notes about general tooling and setup. " * 20
    body = (
        prefix_filler
        + "Key section: learn to code with structured workflows. "
        + ("Trailing info. " * 20)
    )
    created = extract_result(remember("Long Guide", body))

    raw_response = search_notes('"learn to code"', alpha=0.0, limit=5)
    display_str = _extract_user_display(raw_response)

    assert f"[id: {created['id']}] Long Guide:" in display_str
    blurb_part = display_str.split("Long Guide: ", 1)[1]
    assert len(blurb_part) <= 240
    assert "learn to code" in blurb_part
    assert blurb_part.startswith("...")


def test_get_note_and_resource_id_validation(temp_db, mock_ollama):
    """Verify safe ID validation, hyphenated UUID normalization, and path-traversal rejection."""
    from src.main import get_resource

    created = extract_result(remember("UUID Test", "Body text"))
    hex_id = created["id"]
    hyphenated = (
        f"{hex_id[:8]}-{hex_id[8:12]}-{hex_id[12:16]}-"
        f"{hex_id[16:20]}-{hex_id[20:]}"
    )

    # Hyphenated UUID resolves to the 32-char hex note
    fetched = extract_result(get_note(hyphenated))
    assert fetched["id"] == hex_id
    assert fetched["content"] == "Body text"

    # Malicious / malformed note IDs are rejected cleanly
    for bad_id in [
        "../../etc/passwd",
        "abc\r\ndef",
        "",
        "   ",
        "x" * 200,
        "id?foo=bar",
    ]:
        res = extract_result(get_note(bad_id))
        assert res.get("error") == "Note not found"

    # Path traversal in get_resource is blocked before calling node proxy
    with patch("src.main._call_node_proxy") as mock_proxy:
        for bad_res_id in ["../../status", "../notes/123/resources", "bad\nid", ""]:
            out = get_resource(bad_res_id)
            assert "Invalid resource_id" in out
        mock_proxy.assert_not_called()

    # Whitespace-padded resource_id uses sanitized URI in EmbeddedResource
    from unittest.mock import MagicMock

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.headers = {"Content-Type": "application/pdf"}
    mock_resp.content = b"%PDF-1.4"
    with patch("src.main._call_node_proxy", return_value=mock_resp):
        embedded = get_resource("  res_pdf_123\n")
        assert str(embedded.resource.uri) == "joplin://resource/res_pdf_123"

    # get_note sanitizes trailing CR in title for both assistant JSON and user display
    cr_note = extract_result(remember("Legacy Title\r", "Some body"))
    fetched_cr = get_note(cr_note["id"])
    assert extract_result(fetched_cr)["title"] == "Legacy Title"
    assert "\r" not in _extract_user_display(fetched_cr)
