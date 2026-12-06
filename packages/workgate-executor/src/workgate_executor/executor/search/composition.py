"""Narrow explicit composition helpers for the Search vertical."""

from workgate_core.config.executor import ExecutorConfig

from ..fs.fs_runner import BlockingFilesystemRunner
from ..tool_session.resolver import SessionResolver
from ..tool_session.store import ToolSessionStore
from .core import SearchConfig
from .service import (
    LocalSearchRunner,
    SearchGrounding,
    SearchService,
)


def build_local_search_runner(
    config: ExecutorConfig,
    store: ToolSessionStore,
    *,
    fs_runner: BlockingFilesystemRunner | None = None,
) -> LocalSearchRunner:
    """Compose a local Search runner from resolved executor config."""
    runner = fs_runner if fs_runner is not None else BlockingFilesystemRunner()
    grounding = SearchGrounding(
        store=store,
        default_workdir=config.default_workdir,
        max_file_read_bytes=config.max_file_read_bytes,
    )
    return LocalSearchRunner(
        config=SearchConfig(
            rg_bin=config.rg_bin,
            max_results=config.max_grep_results,
            max_output_bytes=config.max_output_bytes,
        ),
        default_workdir=config.default_workdir,
        grounding=grounding,
        fs_runner=runner,
    )


def build_search_service(
    config: ExecutorConfig,
    store: ToolSessionStore,
    *,
    fs_runner: BlockingFilesystemRunner | None = None,
) -> SearchService:
    """Compose executor Search without caching any session binding."""
    runner = fs_runner if fs_runner is not None else BlockingFilesystemRunner()
    return SearchService(
        sessions=SessionResolver(store),
        local=build_local_search_runner(config, store, fs_runner=runner),
        max_glob_results=config.max_glob_results,
        max_tree_entries=config.max_tree_entries,
        fs_runner=runner,
    )
