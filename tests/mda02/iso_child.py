"""Fault-injecting wrapper around the isolated child (MDA-02-RF3 tests only; not part of the package).

The parent starts ``app.isolated.CHILD_ARGV``; tests point it here. The wrapper patches the REAL third-party call inside the
child (Great Expectations ``Batch.validate``, SciPy window test, sockets) before running the normal child loop, so a stall or a
spy happens in the actual library call, in the child, exactly where production work runs. Modes come from MDA_TEST_CHILD_MODE;
events go to the JSON-lines file MDA_TEST_CHILD_LOG (pid, private tmp dir, event).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

mode = os.environ.get("MDA_TEST_CHILD_MODE", "")
log = os.environ.get("MDA_TEST_CHILD_LOG")


def note(**fields):
    if log:
        with open(log, "a") as handle:
            handle.write(json.dumps({"pid": os.getpid(), "tmp": os.environ.get("MDA_ISO_TMP"), "cwd": os.getcwd(), **fields}) + "\n")


def stall(**fields):
    note(**fields)
    time.sleep(600)


note(event="start", mode=mode)
if mode == "stall_start":
    stall(event="stalled_before_import")

if mode == "dump_env":
    note(event="env", env_keys=sorted(os.environ), home=os.environ.get("HOME"), tmpdir=os.environ.get("TMPDIR"), argv=sys.argv, umask=oct(os.umask(0o077)))

if mode == "garbage":
    sys.stdin.buffer.readline()  # the parent's request; fd 0 here is still the pipe because main() has not run
    os.write(1, b"this is not json\n")
    time.sleep(1)
    sys.exit(0)

if mode in ("spy_gx", "stall_gx", "noise", "hog"):
    from great_expectations.datasource.fluent.interfaces import Batch

    original = Batch.validate

    def validate(self, *a, **k):
        if mode == "spy_gx":
            note(event="validate")
        elif mode == "noise":
            print("CHILD_STDOUT_NOISE")
            print("CHILD_STDERR_NOISE", file=sys.stderr)
            note(event="validate")
        elif mode == "hog":
            grand = subprocess.Popen(["sleep", "600"])
            note(event="grandchild", grandchild=grand.pid)
            stall(event="in_validate")
        else:
            stall(event="in_validate")
        return original(self, *a, **k)

    Batch.validate = validate

if mode == "wrong_gx":
    from mini_data_agent.pro import quality

    real = quality.run_gx_asset

    def wrong(asset, rules, frame, kinds):
        out = real(asset, rules, frame, kinds)
        for value in out.values():
            if "failed" in value:
                value["failed"] = 1
        return out

    quality.run_gx_asset = wrong

if mode == "stall_stats":
    from mini_data_agent.pro import diag_stats

    def slow(*a, **k):
        stall(event="in_window_compare")

    diag_stats.window_compare = slow

if mode == "spy_mf":
    from metricflow_semantic_interfaces.validations.semantic_manifest_validator import SemanticManifestValidator

    original_validate = SemanticManifestValidator.validate_semantic_manifest

    def validate_manifest(self, manifest):
        note(event="metricflow_validate", manifest_type=type(manifest).__name__, models=[m.name for m in manifest.semantic_models], metrics=[m.name for m in manifest.metrics])
        return original_validate(self, manifest)

    SemanticManifestValidator.validate_semantic_manifest = validate_manifest

if mode == "no_network":
    import socket

    def refuse(*a, **k):
        note(event="network_attempt")
        raise AssertionError("network access attempted")

    socket.socket.connect = refuse
    socket.create_connection = refuse
    socket.getaddrinfo = refuse

from mini_data_agent.pro.isolated_child import main  # noqa: E402

sys.exit(main())
