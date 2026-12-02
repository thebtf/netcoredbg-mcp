from .native_replacement_provenance import attach_origins
from .native_replacement_verify import digest


def test_paged_profile_and_missing_name_resolve_to_their_actual_requests():
    def page(key, names, cursor=None):
        return {
            "request": {
                "id": key,
                "method": "tools/list",
                "params": {"cursor": cursor} if cursor else {},
            },
            "response": {"id": key, "result": {"tools": [{"name": n} for n in names]}},
        }

    ref = [page(1, ["first"]), page(2, ["second"], "page-2")]
    native = [page(3, ["first"]), page(4, [], "page-2")]
    ledger = {
        "anchors": [
            {
                "id": "tool:second/mode",
                "family": "tools",
                "tool": "second",
                "name": "mode",
                "options": [],
            }
        ],
        "cases": [
            {"id": "tool:second/mode/omitted", "kind": "probe", "status": "UNVERIFIED"},
            {
                "id": "obligation:rid#macos-x64",
                "kind": "obligation",
                "family": "ecosystem",
                "sources": ["release:installer"],
                "status": "UNVERIFIED",
            },
        ],
        "referenceSettings": {"wheelSha256": "wheel", "cli": [], "environment": [], "config": []},
        "maintainedChanges": [],
    }
    raw = {
        "reference": {"wire": ref},
        "candidate": {"wire": native},
        "settings": ledger["referenceSettings"],
    }
    attach_origins(ledger, raw, digest)
    table = ledger["origins"]
    link = ledger["anchors"][0]["origin"]
    assert ledger["cases"][0]["origin"] == link
    paired = table["observations"][link]
    assert paired["reference"] == ["reference/1"]
    assert paired["candidate"] == ["candidate/0", "candidate/1"]
    assert table["frames"]["reference/1"]["request"] == ref[1]["request"]
    assert table["frames"]["reference/1"]["sha256"] == digest(ref[1])
    assert table["frames"]["reference/1"]["command"] == "raw/reference.json#/command"
    assert ledger["cases"][1]["origin"] == "source-only"
    assert ledger["cases"][1]["status"] == "UNVERIFIED"
