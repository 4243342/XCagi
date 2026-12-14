/** 拖入文件夹时的递归扫描上限，避免误拖大目录导致卡顿。 */
const COMPOSER_MAX_DROP_FILES = 200

async function collectEntryFiles(entry: FileSystemEntry, out: File[], signal: AbortSignal): Promise<void> {
  if (signal.aborted || out.length >= COMPOSER_MAX_DROP_FILES) return
  if (entry.isFile) {
    const file = await new Promise<File | null>((resolve) => {
      (entry as FileSystemFileEntry).file(
        (f) => resolve(f),
        () => resolve(null),
      )
    })
    if (file && !signal.aborted) out.push(file)
    return
  }
  if (!entry.isDirectory) return
  const reader = (entry as FileSystemDirectoryEntry).createReader()
  while (!signal.aborted && out.length < COMPOSER_MAX_DROP_FILES) {
    const batch = await new Promise<FileSystemEntry[]>((resolve) => {
      reader.readEntries(
        (items) => resolve(items),
        () => resolve([]),
      )
    })
    if (!batch.length) return
    for (const child of batch) {
      if (signal.aborted || out.length >= COMPOSER_MAX_DROP_FILES) return
      await collectEntryFiles(child, out, signal)
    }
  }
}

export async function filesFromDataTransfer(dt: DataTransfer | null, signal: AbortSignal): Promise<File[]> {
  if (!dt) return []
  const entries = Array.from(dt.items || [])
    .filter((item) => item.kind === 'file')
    .map((item) => (typeof item.webkitGetAsEntry === 'function' ? item.webkitGetAsEntry() : null))
    .filter((entry): entry is FileSystemEntry => Boolean(entry))
  // Snapshot before the browser clears the drag data store.
  const fallback = Array.from(dt.files || [])
  if (!entries.length) return fallback
  const out: File[] = []
  for (const entry of entries) {
    await collectEntryFiles(entry, out, signal)
    if (signal.aborted || out.length >= COMPOSER_MAX_DROP_FILES) break
  }
  return out.length ? out : fallback
}
