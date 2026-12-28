import { useCallback, useEffect, useReducer, useRef, useState } from "react";

import {
  cleanupRepositoryOnUnload,
  deleteRepository,
  fetchSavedRepositories,
  ingestRepository,
} from "../../shared/api.js";
import { isDesktop } from "../../shared/desktop.js";
import {
  NO_REPOSITORY,
  describeRepository,
  repositoryReducer,
} from "./repositoryState.js";

// Owns the repository the app is scoped to: ingesting it, deleting it and the
// best-effort cleanup when the page unloads. The desktop app keeps repositories
// instead, and can open any of them again. Callers react to the lifecycle through
// onClosed (another repository is about to replace the active one),
// onReady(repoName), onDeletionStarted and onDeleted.
export default function useRepository({
  onClosed,
  onReady,
  onDeletionStarted,
  onDeleted,
}) {
  const abortRef = useRef(null);
  const [repositoryInput, setRepositoryInput] = useState("");
  const [repository, dispatchRepository] = useReducer(
    repositoryReducer,
    NO_REPOSITORY,
  );
  const view = describeRepository(repository);
  const { activeRepo, isDeleting, isIngesting } = view;

  useEffect(() => {
    const handleUnload = () => {
      try {
        cleanupRepositoryOnUnload(activeRepo)?.catch(() => {});
      } catch {
        // Navigation must not be blocked if the best-effort cleanup cannot start.
      }
    };

    window.addEventListener("beforeunload", handleUnload);
    return () => window.removeEventListener("beforeunload", handleUnload);
  }, [activeRepo]);

  useEffect(() => () => abortRef.current?.abort(), []);

  // The repositories that can be opened again; always empty outside the desktop app.
  const [saved, setSaved] = useState({ names: [], error: "" });
  const loadSaved = useCallback(async () => {
    if (!isDesktop()) return;
    try {
      setSaved({ names: await fetchSavedRepositories(), error: "" });
    } catch (error) {
      setSaved((current) => ({
        ...current,
        error:
          error instanceof TypeError
            ? "Could not reach the CodeGraph server"
            : error.message,
      }));
    }
  }, []);

  useEffect(() => {
    loadSaved();
  }, [loadSaved]);

  const openRepository = async (repoName) => {
    if (isIngesting || isDeleting || repoName === activeRepo) return;
    dispatchRepository({ type: "opened", repoName });
    onClosed();
    await onReady(repoName);
  };

  const deleteActiveRepository = async () => {
    if (repository.phase !== "ready") return;
    const { repoName } = repository;
    const confirmed = window.confirm(
      `Delete ${repoName} and all of its graph data? This cannot be undone.`,
    );
    if (!confirmed) return;

    dispatchRepository({ type: "deletionStarted" });
    onDeletionStarted();
    try {
      await deleteRepository(repoName);
      dispatchRepository({ type: "deleted" });
      setRepositoryInput("");
      onDeleted();
      loadSaved();
    } catch (error) {
      dispatchRepository({
        type: "deletionFailed",
        error: error instanceof Error ? error.message : "Repository deletion failed",
      });
    }
  };

  const submitRepository = async (event) => {
    event.preventDefault();
    const requestedRepository = repositoryInput.trim();
    if (!requestedRepository || isIngesting || isDeleting) return;

    abortRef.current?.abort();
    dispatchRepository({ type: "ingestionStarted" });
    onClosed();

    const controller = new AbortController();
    abortRef.current = controller;
    try {
      const result = await ingestRepository(requestedRepository, {
        signal: controller.signal,
        onProgress: (update) =>
          dispatchRepository({
            type: "ingestionProgressed",
            progress: update.progress,
            progressText: update.status,
          }),
      });
      dispatchRepository({
        type: "ingestionSucceeded",
        repoName: result.repo_name,
      });
      await onReady(result.repo_name);
    } catch (error) {
      if (error instanceof DOMException && error.name === "AbortError") return;
      dispatchRepository({
        type: "ingestionFailed",
        error: error instanceof Error ? error.message : "Repository ingestion failed",
      });
    } finally {
      if (abortRef.current === controller) abortRef.current = null;
      // Also after a failure, which can leave the repository without its old graph.
      loadSaved();
    }
  };

  return {
    ...view,
    progress: repository.progress,
    progressText: repository.progressText,
    savedRepositories: saved.names,
    savedRepositoriesError: saved.error,
    loadSavedRepositories: loadSaved,
    openRepository,
    repositoryInput,
    setRepositoryInput,
    submitRepository,
    deleteActiveRepository,
  };
}
