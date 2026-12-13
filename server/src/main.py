import threading
from typing import Literal
import fastmcp
from contextlib import asynccontextmanager
from typing import List, Optional
from pydantic import BaseModel, Field
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi import FastAPI, Depends, HTTPException, status, Request
from starlette.responses import Response, FileResponse
from fastmcp import FastMCP
import httpx
import re
import ollama
import json
import logging
import os
import hashlib
import secrets
import time
import base64
import requests
import dateparser
import datetime
from urllib.parse import quote
from src.db import get_db_connection
from sqlite_vec import serialize_float32
from enum import Enum
from mcp.types import (
    ImageContent,
    EmbeddedResource,
    BlobResourceContents,
    TextContent,
    Annotations,
    Icon,
)
from typing import Annotated

for key in os.environ:
    value = os.environ[key]
    if isinstance(value, str) and value.strip() == "":
        del os.environ[key]

# Load the local model lazily to save memory if Ollama is used
_local_model = None


def get_local_model():
    global _local_model
    if _local_model is None:
        try:
            from sentence_transformers import SentenceTransformer
        except ImportError:
            logger.error(
                "sentence-transformers library not found. Please install it with 'pip install sentence-transformers torch'."
            )
            raise RuntimeError(
                "Local embeddings unavailable: missing sentence-transformers/torch"
            )

        config = get_config()
        model_name = config.get("embedding", {}).get("model", "all-MiniLM-L6-v2")

        # Map common Ollama names to HuggingFace names for local use
        if model_name == "nomic-embed-text":
            model_name = "nomic-ai/nomic-embed-text-v1.5"

        logger.info("Loading local sentence-transformers model...")
        try:
            # trust_remote_code=True is required for some models like nomic-embed-text-v1.5
            _local_model = SentenceTransformer(
                model_name, trust_remote_code=True, local_files_only=True
            )
        except Exception:
            logger.warning(
                "Failed to load preferred model. Falling back to all-MiniLM-L6-v2"
            )
            _local_model = SentenceTransformer(
                "all-MiniLM-L6-v2", local_files_only=True
            )

    return _local_model


class UpdateMode(str, Enum):
    full_note_replacement = "full note replacement"
    partial_note_replacement = "partial note replacement"
    append = "append"
    prepend = "prepend"
    full_replace = "full_replace"
    partial_replace = "partial_replace"
    replace = "replace"


# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

ERR_NOTE_NOT_FOUND = "Note not found"
DEFAULT_FOLDER = "Agent Memory"
DESC_NOTE_ID = "Note ID"
DESC_STATUS_OP = "Status of the operation"


def _get_mcp_icons() -> list[Icon]:
    """
    Load custom icon for MCP initialize metadata (SEP-973 / Gemini Custom Apps).
    """
    icons = []
    asset_paths = [
        os.path.join(os.path.dirname(__file__), "assets", "icon-128.png"),
        os.path.join(os.path.dirname(__file__), "assets", "icon.png"),
        os.path.join(os.path.dirname(__file__), "../../client/public", "icon-128.png"),
        os.path.join(os.path.dirname(__file__), "../../client/public", "icon.png"),
        "/app/client/public/icon-128.png",
        "/app/client/public/icon.png",
    ]
    for p in asset_paths:
        if os.path.isfile(p):
            try:
                with open(p, "rb") as f:
                    b64 = base64.b64encode(f.read()).decode("utf-8")
                    icons.append(
                        Icon(
                            src=f"data:image/png;base64,{b64}",
                            mimeType="image/png",
                            sizes=["128x128"],
                        )
                    )
                break
            except Exception as e:
                logger.warning(f"Failed to load icon from {p}: {e}")

    # Fallback/standard relative path for web clients
    icons.append(
        Icon(
            src="/icon.png",
            mimeType="image/png",
            sizes=["512x512"],
        )
    )
    return icons


# Initialize FastMCP server
mcp = FastMCP(
    os.environ.get("MCP_SERVER_NAME", "joplin_notes"),
    icons=_get_mcp_icons(),
    website_url="https://github.com/adamoutler/joplin-server-vector-memory",
)

DEFAULT_CONFIG_PATH = "/app/data/config.json"

_config_cache = {}
_config_mtime = 0


def _load_config_file() -> dict:
    """
    Load config.json from disk, caching the result.
    The cache is invalidated if the file's modification time changes.
    """
    global _config_cache, _config_mtime
    config_path = os.environ.get("CONFIG_PATH", DEFAULT_CONFIG_PATH)
    try:
        if os.path.exists(config_path):
            mtime = os.path.getmtime(config_path)
            # Reload if file is newer than our cached version
            if mtime > _config_mtime:
                with open(config_path, "r") as f:
                    _config_cache = json.load(f)
                _config_mtime = mtime
    except Exception:
        logger.exception("Error reading config.json:")
        # If the file exists but we failed to read it, do NOT return an empty dict,
        # otherwise we will wipe the user's settings during a REINDEX merge.
        if os.path.exists(config_path):
            raise HTTPException(
                status_code=500,
                detail="Critical Configuration Error: Lock file is corrupted or unreadable.",
            )
    return _config_cache


def get_config() -> dict:
    config = _load_config_file()

    # Handle legacy flat structure or new polymorphic structure
    embedding_config = config.get("embedding", {})
    if not embedding_config:
        # Backwards compatibility check
        legacy_url = config.get(
            "ollamaBaseUrl", config.get("OLLAMA_URL", os.environ.get("OLLAMA_URL"))
        )
        if legacy_url:
            embedding_config = {
                "provider": "ollama",
                "baseUrl": legacy_url,
                "model": config.get(
                    "embeddingModel",
                    config.get(
                        "EMBEDDING_MODEL",
                        os.environ.get("EMBEDDING_MODEL", "all-MiniLM-L6-v2"),
                    ),
                ),
            }
        else:
            embedding_config = {"provider": "internal"}

    return {
        "embedding": embedding_config,
        "joplin_server_url": config.get(
            "joplinServerUrl",
            config.get("JOPLIN_SERVER_URL", os.environ.get("JOPLIN_SERVER_URL", "")),
        ),
        "joplin_username": config.get(
            "joplinUsername",
            config.get("JOPLIN_USERNAME", os.environ.get("JOPLIN_USERNAME", "")),
        ),
        "joplin_password": config.get(
            "joplinPassword",
            config.get("JOPLIN_PASSWORD", os.environ.get("JOPLIN_PASSWORD", "")),
        ),
        "hybridAlpha": config.get("hybridAlpha", 0.5),
    }


