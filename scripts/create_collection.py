#!/usr/bin/env python3
"""
Create a Qdrant collection based on data/documents.schema.json.

Derives the payload index configuration from the JSON schema of the
scraper output: every scalar field of a flat document and of its meeting
context gets a Qdrant payload index, mapped from the schema type:

  enum / string  -> keyword
  date(-time)    -> datetime
  integer        -> integer
  boolean        -> bool

Vector size and distance metric do not follow from the schema (they depend
on the embedding model used later) and are therefore configurable via CLI
options or environment variables.

The script always recreates the collection: an existing collection with the
same name is deleted (with a warning) and rebuilt from the schema.

Usage (container):
  docker compose run --rm scraper scripts/create_collection.py
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

SCHEMA_PATH_DEFAULT = "data/documents.schema.json"

# Schema definition keys whose fields describe the point payload
PAYLOAD_DEFS = ["document", "documentContext"]

# Point payload fields of the ingest pipeline that are not part of the schema
EXTRA_PAYLOAD_FIELDS = {
    "document_url": "keyword",   # PDF URL (dedup key of the flat document list)
    "chunk_index": "integer",    # position of the chunk within its document
}


def qdrant_request(method: str, url: str, payload: dict | None = None) -> tuple[int, dict]:
    """Send a request to the Qdrant REST API, return (status code, JSON body)."""
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read()
            return resp.status, json.loads(body) if body else {}
    except urllib.error.HTTPError as err:
        try:
            return err.code, json.loads(err.read())
        except json.JSONDecodeError:
            return err.code, {}


def schema_type_to_index(prop: dict) -> str | None:
    """Map a JSON schema property to a Qdrant payload index type."""
    if "enum" in prop:
        return "keyword"
    json_type = prop.get("type")
    if isinstance(json_type, list):
        # nullable union: use the non-null member
        json_type = next((t for t in json_type if t != "null"), None)
    if json_type == "boolean":
        return "bool"
    if json_type == "integer":
        return "integer"
    if json_type == "string":
        if prop.get("format") in ("date", "date-time"):
            return "datetime"
        return "keyword"
    # arrays and objects are not indexed here
    return None


def payload_fields_from_schema(schema: dict) -> dict[str, str]:
    """Collect {field name: Qdrant index type} for the point payload."""
    fields: dict[str, str] = dict(EXTRA_PAYLOAD_FIELDS)
    for def_name in PAYLOAD_DEFS:
        props = schema.get("$defs", {}).get(def_name, {}).get("properties", {})
        for name, prop in props.items():
            if name in fields:
                continue
            index_type = schema_type_to_index(prop)
            if index_type:
                fields[name] = index_type
    return fields


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Create a Qdrant collection based on the documents schema")
    parser.add_argument("--schema", default=SCHEMA_PATH_DEFAULT, help="path to the JSON schema")
    parser.add_argument("--collection",
                        default=os.environ.get("QDRANT_COLLECTION", "documents"),
                        help="collection name (env QDRANT_COLLECTION, default 'documents')")
    parser.add_argument("--vector-size", type=int,
                        default=int(os.environ.get("QDRANT_VECTOR_SIZE", "1024")),
                        help="vector dimension of the embedding model "
                             "(env QDRANT_VECTOR_SIZE, default 1024)")
    parser.add_argument("--distance",
                        default=os.environ.get("QDRANT_DISTANCE", "Cosine"),
                        choices=["Cosine", "Euclid", "Dot"],
                        help="distance metric (env QDRANT_DISTANCE, default 'Cosine')")
    args = parser.parse_args()

    qdrant_url = os.environ.get("QDRANT_URL", "http://localhost:6333").rstrip("/")
    base = f"{qdrant_url}/collections/{args.collection}"

    # Load the schema and derive the payload index fields
    try:
        with open(args.schema, encoding="utf-8") as fh:
            schema = json.load(fh)
    except (OSError, json.JSONDecodeError) as err:
        print(f"Error: could not read schema {args.schema}: {err}", file=sys.stderr)
        sys.exit(1)
    index_fields = payload_fields_from_schema(schema)

    # Always recreate: drop an existing collection with a warning
    status, body = qdrant_request("GET", base)
    if status == 200:
        points = body.get("result", {}).get("points_count", 0)
        print(f"WARNING: collection '{args.collection}' already exists "
              f"({points} points). Deleting it — all stored vectors will be lost!",
              file=sys.stderr)
        qdrant_request("DELETE", base)

    # Create the collection (hybrid: dense + sparse vectors)
    print(f"Creating collection '{args.collection}' "
          f"(dense: {args.vector_size}d {args.distance}, sparse: BM25 'sparse') …")
    status, body = qdrant_request("PUT", base, {
        "vectors": {"default": {"size": args.vector_size, "distance": args.distance}},
        # BM25 (fastembed Qdrant/bm25): client sends term frequencies,
        # the server computes the IDF part from the collection
        "sparse_vectors": {"sparse": {"modifier": "idf"}},
    })
    if status not in (200, 201):
        print(f"Error: could not create collection: HTTP {status} {body}", file=sys.stderr)
        sys.exit(1)

    # Create the payload indexes derived from the schema
    print(f"Creating {len(index_fields)} payload indexes from {args.schema} …")
    for field, index_type in index_fields.items():
        status, body = qdrant_request("PUT", f"{base}/index", {
            "field_name": field,
            "field_schema": index_type,
        })
        if status not in (200, 201):
            print(f"Warning: index for '{field}' failed: HTTP {status} {body}", file=sys.stderr)
        else:
            print(f"  {field}: {index_type}")

    # Show the result
    status, body = qdrant_request("GET", base)
    result = body.get("result", {})
    print(f"\nDone. Collection '{args.collection}':")
    print(f"  status:        {result.get('status')}")
    params = result.get("config", {}).get("params", {})
    print(f"  dense vector:  {params.get('vectors')}")
    print(f"  sparse vector: {list((params.get('sparse_vectors') or {}).keys())}")
    payload_schema = result.get("payload_schema", {})
    print(f"  payload index: {len(payload_schema)} fields: "
          + ", ".join(f"{k}={v['data_type']}" for k, v in payload_schema.items()))


if __name__ == "__main__":
    main()
