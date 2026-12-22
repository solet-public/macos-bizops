"""Check the documented peer-send argument sources and callable surfaces."""

import json
from pathlib import Path


def _uses_reply_hint(description: str) -> bool:
    return "reply hint" in description and "peer_agent_session_id from peer_list" not in description and "session ID from peer_list" not in description


def _describes_instance_surfaces(description: str) -> bool:
    return "send_peer_message" not in description and all(phrase in description for phrase in ("native MCP tool peer_send", "list of", "string", "peer_send_by_name"))


def _describes_role_surface(description: str, instance_row: str) -> bool:
    return "list of" in instance_row and all(
        phrase in description
        for phrase in (
            "plugin::agent_messaging_plugin::peer_send_by_name",
            "native MCP tool peer_send_by_name",
            "native MCP tool peer_send with",
        )
    )


def main() -> int:
    plugin = Path(__file__).resolve().parents[1]
    knowledge = plugin / "knowledge_base"
    processes = knowledge / "processes"
    with (processes / "peer_send.json").open(encoding="utf-8") as stream:
        peer_send = json.load(stream)["description"]
    with (processes / "peer_send_by_name.json").open(encoding="utf-8") as stream:
        by_name = json.load(stream)["description"]

    source = (plugin / "src/agent_messaging_plugin/plugin.py").read_text(encoding="utf-8")
    parameter = source.split('name="peer_send"', 1)[1].split('"peer_agent_session_id": ParameterMetadata(', 1)[1].split("type=ParameterType.STRING", 1)[0]
    table = (knowledge / "03_inter_agent_messaging.md").read_text(encoding="utf-8")
    instance_row = next(line for line in table.splitlines() if "one selected live instance" in line)

    checks = {
        "T1 session-id source": all(_uses_reply_hint(description) for description in (peer_send, parameter)),
        "T2 surface map in the process": _describes_instance_surfaces(peer_send),
        "T3 surface map elsewhere": _describes_role_surface(by_name, instance_row),
    }
    for name, passed in checks.items():
        print(f"{name}: {'PASS' if passed else 'FAIL'}")
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