def get_embedding(text: str | list[str]) -> list[float] | list[list[float]]:
    config = get_config()
    embed_config = config.get("embedding", {})

    is_batch = isinstance(text, list)
    texts = text if is_batch else [text]

    # If Ollama URL is provided, use external Ollama server exclusively
    if embed_config.get("provider") == "ollama" and embed_config.get("baseUrl"):
        client = ollama.Client(host=embed_config["baseUrl"])

        SAFE_BATCH_SIZE = 8
        all_embeddings = []

        def fetch_single_with_retry(text_chunk: str) -> list[float]:
            current_text = text_chunk
            max_retries = 3
            for attempt in range(max_retries):
                try:
                    response = client.embed(
                        model=embed_config["model"], input=[current_text]
                    )
                    return response["embeddings"][0]
                except Exception as e:
                    error_msg = str(e).lower()
                    if (
                        "context length" in error_msg
                        or "size limit" in error_msg
                        or "too long" in error_msg
                    ) and attempt < max_retries - 1:
                        logger.warning(
                            f"Ollama context length exceeded. Truncating text and retrying (attempt {attempt + 1})..."
                        )
                        current_text = current_text[: len(current_text) // 2]
                        continue
                    logger.error("Ollama embedding failed critically on single item")
                    raise RuntimeError(str(e))

        def fetch_chunk(chunk: List[str]) -> List[list[float]]:
            try:
                response = client.embed(model=embed_config["model"], input=chunk)
                return response["embeddings"]
            except Exception as e:
                error_msg = str(e).lower()
                if (
                    "context length" in error_msg
                    or "size limit" in error_msg
                    or "too long" in error_msg
                ):
                    logger.warning(
                        f"Batch of {len(chunk)} hit a context length limit. Falling back to sequential processing."
                    )
                    chunk_embeddings = []
                    for t in chunk:
                        chunk_embeddings.append(fetch_single_with_retry(t))
                    return chunk_embeddings
                else:
                    logger.error("Ollama batch embedding failed critically")
                    raise RuntimeError(str(e))

        chunks = [
            texts[i : i + SAFE_BATCH_SIZE]
            for i in range(0, len(texts), SAFE_BATCH_SIZE)
        ]

        import concurrent.futures

        # Use 3 concurrent workers to send 3 arrays of 8 simultaneously (24 total embeddings in flight)
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
            results = list(executor.map(fetch_chunk, chunks))

        for res in results:
            all_embeddings.extend(res)

        return all_embeddings if is_batch else all_embeddings[0]

    # Fallback to completely local CPU embedding
    model = get_local_model()
    embeddings = model.encode(texts).tolist()
    return embeddings if is_batch else embeddings[0]


_node_proxy_write_lock = threading.Lock()


def _call_node_proxy(
    method: str, path: str, json_data: dict = None
) -> requests.Response:
    """
    Sends an HTTP request to the local Node.js proxy server.
    Handles thread-safe locking for mutating requests.

    Args:
        method (str): The HTTP method (GET, POST, PUT, DELETE).
        path (str): The API route path on the Node proxy.
        json_data (dict, optional): The JSON payload to send with the request.

    Returns:
        requests.Response: The response object from the Node proxy.
    """
    config = get_config()
    username = config.get("joplin_username", "")
    password = config.get("joplin_password", "")
    base_url = os.environ.get("NODE_PROXY_URL", "http://127.0.0.1:3000")
    url = f"{base_url}{path}"
    # Node proxy expects Basic Auth on some routes, but /node-api is internally bypassed.
    # However, keeping auth here is fine just in case.
    auth = (username, password) if username and password else None

    is_mutating = method.upper() in ["POST", "PUT", "DELETE", "PATCH"]

    if is_mutating:
        _node_proxy_write_lock.acquire()

    try:
        if method.upper() == "GET":
            return requests.get(url, auth=auth)
        elif method.upper() == "POST":
            return requests.post(url, json=json_data, auth=auth)
        return requests.request(method, url, json=json_data, auth=auth)
    finally:
        if is_mutating:
            _node_proxy_write_lock.release()


def _check_auth_status() -> Optional[str]:
    """
    Checks if the Node proxy has credentials. If not, returns a descriptive error message.
    """
    try:
        res = _call_node_proxy("GET", "/status")
        if res.status_code == 200:
            data = res.json()
            if not data.get("hasCredentials", False):
                return "You are not logged in. Please navigate to the status page (typically http://127.0.0.1:3000) to log in. The vector memory server does not store login information persistently; it must be entered manually or provided via environmental variables. Credentials are wiped on restart and stored only in memory for future use."
    except Exception as e:
        logger.warning(f"Failed to check auth status: {e}")
    return None


def parse_temporal_date(date_str: str) -> Optional[int]:
    """
    Parses a human-readable date string into a millisecond timestamp.
    Returns None if parsing fails.
    """
    if not date_str:
        return None
    try:
        dt = dateparser.parse(
            date_str, settings={"RELATIVE_BASE": datetime.datetime.now()}
        )
        if dt:
            return int(dt.timestamp() * 1000)
    except Exception:
        pass  # Ignored to prevent Sonar logging vulnerability
    return None


def _resolve_folder_id(cursor, folder: str) -> Optional[str]:  # pragma: no cover
    cursor.execute(
        "SELECT id FROM folders WHERE id = ? OR title = ? COLLATE NOCASE LIMIT 1",
        (folder, folder),
    )
    row = cursor.fetchone()
    return row[0] if row else None


def _apply_temporal_boost(
    rrf_scores: dict, notes_data: dict, target_ms: int, date_weight: float
) -> None:
    import math

    sigma_ms = 30 * 24 * 60 * 60 * 1000
    for rowid in rrf_scores:
        t_diff = abs(target_ms - notes_data[rowid]["updated_time"])
        decay = math.exp(-(t_diff**2) / (2 * (sigma_ms**2)))
        rrf_scores[rowid] *= 1.0 + date_weight * decay


def _merge_rrf_scores(
    exact_results, vec_results, fts_results, alpha: float
) -> tuple[dict, dict]:
    rrf_scores = {}
    notes_data = {}

    def _ensure_row(
        rowid, note_id, title, content, updated_time, parent_id, folder_path
    ):
        if rowid not in rrf_scores:
            rrf_scores[rowid] = 0
            notes_data[rowid] = {
                "id": note_id,
                "title": title,
                "content": content,
                "updated_time": updated_time,
                "parent_id": parent_id,
                "folder_path": folder_path,
            }

    for rank, row in enumerate(exact_results):
        rowid, note_id, title, content, updated_time, parent_id, folder_path = row
        _ensure_row(
            rowid, note_id, title, content, updated_time, parent_id, folder_path
        )
        rrf_scores[rowid] = 1000.0 - rank

    for rank, row in enumerate(vec_results):
        (
            rowid,
            note_id,
            title,
            content,
            _,
            updated_time,
            parent_id,
            folder_path,
        ) = row
        _ensure_row(
            rowid, note_id, title, content, updated_time, parent_id, folder_path
        )
        if rrf_scores[rowid] < 100.0:
            rrf_scores[rowid] += alpha * (1.0 / (rank + 60))

    for rank, row in enumerate(fts_results):
        rowid, note_id, title, content, _, updated_time, parent_id, folder_path = (
            row
        )
        _ensure_row(
            rowid, note_id, title, content, updated_time, parent_id, folder_path
        )
        if rrf_scores[rowid] < 100.0:
            rrf_scores[rowid] += (1.0 - alpha) * (1.0 / (rank + 60))

    return rrf_scores, notes_data


_SAFE_ITEM_ID_RE = re.compile(r"\A[a-zA-Z0-9_-]{1,128}\Z")
_UUID_HYPHEN_RE = re.compile(
    r"\A[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z"
)
_ONENOTE_HEADER_PATTERNS = (
    # e.g. "Friday, June 11, 2021" or "June 11, 2021"
    re.compile(
        r"^(?:(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),?\s+)?"
        r"(?:January|February|March|April|May|June|July|August|September|October|November|December|"
        r"Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.?\s+\d{1,2},?\s+\d{4}$",
        re.IGNORECASE,
    ),
    # e.g. "3:54 PM", "11:05:30 AM", "AM", "PM"
    re.compile(r"^(?:\d{1,2}:\d{2}(?::\d{2})?\s*)?(?:AM|PM)$", re.IGNORECASE),
    # e.g. "06/11/2021", "2021-06-11"
    re.compile(r"^\d{1,4}[-/]\d{1,2}[-/]\d{1,4}$"),
)
_DISPLAY_BLURB_MAX_LEN = 240


def _validate_item_id(item_id: Optional[str]) -> Optional[str]:
    """Validate and trim a Joplin note/resource identifier to prevent path traversal or injection.

    Returns the trimmed ID if it matches the safe character allowlist (1-128 chars of
    alphanumerics, underscores, or hyphens), otherwise returns None.
    """
    if not isinstance(item_id, str):
        return None
    cleaned = item_id.strip()
    if not _SAFE_ITEM_ID_RE.fullmatch(cleaned):
        return None
    return cleaned


def _sanitize_title(title: Optional[str]) -> str:
    """Strip CRLF/newlines and collapse excess whitespace in a note title."""
    if not title:
        return "Untitled"
    cleaned = re.sub(r"[\r\n]+", " ", str(title))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or "Untitled"


def _strip_onenote_boilerplate(content: str, clean_title: str) -> str:
    """Remove leading duplicate title and OneNote date/time header lines from note content.

    Falls back to the normalized original content if stripping would remove all text.
    """
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    idx = 0
    title_stripped = False
    title_lower = clean_title.lower()

    while idx < len(lines):
        line = lines[idx].strip()
        if not line:
            idx += 1
            continue
        if not title_stripped and line.lower() == title_lower:
            title_stripped = True
            idx += 1
            continue
        if any(pat.match(line) for pat in _ONENOTE_HEADER_PATTERNS):
            idx += 1
            continue
        break

    remainder = "\n".join(lines[idx:]).strip()
    return remainder if remainder else normalized.strip()


def _extract_display_blurb(
    content: str,
    clean_title: str,
    query: str,
    alpha: float,
    max_len: int = _DISPLAY_BLURB_MAX_LEN,
) -> str:
    """Build a bounded, single-line display blurb for search results.

    Strips CRLF and OneNote timestamp headers. For keyword/hybrid searches (alpha < 1.0),
    centers the snippet window around the earliest query phrase or term match when found.
    Guarantees the returned string is single-line and never exceeds max_len characters.
    """
    if not content or max_len <= 0:
        return ""

    stripped = _strip_onenote_boilerplate(content, clean_title)
    cleaned = re.sub(r"\s+", " ", stripped).strip()
    if not cleaned:
        return ""
    if len(cleaned) <= max_len:
        return cleaned

    if max_len <= 3:
        return cleaned[:max_len]

    match_pos = -1
    if alpha < 1.0 and query:
        cleaned_lower = cleaned.lower()
        # 1. Try quoted phrases first, then the unquoted full query
        candidates = [
            m.strip().lower() for m in re.findall(r'"([^"]+)"', query) if m.strip()
        ]
        unquoted = re.sub(r'["\'`]', " ", query).strip().lower()
        if unquoted and unquoted not in candidates:
            candidates.append(unquoted)
        # 2. Fall back to individual query tokens (len >= 2)
        tokens = [t.lower() for t in re.findall(r"\w+", unquoted) if len(t) >= 2]
        candidates.extend(tokens)

        for cand in candidates:
            pos = cleaned_lower.find(cand)
            if pos != -1:
                match_pos = pos
                break

    if match_pos > max_len // 3:
        start = max(0, match_pos - max_len // 3)
        prefix = "..."
        budget = max_len - len(prefix)
        snippet = cleaned[start:]
        if len(snippet) > budget:
            if budget <= 3:
                return prefix + snippet[:budget]
            return prefix + snippet[: budget - 3].rstrip() + "..."
        return prefix + snippet

    return cleaned[: max_len - 3].rstrip() + "..."


@mcp.tool(name="joplin_notes_search")
def search_notes(
    query: str,
    page: int = 1,
    limit: int = 5,
    alpha: Optional[float] = None,
    target_date: Optional[str] = None,
    date_weight: float = 0.0,
    folder: Optional[str] = None,
    recursive: bool = False,
) -> list[dict | TextContent]:
    """
    Search Joplin notes semantically using hybrid vector search and keyword matching.
    Returns matching Joplin notes for the specified page and limit with their ID, Title, and a Blurb.
    Use this tool whenever the user asks to search notes, find notes, look up notes, or check memory in Joplin.
    """
    try:
        alpha = float(get_config().get("hybridAlpha", 0.5)) if alpha is None else alpha
        embedding = get_embedding(f"search_query: {query}")
        db = get_db_connection()
        cursor = db.cursor()

        resolved_folder_id = None
        if folder:
            resolved_folder_id = _resolve_folder_id(cursor, folder)
            if not resolved_folder_id:
                db.close()
                error_msg = (
                    f"Folder '{folder}' not found. Try searching without folder scope."
                )
                return [
                    TextContent(
                        type="text",
                        text=json.dumps({"error": error_msg}),
                        annotations=Annotations(audience=["assistant"]),
                    ),
                    TextContent(
                        type="text",
                        text=f"Error: {error_msg}",
                        annotations=Annotations(audience=["user"]),
                    ),
                ]

        max_candidates = max(100, (page * limit) + 20)

        # 1. Vector Search
        cursor.execute(
            """
            WITH RECURSIVE subfolders AS (
                SELECT id FROM folders WHERE id = ?
                UNION ALL
                SELECT f.id FROM folders f
                JOIN subfolders s ON f.parent_id = s.id
            ),
            knn_matches AS (
                SELECT rowid, distance
                FROM vec_notes
                WHERE embedding MATCH ? AND k = ?
            )
            SELECT m.rowid, m.note_id, m.title, m.content, k.distance, m.updated_time, m.parent_id, m.folder_path
            FROM knn_matches k
            JOIN note_metadata m ON m.rowid = k.rowid
            WHERE (? IS NULL OR (
                (? = 0 AND m.parent_id = ?) OR
                (? = 1 AND m.parent_id IN (SELECT id FROM subfolders))
            ))
            ORDER BY k.distance
        """,
            (
                resolved_folder_id,
                serialize_float32(embedding),
                max_candidates,
                resolved_folder_id,
                1 if recursive else 0,
                resolved_folder_id,
                1 if recursive else 0,
            ),
        )
        vec_results = cursor.fetchall()

        # 2. FTS Search
        fts_query = " ".join(f'"{word}"' for word in query.replace('"', '""').split())
        try:
            cursor.execute(
                """
                WITH RECURSIVE subfolders AS (
                    SELECT id FROM folders WHERE id = ?
                    UNION ALL
                    SELECT f.id FROM folders f
                    JOIN subfolders s ON f.parent_id = s.id
                )
                SELECT m.rowid, m.note_id, m.title, m.content, bm25(notes_fts) as score, m.updated_time, m.parent_id, m.folder_path
                FROM notes_fts f
                JOIN note_metadata m ON m.rowid = f.rowid
                WHERE notes_fts MATCH ?
                  AND (? IS NULL OR (
                    (? = 0 AND m.parent_id = ?) OR
                    (? = 1 AND m.parent_id IN (SELECT id FROM subfolders))
                  ))
                ORDER BY score
                LIMIT ?
            """,
                (
                    resolved_folder_id,
                    fts_query,
                    resolved_folder_id,
                    1 if recursive else 0,
                    resolved_folder_id,
                    1 if recursive else 0,
                    max_candidates,
                ),
            )
            fts_results = cursor.fetchall()
        except Exception as e:
            logger.warning(f"FTS search failed: {e}")
            fts_results = []

        # 2.5. Exact Substring Match (for special characters and literals)
        try:
            like_query = f"%{query}%"
            cursor.execute(
                """
                WITH RECURSIVE subfolders AS (
                    SELECT id FROM folders WHERE id = ?
                    UNION ALL
                    SELECT f.id FROM folders f
                    JOIN subfolders s ON f.parent_id = s.id
                )
                SELECT m.rowid, m.note_id, m.title, m.content, m.updated_time, m.parent_id, m.folder_path
                FROM note_metadata m
                WHERE (m.title LIKE ? OR m.content LIKE ?)
                  AND (? IS NULL OR (
                    (? = 0 AND m.parent_id = ?) OR
                    (? = 1 AND m.parent_id IN (SELECT id FROM subfolders))
                  ))
                LIMIT ?
            """,
                (
                    resolved_folder_id,
                    like_query,
                    like_query,
                    resolved_folder_id,
                    1 if recursive else 0,
                    resolved_folder_id,
                    1 if recursive else 0,
                    max_candidates,
                ),
            )
            exact_results = cursor.fetchall()
        except Exception as e:
            logger.warning(f"Exact match search failed: {e}")
            exact_results = []

        db.close()

        # 3. Reciprocal Rank Fusion (RRF) & Exact Match Boost
        rrf_scores, notes_data = _merge_rrf_scores(
            exact_results, vec_results, fts_results, alpha
        )

        # 4. Temporal Boost
        target_ms = parse_temporal_date(target_date) if target_date else None
        if target_ms is not None and date_weight > 0:
            _apply_temporal_boost(rrf_scores, notes_data, target_ms, date_weight)

        sorted_rowids = sorted(
            rrf_scores.keys(), key=lambda r: rrf_scores[r], reverse=True
        )
        start_idx = (page - 1) * limit
        paged_rowids = sorted_rowids[start_idx : start_idx + limit]

        notes = []
        display_lines = []
        for i, rowid in enumerate(paged_rowids):
            data = notes_data[rowid]
            note_id = data["id"]
            if isinstance(note_id, bytes):
                note_id = note_id.hex()
            elif isinstance(note_id, str):
                note_id = note_id.replace("-", "")

            # Create a simple blurb for assistant JSON (preserves <= 2003 char contract)
            content = data.get("content") or ""
            blurb = content[:2000] + "..." if len(content) > 2000 else content

            title = _sanitize_title(data.get("title"))

            note_dict = {
                "id": note_id,
                "title": title,
                "blurb": blurb,
                "score": rrf_scores[rowid],  # Higher RRF score is better
                "folder_id": data.get("parent_id"),
                "folder_path": data.get("folder_path"),
            }
            # Only include full_body for the absolute top result (rank 1)
            if page == 1 and i == 0:
                note_dict["full_body"] = content

            notes.append(note_dict)

            # Build compact, bounded user display line with explicit note_id
            display_blurb = _extract_display_blurb(
                content, title, query, alpha, max_len=_DISPLAY_BLURB_MAX_LEN
            )
            entry = f"- [id: {note_id}] {title}"
            if display_blurb:
                entry = f"{entry}: {display_blurb}"
            display_lines.append(entry)

        display_str = "\n".join(display_lines) if display_lines else "No notes found."

        if not notes:
            auth_err = _check_auth_status()
            if auth_err:
                return [
                    TextContent(
                        type="text",
                        text=json.dumps({"error": auth_err}),
                        annotations=Annotations(audience=["assistant"]),
                    ),
                    TextContent(
                        type="text",
                        text=auth_err,
                        annotations=Annotations(audience=["user"]),
                    ),
                ]

        return [
            TextContent(
                type="text",
                text=json.dumps(notes),
                annotations=Annotations(audience=["assistant"]),
            ),
            TextContent(
                type="text",
                text=display_str,
                annotations=Annotations(audience=["user"]),
            ),
        ]
    except Exception as e:
        logger.error("Error in search_notes")
        return [
            TextContent(
                type="text",
                text=json.dumps({"error": str(e)}),
                annotations=Annotations(audience=["assistant"]),
            ),
            TextContent(
                type="text",
                text=f"Error searching notes: {e}",
                annotations=Annotations(audience=["user"]),
            ),
        ]


@mcp.tool(name="joplin_notes_resource_get")
def get_resource(resource_id: str) -> str | ImageContent | EmbeddedResource:
    """
    Get the contents of a specific Joplin resource (image, script, PDF, attachment) attached to a note.
    """
    safe_resource_id = _validate_item_id(resource_id)
    if not safe_resource_id:
        return "Error fetching resource: Invalid resource_id"
    try:
        encoded_id = quote(safe_resource_id, safe="")
        res = _call_node_proxy("GET", f"/node-api/resources/{encoded_id}")
        if res.status_code != 200:
            return f"Error fetching resource: {res.text}"

        content_type = res.headers.get("Content-Type", "application/octet-stream")

        if content_type.startswith("text/") or content_type in [
            "application/json",
            "application/x-sh",
            "application/javascript",
        ]:
            return res.text

        b64_data = base64.b64encode(res.content).decode("utf-8")

        if content_type.startswith("image/"):
            return ImageContent(type="image", mimeType=content_type, data=b64_data)

        return EmbeddedResource(
            type="resource",
            resource=BlobResourceContents(
                uri=f"joplin://resource/{encoded_id}",
                mimeType=content_type,
                blob=b64_data,
            ),
        )
    except Exception as e:
        return f"Error: {e}"


@mcp.tool(name="joplin_notes_resource_upload")
def upload_resource(
    filename: str, base64_data: str, mime_type: str = None
) -> list[dict | TextContent]:
    """
    Uploads a binary file or resource attachment to Joplin Server.
    Returns {"resource_id": "string", "markdown_link": "string"}.
    To attach the file to a Joplin note, embed the returned markdown_link into the note content.
    """
    try:
        payload = {"filename": filename, "base64_data": base64_data}
        if mime_type:
            payload["mime_type"] = mime_type

        res = _call_node_proxy("POST", "/node-api/resources", json_data=payload)
        if res.status_code == 200:
            data = res.json()
            resource_id = data.get("id")
            is_image = mime_type and mime_type.startswith("image/")
            prefix = "!" if is_image else ""
            result_dict = {
                "resource_id": resource_id,
                "markdown_link": f"{prefix}[{filename}](:/{resource_id})",
            }
            return [
                TextContent(
                    type="text",
                    text=json.dumps(result_dict),
                    annotations=Annotations(audience=["assistant"]),
                ),
                TextContent(
                    type="text",
                    text=f"Resource uploaded successfully: {filename}",
                    annotations=Annotations(audience=["user"]),
                ),
            ]
        error_msg = f"Error uploading resource: {res.text}"
        return [
            TextContent(
                type="text",
                text=json.dumps({"error": error_msg}),
                annotations=Annotations(audience=["assistant"]),
            ),
            TextContent(
                type="text", text=error_msg, annotations=Annotations(audience=["user"])
            ),
        ]
    except Exception as e:
        return [
            TextContent(
                type="text",
                text=json.dumps({"error": str(e)}),
                annotations=Annotations(audience=["assistant"]),
            ),
            TextContent(
                type="text",
                text=f"Error uploading resource: {e}",
                annotations=Annotations(audience=["user"]),
            ),
        ]


@mcp.tool(name="joplin_notes_get")
def get_note(note_id: str) -> list[dict | TextContent]:
    """
    Get the full content, body, and details of a specific Joplin note by ID.
    Use this tool after search to read the full text of a note found via joplin_notes_search.
    """
    safe_note_id = _validate_item_id(note_id)
    if not safe_note_id:
        return [
            TextContent(
                type="text",
                text=json.dumps({"error": ERR_NOTE_NOT_FOUND}),
                annotations=Annotations(audience=["assistant"]),
            ),
            TextContent(
                type="text",
                text="Error: Note not found",
                annotations=Annotations(audience=["user"]),
            ),
        ]

    db = get_db_connection()
    try:
        cursor = db.cursor()
        cursor.execute(
            "SELECT note_id, title, content, updated_time FROM note_metadata WHERE note_id = ?",
            (safe_note_id,),
        )
        row = cursor.fetchone()
        if not row and _UUID_HYPHEN_RE.match(safe_note_id):
            normalized_id = safe_note_id.replace("-", "").lower()
            cursor.execute(
                "SELECT note_id, title, content, updated_time FROM note_metadata WHERE note_id = ?",
                (normalized_id,),
            )
            row = cursor.fetchone()
    finally:
        db.close()

    if row:
        resolved_note_id = row[0]
        content = row[2] or ""
        content_hash = "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()

        resources = []
        try:
            encoded_id = quote(str(resolved_note_id), safe="")
            res = _call_node_proxy("GET", f"/node-api/notes/{encoded_id}/resources")
            if res.status_code == 200:
                resources = res.json()
        except Exception as e:
            logger.warning(f"Failed to fetch resources for note {resolved_note_id}: {e}")

        clean_title = _sanitize_title(row[1])
        result_dict = {
            "id": resolved_note_id,
            "title": clean_title,
            "content": content,
            "updated_time": row[3],
            "content_hash": content_hash,
            "resources": resources,
        }
        display_str = f"# {clean_title}\n{content}"
        return [
            TextContent(
                type="text",
                text=json.dumps(result_dict),
                annotations=Annotations(audience=["assistant"]),
            ),
            TextContent(
                type="text",
                text=display_str,
                annotations=Annotations(audience=["user"]),
            ),
        ]
    return [
        TextContent(
            type="text",
            text=json.dumps({"error": ERR_NOTE_NOT_FOUND}),
            annotations=Annotations(audience=["assistant"]),
        ),
        TextContent(
            type="text",
            text="Error: Note not found",
            annotations=Annotations(audience=["user"]),
        ),
    ]


@mcp.tool(name="joplin_notes_create")
def remember(
    title: str, content: str, folder: str = DEFAULT_FOLDER
) -> list[dict | TextContent]:
    """
    Create, add, save, or remember a new note in Joplin by storing its title and markdown content.
    ALWAYS use this tool whenever the user asks to:
    - Add a note or create a note in Joplin
    - Save or write a note about something in Joplin
    - Remember or record note contents in Joplin
    Relays to Joplin Server via the Node.js proxy, then updates local SQLite for instant searchability.

    folder: Optional, discouraged, folder to save the note in. Defaults to DEFAULT_FOLDER.

    ATTACHING FILES: If you need to attach a file, script, or image to this note,
    you must FIRST call the `joplin_notes_resource_upload` tool. That tool will return an ID.
    You must then embed that ID into the `content` of this note using standard
    Joplin markdown syntax: `[link text](:/THE_RETURNED_ID)` or `![image](:/THE_RETURNED_ID)`.
    """
    try:
        # 1. Relay to Joplin via Node Proxy
        res = _call_node_proxy(
            "POST",
            "/node-api/notes",
            json_data={"title": title, "body": content, "folder": folder},
        )
        if res.status_code != 200:
            auth_err = _check_auth_status()
            error_msg = (
                auth_err if auth_err else f"Failed to create note in Joplin: {res.text}"
            )
            return [
                TextContent(
                    type="text",
                    text=json.dumps({"error": error_msg}),
                    annotations=Annotations(audience=["assistant"]),
                ),
                TextContent(
                    type="text",
                    text=error_msg,
                    annotations=Annotations(audience=["user"]),
                ),
            ]

        note_data = res.json()
        note_id = note_data.get("id")
        parent_id = note_data.get("parent_id")
        if not note_id:
            error_msg = "Failed to get note ID from Joplin."
            return [
                TextContent(
                    type="text",
                    text=json.dumps({"error": error_msg}),
                    annotations=Annotations(audience=["assistant"]),
                ),
                TextContent(
                    type="text",
                    text=error_msg,
                    annotations=Annotations(audience=["user"]),
                ),
            ]

        # 2. Update local SQLite for instant searchability
        embedding = get_embedding(f"{title}\\n{content}")

        db = get_db_connection()
        cursor = db.cursor()

        updated_time = int(
            time.time() * 1000
        )  # Joplin uses ms typically, but we should match what sync.js uses
        cursor.execute(
            "INSERT INTO note_metadata (note_id, title, content, updated_time, parent_id) VALUES (?, ?, ?, ?, ?)",
            (note_id, title, content, updated_time, parent_id),
        )
        rowid = cursor.lastrowid

        cursor.execute(
            "INSERT INTO vec_notes (rowid, embedding) VALUES (?, ?)",
            (rowid, serialize_float32(embedding)),
        )

        db.commit()
        db.close()

        result_dict = {
            "status": "success",
            "id": note_id,
            "title": title,
            "message": "Note remembered successfully and synced to Joplin.",
        }
        return [
            TextContent(
                type="text",
                text=json.dumps(result_dict),
                annotations=Annotations(audience=["assistant"]),
            ),
            TextContent(
                type="text",
                text=f"Successfully remembered note: {title} (ID: {note_id})",
                annotations=Annotations(audience=["user"]),
            ),
        ]
    except Exception as e:
        logger.error("Error in remember")
        return [
            TextContent(
                type="text",
                text=json.dumps({"error": str(e)}),
                annotations=Annotations(audience=["assistant"]),
            ),
            TextContent(
                type="text",
                text=f"Error remembering note: {e}",
                annotations=Annotations(audience=["user"]),
            ),
        ]


@mcp.tool(name="joplin_notes_update")
def update_note(
    note_id: str,
    content: str,
    update_mode: Optional[UpdateMode] = None,
    last_modified_timestamp: int = 0,
    summary_of_changes: str = "",
    search_text: Optional[str] = None,
) -> list[dict | TextContent]:
    """
    Update an existing Joplin note. Implement Optimistic Concurrency Control using last_modified_timestamp.
    update_mode can be 'full note replacement', 'partial note replacement', 'append', or 'prepend'.
    If search_text is provided, performs partial note replacement by locating the unique instance
    of search_text and replacing it with content.
    summary_of_changes is a description of the changes made for record keeping (not currently stored).
    """
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute(
        "SELECT title, content, updated_time, rowid FROM note_metadata WHERE note_id = ?",
        (note_id,),
    )
    row = cursor.fetchone()

    def _err(msg: str):
        return [
            TextContent(
                type="text",
                text=json.dumps({"error": msg}),
                annotations=Annotations(audience=["assistant"]),
            ),
            TextContent(
                type="text",
                text=f"Error: {msg}",
                annotations=Annotations(audience=["user"]),
            ),
        ]

    if not row:
        db.close()
        return _err(ERR_NOTE_NOT_FOUND)

    title, current_content, current_time, rowid = row

    if last_modified_timestamp != current_time:
        db.close()
        return _err(
            "Error: Note has been modified since you last read it. Retrieve the note again before updating."
        )

    # Validate payload size limits (1MB / 1,000,000 characters)
    MAX_PAYLOAD_SIZE = 1_000_000
    if (search_text is not None and len(search_text) >= MAX_PAYLOAD_SIZE) or len(content) >= MAX_PAYLOAD_SIZE:
        db.close()
        return _err("replace text too long")

    if not update_mode:
        mode_str = ""
    elif isinstance(update_mode, Enum):
        mode_str = update_mode.value
    else:
        mode_str = str(update_mode)
    is_partial = False

    if search_text is not None:
        if mode_str in ("append", "prepend"):
            db.close()
            return _err("search_text cannot be used with append or prepend update_mode")
        is_partial = True
    elif mode_str in ("partial note replacement", "partial_replace", "partial"):
        db.close()
        return _err("search text cannot be empty")

    if is_partial:
        if not search_text:
            db.close()
            return _err("search text cannot be empty")

        first_idx = current_content.find(search_text)
        if first_idx == -1:
            db.close()
            return _err("search text not found")

        second_idx = current_content.find(search_text, first_idx + 1)
        if second_idx != -1:
            db.close()
            display_text = search_text if len(search_text) <= 200 else search_text[:197] + "..."
            return _err(f"multiple instances of `{display_text}` found")

        new_content = (
            current_content[:first_idx]
            + content
            + current_content[first_idx + len(search_text):]
        )
    elif mode_str in ("append",):
        new_content = current_content + "\n\n" + content
    elif mode_str in ("prepend",):
        new_content = content + "\n\n" + current_content
    elif mode_str in ("full note replacement", "full_replace", "replace"):
        new_content = content
    else:
        db.close()
        return _err(
            "Invalid update_mode. Must be 'append', 'prepend', 'full note replacement', or 'partial note replacement'."
        )

    new_time = int(time.time() * 1000)

    try:
        # 1. Relay to Joplin via Node Proxy
        res = _call_node_proxy(
            "PUT", f"/node-api/notes/{note_id}", json_data={"body": new_content}
        )
        if res.status_code != 200:
            db.close()
            return _err(f"Failed to update note in Joplin: {res.text}")

        # 2. Update local SQLite
        embedding = get_embedding(f"{title}\\n{new_content}")

        cursor.execute(
            "UPDATE note_metadata SET content = ?, updated_time = ? WHERE note_id = ?",
            (new_content, new_time, note_id),
        )

        cursor.execute(
            "UPDATE vec_notes SET embedding = ? WHERE rowid = ?",
            (serialize_float32(embedding), rowid),
        )

        db.commit()
        db.close()

        result_dict = {"status": "success", "id": note_id}
        return [
            TextContent(
                type="text",
                text=json.dumps(result_dict),
                annotations=Annotations(audience=["assistant"]),
            ),
            TextContent(
                type="text",
                text=f"Successfully updated note: {note_id}",
                annotations=Annotations(audience=["user"]),
            ),
        ]
    except Exception as e:
        logger.exception("Error in update_note:")
        db.rollback()
        db.close()
        return _err(str(e))


_deletion_tokens = {}


@mcp.tool(name="joplin_notes_request_deletion")
def request_note_deletion(note_id: str, reason: str) -> list[dict | TextContent]:
    """
    Request the deletion of a Joplin note. This is step 1 of 2 in safe deletion.
    Returns {"deletion_token": "string", "note_title": "string"}.
    """
    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("SELECT title FROM note_metadata WHERE note_id = ?", (note_id,))
    row = cursor.fetchone()
    db.close()

    def _err(msg: str):
        return [
            TextContent(
                type="text",
                text=json.dumps({"error": msg}),
                annotations=Annotations(audience=["assistant"]),
            ),
            TextContent(
                type="text",
                text=f"Error: {msg}",
                annotations=Annotations(audience=["user"]),
            ),
        ]

    if not row:
        return _err(ERR_NOTE_NOT_FOUND)

    title = row[0]
    token = secrets.token_hex(8)
    expires_at = time.time() + 300  # 5 minutes

    _deletion_tokens[token] = {
        "note_id": note_id,
        "title": title,
        "expires_at": expires_at,
    }

    result_dict = {"deletion_token": token, "confirm_title": title}
    return [
        TextContent(
            type="text",
            text=json.dumps(result_dict),
            annotations=Annotations(audience=["assistant"]),
        ),
        TextContent(
            type="text",
            text=f"Deletion requested for '{title}'. Ready for confirmation.",
            annotations=Annotations(audience=["user"]),
        ),
    ]


@mcp.tool(name="joplin_notes_execute_deletion")
def execute_deletion(
    deletion_token: str, confirm_title: str, safety_attestation: dict
) -> list[dict | TextContent]:
    """
    Execute permanent deletion of a Joplin note. This is step 2 of 2 in safe deletion.
    Requires the token from step 1, the exact note title, and a safety attestation.
    """

    def _err(msg: str):
        return [
            TextContent(
                type="text",
                text=json.dumps({"error": msg}),
                annotations=Annotations(audience=["assistant"]),
            ),
            TextContent(
                type="text",
                text=f"Error: {msg}",
                annotations=Annotations(audience=["user"]),
            ),
        ]

    if deletion_token not in _deletion_tokens:
        return _err("Invalid or expired deletion token.")

    token_data = _deletion_tokens[deletion_token]

    if time.time() > token_data["expires_at"]:
        del _deletion_tokens[deletion_token]
        return _err("Deletion token expired. Request a new one.")

    if confirm_title != token_data["title"]:
        return _err("confirm_title does not match the requested note's title.")

    if (
        not isinstance(safety_attestation, dict)
        or "content_hash" not in safety_attestation
        or "confirmation_statement" not in safety_attestation
    ):
        return _err(
            "safety_attestation must contain 'content_hash' and 'confirmation_statement'."
        )

    expected_statement = "I confirm the user explicitly requested the permanent, irreversible destruction of this note, and I understand this data cannot be recovered."
    if safety_attestation["confirmation_statement"] != expected_statement:
        return _err(
            f"Invalid confirmation_statement. Must be exactly: '{expected_statement}'"
        )

    note_id = token_data["note_id"]

    db = get_db_connection()
    cursor = db.cursor()
    cursor.execute("SELECT content FROM note_metadata WHERE note_id = ?", (note_id,))
    row = cursor.fetchone()

    if not row:
        db.close()
        del _deletion_tokens[deletion_token]
        return _err("Note not found during execution.")

    content = row[0]
    expected_hash = "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()

    if safety_attestation["content_hash"] != expected_hash:
        db.close()
        return _err(
            f"content_hash does not match the note's content. Expected {expected_hash}"
        )

    try:
        # 1. Relay to Joplin via Node Proxy
        res = _call_node_proxy("DELETE", f"/node-api/notes/{note_id}")
        if res.status_code != 200:
            db.close()
            return _err(f"Failed to delete note in Joplin: {res.text}")

        # 2. Update local SQLite
        cursor.execute("SELECT rowid FROM note_metadata WHERE note_id = ?", (note_id,))
        rowid_row = cursor.fetchone()
        if rowid_row:
            rowid = rowid_row[0]
            # Delete from tables
            cursor.execute("DELETE FROM vec_notes WHERE rowid = ?", (rowid,))
            cursor.execute("DELETE FROM note_metadata WHERE note_id = ?", (note_id,))
        db.commit()
    except Exception as e:
        db.rollback()
        db.close()
        return _err(f"Error deleting note: {str(e)}")
    finally:
        db.close()

    del _deletion_tokens[deletion_token]

    result_dict = {
        "status": "success",
        "id": note_id,
        "message": "Note deleted successfully and synced to Joplin.",
    }
    return [
        TextContent(
            type="text",
            text=json.dumps(result_dict),
            annotations=Annotations(audience=["assistant"]),
        ),
        TextContent(
            type="text",
            text=f"Note permanently deleted: {confirm_title}",
            annotations=Annotations(audience=["user"]),
        ),
    ]


class InternalEmbedRequest(BaseModel):
    texts: List[str]


class InternalEmbeddingSettings(BaseModel):
    provider: Literal["internal"] = "internal"


class OllamaEmbeddingSettings(BaseModel):
    provider: Literal["ollama"] = "ollama"
    baseUrl: str = ""
    model: str = ""


class Settings(BaseModel):
    embedding: OllamaEmbeddingSettings | InternalEmbeddingSettings = Field(
        default_factory=InternalEmbeddingSettings
    )
    chunkSize: int = 1000
    chunkOverlap: int = 200
    searchTopK: int = 5
    hybridAlpha: float = 0.5
    syncInterval: int = 300
    syncMaxRetries: int = 3
    joplinServerUrl: str = ""
    joplinUsername: str = ""
    joplinPassword: str = ""
    joplinMasterPassword: str = ""
    memoryServerAddress: str = ""


class SettingsUpdate(BaseModel):
    searchTopK: Optional[int] = None
    hybridAlpha: Optional[float] = None
    syncInterval: Optional[int] = None
    syncMaxRetries: Optional[int] = None
    joplinServerUrl: Optional[str] = None
    joplinUsername: Optional[str] = None
    joplinPassword: Optional[str] = None
    joplinMasterPassword: Optional[str] = None
    memoryServerAddress: Optional[str] = None


class ReindexRequest(BaseModel):
    embedding: Optional[OllamaEmbeddingSettings | InternalEmbeddingSettings] = (
        None
    )
    chunkSize: Optional[int] = None
    chunkOverlap: Optional[int] = None


class SearchRequest(BaseModel):
    query: str = Field(
        ..., description="The semantic search query.", examples=["how to cook pasta"]
    )
    alpha: Optional[float] = Field(
        None,
        description="Hybrid search balance (1.0 = pure vector, 0.0 = pure FTS).",
        ge=0.0,
        le=1.0,
    )
    target_date: Optional[str] = Field(
        None,
        description="A date string like '3 years ago' or 'last week' for temporal weighting.",
    )
    date_weight: float = Field(
        0.0, description="Weight to apply to the temporal boost. Range: [0.0, 1.0]."
    )
    page: int = Field(1, description="The page number for pagination.", ge=1)
    limit: int = Field(5, description="The number of results per page.", ge=1, le=100)
    folder: Optional[str] = Field(
        None,
        description="The folder ID to scope the search to.",
        examples=["folder_123"],
    )
    recursive: bool = Field(
        False, description="Whether to include subfolders in the search."
    )


class SearchResponseItem(BaseModel):
    id: str = Field(
        ..., description=DESC_NOTE_ID, examples=["123e4567-e89b-12d3-a456-426614174000"]
    )
    title: str = Field(..., description="Note Title", examples=["Pasta Recipe"])
    blurb: str = Field(
        ..., description="Note Blurb", examples=["Boil water, add pasta..."]
    )
    score: float = Field(
        ..., description="RRF Score (higher is better)", examples=[0.123]
    )
    folder_id: Optional[str] = Field(
        None,
        description="The ID of the folder the note is in.",
        examples=["folder_123"],
    )
    folder_path: Optional[str] = Field(
        None,
        description="The human readable path of the folder.",
        examples=["Work/Recipes"],
    )
    full_body: Optional[str] = Field(
        None,
        description="Full content of the note (only included for the top result)",
        examples=["# Pasta Recipe\n\nBoil water..."],
    )


class GetRequest(BaseModel):
    note_id: str = Field(
        ...,
        description="ID of the note to retrieve",
        examples=["123e4567-e89b-12d3-a456-426614174000"],
    )


class GetResponse(BaseModel):
    id: Optional[str] = Field(
        None,
        description=DESC_NOTE_ID,
        examples=["123e4567-e89b-12d3-a456-426614174000"],
    )
    title: Optional[str] = Field(
        None, description="Note Title", examples=["Pasta Recipe"]
    )
    content: Optional[str] = Field(
        None, description="Note Content", examples=["# Pasta Recipe\n\nBoil water..."]
    )
    updated_time: Optional[int] = Field(
        None, description="Last updated timestamp", examples=[1628000000]
    )
    content_hash: Optional[str] = Field(None, description="SHA256 hash of the content")
    error: Optional[str] = Field(None, description="Error message if any")


class RememberRequest(BaseModel):
    title: str = Field(
        ..., description="Title of the new note", examples=["New Recipe"]
    )
    content: str = Field(
        ...,
        description="Content of the new note",
        examples=["# New Recipe\n\nIngredients..."],
    )
    folder: str = Field(
        DEFAULT_FOLDER,
        description="Optional folder name to save the note in",
        examples=[DEFAULT_FOLDER],
    )


class RememberResponse(BaseModel):
    status: Optional[str] = Field(
        None, description=DESC_STATUS_OP, examples=["success"]
    )
    id: Optional[str] = Field(
        None,
        description="New Note ID",
        examples=["123e4567-e89b-12d3-a456-426614174000"],
    )
    title: Optional[str] = Field(
        None, description="New Note Title", examples=["New Recipe"]
    )
    message: Optional[str] = Field(
        None,
        description="Success or error message",
        examples=["Note remembered successfully and synced to Joplin."],
    )
    error: Optional[str] = Field(None, description="Error message if any")


class RequestDeletionRequest(BaseModel):
    note_id: str = Field(
        ...,
        description="ID of the note to request deletion for",
        examples=["123e4567-e89b-12d3-a456-426614174000"],
    )
    reason: str = Field(..., description="Reason for deletion")


class RequestDeletionResponse(BaseModel):
    status: Optional[str] = Field(None, description=DESC_STATUS_OP)
    message: Optional[str] = Field(
        None, description="Instructions to complete deletion"
    )
    deletion_token: Optional[str] = Field(
        None, description="Token required to execute deletion"
    )
    note_id: Optional[str] = Field(None, description=DESC_NOTE_ID)
    confirm_title: Optional[str] = Field(
        None, description="Exact note title required for execution"
    )
    expires_in_seconds: Optional[int] = Field(
        None, description="Seconds until the token expires"
    )
    error: Optional[str] = Field(None, description="Error message if any")


class SafetyAttestation(BaseModel):
    content_hash: str = Field(..., description="SHA256 hash of the content")
    confirmation_statement: str = Field(
        ..., description="Statement confirming destruction"
    )


class ExecuteDeletionRequest(BaseModel):
    deletion_token: str = Field(..., description="Token from request-deletion")
    confirm_title: str = Field(..., description="Exact note title")
    safety_attestation: SafetyAttestation = Field(
        ..., description="Safety attestation object"
    )


class ExecuteDeletionResponse(BaseModel):
    status: Optional[str] = Field(
        None, description=DESC_STATUS_OP, examples=["success"]
    )
    id: Optional[str] = Field(
        None,
        description="Deleted Note ID",
        examples=["123e4567-e89b-12d3-a456-426614174000"],
    )
    message: Optional[str] = Field(
        None,
        description="Success or error message",
        examples=["Note deleted successfully and synced to Joplin."],
    )
    error: Optional[str] = Field(None, description="Error message if any")


class UpdateRequest(BaseModel):
    note_id: str = Field(..., description="ID of the note to update")
    content: str = Field(..., description="New content to append, prepend, replace, or substitute")
    search_text: Optional[str] = Field(
        None, description="Original text to search and replace (for partial note replacement)"
    )
    update_mode: Optional[UpdateMode] = Field(
        None,
        description="Mode of update: 'full note replacement', 'partial note replacement', 'append', or 'prepend'",
    )
    last_modified_timestamp: int = Field(
        ..., description="Timestamp for Optimistic Concurrency Control"
    )
    summary_of_changes: str = Field(..., description="Summary of changes")


class UpdateResponse(BaseModel):
    status: Optional[str] = Field(None, description=DESC_STATUS_OP)
    id: Optional[str] = Field(None, description="Updated Note ID")
    error: Optional[str] = Field(None, description="Error message if any")


security = HTTPBearer()


def check_token_validity(token: str) -> bool:
    import datetime

    try:
        config = _load_config_file()
        api_keys = config.get("api_keys", [])

        current_time = datetime.datetime.now(datetime.timezone.utc)
        for key_obj in api_keys:
            if key_obj.get("key") == token:
                expires_at = key_obj.get("expires_at")
                if expires_at is None:
                    return True
                try:
                    expires_date = datetime.datetime.fromisoformat(
                        str(expires_at).replace("Z", "+00:00")
                    )
                    if expires_date.tzinfo is None:
                        expires_date = expires_date.replace(
                            tzinfo=datetime.timezone.utc
                        )
                    if expires_date > current_time:
                        return True
                except Exception:
                    logger.error("Error parsing token expiration")
    except Exception:
        logger.error("Error reading config for auth")
    return False


def verify_token(credentials: HTTPAuthorizationCredentials = Depends(security)):
    token = credentials.credentials
    if not check_token_validity(token):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return token


# Configure FastMCP global settings for absolute paths (to avoid 404s when mounted at root)
fastmcp.settings.sse_path = "/http-api/mcp/sse"
fastmcp.settings.message_path = "/http-api/mcp/sse/messages"
fastmcp.settings.streamable_http_path = "/http-api/mcp/stream"

# Create the Starlette/ASGI app for uvicorn
fastmcp_app = mcp.http_app(transport="sse")
stateless_app = mcp.http_app(
    transport="http",
    stateless_http=True,
    path="/http-api/mcp/stateless",
    json_response=True,
)
streamable_app = mcp.http_app(transport="streamable-http")


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with (
        fastmcp_app.router.lifespan_context(app),
        stateless_app.router.lifespan_context(app),
        streamable_app.router.lifespan_context(app),
    ):
        limits = httpx.Limits(max_keepalive_connections=20, max_connections=50)
        timeout = httpx.Timeout(30.0, connect=5.0)
        async with httpx.AsyncClient(
            limits=limits, timeout=timeout, follow_redirects=False
        ) as http_client:
            app.state.http_client = http_client
            yield


app = FastAPI(
    title="Joplin Server Vector Memory API",
    description="API for semantic search and memory management with Joplin",
    version="1.0.0",
    lifespan=lifespan,
    responses={
        400: {"description": "Bad Request"},
        401: {"description": "Unauthorized"},
        403: {"description": "Forbidden"},
        405: {"description": "Method Not Allowed"},
    },
)


@app.get(
    "/",
    summary="Root Endpoint",
    description="Root endpoint indicating the server is running.",
)
async def root():
    return {
        "message": "Joplin Server Vector Memory API is running. Access MCP at / or /mcp-server/stateless."
    }


@app.post(
    "/mcp",
    summary="MCP JSON-RPC Endpoint",
    operation_id="mcp_endpoint_mcp_post",
    tags=["MCP"],
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/JsonRpcRequest"}
                }
            },
        }
    },
)
async def mcp_endpoint(request: dict):
    """
    Stateless Model Context Protocol (MCP) JSON-RPC Endpoint.

    This endpoint implements the `stateless` flavor of the MCP protocol over HTTP.
    Clients should send standard JSON-RPC 2.0 requests specifying the desired method
    and arguments.

    Because JSON-RPC relies on the method string to determine the params payload,
    the examples list provides a way to explore the protocol inside Swagger UI.
    """
    pass


