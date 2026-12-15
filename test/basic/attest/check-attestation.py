import hashlib
import json
import sys
from pathlib import Path

attestation_path = Path(sys.argv[1])
source_revision = sys.argv[2]
build_dir = Path(sys.argv[3])
statement = json.loads(attestation_path.read_text(encoding="utf-8"))
assert statement["_type"] == "https://in-toto.io/Statement/v1"
assert statement["predicateType"] == "https://slsa.dev/provenance/v1"
assert (
    statement["predicate"]["buildDefinition"]["externalParameters"]["buildName"]
    == "image"
)
assert (
    statement["predicate"]["runDetails"]["builder"]["id"]
    == "urn:yocto-cooker:local-cli"
)
assert statement["predicate"]["runDetails"]["metadata"]["invocationId"]
assert statement["predicate"]["runDetails"]["metadata"]["startedOn"]
assert statement["predicate"]["runDetails"]["metadata"]["finishedOn"]

dependencies = statement["predicate"]["buildDefinition"]["resolvedDependencies"]
source = next(
    item
    for item in dependencies
    if item["uri"] == "urn:customer:source:private-layer"
)
assert source["digest"]["gitCommit"] == source_revision
assert "private.example.invalid" not in attestation_path.read_text(encoding="utf-8")

expected_paths = {
    "install-image": build_dir / "tmp/deploy/images/qemu/install.wic",
    "update-image": build_dir / "tmp/deploy/images/qemu/update.tar.bz2",
}
subjects = {item["name"]: item for item in statement["subject"]}
assert set(subjects) == set(expected_paths)
for name, path in expected_paths.items():
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert subjects[name]["digest"]["sha256"] == digest
