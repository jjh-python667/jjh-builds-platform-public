"""Tenant-local, offline document extraction and BM25/dense rank fusion."""

from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from math import isfinite
from pathlib import Path, PurePosixPath
import re
import sqlite3
from struct import pack, unpack
from xml.etree import ElementTree
from zipfile import ZipFile

from .ai_project_memory import _safe_relative, _sensitive_path
from .quota_router import checked_quota_path
from .service import APIError
from .studio_security import contains_sensitive_content, validate_scope_id
from .studio_storage import canonical, read_plain


FILE_LIMIT = 2 * 1024 * 1024
TEXT_LIMIT = 22_000
CHUNK = 1200
OVERLAP = 120
DOCUMENT_LIMIT = 128
_WORD = re.compile(r"[\u3400-\u9fff]+|[^\W\u3400-\u9fff]+")
_WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_FORMAT = "<1024f"
_UNSAFE_SEGMENT = re.compile(r'[<>:"|?*]|^(?:con|nul|prn|aux|com[1-9]|lpt[1-9])(?:\.|$)', re.I)


@dataclass(frozen=True)
class ProjectScope:
    workspace: str
    account: str
    project: str

    def __post_init__(self):
        for item in self.values:
            validate_scope_id(item)

    @property
    def values(self):
        return self.workspace, self.account, self.project

    @property
    def namespace(self):
        return sha256(canonical(self.values)).hexdigest()


def project_relative(value):
    if (not isinstance(value, str) or not _safe_relative(value) or _sensitive_path(value)
            or any(not part or part.startswith(".") or part.endswith((" ", ".")) or _UNSAFE_SEGMENT.search(part)
                   for part in value.split("/"))
            or PurePosixPath(value).is_absolute()):
        raise APIError(400, "STUDIO_INVALID_PROJECT_PATH")
    return value


def _docx(raw):
    with ZipFile(BytesIO(raw)) as archive:
        entries = archive.infolist()
        documents = [entry for entry in entries if entry.filename == "word/document.xml"]
        if len(entries) > 512 or len(documents) != 1 or documents[0].file_size > FILE_LIMIT:
            raise ValueError("Invalid DOCX")
        with archive.open(documents[0]) as entry:
            xml = entry.read(FILE_LIMIT + 1)
    # Accept UTF-8 XML with no DTD or entity definitions. No other part is fetched.
    decoded = xml.decode("utf-8-sig")
    if "<!" in decoded or len(xml) > FILE_LIMIT:
        raise ValueError("Unsafe DOCX")
    document = ElementTree.fromstring(decoded)
    return "\n".join(
        "".join(node.text or "" for node in para.iter(_WORD_NS + "t"))
        for para in document.iter(_WORD_NS + "p")
    )


def _pdf(raw):
    try:
        from pypdf import Configuration, PdfReader, apply_configuration
    except ImportError:
        raise APIError(503, "STUDIO_PDF_PARSER_UNAVAILABLE") from None
    config = Configuration(
        maximum_declared_stream_length=FILE_LIMIT, array_based_stream_maximum_output_length=FILE_LIMIT,
        jbig2_maximum_output_length=FILE_LIMIT, lzw_maximum_output_length=FILE_LIMIT,
        run_length_maximum_output_length=FILE_LIMIT, zlib_maximum_output_length=FILE_LIMIT,
        zlib_maximum_recovery_input_length=0, jbig2dec_binary=None,
        page_tree_maximum_entries=64, page_tree_maximum_depth=12,
        stream_decoding_work_maximum_length=8 * FILE_LIMIT, xform_maximum_invocations_per_extraction=96,
    )
    with apply_configuration(config):
        reader = PdfReader(BytesIO(raw), strict=True, xref_stream_maximum_entries=4096)
        if reader.is_encrypted or len(reader.pages) > 32:
            raise ValueError("Unsupported PDF")
        parts = []
        size = 0
        for page in reader.pages:
            part = page.extract_text()
            size += len(part)
            if size > TEXT_LIMIT:
                raise ValueError("PDF text limit")
            parts.append(part)
        return "\n".join(parts)