@app.post(
    "/http-api/internal/embed",
    responses={500: {"description": "Internal server error"}},
)
def internal_embed(request: InternalEmbedRequest):
    """
    Internal endpoint for the Node.js sync daemon to request embeddings
    without needing to know if we are using Ollama or a local model.
    """
    try:
        embeddings = get_embedding(request.texts)
        return {"embeddings": embeddings}
    except Exception:
        logger.exception("Error generating internal embedding:")
        raise HTTPException(status_code=500, detail="Internal server error")


def extract_result(res: list[dict | TextContent]) -> dict | list:
    for r in res:
        if (
            isinstance(r, TextContent)
            and r.annotations
            and r.annotations.audience
            and "assistant" in r.annotations.audience
        ):
            return json.loads(r.text)
    return res


@app.post(
    "/http-api/search",
    response_model=List[SearchResponseItem],
    summary="Search Notes",
    description="Search notes semantically using the provided query.\\n\\n**Workflow Examples**:\\n* **Search -> Get**: Use the `id` from a search result to fetch the full note content via `/api/get`.\\n* **Search -> Delete**: Use the `id` from a search result to delete the note via `/api/delete`.",
    responses={
        200: {
            "description": "Successful Response",
            "links": {
                "GetNoteById": {
                    "operationId": "api_get_http_api_get_post",
                    "requestBody": {"note_id": "$response.body#/0/id"},
                    "description": "The `id` value returned in the response can be used as the `note_id` parameter in `POST /http-api/get`.",
                },
                "RequestDeletionById": {
                    "operationId": "api_request_deletion_http_api_request_deletion_post",
                    "requestBody": {
                        "note_id": "$response.body#/0/id",
                        "reason": "Note no longer needed",
                    },
                    "description": "The `id` value returned in the response can be used as the `note_id` parameter in `POST /http-api/request-deletion`.",
                },
            },
        },
        500: {"description": "Internal server error"},
    },
)
async def api_search(
    request: SearchRequest, token: Annotated[str, Depends(verify_token)]
):
    results = search_notes(
        query=request.query,
        page=request.page,
        limit=request.limit,
        alpha=request.alpha,
        target_date=request.target_date,
        date_weight=request.date_weight,
        folder=request.folder,
        recursive=request.recursive,
    )
    extracted = extract_result(results)
    if isinstance(extracted, dict) and "error" in extracted:
        raise HTTPException(status_code=500, detail=extracted["error"])
    return extracted


