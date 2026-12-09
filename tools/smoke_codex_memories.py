"""Read-only source smoke: local Markdown -> volatile SQLite -> bounded retrieval.

No model calls, network, or persistent source copies. Only metadata is reported.
This probes an import design; it is not the production Experience Core adapter.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path

SECRET_PATTERNS = {
    "private_key": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    "credential_token": re.compile(
        r"\b(?:sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"
    ),
    "credential_assignment": re.compile(
        r"(?im)(?:password|passwd|api[_-]?key|access[_-]?token|密码|密钥)\s*[:=：]\s*[\"']?[^\s\"'`<>]{8,}"
    ),
}


def classify(path: Path) -> str:
    if path.parts[0] == "rollout_summaries":
        return "conversation_summary"
    return {
        "MEMORY.md": "consolidated_memory",
        "memory_summary.md": "memory_index",
        "raw_memories.md": "extracted_memory_aggregate",
    }.get(path.name, "supporting_markdown")


def ingest(db: sqlite3.Connection, key: str, digest: str, body: str, restricted: bool) -> str:
    existing = db.execute("SELECT digest FROM docs WHERE path = ?", (key,)).fetchone()
    if existing:
        if existing[0] != digest:
            raise ValueError("SOURCE_CHANGED")
        return "reused"
    db.execute("INSERT INTO docs VALUES (?, ?, ?, ?)", (key, digest, body, int(restricted)))
    return "created"


def bounded_search(
    db: sqlite3.Connection, query: str, limit: int = 5, budget: int = 1200
) -> list[dict]:
    """Literal substring lookup; character budget, NOT a model tokenizer."""
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    rows = db.execute(
        "SELECT path, digest, body FROM docs WHERE restricted = 0 "
        "AND body LIKE ? ESCAPE '\\' ORDER BY path LIMIT ?",
        (f"%{escaped}%", limit),
    )
    result = []
    remaining = budget
    for key, digest, body in rows:
        if remaining <= 0:
            break
        start = max(0, body.casefold().find(query.casefold()) - 40)
        excerpt = body[start : start + min(240, remaining)]
        remaining -= len(excerpt)
        result.append({"path": key, "digest": digest, "snippet": excerpt})
    return result


def run(source: Path) -> dict:
    source = source.resolve(strict=True)
    if not source.is_dir():
        raise ValueError("SOURCE_NOT_DIRECTORY")
    records = []
    ignored = Counter()
    digest_paths = defaultdict(list)
    db = sqlite3.connect(":memory:")
    db.execute("PRAGMA temp_store=MEMORY")
    db.execute(
        "CREATE TABLE docs(path TEXT PRIMARY KEY, digest TEXT, body TEXT, restricted INTEGER)"
    )
    checks = []
    try:
        # Follow no directory links/junctions; exclude internal Git state.
        for parent, dirs, files in source.walk(follow_symlinks=False):
            dirs[:] = sorted(
                d
                for d in dirs
                if d != ".git" and not (parent / d).is_symlink() and not (parent / d).is_junction()
            )
            for name in sorted(files):
                path = parent / name
                if path.suffix.lower() != ".md":
                    ignored[path.suffix.lower() or "<no extension>"] += 1
                    continue
                relative = path.relative_to(source)
                record = {"source_path": relative.as_posix(), "kind": classify(relative)}
                try:
                    if path.is_symlink() or not path.resolve().is_relative_to(source):
                        record["error"] = "LINK_OR_OUTSIDE_SOURCE"
                        records.append(record)
                        continue
                    before = path.stat()
                    data = path.read_bytes()
                    after = path.stat()
                    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                        record["error"] = "CHANGED_DURING_READ"
                        records.append(record)
                        continue
                    body = data.decode("utf-8-sig", errors="strict")
                    digest = hashlib.sha256(data).hexdigest()
                    findings = {
                        key: len(pattern.findall(body))
                        for key, pattern in SECRET_PATTERNS.items()
                        if pattern.search(body)
                    }
                    record.update(
                        {
                            "bytes": len(data),
                            "characters": len(body),
                            "lines": len(body.splitlines()),
                            "heading_count": len(re.findall(r"(?m)^#{1,6}\s+", body)),
                            "content_sha256": digest,
                            "source_modified_at": datetime.fromtimestamp(
                                after.st_mtime, UTC
                            ).isoformat(),
                            "origin": "ai_derived",
                            "empty": not bool(body.strip()),
                            "nul_character": "\x00" in body,
                            "sensitive_candidates": findings,
                            "retrieval_excluded": bool(findings)
                            or "\x00" in body
                            or not bool(body.strip()),
                        }
                    )
                    ingest(db, record["source_path"], digest, body, record["retrieval_excluded"])
                    digest_paths[digest].append(record["source_path"])
                except (OSError, UnicodeError) as exc:
                    record["error"] = type(exc).__name__
                records.append(record)
        db.commit()
        successful = [r for r in records if "error" not in r]
        checks.append(
            {
                "name": "all_markdown_readable_utf8",
                "passed": bool(records) and len(successful) == len(records),
            }
        )
        checks.append(
            {"name": "no_nul_characters", "passed": all(not r["nul_character"] for r in successful)}
        )
        count_before = db.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
        reused = 0
        for key, digest, body, restricted in db.execute("SELECT * FROM docs").fetchall():
            reused += ingest(db, key, digest, body, bool(restricted)) == "reused"
        checks.append(
            {
                "name": "repeat_snapshot_reuses_all_ids",
                "passed": reused == len(successful) == count_before,
                "reused": reused,
            }
        )
        conflict_detected = False
        if successful:
            first = successful[0]
            try:
                ingest(db, first["source_path"], "synthetic-different-digest", "SYNTHETIC", False)
            except ValueError:
                conflict_detected = True
        checks.append(
            {"name": "changed_payload_does_not_overwrite_snapshot", "passed": conflict_detected}
        )
        queries = []
        for query in ["项目", "部署", "技能", "Windows", "Codex", "DNS", "' OR 1=1 --", "%_"]:
            hits = bounded_search(db, query)
            length = sum(len(hit["snippet"]) for hit in hits)
            queries.append({"query": query, "hits": len(hits), "snippet_characters": length})
            checks.append(
                {
                    "name": "bounded_parameterized_search:" + query,
                    "passed": len(hits) <= 5 and length <= 1200,
                }
            )
        # Test literal wildcards and quote handling with synthetic data only.
        synthetic = sqlite3.connect(":memory:")
        try:
            synthetic.execute(
                "CREATE TABLE docs(path TEXT PRIMARY KEY, digest TEXT, body TEXT, restricted INTEGER)"
            )
            ingest(synthetic, "literal", "1", "合成测试 %_ 项目 DNS", False)
            ingest(synthetic, "other", "2", "合成测试 unrelated", False)
            ingest(synthetic, "restricted", "3", "合成测试 secret-marker", True)
            checks.append(
                {
                    "name": "literal_wildcards_not_match_all",
                    "passed": len(bounded_search(synthetic, "%_")) == 1,
                }
            )
            checks.append(
                {
                    "name": "sql_injection_literal",
                    "passed": bounded_search(synthetic, "' OR 1=1 --") == [],
                }
            )
            checks.append(
                {
                    "name": "sensitive_candidates_excluded",
                    "passed": bounded_search(synthetic, "secret-marker") == [],
                }
            )
        finally:
            synthetic.close()
        return {
            "schema_version": 1,
            "generated_at": datetime.now(UTC).isoformat(),
            "source_root": str(source),
            "mode": "read_only_sources_volatile_sqlite",
            "status": "passed" if all(c["passed"] for c in checks) else "failed",
            "summary": {
                "markdown_files": len(records),
                "readable_files": len(successful),
                "bytes": sum(r["bytes"] for r in successful),
                "characters": sum(r["characters"] for r in successful),
                "kinds": dict(Counter(r["kind"] for r in successful)),
                "empty_files": sum(r["empty"] for r in successful),
                "sensitive_candidate_files": sum(
                    bool(r["sensitive_candidates"]) for r in successful
                ),
                "retrieval_excluded_files": sum(r["retrieval_excluded"] for r in successful),
                "identical_content_groups": sum(len(paths) > 1 for paths in digest_paths.values()),
                "ignored_non_markdown_extensions": dict(ignored),
                "checks_passed": sum(c["passed"] for c in checks),
                "checks_total": len(checks),
            },
            "checks": checks,
            "queries": queries,
            "identical_content_groups": [
                paths for paths in digest_paths.values() if len(paths) > 1
            ],
            "files": records,
            "limitations": [
                "Not production ingestion; no persistent database or model calls.",
                "Sensitive detection is heuristic, may miss secrets and flag examples; not a safety certification.",
                "Character budgets are not tokenizer-based token budgets.",
                "No semantic conflict detection, knowledge extraction quality, or relevance labels tested.",
                "Aggregates and summaries may overlap semantically; matching hashes only find byte-identical files.",
                "No source chat evidence resolution, cross-file atomic snapshot, or full conversation history export.",
                "Codex internal database, Git state, links, and non-Markdown artifacts are outside this smoke scope.",
            ],
        }
    finally:
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    source = args.source.resolve(strict=True)
    report = args.report.resolve()
    if report == source or report.is_relative_to(source):
        parser.error("Report must be outside the read-only source directory")
    if report.exists():
        parser.error("Report exists; choose a new report filename")
    result = run(source)
    report.parent.mkdir(parents=True, exist_ok=True)
    with report.open("x", encoding="utf-8") as target:
        json.dump(result, target, ensure_ascii=False, indent=2)
        target.write("\n")
    print(
        json.dumps(
            {
                "status": result["status"],
                "summary": result["summary"],
                "queries": result["queries"],
                "report": str(report),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
