# Workgate workspace port

This source baseline is the `ui/workspace` tree from upstream v6.0.3,
commit `f0ecf8f8039345f24d0de4402983766787f4574e`, tree
`e8a5fde6ff4ecfd509efeecc40ff760125348bd4`. The initial import commit
preserves the tree exactly, including the LibreChat license and lockfile.
See `VENDORED.md` for upstream provenance. The upstream documentation describes
upstream behavior, not an assertion of Workgate feature parity.

Build with Node.js 24 and Bun 1.3.14:

```sh
cd ui/workspace
bun install --frozen-lockfile
bun run frontend
```

The build-only CI job checks the frozen lockfile and compiled entry point.
The imported workspace is not served or packaged by Workgate yet. Subsequent
integration must align its HTTP, authentication, navigation and settings
contracts with Workgate, retain the existing native UI, and validate runtime
assets and browser acceptance before enabling the optional Hosted Chat UI.
No Node.js or Bun runtime requirement is introduced by this source import.