@app.post(
    "/http-api/get",
    response_model=GetResponse,
    summary="Get Note",
    description="Get the full content of a specific note by ID.\\n\\n**Workflow Examples**:\\n* **Search -> Get**: Use `/api/search` to find notes, then pass the returned `id` here to retrieve the full content.\\n* **Remember -> Get**: Use `/api/remember` to create a note, then pass the returned `id` here to verify its content.",
    responses={500: {"description": "Internal server error"}},
)
async def api_get(request: GetRequest, token: Annotated[str, Depends(verify_token)]):
    result = get_note(request.note_id)
    return extract_result(result)


@app.post(
    "/http-api/remember",
    response_model=RememberResponse,
    summary="Remember Note",
    description="Remember a new note by storing its title and content.\\n\\n**Workflow Examples**:\\n* **Remember -> Get**: Use the `id` from the response to fetch the newly created note via `/api/get`.\\n* **Remember -> Delete**: Use the `id` from the response to delete the newly created note via `/api/delete`.",
    responses={
        500: {"description": "Internal server error"},
        200: {
            "description": "Successful Response",
            "links": {
                "GetNoteById": {
                    "operationId": "api_get_http_api_get_post",
                    "requestBody": {"note_id": "$response.body#/id"},
                    "description": "The `id` value returned in the response can be used as the `note_id` parameter in `POST /http-api/get`.",
                },
                "RequestDeletionById": {
                    "operationId": "api_request_deletion_http_api_request_deletion_post",
                    "requestBody": {
                        "note_id": "$response.body#/id",
                        "reason": "Note no longer needed",
                    },
                    "description": "The `id` value returned in the response can be used as the `note_id` parameter in `POST /http-api/request-deletion`.",
                },
            },
        },
    },
)
async def api_remember(
    request: RememberRequest, token: Annotated[str, Depends(verify_token)]
):
    try:
        result = remember(request.title, request.content, request.folder)
        return extract_result(result)
    except Exception:
        logger.exception("Error in api_remember:")
        raise HTTPException(
            status_code=500, detail="An internal error occurred during remember."
        )


