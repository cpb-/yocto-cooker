# Yocto Cooker build type v1

Build type URI:

`https://github.com/cpb-/yocto-cooker/blob/master/doc/slsa-buildtype-v1.md`

This build type describes one Yocto Cooker build-configuration invocation.
The attestation uses the in-toto Statement v1 format and the SLSA Provenance v1
predicate type.

## Build definition

The `externalParameters` object contains:

| Field | Type | Meaning |
| --- | --- | --- |
| `buildName` | string | Selected Cooker build configuration. |
| `targets` | array of strings | BitBake targets built for this configuration. |
| `layers` | array of strings | Effective layers selected by this configuration. |
| `sdk` | boolean | Whether Cooker also requested SDK generation. |
| `download` | boolean | Whether Cooker requested the BitBake fetch pass. |
| `keepgoing` | boolean | Whether Cooker requested BitBake's keep-going behavior. |

The normalized merged menu is a resolved dependency with a SHA-256 digest. It
contains the local configuration and source declarations without publishing
their full contents. Each configured source repository is represented by its
resolved Git commit. A source's optional `provenance-uri` is used as its
published URI; otherwise Cooker derives a URI from the fetch URL after removing
credentials, query parameters, and fragments. Local `file://` sources use an
opaque Cooker URI.

The subject list contains the names configured under `attest.subjects` and the
SHA-256 digests of the matching files. The files are hashed after `post-build`
hooks complete. The same digests are saved in the local build record and
checked again before the statement is generated.

## Invocation

Run `cooker cook menu.json [builds...]` to build and generate provenance, or
run `cooker build [builds...]` followed by `cooker attest [builds...]`. A build
with this build type requires every configured source directory to exist, be a
Git repository, and have a clean worktree. The menu digest and source commits
are captured before BitBake starts; subject hashes are captured after the build
and its `post-build` hooks. Source commits and worktree cleanliness are checked
again after the build and its hooks complete.

Example build definition:

```json
{
  "buildType": "https://github.com/cpb-/yocto-cooker/blob/master/doc/slsa-buildtype-v1.md",
  "externalParameters": {
    "buildName": "qemu",
    "targets": ["my-own-image"],
    "layers": ["openembedded-core/meta", "my-private-layer"],
    "sdk": false,
    "download": false,
    "keepgoing": false
  },
  "resolvedDependencies": [
    {
      "uri": "urn:yocto-cooker:effective-menu",
      "digest": {"sha256": "<normalized-menu-sha256>"}
    },
    {
      "uri": "git+https://example.invalid/my-private-layer.git",
      "digest": {"gitCommit": "<resolved-commit>"}
    }
  ]
}
```

The builder identifier `urn:yocto-cooker:local-cli` identifies a direct local
Cooker invocation. It does not claim that the local machine is an isolated or
hardened SLSA build platform. Statements emitted by the current implementation
are unsigned, and BitBake recipe fetches and the local execution environment
are not yet included as resolved dependencies. This output is a provenance
record, not evidence that the builder satisfies SLSA Build Level 3.
