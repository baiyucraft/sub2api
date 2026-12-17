const reloadKey = 'chunk_reload_attempted'

export function reloadForMissingChunk(
  error: unknown,
  reload = () => window.location.reload()
): boolean {
  if (!(error instanceof Error)) return false
  if (
    error.name !== 'ChunkLoadError' &&
    !/Failed to fetch dynamically imported module|Loading (?:CSS )?chunk|Unable to preload CSS|Importing a module script failed|error loading dynamically imported module/i.test(error.message)
  ) return false

  try {
    const now = Date.now()
    const previous = Number(sessionStorage.getItem(reloadKey))
    if (previous > 0 && now - previous < 60_000) return false
    sessionStorage.setItem(reloadKey, String(now))
  } catch {
    return false
  }
  reload()
  return true
}