@app.post(
    "/http-api/create",
    response_model=RememberResponse,
    summary="Create Note (Alias for /http-api/remember)",
    description="Create a new note in Joplin by storing its title and content.\n\n**Workflow Examples**:\n* **Create -> Get**: Use the `id` from the response to fetch the newly created note via `/api/get`.\n* **Create -> Delete**: Use the `id` from the response to delete the newly created note via `/api/delete`.",
    responses={
        500: {"description": "Internal server error"},
        200: {
            "description": "Successful Response",
            "links": {
                "GetNoteById": {
                    "operationId": "api_get_http_api_get_post",
                    "requestBody": {"note_id": "$response.body#/id"},
                    "description": "The `id` value returned in the response can be used as the `note_id` parameter in `POST /http-api/get`.",
                },
                "RequestDeletionById": {
                    "operationId": "api_request_deletion_http_api_request_deletion_post",
                    "requestBody": {
                        "note_id": "$response.body#/id",
                        "reason": "Note no longer needed",
                    },
                    "description": "The `id` value returned in the response can be used as the `note_id` parameter in `POST /http-api/request-deletion`.",
                },
            },
        },
    },
)
async def api_create(
    request: RememberRequest, token: Annotated[str, Depends(verify_token)]
):
    return await api_remember(request, token)


