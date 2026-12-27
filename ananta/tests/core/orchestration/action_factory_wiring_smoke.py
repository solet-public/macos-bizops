"""Exercise startup through storage and replacement of the process registry."""

import json
from pathlib import Path
from unittest.mock import Mock

from ananta.core.orchestration.action_coordinator import ActionCoordinator
from ananta.platform import new_template_engine


def main() -> None:
    coordinator = ActionCoordinator()
    metadata = Mock()
    patterns = Path(new_template_engine.__file__).parent / "metadata/schemas/template_patterns.json"
    metadata.get_template_patterns.return_value = json.loads(patterns.read_text())
    state = Mock()
    state.fields.generate_unique_string.return_value = {"action_status": "completed", "data": {"random_string": "123456789abcd"}}
    recorder = Mock()
    recorder.store_action_event.return_value = "stored"
    coordinator._initialize_template_engine(Mock(spec=[]), state, metadata)
    first = "plugin::agent_messaging_plugin::start_interface"
    second = "plugin::agent_messaging_plugin::peer_inbox"
    coordinator._process_registry = {"processes": {first: {"parameters": {"message": {"type": "string"}}}}}
    coordinator._initialize_action_factory(state, recorder)
    factory = coordinator.action_factory
    assert factory is not None
    assert factory.builder.template_engine is coordinator.template_engine
    action: dict[str, object] = {"process_key": first, "flow_id": "flow-example", "arguments": {"message": "<<<USER_INPUT>>>"}}
    assert factory.submit_action_definition(action, {"runtime_args": {"USER_INPUT": "filled"}}) == "stored"
    recorder.store_action_event.assert_called_once()
    assert recorder.store_action_event.call_args.args[0]["parameters"]["message"] == "filled"
    factory.update_process_registry({"processes": {second: {"parameters": {"message": {"type": "string"}}}}})
    action["process_key"] = second
    assert factory.submit_action_definition(action) == "stored"


if __name__ == "__main__":
    main()
