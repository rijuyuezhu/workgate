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

The frontend CI job checks the frozen lockfile, compiled entry point, focused
frontend tests and Python package contents. Release builds stage the compiled
workspace under `workgate/hosted_chat/workspace_assets`, alongside its licenses
and provenance. The wheel and sdist contain identical staged assets; the
sdist also retains the pinned frontend source inputs. Generated assets are
not committed. A development build can omit them.

The isolated shell route factory prepares the workspace beneath the native UI
path at `<ui_path>/chat/`, with a scoped PWA and hashed inline-script CSP.
It is not registered in the application yet; the workspace is not served by
Workgate. Navigation, generation streaming
and browser acceptance must be completed before enabling the optional UI.
Node.js and Bun are build-time requirements only, not runtime requirements.
