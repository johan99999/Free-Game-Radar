# Fixtures

- `gamerpower_*_2026-11-20.json`: **verbatim** responses downloaded by the project owner.
- `epic_mark_of_the_deep_2026-11-20.json`: **mostly verbatim** real record for one Epic element
  (the owner's full PowerShell dump; only the long `featuredMedia`, `tags` and
  `customAttributes` lists were shortened). Confirms the offer nesting, `offerMappings` page slug
  and `keyImages`.
- `epic_trimmed_2026-11-20.json`: **mixed**. The wrapper `data.Catalog.searchStore.elements[]`
  was confirmed by the owner's query. Mark of the Deep is the real record above. The other six
  elements are **reconstructed** from the owner's summary (real titles, ids, slugs, IDR prices and
  offer windows, but no `offerMappings`/`keyImages`, which were not seen for them).
  Replace with the raw `epic.json` when available and re-run the tests.