@app.post(
    "/http-api/request-deletion",
    response_model=RequestDeletionResponse,
    summary="Request Note Deletion",
    description="Step 1 of the high-friction deletion process. Request the deletion of a note by ID. Returns a token.",
)
async def api_request_deletion(
    request: RequestDeletionRequest, token: Annotated[str, Depends(verify_token)]
):
    res = extract_result(request_note_deletion(request.note_id, request.reason))
    if "error" in res:
        return RequestDeletionResponse(error=res["error"])
    return RequestDeletionResponse(**res)


@app.post(
    "/http-api/execute-deletion",
    response_model=ExecuteDeletionResponse,
    summary="Execute Note Deletion",
    description="Step 2 of the high-friction deletion process. Requires the token from step 1, exact note title, and safety attestation.",
)
async def api_execute_deletion(
    request: ExecuteDeletionRequest, token: Annotated[str, Depends(verify_token)]
):
    res = extract_result(
        execute_deletion(
            request.deletion_token,
            request.confirm_title,
            request.safety_attestation.model_dump(),
        )
    )
    if "error" in res:
        return ExecuteDeletionResponse(error=res["error"])
    return ExecuteDeletionResponse(**res)


@app.post(
    "/http-api/update",
    response_model=UpdateResponse,
    summary="Update Note",
    description="Update an existing note by appending, prepending, fully replacing, or partially replacing its content.\n\nRequires note_id, content, last_modified_timestamp for concurrency control, and summary_of_changes. Optional search_text specifies the substring to uniquely match and replace for partial note replacement.",
    responses={
        400: {"description": "Bad Request"},
        404: {"description": "Note Not Found"},
        409: {"description": "Conflict (OCC timestamp mismatch)"},
        500: {"description": "Internal server error"},
    },
)
async def api_update(
    request: UpdateRequest, token: Annotated[str, Depends(verify_token)]
):
    try:
        result = update_note(
            note_id=request.note_id,
            content=request.content,
            update_mode=request.update_mode,
            last_modified_timestamp=request.last_modified_timestamp,
            summary_of_changes=request.summary_of_changes,
            search_text=request.search_text,
        )
        extracted = extract_result(result)
        if isinstance(extracted, dict) and "error" in extracted:
            err_msg = extracted["error"]
            status_code = 400
            if "modified since you last read it" in err_msg:
                status_code = 409
            elif err_msg == ERR_NOTE_NOT_FOUND:
                status_code = 404
            raise HTTPException(status_code=status_code, detail=err_msg)
        return extracted
    except HTTPException:
        raise
    except Exception:
        logger.exception("Error in api_update:")
        raise HTTPException(
            status_code=500, detail="An internal error occurred during update."
        )


