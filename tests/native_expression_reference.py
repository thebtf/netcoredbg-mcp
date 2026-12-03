"""Capture the regex and JSONPath dialects used by the installed 0.23.17 tools."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import re
import sys
import unicodedata
from pathlib import Path

from jsonpath_ng import parse
from jsonpath_ng.exceptions import JsonPathLexerError, JsonPathParserError


def regex_case(case):
    try:
        compiled = re.compile(case["pattern"], re.IGNORECASE if case.get("ignoreCase") else 0)
    except re.error as exc:
        return {"status": "invalid", "message": exc.msg, "position": exc.pos}
    found = compiled.search(case["text"])
    if found is None:
        return {"status": "no_match"}
    return {
        "status": "match",
        "text": found.group(),
        "span": list(found.span()),
        "groups": list(found.groups()),
        "groupSpans": [list(found.span(i)) for i in range(1, compiled.groups + 1)],
        "named": found.groupdict(),
    }


def path_case(case):
    expression, document = case["expression"], case["document"]
    if not isinstance(expression, str):
        raise ValueError("corpus JSONPath expression must be a string")
    try:
        matches = [match.value for match in parse(expression).find(document)]
    except (JsonPathLexerError, JsonPathParserError, IndexError, KeyError, TypeError, ValueError,
            AttributeError, NotImplementedError) as exc:
        return {"status": "invalid", "errorType": type(exc).__name__, "message": str(exc)}
    return {
        "status": "selected",
        "matches": matches,
        "value": None if not matches else matches[0] if len(matches) == 1 else matches,
    }


def capture(source):
    versions = {
        "interpreter": sys.implementation.name,
        "python": ".".join(map(str, sys.version_info[:3])),
        "unicode": unicodedata.unidata_version,
        "jsonpath-ng": importlib.metadata.version("jsonpath-ng"),
    }
    if versions != {
        "interpreter": "cpython",
        "python": "3.12.12",
        "unicode": "15.0.0",
        "jsonpath-ng": "1.8.0",
    }:
        raise ValueError(f"Wrong reference engine versions: {versions!r}")
    corpus = json.loads(source)
    result = {
        "versions": versions,
        "sourceSha256": hashlib.sha256(source.replace(b"\r\n", b"\n")).hexdigest(),
    }
    for family, observe in (("regex", regex_case), ("jsonpath", path_case)):
        rows = {}
        for case in corpus[family]:
            if case["id"] in rows:
                raise ValueError(f"Duplicate {family} case: {case['id']}")
            rows[case["id"]] = observe(case)
        result[family] = rows
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("corpus", type=Path)
    parser.add_argument("--check", type=Path)
    args = parser.parse_args()
    result = capture(args.corpus.read_bytes())
    if args.check:
        if result != json.loads(args.check.read_bytes()):
            raise SystemExit("Reference observations differ from the versioned golden capture")
        print(f"REFERENCE_OK regex={len(result['regex'])} jsonpath={len(result['jsonpath'])}")
    else:
        print(json.dumps(result, ensure_ascii=True, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
