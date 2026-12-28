// The repositories the desktop app kept, to open again without ingesting.
export default function SavedRepositories({ repository }) {
  const {
    activeRepo,
    isDeleting,
    isIngesting,
    savedRepositories,
    savedRepositoriesError,
  } = repository;

  return (
    <div className="mt-3 border-t border-[#e3e9e4] pt-3">
      <h3 className="text-[10px] font-extrabold uppercase tracking-[0.15em] text-[#71817b]">
        On this Mac
      </h3>
      {savedRepositoriesError && (
        <p role="alert" className="mt-2 text-[11px] text-[#b45348]">
          {savedRepositoriesError}{" "}
          <button
            type="button"
            onClick={repository.loadSavedRepositories}
            className="font-bold underline underline-offset-2"
          >
            Try again
          </button>
        </p>
      )}
      {savedRepositories.length === 0 && !savedRepositoriesError && (
        <p className="mt-2 text-[11px] text-[#71817b]">
          Repositories you ingest stay here until you delete them.
        </p>
      )}
      {savedRepositories.length > 0 && (
        <ul className="mt-2 max-h-40 space-y-1.5 overflow-y-auto">
          {savedRepositories.map((name) => {
            const isActive = name === activeRepo;
            return (
              <li key={name}>
                <button
                  type="button"
                  aria-current={isActive || undefined}
                  disabled={isIngesting || isDeleting}
                  onClick={() => repository.openRepository(name)}
                  className={`flex w-full items-center justify-between gap-3 rounded-lg border px-2.5 py-1.5 text-left text-[11px] font-bold transition focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-[#276d54] disabled:cursor-not-allowed disabled:opacity-60 ${
                    isActive
                      ? "border-[#174f3d] bg-[#edf2ee] text-[#174f3d]"
                      : "border-[#d8e1da] bg-white text-[#43554f] hover:border-[#92aa9f]"
                  }`}
                >
                  <span className="min-w-0 truncate">{name}</span>
                  <span className="shrink-0 text-[10px] font-semibold text-[#71817b]">
                    {isActive ? "Open" : ""}
                  </span>
                </button>
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}