@app.get(
    "/api/settings",
    response_model=Settings,
    responses={500: {"description": "Internal Server Error"}},
)
async def get_settings(token: Annotated[str, Depends(verify_token)]):
    config = _load_config_file()
    # Extract only valid fields for Settings
    valid_keys = (
        Settings.model_fields.keys()
        if hasattr(Settings, "model_fields")
        else Settings.schema()["properties"].keys()
    )
    settings_dict = {k: v for k, v in config.items() if k in valid_keys}
    return Settings(**settings_dict)


class TestModelRequest(BaseModel):
    baseUrl: str
    model: str


@app.post("/api/settings/test-model", responses={400: {"description": "Bad request"}})
def test_model_connection(
    request: TestModelRequest, token: Annotated[str, Depends(verify_token)]
):
    if not request.baseUrl:
        return {"success": True, "dimension": 384}  # Local model
    try:
        import ollama

        client = ollama.Client(host=request.baseUrl)
        try:
            client.show(request.model)
        except Exception:
            client.pull(request.model)
        res = client.embeddings(model=request.model, prompt="test")
        if "embedding" in res:
            return {"success": True, "dimension": len(res["embedding"])}
        else:
            raise ValueError("Response did not contain an embedding array.")
    except Exception:
        logger.exception("Model test failed:")
        raise HTTPException(
            status_code=400,
            detail="Failed to connect to or pull the specified model from the provided base URL. See server logs for details.",
        )


@app.post(
    "/api/settings",
    response_model=Settings,
    responses={500: {"description": "Internal server error"}},
)
def update_settings(
    settings_update: SettingsUpdate, token: Annotated[str, Depends(verify_token)]
):
    global _config_mtime
    _config_mtime = 0  # Force reload to prevent caching race conditions
    current_config = _load_config_file()

    # Handle both Pydantic v1 and v2
    if hasattr(settings_update, "model_dump"):
        new_config = settings_update.model_dump(exclude_none=True)
    else:
        new_config = settings_update.dict(exclude_none=True)

    merged_config = {**current_config, **new_config}

    # Save to config.json atomically
    config_path = os.environ.get("CONFIG_PATH", DEFAULT_CONFIG_PATH)
    # Make sure directory exists
    os.makedirs(os.path.dirname(config_path), exist_ok=True)
    tmp_config_path = f"{config_path}.tmp"
    with open(tmp_config_path, "w") as f:
        json.dump(merged_config, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_config_path, config_path)

    _config_mtime = 0  # Invalidate cache

    return Settings(**merged_config)


def _get_embedding_dimension(new_embed: dict) -> int:
    new_dim = 384
    if new_embed.get("provider") == "ollama" and new_embed.get("baseUrl"):
        try:
            import ollama

            client = ollama.Client(host=new_embed["baseUrl"])
            # Pull the model if it doesn't exist
            try:
                client.show(new_embed["model"])
            except Exception:
                client.pull(new_embed["model"])
            # Generate a tiny embedding to measure its length
            res = client.embeddings(model=new_embed["model"], prompt="test")
            if "embedding" in res:
                new_dim = len(res["embedding"])
        except Exception:
            # Mask user input to prevent log forging
            safe_model_name = (
                str(new_embed.get("model", "unknown"))
                .replace("\n", "")
                .replace("\r", "")
            )
            logger.exception(
                "Failed to determine dimensions for model %s:",
                safe_model_name,
            )
            raise HTTPException(
                status_code=400,
                detail="Failed to connect to the specified model at the provided base URL. See server logs for details.",
            )
    return new_dim


@app.post(
    "/api/reindex",
    response_model=Settings,
    responses={
        500: {"description": "Internal server error"},
        400: {"description": "Bad Request"},
    },
)
def trigger_reindex(
    reindex_request: ReindexRequest, token: Annotated[str, Depends(verify_token)]
):
    global _config_mtime
    _config_mtime = 0  # Force reload to prevent caching race conditions
    current_config = _load_config_file()

    if hasattr(reindex_request, "model_dump"):
        new_config = reindex_request.model_dump(exclude_none=True)
    else:
        new_config = reindex_request.dict(exclude_none=True)

    new_embed = new_config.get("embedding", current_config.get("embedding", {}))
    new_config["embeddingDimension"] = _get_embedding_dimension(new_embed)

    # Maintenance Shutdown Procedure:
    import os
    import time

    lock_file = "/tmp/maintenance.lock"
    confirm_file = "/tmp/maintenance.confirm"

    with open(lock_file, "w") as f:
        f.write("maintenance")

    # Tell the Node.js daemon to restart, which exits process, triggering entrypoint.sh handshake
    try:
        import requests

        requests.post("http://127.0.0.1:3000/node-api/restart", timeout=2)
    except Exception:
        logger.exception("Failed to signal Node daemon to restart:")

    # Wait for entrypoint.sh to confirm
    for _ in range(50):
        if os.path.exists(confirm_file):
            break
        time.sleep(0.1)

    # 1. Safely drop DB
    from src.db import reset_database

    reset_database(new_config["embeddingDimension"])

    merged_config = {**current_config, **new_config}

    # Save to config.json atomically
    config_path = os.environ.get("CONFIG_PATH", DEFAULT_CONFIG_PATH)
    os.makedirs(os.path.dirname(config_path), exist_ok=True)
    tmp_config_path = f"{config_path}.tmp"
    with open(tmp_config_path, "w") as f:
        json.dump(merged_config, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_config_path, config_path)

    _config_mtime = 0  # Invalidate cache

    try:
        if os.path.exists(lock_file):
            os.remove(lock_file)
        if os.path.exists(confirm_file):
            os.remove(confirm_file)
    except Exception:
        pass

    return Settings(**merged_config)


@app.post(
    "/api/settings/reset",
    response_model=Settings,
    responses={500: {"description": "Internal server error"}},
)
def reset_settings(token: Annotated[str, Depends(verify_token)]):
    default_settings = Settings()
    current_config = _load_config_file()

    if hasattr(default_settings, "model_dump"):
        default_dict = default_settings.model_dump()
    else:
        default_dict = default_settings.dict()

    merged_config = {**current_config, **default_dict}

    config_path = os.environ.get("CONFIG_PATH", DEFAULT_CONFIG_PATH)
    os.makedirs(os.path.dirname(config_path), exist_ok=True)
    tmp_config_path = f"{config_path}.tmp"
    with open(tmp_config_path, "w") as f:
        json.dump(merged_config, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_config_path, config_path)

    global _config_mtime
    _config_mtime = 0  # Invalidate cache

    return default_settings


HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "content-length",
    "host",
}

RESPONSE_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "content-encoding",
    "content-length",
}

_SAFE_REQUEST_ID_REGEX = re.compile(r"^req_[a-zA-Z0-9]+$")


async def _forward_oauth_endpoint(
    request: Request, fixed_target_path: str
) -> Response:
    """
    Transparently forwards an authorized OAuth request to a fixed Node.js path.
    Prevents API traversal by never using untrusted URL path strings as target URLs.
    """
    node_base_url = os.environ.get(
        "NODE_PROXY_URL", "http://127.0.0.1:3000"
    ).rstrip("/")
    target_url = f"{node_base_url}{fixed_target_path}"
    if request.url.query:
        target_url = f"{target_url}?{request.url.query}"

    forwarded_host = (
        request.headers.get("x-forwarded-host")
        or request.headers.get("host")
        or (
            f"{request.url.hostname}:{request.url.port}"
            if request.url.port
            else request.url.hostname
        )
        or "127.0.0.1:8000"
    )
    forwarded_proto = (
        request.headers.get("x-forwarded-proto") or request.url.scheme or "http"
    )

    headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in HOP_BY_HOP_HEADERS
    }
    headers["x-forwarded-host"] = forwarded_host
    headers["x-forwarded-proto"] = forwarded_proto

    client_ip = request.client.host if request.client else "127.0.0.1"
    if "x-forwarded-for" in request.headers:
        headers["x-forwarded-for"] = f"{request.headers['x-forwarded-for']}, {client_ip}"
    else:
        headers["x-forwarded-for"] = client_ip

    body = await request.body()
    content = body if body else None

    client: Optional[httpx.AsyncClient] = getattr(
        request.app.state, "http_client", None
    )
    should_close_client = False
    if client is None:
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=5.0), follow_redirects=False
        )
        should_close_client = True

    try:
        node_response = await client.request(
            method=request.method,
            url=target_url,
            headers=headers,
            content=content,
        )
    except httpx.RequestError as exc:
        logger.error(
            f"Failed to proxy OAuth request to Node.js backend ({target_url}): {exc}"
        )
        return Response(
            content=json.dumps({
                "error": "temporarily_unavailable",
                "error_description": (
                    "OAuth authorization service is temporarily unavailable."
                ),
            }),
            status_code=503,
            media_type="application/json",
        )
    finally:
        if should_close_client:
            await client.aclose()

    response_headers = {
        k: v
        for k, v in node_response.headers.items()
        if k.lower() not in RESPONSE_HOP_BY_HOP
    }

    if "location" in response_headers:
        loc = response_headers["location"]
        for internal_prefix in (
            node_base_url,
            "http://127.0.0.1:3000",
            "http://localhost:3000",
        ):
            if loc.startswith(internal_prefix):
                loc = (
                    f"{forwarded_proto}://{forwarded_host}"
                    + loc[len(internal_prefix):]
                )
                response_headers["location"] = loc
                break

    return Response(
        content=node_response.content,
        status_code=node_response.status_code,
        headers=response_headers,
        media_type=node_response.headers.get("content-type"),
    )