def parse_document(path, raw):
    if len(raw) > FILE_LIMIT:
        raise APIError(400, "STUDIO_DOCUMENT_TOO_LARGE")
    extension = Path(path).suffix.casefold()
    try:
        if extension in (".txt", ".md", ".csv", ".json", ".log"):
            text = raw.decode("utf-8-sig")
        elif extension == ".docx":
            text = _docx(raw)
        elif extension == ".pdf":
            text = _pdf(raw)
        else:
            raise APIError(400, "STUDIO_DOCUMENT_FORMAT")
    except APIError:
        raise
    except Exception:
        raise APIError(400, "STUDIO_DOCUMENT_INVALID") from None
    if (not text.strip() or len(text) > TEXT_LIMIT
            or any(not c.isprintable() and c not in "\t\r\n" for c in text)):
        raise APIError(400, "STUDIO_DOCUMENT_INVALID")
    return text


def lexical_terms(text):
    for word in _WORD.findall(text.casefold()):
        if "\u3400" <= word[0] <= "\u9fff" and len(word) > 1:
            yield from (word[i:i + 2] for i in range(len(word) - 1))
        else:
            yield word


def reciprocal_rank_fusion(*rankings, constant=60):
    scored = {}
    for ranking in rankings:
        for rank, item in enumerate(dict.fromkeys(ranking), 1):
            scored[item] = scored.get(item, 0.0) + 1.0 / (constant + rank)
    return sorted(scored, key=lambda item: (-scored[item], item))


