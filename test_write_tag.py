"""Verification that write_tag makes a tag that does not exist yet.

A freshly started EmberBurn has no tags until something creates them, and the sandbox's
nightly reset writes a counter that may not be there. write_tag used to look up a hardcoded
namespace ("http://ignition-edge.example") that no server registers, so the write failed
with "'http://ignition-edge.example' is not in list" and the REST API answered 500.

    python test_write_tag.py
"""
import logging
import os

from opcua import Server

from opcua_server import OPCUAServer

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))


def make_server():
    """An OPCUAServer whose address space is built the way start() builds it, with no network stack."""
    s = OPCUAServer(config_file="/nonexistent.json", log_level="ERROR")
    s.logger.setLevel(logging.ERROR)
    s.server = Server()
    idx = s.server.register_namespace(os.getenv("OPC_NAMESPACE", "http://opcua.edge.server"))
    s.device_node = s.server.get_objects_node().add_object(idx, "EdgeDevice")
    s.namespace_index = idx
    return s


def test_write_creates_a_missing_tag():
    s = make_server()
    ok = s.write_tag("Parts", 0)
    check("write to a missing tag succeeds", ok is True, f"returned {ok!r}")
    check("the tag now exists as an int", s.tags.get("Parts", {}).get("type") == "int", str(s.tags.get("Parts", {}).get("type")))


def test_write_then_overwrites_the_same_tag():
    s = make_server()
    s.write_tag("Speed", 1.5)
    ok = s.write_tag("Speed", 2.5)
    check("a second write succeeds", ok is True)
    check("the second write is the value", s.tags["Speed"]["variable"].get_value() == 2.5)


def test_created_tag_lives_in_the_device_folder_and_namespace():
    s = make_server()
    s.write_tag("Label", "ok")
    nid = s.tags["Label"]["variable"].nodeid
    check("the tag is in the registered namespace", nid.NamespaceIndex == s.namespace_index, f"ns {nid.NamespaceIndex} vs {s.namespace_index}")


def test_write_with_no_server_started_fails_cleanly():
    s = OPCUAServer(config_file="/nonexistent.json", log_level="ERROR")
    s.logger.setLevel(logging.CRITICAL)
    check("no server started returns False, never None", s.write_tag("X", 1) is False)


if __name__ == "__main__":
    for test in (test_write_creates_a_missing_tag, test_write_then_overwrites_the_same_tag,
                 test_created_tag_lives_in_the_device_folder_and_namespace, test_write_with_no_server_started_fails_cleanly):
        try:
            test()
        except Exception as e:
            check(test.__name__, False, f"raised {type(e).__name__}: {e}")
    print()
    failed = 0
    for name, ok, detail in results:
        if not ok:
            failed += 1
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  - {detail}" if detail else ""))
    print(f"\n{len(results) - failed}/{len(results)} passed")
    raise SystemExit(1 if failed else 0)