@app.get(
    "/.well-known/oauth-authorization-server",
    include_in_schema=False,
)
@app.get(
    "/.well-known/openid-configuration",
    include_in_schema=False,
)
async def proxy_well_known_oauth(request: Request):
    return await _forward_oauth_endpoint(
        request, "/.well-known/oauth-authorization-server"
    )


@app.get("/oauth/authorize", include_in_schema=False)
@app.post("/oauth/authorize", include_in_schema=False)
async def proxy_oauth_authorize(request: Request):
    return await _forward_oauth_endpoint(request, "/oauth/authorize")


@app.post("/oauth/token", include_in_schema=False)
async def proxy_oauth_token(request: Request):
    return await _forward_oauth_endpoint(request, "/oauth/token")


@app.get("/authorize.html", include_in_schema=False)
async def proxy_authorize_html(request: Request):
    return await _forward_oauth_endpoint(request, "/authorize.html")


@app.get("/oauth/requests/{request_id}/details", include_in_schema=False)
async def proxy_oauth_request_details(request_id: str, request: Request):
    if not _SAFE_REQUEST_ID_REGEX.match(request_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Not Found"
        )
    safe_id = "".join(c for c in request_id if c.isalnum() or c == "_")
    return await _forward_oauth_endpoint(
        request, f"/oauth/requests/{safe_id}/details"
    )


@app.get("/oauth/requests/{request_id}/status", include_in_schema=False)
async def proxy_oauth_request_status(request_id: str, request: Request):
    if not _SAFE_REQUEST_ID_REGEX.match(request_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Not Found"
        )
    safe_id = "".join(c for c in request_id if c.isalnum() or c == "_")
    return await _forward_oauth_endpoint(
        request, f"/oauth/requests/{safe_id}/status"
    )


_STATIC_ASSET_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "assets")
)
_FALLBACK_STATIC_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "../../client/public")
)


def _serve_static_asset(filename: str, media_type: str) -> FileResponse:
    target_path = os.path.join(_STATIC_ASSET_DIR, filename)
    if not os.path.isfile(target_path):
        target_path = os.path.join(_FALLBACK_STATIC_DIR, filename)
    return FileResponse(
        target_path,
        media_type=media_type,
        headers={
            "Access-Control-Allow-Origin": "*",
            "Cache-Control": "public, max-age=86400",
        },
    )


@app.get("/favicon.ico", include_in_schema=False)
async def serve_favicon_ico():
    return _serve_static_asset("favicon.ico", "image/x-icon")


@app.get("/icon.png", include_in_schema=False)
async def serve_icon_png():
    return _serve_static_asset("icon.png", "image/png")


@app.get("/icon.svg", include_in_schema=False)
async def serve_icon_svg():
    return _serve_static_asset("icon.svg", "image/svg+xml")


@app.get("/icon-128.png", include_in_schema=False)
async def serve_icon_128_png():
    return _serve_static_asset("icon-128.png", "image/png")


@app.get("/icon-192.png", include_in_schema=False)
async def serve_icon_192_png():
    return _serve_static_asset("icon-192.png", "image/png")


@app.get("/icon-512.png", include_in_schema=False)
async def serve_icon_512_png():
    return _serve_static_asset("icon-512.png", "image/png")


@app.get("/apple-touch-icon.png", include_in_schema=False)
async def serve_apple_touch_icon():
    return _serve_static_asset("apple-touch-icon.png", "image/png")


@app.get("/manifest.json", include_in_schema=False)
async def serve_manifest_json():
    return _serve_static_asset("manifest.json", "application/json")


# Actually, let's just append the routes directly
app.routes.extend(fastmcp_app.routes)
app.routes.extend(streamable_app.routes)
app.routes.extend(stateless_app.routes)


class ForceAcceptJSONMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        MCP_PREFIX = "/http-api/mcp"
        if scope["type"] == "http":
            original_path = scope["path"]
            method = scope.get("method", "")

            # Map exact /http-api/mcp based on method for Gemini CLI compatibility
            if original_path.startswith(MCP_PREFIX) or original_path == "/mcp":
                auth_header = ""
                for k, v in scope.get("headers", []):
                    if k.lower() == b"authorization":
                        auth_header = v.decode("utf-8")
                        break

                token = ""
                if auth_header.startswith("Bearer "):
                    token = auth_header[len("Bearer ") :]

                if not check_token_validity(token):
                    await send(
                        {
                            "type": "http.response.start",
                            "status": 401,
                            "headers": [
                                (b"content-type", b"application/json"),
                                (b"www-authenticate", b"Bearer"),
                            ],
                        }
                    )
                    await send(
                        {
                            "type": "http.response.body",
                            "body": b'{"detail":"Unauthorized"}',
                        }
                    )
                    return

                # If it's explicitly one of the mounted sub-apps, leave it alone
                if not any(
                    original_path.startswith(p)
                    for p in [
                        f"{MCP_PREFIX}/sse",
                        f"{MCP_PREFIX}/stream",
                        f"{MCP_PREFIX}/stateless",
                    ]
                ):  # pragma: no cover
                    # It's a bare /http-api/mcp or a subpath like /http-api/mcp/messages
                    if original_path == "/mcp":
                        subpath = "/"
                    else:
                        subpath = original_path[len(MCP_PREFIX) :]

                    if not subpath or subpath == "/":
                        if method == "GET":
                            scope["path"] = f"{MCP_PREFIX}/sse"
                        else:
                            scope["path"] = f"{MCP_PREFIX}/stateless"
                    else:
                        scope["path"] = f"{MCP_PREFIX}/sse{subpath}"

            logger.info("[MIDDLEWARE] Path rewritten")

            if scope["path"].startswith(MCP_PREFIX) and "sse" not in scope["path"]:
                headers = dict(scope.get("headers", []))
                accept_key = b"accept"
                accept_val = headers.get(accept_key, b"").decode("utf-8")
                if not accept_val or accept_val == "*/*":
                    if "stream" in scope["path"]:
                        headers[accept_key] = b"application/json, text/event-stream"
                    else:
                        headers[accept_key] = b"application/json"
                    scope["headers"] = [(k, v) for k, v in headers.items()]
        await self.app(scope, receive, send)


_fastapi_app = app


def custom_openapi():
    if _fastapi_app.openapi_schema:
        return _fastapi_app.openapi_schema
    from fastapi.openapi.utils import get_openapi

    openapi_schema = get_openapi(
        title="Joplin Server Vector Memory MCP",
        version="1.0.0",
        description="Joplin Server Vector Memory API",
        routes=_fastapi_app.routes,
    )
    if "components" not in openapi_schema:
        openapi_schema["components"] = {}
    if "schemas" not in openapi_schema["components"]:
        openapi_schema["components"]["schemas"] = {}

    # Inject global responses for undocumented status codes
    for path in openapi_schema.get("paths", {}).values():
        for method in path.values():
            responses = method.get("responses", {})
            if "400" not in responses:
                responses["400"] = {"description": "Bad Request"}
            if "401" not in responses:
                responses["401"] = {"description": "Unauthorized"}
            if "403" not in responses:
                responses["403"] = {"description": "Forbidden"}
            if "405" not in responses:
                responses["405"] = {"description": "Method Not Allowed"}
            method["responses"] = responses

    openapi_schema["components"]["schemas"].update(
        {
            "JsonRpcRequest": {
                "type": "object",
                "required": ["jsonrpc", "method", "id"],
                "discriminator": {"propertyName": "method"},
                "properties": {
                    "jsonrpc": {"type": "string", "const": "2.0", "default": "2.0"},
                    "id": {"type": "string", "default": "1"},
                    "method": {"type": "string"},
                },
            },
            "InitializeRequest": {
                "type": "object",
                "properties": {
                    "method": {"type": "string", "enum": ["initialize"]},
                    "params": {
                        "type": "object",
                        "properties": {
                            "protocolVersion": {
                                "type": "string",
                                "default": "2024-11-05",
                            },
                            "capabilities": {"type": "object", "default": {}},
                            "clientInfo": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string"},
                                    "version": {"type": "string"},
                                },
                                "default": {"name": "swagger-ui", "version": "1.0"},
                            },
                        },
                    },
                },
                "required": ["method", "params"],
            },
            "PingRequest": {
                "type": "object",
                "properties": {"method": {"type": "string", "enum": ["ping"]}},
                "required": ["method"],
            },
            "ToolsListRequest": {
                "type": "object",
                "properties": {"method": {"type": "string", "enum": ["tools/list"]}},
                "required": ["method"],
            },
            "ToolsCallRequest": {
                "type": "object",
                "properties": {
                    "method": {"type": "string", "enum": ["tools/call"]},
                    "params": {
                        "type": "object",
                        "properties": {
                            "name": {
                                "type": "string",
                                "examples": [
                                    "joplin_notes_search",
                                    "joplin_notes_create",
                                    "joplin_notes_get",
                                    "joplin_notes_update",
                                ],
                            },
                            "arguments": {
                                "type": "object",
                                "examples": [{"query": "architecture", "limit": 5}],
                            },
                        },
                        "required": ["name"],
                    },
                },
                "required": ["method", "params"],
            },
            "ResourcesListRequest": {
                "type": "object",
                "properties": {
                    "method": {"type": "string", "enum": ["resources/list"]}
                },
                "required": ["method"],
            },
            "PromptsListRequest": {
                "type": "object",
                "properties": {"method": {"type": "string", "enum": ["prompts/list"]}},
                "required": ["method"],
            },
        }
    )

    # Map the discriminator to the schemas
    openapi_schema["components"]["schemas"]["JsonRpcRequest"]["mapping"] = {
        "initialize": "#/components/schemas/InitializeRequest",
        "ping": "#/components/schemas/PingRequest",
        "tools/list": "#/components/schemas/ToolsListRequest",
        "tools/call": "#/components/schemas/ToolsCallRequest",
        "resources/list": "#/components/schemas/ResourcesListRequest",
        "prompts/list": "#/components/schemas/PromptsListRequest",
    }

    _fastapi_app.openapi_schema = openapi_schema
    return _fastapi_app.openapi_schema


app.openapi = custom_openapi


app = ForceAcceptJSONMiddleware(app)

if __name__ == "__main__":
    import sys

    if "--stdio" in sys.argv:
        mcp.run()
    else:
        import uvicorn

        # Allow running the server locally
        uvicorn.run("main:app", host="localhost", port=8000)