class ProjectKnowledge:
    def __init__(self, root, scope: ProjectScope, provenance, embed):
        self.scope = scope
        self.db = checked_quota_path(root / scope.namespace / "knowledge.sqlite3")
        self.provenance = provenance
        self.embed = embed

    def _connect(self):
        self.db.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(checked_quota_path(self.db), timeout=4)
        conn.row_factory = sqlite3.Row
        try:
            conn.executescript("""
                PRAGMA foreign_keys=ON;
                CREATE TABLE IF NOT EXISTS docs (
                    id TEXT PRIMARY KEY, path TEXT NOT NULL UNIQUE, digest TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chunks (
                    id INTEGER PRIMARY KEY, document TEXT NOT NULL REFERENCES docs(id), body TEXT NOT NULL,
                    vector BLOB NOT NULL, digest TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS chunks_document ON chunks(document);
                CREATE VIRTUAL TABLE IF NOT EXISTS lex USING fts5(terms, tokenize='unicode61');
            """)
        except BaseException:
            conn.close()
            raise
        return conn

    def index(self, project, relative, *, refs=(), forbidden=(), authorize=lambda: None):
        relative = project_relative(relative)
        authorize()
        try:
            raw = read_plain(project / relative, FILE_LIMIT)
        except (OSError, ValueError):
            raise APIError(400, "STUDIO_DOCUMENT_INVALID") from None
        text = parse_document(relative, raw)
        if contains_sensitive_content((relative, text), forbidden=forbidden):
            raise APIError(400, "STUDIO_SECRET_DETECTED")
        chunks = [text[start:start + CHUNK] for start in range(0, max(1, len(text) - OVERLAP), CHUNK - OVERLAP)]
        chunks = [chunk for chunk in chunks if chunk.strip()]
        vectors = self.embed(chunks)
        digest = sha256(raw).hexdigest()
        revision_id = "doc_" + sha256(canonical([self.scope.namespace, relative, digest])).hexdigest()
        current_forbidden = authorize() or ()
        if contains_sensitive_content((relative, text), forbidden=(*forbidden, *current_forbidden)):
            raise APIError(400, "STUDIO_SECRET_DETECTED")
        self.provenance.register(
            kind="document", record_id=revision_id, workspace_id=self.scope.workspace, account_id=self.scope.account,
            privacy="local_only", source_refs=list(refs), content_sha256=digest, strict_revision=True,
        )
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            old = conn.execute("SELECT id FROM docs WHERE path=?", (relative,)).fetchone()
            if old:
                conn.execute("DELETE FROM lex WHERE rowid IN (SELECT id FROM chunks WHERE document=?)", (old["id"],))
                conn.execute("DELETE FROM chunks WHERE document=?", (old["id"],))
                conn.execute("DELETE FROM docs WHERE id=?", (old["id"],))
            elif conn.execute("SELECT count(*) FROM docs").fetchone()[0] >= DOCUMENT_LIMIT:
                raise APIError(409, "STUDIO_DOCUMENT_LIMIT")
            conn.execute("INSERT INTO docs VALUES(?,?,?)", (revision_id, relative, digest))
            try:
                for chunk, vector in zip(chunks, vectors, strict=True):
                    row = conn.execute("INSERT INTO chunks(document, body, vector, digest) VALUES(?,?,?,?)", (
                        revision_id, chunk, pack(_FORMAT, *vector), sha256(chunk.encode()).hexdigest(),
                    ))
                    conn.execute("INSERT INTO lex(rowid, terms) VALUES(?,?)", (row.lastrowid, " ".join(lexical_terms(chunk))))
            except (TypeError, ValueError):
                raise APIError(503, "AI_CHANNEL_EMBEDDING_UNAVAILABLE") from None
        return {"file": relative, "chunks": len(chunks), "source_refs": [{"kind": "document", "id": revision_id}]}

    def retrieve(self, query, *, forbidden=(), limit=6):
        if contains_sensitive_content(query, forbidden=forbidden):
            raise APIError(400, "STUDIO_SECRET_DETECTED")
        terms = list(dict.fromkeys(lexical_terms(query)))[:24]
        lex_query = " OR ".join('"' + term + '"' for term in terms)
        with closing(self._connect()) as conn:
            conn.execute("BEGIN")
            if not conn.execute("SELECT 1 FROM chunks LIMIT 1").fetchone():
                return []
            query_vector, = self.embed([query])
            lexical = conn.execute(
                "SELECT rowid FROM lex WHERE lex MATCH ? ORDER BY bm25(lex), rowid LIMIT 30", (lex_query,)
            ).fetchall() if terms else []
            dense = []
            for row in conn.execute("SELECT id, vector FROM chunks"):
                vector = unpack(_FORMAT, row["vector"])
                similarity = sum(a * b for a, b in zip(vector, query_vector, strict=True))
                if not isfinite(similarity):
                    raise APIError(503, "AI_CHANNEL_EMBEDDING_UNAVAILABLE")
                dense.append((similarity, row["id"]))
            dense.sort(key=lambda hit: (-hit[0], hit[1]))
            ranked = reciprocal_rank_fusion([r["rowid"] for r in lexical], [hit[1] for hit in dense[:30]])
            hits = []
            for row_id in ranked[:limit]:
                row = conn.execute("""
                    SELECT c.body, c.digest AS chunk_digest, d.* FROM chunks c JOIN docs d ON c.document=d.id
                    WHERE c.id=?
                """, (row_id,)).fetchone()
                record = self.provenance.get("document", row["id"], workspace_id=self.scope.workspace,
                                             account_id=self.scope.account)
                if (not record or record["privacy"] != "local_only" or record["content_sha256"] != row["digest"]
                        or sha256(row["body"].encode()).hexdigest() != row["chunk_digest"]):
                    raise APIError(403, "FORBIDDEN")
                _, refs = self.provenance.resolve_and_inherit(
                    self.scope.workspace, self.scope.account, [{"kind": "document", "id": row["id"]}],
                    strict_revision=True,
                )
                hit = {"file": row["path"], "text": row["body"], "source": refs[0]}
                if contains_sensitive_content(hit, forbidden=forbidden):
                    raise APIError(502, "STUDIO_SECRET_DETECTED")
                hits.append(hit)
        return hits
