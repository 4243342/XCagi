export class OfficeReceiptTimeout extends Error {
  constructor() {
    super('办公文件处理可能仍在进行，请核对原任务，勿重复提交。')
  }
}

// Bound only the UI wait. The import may be committing after chat disconnects.
export async function waitForOfficeReceipt<T>(submitted: Promise<T>): Promise<T> {
  let timer = 0
  const deadline = new Promise<never>((_, reject) => {
    timer = window.setTimeout(() => reject(new OfficeReceiptTimeout()), 180_000)
  })
  try {
    return await Promise.race([submitted, deadline])
  } finally {
    window.clearTimeout(timer)
  }
}
