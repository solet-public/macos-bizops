#!/usr/bin/env python3
"""Every managed template a release shipped is the current one or listed as previous.

An update renews a file that has no ``rendered-from`` line only when the digest of
the template that rendered it is known. Reads the flow manifest only.
"""

from __future__ import annotations

import json
from pathlib import Path

_FLOW = Path(__file__).resolve().parents[1] / "knowledge_base" / "existing_install_flow.json"
_PLACEHOLDER_ANCHOR = "stable-pre-manager-seed-v1"

# The public release commits of the ``supported_predecessors`` rows.
_RELEASES = (
    "8207c151255d5b969221886767c0d6d26684f253",
    "ea6ee0cbfd1d3715a3aa588d4c45bafd96fc1421",
    "1dedebb6622ee6559d549eac4a2465591c130d80",
    "d81e014adce8ed4b4258db35a4f46339431ea158",
    "8b3fe23d447e384541bd5a18a7d7090fa41ae5a6",
    "85f2994b3a76aa86e33b6cd49724731280161f42",
    "6b292e918e83520afbb4eecd79da67766a35d538",
    "ee00d7025187733edcc79466f71c708d427c086f",
    "1e167174a086615d15abf7108ec9e4bd6111af94",
    "a5732c9f3d58c756c085bc76a81841c19626d156",
    "92321d4272f3016e5cbacbdd1fa88e86ac9375ec",
    "a6cfa8854624ef6c9d5a55a487d1932caebb0c25",
    "3bfd5670ced31eeb1e801516c3b0fd7bb30c0f40",
    "50383f0be56e771183be362300144c975c586ddf",
    "d7b0fcc9b15cba1110dcc13568022c0d85700e8a",
    "9af3e784b4942a66eac8359c142073dee3b159fe",
    "1d54a6a27a668d2e3a14dcb5305cea65cc535c49",
    "b2e33679add9f262cb36561ee9bd03b52a5a3ac5",
    "135848cbee24435e4f50f27fb7fe5b1b37eccd5e",
)

# The template digests those releases shipped, by managed artifact.
_SHIPPED: dict[str, tuple[str, ...]] = {
    "instance_launchagent_plist": ("sha256:5e7ecf4b8d86251ddb18ef190786e39374964d0e661c04b8cc4e4a381ceb1e48",),
    "shell_startup_block": ("sha256:e008ef5560fa47e68fed8ac1ce3e12f31779a3e781aa332b1dbf87645726d85c",),
    "user_claude_md_section": ("sha256:f18e3ad0f57b41c488ad8815a96e29e24d08ecfb1140ee7c9fc4afa9eb668ef1",),
    "feedback_skill": (
        "sha256:cf5c4aa4e76627a3f2868fd33f58b0533e96a2d4c9de3a09175ec3c9269f3d11",
        "sha256:dbe3ca27f4b9e7ba99ee9f3bf98c3bf2b8834642b0ec4760160cd600bf31a7d0",
        "sha256:b21fd2ab5df8bf622483bfe9423486cef7108056b8d962607acd65e913e75fef",
    ),
    "rename_skill": (
        "sha256:32449dc03a35af0f4031f1a9974c210d8ad8d2b767c609dd0533ff9f0e57537d",
        "sha256:150dcaa4a3d78051e0a4766ab4fee24a8cc91e308e923ec5fb508ea51fd34ae4",
        "sha256:00e715f4ca74cc2edac201fdc082b897ba4d85d8f92e3f99e035c90c084c94a1",
        "sha256:66c3369616d783a62817450827ac7b63edfca43eedfba6f55cd6c0ffae029e46",
    ),
    "fleet_launcher": (
        "sha256:fc0c8a250da87222f50d07a28003332073a76d495d5a70fe93dc33ea80655157",
        "sha256:29dd71b6a903dae327725f027018863be7cac65d5bb3950179cd678b8dfa2b50",
        "sha256:a3e0c0c0661e1e0e32f65f615f01235736e2558ba2d5965c35379098fea2bf16",
        "sha256:855f3e9166d2d5b939692756005c80d10fab2fd6f40be3c922feeabbebb85150",
    ),
    "retired_controller_claude_launcher": (
        "sha256:e8911f1e86ae0f868f5034cc4ccdad7694973cd05bedf4fd00c42346b5c0fd87",
        "sha256:fad9cab59c442fda761def19b3480cee85753f96630599cbd59106879e49de4e",
        "sha256:3ea74744d9290845cb15b7b8c48a139cb83dd8d83d59c034025dd2c01da3dd2e",
        "sha256:2813e5610154c33830f72cd255ce14b89182d3ef2794b7414edf3e0f82928293",
        "sha256:a14e04c4d88bc71f2c42b71598ff0517c1c5b36c3ec2d7a2c479de0bd32e0b7a",
    ),
    "retired_controller_codex_launcher": (
        "sha256:646a506193554687a9adfbd0bd379b2ad109a728737c43d2bb11cb2176edfddc",
        "sha256:040e4c3b4db764ca4730da1add189f51db7e70561841d3cf0e1ff87843864c80",
        "sha256:666c21da422dc52ed9dba4b5cb832e397c5815b9987ccfc61c3e93b7873d4952",
        "sha256:6e18c7aa3c72cb407680c1ab6cbab283c5284f481352846a78c0614926bd5b54",
    ),
    "clone_exclude_block": ("sha256:d9e958361e2c5b8166725f7fbe4116b32c23f2c54981116a0cffbb635aeada46",),
}


def _unrecorded_releases(flow: dict[str, object]) -> list[str]:
    rows = flow["supported_predecessors"]
    assert isinstance(rows, list)
    return [row["commit"] for row in rows if row.get("legacy_anchor_id") != _PLACEHOLDER_ANCHOR and row["commit"] not in _RELEASES]


def _unlisted_digests(flow: dict[str, object]) -> list[str]:
    artifacts = flow["managed_artifacts"]
    assert isinstance(artifacts, list)
    rows = {row["artifact_id"]: row for row in artifacts}
    return [f"{artifact_id} {digest}" for artifact_id, digests in _SHIPPED.items() for digest in digests if digest != rows[artifact_id]["template_digest"] and digest not in rows[artifact_id]["previous_template_digests"]]


def main() -> int:
    flow = json.loads(_FLOW.read_text())
    releases = _unrecorded_releases(flow)
    assert not releases, f"releases not in _RELEASES: {releases}. Add each commit, and to _SHIPPED every template digest it shipped: git show <commit>:<template_ref> | shasum -a 256"
    unlisted = _unlisted_digests(flow)
    assert not unlisted, "shipped digests not in previous_template_digests:\n" + "\n".join(unlisted)
    print("published template digests: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
