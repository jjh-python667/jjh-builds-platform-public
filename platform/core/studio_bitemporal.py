"""Studio fact synthesis backed by the Phase 3.5 bitemporal graph."""

from hashlib import sha256

from .bitemporal_kg import BitemporalFacts
from .studio_storage import canonical


def synthesize(facts):
    """Build memory views of current facts, with stable ordering and content IDs."""
    user = ["# User preferences", ""]
    memory = ["# Project memory", ""]
    for row in sorted(facts, key=lambda item: (item["predicate"], item["subject"], item["id"])):
        destination = user if row["predicate"] == "preference" else memory
        note = row["value"].replace("\r", " ").replace("\n", " ").strip()
        note = "".join("\\" + char if char in "\\<>[]" or char == chr(96) else char for char in note)
        source = sha256(canonical([row["id"], row["transaction_from"], row["source_refs"]])).hexdigest()[:12]
        destination.append(f"- **{row['subject']} / {row['predicate']}** {note} (fact {source})")
    return {"USER.md": "\n".join(user) + "\n", "MEMORY.md": "\n".join(memory) + "\n"}
