"""Replay deliberate single-document faults against otherwise untouched installed evidence."""

from __future__ import annotations

from .native_replacement_verify import load, verify_output


def exercise(output, stamp):
    rejected = []

    def reject(label, name, change, signal):
        target = output / name

        def read_member(path):
            data = load(path)
            if path == target:
                change(data)
            return data

        try:
            verify_output(output, stamp, reader=read_member)
        except ValueError as error:
            if signal not in str(error):
                raise AssertionError(f"{label}: unexpected failure: {error}") from error
            rejected.append(
                {"control": label, "member": name, "expected": signal, "observed": str(error)}
            )
        else:
            raise AssertionError(f"accepted {label}")

    for field in ("sourceSha", "hostSha256", "packageSha256", "runId", "attempt", "jobId"):
        value = stamp[field]
        wrong = (
            value + 1 if isinstance(value, int) else ("f" if value[0] != "f" else "0") + value[1:]
        )
        reject(field, "identity.json", lambda x, f=field, v=wrong: x.update({f: v}), f"/{field}")
    reject("omitted row", "ledger.json", lambda x: x["cases"].pop(), "recomputed ledger mismatch")
    reject(
        "duplicate row",
        "ledger.json",
        lambda x: x["cases"].append(x["cases"][0]),
        "duplicate case id",
    )
    reject(
        "fabricated status",
        "summary.json",
        lambda x: x.update(productStatus="QUALIFIED"),
        "/productStatus",
    )

    def suppress_option(data):
        del data["catalog"]["tools"]["find_code_symbol"]["inputSchema"]["properties"]["name"]

    reject(
        "suppressed option",
        "raw/reference.json",
        suppress_option,
        "/find_code_symbol/inputSchema/properties/name",
    )

    reject(
        "missing release CLI",
        "raw/settings.json",
        lambda x: x["cli"].pop(),
        "pinned 0.23.17 CLI/environment/config inventory mismatch",
    )
    reject(
        "substituted marker bytes",
        "raw/candidate.json",
        lambda x: x["fixture"].update(sourceSha256="0" * 64),
        "owned fixture source mismatch",
    )

    def refuse_all(data):
        for call in data["calls"].values():
            call["response"] = {
                "jsonrpc": "2.0",
                "id": call["request"]["id"],
                "error": {"code": -32601, "message": "unsupported"},
            }

    reject(
        "all calls unsupported",
        "raw/candidate.json",
        refuse_all,
        "positive console call was refused",
    )
    return rejected
